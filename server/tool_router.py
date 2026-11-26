"""
DEMASCAS — server/tool_router.py
Smart tool filtering: sends only 3-5 relevant tools per query instead of all 21+.

Qwen 3B performs dramatically better with fewer tool schemas in context.
This module categorizes tools and matches user intent to select the
smallest relevant subset.
"""

import re

# ── File search keywords — triggers find_file + open_file inclusion ──

FILE_SEARCH_KEYWORDS = [
    "open", "find", "search", "look for", "locate", "show me",
    "pdf", "ppt", "pptx", "doc", "docx", "xlsx", "xls", "txt", "zip",
    "mp4", "mp3", "jpg", "png", "csv",
    "file", "folder", "document", "certificate", "named", "called",
    "with name", "in downloads", "in documents", "in desktop", "download",
]


def should_exclude_open_url(query: str) -> bool:
    """Return True if open_url should be excluded from tool set.
    Excludes open_url when query is clearly about local files, not web navigation."""
    local_file_signals = [
        "pdf", "ppt", "pptx", "doc", "docx", "file", "folder",
        "in downloads", "in documents", "named", "called", "certificate",
        "xlsx", "xls", "txt", "zip", "mp4", "mp3",
    ]
    web_signals = [
        "http", "www", "website", "google", "open browser",
        "navigate to", ".com", ".org", ".io", ".net", ".edu",
    ]
    q = query.lower()
    has_local = any(s in q for s in local_file_signals)
    has_web = any(s in q for s in web_signals)
    return has_local and not has_web


# ── Tool categories ──────────────────────────────────────────────────

TOOL_CATEGORIES = {
    "ui_interaction": [
        "click_ui_element", "type_text", "type_text_into_element",
        "scroll_direction", "drag_element", "find_and_click",
        "right_click_element", "scroll_to_element",
    ],
    "app_management": [
        "open_application", "quit_application", "activate_application",
        "list_running_applications", "list_installed_applications",
        "wait_for_app_ready",
    ],
    "web_browsing": [
        "open_url", "search_web", "read_webpage", "switch_tab",
    ],
    "media": ["media_control", "web_youtube_search", "web_youtube_play_first"],
    "tabs": [
        "browser_tab_summary", "browser_close_duplicate_tabs", "browser_new_tab",
        "browser_list_tabs", "browser_switch_to_tab", "browser_close_tab",
    ],
    "browser": [
        "browser_navigate", "browser_navigate_and_wait",
        "browser_new_tab", "browser_close_tab",
        "browser_list_tabs", "browser_switch_to_tab",
        "browser_back", "browser_forward", "browser_reload", "browser_get_title",
        "open_url_and_wait", "browser_wait_for_element", "wait_for_element",
        "browser_get_page_text", "browser_get_links", "browser_get_inputs",
        "browser_click", "browser_click_text",
        "browser_type", "browser_type_by_label", "browser_press_key",
        "browser_scroll", "browser_scroll_to_element",
        "browser_fill_form", "browser_select_option",
        "browser_wait_for_element", "browser_wait_for_page_load",
        "browser_get_dom_summary", "browser_get_url", "browser_snapshot", "browser_click_ref",
        "browser_get_page_html", "browser_click_xpath", "browser_check_checkbox",
        "browser_submit_form", "browser_element_exists",
    ],
    "web_agent": [
        "web_analyze_page", "web_scan_for_obstacles", "web_handle_obstacle",
        "web_execute_goal", "web_smart_click",
    ],
    "gmail_browser": [
        "gmail_compose_draft", "gmail_read_email",
        "browser_type", "browser_click_text",
    ],
    "youtube": [
        "web_youtube_search", "web_youtube_play_first",
        "browser_click_text", "browser_get_page_text",
    ],
    "ecommerce": [
        "web_ecommerce_search", "web_smart_click",
        "browser_get_page_text", "browser_click_text",
    ],
    "file_management": [
        "find_file", "open_file", "list_files_in_folder",
        "summarize_latest_pdf", "create_file", "create_folder", "delete_file", "read_document",
    ],
    "screen_reading": [
        "describe_screen", "get_active_window_tree", "list_open_windows",
    ],
    "vision": [
        "vision_execute",
    ],
    "keyboard": [
        "press_keyboard_shortcut",
    ],
    "memory": [
        "save_memory", "retrieve_memories",
    ],
    "activity": [
        "activity_summary", "pause_learning", "resume_learning", "forget_activity",
    ],
    "system_doctor": [
        "troubleshoot", "system_check", "doctor_status", "doctor_fix", "troubleshoot_status",
        "doctor_report", "doctor_cancel", "troubleshoot_cancel", "forget_fix",
    ],
    "undo": [
        "undo_change", "list_changes", "undo_since", "undo_plan",
    ],
    "devices": [
        "whats_connected", "device_status", "phone_import_photos", "scan_usb_drive", "nearby_computers",
        "send_to_device", "watch_report", "readiness_report", "prepare_rescue_kit",
    ],
    "specialist": [
        "ask_specialist", "specialist_status", "specialist_result", "cancel_specialist",
        "list_skills", "skills_disk_usage", "install_skill", "remove_skill",
    ],
    "routines": [
        "run_routine", "list_routines", "teach_routine", "forget_routine",
    ],
    "clipboard": [
        "get_clipboard", "set_clipboard",
    ],
    "typing": [
        "type_text", "type_and_submit",
    ],
    "weather": [
        "get_weather", "smart_search",
    ],
    "news": [
        "get_news", "smart_search", "read_webpage",
    ],
    "communication": [
        "read_current_email", "compose_email", "smart_reply", "extract_contact",
    ],
    "realtime": [
        "smart_search", "search_web", "research",
    ],
    "assignment": [
        "do_assignment", "assignment_status", "cancel_assignment", "assignment_submit",
    ],
    "screen_task": [
        "do_screen_task", "task_followup", "screen_task_status", "cancel_screen_task", "continue_screen_task",
        "answer_from_screen", "ensure_open",
    ],
    "updates": [
        "updates_check", "updates_install",
    ],
    "understanding": [
        "last_understanding",
    ],
    "messaging": [
        "open_chat", "answer_from_screen", "ensure_open",
    ],
    "advice": [
        "advise", "smart_search", "research",
    ],
    "strategies": [
        "list_strategies", "forget_strategy", "locate", "ensure_open",
    ],
    "shell": [
        "run_command", "learn_how_to",
    ],
    "math": [
        "calculate",
    ],
    "skills_addons": [
        "find_skill", "forget_skill", "list_skills", "list_addons", "add_addon", "remove_addon",
    ],
    "howto": [
        "learn_how_to", "forget_howto",
    ],
}

_COMPLAINT = re.compile(
    r"(n'?t|not|stopped|never) work|keeps? (crash|freez|disconnect|drop|fail|lag|hang|restart|clos|turning off)|"
    r"won'?t (open|start|connect|load|play|turn on)|what'?s wrong with|what is wrong with|\bis broken|\bcrash(es|ed|ing)?\b|"
    r"look into what happened|can'?t hear you|stopped (talking|speaking)|not (detected|charging|responding)|troubleshoot")

_SPECIALIST = re.compile(
    r"\b(make|create|design|build|draw|write|generate|prepare)\b.*\b(presentation|slides|slide deck|pitch deck|poster|"
    r"flyer|infographic|pcb|circuit|schematic|verilog|fpga|3d model|diagram|flowchart|essay|report|whitepaper)\b|"
    r"\bthink (hard|harder|carefully|deeply)\b|\b(prove that|big brain)\b|\banaly[sz]e (this|the|my) (spreadsheet|data|csv)")

# Phrasings where one tool is clearly right (first match wins; checked before the broader pins below)
_PINS = [
    (re.compile(r"\b(updates?|up to date|upgrade)\b(?!.*\b(driver|bios|firmware)\b)"), ["updates_check", "updates_install"]),
    (re.compile(r"\bwhat did you (understand|think i meant|take that)\b"), ["last_understanding"]),
    (re.compile(r"\bopen\b.*\bchat\b|\bchat (with|of|named)\b|\b\w+'s chat\b"), ["open_chat", "answer_from_screen"]),
    (re.compile(r"\b(guide|guidance|roadmap|road map|learning path|study plan|mentor|advice|advise)\b|"
                r"\b(how|where) (should|do|can) (i|he|she|they|we) (start|begin)\b|"
                r"\bwhat should (i|he|she|they|we) (learn|study|focus on)\b"), ["advise"]),
    (re.compile(r"\b(strateg(y|ies))\b"), ["list_strategies", "forget_strategy"]),
    (re.compile(r"\bwhere (is|are|do i have) (my )?\w+"), ["locate", "ensure_open"]),
    # "read the screen and …", "write the code where my cursor is": read everything, do it (actuators/screen_task.py)
    (re.compile(r"\b(read|look at|check|understand|see)\b.{0,40}\b(screen|this (problem|question|page|error|"
                r"document|email|text)|the context)\b.*\b(and|then)\b|\bwhere (my|the) cursor\b|"
                r"\b(on|from) (my|the) screen\b.*\b(write|solve|reply|answer|explain|fix|fill|do)\b|"
                r"\b(problem|question|assessment|assignment|error|email|document)\b.*\b(look at|read|understand)\b.*"
                r"\b(and|then)\b|\b(write|generate|put|paste)\b.*\b(solution|code|answer)\b.*\b(in|into) "
                r"(the|my) (code )?editor\b"),
     ["do_screen_task", "task_followup"]),
    (re.compile(r"\bwhat are you watching\b|\bwhat do you (watch|monitor)\b|\bnoticed today\b"), ["watch_report"]),
    (re.compile(r"\b(rescue kit|prepare for (an )?emergenc)"), ["prepare_rescue_kit", "readiness_report"]),
    (re.compile(r"\b(how )?prepared\b|\breadiness\b|\bready for (an )?emergenc"), ["readiness_report", "prepare_rescue_kit"]),
    (re.compile(r"\b(computers?|laptops?|pcs?|devices?) nearby\b|\bnearby (computers?|laptops?|devices?)\b|"
                r"\bother (computer|laptop|pc)s?\b(?!.*\b(send|share|transfer)\b)"), ["nearby_computers"]),
    (re.compile(r"\b(investigation|investigating|troubleshoot(ing)?)\b.*\b(going|status|found|find)\b|"
                r"\bwhat did you find\b"), ["troubleshoot_status"]),
    (re.compile(r"\bweather\b|\bforecast\b|\btemperature (in|at|outside)\b"), ["get_weather"]),
    (re.compile(r"\b(news|headlines)\b"), ["get_news", "smart_search"]),
    (re.compile(r"\bwrite (me )?(a |an )?(\w+ )?(script|program|function|class|code)\b"), ["ask_specialist"]),
    (re.compile(r"\b(latest|current|newest|today'?s?|yesterday|this week|right now|price of|who won|score)\b"
                r"(?!.*\b(on my|my (laptop|computer|pc|phone)|this (laptop|computer)|tab|window|app)\b)"),
     ["smart_search"]),
]

# ── Intent keyword → category mapping ────────────────────────────────
# Each keyword maps to one or more categories to include.

INTENT_KEYWORDS = {
    # UI interaction
    "click":       ["ui_interaction", "screen_reading"],
    "tap":         ["ui_interaction", "screen_reading"],
    "press":       ["ui_interaction", "keyboard"],
    "button":      ["ui_interaction", "screen_reading"],
    "select":      ["ui_interaction", "screen_reading"],
    "check":       ["ui_interaction", "screen_reading"],
    "toggle":      ["ui_interaction", "screen_reading"],
    "right click": ["ui_interaction", "screen_reading"],
    "right-click": ["ui_interaction", "screen_reading"],
    "find and click": ["ui_interaction", "screen_reading"],

    # Typing
    "type":        ["typing", "ui_interaction"],
    "write":       ["typing", "ui_interaction"],
    "enter":       ["typing", "keyboard"],
    "input":       ["typing", "ui_interaction"],
    "fill":        ["typing", "ui_interaction"],

    # Scrolling
    "scroll":      ["ui_interaction", "screen_reading"],
    "drag":        ["ui_interaction", "screen_reading"],

    # App management
    "open":        ["app_management", "web_browsing"],
    "launch":      ["app_management"],
    "start":       ["app_management"],
    "close":       ["app_management", "keyboard"],
    "quit":        ["app_management"],
    "exit":        ["app_management"],
    "switch":      ["app_management", "web_browsing"],
    "activate":    ["app_management"],
    "running":     ["app_management"],
    "apps":        ["app_management"],
    "app ":        ["app_management"],
    "application": ["app_management"],
    "installed":   ["app_management"],
    "programs":    ["app_management"],

    # Web
    "website":     ["web_browsing", "browser"],
    "webpage":     ["web_browsing", "browser"],
    "url":         ["web_browsing", "browser"],
    "browse":      ["web_browsing", "browser"],
    "google":      ["web_browsing", "web_agent"],
    "search":      ["web_browsing", "memory"],
    "tab":         ["tabs", "web_browsing", "browser", "keyboard"],
    "safari":      ["web_browsing", "app_management"],
    "chrome":      ["web_browsing", "app_management"],
    "firefox":     ["web_browsing", "app_management"],
    "brave":       ["browser", "web_agent", "app_management"],
    "browser":     ["browser", "web_agent"],
    "navigate":    ["browser", "web_browsing"],
    "web page":    ["browser", "web_agent"],
    "cookie":      ["web_agent", "browser"],
    "captcha":     ["web_agent"],
    "popup":       ["web_agent", "browser"],
    "login wall":  ["web_agent"],
    "paywall":     ["web_agent"],
    "obstacle":    ["web_agent"],
    "dom":         ["browser", "web_agent"],
    "selector":    ["browser"],
    "javascript":  ["browser"],
    "form":        ["browser"],
    "checkbox":    ["browser"],
    "dropdown":    ["browser"],
    "article":     ["realtime"],
    "research":    ["realtime"],

    # Gmail (browser-based)
    "gmail":       ["gmail_browser", "browser"],
    "email":       ["communication", "gmail_browser"],
    "compose":     ["gmail_browser"],
    "draft":       ["gmail_browser"],
    "inbox":       ["gmail_browser", "browser"],
    "mail":        ["communication", "gmail_browser"],
    "reply to":    ["communication"],
    "contact":     ["communication"],

    # YouTube
    "youtube":     ["youtube", "browser"],
    "video":       ["youtube", "browser"],
    "play":        ["youtube"],
    "watch":       ["youtube", "browser"],

    # E-commerce
    "amazon":      ["ecommerce", "browser"],
    "shop":        ["ecommerce", "browser"],
    "buy":         ["ecommerce", "browser"],
    "product":     ["ecommerce", "browser"],
    "price":       ["ecommerce", "realtime"],

    # Files
    "file":        ["file_management"],
    "folder":      ["file_management"],
    "download":    ["file_management"],
    "create":      ["file_management"],
    "delete":      ["file_management"],
    "remove":      ["file_management"],
    "pdf":         ["file_management"],
    "document":    ["file_management"],
    "list files":  ["file_management"],
    "find":        ["file_management"],
    "search file": ["file_management"],
    "look for":    ["file_management"],
    "locate":      ["file_management"],
    "open file":   ["file_management"],
    "open pdf":    ["file_management"],
    "calculat":    ["math"],
    "skill":       ["skills_addons"],
    "add-on":      ["skills_addons"],
    "addon":       ["skills_addons"],
    "plugin":      ["skills_addons"],
    "mcp":         ["skills_addons"],
    "percent":     ["math"],
    "days left":   ["math"],
    "how many days": ["math"],
    "how long until": ["math"],
    "terminal":    ["shell"],
    "command":     ["shell"],
    "gsettings":   ["shell"],
    "install":     ["shell"],
    "uninstall":   ["shell"],
    "apt ":        ["shell"],
    "package":     ["shell"],
    "upgrade":     ["shell"],
    "disk space":  ["shell", "system_doctor"],
    "free space":  ["shell"],
    "storage":     ["shell"],
    "memory usage": ["shell"],
    "ram usage":   ["shell"],
    "cpu":         ["shell"],
    "ip address":  ["shell"],
    "my ip":       ["shell"],
    "process":     ["shell"],
    "kill ":       ["shell"],
    "service":     ["shell"],
    "systemctl":   ["shell"],
    "git ":        ["shell"],
    "pip ":        ["shell"],
    "kernel":      ["shell"],
    "hostname":    ["shell"],
    "uptime":      ["shell"],
    "version":     ["shell"],
    "run the script": ["shell"],
    "compile":     ["shell"],
    "bash":        ["shell"],
    "how to":      ["howto"],
    "how do i":    ["howto"],
    "look up how": ["howto"],
    "forget how":  ["howto"],
    "assignment":  ["assignment"],
    "homework":    ["assignment"],
    "quiz":        ["assignment"],
    "solve this":  ["assignment"],
    "this problem": ["assignment"],
    "this question": ["assignment"],
    "submit the":  ["assignment"],
    "open ppt":    ["file_management"],
    "open doc":    ["file_management"],
    "ppt":         ["file_management"],
    "pptx":        ["file_management"],
    "docx":        ["file_management"],
    "xlsx":        ["file_management"],

    # Screen reading
    "screen":      ["screen_reading"],
    "display":     ["screen_reading"],
    "looking at":  ["screen_reading"],
    "see":         ["screen_reading"],
    "read":        ["screen_reading", "web_browsing"],
    "look":        ["screen_reading"],
    "window":      ["screen_reading", "app_management"],
    "what's on":   ["screen_reading"],
    "ui":          ["screen_reading", "ui_interaction"],
    "vision":      ["vision"],
    "can't find":  ["vision", "screen_reading"],
    "not visible": ["vision"],
    "looks like":  ["vision", "screen_reading"],

    # Keyboard shortcuts
    "shortcut":    ["keyboard"],
    "copy":        ["keyboard", "clipboard"],
    "paste":       ["keyboard", "clipboard"],
    "undo":        ["undo", "keyboard"],
    "redo":        ["keyboard"],
    "cut":         ["keyboard", "clipboard"],
    "minimize":    ["keyboard"],
    "maximize":    ["keyboard"],
    "new tab":     ["keyboard", "web_browsing"],
    "new window":  ["keyboard"],

    # Memory
    "remember":    ["memory"],
    # What the observer recorded: "what did I do today", "how long was I on YouTube"
    "what did i do": ["activity"],
    "what have i been": ["activity"],
    "what was i": ["activity"],
    "how long was i": ["activity"],
    "how long did i": ["activity"],
    "how much time": ["activity"],
    "my day":      ["activity"],
    "yesterday":   ["activity"],
    "this week":   ["activity"],
    "learning":    ["activity"],
    "watching me": ["activity"],
    "forget":      ["activity", "memory", "routines"],
    # Learned routines: "do my morning setup", "watch me, this is my study setup"
    "routine":     ["routines"],
    "pause":       ["media"],
    "resume":      ["media"],
    "next song":   ["media"],
    "skip":        ["media"],
    "song":        ["media"],
    "music":       ["media"],
    # System doctor: "check my system", "scan for viruses", "why is my computer slow"
    "system check": ["system_doctor"],
    "check my system": ["system_doctor"],
    "check my computer": ["system_doctor"],
    "check my laptop": ["system_doctor"],
    "optimize":    ["system_doctor"],
    "optimise":    ["system_doctor"],
    "speed up":    ["system_doctor"],
    "slow":        ["system_doctor"],
    "virus":       ["system_doctor"],
    "malware":     ["system_doctor"],
    "rootkit":     ["system_doctor"],
    "broken files": ["system_doctor"],
    "errors":      ["system_doctor"],
    "free up":     ["system_doctor"],
    "clean up":    ["system_doctor"],
    "health":      ["system_doctor"],
    "diagnose":    ["system_doctor"],
    "not working": ["system_doctor"],
    "presentation": ["specialist"],
    "slides":      ["specialist"],
    "slide deck":  ["specialist"],
    "poster":      ["specialist"],
    "flyer":       ["specialist"],
    "infographic": ["specialist"],
    "pcb":         ["specialist"],
    "circuit":     ["specialist"],
    "schematic":   ["specialist"],
    "verilog":     ["specialist"],
    "fpga":        ["specialist"],
    "3d model":    ["specialist"],
    "3d print":    ["specialist"],
    "diagram":     ["specialist"],
    "flowchart":   ["specialist"],
    "essay":       ["specialist"],
    "report on":   ["specialist"],
    "spreadsheet": ["specialist"],
    "think hard":  ["specialist"],
    "think carefully": ["specialist"],
    "prove":       ["specialist"],
    "integral":    ["specialist"],
    "equation":    ["specialist"],
    "probability": ["specialist"],
    "skills":      ["specialist"],
    "big model":   ["specialist"],
    "revert":      ["undo"],
    "put it back": ["undo"],
    "roll back":   ["undo"],
    "what did you change": ["undo"],
    "keeps":       ["system_doctor"],
    "crash":       ["system_doctor"],
    "won't":       ["system_doctor"],
    "isn't working": ["system_doctor"],
    "stopped working": ["system_doctor"],
    "keeps crashing": ["system_doctor"],
    "what's wrong": ["system_doctor"],
    "what is wrong": ["system_doctor"],
    "troubleshoot": ["system_doctor"],
    "connected":   ["devices"],
    "plugged":     ["devices"],
    "usb":         ["devices"],
    "phone":       ["devices"],
    "iphone":      ["devices"],
    "android":     ["devices"],
    "arduino":     ["devices"],
    "photos from": ["devices"],
    "other laptop": ["devices"],
    "other computer": ["devices"],
    "send this":   ["devices"],
    "watching":    ["devices"],
    "prepared":    ["devices"],
    "emergenc":    ["devices"],
    "rescue":      ["devices"],
    "look into":   ["system_doctor"],
    "broken":      ["system_doctor"],
    "my usual":    ["routines"],
    "the usual":   ["routines"],
    "setup":       ["routines"],
    "set up my":   ["routines"],
    "watch me":    ["routines"],
    "teach":       ["routines"],
    "learned about me": ["routines"],
    "learnt about me": ["routines"],
    "know about me": ["routines", "memory"],
    "save it as":  ["routines"],
    "recall":      ["memory"],
    "memory":      ["memory"],
    "you know":    ["memory"],

    # Clipboard
    "clipboard":   ["clipboard"],
    "copied":      ["clipboard"],

    # Weather / realtime (always needs web search)
    "weather":     ["weather"],
    "temperature": ["weather"],
    "forecast":    ["weather"],
    "rain":        ["weather"],
    "humidity":    ["weather"],
    "degrees":     ["weather"],
    "climate":     ["weather"],
    "news":        ["news"],
    "headlines":   ["news"],
    "latest":      ["weather", "web_browsing"],
    "stock":       ["weather"],
    "score":       ["weather"],

    # Realtime / smart search
    "price of":    ["realtime"],
    "who won":     ["realtime"],
    "what happened": ["realtime"],
    "tell me about": ["realtime"],
    "find out about": ["realtime"],
    "look up":     ["realtime", "web_browsing"],
    "search for":  ["realtime", "typing", "web_browsing"],
}


def select_tools_for_query(query: str, all_schemas: list[dict],
                           max_tools: int = 8,
                           active_app: str = None,
                           active_url: str = None) -> list[dict]:
    """
    Given a user query and all available tool schemas, return only
    the most relevant subset (3-8 tools).

    Always includes get_active_window_tree (screen reading is always useful),
    UNLESS Brave Browser is active (where it's useless for web content —
    use browser_get_dom_summary instead).

    When file-search keywords are detected, ALWAYS includes find_file + open_file
    and excludes open_url (prevents URL hallucination for local file queries).

    Args:
        query:       The user's raw command string.
        all_schemas: Full list of Ollama-format tool schemas.
        max_tools:   Maximum number of tools to return (default 8).
        active_app:  Currently active application (from ACTIVE_CONTEXT).
        active_url:  Currently active URL (from ACTIVE_CONTEXT).

    Returns:
        Filtered list of tool schemas.
    """
    query_lower = query.lower()
    is_brave_active = (active_app or "").lower() in ("brave browser", "brave")
    is_gmail_url = active_url and "mail.google.com" in (active_url or "")

    # ── Detect file-search intent ────────────────────────────────
    has_file_intent = any(kw in query_lower for kw in FILE_SEARCH_KEYWORDS)
    exclude_open_url = should_exclude_open_url(query)

    # Find matching categories based on intent keywords. Keywords must start
    # at a word boundary ("displayed" must not trigger "play").
    matched_categories = set()
    category_hits: dict[str, int] = {}
    for keyword, categories in INTENT_KEYWORDS.items():
        if re.search(r"(?<![a-z0-9])" + re.escape(keyword), query_lower):
            matched_categories.update(categories)
            for cat in categories:
                category_hits[cat] = category_hits.get(cat, 0) + 1

    # If file intent detected, ensure file_management is included
    if has_file_intent:
        matched_categories.add("file_management")

    # ── Brave Browser active → auto-include browser/web_agent cats ──
    if is_brave_active:
        matched_categories.add("browser")
        matched_categories.add("web_agent")

    # ── Gmail URL active → auto-include gmail_browser ────────────
    if is_gmail_url:
        matched_categories.add("gmail_browser")
        matched_categories.add("browser")

    # If no categories matched, return a broad default set
    if not matched_categories:
        # Default: screen reading + keyboard + app management
        matched_categories = {"screen_reading", "keyboard", "app_management",
                              "ui_interaction"}

    # Collect tool names from matched categories
    matched_tools = set()
    for cat in matched_categories:
        if cat in TOOL_CATEGORIES:
            matched_tools.update(TOOL_CATEGORIES[cat])

    # ── Screen reading tool selection based on active app ────────
    if is_brave_active:
        # get_active_window_tree can't see web content — use DOM summary
        matched_tools.discard("get_active_window_tree")
        matched_tools.add("browser_get_dom_summary")
    else:
        # Non-browser: accessibility tree is the primary screen reader
        matched_tools.add("get_active_window_tree")

    # ── Gmail URL → prioritize gmail tools at top ────────────────
    if is_gmail_url:
        matched_tools.add("gmail_compose_draft")
        matched_tools.add("gmail_read_email")

    # ── File-search enforcement ──────────────────────────────────
    # When file intent detected, ALWAYS include find_file + open_file
    if has_file_intent:
        matched_tools.add("find_file")
        matched_tools.add("open_file")

    # ── open_url exclusion for local file queries ────────────────
    if exclude_open_url:
        matched_tools.discard("open_url")
        matched_tools.discard("open_url_and_wait")
        matched_tools.discard("search_web")
        matched_tools.discard("read_webpage")

    # Build name→schema lookup
    schema_map = {}
    for s in all_schemas:
        name = s.get("function", {}).get("name", "")
        if name:
            schema_map[name] = s

    # Order tools round-robin across matched categories, most-hit category
    # first, so the cap below keeps the best tool of every relevant category
    # instead of an arbitrary subset.
    ordered: list[str] = []
    cats = sorted(matched_categories, key=lambda c: (-category_hits.get(c, 0), c))
    queues = [[t for t in TOOL_CATEGORIES.get(c, []) if t in matched_tools] for c in cats]
    while any(queues):
        for q in queues:
            while q:
                name = q.pop(0)
                if name not in ordered:
                    ordered.append(name)
                    break
    ordered += sorted(matched_tools - set(ordered))
    if exclude_open_url:  # clearly about a local file
        forced = [t for t in ("find_file", "open_file") if t in matched_tools]
        ordered = forced + [t for t in ordered if t not in forced]
    if is_gmail_url:
        gmail = [t for t in ordered if t.startswith("gmail_")]
        ordered = gmail + [t for t in ordered if t not in gmail]
    # Questions about recorded activity ("forget everything about YouTube") get those tools
    # first — the site name would otherwise pull in browser tools and crowd them out
    if "activity" in matched_categories or "routines" in matched_categories:
        about_routines = re.search(r"routine|setup|set up|usual|watch me|teach|learn[et]", query_lower)
        order = ("routines", "activity") if about_routines else ("activity", "routines")
        act = [t for c in order if c in matched_categories
               for t in TOOL_CATEGORIES[c] if t in matched_tools]
        ordered = act + [t for t in ordered if t not in act]
    # Tab questions get the tab tools first — otherwise the cap left only
    # keyboard shortcuts, and the model "counted" tabs by pressing Ctrl+W
    # "has YouTube opened in Brave?" is a question about tabs, not the screen
    if re.search(r"(?<![a-z])tabs?\b", query_lower) or (
            re.search(r"\b(open|opened|running)\b", query_lower)
            and re.search(r"\b(youtube|brave|browser|gmail|website|site)\b", query_lower)
            and not re.search(r"^\s*(please\s+|can you\s+)?open\b", query_lower)):
        tab_tools = list(TOOL_CATEGORIES["tabs"])  # added even if no keyword matched the category
        ordered = tab_tools + [t for t in ordered if t not in tab_tools]

    # "X isn't working / keeps crashing / what's wrong with X": the troubleshooter investigates
    # (logs, tests, a targeted web search) — not a generic web search for the words
    if _COMPLAINT.search(query_lower) and not re.search(r"\b(code|script|function|essay)\b", query_lower):
        first = ["troubleshoot", "troubleshoot_status"]
        ordered = first + [t for t in ordered if t not in first and t not in ("search_web", "smart_search")]

    # One exact tool fits these phrasings — put it first so the 8-tool cap can't cut it
    for rx, first in _PINS:
        if rx.search(query_lower):
            ordered = first + [t for t in ordered if t not in first]
            break

    # "send/share this to my other laptop / my phone": the one-file share comes first
    if re.search(r"\b(send|share|transfer)\b", query_lower) and \
            re.search(r"\b(laptop|computer|pc|phone|iphone|android|tablet|device)\b", query_lower):
        first = ["send_to_device", "nearby_computers"]
        ordered = first + [t for t in ordered if t not in first]

    # Design work and hard thinking go to a specialist (a bigger model + real checks), not a web search
    if _SPECIALIST.search(query_lower) and not _COMPLAINT.search(query_lower):
        first = ["ask_specialist", "specialist_status"]
        ordered = first + [t for t in ordered if t not in first and t not in ("search_web", "smart_search")]

    result = [schema_map[name] for name in ordered if name in schema_map]

    # Cap at max_tools — least relevant tools are at the end
    if len(result) > max_tools:
        result = result[:max_tools]

    # The general hands are always there, whatever the keywords matched: the terminal (anything on this computer —
    # devices, networks, settings; the model reads the manual when a command fails), exact maths and dates, and
    # learn_how_to (look it up online) whenever it doesn't know how. They come on top of the matched tools.
    # A skill that fits the request brings the tools it works with (core/skills.py, `allowed-tools`): the snapshot
    # tools for "open problem 3", ask_specialist for "make slides" — whatever the keywords matched
    result = result[:max_tools]
    try:
        from core import skills
        have = {r["function"]["name"] for r in result}
        extra = [schema_map[n] for n in skills.tools_for(skills.relevant(query), set(schema_map)) if n not in have]
        result = extra[:4] + result if extra else result
    except Exception as e:
        print(f"[ROUTER] skills unavailable: {e}")
    # …and the tools closest in meaning (or used for similar requests before) that the keywords missed:
    # "what windows are open right now" matched "open" → apps and websites, never list_open_windows (core/tool_index.py)
    try:
        from core import tool_index
        have = {r["function"]["name"] for r in result}
        close = [schema_map[n] for _, n in tool_index.top(query, list(schema_map.values()), k=2) if n not in have]
        result = close + result
    except Exception as e:
        print(f"[ROUTER] tool index unavailable: {e}")
    always = [schema_map[n] for n in ALWAYS if n in schema_map and all(r["function"]["name"] != n for r in result)]
    result = result + always
    return result


ALWAYS = ("run_command", "calculate", "learn_how_to")
