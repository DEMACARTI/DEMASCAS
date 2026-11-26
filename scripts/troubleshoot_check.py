#!/usr/bin/env python3
"""Checks for the troubleshooter (core/doctor/investigate.py) with a fake shell and a
scripted model — no model is called and nothing on the system is run or changed.

    ../venv/bin/python scripts/troubleshoot_check.py
"""

import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEMASCAS_HOME"] = tempfile.mkdtemp(prefix="demascas-trouble-")
os.environ["DEMASCAS_NO_UI"] = "1"

from core.doctor import cases, investigate as inv, probes, selfcheck  # noqa: E402
from core.doctor import job  # noqa: E402
from core.doctor import policy  # noqa: E402
policy.root_ready = lambda now=None, status_fn=None: (False, "offline test")   # independent of a real rootd

failures = 0


def check(name, cond, detail=""):
    global failures
    failures += not cond
    print(f"{'✓' if cond else '✗'} {name}" + (f"  — {detail}" if detail and not cond else ""))


# ── subsystem map ──
apps = {"brave": "brave-browser-stable", "spotify": "spotify", "sound": "gnome-control-center", "firefox": "firefox"}
for text, want in [("your TTS is not working, can you look into what happened?", "self:tts"),
                   ("I can't hear you anymore", "self:tts"),
                   ("you are not taking my voice", "self:stt"),
                   ("you're so slow today", "self:llm"),
                   ("my wifi keeps disconnecting", "network"),
                   ("sound is not working", "audio"),
                   ("the mic is not working", "mic"),
                   ("brave keeps crashing", "app:brave-browser-stable"),
                   ("spotify won't open", "app:spotify"),
                   ("my laptop is slow", "performance"),
                   ("something is wrong", "general")]:
    got = probes.classify(text, apps)
    check(f"'{text}' → {want}", got == want, got)

# ── probe safety ──
check("a changing command is refused as a probe", probes.probe_refusal("systemctl restart demascas") != "")
check("private files are refused", probes.probe_refusal("cat ~/.ssh/id_ed25519") != ""
      and probes.probe_refusal("grep -r token ~/.config/BraveSoftware") != "")
check("a read-only probe is allowed", probes.probe_refusal("wpctl inspect @DEFAULT_AUDIO_SOURCE@") == "")
bad = [p for sub in [n for n, _ in probes.SUBSYSTEMS] + ["general", "app:spotify"]
       for p in probes.pack(sub) if isinstance(p, str) and "isn't a read-only" in probes.probe_refusal(p)]
check("every curated probe is read-only", not bad, bad)

# ── fix classification (code decides, not the model) ──
check("a made-up user unit isn't restarted", inv.classify_fix("systemctl --user restart demascas-daemon.service") == "refused")
for cmd, want in [("systemctl --user restart wireplumber", "auto"), ("wpctl set-default 73", "auto"),
                  ("demascas:reset_tts", "auto"), ("demascas:format_disk", "refused"),
                  ("gsettings set org.gnome.desktop.sound event-sounds true", "auto"),
                  ("systemctl --user restart wireplumber && rm -rf ~/x", "ask"),
                  ("sudo systemctl restart bluetooth", "ask"), ("sudo apt install pulseaudio-utils", "ask"),
                  ("rm -rf ~", "refused"), ("wpctl status", "noop"), ("pkill brave", "ask")]:
    check(f"fix '{cmd}' → {want}", inv.classify_fix(cmd) == want, inv.classify_fix(cmd))

# ── search query privacy ──
q = inv.sanitize_query(f"pw.node failed at {os.path.expanduser('~')}/x.wav from 192.168.1.4 device AA:BB:CC:DD:EE:FF id 1234567")
check("search query has no paths, IPs, MACs or ids", "/home" not in q and "192.168" not in q and "AA:BB" not in q
      and "1234567" not in q and "pw.node failed" in q, q)


# ── the loop, with a fake world ──
class World:
    """Fake shell + daemon state. `fixes` maps a fix command to state changes."""
    def __init__(self, outputs, state=None):
        self.outputs, self.state_d, self.ran = outputs, state or {"running": False}, []

    def runner(self, cmd):
        if probes.probe_refusal(cmd):
            raise ValueError(probes.probe_refusal(cmd))
        self.ran.append(cmd)
        for prefix, out in self.outputs.items():
            if cmd.startswith(prefix):
                return out() if callable(out) else out
        return 0, "(nothing)"

    def state(self):
        return self.state_d


def scripted(*rounds, fix=None):
    """A fake model: theory rounds in order (the last one repeats), plus a fixed answer for the fix prompt."""
    calls = []
    n = {"round": 0}

    def llm(system, user, think="low"):
        calls.append(user)
        if "Propose the smallest fix" in user:
            r = fix or {"steps": []}
        else:
            r = rounds[min(n["round"], len(rounds) - 1)]
            n["round"] += 1
        return r(user) if callable(r) else r
    llm.calls = calls
    return llm


said, acted = [], []


# no real hardware map, driver source, web or memory in offline checks (each case can pass its own)
NO_WEB = lambda question, **kw: {"leads": [], "patches": [], "suggestions": {}, "pages": []}  # noqa: E731
OFFLINE = {"hardware": lambda area: ("(no hardware map in this test)", []),
           "driver_source": lambda module, gap, machine: "", "recall": lambda what: [], "research": NO_WEB}


def make(symptom, world, llm, **kw):
    said.clear(), acted.clear()
    i = inv.Investigation(symptom, llm=llm, runner=world.runner, state=world.state,
                          announce=lambda *a, **k: said.append(a[0]), act=lambda name, args=None: acted.append(name),
                          settle=0, apps={}, **{"doctor_findings": [], **OFFLINE, **kw})
    return i


# 1. TTS stuck: grounded diagnosis → automatic reset → verified → remembered
tts_state = {"running": True, "age": 1, "tts": {"ok": False, "stuck": True, "phase": "write", "phase_secs": 412}}
world = World({"wpctl": (0, "Sinks: * 52. Ryzen HD Audio Controller Analog Stereo")}, tts_state)
selfcheck_log = os.path.join(os.environ["DEMASCAS_HOME"], "logs")
os.makedirs(selfcheck_log, exist_ok=True)
now = time.strftime("%Y-%m-%d %H:%M:%S")
with open(os.path.join(selfcheck_log, "daemon.log"), "w") as fh:
    fh.write(f"{now} [⚡ BARGE-IN detected]\n{now} [🔊 TTS] It is 21 degrees.\n{now} [!] PA write error: blocked\n")
real_state = selfcheck.daemon_state
selfcheck.daemon_state = world.state  # the pack's state probe reads it too

def tts_round(user):
    return {"hypotheses": [{"id": "H1", "cause": "The TTS worker is stuck writing audio after a barge-in",
                            "confidence": 0.9, "quotes": [{"E": "E1", "text": '"phase": "write"'},
                                                          {"E": "E2", "text": "BARGE-IN detected"}]},
                           {"id": "H2", "cause": "The speakers are muted", "confidence": 0.1,
                            "quotes": [{"E": "E4", "text": "Ryzen HD Audio Controller"}]}],
            "solved": True, "winner": "H1"}

def tts_fix(user):
    tts_state["tts"]["ok"] = True  # (the daemon's reset happens when the action is queued — simulated below)
    return {"steps": [{"command": "demascas:reset_tts", "why": "rebuild the voice engine", "rollback": ""}],
            "summary": "My voice output got stuck; I'll rebuild it."}

i = make("your TTS is not working, can you look into what happened?", world, scripted(tts_round, fix=tts_fix))
tts_state["tts"]["ok"] = False
out = i.run()
check("TTS: diagnosed from the logs and state, fixed on its own, verified",
      out["state"] == "fixed" and acted == ["reset_tts"] and "works now" in out["speech"], (out, acted))
check("TTS: the proven fix is remembered", any(c["subsystem"] == "self:tts" for c in cases.load()))
check("TTS: the report was written", os.path.exists(out["report"]))

# 2. A made-up quote is thrown away; the model is told why
world = World({"wpctl inspect @DEFAULT_AUDIO_SOURCE@": (0, 'id 44\n  * media.class = "Audio/Sink"\n  * node.name = "alsa_output.monitor"'),
               "wpctl status": (0, "Sources:\n  44. Speaker monitor\n  73. Headset mic")})
fake = {"hypotheses": [{"id": "H1", "cause": "The mic driver crashed", "confidence": 0.95,
                        "quotes": [{"E": "E1", "text": "snd_hda_intel: microphone driver crashed"}]}], "solved": True}
seen = scripted(fake, fake, fake, fake, fake, fake)
i = make("the mic is not working", world, seen)
hyps, winner = i.judge(fake) if (i.gather() or True) else (None, None)
check("an invented quote drops the hypothesis", hyps == [] and winner is None and "not in the evidence" in " ".join(i.feedback),
      i.feedback)

# 3. Not 'solved' until two different evidence items support it and rivals are out
i.evidence.append({"id": "E99", "source": "x", "text": 'media.class = "Audio/Sink"', "kind": "local", "round": 0})
one = {"hypotheses": [{"id": "H1", "cause": "The default input is the speaker monitor", "confidence": 0.9,
                       "quotes": [{"E": "E99", "text": 'media.class = "Audio/Sink"'}]},
                      {"id": "H2", "cause": "Headset in A2DP", "confidence": 0.6, "quotes": [{"E": "E99", "text": "Audio/Sink"}]}],
       "solved": True}
_, w = i.judge(one)
check("one evidence item and a strong rival → not solved yet", w is None and "two different evidence items" in " ".join(i.feedback),
      i.feedback)

# 4. Mic on the speaker monitor: a test confirms, set-default fixes it, the check passes
mic = {"default": 44}
def src_inspect():
    return (0, 'id 44\n  * media.class = "Audio/Sink"') if mic["default"] == 44 else (0, 'id 73\n  * media.class = "Audio/Source"')
world = World({"wpctl inspect @DEFAULT_AUDIO_SOURCE@": src_inspect,
               "wpctl status": (0, "Sources:\n  44. Speaker monitor [default]\n  73. Headset mic"),
               "wpctl inspect 73": (0, 'id 73\n  * media.class = "Audio/Source"\n  * node.description = "Headset mic"')})
import actuators.shell as shell  # noqa: E402
real_confirmed = shell.run_command_confirmed

def fake_confirmed(cmd):
    world.ran.append(cmd)
    if cmd == "wpctl set-default 73":
        mic["default"] = 73
    return f"Ran '{cmd}' successfully (no output)."
inv.CHANGE = lambda cmd: (fake_confirmed(cmd), '')

r1 = {"hypotheses": [{"id": "H1", "cause": "The default input is the speaker monitor, not a microphone", "confidence": 0.7,
                      "quotes": [{"E": "E2", "text": 'media.class = "Audio/Sink"'}], "test": "wpctl inspect 73"},
                     {"id": "H2", "cause": "No microphone exists", "confidence": 0.3,
                      "quotes": [{"E": "E1", "text": "Speaker monitor"}], "test": "systemctl restart pipewire"}]}
r2 = {"hypotheses": [{"id": "H1", "cause": "The default input is the speaker monitor, not a microphone", "confidence": 0.9,
                      "quotes": [{"E": "E2", "text": 'media.class = "Audio/Sink"'},
                                 {"E": "E9", "text": 'node.description = "Headset mic"'}]},
                     {"id": "H2", "cause": "No microphone exists", "confidence": 0.05, "quotes": [{"E": "E1", "text": "73. Headset mic"}]}],
      "solved": True, "winner": "H1"}
fx = {"steps": [{"command": "wpctl set-default 73", "why": "switch the default input to the headset mic", "rollback": "wpctl set-default 44"}],
      "summary": "Your input was the speaker monitor."}
llm = scripted(r1, r2, fix=fx)
i = make("the mic is not working", world, llm)
out = i.run()
check("mic: the changing 'test' was refused, the read-only one ran",
      "wpctl inspect 73" in i.tests_run and not any("systemctl restart" in t for t in i.tests_run), i.tests_run)
check("mic: refused test reported back to the model", any("refused" in u for u in llm.calls[1:2]))
check("mic: fixed with wpctl set-default and verified", out["state"] == "fixed" and "wpctl set-default 73" in world.ran, out)

# 5. A fix that doesn't make the check pass is rolled back and the theory refuted
mic["default"] = 44

def no_effect(cmd):
    world.ran.append(cmd)
    return f"Ran '{cmd}' successfully (no output)."
inv.CHANGE = lambda cmd: (no_effect(cmd), '')
fx_wrong = {"steps": [{"command": "systemctl --user restart wireplumber", "why": "restart the audio session manager",
                       "rollback": ""}], "summary": "x"}
giveup = {"hypotheses": [], "solved": False}
r2b = {"hypotheses": [{"id": "H1", "cause": "The default input is the speaker monitor, not a microphone", "confidence": 0.9,
                       "quotes": [{"E": "E2", "text": 'media.class = "Audio/Sink"'}, {"E": "E1", "text": "Speaker monitor [default]"}]}],
       "solved": True}
llm = scripted(r2b, giveup, fix=fx_wrong)
world.ran.clear()
i = make("the mic is not working", world, llm)
out = i.run()
check("a fix that didn't work → theory refuted, honest 'couldn't pin it down'",
      i.refuted and "didn't make the check pass" in i.refuted[0] and out["state"] == "unsolved", (out, i.refuted))
inv.CHANGE = inv._guarded_change

# 6. Web suggestions can't win on their own
world = World({"journalctl": (0, "")})
web_only_llm = scripted({"hypotheses": [], "need_web": True, "web_query": "hci0: command 0xfc61 tx timeout"},
                        {"hypotheses": [{"id": "H1", "cause": "Realtek firmware hang", "confidence": 0.95,
                                         "quotes": [{"E": "W1", "text": "Realtek firmware hang"}]}], "solved": True})
queries = []


def bt_research(question, **kw):
    queries.append(question)
    return {"leads": [{"type": "cause", "claim": "Realtek firmware hang", "fix": "reload btusb", "score": 2.0,
                       "domains": 1, "official": False, "matched": [], "other_hardware": False, "newer_kernel": [],
                       "fixed_in": [], "authority": 1.0,
                       "sources": [{"url": "https://example.org/bt", "domain": "example.org", "rank": "report",
                                    "quote": "Realtek firmware hang", "title": "bt"}]}],
            "patches": [], "suggestions": {}, "pages": [{"url": "https://example.org/bt"}]}


i = make("bluetooth stopped working", world, web_only_llm, research=bt_research)
out = i.run()
check("web search used the error text (numbers stripped)", queries and "tx timeout" in queries[0] and "0xfc61" not in queries[0], queries)
check("a cause supported only by web text is not accepted", out["state"] == "unsolved", out)

# 7. Code-bug path writes a report instead of 'fixing'
bug_llm = scripted(tts_round, fix={"steps": [], "code_bug": True, "summary": "bug"})
tts_state["tts"]["ok"] = False
world = World({"wpctl": (0, "Sinks: * 52. Ryzen HD Audio Controller Analog Stereo")}, tts_state)
selfcheck.daemon_state = world.state
i = make("you stopped talking", world, bug_llm)
out = i.run()
check("a bug in DEMASCAS's own code → bug report, no fix attempted", out["state"] == "bug" and os.path.exists(out["bug_report"])
      and not acted, out)

# 7b. A bug in a kernel driver isn't "my own code" (2026-11-25: the rtw89 Wi-Fi warning was announced as one)
i = make("my wifi keeps dropping", World({}), scripted({}))
check("a Linux driver's bug isn't called DEMASCAS's own code; DEMASCAS's own subsystem still is",
      not i._own_code({"cause": "driver rtw89_8852bte has a receive path bug in kernel 7.0.0-43-generic"})
      and make("you stopped talking", World({}), scripted({}))._own_code({"cause": "the TTS worker hangs"}))

# 8. Unproven best guess → offered as a plan to approve, never automatic; doctor_fix('diagnosis') returns it
guess_llm = scripted({"hypotheses": [{"id": "H1", "cause": "Wi-Fi power saving drops the connection", "confidence": 0.65,
                                      "quotes": [{"E": "E1", "text": "disconnected:none"}]}]}, giveup,
                     fix={"steps": [{"command": "sudo sed -i 's/wifi.powersave = 3/wifi.powersave = 2/' /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf",
                                 "why": "turn off Wi-Fi power saving"},
                                {"command": "nmcli radio wifi on", "why": "turn Wi-Fi on"}],
                      "summary": "Power saving."})
world = World({"nmcli -t general": (0, "disconnected:none:enabled:enabled:enabled:enabled")})
i = make("my wifi keeps disconnecting", world, guess_llm)
out = i.run()
d = inv.load_diagnosis()
check("unproven guess → offered, nothing run automatically",
      out["state"] == "offered" and "best guess" in out["speech"] and not any("nmcli radio" in c for c in world.ran), out)
check("a config edit gets a backup step first", d["steps"][0].get("backup") and d["steps"][0]["command"].startswith("sudo cp -a /etc/NetworkManager"),
      d["steps"][:1])
plan = json.loads(job.doctor_fix("diagnosis"))
check("doctor_fix('diagnosis') hands the fix to the planner with its case id",
      plan["doctor"] and plan["case_id"] == i.id and len(plan["steps"]) >= 3, plan)

# 9. Case memory: only a proven fix, recalled as a lead
check("an unproven case isn't remembered", not any(c["id"] == i.id for c in cases.load()))
inv.case_result(i.id, True)
check("after the plan succeeded it is", any(c["id"] == i.id for c in cases.load()))
m = cases.match("network", "wifi keeps dropping out", "nmcli: disconnected:none:enabled")
check("a similar complaint with the same evidence recalls it", m and m["id"] == i.id, m)
check("the same words in another part of the system don't", cases.match("bluetooth", "my wifi keeps disconnecting", "") is None)
check("'forget that fix' forgets the latest", "Forgot" in cases.forget("that fix") and not any(c["id"] == i.id for c in cases.load()))

# 10. Reproducer proposed by the model must show the problem now
world = World({"pgrep -a spotify": (1, "")})
i = make("spotify won't open", world, scripted(giveup))
i._accept_reproducer({"command": "pgrep -a spotify", "ok_if": {"regex": "spotify"}})
check("a reproducer that fails now is accepted", i.reproducer and i.rep_failing)
i2 = make("spotify won't open", World({"pgrep -a spotify": (0, "123 spotify")}), scripted(giveup))
i2._accept_reproducer({"command": "pgrep -a spotify", "ok_if": {"regex": "spotify"}})
check("one that already passes is rejected", i2.reproducer is None and "passes already" in " ".join(i2.feedback))
i2._accept_reproducer({"command": "systemctl restart x", "ok_if": {"exit": 0}})
check("a changing reproducer is rejected", i2.reproducer is None)

# 11. A check that already passes at the start can't "prove" a fix; steps stop once it's fixed
world = World({"wpctl get-volume": (0, "Volume: 0.94"), "wpctl status": (0, "Sinks: * 44. Ryzen [vol: 0.94]")})
llm = scripted({"hypotheses": [{"id": "H1", "cause": "The sound client stopped", "confidence": 0.9,
                                "quotes": [{"E": "E1", "text": "44. Ryzen [vol: 0.94]"}, {"E": "E3", "text": "Volume: 0.94"}]}],
                "solved": True},
               fix={"steps": [{"command": "systemctl --user restart wireplumber", "why": "restart the sound system"}]})
i = make("system sounds don't play anymore", world, llm)
inv.CHANGE = lambda cmd: (fake_confirmed(cmd), '')
out = i.run()
check("a passing check proves nothing → 'is it working now?', not 'fixed'",
      i.reproducer is None and out["state"] == "applied" and "Is it working now" in out["speech"], out)
check("…and nothing is remembered until the user says it worked", not any(c["id"] == i.id for c in cases.load()))

state = {"muted": True, "volume_changed": False}

def vol():
    return (0, "Volume: 0.94 [MUTED]") if state["muted"] else (0, "Volume: 0.94")

def apply(cmd):
    world.ran.append(cmd)
    if cmd == "wpctl set-mute @DEFAULT_AUDIO_SINK@ 0":
        state["muted"] = False
    if cmd.startswith("wpctl set-volume"):
        state["volume_changed"] = True
    return f"Ran '{cmd}' successfully (no output)."
inv.CHANGE = lambda cmd: (apply(cmd), '')
world = World({"wpctl get-volume": vol, "wpctl status": (0, "Sinks: * 44. Ryzen [vol: 0.94 MUTED]")})
llm = scripted({"hypotheses": [{"id": "H1", "cause": "The speakers are muted", "confidence": 0.95,
                                "quotes": [{"E": "E1", "text": "44. Ryzen [vol: 0.94 MUTED]"}, {"E": "E3", "text": "Volume: 0.94 [MUTED]"}]}],
                "solved": True},
               fix={"steps": [{"command": "wpctl set-mute @ false", "why": "unmute the speakers"},
                              {"command": "wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.6", "why": "set a normal volume"}]})
i = make("the sound is not working", world, llm)
out = i.run()
check("'wpctl set-mute @ false' is repaired to a real command", "wpctl set-mute @DEFAULT_AUDIO_SINK@ 0" in world.ran, world.ran)
check("fixed after the first step — the volume step never ran", out["state"] == "fixed" and not state["volume_changed"], (out, world.ran))
inv.CHANGE = inv._guarded_change

# 12. JSON state quoted as fields from different lines still counts (each fragment must be there)
i = make("x", World({}), scripted(giveup))
i.add("DEMASCAS daemon state", "tts.engine = \"kokoro\"\ntts.phase = \"write\"\ntts.queue = 3\ntts.stuck = true\ntts.ok = false")
good, _ = i._grounded({"quotes": [{"E": "E1", "text": '"phase": "write", "stuck": true, "ok": false'}]})
bad, _ = i._grounded({"quotes": [{"E": "E1", "text": '"phase": "write", "stuck": false'}]})
check("fragments of one item are accepted; a wrong value isn't", len(good) == 1 and not bad, (good, bad))

# 13. A reversible fix for a confident guess is tried when a failing check judges it
tts_state["tts"].update(ok=False, stuck=True)
guess = {"hypotheses": [{"id": "H1", "cause": "The TTS worker is stuck", "confidence": 0.75,
                         "quotes": [{"E": "E1", "text": "tts.stuck = true"}]}]}
world = World({"wpctl": (0, "Sinks: * 52. Ryzen")}, tts_state)
selfcheck.daemon_state = world.state

def reset_fix(user):
    return {"steps": [{"command": "demascas:reset_tts", "why": "rebuild my voice"}]}
i = make("you stopped talking", world, scripted(guess, fix=reset_fix))
real_act = None
i.act = lambda name, args=None: (acted.append(name), tts_state["tts"].update(ok=True, stuck=False))
out = i.run()
check("a 0.75 guess with a reversible fix and a failing check is tried — and proven", out["state"] == "fixed", out)

# 14. The usual check passes now: say it looks fine, don't offer a fix
world = World({"bluetoothctl show": (0, "Powered: yes")})
i = make("my bluetooth stopped working earlier", world,
         scripted({"hypotheses": [{"id": "H1", "cause": "A temporary glitch", "confidence": 0.65,
                                   "quotes": [{"E": "E1", "text": "Powered: yes"}]}]}))
out = i.run()
check("works right now → 'looks fine', no fix offered", out["state"] == "looks_fine" and "pending_tool" not in out
      and "looks fine" in out["speech"], out)

# 15. An unfilled template is never a fix; a failing fix is "didn't work", not "I tried something"
check("'wpctl set-default <source id>' is refused", inv.classify_fix("wpctl set-default <source id>") == "refused")
world = World({"pgrep -a spotify": (1, ""), "journalctl": (0, "")})
llm = scripted({"hypotheses": [{"id": "H1", "cause": "The unit is broken", "confidence": 0.9,
                                "quotes": [{"E": "E1", "text": "x"}]}]}, giveup)
fails = []
inv.CHANGE = lambda cmd: (fails.append(cmd) or "[-] Command failed (exit 1): " + cmd, "")
i = make("spotify won't open", world, llm)
i.reproducer, i.rep_failing = {"kind": "command", "command": "pgrep -a spotify", "ok_if": {"regex": "spotify"}}, True
winner = {"id": "H1", "cause": "The service is stuck", "confidence": 0.9, "quotes": []}
done = i.apply_auto([{"kind": "auto", "command": "systemctl --user restart wireplumber", "why": "restart it", "rollback": ""}])
check("a failed fix step isn't counted as done and refutes its theory", done == [] and i.refuted, (done, i.refuted))
inv.CHANGE = inv._guarded_change

# 16. No microphone at all → the fix is to connect one (a manual step), not a command
world = World({"wpctl inspect @DEFAULT_AUDIO_SOURCE@": (0, 'id 44\n  * media.class = "Audio/Sink"')})
llm = scripted({"hypotheses": [{"id": "H1", "cause": "There's no microphone", "confidence": 0.9,
                                "quotes": [{"E": "E1", "text": "no microphone, so I can't hear you"},
                                           {"E": "E2", "text": 'media.class = "Audio/Sink"'}]}], "solved": True},
               fix={"steps": [{"command": "wpctl set-default <source id>"}]})
nomic = [{"id": "no_microphone", "area": "hardware", "severity": "warning",
          "title": "There's no microphone, so I can't hear you", "detail": "PipeWire has no input device.", "fix": None}]
said.clear()
i = inv.Investigation("the mic is not working", llm=llm, runner=world.runner, state=world.state,
                      announce=lambda *a, **k: None, act=lambda *a: None, settle=0, doctor_findings=nomic, apps={},
                      **OFFLINE)
out = i.run()
d = inv.load_diagnosis()
check("no mic → 'connect your headset or a mic', nothing run", out["state"] == "offered" and d["steps"][0]["kind"] == "manual"
      and "headset" in d["steps"][0]["manual"], (out, d.get("steps")))

# 17. A device whose driver provides nothing: hardware map → driver source → research → a driver patch (not "connect
#     a mic"), with an exact undo; the case is remembered by the hardware's fingerprint
from core.doctor import kernel  # noqa: E402
GAP = {"bus": "pci", "addr": "0000:06:00.5", "class": "0480", "name": "Multimedia controller: Audio Coprocessor (rev 62)",
       "id": "1022:15e2", "subsystem": "103c:8e35", "revision": "0x62", "driver": "snd_rpl_pci_acp6x", "driver_desc": "",
       "candidates": ["snd_pci_acp3x", "snd_pci_acp6x", "snd_sof_amd_acp63"], "produces": "sound", "made": [], "cards": [],
       "gap": "produces nothing"}
HWMAP = ("PCI 0000:06:00.5 Audio Coprocessor [1022:15e2 rev 0x62]\n  driver in use: snd_rpl_pci_acp6x\n"
         "  sound cards it provides: NONE\n!! Audio Coprocessor is held by snd_rpl_pci_acp6x but provides no sound cards")
seen = {"sources": [], "research": [], "patch": []}


def fake_source(module, gap, machine):
    seen["sources"].append(module)
    return (f"{module}: revision check pci-acp6x.c:163: switch (pci->revision) case 0x60: case 0x6f: → this device's "
            f"revision 0x62: NOT listed — the probe rejects or ignores this device") if module == "snd_pci_acp6x" else f"{module}: listed"


def fake_research(question, **kw):
    seen["research"].append((question, kw.get("budget"), kw.get("kind"), kw.get("queries")))
    return {"leads": [{"type": "fix", "claim": "Yellow Carp driver needs revision 0x62 and a DMI quirk", "fix": "DKMS module",
                       "score": 9.0, "domains": 2, "official": False, "matched": ["device 1022:15e2"], "other_hardware": False,
                       "newer_kernel": [], "fixed_in": [], "authority": 2.5,
                       "sources": [{"url": "https://github.com/someone/acp6x-dkms", "domain": "github.com", "rank": "answer",
                                    "quote": "accept revision 0x62", "title": "x"}]}],
            "patches": [{"url": "https://github.com/torvalds/linux/commit/abc123", "official": True, "kind": "patch",
                         "title": "ASoC: amd: yc: add quirk", "text": "+\t\tDMI_MATCH(DMI_BOARD_NAME, \"8E35\"),"}],
            "suggestions": {}, "pages": [{"url": "u"}]}


def fake_driver_patch(module, goal, context="", hints="", blacklist=(), device="", llm=None, **kw):
    seen["patch"].append({"module": module, "goal": goal, "hints": hints, "blacklist": list(blacklist), "device": device,
                          "llm": llm, "context": context})
    name, ver = f"demascas-{module.replace('_', '-')}", "20261125"
    return {"ok": True, "pkg": "/tmp/pkg", "name": name, "version": ver, "module": module, "blacklist": list(blacklist),
            "device": device, "changed": 3, "diff": "+ case 0x62:", "modules": ["snd-pci-acp6x"],
            "undo": kernel.driver_undo_command(name, ver, module, list(blacklist)),
            "steps": kernel.driver_install_steps("/tmp/pkg", name, ver, module, list(blacklist), device)}


real_dp = kernel.driver_patch
kernel.driver_patch = fake_driver_patch
world = World({"wpctl status": (0, "Sources:\n  *   61. USB Audio Device Mono"),
               "arecord -l": (0, "card 1: Device [USB Audio Device]"),
               "wpctl inspect @DEFAULT_AUDIO_SOURCE@": (0, 'media.class = "Audio/Source"')})
hw_rounds = scripted({"hypotheses": [{"id": "H1", "cause": "The coprocessor is held by a driver without microphone support; "
                                      "the Yellow Carp driver rejects revision 0x62", "confidence": 0.9,
                                      "quotes": [{"E": "E1", "text": "but provides no sound cards"},
                                                 {"E": "E2", "text": "card 1: Device [USB Audio Device]"}]}],
                      "solved": True, "winner": "H1"},
                     fix={"steps": [{"command": "sudo update-initramfs -u", "why": "rebuild initramfs"},
                                    {"write": {"path": "/etc/modprobe.d/demascas-x.conf", "content": "blacklist snd_rpl_pci_acp6x\n"}},
                                    {"driver_patch": {"module": "snd-pci-acp6x", "device": "0000:06:00.5",
                                                      "goal": "accept PCI revision 0x62", "blacklist": ["snd_rpl_pci_acp6x", "snd_hda_intel"]},
                                     "why": "patch the driver"}],
                          "summary": "The built-in mic needs a patched driver.",
                          "reproducer": {"command": "arecord -l", "ok_if": {"contains": "acp6x"}}})
code_llm = lambda system, user: ""
i = make("the laptop's built-in microphone doesn't work", world, hw_rounds, research=fake_research,
         hardware=lambda area: (HWMAP, [GAP]), driver_source=fake_source, code_llm=code_llm,
         doctor_findings=nomic)
check("built-in mic: the 'a mic is the default input' check can't judge it", i.reproducer is None)
out = i.run()
d = inv.load_diagnosis()
check("the hardware map is evidence", any("hardware and drivers" in e["source"] for e in i.evidence))
check("the official source of the holding driver and the closest candidates is read",
      seen["sources"][:2] == ["snd_rpl_pci_acp6x", "snd_pci_acp6x"] and any(e["kind"] == "source" for e in i.evidence), seen["sources"])
check("a driver gap starts deep hardware research at once", seen["research"] and seen["research"][0][1] == "deep"
      and seen["research"][0][2] == "hardware" and "1022:15e2" in " ".join(seen["research"][0][3]), seen["research"])
check("research leads and official patches become evidence", any(e["kind"] == "web" and "official kernel" in e["source"]
                                                                  for e in i.evidence))
p0 = seen["patch"][0] if seen["patch"] else {}
check("the fix is a driver patch with the code model, the web's patches as hints, only the holding driver blocked",
      p0.get("module") == "snd_pci_acp6x" and p0.get("llm") is code_llm and "8E35" in p0.get("hints", "")
      and p0.get("blacklist") == ["snd_rpl_pci_acp6x"] and p0.get("device") == "0000:06:00.5", p0)
check("not the 'connect a microphone' manual step, though the system check says there's no mic",
      out["state"] == "offered" and d["steps"] and d["steps"][0]["kind"] == "ask"
      and "dkms install -m demascas-snd-pci-acp6x" in d["steps"][0]["command"], (out, d.get("steps")))
check("steps the model added around the driver fix (initramfs, another blacklist) are dropped",
      all("dkms" in s["command"] or s["command"].startswith("readlink") for s in d["steps"] if s["kind"] != "manual")
      and any("Dropped next to the driver fix" in l for l in i.log), [s["command"][:60] for s in d["steps"]])
check("the install step carries the exact undo", d["steps"][0]["rollback"].startswith("sudo modprobe -r")
      and "snd_rpl_pci_acp6x" in d["steps"][0]["rollback"])
check("a reproducer that fails now was accepted (arecord shows no coprocessor card)",
      (i.reproducer or {}).get("command") == "arecord -l" and i.rep_failing)
check("the case carries the hardware fingerprint and the driver package",
      "1022:15e2 rev 0x62" in d["case"]["fingerprint"] and d["case"]["driver"]["name"] == "demascas-snd-pci-acp6x")
print(inv.case_result(d["case_id"], True))
m = cases.match("mic", "no microphone on this laptop at all", "unrelated evidence", fingerprint=["1022:15e2 rev 0x62", "board 8E35"])
check("the same hardware recalls the case even when worded differently", m and m["id"] == d["case_id"], m)
check("…but another device with the same board doesn't", cases.match("mic", "no microphone on this laptop at all", "",
                                                                    fingerprint=["10de:22eb rev 0xa1", "board 8E35"]) is None)
check("after a kernel change a driver fix is re-checked once: a failing check is reported, a passing one isn't",
      [c["id"] for c in cases.recheck_after_kernel_change("7.1.0-1-generic", check=lambda rep: False)] == [d["case_id"]]
      and cases.recheck_after_kernel_change("7.1.0-1-generic", check=lambda rep: False) == []
      and cases.recheck_after_kernel_change("7.2.0-1-generic", check=lambda rep: True) == [])

# 17b. Proof rules with source evidence and JSON-escaped quotes
i = make("the laptop's built-in microphone doesn't work", world, scripted({}), research=fake_research,
         hardware=lambda area: (HWMAP, [GAP]), driver_source=fake_source, code_llm=code_llm)
i.evidence = []
e1 = i.add("hardware map", HWMAP)
s1 = i.add("official driver source", "revision check pci-acp6x.c:163:\n\tswitch (pci->revision) {\n\tcase 0x60:\n"
           "→ this device's revision 0x62: NOT listed", kind="source")
w1 = i.add("web", "people say the RPL driver has no mic", kind="web")
hyps, win = i.judge({"hypotheses": [{"id": "H1", "cause": "wrong driver", "confidence": 0.85,
                                     "quotes": [{"E": e1, "text": "but provides no sound cards"},
                                                {"E": s1, "text": "revision check pci-acp6x.c:163:\\n\\tswitch (pci->revision)"}]}]})
check("a JSON-escaped multi-line quote still matches its evidence", hyps and len(hyps[0]["quotes"]) == 2, (hyps, i.feedback))
check("one local item + the official source read for this device prove a cause", win is not None, i.feedback)
hyps, win = i.judge({"hypotheses": [{"id": "H1", "cause": "wrong driver", "confidence": 0.85,
                                     "quotes": [{"E": e1, "text": "but provides no sound cards"},
                                                {"E": w1, "text": "people say the RPL driver has no mic"}]}]})
check("…but web text never does", win is None)

# 18. An "official" patch must really be official and come from the evidence
seen["patch"].clear()
bad_fix = scripted({"hypotheses": [{"id": "H1", "cause": "driver rejects revision 0x62", "confidence": 0.9,
                                                           "quotes": [{"E": "E1", "text": "but provides no sound cards"},
                                                                      {"E": "E2", "text": "card 1: Device [USB Audio Device]"}]}],
                                            "solved": True},
                   fix={"steps": [{"upstream_patch": {"url": "https://github.com/someone/acp6x-dkms/commit/deadbeef",
                                                       "module": "snd_pci_acp6x", "device": "0000:06:00.5"}}], "summary": "x"})
i = make("the laptop's built-in microphone doesn't work", world, bad_fix, research=fake_research,
         hardware=lambda area: (HWMAP, [GAP]), driver_source=fake_source, code_llm=code_llm)
out = i.run()
check("a community repo's commit is never applied — DEMASCAS writes its own change to the official source instead",
      any("Upstream patch refused" in l for l in i.log) and len(seen["patch"]) == 1, (i.log, seen["patch"]))

# 19. The model proposes nothing usable for a driver-gap cause → the change code read off the official source
seen["patch"].clear()


def source_with_verdict(module, gap, machine):
    v = {"module": module, "rel": "sound/soc/amd/x", "id_listed": True, "rev_check": "pci-acp6x.c:163",
         "rev_listed": module != "snd_pci_acp6x", "dmi_file": "acp6x-mach.c", "dmi_listed": False}
    return fake_source(module, gap, machine), v


useless = scripted({"hypotheses": [{"id": "H1", "cause": "snd_rpl_pci_acp6x holds the coprocessor and provides no sound cards",
                                    "confidence": 0.9, "quotes": [{"E": "E1", "text": "but provides no sound cards"},
                                                                  {"E": "E2", "text": "card 1: Device [USB Audio Device]"}]}],
                    "solved": True},
                   fix={"steps": [{"write": {"path": "/etc/asound.conf", "content": "x"}}], "summary": "x"})
i = make("the laptop's built-in microphone doesn't work", world, useless, research=fake_research,
         hardware=lambda area: (HWMAP, [GAP]), driver_source=source_with_verdict, code_llm=code_llm)
i.machine_hint = None
out = i.run()
p0 = seen["patch"][0] if seen["patch"] else {}
check("no usable fix from the model → the driver change derived from the official source is offered",
      out["state"] == "offered" and p0.get("module") == "snd_pci_acp6x" and "revision 0x62" in p0.get("goal", "")
      and any("derive" in l or "the source shows" in l for l in i.log), (out, p0, i.log[-4:]))
check("…and the fix prompt showed the model that suggestion", any("code suggests" in c for c in useless.calls))
kernel.driver_patch = real_dp

# ── log reading ──
entries = selfcheck.parse_log(["2026-11-23 10:00:00 [!] Tool error #1: x", "continuation line",
                               "2020-01-01 00:00:00 old"], minutes=60, now=time.mktime(time.strptime("2026-11-23 10:10:00", "%Y-%m-%d %H:%M:%S")))
check("log lines carry their time; old lines are left out", len(entries) == 2 and entries[1][1] == "continuation line", entries)
summary = selfcheck.summarize_log([(1.0, "[!] Tool error #1: x")] * 3 + [(2.0, "fine")])
check("log errors are grouped with a count", "3×" in summary, summary)

selfcheck.daemon_state = real_state
print(f"\n{'all passed' if not failures else f'{failures} failed'}")
sys.exit(1 if failures else 0)
