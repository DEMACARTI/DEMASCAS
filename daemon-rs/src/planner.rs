//! The implementation planner: draft → approve → execute step by step → verify → adapt.
//!
//! Every multi-step task (the multi-step planner, deep-intent tasks, learned web
//! how-tos) runs through this one executor, so they all follow the same rules:
//!   • the plan is validated and repaired in code — it is never "no plan";
//!   • bigger or system-changing plans are read out and approved first;
//!   • only the current step is executed, with the whole plan as context;
//!   • each step is verified before it counts as done;
//!   • a failing step escalates: retry → re-plan → learn online → ask the user;
//!   • budgets (steps, re-plans, time) guarantee it ends — at worst with a question.
//!
//! The logic is pure: the model is behind `Brain`, tools and speech behind `Hands`,
//! so the unit tests below drive it with scripted fakes.

use serde_json::{json, Value};

pub const MAX_STEPS: usize = 10;
pub const MAX_EXECUTIONS: u32 = 12;
pub const MAX_REPLANS: u32 = 3;
pub const MAX_RECHECKS: u32 = 4;
pub const MAX_REVISIONS: u32 = 2;
pub const PLAN_SECONDS: u64 = 15 * 60;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Command,
    Ui,
    Web,
    Answer,
    Manual,
    /// One of DEMASCAS's own tools, called directly (`command` = the tool name, `args` = its arguments):
    /// read tools just run; anything that changes things asks first (core/registry.py effect)
    Tool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Status {
    Pending,
    Active,
    Done,
    Failed,
    Skipped,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Source {
    Planner,
    Howto(String),
    DeepIntent,
    /// A fix list from the system check (core/doctor): approved once as a whole
    Doctor,
    /// Next steps a specialist job suggested (core/specialists), with its job id
    Specialist(String),
    /// A screen task's steps (actuators/screen_task.py): read out and approved once, with its task id
    ScreenTask(String),
}

/// What the plan is waiting for from the user.
#[derive(Clone, Debug, PartialEq)]
pub enum Waiting {
    Nothing,
    Approval,
    Confirm(u8),
    DeadEnd(u8),
    Manual(u8),
}

#[derive(Clone, Debug)]
pub struct Step {
    pub id: u8,
    pub title: String,
    pub how: String,
    pub kind: Kind,
    pub command: Option<String>,
    pub done_when: String,
    pub depends_on: Vec<u8>,
    pub status: Status,
    pub attempts: u8,
    pub evidence: String,
    pub note: String, // failure hint for the next attempt / why it was skipped
    pub retried: bool,
    pub replanned: bool,
    pub learned: bool,
    pub from_web: bool,
    /// In the plan the user approved (system-check fix lists run these without re-asking)
    pub approved: bool,
    /// Arguments of a tool step (Null for other kinds)
    pub args: Value,
    /// What code says this step risks (core/safety/guard.py::step_risk): read | undoable | password |
    /// irreversible | external | refused — "" until checked
    pub risk: String,
}

#[derive(Clone, Debug)]
pub struct Plan {
    pub goal: String,
    pub source: Source,
    pub steps: Vec<Step>,
    pub replans: u32,
    pub rechecks: u32,
    pub executions: u32,
    pub revisions: u32,
    pub started: u64,
    pub waiting: Waiting,
    /// The troubleshooter's investigation this fix came from: told whether it worked
    pub case_id: String,
    /// The learned strategy this plan follows (core/strategies.py): told whether it worked again
    pub strategy: String,
    /// The user said yes to the read-out: steps run without asking again (code's safety gate still applies)
    pub approved: bool,
}

/// The result of running one ui/web step through the tool-calling agent.
pub enum StepRun {
    Done { evidence: String },
    Failed { reason: String },
    NeedsConfirm(Value),
}

/// The model's side of planning.
pub trait Brain {
    fn draft(&mut self, goal: &str) -> Option<Value>;
    fn repair(&mut self, goal: &str, errors: &[String]) -> Option<Value>;
    fn revise(&mut self, plan: &Plan, feedback: &str) -> Option<Value>;
    /// The steps still to do, given what happened (`failure` empty = re-check after output).
    fn replan(&mut self, plan: &Plan, failure: &str) -> Option<Value>;
    fn judge(&mut self, plan: &Plan, step: &Step, evidence: &str) -> (bool, String);
    fn answer(&mut self, plan: &Plan) -> String;
    fn run_step(&mut self, plan: &Plan, step: &Step) -> StepRun;
}

/// Tools, speech, persistence, cancellation and time.
pub trait Hands {
    fn tool(&mut self, name: &str, args: &Value) -> String;
    fn say(&mut self, text: &str);
    /// Save the plan (None = the plan is over: archive it).
    fn persist(&mut self, plan: Option<&Plan>);
    fn cancelled(&self) -> bool;
    fn now(&self) -> u64;
}

/// What the daemon must do next.
#[derive(Debug)]
pub enum PlanEvent {
    Done(String),
    AskApproval,
    AskConfirm(Value),
    AskDeadEnd,
    AskManual,
}

// ── Building plans ────────────────────────────────────────────────────

fn kind_of(s: &str) -> Kind {
    match s.trim().to_ascii_lowercase().as_str() {
        "command" | "terminal" | "shell" | "bash" | "run_command" => Kind::Command,
        "web" | "browser" | "website" => Kind::Web,
        "answer" | "reply" | "respond" | "tell" | "say" | "report" | "summary" | "summarize" => Kind::Answer,
        "manual" | "user" | "human" => Kind::Manual,
        "tool" | "demascas_tool" => Kind::Tool,
        _ => Kind::Ui,
    }
}

fn str_field(v: &Value, keys: &[&str]) -> String {
    keys.iter()
        .find_map(|k| v.get(*k).and_then(Value::as_str))
        .unwrap_or("")
        .trim()
        .to_string()
}

/// Validate a model reply (`{"steps":[…]}` or a bare array) into steps, plus what was wrong.
/// Fixable problems are fixed; anything that needed fixing is reported for a repair round.
pub fn validate(v: &Value) -> (Vec<Step>, Vec<String>) {
    let mut errors = Vec::new();
    let items: Vec<Value> = v
        .get("steps")
        .or(Some(v))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    if items.is_empty() {
        return (Vec::new(), vec!["no steps".into()]);
    }
    if items.len() > MAX_STEPS {
        errors.push(format!("{} steps — at most {MAX_STEPS}", items.len()));
    }
    let mut steps: Vec<Step> = Vec::new();
    let mut id_map: Vec<(i64, u8)> = Vec::new(); // model's id → ours
    for (i, item) in items.iter().take(MAX_STEPS).enumerate() {
        let item = if let Some(s) = item.as_str() { json!({"title": s}) } else { item.clone() };
        let title = str_field(&item, &["title", "text", "step", "description", "name"]);
        if title.is_empty() {
            errors.push(format!("step {} has no title", i + 1));
            continue;
        }
        if steps.iter().any(|s| s.title.eq_ignore_ascii_case(&title)) {
            errors.push(format!("step {} repeats \"{title}\"", i + 1));
            continue;
        }
        let mut kind = kind_of(&str_field(&item, &["kind", "type"]));
        let mut command = Some(str_field(&item, &["command", "cmd"])).filter(|c| !c.is_empty());
        if kind == Kind::Command && command.is_none() {
            errors.push(format!("step {} is a command step without a command", i + 1));
            kind = Kind::Ui;
        }
        let mut args = Value::Null;
        if kind == Kind::Tool {
            let tool = str_field(&item, &["tool", "tool_name"]);
            if tool.is_empty() {
                errors.push(format!("step {} is a tool step without a tool name", i + 1));
                kind = Kind::Ui;
            } else {
                command = Some(tool);
                args = item.get("args").cloned().filter(Value::is_object).unwrap_or_else(|| json!({}));
            }
        }
        match kind {
            // An answer is written from earlier outputs — a command here would "print" invented values
            Kind::Answer | Kind::Manual => command = None,
            Kind::Ui | Kind::Web if command.is_some() => kind = Kind::Command,
            _ => {}
        }
        let id = steps.len() as u8 + 1;
        let model_id = item.get("id").and_then(Value::as_i64).unwrap_or(i as i64 + 1);
        id_map.push((model_id, id));
        let mut depends_on = Vec::new();
        for d in item.get("depends_on").and_then(Value::as_array).cloned().unwrap_or_default() {
            match d.as_i64().and_then(|d| id_map.iter().find(|(m, _)| *m == d).map(|(_, o)| *o)) {
                Some(dep) if dep < id => depends_on.push(dep),
                _ => errors.push(format!("step {id} depends on a step that doesn't come before it")),
            }
        }
        steps.push(Step {
            id,
            how: str_field(&item, &["how", "detail", "details", "action"]),
            title,
            kind,
            command,
            done_when: str_field(&item, &["done_when", "success", "verify", "check"]),
            depends_on,
            status: Status::Pending,
            attempts: 0,
            evidence: String::new(),
            note: String::new(),
            retried: false,
            replanned: false,
            learned: false,
            from_web: false,
            approved: false,
            args,
            risk: String::new(),
        });
    }
    if steps.is_empty() && errors.is_empty() {
        errors.push("no usable steps".into());
    }
    (steps, errors)
}

fn new_plan(goal: &str, source: Source, steps: Vec<Step>, now: u64) -> Plan {
    Plan {
        goal: goal.to_string(),
        source,
        steps,
        replans: 0,
        rechecks: 0,
        executions: 0,
        revisions: 0,
        started: now,
        waiting: Waiting::Nothing,
        case_id: String::new(),
        strategy: String::new(),
        approved: false,
    }
}

fn single_step(goal: &str) -> Vec<Step> {
    validate(&json!([{"title": goal, "how": goal, "kind": "ui"}])).0
}

/// Draft a plan for `goal`. Never returns an empty plan: bad drafts get one repair
/// round, and if that fails too the whole goal becomes a single step.
pub fn draft(goal: &str, brain: &mut dyn Brain, hands: &mut dyn Hands) -> Plan {
    let first = brain.draft(goal);
    // a learned strategy the brain chose to follow (core/strategies.py) — told later whether it worked again
    let strategy = first.as_ref().and_then(|v| v.get("strategy")).and_then(Value::as_str).unwrap_or("").to_string();
    let (steps, errors) = first.map(|v| validate(&v)).unwrap_or((Vec::new(), vec!["no JSON".into()]));
    let steps = if errors.is_empty() {
        steps
    } else {
        println!("[🗺️ PLAN] Draft problems: {} — repairing", errors.join("; "));
        let (fixed, errs2) = brain.repair(goal, &errors).map(|v| validate(&v)).unwrap_or((Vec::new(), vec![]));
        if !fixed.is_empty() && errs2.is_empty() {
            fixed
        } else if !steps.is_empty() {
            steps // the code-fixed first draft is still usable
        } else if !fixed.is_empty() {
            fixed
        } else {
            println!("[🗺️ PLAN] No usable plan — doing it as one step");
            single_step(goal)
        }
    };
    let mut plan = new_plan(goal, Source::Planner, steps, hands.now());
    plan.strategy = strategy;
    plan
}

/// A plan from steps someone else wrote (a learned how-to, a deep-intent plan).
pub fn from_steps(goal: &str, source: Source, steps: &[Value], now: u64) -> Plan {
    let (mut s, _) = validate(&Value::Array(steps.to_vec()));
    if s.is_empty() {
        s = single_step(goal);
    }
    if matches!(source, Source::Howto(_)) {
        for st in &mut s {
            st.from_web = true;
        }
    }
    new_plan(goal, source, s, now)
}

// ── Reading the plan out ──────────────────────────────────────────────

fn number_word(n: usize) -> String {
    const W: [&str; 11] = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"];
    W.get(n).map(|w| w.to_string()).unwrap_or_else(|| n.to_string())
}

pub fn checklist(plan: &Plan) -> String {
    plan.steps
        .iter()
        .enumerate()
        .map(|(i, s)| {
            let mark = match s.status {
                Status::Done => "[x]",
                Status::Active => "[>]",
                Status::Failed => "[!]",
                Status::Skipped => "[-]",
                Status::Pending => "[ ]",
            };
            let cmd = s.command.as_deref().map(|c| format!("  `{c}`")).unwrap_or_default();
            format!("{mark} {}. {}{cmd}", i + 1, s.title)
        })
        .collect::<Vec<_>>()
        .join("\n")
}

pub fn approval_speech(plan: &Plan) -> String {
    let n = plan.steps.len();
    let parts: Vec<String> = plan
        .steps
        .iter()
        .enumerate()
        .map(|(i, s)| format!("{}, {}", number_word(i + 1), s.title.trim_end_matches('.')))
        .collect();
    format!(
        "I'll do this in {} step{}: {}.{} Shall I go ahead?",
        number_word(n),
        if n == 1 { "" } else { "s" },
        parts.join("; "),
        risk_notes(plan)
    )
}

pub fn status_speech(plan: &Plan) -> String {
    let done = plan.steps.iter().filter(|s| s.status == Status::Done).count();
    let next = plan.steps.iter().position(|s| matches!(s.status, Status::Pending | Status::Active | Status::Failed));
    let mut out = format!("The plan is to {}. {} of {} steps done.", plan.goal.trim_end_matches('.'), done, plan.steps.len());
    if let Some(i) = next {
        out.push_str(&format!(" Next is step {}: {}.", i + 1, plan.steps[i].title.trim_end_matches('.')));
    }
    out
}

const CHANGING: &[&str] = &[
    "delete", "remove", "send", "submit", "install", "uninstall", "buy", "purchase", "pay", "overwrite",
    "format", "erase", "move", "rename", "post", "publish", "shut", "restart", "kill", "create", "write",
    "edit", "modify", "change", "replace", "save",
];

/// Plans with 3+ steps that act, or anything that changes the system, are read out for approval
/// first. ("Tell the user" answer steps don't act, so they don't count.)
/// Plans the user approved as a whole before they started (a system-check fix list, a screen task's steps):
/// their approved commands/tools run without asking again.
fn approved_as_a_whole(source: &Source) -> bool {
    matches!(source, Source::Doctor | Source::ScreenTask(_))
}

pub fn needs_approval(plan: &Plan, hands: &mut dyn Hands) -> bool {
    // read out and approved already (a screen task's "Shall I go ahead?" was answered yes)
    if approved_as_a_whole(&plan.source) && plan.steps.iter().all(|s| s.approved || s.kind == Kind::Answer) {
        return false;
    }
    let live = || plan.steps.iter().filter(|s| s.status == Status::Pending);
    // code checked every step: a plan that only finds, reads and answers just runs ("check my WhatsApp")
    if live().all(|s| !s.risk.is_empty()) {
        return live().any(|s| !matches!(s.risk.as_str(), "read" | "") && s.kind != Kind::Answer);
    }
    if plan.steps.iter().filter(|s| s.kind != Kind::Answer).count() >= 3 {
        return true;
    }
    plan.steps.iter().any(|s| match s.kind {
        Kind::Command => {
            let cmd = s.command.as_deref().unwrap_or("");
            hands.tool("classify_command", &json!({"command": cmd})).trim() != "read_only"
        }
        Kind::Ui | Kind::Web => {
            let t = format!("{} {}", s.title, s.how).to_ascii_lowercase();
            CHANGING.iter().any(|w| t.split(|c: char| !c.is_alphanumeric()).any(|x| x == *w))
        }
        Kind::Tool => {
            let name = s.command.as_deref().unwrap_or("");
            hands.tool("tool_effect", &json!({"name": name})).trim() != "read"
        }
        _ => false,
    })
}

// ── Yes / no / skip ───────────────────────────────────────────────────

fn words(text: &str) -> Vec<String> {
    text.to_ascii_lowercase()
        .split(|c: char| !(c.is_alphanumeric() || c == '\''))
        .filter(|w| !w.is_empty())
        .map(String::from)
        .collect()
}

/// Some(true) yes, Some(false) no, None = neither (free-form feedback).
pub fn yes_no(text: &str) -> Option<bool> {
    let w = words(text);
    let t = w.join(" ");
    const NO: &[&str] = &["no", "nope", "nah", "don't", "dont", "cancel", "stop", "never", "abort"];
    const YES: &[&str] = &[
        "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "proceed", "confirm", "alright", "absolutely", "please",
    ];
    if w.iter().any(|x| NO.contains(&x.as_str())) || t.contains("not now") || t.contains("never mind") {
        // "no, skip step 2 instead" is feedback, not a flat no
        if w.len() > 3 && !t.starts_with("no stop") && !w.iter().any(|x| x == "cancel" || x == "stop" || x == "abort") {
            return None;
        }
        return Some(false);
    }
    if w.iter().any(|x| YES.contains(&x.as_str()))
        || ["go ahead", "do it", "go for it", "sounds good", "looks good", "carry on", "start"].iter().any(|p| t.contains(p))
    {
        return if w.len() <= 6 { Some(true) } else { None };
    }
    None
}

// ── Executing ─────────────────────────────────────────────────────────

fn idx_of(plan: &Plan, id: u8) -> Option<usize> {
    plan.steps.iter().position(|s| s.id == id)
}

fn is_error(result: &str) -> bool {
    result.contains("[-]") || result.trim().is_empty()
}

fn trimmed(s: &str, n: usize) -> String {
    if s.chars().count() <= n {
        s.to_string()
    } else {
        let head: String = s.chars().take(n).collect();
        format!("{head}…")
    }
}

/// The next runnable step; steps whose dependencies failed or were skipped are skipped too.
fn next_step(plan: &mut Plan) -> Option<usize> {
    loop {
        let mut changed = false;
        for i in 0..plan.steps.len() {
            if plan.steps[i].status != Status::Pending {
                continue;
            }
            let deps = plan.steps[i].depends_on.clone();
            let blocked = deps.iter().find(|d| {
                idx_of(plan, **d).is_some_and(|j| matches!(plan.steps[j].status, Status::Skipped | Status::Failed))
            });
            if let Some(d) = blocked {
                plan.steps[i].status = Status::Skipped;
                plan.steps[i].note = format!("skipped because step {d} didn't happen");
                changed = true;
                continue;
            }
            let ready = deps.iter().all(|d| idx_of(plan, *d).is_none_or(|j| plan.steps[j].status == Status::Done));
            if ready {
                return Some(i);
            }
        }
        if !changed {
            return None;
        }
    }
}

/// Replace every step that isn't done (or skipped) with `v`'s steps.
/// Returns false (plan unchanged) when `v` has no usable steps.
fn apply_remaining(plan: &mut Plan, v: &Value) -> bool {
    let (new, _) = validate(v);
    if new.is_empty() {
        return false;
    }
    plan.steps.retain(|s| matches!(s.status, Status::Done | Status::Skipped));
    let base = plan.steps.iter().map(|s| s.id).max().unwrap_or(0);
    for mut s in new {
        s.id += base;
        s.depends_on = s.depends_on.iter().map(|d| d + base).collect();
        plan.steps.push(s);
    }
    true
}

enum Outcome {
    Done(String),
    Fail(String),
    Pause(Value),
    Ask(PlanEvent),
}

/// May this step run without asking? The one "yes" covers every step that was read out (its risks named); a step
/// added later (re-plan, lookup) only when code says it can be undone. Refused steps never get here.
fn runs_without_asking(plan: &Plan, step: &Step) -> bool {
    let read_out = step.approved && (plan.approved || approved_as_a_whole(&plan.source));
    read_out || (plan.approved && matches!(step.risk.as_str(), "read" | "undoable"))
}

fn execute_step(plan: &mut Plan, i: usize, brain: &mut dyn Brain, hands: &mut dyn Hands) -> Outcome {
    assess_risks(plan, hands); // steps a re-plan added are checked here, before they run
    let step = plan.steps[i].clone();
    if step.risk == "refused" {
        // code's safety gate: never run, whatever was approved
        let why = if step.note.is_empty() { "it isn't safe".to_string() } else { step.note.clone() };
        hands.say(&format!("I won't do that step: {}", why.trim_end_matches('.')));
        return Outcome::Fail(format!("refused for safety: {why}"));
    }
    match step.kind {
        Kind::Command => {
            let cmd = step.command.clone().unwrap_or_default();
            // After the one "yes" the plan's commands run without asking again (an irreversible one only if it was
            // read out as such). Refusals, protected things and sudo-in-a-terminal apply either way.
            let pre_approved = runs_without_asking(plan, &step);
            let tool = if pre_approved { "run_command_confirmed" } else { "run_command" };
            let irreversible_ok = pre_approved && step.approved && step.risk == "irreversible";
            // the plan id lets "undo the plan" find every change this plan made (core/safety)
            let res = hands.tool(tool, &json!({"command": cmd, "reason": step.title, "origin": "plan",
                                               "plan_id": plan.started.to_string(),
                                               "irreversible_ok": irreversible_ok}));
            if let Some(p) = serde_json::from_str::<Value>(&res)
                .ok()
                .filter(|j| j.get("status").and_then(Value::as_str) == Some("pending_confirmation"))
            {
                return Outcome::Pause(p);
            }
            if is_error(&res) {
                Outcome::Fail(trimmed(res.trim_start_matches("[-]").trim(), 300))
            } else {
                Outcome::Done(res)
            }
        }
        Kind::Tool => {
            let name = step.command.clone().unwrap_or_default();
            let effect = hands.tool("tool_effect", &json!({"name": name}));
            let effect = effect.trim();
            if effect == "unknown" || effect.starts_with("[-]") {
                return Outcome::Fail(format!("there's no DEMASCAS tool called {name}"));
            }
            let pre_approved = runs_without_asking(plan, &step);
            if effect != "read" && !pre_approved {
                // changes something: ask, then the daemon runs it and on_confirm_result carries on
                return Outcome::Pause(json!({
                    "status": "pending_confirmation",
                    "confirm_speech": format!("Shall I {}?", step.title.trim_end_matches('.').to_lowercase()),
                    "pending_tool": name, "pending_args": step.args,
                }));
            }
            let res = hands.tool(&name, &step.args);
            if is_error(&res) {
                return Outcome::Fail(trimmed(res.trim_start_matches("[-]").trim(), 300));
            }
            // these check their own result in code (opened and ready / read and fact-checked): a model judge
            // only second-guesses them ("Brave was opened instead of Spotify" — Spotify IS a Brave tab)
            const SELF_CHECKED: &[&str] = &["ensure_open", "answer_from_screen", "locate"];
            if !step.done_when.is_empty() && !SELF_CHECKED.contains(&name.as_str()) {
                let (ok, why) = brain.judge(plan, &step, &res);
                if !ok {
                    return Outcome::Fail(format!("not done yet: {why}"));
                }
            }
            Outcome::Done(res)
        }
        Kind::Answer => Outcome::Done(String::new()), // composed from all evidence at the end
        Kind::Manual => {
            plan.waiting = Waiting::Manual(step.id);
            hands.say(&format!("Please {}, and tell me when you're done.", step.title.trim_end_matches('.')));
            Outcome::Ask(PlanEvent::AskManual)
        }
        Kind::Ui | Kind::Web => match brain.run_step(plan, &step) {
            StepRun::NeedsConfirm(j) => Outcome::Pause(j),
            StepRun::Failed { reason } => Outcome::Fail(reason),
            StepRun::Done { evidence } => {
                if !step.done_when.is_empty() {
                    let (ok, why) = brain.judge(plan, &step, &evidence);
                    if !ok {
                        return Outcome::Fail(format!("not done yet: {why}"));
                    }
                }
                Outcome::Done(evidence)
            }
        },
    }
}

/// After a command's output, check the rest of the plan still fits (early "finish" is ignored).
fn recheck_after_output(plan: &mut Plan, brain: &mut dyn Brain) {
    let remaining = plan.steps.iter().any(|s| s.status == Status::Pending);
    if !remaining || plan.rechecks >= MAX_RECHECKS {
        return;
    }
    plan.rechecks += 1;
    if let Some(v) = brain.replan(plan, "") {
        // The approved plan is a contract: a re-check may adjust the remaining steps, but not
        // drop approved ones or bring back ones the user removed. (Failures re-plan separately.)
        let acting = |steps: &[Step]| steps.iter().filter(|s| s.kind != Kind::Answer).count();
        let left: Vec<Step> = plan.steps.iter().filter(|s| s.status == Status::Pending).cloned().collect();
        let (proposed, _) = validate(&v);
        if acting(&proposed) != acting(&left) {
            println!("[🗺️ PLAN] Re-check tried to add or drop steps — keeping the approved plan");
            return;
        }
        if apply_remaining(plan, &v) {
            println!("[🗺️ PLAN] Adjusted after output:\n{}", checklist(plan));
        } else {
            println!("[🗺️ PLAN] Re-check kept the plan (an early finish is ignored)");
        }
    }
}

fn mark_done(plan: &mut Plan, i: usize, evidence: String, brain: &mut dyn Brain) {
    let was_command = plan.steps[i].kind == Kind::Command;
    plan.steps[i].status = Status::Done;
    plan.steps[i].evidence = trimmed(&evidence, 1200);
    plan.steps[i].note.clear();
    if was_command {
        recheck_after_output(plan, brain);
    }
}

/// Retry → re-plan → learn online → ask the user. Some(event) = the plan waits for the user.
fn escalate(plan: &mut Plan, i: usize, reason: &str, brain: &mut dyn Brain, hands: &mut dyn Hands) -> Option<PlanEvent> {
    println!("[🗺️ PLAN] Step {} failed: {reason}", i + 1);
    let step = plan.steps[i].clone();
    if !step.retried {
        let s = &mut plan.steps[i];
        s.retried = true;
        s.status = Status::Pending;
        s.note = format!("The previous attempt failed: {reason}. Try a different approach.");
        return None;
    }
    if !step.replanned && plan.replans < MAX_REPLANS {
        plan.steps[i].replanned = true;
        plan.replans += 1;
        plan.steps[i].status = Status::Failed;
        let failure = format!("Step {} ({}) failed: {reason}", i + 1, step.title);
        if let Some(v) = brain.replan(plan, &failure) {
            if apply_remaining(plan, &v) {
                // The new steps ARE the different approach — no blind retry of them
                for st in plan.steps.iter_mut().filter(|st| st.status == Status::Pending) {
                    st.retried = true;
                }
                println!("[🗺️ PLAN] Re-planned:\n{}", checklist(plan));
                return None;
            }
        }
    }
    if !step.learned && !step.from_web {
        plan.steps[i].learned = true;
        let res = hands.tool("learn_how_to", &json!({"task": step.title, "context": plan.goal}));
        let learned = serde_json::from_str::<Value>(&res).ok().and_then(|j| j.get("steps").cloned());
        if let Some(steps) = learned {
            let (mut web, _) = validate(&steps);
            if !web.is_empty() {
                let base = plan.steps.iter().map(|s| s.id).max().unwrap_or(0);
                for s in &mut web {
                    s.id += base;
                    s.depends_on = s.depends_on.iter().map(|d| d + base).collect();
                    s.from_web = true;
                }
                plan.steps.splice(i..=i, web);
                println!("[🗺️ PLAN] Learned online:\n{}", checklist(plan));
                return None;
            }
        }
    }
    // Dead end — ask the user
    let i = idx_of(plan, step.id).unwrap_or(i.min(plan.steps.len().saturating_sub(1)));
    if let Some(s) = plan.steps.get_mut(i) {
        s.status = Status::Failed;
        s.note = reason.to_string();
    }
    plan.waiting = Waiting::DeadEnd(step.id);
    hands.say(&format!(
        "I'm stuck on step {}, {}: {}. Should I skip it, try something else, or stop?",
        i + 1,
        step.title.trim_end_matches('.'),
        trimmed(reason, 160)
    ));
    Some(PlanEvent::AskDeadEnd)
}

/// A budget ran out — that's a dead end too: the user decides.
fn budget_dead_end(plan: &mut Plan, i: usize, why: &str, hands: &mut dyn Hands) -> PlanEvent {
    let id = plan.steps[i].id;
    plan.steps[i].status = Status::Failed;
    plan.steps[i].note = why.to_string();
    plan.waiting = Waiting::DeadEnd(id);
    hands.say(&format!(
        "{why}, and step {} isn't finished: {}. Should I skip it, try something else, or stop?",
        i + 1,
        plan.steps[i].title.trim_end_matches('.')
    ));
    PlanEvent::AskDeadEnd
}

/// Run the plan from wherever it is until it finishes or needs the user.
pub fn run(plan: &mut Plan, brain: &mut dyn Brain, hands: &mut dyn Hands) -> PlanEvent {
    plan.waiting = Waiting::Nothing;
    loop {
        hands.persist(Some(plan));
        if hands.cancelled() {
            return finish(plan, brain, hands, Some("Stopped."));
        }
        let Some(i) = next_step(plan) else {
            return finish(plan, brain, hands, None);
        };
        if hands.now().saturating_sub(plan.started) > PLAN_SECONDS {
            return budget_dead_end(plan, i, "This has taken over 15 minutes", hands);
        }
        if plan.executions >= MAX_EXECUTIONS {
            return budget_dead_end(plan, i, &format!("I've already taken {MAX_EXECUTIONS} steps"), hands);
        }
        plan.executions += 1;
        plan.steps[i].status = Status::Active;
        plan.steps[i].attempts += 1;
        println!("[🗺️ PLAN] Step {}/{}:\n{}", i + 1, plan.steps.len(), checklist(plan));
        match execute_step(plan, i, brain, hands) {
            Outcome::Done(evidence) => mark_done(plan, i, evidence, brain),
            Outcome::Pause(p) => {
                plan.waiting = Waiting::Confirm(plan.steps[i].id);
                hands.persist(Some(plan));
                return PlanEvent::AskConfirm(p);
            }
            Outcome::Ask(ev) => {
                hands.persist(Some(plan));
                return ev;
            }
            Outcome::Fail(reason) => {
                if let Some(ev) = escalate(plan, i, &reason, brain, hands) {
                    hands.persist(Some(plan));
                    return ev;
                }
            }
        }
    }
}

/// Fix steps the model got structurally wrong before anyone sees the plan:
/// a "command" whose program doesn't exist (often a DEMASCAS tool name) becomes an agent step.
pub fn sanity_pass(plan: &mut Plan, hands: &mut dyn Hands) {
    for s in plan.steps.iter_mut().filter(|s| s.kind == Kind::Command && s.status == Status::Pending) {
        let cmd = s.command.clone().unwrap_or_default();
        if hands.tool("classify_command", &json!({"command": cmd})).trim() == "not_a_program" {
            println!("[🗺️ PLAN] `{cmd}` isn't a program — step {} becomes an agent step", s.id);
            if s.how.is_empty() {
                s.how = cmd.clone();
            }
            s.kind = Kind::Ui;
            s.command = None;
        }
    }
}

/// Start a fresh plan: ask for approval first when it's big or changes things.
/// Ask code (core/safety/guard.py::plan_risks) what each unchecked step risks. Refused steps are skipped now.
fn assess_risks(plan: &mut Plan, hands: &mut dyn Hands) {
    let idx: Vec<usize> = (0..plan.steps.len())
        .filter(|&i| plan.steps[i].risk.is_empty() && matches!(plan.steps[i].status, Status::Pending | Status::Active))
        .collect();
    if idx.is_empty() {
        return;
    }
    let list: Vec<Value> = idx
        .iter()
        .map(|&i| {
            let s = &plan.steps[i];
            json!({"kind": kind_str(s.kind), "title": s.title, "how": s.how, "command": s.command,
                   "tool": if s.kind == Kind::Tool { s.command.clone() } else { None }})
        })
        .collect();
    let res = hands.tool("plan_risks", &json!({"steps": Value::Array(list).to_string()}));
    let risks = serde_json::from_str::<Vec<Value>>(&res).unwrap_or_default();
    if risks.len() != idx.len() {
        return; // no answer from the safety check: steps keep asking the old way (classify per step)
    }
    for (k, &i) in idx.iter().enumerate() {
        let r = risks.get(k).cloned().unwrap_or(Value::Null);
        let risk = r.get("risk").and_then(Value::as_str).unwrap_or("undoable").to_string();
        let say = r.get("say").and_then(Value::as_str).unwrap_or("").to_string();
        if risk == "refused" {
            println!("[🛡️ PLAN] refused step {}: {say}", plan.steps[i].id);
            if plan.steps[i].status == Status::Pending {
                plan.steps[i].status = Status::Skipped; // before the read-out; a running one fails in execute_step
            }
            plan.steps[i].note = say;
        }
        plan.steps[i].risk = risk;
    }
}

/// What the read-out must say about the risks (code's wording), before the one "yes".
fn risk_notes(plan: &Plan) -> String {
    let mut notes = Vec::new();
    for (i, s) in plan.steps.iter().enumerate() {
        let n = number_word(i + 1);
        match s.risk.as_str() {
            "irreversible" => notes.push(format!("step {n} can't be undone")),
            "external" => notes.push(format!("step {n} sends something, which can't be taken back")),
            "password" => notes.push(format!("step {n} needs your password")),
            "refused" => notes.push(format!("I'll skip step {n}, it isn't safe")),
            _ => {}
        }
    }
    if notes.is_empty() {
        String::new()
    } else {
        let mut t = notes.join("; ");
        if let Some(c) = t.get(0..1) {
            t = c.to_uppercase() + &t[1..];
        }
        format!(" {t}.")
    }
}

pub fn start(plan: &mut Plan, brain: &mut dyn Brain, hands: &mut dyn Hands) -> PlanEvent {
    sanity_pass(plan, hands);
    assess_risks(plan, hands);
    println!("[🗺️ PLAN] {}\n{}", plan.goal, checklist(plan));
    if needs_approval(plan, hands) {
        plan.waiting = Waiting::Approval;
        hands.persist(Some(plan));
        hands.say(&approval_speech(plan));
        return PlanEvent::AskApproval;
    }
    run(plan, brain, hands)
}

/// The user answered "Shall I go ahead?": yes runs it, no drops it, anything else revises it.
pub fn on_approval_reply(plan: &mut Plan, reply: &str, brain: &mut dyn Brain, hands: &mut dyn Hands) -> PlanEvent {
    match yes_no(reply) {
        Some(true) => {
            // What was read out (risks named) is what's approved. From now on steps run without asking; ones a
            // re-plan adds run too when code says they can be undone — otherwise they ask once.
            plan.approved = true;
            for s in plan.steps.iter_mut().filter(|s| s.status == Status::Pending) {
                s.approved = true;
            }
            run(plan, brain, hands)
        }
        Some(false) => {
            plan.waiting = Waiting::Nothing;
            hands.persist(None);
            let msg = "Okay, I won't do it.".to_string();
            hands.say(&msg);
            PlanEvent::Done(msg)
        }
        None if reply.trim().is_empty() => {
            hands.persist(None);
            let msg = "No answer, so I won't start.".to_string();
            hands.say(&msg);
            PlanEvent::Done(msg)
        }
        None => {
            if plan.revisions < MAX_REVISIONS {
                plan.revisions += 1;
                if let Some(v) = brain.revise(plan, reply) {
                    let (steps, _) = validate(&v);
                    if !steps.is_empty() {
                        plan.steps = steps;
                    }
                }
                println!("[🗺️ PLAN] Revised:\n{}", checklist(plan));
                hands.say(&approval_speech(plan));
            } else {
                hands.say("I'll keep the plan as it is. Shall I go ahead?");
            }
            plan.waiting = Waiting::Approval;
            hands.persist(Some(plan));
            PlanEvent::AskApproval
        }
    }
}

/// A command the plan paused on was approved (Some(result)) or refused (None).
pub fn on_confirm_result(
    plan: &mut Plan,
    result: Option<&str>,
    brain: &mut dyn Brain,
    hands: &mut dyn Hands,
) -> PlanEvent {
    let Waiting::Confirm(id) = plan.waiting.clone() else {
        return run(plan, brain, hands);
    };
    let Some(i) = idx_of(plan, id) else {
        return run(plan, brain, hands);
    };
    match result {
        None => finish(plan, brain, hands, Some("Okay, I didn't run it. Stopping there.")),
        Some(r) if is_error(r) => {
            plan.waiting = Waiting::Nothing;
            if let Some(ev) = escalate(plan, i, &trimmed(r.trim_start_matches("[-]").trim(), 300), brain, hands) {
                return ev;
            }
            run(plan, brain, hands)
        }
        Some(r) => {
            plan.waiting = Waiting::Nothing;
            mark_done(plan, i, r.to_string(), brain);
            run(plan, brain, hands)
        }
    }
}

/// The user said "skip it" when asked to approve a command: skip just that step and carry on.
pub fn on_confirm_skipped(plan: &mut Plan, brain: &mut dyn Brain, hands: &mut dyn Hands) -> PlanEvent {
    if let Waiting::Confirm(id) = plan.waiting.clone() {
        if let Some(i) = idx_of(plan, id) {
            plan.steps[i].status = Status::Skipped;
            plan.steps[i].note = "skipped at your request".into();
        }
    }
    run(plan, brain, hands)
}

/// The user answered "skip it, try something else, or stop?".
pub fn on_dead_end_reply(plan: &mut Plan, reply: &str, brain: &mut dyn Brain, hands: &mut dyn Hands) -> PlanEvent {
    let Waiting::DeadEnd(id) = plan.waiting.clone() else {
        return run(plan, brain, hands);
    };
    let w = words(reply);
    let i = idx_of(plan, id).unwrap_or(0);
    if w.is_empty() || w.iter().any(|x| matches!(x.as_str(), "stop" | "cancel" | "abort" | "quit")) {
        return finish(plan, brain, hands, Some("Okay, I stopped the plan."));
    }
    if w.iter().any(|x| matches!(x.as_str(), "skip" | "next" | "ignore")) {
        plan.steps[i].status = Status::Skipped;
        plan.steps[i].note = "skipped at your request".into();
        // Budgets were the reason? Give the rest of the plan room again
        plan.executions = plan.executions.min(MAX_EXECUTIONS - 1);
        return run(plan, brain, hands);
    }
    // "try X instead" — the user's suggestion becomes how to do the step
    let s = &mut plan.steps[i];
    s.how = reply.trim().to_string();
    s.note = format!("The user suggested: {}", reply.trim());
    s.status = Status::Pending;
    s.retried = false;
    plan.executions = plan.executions.min(MAX_EXECUTIONS - 1);
    run(plan, brain, hands)
}

/// The user answered a manual step ("done" / "skip" / "stop").
pub fn on_manual_reply(plan: &mut Plan, reply: &str, brain: &mut dyn Brain, hands: &mut dyn Hands) -> PlanEvent {
    let Waiting::Manual(id) = plan.waiting.clone() else {
        return run(plan, brain, hands);
    };
    let i = idx_of(plan, id).unwrap_or(0);
    let w = words(reply);
    if w.iter().any(|x| matches!(x.as_str(), "stop" | "cancel" | "abort")) || w.is_empty() {
        return finish(plan, brain, hands, Some("Okay, I stopped the plan."));
    }
    if w.iter().any(|x| x == "skip") {
        plan.steps[i].status = Status::Skipped;
        plan.steps[i].note = "skipped at your request".into();
    } else if w.iter().any(|x| matches!(x.as_str(), "done" | "finished" | "yes" | "ok" | "okay" | "did")) {
        plan.steps[i].status = Status::Done;
        plan.steps[i].evidence = "the user did this step".into();
    } else {
        hands.say(&format!("Tell me when you've done it: {}. Or say skip, or stop.", plan.steps[i].title));
        return PlanEvent::AskManual;
    }
    run(plan, brain, hands)
}

/// Did the finished steps achieve the request itself (not only their own checks)? A user's "yes" on a
/// manual step says the step was done, not that it was the right step.
fn goal_met(plan: &Plan, brain: &mut dyn Brain) -> (bool, String) {
    let evidence: Vec<String> = plan
        .steps
        .iter()
        .map(|s| format!("{}. {} [{}]: {}", s.id, s.title, kind_str(s.kind), trimmed(&s.evidence, 400)))
        .collect();
    let check = Step {
        id: 0,
        title: "The whole request".into(),
        how: String::new(),
        kind: Kind::Answer,
        command: None,
        done_when: format!("The user's request is fully achieved by these steps — not just related to it: \"{}\"",
                           plan.goal),
        depends_on: vec![],
        status: Status::Pending,
        attempts: 0,
        evidence: String::new(),
        note: String::new(),
        retried: false,
        replanned: false,
        learned: false,
        from_web: false,
        approved: false,
        args: Value::Null,
        risk: String::new(),
    };
    brain.judge(plan, &check, &evidence.join("\n"))
}

/// Wrap up: an answer built from evidence, what was skipped, and remember a how-to that worked.
fn finish(plan: &mut Plan, brain: &mut dyn Brain, hands: &mut dyn Hands, stopped: Option<&str>) -> PlanEvent {
    plan.waiting = Waiting::Nothing;
    let total = plan.steps.len();
    let done = plan.steps.iter().filter(|s| s.status == Status::Done).count();
    let skipped: Vec<String> = plan
        .steps
        .iter()
        .filter(|s| matches!(s.status, Status::Skipped | Status::Failed))
        .map(|s| s.title.trim_end_matches('.').to_string())
        .collect();
    let has_evidence = plan.steps.iter().any(|s| s.status == Status::Done && !s.evidence.is_empty());
    let mut msg = if has_evidence { brain.answer(plan) } else { String::new() };
    if let Some(s) = stopped {
        msg = format!("{s} {msg}");
    }
    if done < total {
        msg.push_str(&format!(" {done} of {total} steps done."));
        if !skipped.is_empty() {
            msg.push_str(&format!(" Not done: {}.", skipped.join(", ")));
        }
    } else if msg.trim().is_empty() {
        msg = "Done.".into();
    }
    // Every step "worked" isn't enough: the steps must have done what was ASKED. A lookup once turned
    // "write the solution into the editor" into "open DevTools" — its steps passed, it said done and saved it.
    // Only plans that DID something are checked: a plan that just answers ("acknowledge the permission policy")
    // was judged "not done" and the user heard their own sentence read back as a failure.
    let acted = plan.steps.iter().any(|s| s.kind != Kind::Answer);
    let checks_goal = acted
        && matches!(plan.source, Source::Howto(_) | Source::ScreenTask(_) | Source::Planner | Source::DeepIntent);
    let verdict = if done == total && stopped.is_none() && checks_goal { Some(goal_met(plan, brain)) } else { None };
    let met = verdict.as_ref().map(|v| v.0);
    if let Some((false, why)) = &verdict {
        println!("[🗺️ PLAN] The steps passed but the request isn't done: {why}");
        // keep what the steps found (an answer may still help), but never claim it's done
        let found = if msg.trim() == "Done." { String::new() } else { format!("{} ", msg.trim()) };
        let why = why.trim().trim_end_matches('.');
        msg = if why.is_empty() {
            format!("{found}I did the steps, but it isn't done yet.")
        } else {
            format!("{found}I did the steps, but it isn't done yet: {}.", trimmed(why, 160))
        };
    }
    // Strategies (core/strategies.py): a plan that met its goal is kept (or its strategy's win counted); one that
    // followed a learned strategy and failed counts against it
    let seconds = hands.now().saturating_sub(plan.started);
    if met == Some(true) && plan.source != Source::Doctor {
        let steps: Vec<Value> = plan
            .steps
            .iter()
            .filter(|s| s.status == Status::Done)
            .map(|s| json!({"title": s.title, "how": s.how, "kind": kind_str(s.kind), "command": s.command,
                            "tool": if s.kind == Kind::Tool { s.command.clone() } else { None }, "args": s.args,
                            "done_when": s.done_when}))
            .collect();
        hands.tool("save_strategy", &json!({"goal": plan.goal, "steps": Value::Array(steps).to_string(),
                                            "strategy": plan.strategy, "seconds": seconds}));
    } else if !plan.strategy.is_empty() && (met == Some(false) || done < total || stopped.is_some()) {
        hands.tool("strategy_result", &json!({"strategy": plan.strategy, "ok": false}));
    }
    if let Source::Howto(id) = &plan.source {
        if met == Some(true) && !id.is_empty() {
            hands.tool("save_learned_howto", &json!({"howto_id": id}));
            msg.push_str(" I'll remember how to do that.");
        } else if met == Some(false) {
            println!("[🗺️ PLAN] Not saving the how-to.");
        }
    }
    if done < total || stopped.is_some() {
        // a plan that didn't finish may have left changes behind — they can all be undone
        let n: u32 = hands.tool("plan_changes", &json!({"plan_id": plan.started.to_string()})).trim().parse().unwrap_or(0);
        if n > 0 {
            msg.push_str(&format!(" It changed {n} thing{} on the way; say 'undo the plan' to put {} back.",
                                  if n == 1 { "" } else { "s" }, if n == 1 { "it" } else { "them" }));
        }
    }
    if plan.source == Source::Doctor && !plan.case_id.is_empty() {
        // every step (the final check included) passed → the troubleshooter remembers the fix
        let ok = done == total && stopped.is_none();
        hands.tool("doctor_case_result", &json!({"case_id": plan.case_id, "ok": ok}));
        if ok {
            msg.push_str(" It's fixed, and I'll remember how.");
        }
    }
    let msg = msg.trim().to_string();
    println!("[🗺️ PLAN] Finished:\n{}", checklist(plan));
    hands.persist(None);
    hands.say(&msg);
    PlanEvent::Done(msg)
}

// ── Persistence ───────────────────────────────────────────────────────

fn kind_str(k: Kind) -> &'static str {
    match k {
        Kind::Command => "command",
        Kind::Ui => "ui",
        Kind::Web => "web",
        Kind::Answer => "answer",
        Kind::Manual => "manual",
        Kind::Tool => "tool",
    }
}

fn status_str(s: Status) -> &'static str {
    match s {
        Status::Pending => "pending",
        Status::Active => "active",
        Status::Done => "done",
        Status::Failed => "failed",
        Status::Skipped => "skipped",
    }
}

pub fn to_json(plan: &Plan) -> Value {
    let source = match &plan.source {
        Source::Planner => json!("planner"),
        Source::DeepIntent => json!("deep_intent"),
        Source::Howto(id) => json!({"howto": id}),
        Source::Doctor => json!("doctor"),
        Source::Specialist(id) => json!({"specialist": id}),
        Source::ScreenTask(id) => json!({"screen_task": id}),
    };
    let waiting = match &plan.waiting {
        Waiting::Nothing => json!(null),
        Waiting::Approval => json!("approval"),
        Waiting::Confirm(i) => json!({"confirm": i}),
        Waiting::DeadEnd(i) => json!({"dead_end": i}),
        Waiting::Manual(i) => json!({"manual": i}),
    };
    json!({
        "goal": plan.goal, "source": source, "replans": plan.replans, "rechecks": plan.rechecks,
        "executions": plan.executions, "revisions": plan.revisions, "started": plan.started, "waiting": waiting,
        "case_id": plan.case_id, "strategy": plan.strategy, "approved": plan.approved,
        "steps": plan.steps.iter().map(|s| json!({
            "id": s.id, "title": s.title, "how": s.how, "kind": kind_str(s.kind), "command": s.command,
            "done_when": s.done_when, "depends_on": s.depends_on, "status": status_str(s.status),
            "attempts": s.attempts, "evidence": s.evidence, "note": s.note, "retried": s.retried,
            "replanned": s.replanned, "learned": s.learned, "from_web": s.from_web, "approved": s.approved,
            "risk": s.risk,
            "args": s.args,
        })).collect::<Vec<_>>(),
    })
}

pub fn from_json(v: &Value) -> Option<Plan> {
    let goal = v.get("goal")?.as_str()?.to_string();
    let source = match v.get("source") {
        Some(Value::String(s)) if s == "deep_intent" => Source::DeepIntent,
        Some(Value::String(s)) if s == "doctor" => Source::Doctor,
        Some(Value::Object(o)) if o.contains_key("specialist") => {
            Source::Specialist(o.get("specialist").and_then(Value::as_str).unwrap_or("").into())
        }
        Some(Value::Object(o)) if o.contains_key("screen_task") => {
            Source::ScreenTask(o.get("screen_task").and_then(Value::as_str).unwrap_or("").into())
        }
        Some(Value::Object(o)) => Source::Howto(o.get("howto").and_then(Value::as_str).unwrap_or("").into()),
        _ => Source::Planner,
    };
    let num = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let waiting = match v.get("waiting") {
        Some(Value::String(s)) if s == "approval" => Waiting::Approval,
        Some(Value::Object(o)) => {
            let id = |k: &str| o.get(k).and_then(Value::as_u64).map(|n| n as u8);
            if let Some(i) = id("confirm") {
                Waiting::Confirm(i)
            } else if let Some(i) = id("dead_end") {
                Waiting::DeadEnd(i)
            } else if let Some(i) = id("manual") {
                Waiting::Manual(i)
            } else {
                Waiting::Nothing
            }
        }
        _ => Waiting::Nothing,
    };
    let mut steps = Vec::new();
    for s in v.get("steps")?.as_array()? {
        let b = |k: &str| s.get(k).and_then(Value::as_bool).unwrap_or(false);
        let t = |k: &str| s.get(k).and_then(Value::as_str).unwrap_or("").to_string();
        steps.push(Step {
            id: s.get("id")?.as_u64()? as u8,
            title: t("title"),
            how: t("how"),
            kind: kind_of(&t("kind")),
            command: s.get("command").and_then(Value::as_str).map(String::from),
            done_when: t("done_when"),
            depends_on: s
                .get("depends_on")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(|d| d.as_u64().map(|d| d as u8)).collect())
                .unwrap_or_default(),
            status: match t("status").as_str() {
                "done" => Status::Done,
                "failed" => Status::Failed,
                "skipped" => Status::Skipped,
                _ => Status::Pending, // an "active" step was interrupted — redo it
            },
            attempts: s.get("attempts").and_then(Value::as_u64).unwrap_or(0) as u8,
            evidence: t("evidence"),
            note: t("note"),
            retried: b("retried"),
            replanned: b("replanned"),
            learned: b("learned"),
            from_web: b("from_web"),
            approved: b("approved"),
            args: s.get("args").cloned().unwrap_or(Value::Null),
            risk: t("risk"),
        });
    }
    Some(Plan {
        goal,
        source,
        steps,
        replans: num("replans") as u32,
        rechecks: num("rechecks") as u32,
        executions: num("executions") as u32,
        revisions: num("revisions") as u32,
        started: num("started"),
        waiting,
        case_id: v.get("case_id").and_then(Value::as_str).unwrap_or("").to_string(),
        strategy: v.get("strategy").and_then(Value::as_str).unwrap_or("").to_string(),
        approved: v.get("approved").and_then(Value::as_bool).unwrap_or(false),
    })
}

// ── Tests ─────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::VecDeque;

    /// Scripted model: each method pops its next answer (or a default).
    #[derive(Default)]
    struct FakeBrain {
        drafts: VecDeque<Option<Value>>,
        repairs: VecDeque<Option<Value>>,
        revisions: VecDeque<Option<Value>>,
        replans: VecDeque<Option<Value>>,
        steps: VecDeque<StepRun>,
        judge_ok: bool,
        /// the end-of-plan "is the whole request done?" check (None = yes)
        goal_ok: Option<bool>,
        calls: Vec<String>,
    }
    impl Brain for FakeBrain {
        fn draft(&mut self, _g: &str) -> Option<Value> {
            self.calls.push("draft".into());
            self.drafts.pop_front().flatten()
        }
        fn repair(&mut self, _g: &str, _e: &[String]) -> Option<Value> {
            self.calls.push("repair".into());
            self.repairs.pop_front().flatten()
        }
        fn revise(&mut self, _p: &Plan, f: &str) -> Option<Value> {
            self.calls.push(format!("revise:{f}"));
            self.revisions.pop_front().flatten()
        }
        fn replan(&mut self, _p: &Plan, failure: &str) -> Option<Value> {
            self.calls.push(if failure.is_empty() { "recheck".into() } else { "replan".into() });
            self.replans.pop_front().flatten()
        }
        fn judge(&mut self, _p: &Plan, s: &Step, _e: &str) -> (bool, String) {
            if s.id == 0 && s.title == "The whole request" {
                self.calls.push("goal".into());
                return (self.goal_ok.unwrap_or(true), "the request isn't met".into());
            }
            self.calls.push("judge".into());
            (self.judge_ok, "criteria not met".into())
        }
        fn answer(&mut self, plan: &Plan) -> String {
            self.calls.push("answer".into());
            let ev: Vec<&str> = plan.steps.iter().filter(|s| !s.evidence.is_empty()).map(|s| s.evidence.as_str()).collect();
            format!("Answer from: {}", ev.join(" + "))
        }
        fn run_step(&mut self, _p: &Plan, s: &Step) -> StepRun {
            self.calls.push(format!("step:{}", s.title));
            self.steps.pop_front().unwrap_or(StepRun::Failed { reason: "no script".into() })
        }
    }

    /// Scripted tools: commands map to outputs; records speech and persistence.
    #[derive(Default)]
    struct FakeHands {
        outputs: Vec<(String, String)>, // command → output
        learned: Option<Value>,
        said: Vec<String>,
        tools: Vec<String>,
        persisted: Option<Value>,
        cancel: bool,
        now: u64,
        /// answer plan_risks like core/safety/guard.py would (off: the old per-step asking)
        risk_check: bool,
        /// the args each tool was called with
        calls: Vec<(String, Value)>,
    }
    impl Hands for FakeHands {
        fn tool(&mut self, name: &str, args: &Value) -> String {
            self.tools.push(name.to_string());
            self.calls.push((name.to_string(), args.clone()));
            match name {
                "plan_risks" if self.risk_check => {
                    let steps: Vec<Value> = serde_json::from_str(args["steps"].as_str().unwrap_or("[]")).unwrap_or_default();
                    let r: Vec<Value> = steps.iter().map(|s| {
                        let c = s["command"].as_str().unwrap_or("");
                        let t = s["title"].as_str().unwrap_or("");
                        if c.starts_with("rm -rf /") { json!({"risk": "refused", "say": "it would delete your system"}) }
                        else if c.starts_with("rm ") { json!({"risk": "irreversible", "say": "can't be undone"}) }
                        else if c.starts_with("touch") || c.starts_with("gsettings set") { json!({"risk": "undoable", "say": ""}) }
                        else if t.starts_with("Send") { json!({"risk": "external", "say": "sends"}) }
                        else { json!({"risk": "read", "say": ""}) }
                    }).collect();
                    Value::Array(r).to_string()
                }
                "run_command_confirmed" => {
                    let c = args["command"].as_str().unwrap_or("");
                    self.outputs.iter().find(|(k, _)| k == c).map(|(_, v)| v.clone())
                        .unwrap_or_else(|| format!("Ran '{c}' successfully."))
                }
                "classify_command" => {
                    let c = args["command"].as_str().unwrap_or("");
                    if c.starts_with("find_file") { return "not_a_program".into(); }
                    if c.starts_with("rm") || c.starts_with("touch") { "changes".into() } else { "read_only".into() }
                }
                "run_command" => {
                    let c = args["command"].as_str().unwrap_or("");
                    if c.starts_with("touch") || c.starts_with("rm ") {
                        return json!({"status": "pending_confirmation", "confirm_speech": "Run touch?",
                                      "pending_tool": "run_command_confirmed", "pending_args": {"command": c}}).to_string();
                    }
                    self.outputs.iter().find(|(k, _)| k == c).map(|(_, v)| v.clone())
                        .unwrap_or_else(|| format!("[-] Command failed (exit 1): {c}"))
                }
                "learn_how_to" => self.learned.as_ref().map(|v| v.to_string()).unwrap_or("[-] nothing found".into()),
                "tool_effect" => match args["name"].as_str().unwrap_or("") {
                    "device_status" | "smart_search" => "read".into(),
                    "delete_file" => "change".into(),
                    _ => "unknown".into(),
                },
                "device_status" => format!("{}: working", args["name"].as_str().unwrap_or("?")),
                _ => "ok".into(),
            }
        }
        fn say(&mut self, t: &str) {
            self.said.push(t.to_string());
        }
        fn persist(&mut self, p: Option<&Plan>) {
            self.persisted = p.map(to_json);
        }
        fn cancelled(&self) -> bool {
            self.cancel
        }
        fn now(&self) -> u64 {
            self.now
        }
    }

    fn cmd(title: &str, c: &str) -> Value {
        json!({"title": title, "kind": "command", "command": c})
    }

    #[test]
    fn validation_fixes_and_reports() {
        let (s, e) = validate(&json!({"steps": [
            {"title": "A", "kind": "terminal", "command": "uname -r"},
            {"title": "", "kind": "ui"},
            {"title": "A", "kind": "ui"},
            {"title": "B", "kind": "command"},
            {"title": "C", "kind": "weird", "depends_on": [9]},
            {"title": "D", "kind": "tell", "depends_on": [1]},
        ]}));
        assert_eq!(s.iter().map(|x| x.title.as_str()).collect::<Vec<_>>(), ["A", "B", "C", "D"]);
        assert_eq!(s[0].kind, Kind::Command);
        assert_eq!(s[1].kind, Kind::Ui); // command step without a command
        assert_eq!(s[2].kind, Kind::Ui);
        assert!(s[2].depends_on.is_empty());
        assert_eq!(s[3].kind, Kind::Answer);
        assert_eq!(s[3].depends_on, vec![1]);
        // an answer step never carries a command (the model tried: echo '<invented answer>')
        let (s2, _) = validate(&json!([{"title": "Tell the user", "kind": "answer", "command": "echo 'made up'"}]));
        assert_eq!((s2[0].kind, s2[0].command.clone()), (Kind::Answer, None));
        assert_eq!(e.len(), 4, "{e:?}");
        // too many steps are cut and reported
        let many: Vec<Value> = (0..14).map(|i| json!({"title": format!("s{i}")})).collect();
        let (s, e) = validate(&Value::Array(many));
        assert_eq!(s.len(), MAX_STEPS);
        assert!(!e.is_empty());
    }

    #[test]
    fn draft_never_returns_an_empty_plan() {
        let mut b = FakeBrain { drafts: [Some(json!("garbage"))].into(), repairs: [None].into(), ..Default::default() };
        let mut h = FakeHands::default();
        let p = draft("check the disk", &mut b, &mut h);
        assert_eq!(p.steps.len(), 1);
        assert_eq!(p.steps[0].title, "check the disk");
        assert_eq!(b.calls, ["draft", "repair"]);
        // a repaired draft wins
        let mut b = FakeBrain {
            drafts: [Some(json!([{"title": ""}]))].into(),
            repairs: [Some(json!([cmd("Kernel", "uname -r")]))].into(),
            ..Default::default()
        };
        let p = draft("kernel", &mut b, &mut h);
        assert_eq!(p.steps[0].command.as_deref(), Some("uname -r"));
    }

    #[test]
    fn approval_rules() {
        let mut h = FakeHands::default();
        let two_ro = from_steps("g", Source::Planner, &[cmd("A", "hostname"), cmd("B", "uptime"),
                                json!({"title": "Tell the user", "kind": "answer"})], 0);
        assert!(!needs_approval(&two_ro, &mut h), "an answer step doesn't count");
        let three = from_steps("g", Source::Planner, &[cmd("A", "hostname"), cmd("B", "uptime"), cmd("C", "df -h")], 0);
        assert!(needs_approval(&three, &mut h));
        let changing = from_steps("g", Source::Planner, &[cmd("A", "touch /tmp/x")], 0);
        assert!(needs_approval(&changing, &mut h));
        let ui = from_steps("g", Source::Planner, &[json!({"title": "Delete the old file", "kind": "ui"})], 0);
        assert!(needs_approval(&ui, &mut h));
        let speech = approval_speech(&three);
        assert!(speech.starts_with("I'll do this in three steps: one, A; two, B; three, C."), "{speech}");
    }

    #[test]
    fn yes_no_and_feedback() {
        assert_eq!(yes_no("yes"), Some(true));
        assert_eq!(yes_no("go ahead"), Some(true));
        assert_eq!(yes_no("no"), Some(false));
        assert_eq!(yes_no("cancel it"), Some(false));
        assert_eq!(yes_no("no, skip the memory step and do the rest"), None);
        assert_eq!(yes_no("skip the memory step"), None);
        assert_eq!(yes_no("use firefox instead of brave for the second step please"), None);
    }

    #[test]
    fn read_only_plan_runs_and_answers_from_evidence() {
        let mut b = FakeBrain::default();
        let mut h = FakeHands {
            outputs: vec![("hostname".into(), "DEMACARTI".into()), ("uptime -p".into(), "up 4 hours".into())],
            ..Default::default()
        };
        let mut p = from_steps("host and uptime", Source::Planner, &[cmd("Host", "hostname"), cmd("Up", "uptime -p")], 0);
        match start(&mut p, &mut b, &mut h) {
            PlanEvent::Done(msg) => assert_eq!(msg, "Answer from: DEMACARTI + up 4 hours"),
            e => panic!("{e:?}"),
        }
        assert!(p.steps.iter().all(|s| s.status == Status::Done));
        assert_eq!(b.calls, ["recheck", "answer", "goal"]); // re-checked after the first output only; goal checked at the end
        assert!(h.persisted.is_none(), "finished plans are archived");
    }

    #[test]
    fn tool_steps_read_runs_change_asks_unknown_fails() {
        let tool = |title: &str, name: &str, args: Value| json!({"title": title, "kind": "tool", "tool": name, "args": args});
        let (steps, errors) = validate(&json!([{"title": "No name", "kind": "tool"}]));
        assert!(errors.iter().any(|e| e.contains("without a tool name")) && steps[0].kind == Kind::Ui);

        let mut b = FakeBrain::default();
        let mut h = FakeHands::default();
        let mut p = from_steps("is my phone ok", Source::Planner,
                               &[tool("Check the phone", "device_status", json!({"name": "phone"}))], 0);
        assert!(!needs_approval(&p, &mut h), "a read tool doesn't need approval");
        match start(&mut p, &mut b, &mut h) {
            PlanEvent::Done(_) => {}
            e => panic!("{e:?}"),
        }
        assert_eq!(p.steps[0].status, Status::Done);
        assert_eq!(p.steps[0].evidence, "phone: working");
        assert!(h.tools.contains(&"device_status".to_string()));

        let mut h = FakeHands::default();
        let mut p = from_steps("delete it", Source::Planner,
                               &[tool("Delete the old report", "delete_file", json!({"path": "/tmp/r.pdf"}))], 0);
        assert!(needs_approval(&p, &mut h), "a changing tool step needs approval");
        match run(&mut p, &mut b, &mut h) {
            PlanEvent::AskConfirm(j) => {
                assert_eq!(j["pending_tool"], "delete_file");
                assert_eq!(j["pending_args"]["path"], "/tmp/r.pdf");
            }
            e => panic!("{e:?}"),
        }
        assert!(!h.tools.contains(&"delete_file".to_string()), "never runs before the yes");

        let saved = to_json(&p);
        let back = from_json(&saved).unwrap();
        assert_eq!(back.steps[0].kind, Kind::Tool);
        assert_eq!(back.steps[0].args["path"], "/tmp/r.pdf");

        let mut h = FakeHands::default();
        let mut p = from_steps("x", Source::Planner, &[tool("Use a made-up tool", "make_coffee", json!({}))], 0);
        let _ = run(&mut p, &mut b, &mut h);
        assert!(!h.tools.contains(&"make_coffee".to_string()), "unknown tools are never called");
    }

    #[test]
    fn early_finish_is_ignored_while_steps_remain() {
        // the re-check after step 1 returns "no steps" (an early finish) — the plan keeps going
        let mut b = FakeBrain { replans: [Some(json!({"done": true, "say": "invented"}))].into(), ..Default::default() };
        let mut h = FakeHands {
            outputs: vec![("hostname".into(), "H".into()), ("uptime -p".into(), "U".into())],
            ..Default::default()
        };
        let mut p = from_steps("g", Source::Planner, &[cmd("Host", "hostname"), cmd("Up", "uptime -p")], 0);
        let PlanEvent::Done(msg) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert_eq!(msg, "Answer from: H + U");
    }

    #[test]
    fn recheck_cannot_drop_approved_steps() {
        // after step 1 the model "forgets" the kernel step — the plan keeps it
        let mut b = FakeBrain {
            replans: [Some(json!([cmd("Memory", "free -h"), {"title": "Tell", "kind": "answer"}]))].into(),
            ..Default::default()
        };
        let mut h = FakeHands {
            outputs: vec![("df -h".into(), "D".into()), ("free -h".into(), "M".into()), ("uname -r".into(), "K".into())],
            ..Default::default()
        };
        let mut p = from_steps("g", Source::Planner,
            &[cmd("Disk", "df -h"), cmd("Memory", "free -h"), cmd("Kernel", "uname -r"), json!({"title": "Tell", "kind": "answer"})], 0);
        let PlanEvent::Done(msg) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert_eq!(msg, "Answer from: D + M + K");
    }

    #[test]
    fn recheck_cannot_add_steps_the_user_removed() {
        // the user removed "Memory" before approving; the re-check tries to add it back
        let mut b = FakeBrain {
            replans: [Some(json!([cmd("Memory", "free -h"), cmd("Kernel", "uname -r"), {"title": "Tell", "kind": "answer"}]))].into(),
            ..Default::default()
        };
        let mut h = FakeHands {
            outputs: vec![("df -h".into(), "D".into()), ("free -h".into(), "M".into()), ("uname -r".into(), "K".into())],
            ..Default::default()
        };
        let mut p = from_steps("g", Source::Planner,
            &[cmd("Disk", "df -h"), cmd("Kernel", "uname -r"), json!({"title": "Tell", "kind": "answer"})], 0);
        let PlanEvent::Done(msg) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert_eq!(msg, "Answer from: D + K");
        assert!(!h.tools.is_empty() && p.steps.iter().all(|s| s.title != "Memory"));
    }

    #[test]
    fn escalation_ladder_in_order_then_skip() {
        // step 1 keeps failing: retry → re-plan (returns nothing) → learn (nothing) → ask the user
        let mut b = FakeBrain { replans: [None].into(), ..Default::default() };
        let mut h = FakeHands { outputs: vec![("uname -r".into(), "7.0.0".into())], ..Default::default() };
        let mut p = from_steps(
            "g",
            Source::Planner,
            &[cmd("Show file", "cat /nonexistent"), json!({"title": "Use it", "kind": "ui", "depends_on": [1]}),
              cmd("Kernel", "uname -r")],
            0,
        );
        let ev = run(&mut p, &mut b, &mut h);
        assert!(matches!(ev, PlanEvent::AskDeadEnd), "{ev:?}");
        assert_eq!(h.tools.iter().filter(|t| *t == "run_command").count(), 2, "first try + one retry");
        assert_eq!(b.calls, ["replan"]);
        assert!(h.tools.contains(&"learn_how_to".to_string()));
        assert!(h.said.last().unwrap().starts_with("I'm stuck on step 1, Show file"));
        // "skip it" → step 1 skipped, its dependant skipped too, step 3 runs
        let ev = on_dead_end_reply(&mut p, "skip it", &mut b, &mut h);
        let PlanEvent::Done(msg) = ev else { panic!("{ev:?}") };
        assert_eq!(p.steps[0].status, Status::Skipped);
        assert_eq!(p.steps[1].status, Status::Skipped);
        assert_eq!(p.steps[2].status, Status::Done);
        assert!(msg.contains("7.0.0") && msg.contains("1 of 3 steps done"), "{msg}");
    }

    #[test]
    fn replan_replaces_remaining_steps() {
        let mut b = FakeBrain { replans: [Some(json!([cmd("Kernel instead", "uname -r")]))].into(), ..Default::default() };
        let mut h = FakeHands { outputs: vec![("uname -r".into(), "7.0.0".into())], ..Default::default() };
        let mut p = from_steps("g", Source::Planner, &[cmd("Broken", "badcmd")], 0);
        let PlanEvent::Done(msg) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert_eq!(p.steps.len(), 1);
        assert_eq!(p.steps[0].title, "Kernel instead");
        assert_eq!(msg, "Answer from: 7.0.0");
    }

    #[test]
    fn learned_steps_replace_the_failing_one() {
        let mut b = FakeBrain { replans: [None].into(), ..Default::default() };
        let mut h = FakeHands {
            outputs: vec![("gsettings get x y".into(), "true".into())],
            learned: Some(json!({"steps": [cmd("Read setting", "gsettings get x y")]})),
            ..Default::default()
        };
        let mut p = from_steps("g", Source::Planner, &[cmd("Mystery", "badcmd")], 0);
        let PlanEvent::Done(_) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert_eq!(p.steps[0].title, "Read setting");
        assert!(p.steps[0].from_web);
    }

    #[test]
    fn try_something_else_and_stop() {
        let mut b = FakeBrain { replans: [None, None].into(), ..Default::default() };
        let mut h = FakeHands::default();
        let mut p = from_steps("g", Source::Planner, &[json!({"title": "Open thing", "kind": "ui"})], 0);
        assert!(matches!(run(&mut p, &mut b, &mut h), PlanEvent::AskDeadEnd));
        // the user's idea becomes the step's how; it is tried again (fails again → asks again)
        assert!(matches!(on_dead_end_reply(&mut p, "use the files app instead", &mut b, &mut h), PlanEvent::AskDeadEnd));
        assert_eq!(p.steps[0].how, "use the files app instead");
        let PlanEvent::Done(msg) = on_dead_end_reply(&mut p, "stop", &mut b, &mut h) else { panic!() };
        assert!(msg.starts_with("Okay, I stopped the plan."));
    }

    #[test]
    fn verification_failure_counts_as_failure() {
        let mut b = FakeBrain {
            steps: [StepRun::Done { evidence: "clicked".into() }, StepRun::Done { evidence: "clicked".into() }].into(),
            judge_ok: false,
            replans: [None].into(),
            ..Default::default()
        };
        let mut h = FakeHands::default();
        let mut p = from_steps("g", Source::Planner, &[json!({"title": "Turn on X", "kind": "ui", "done_when": "X is on"})], 0);
        assert!(matches!(run(&mut p, &mut b, &mut h), PlanEvent::AskDeadEnd));
        assert_eq!(b.calls.iter().filter(|c| *c == "judge").count(), 2);
    }

    #[test]
    fn budgets_always_end_in_a_question_not_a_hang() {
        // a brain whose every step "fails" and every re-plan returns a fresh failing plan
        let fresh = || Some(json!([{"title": "Again", "kind": "ui"}, {"title": "Again 2", "kind": "ui"}]));
        let mut b = FakeBrain { replans: (0..50).map(|_| fresh()).collect(), ..Default::default() };
        let mut h = FakeHands::default();
        let mut p = from_steps("g", Source::Planner, &[json!({"title": "Never works", "kind": "ui"})], 0);
        let steps_run = |b: &FakeBrain| b.calls.iter().filter(|c| c.starts_with("step:")).count();
        let ev = run(&mut p, &mut b, &mut h);
        assert!(matches!(ev, PlanEvent::AskDeadEnd), "on its own it stops and asks: {ev:?}");
        assert!(steps_run(&b) <= MAX_EXECUTIONS as usize);
        assert!(p.replans <= MAX_REPLANS);
        // a user who keeps saying "try again" gets a bounded amount of work per reply — never a runaway
        for _ in 0..20 {
            let before = steps_run(&b);
            let ev = on_dead_end_reply(&mut p, "try again differently", &mut b, &mut h);
            assert!(matches!(ev, PlanEvent::AskDeadEnd));
            assert!(steps_run(&b) - before <= 2, "one reply = at most a try and a retry");
        }
        assert!(p.replans <= MAX_REPLANS);
        // and the time budget
        let mut b = FakeBrain::default();
        let mut h = FakeHands { now: PLAN_SECONDS + 10, ..Default::default() };
        let mut p = from_steps("g", Source::Planner, &[cmd("A", "hostname")], 0);
        assert!(matches!(run(&mut p, &mut b, &mut h), PlanEvent::AskDeadEnd));
        assert!(h.said.last().unwrap().contains("over 15 minutes"));
    }

    #[test]
    fn confirmation_pause_and_resume() {
        let mut b = FakeBrain::default();
        let mut h = FakeHands::default();
        let mut p = from_steps("g", Source::Planner, &[cmd("Make file", "touch /tmp/x")], 0);
        let PlanEvent::AskConfirm(j) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert_eq!(j["pending_tool"], "run_command_confirmed");
        assert_eq!(p.waiting, Waiting::Confirm(1));
        let PlanEvent::Done(_) = on_confirm_result(&mut p, Some("Ran 'touch /tmp/x' successfully."), &mut b, &mut h) else {
            panic!()
        };
        assert_eq!(p.steps[0].status, Status::Done);
        // refusing stops the plan
        let mut p = from_steps("g", Source::Planner, &[cmd("Make file", "touch /tmp/x"), cmd("B", "hostname")], 0);
        run(&mut p, &mut b, &mut h);
        let PlanEvent::Done(msg) = on_confirm_result(&mut p, None, &mut b, &mut h) else { panic!() };
        assert!(msg.starts_with("Okay, I didn't run it."));
    }

    #[test]
    fn doctor_plans_run_approved_commands_without_asking_again() {
        let hands = || FakeHands { outputs: vec![("hostname".into(), "box".into())], ..Default::default() };
        let steps = [cmd("Clear caches", "touch /tmp/x"), cmd("Check", "hostname")];
        // one yes runs the whole list the user heard
        let (mut b, mut h) = (FakeBrain::default(), hands());
        let mut p = from_steps("fix", Source::Doctor, &steps, 0);
        assert!(matches!(start(&mut p, &mut b, &mut h), PlanEvent::AskApproval), "a fix list is read out first");
        let ev = on_approval_reply(&mut p, "yes", &mut b, &mut h);
        assert!(matches!(ev, PlanEvent::Done(_)), "{ev:?}");
        assert!(h.tools.contains(&"run_command_confirmed".into()) && !h.tools.contains(&"run_command".into()), "{:?}", h.tools);
        // a step a re-check adds after the approval was never heard — it asks
        let mut b = FakeBrain { replans: [Some(json!([cmd("Added later", "touch /tmp/later")]))].into(), ..Default::default() };
        let mut h = hands();
        let mut p = from_steps("fix", Source::Doctor, &steps, 0);
        start(&mut p, &mut b, &mut h);
        let ev = on_approval_reply(&mut p, "yes", &mut b, &mut h);
        let PlanEvent::AskConfirm(j) = ev else { panic!("{ev:?}") };
        assert_eq!(j["pending_args"]["command"], "touch /tmp/later");
        // any plan: one yes to the read-out and its commands run without asking again
        let (mut b, mut h) = (FakeBrain::default(), hands());
        let mut p = from_steps("fix", Source::Planner, &steps, 0);
        start(&mut p, &mut b, &mut h);
        let ev = on_approval_reply(&mut p, "yes", &mut b, &mut h);
        assert!(matches!(ev, PlanEvent::Done(_)), "{ev:?}");
        // and the source survives a restart
        assert_eq!(from_json(&to_json(&p)).unwrap().source, Source::Planner);
        let p = from_steps("fix", Source::Doctor, &steps, 0);
        assert_eq!(from_json(&to_json(&p)).unwrap().source, Source::Doctor);
    }

    #[test]
    fn troubleshooter_fix_reports_whether_it_worked() {
        let hands = || FakeHands { outputs: vec![("hostname".into(), "box".into())], ..Default::default() };
        let steps = [cmd("Unmute", "touch /tmp/x"), cmd("Check that it's fixed", "hostname")];
        let (mut b, mut h) = (FakeBrain::default(), hands());
        let mut p = from_steps("fix", Source::Doctor, &steps, 0);
        p.case_id = "abc123".into();
        start(&mut p, &mut b, &mut h);
        let ev = on_approval_reply(&mut p, "yes", &mut b, &mut h);
        let PlanEvent::Done(msg) = ev else { panic!("{ev:?}") };
        assert!(h.tools.contains(&"doctor_case_result".into()), "{:?}", h.tools);
        assert!(msg.contains("remember"), "{msg}");
        // survives a restart
        assert_eq!(from_json(&to_json(&p)).unwrap().case_id, "abc123");
        // a system-check fix list (no case) doesn't report
        let (mut b, mut h) = (FakeBrain::default(), hands());
        let mut p = from_steps("fix", Source::Doctor, &steps, 0);
        start(&mut p, &mut b, &mut h);
        on_approval_reply(&mut p, "yes", &mut b, &mut h);
        assert!(!h.tools.contains(&"doctor_case_result".into()));
    }

    #[test]
    fn one_yes_then_autonomous_but_safe() {
        let hands = || FakeHands { risk_check: true, ..Default::default() };
        // a plan that only finds and reads isn't read out at all
        let (mut b, mut h) = (FakeBrain::default(), hands());
        let mut p = from_steps("check", Source::Planner, &[cmd("Disk", "df -h"), cmd("Kernel", "uname -r"),
                                                           cmd("Mem", "free -h")], 0);
        assert!(!matches!(start(&mut p, &mut b, &mut h), PlanEvent::AskApproval), "{:?}", h.said);
        // the read-out names what can't be undone, and the refused step is skipped (never run)
        let (mut b, mut h) = (FakeBrain::default(), hands());
        let mut p = from_steps("tidy", Source::Planner, &[cmd("Theme", "gsettings set a b c"), cmd("Old logs", "rm old.log"),
                                                          cmd("Everything", "rm -rf /")], 0);
        assert!(matches!(start(&mut p, &mut b, &mut h), PlanEvent::AskApproval));
        let said = h.said.last().unwrap().clone();
        assert!(said.to_lowercase().contains("step two can't be undone") && said.contains("I'll skip step three"), "{said}");
        assert_eq!(p.steps[2].status, Status::Skipped);
        // one yes: everything read out runs without asking — the irreversible one with irreversible_ok
        let ev = on_approval_reply(&mut p, "yes", &mut b, &mut h);
        assert!(!matches!(ev, PlanEvent::AskConfirm(_)), "{ev:?}");
        assert!(!h.tools.contains(&"run_command".to_string()), "{:?}", h.tools);
        let rm = h.calls.iter().find(|(n, a)| n == "run_command_confirmed" && a["command"] == "rm old.log").unwrap();
        assert_eq!(rm.1["irreversible_ok"], true);
        assert!(!h.calls.iter().any(|(n, a)| n.starts_with("run_command") && a["command"] == "rm -rf /"), "refused step ran");
        // a re-plan's step that can be undone runs; one that can't asks once
        let mut b = FakeBrain {
            replans: [Some(json!([cmd("Added undoable", "touch /tmp/a"), cmd("Added irreversible", "rm b.log")]))].into(),
            ..Default::default()
        };
        let mut h = FakeHands { risk_check: true, outputs: vec![], ..Default::default() };
        let mut p = from_steps("g", Source::Planner, &[cmd("Theme", "gsettings set a b c"), cmd("Look", "ls"),
                                                       cmd("Look more", "ls -a")], 0);
        start(&mut p, &mut b, &mut h);
        let ev = on_approval_reply(&mut p, "yes", &mut b, &mut h);
        let PlanEvent::AskConfirm(j) = ev else { panic!("{ev:?} {:?}", h.calls.iter().map(|c| &c.0).collect::<Vec<_>>()) };
        assert_eq!(j["pending_args"]["command"], "rm b.log");
        assert!(h.calls.iter().any(|(n, a)| n == "run_command_confirmed" && a["command"] == "touch /tmp/a"));
    }

    #[test]
    fn a_plan_that_met_its_goal_is_kept_as_a_strategy() {
        let mut b = FakeBrain::default();
        let mut h = FakeHands { risk_check: true, outputs: vec![("hostname".into(), "box".into())], ..Default::default() };
        let mut p = from_steps("name of this pc", Source::Planner, &[cmd("Host", "hostname")], 0);
        p.strategy = "s123".into();
        let PlanEvent::Done(_) = start(&mut p, &mut b, &mut h) else { panic!() };
        let saved = h.calls.iter().find(|(n, _)| n == "save_strategy").expect("saved");
        assert_eq!(saved.1["strategy"], "s123");
        assert!(saved.1["steps"].as_str().unwrap().contains("hostname"));
        // a followed strategy that misses the goal counts against it
        let mut b = FakeBrain { goal_ok: Some(false), ..Default::default() };
        let mut h = FakeHands { risk_check: true, outputs: vec![("hostname".into(), "box".into())], ..Default::default() };
        let mut p = from_steps("name of this pc", Source::Planner, &[cmd("Host", "hostname")], 0);
        p.strategy = "s123".into();
        start(&mut p, &mut b, &mut h);
        let r = h.calls.iter().find(|(n, _)| n == "strategy_result").expect("reported");
        assert_eq!(r.1["ok"], false);
    }

    #[test]
    fn approval_flow_with_revision_cap() {
        let mut b = FakeBrain {
            revisions: [Some(json!([cmd("Disk", "df -h"), cmd("Kernel", "uname -r")]))].into(),
            ..Default::default()
        };
        let mut h = FakeHands {
            outputs: vec![("df -h".into(), "42G free".into()), ("uname -r".into(), "7.0.0".into())],
            ..Default::default()
        };
        let mut p = from_steps("g", Source::Planner, &[cmd("Disk", "df -h"), cmd("Memory", "free -h"), cmd("Kernel", "uname -r")], 0);
        assert!(matches!(start(&mut p, &mut b, &mut h), PlanEvent::AskApproval));
        assert!(matches!(on_approval_reply(&mut p, "skip the memory step", &mut b, &mut h), PlanEvent::AskApproval));
        assert_eq!(p.steps.len(), 2);
        assert!(h.said.last().unwrap().starts_with("I'll do this in two steps"));
        // revisions are capped
        on_approval_reply(&mut p, "hmm change it", &mut b, &mut h);
        assert!(matches!(on_approval_reply(&mut p, "and again", &mut b, &mut h), PlanEvent::AskApproval));
        assert_eq!(h.said.last().unwrap(), "I'll keep the plan as it is. Shall I go ahead?");
        let PlanEvent::Done(msg) = on_approval_reply(&mut p, "yes go ahead", &mut b, &mut h) else { panic!() };
        assert_eq!(msg, "Answer from: 42G free + 7.0.0");
        // "no" drops it without running anything
        let mut p = from_steps("g", Source::Planner, &[cmd("A", "df -h"), cmd("B", "free -h"), cmd("C", "uname -r")], 0);
        start(&mut p, &mut b, &mut h);
        let before = h.tools.iter().filter(|t| *t == "run_command").count();
        let PlanEvent::Done(msg) = on_approval_reply(&mut p, "no", &mut b, &mut h) else { panic!() };
        assert_eq!(msg, "Okay, I won't do it.");
        assert_eq!(h.tools.iter().filter(|t| *t == "run_command").count(), before);
    }

    #[test]
    fn sanity_pass_turns_tool_names_into_agent_steps() {
        let mut h = FakeHands::default();
        let mut p = from_steps("g", Source::Planner, &[cmd("Find it", "find_file x"), cmd("Host", "hostname")], 0);
        sanity_pass(&mut p, &mut h);
        assert_eq!((p.steps[0].kind, p.steps[0].command.clone()), (Kind::Ui, None));
        assert_eq!(p.steps[0].how, "find_file x");
        assert_eq!(p.steps[1].kind, Kind::Command);
    }

    #[test]
    fn skip_at_a_command_question_skips_only_that_step() {
        let mut b = FakeBrain::default();
        let mut h = FakeHands { outputs: vec![("hostname".into(), "H".into())], ..Default::default() };
        let mut p = from_steps("g", Source::Planner, &[cmd("Make", "touch /tmp/x"), cmd("Host", "hostname")], 0);
        let PlanEvent::AskConfirm(_) = run(&mut p, &mut b, &mut h) else { panic!() };
        let PlanEvent::Done(msg) = on_confirm_skipped(&mut p, &mut b, &mut h) else { panic!() };
        assert_eq!((p.steps[0].status, p.steps[1].status), (Status::Skipped, Status::Done));
        assert!(msg.contains("1 of 2 steps done") && msg.contains("Not done: Make"), "{msg}");
    }

    #[test]
    fn manual_steps_wait_for_the_user() {
        let mut b = FakeBrain::default();
        let mut h = FakeHands { outputs: vec![("hostname".into(), "H".into())], ..Default::default() };
        let mut p = from_steps("g", Source::Planner, &[json!({"title": "Plug in the USB stick", "kind": "manual"}), cmd("B", "hostname")], 0);
        assert!(matches!(run(&mut p, &mut b, &mut h), PlanEvent::AskManual));
        assert!(matches!(on_manual_reply(&mut p, "what?", &mut b, &mut h), PlanEvent::AskManual));
        let PlanEvent::Done(_) = on_manual_reply(&mut p, "done", &mut b, &mut h) else { panic!() };
        assert!(p.steps.iter().all(|s| s.status == Status::Done));
    }

    #[test]
    fn a_howto_whose_steps_passed_but_missed_the_goal_is_not_saved() {
        // 2026-11-25: "write the solution into the editor" → a lookup said "open DevTools"; both steps passed
        let mut b = FakeBrain { goal_ok: Some(false), ..Default::default() }; // the whole-request check says no
        let mut h = FakeHands { outputs: vec![("hostname".into(), "H".into())], ..Default::default() };
        let mut p = from_steps("write the solution into the editor", Source::Howto("abc".into()),
                               &[cmd("Host", "hostname")], 0);
        let PlanEvent::Done(msg) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert!(!h.tools.contains(&"save_learned_howto".to_string()), "{msg}");
        assert!(!msg.contains("remember") && msg.contains("it isn't done yet: the request isn't met"), "{msg}");
    }

    #[test]
    fn a_plan_that_only_answers_isnt_judged_not_done() {
        // 2026-11-25: "acknowledge the permission policy" was judged "not done" and the user heard their own sentence
        let mut b = FakeBrain { goal_ok: Some(false), ..Default::default() };
        let mut h = FakeHands::default();
        let mut p = from_steps("you have permission", Source::Planner, &[json!({"title": "Acknowledge", "kind": "answer"})], 0);
        let PlanEvent::Done(msg) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert!(!b.calls.contains(&"goal".to_string()) && !msg.contains("isn't done"), "{msg} {:?}", b.calls);
    }

    #[test]
    fn a_screen_task_approved_once_runs_its_changes_without_asking_again() {
        let mut b = FakeBrain::default();
        let mut h = FakeHands { outputs: vec![("touch /tmp/x".into(), "ok".into())], ..Default::default() };
        let mut p = from_steps("reply to the email", Source::ScreenTask("t1".into()), &[cmd("Make file", "touch /tmp/x")], 0);
        for s in p.steps.iter_mut() {
            s.approved = true; // the "Shall I go ahead?" the task asked was answered yes
        }
        assert!(!needs_approval(&p, &mut h));
        let PlanEvent::Done(_) = run(&mut p, &mut b, &mut h) else { panic!("asked again") };
        assert_eq!(from_json(&to_json(&p)).unwrap().source, Source::ScreenTask("t1".into()));
    }

    #[test]
    fn persistence_round_trip_and_resume() {
        let mut b = FakeBrain { judge_ok: true, ..Default::default() };
        let mut h = FakeHands { outputs: vec![("hostname".into(), "H".into())], ..Default::default() };
        let mut p = from_steps("g", Source::Howto("abc".into()), &[cmd("Make file", "touch /tmp/x"), cmd("Host", "hostname")], 0);
        let PlanEvent::AskConfirm(_) = run(&mut p, &mut b, &mut h) else { panic!() };
        let saved = h.persisted.clone().expect("persisted while paused");
        let mut back = from_json(&saved).expect("loads");
        assert_eq!(back.goal, "g");
        assert_eq!(back.source, Source::Howto("abc".into()));
        assert_eq!(back.waiting, Waiting::Confirm(1));
        assert_eq!(back.steps.len(), 2);
        assert!(back.steps[0].from_web);
        // resume after a restart
        let PlanEvent::Done(msg) = on_confirm_result(&mut back, Some("Ran 'touch' successfully."), &mut b, &mut h) else {
            panic!()
        };
        assert!(msg.ends_with("I'll remember how to do that."), "{msg}");
        assert!(h.tools.contains(&"save_learned_howto".to_string()));
    }

    #[test]
    fn cancel_between_steps() {
        let mut b = FakeBrain::default();
        let mut h = FakeHands { cancel: true, ..Default::default() };
        let mut p = from_steps("g", Source::Planner, &[cmd("A", "hostname")], 0);
        let PlanEvent::Done(msg) = run(&mut p, &mut b, &mut h) else { panic!() };
        assert!(msg.starts_with("Stopped."));
        assert!(!h.tools.contains(&"run_command".to_string()));
    }
}
