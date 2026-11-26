//! The planner's live side: `LiveBrain` asks the model, `LiveHands` uses the tool server,
//! speaks, and keeps the plan on disk (~/.demascas/current_plan.json; finished plans in
//! ~/.demascas/plans/, last 20).

use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::Value;

use crate::llm_client::{is_tool_error, LlmClient, ReactOutcome, OS_NAME};
use crate::planner::{checklist, Brain, Hands, Kind, Plan, Status, Step, StepRun};
use crate::tool_bridge::ToolBridge;
use crate::util::prefix;

fn system_prompt() -> String {
    format!(
        "You are the planner of DEMASCAS, a voice assistant on the user's {OS_NAME} computer. You turn the \
         user's goal into a short plan that the assistant then carries out step by step. Reply with JSON only:\n\
         {{\"steps\":[{{\"title\":\"short imperative\",\"how\":\"how to do it with the assistant's tools\",\
         \"kind\":\"command|tool|ui|web|answer|manual\",\"command\":\"exact bash command (command steps only)\",\
         \"tool\":\"tool name (tool steps only)\",\"args\":{{tool arguments}},\
         \"done_when\":\"how to tell it worked\",\"depends_on\":[earlier step numbers]}}],\
         \"strategy\":\"id of a strategy you followed, if one was given, else empty\"}}\n\
         Rules:\n\
         - Think like a capable person at this computer: work out WHERE things are before acting (is the app \
         open? a browser tab? installed? its website?) — tool ensure_open {{\"name\"}} does exactly that and opens it; \
         to find something out from an app or site use tool answer_from_screen {{\"question\",\"name\"}} (it reads \
         everything, scrolling long lists). Never use a web search to read the user's own apps.\n\
         - As few steps as possible (1-6). Only steps the goal needs — no extra checks, no 'clear', no \
         'open a terminal' (command steps run in a terminal by themselves). Never add steps that create, \
         change or delete anything unless the goal asks for it.\n\
         - \"command\" must be a real bash command line (uname, df, cat, gsettings, …) — never one of the \
         assistant's tool names.\n\
         - kind \"tool\": one of the assistant's own tools, called directly — prefer it over ui/web when one fits: \
         smart_search {{\"query\"}} (answer a question from the web, with sources), research {{\"question\"}} \
         (thorough), read_webpage {{\"url\"}}, whats_connected {{}}, device_status {{\"name\"}}, \
         list_changes {{}} (what the assistant changed), readiness_report {{}}, troubleshoot {{\"symptom\"}}, \
         phone_import_photos {{}}, send_to_device {{\"path\"}}, find_file {{\"name\"}}.\n\
         - kind \"command\": anything a terminal does (system info, files, packages, settings via gsettings).\n\
         - kind \"ui\": clicking/typing in desktop apps. kind \"web\": things in the browser.\n\
         - kind \"answer\": the last step when the user asked a question — the reply is written later from the \
         earlier steps' outputs. Never put facts you don't know into a step.\n\
         - kind \"manual\": only for things only the human can do (plug in a device, log in, solve a captcha).\n\
         Example — goal \"tell me my hostname and the free disk space\":\n\
         {{\"steps\":[{{\"title\":\"Get the hostname\",\"how\":\"run hostname\",\"kind\":\"command\",\
         \"command\":\"hostname\",\"done_when\":\"a name is printed\",\"depends_on\":[]}},\
         {{\"title\":\"Get free disk space\",\"how\":\"run df -h /\",\"kind\":\"command\",\"command\":\"df -h /\",\
         \"done_when\":\"sizes are printed\",\"depends_on\":[]}},\
         {{\"title\":\"Tell the user\",\"how\":\"answer from the outputs\",\"kind\":\"answer\",\
         \"done_when\":\"answered\",\"depends_on\":[1,2]}}]}}"
    )
}

fn progress(plan: &Plan) -> String {
    let mut out = format!("GOAL: {}\nPLAN:\n{}", plan.goal, checklist(plan));
    let ev: Vec<String> = plan
        .steps
        .iter()
        .enumerate()
        .filter(|(_, s)| s.status == Status::Done && !s.evidence.is_empty())
        .map(|(i, s)| format!("Output of step {}: {}", i + 1, prefix(&s.evidence, 500)))
        .collect();
    if !ev.is_empty() {
        out.push_str(&format!("\n{}", ev.join("\n")));
    }
    out
}

pub struct LiveBrain<'a> {
    pub llm: &'a mut LlmClient,
    pub bridge: &'a ToolBridge,
    pub cancel: &'a AtomicBool,
}

impl LiveBrain<'_> {
    fn catalog(&self, goal: &str) -> String {
        let tools = self.bridge.fetch_filtered_tools(goal, 12);
        tools
            .as_array()
            .map(|a| {
                a.iter()
                    .filter_map(|t| {
                        let f = t.get("function")?;
                        let d = f.get("description")?.as_str()?.split(". ").next()?;
                        Some(format!("- {}: {}", f.get("name")?.as_str()?, prefix(d, 110)))
                    })
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .unwrap_or_default()
    }
}

impl LiveBrain<'_> {
    /// Plan with the 9B (screen context + learned strategies, through the tool server); the 4B when it can't.
    fn think(&mut self, kind: &str, user: &str, goal: &str, replans: u32, max_tokens: i32) -> Option<Value> {
        if let Some(v) = self.bridge.brain(kind, &system_prompt(), user, goal, replans, max_tokens + 300) {
            return Some(v);
        }
        self.llm.call_json(&system_prompt(), user, max_tokens)
    }
}

impl Brain for LiveBrain<'_> {
    fn draft(&mut self, goal: &str) -> Option<Value> {
        let user = format!("Goal: {goal}\n\nThe assistant's tools include:\n{}", self.catalog(goal));
        self.think("draft", &user, goal, 0, 900)
    }

    fn repair(&mut self, goal: &str, errors: &[String]) -> Option<Value> {
        let user = format!(
            "Goal: {goal}\n\nYour previous plan had these problems: {}.\nReturn a corrected plan.",
            errors.join("; ")
        );
        self.think("repair", &user, goal, 0, 900)
    }

    fn revise(&mut self, plan: &Plan, feedback: &str) -> Option<Value> {
        let user = format!(
            "{}\n\nThe user wants this change before starting: \"{feedback}\".\nReturn the full revised plan.",
            progress(plan)
        );
        self.think("revise", &user, &plan.goal, plan.replans, 900)
    }

    fn replan(&mut self, plan: &Plan, failure: &str) -> Option<Value> {
        let ask = if failure.is_empty() {
            "Given the outputs so far, return ONLY the steps that are still not done (keep them as they are if \
             they still fit; change them if an output shows they need to change). Never answer the goal here."
                .to_string()
        } else {
            format!(
                "Problem: {failure}.\nReturn ONLY new steps to replace the steps that are not done — a different \
                 way to reach the goal. Steps marked [x] are done and stay done."
            )
        };
        self.think("replan", &format!("{}\n\n{ask}", progress(plan)), &plan.goal, plan.replans, 700)
    }

    fn judge(&mut self, plan: &Plan, step: &Step, evidence: &str) -> (bool, String) {
        let user = format!(
            "Goal: {}\nStep: {}\nDone when: {}\nWhat happened:\n{}\n\nDid this step succeed? Reply JSON \
             {{\"ok\": true|false, \"reason\": \"short\"}}. If the evidence doesn't clearly show it, ok is false.",
            plan.goal,
            step.title,
            step.done_when,
            prefix(evidence, 1500)
        );
        let v = self.llm.call_json("You check whether a step of a plan succeeded. JSON only.", &user, 120);
        match v {
            Some(v) => (
                v.get("ok").and_then(Value::as_bool).unwrap_or(true),
                v.get("reason").and_then(Value::as_str).unwrap_or("").to_string(),
            ),
            None => (true, String::new()), // the judge failing must not fail the step
        }
    }

    fn answer(&mut self, plan: &Plan) -> String {
        let outputs: Vec<String> = plan
            .steps
            .iter()
            .filter(|s| s.status == Status::Done && !s.evidence.is_empty())
            .map(|s| format!("{} → {}", s.title, prefix(&s.evidence, 600)))
            .collect();
        let user = format!(
            "The user's goal: {}\nWhat was done and its output:\n{}\n\nReply JSON {{\"say\": \"1-2 spoken sentences\"}}: \
             answer the goal using ONLY the values above; if it was an action, confirm what was done. No markdown.",
            plan.goal,
            outputs.join("\n")
        );
        self.llm
            .call_json("You report results to the user of a voice assistant. JSON only.", &user, 160)
            .and_then(|v| v.get("say").and_then(Value::as_str).map(String::from))
            .unwrap_or_else(|| "Done.".into())
    }

    fn run_step(&mut self, plan: &Plan, step: &Step) -> StepRun {
        let n = plan.steps.iter().position(|s| s.id == step.id).map(|i| i + 1).unwrap_or(0);
        let mut ctx = format!(
            "{}\n\nYou are doing ONLY step {n}: {}. How: {}. Done when: {}. Do just this step with the tools — \
             not the other steps — then reply done with what you observed.",
            progress(plan),
            step.title,
            if step.how.is_empty() { &step.title } else { &step.how },
            if step.done_when.is_empty() { "the step is done" } else { &step.done_when },
        );
        if !step.note.is_empty() {
            ctx.push_str(&format!("\n{}", step.note));
        }
        let task = if step.kind == Kind::Web { format!("In the browser: {}", step.title) } else { step.title.clone() };
        let quiet = |_: &str| {};
        self.llm.begin_plan_step();
        let reply = self.llm.chat_with_tools_streaming(&task, self.bridge, &quiet, self.cancel, &ctx);
        let log = self.llm.end_plan_step();
        let evidence = format!("{}\nAgent: {}", log.join("\n"), prefix(&reply, 300));
        match self.llm.outcome().clone() {
            ReactOutcome::NeedsConfirm(j) => StepRun::NeedsConfirm(j),
            ReactOutcome::GaveUp => {
                let why = if self.llm.last_tool_result().is_empty() { reply } else { self.llm.last_tool_result().to_string() };
                StepRun::Failed { reason: prefix(&why, 300).to_string() }
            }
            _ if self.cancel.load(Ordering::SeqCst) => StepRun::Failed { reason: "cancelled".into() },
            // The step's last tool call failed — whatever the model says, it isn't done
            _ if is_tool_error(self.llm.last_tool_result()) => {
                StepRun::Failed { reason: prefix(self.llm.last_tool_result(), 300).to_string() }
            }
            _ => StepRun::Done { evidence },
        }
    }
}

pub struct LiveHands<'a> {
    pub bridge: &'a ToolBridge,
    pub on_sentence: &'a dyn Fn(&str),
    pub cancel: &'a AtomicBool,
}

/// ~/.demascas, or $DEMASCAS_HOME (tests use a scratch directory).
pub fn demascas_dir() -> std::path::PathBuf {
    if let Ok(dir) = std::env::var("DEMASCAS_HOME") {
        if !dir.is_empty() {
            return dir.into();
        }
    }
    std::path::PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into())).join(".demascas")
}

pub fn current_plan_path() -> std::path::PathBuf {
    demascas_dir().join("current_plan.json")
}

/// The plan left on disk (to resume after a restart), if it still has work to do.
pub fn load_current_plan() -> Option<Plan> {
    let text = std::fs::read_to_string(current_plan_path()).ok()?;
    let plan = crate::planner::from_json(&serde_json::from_str(&text).ok()?)?;
    plan.steps.iter().any(|s| s.status != Status::Done && s.status != Status::Skipped).then_some(plan)
}

impl Hands for LiveHands<'_> {
    fn tool(&mut self, name: &str, args: &Value) -> String {
        self.bridge.execute(name, args)
    }

    fn say(&mut self, text: &str) {
        (self.on_sentence)(text);
    }

    fn persist(&mut self, plan: Option<&Plan>) {
        let dir = demascas_dir();
        let _ = std::fs::create_dir_all(dir.join("plans"));
        let cur = current_plan_path();
        match plan {
            Some(p) => {
                let _ = std::fs::write(&cur, serde_json::to_string_pretty(&crate::planner::to_json(p)).unwrap_or_default());
            }
            None => {
                // Archive the finished plan, keep the last 20
                if cur.exists() {
                    let _ = std::fs::rename(&cur, dir.join("plans").join(format!("{}.json", self.now())));
                }
                if let Ok(rd) = std::fs::read_dir(dir.join("plans")) {
                    let mut files: Vec<_> = rd.filter_map(|e| e.ok().map(|e| e.path())).collect();
                    files.sort();
                    for old in files.iter().take(files.len().saturating_sub(20)) {
                        let _ = std::fs::remove_file(old);
                    }
                }
            }
        }
    }

    fn cancelled(&self) -> bool {
        self.cancel.load(Ordering::SeqCst)
    }

    fn now(&self) -> u64 {
        SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
    }
}

/// Plan-control voice commands: Some("status" | "continue" | "cancel").
pub fn plan_command(text: &str) -> Option<&'static str> {
    let t = text.to_ascii_lowercase();
    if !t.contains("plan") {
        return None;
    }
    if ["cancel the plan", "stop the plan", "abort the plan", "forget the plan", "drop the plan"].iter().any(|p| t.contains(p)) {
        return Some("cancel");
    }
    if ["continue the plan", "resume the plan", "carry on with the plan", "finish the plan", "complete the plan",
        "continue that plan", "resume that plan", "finish that plan", "complete that plan", "carry on with that plan"].iter().any(|p| t.contains(p)) {
        return Some("continue");
    }
    if ["what's the plan", "what is the plan", "whats the plan", "plan status", "where are we with the plan",
        "read the plan", "how's the plan", "how is the plan"]
        .iter()
        .any(|p| t.contains(p))
    {
        return Some("status");
    }
    None
}

#[cfg(test)]
mod tests {
    use super::plan_command;

    #[test]
    fn plan_commands() {
        assert_eq!(plan_command("what's the plan"), Some("status"));
        assert_eq!(plan_command("Demascus, cancel the plan"), Some("cancel"));
        assert_eq!(plan_command("continue the plan please"), Some("continue"));
        assert_eq!(plan_command("plan a trip to goa"), None);
        assert_eq!(plan_command("you created a plan before, right, I want you to complete that plan"), Some("continue"));
        assert_eq!(plan_command("open youtube"), None);
    }
}
