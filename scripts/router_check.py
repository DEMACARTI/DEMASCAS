#!/usr/bin/env python3
"""Replay spoken commands through the tool router and check the right tools are offered.

    ../venv/bin/python scripts/router_check.py

Cases come from real sessions: when the router left the right tool out, the model
improvised (it "counted" tabs by pressing Ctrl+W and closed two of them).
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "server"))

from core.toolbox import TOOLS  # noqa: E402
from tool_router import select_tools_for_query  # noqa: E402

# (command, tools that must be offered, tools that must not be)
CASES = [
    # 2026-11-25 log: the model guessed date arithmetic three times (2.5 months, 2 months, 67 days — it's 37) and had
    # no terminal for Bluetooth/Wi-Fi; the general hands are always offered now
    ("how long is it left for 2027 to come?", {"calculate"}, set()),
    ("run a fresh Bluetooth scan and list nearby devices", {"run_command", "learn_how_to"}, set()),
    ("connect to Wi-Fi network named 'admission'", {"run_command"}, set()),
    ("I want you to open the chat with the name Rohan Mehra", {"open_chat"}, set()),
    ("open Rohan's chat in WhatsApp", {"open_chat"}, set()),
    # screen tasks (2026-11-25 logs): read everything on screen, then do it
    ("read the screen, understand the problem and write the solution where my cursor is", {"do_screen_task"}, set()),
    ("look at this error in my terminal and then tell me what's wrong", {"do_screen_task"}, set()),
    ("I have currently opened a coding problem on my browser and I want to look at it and generate a solution "
     "for it in the code editor", {"do_screen_task"}, set()),
    ("my wifi keeps disconnecting every few minutes", {"troubleshoot"}, set()),
    ("your TTS is not working, can you look into what happened?", {"troubleshoot"}, {"search_web"}),
    ("Brave keeps crashing when I open YouTube", {"troubleshoot"}, set()),
    ("how many tabs are open right now in Brave browser", {"browser_tab_summary"}, set()),
    ("I wanted to know how many tabs are open in the browser", {"browser_tab_summary"}, set()),
    ("close the duplicate browser tabs", {"browser_close_duplicate_tabs"}, set()),
    ("open a new tab", {"browser_new_tab"}, set()),
    ("switch to the second tab", {"browser_switch_to_tab"}, set()),
    ("what are you currently seeing on the screen?", {"describe_screen"}, set()),
    ("check if PowerPoint is installed on my system or not", {"run_command"}, set()),
    ("find my resume pdf in downloads", {"find_file", "open_file"}, {"open_url"}),
    ("what did I do today", {"activity_summary"}, set()),
    ("how long was I on YouTube this week", {"activity_summary"}, set()),
    ("forget everything about youtube", {"forget_activity"}, set()),
    ("pause learning for an hour", {"pause_learning"}, set()),
    ("do my morning setup", {"run_routine"}, set()),
    ("what routines have you learned about me", {"list_routines"}, set()),
    ("watch me, this is my study setup", {"teach_routine"}, set()),
    ("forget my evening routine", {"forget_routine"}, set()),
    ("why is my computer so slow", {"system_check"}, set()),
    ("I wanted to check if Brave browser YouTube has opened or not", {"browser_tab_summary"}, set()),
    ("open youtube in brave", {"open_url"}, set()),
    ("can you free up some disk space", {"system_check"}, set()),
    ("are there any errors on my laptop", {"system_check"}, set()),
    ("make a presentation about our quarterly results", {"ask_specialist"}, {"search_web"}),
    ("what's connected to my laptop right now", {"whats_connected"}, set()),
    ("research the pros and cons of solid state batteries", {"research"}, set()),
    ("is my phone working", {"device_status"}, set()),
    ("why won't my usb drive show up", {"device_status"}, set()),
    ("what are you watching on my laptop", {"watch_report"}, set()),
    ("how prepared are you for an emergency", {"readiness_report"}, set()),
    ("prepare a rescue kit for emergencies", {"prepare_rescue_kit"}, set()),
    ("find other computers nearby", {"nearby_computers"}, set()),
    ("scan the usb drive for viruses", {"scan_usb_drive"}, set()),
    ("who won the match yesterday", {"smart_search"}, set()),
    ("find out about the new iphone", {"smart_search"}, set()),
    ("what's the latest linux kernel version", {"smart_search"}, set()),
    ("what's the weather like in Mumbai", {"get_weather"}, set()),
    ("give me the latest news about AI", {"get_news"}, set()),
    ("read this article https://example.com/post", {"read_webpage"}, set()),
    ("open spotify", {"open_application"}, set()),
    ("what did you change on my computer today", {"list_changes"}, set()),
    ("undo the last change", {"undo_change"}, set()),
    ("my bluetooth headset won't connect", {"troubleshoot"}, set()),
    ("check my system for problems", {"system_check"}, set()),
    ("how's the investigation going", {"troubleshoot_status"}, set()),
    ("write a python script that renames my photos by date", {"ask_specialist"}, set()),
    ("how much space do your skills use", {"skills_disk_usage"}, set()),
    ("who won the cricket world cup final", {"smart_search"}, set()),
    ("what's the price of gold today", {"smart_search"}, set()),
    ("why isn't my arduino showing up", {"device_status"}, set()),
    ("copy the photos from my phone", {"phone_import_photos"}, set()),
    ("send this file to my other laptop", {"send_to_device"}, set()),
    ("design a poster for the college fest", {"ask_specialist"}, set()),
    ("think hard about whether I should switch jobs", {"ask_specialist"}, set()),
    ("write verilog for a uart transmitter", {"ask_specialist"}, set()),
]


def main() -> int:
    failed = 0
    for command, need, avoid in CASES:
        got = {t["function"]["name"] for t in select_tools_for_query(command, TOOLS)}
        missing, unwanted = need - got, avoid & got
        ok = not missing and not unwanted
        failed += not ok
        print(f"{'✓' if ok else '✗'} {command}")
        if not ok:
            print(f"    offered: {sorted(got)}")
            if missing:
                print(f"    missing: {sorted(missing)}")
            if unwanted:
                print(f"    should not offer: {sorted(unwanted)}")
    print(f"\n{len(CASES) - failed}/{len(CASES)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
