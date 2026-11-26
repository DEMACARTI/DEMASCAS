"""
DEMASCAS — core/toolbox.py
JSON tool schemas for Ollama's native function-calling API.

Each schema describes a tool the LLM can invoke. The 'function.name' field
must match a key in TOOL_MAP (defined in core/agent.py).

To add a new capability:
  1. Write the Python function in the appropriate actuators/ module.
  2. Add its JSON schema here in the TOOLS list.
  3. Register it in core/agent.py → TOOL_MAP.
"""

TOOLS = [
    # ------------------------------------------------------------------
    # App Management
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "open_application",
            "description": (
                "Opens or activates a macOS application by name. "
                "Use this to launch apps like Calculator, Safari, Notes, etc. "
                "If the app is already running it will be brought to the front. "
                "DO NOT use this to open websites or URLs — use open_url instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "The name of the macOS application to open (e.g. 'Calculator', 'Safari').",
                    }
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": (
                "Opens a URL/website in a macOS browser. "
                "Use this whenever the user asks to open a website, URL, or web page "
                "in a browser. Examples: 'open instagram.com in Safari', "
                "'go to youtube.com', 'open google.com in Chrome'. "
                "This actually navigates the browser to the URL — unlike open_application "
                "which only launches the app without navigating anywhere."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to open (e.g. 'instagram.com', 'https://youtube.com', 'github.com/user/repo').",
                    },
                    "browser": {
                        "type": "string",
                        "description": "Browser to use (default 'Safari'). e.g. 'Safari', 'Google Chrome', 'Firefox'.",
                    }
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url_and_wait",
            "description": (
                "Opens a URL in a browser AND waits for the page to fully load before returning. "
                "Use this instead of open_url when you need to interact with the page after opening. "
                "For example: 'go to youtube.com and search for cats' — the wait ensures the page "
                "is ready before the next action (clicking, typing, etc.)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to open (e.g. 'instagram.com', 'https://youtube.com').",
                    },
                    "browser": {
                        "type": "string",
                        "description": "Browser to use (default 'Safari').",
                    },
                    "wait_seconds": {
                        "type": "number",
                        "description": "Max seconds to wait for page load (default 3.0).",
                    }
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "press_keyboard_shortcut",
            "description": (
                "Sends a keyboard shortcut to the frontmost application. "
                "IMPORTANT DISTINCTIONS: "
                "command+w = close WINDOW/TAB only (app stays open). "
                "command+q = QUIT/EXIT the entire APPLICATION (closes everything). "
                "If user says 'close the app', 'quit', 'exit', 'close Safari', etc. → use command+q. "
                "If user says 'close the window', 'close this tab' → use command+w. "
                "Other examples: command+n (new window), command+t (new tab), "
                "command+shift+t (reopen tab), command+m (minimize), return, escape, tab, etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keys": {
                        "type": "string",
                        "description": "The key combo, e.g. 'command+n', 'command+shift+t', 'return', 'escape'.",
                    }
                },
                "required": ["keys"],
            },
        },
    },

    # ------------------------------------------------------------------
    # UI Interaction
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "click_ui_element",
            "description": (
                "Clicks a named UI element in the frontmost macOS application. "
                "The element_name MUST be extracted exactly from the UI tree."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_name": {
                        "type": "string",
                        "description": "The exact name of the UI element to click.",
                    }
                },
                "required": ["element_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": (
                "Types text into the currently focused field using keystroke injection. "
                "Does NOT require knowing the UI element name — types into whatever is focused. "
                "Can optionally: (1) activate a specific app first, (2) press a focus shortcut "
                "before typing (e.g. command+l to focus Safari/Chrome address bar), "
                "(3) press Enter/Return after typing. "
                "COMMON PATTERNS: "
                "'type instagram.com in Safari address bar and press enter' → "
                "type_text(text='instagram.com', app_name='Safari', focus_shortcut='command+l', press_enter=true). "
                "'write hello in Notes' → type_text(text='hello', app_name='Notes'). "
                "'type my email and press enter' → type_text(text='user@example.com', press_enter=true). "
                "Use this instead of type_text_into_element when you don't know the exact UI element name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The text to type (e.g. 'instagram.com', 'Hello World', 'user@email.com').",
                    },
                    "app_name": {
                        "type": "string",
                        "description": "Optional: app to activate before typing (e.g. 'Safari', 'Notes', 'Chrome').",
                    },
                    "press_enter": {
                        "type": "boolean",
                        "description": "If true, presses Enter/Return after typing. Default false.",
                    },
                    "focus_shortcut": {
                        "type": "string",
                        "description": "Optional: keyboard shortcut to press BEFORE typing to focus the right field. Examples: 'command+l' (browser address bar), 'command+a' (select all), 'command+k' (Slack search).",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text_into_element",
            "description": (
                "Focuses a named text field and types the given text into it. "
                "The element_name MUST be extracted exactly from the UI tree. "
                "Prefer type_text when you don't know the element name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_name": {
                        "type": "string",
                        "description": "The exact name of the text field to type into.",
                    },
                    "text_input": {
                        "type": "string",
                        "description": "The text string to type.",
                    },
                },
                "required": ["element_name", "text_input"],
            },
        },
    },

    # ------------------------------------------------------------------
    # File / RAG
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "summarize_latest_pdf",
            "description": (
                "Finds the most recently downloaded PDF in ~/Downloads, reads the "
                "first 3 pages, and returns a bullet-point summary."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },

    # ------------------------------------------------------------------
    # Vision (read the screen)
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "get_active_window_tree",
            "description": (
                "Reads the macOS Accessibility Tree of a window and returns a "
                "structured text map of all UI elements. If app_name is provided, "
                "scans that specific app; otherwise scans the frontmost window."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "Optional app name to scan (e.g. 'Safari', 'Finder'). If omitted, scans the frontmost app.",
                    }
                },
                "required": [],
            },
        },
    },

    # ------------------------------------------------------------------
    # App lifecycle — quit / activate / list
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "quit_application",
            "description": (
                "Quits (closes) a SPECIFIC macOS application by name. "
                "Works even if the app is NOT in the foreground. "
                "Use this when the user says 'close Safari', 'quit VS Code', "
                "'exit Chrome', etc. — targets the named app directly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "The name of the application to quit (e.g. 'Safari', 'Visual Studio Code').",
                    }
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "activate_application",
            "description": (
                "Brings a running macOS application to the foreground. "
                "Use this to switch focus to a specific app window before "
                "performing keyboard shortcuts or UI interactions on it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "The name of the application to activate (e.g. 'Finder', 'Safari').",
                    }
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_running_applications",
            "description": (
                "Returns a list of all currently running user-facing "
                "applications. Use this when the user asks 'what apps are open', "
                "'which windows are running', or you need to know what's open "
                "before performing an action on a specific app."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },

    {
        "type": "function",
        "function": {
            "name": "list_installed_applications",
            "description": (
                "Returns the names and count of all applications installed on "
                "this computer. Use this when the user asks which apps are "
                "installed or how many apps they have, or when open_application "
                "cannot find an app and you need its exact name."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_screen",
            "description": (
                "Takes a screenshot and uses the vision model to describe what "
                "is currently on the screen. Use this when the user asks what is "
                "on the screen, what they are looking at, or a question about "
                "something visible on screen."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "Optional specific question about the screen, e.g. 'what error is shown?'",
                    },
                },
                "required": [],
            },
        },
    },

    # ------------------------------------------------------------------
    # File browsing
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "list_files_in_folder",
            "description": (
                "Lists files in a folder (default: ~/Downloads), sorted by "
                "newest first with file sizes. Use when user asks 'what files "
                "are in Downloads', 'show me my downloads', 'list files in "
                "Documents', etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "folder_path": {
                        "type": "string",
                        "description": "Path to folder (e.g. '~/Downloads', '~/Documents', '~/Desktop'). Defaults to ~/Downloads.",
                    }
                },
                "required": [],
            },
        },
    },

    # ------------------------------------------------------------------
    # File creation & deletion (confirmation-gated)
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "create_file",
            "description": (
                "Creates a new FILE at the given path with optional text content. "
                "For folders/directories use create_folder instead. "
                "Parent directories are created automatically. "
                "IMPORTANT: You MUST ask the user for verbal confirmation BEFORE calling this tool. "
                "Say something like 'I will create a file called X at Y. Should I proceed?' "
                "and ONLY call this tool AFTER the user confirms. "
                "If the file already exists, the tool will refuse and you should inform the user."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path for the new file (e.g. '~/Desktop/notes.txt', '~/Documents/todo.md').",
                    },
                    "content": {
                        "type": "string",
                        "description": "Optional text content to write into the file. Default: empty file.",
                    },
                },
                "required": ["file_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_folder",
            "description": (
                "Creates a new folder (directory). Use this — NOT create_file — whenever "
                "the user asks for a folder or directory. Parent folders are created automatically. "
                "IMPORTANT: You MUST ask the user for verbal confirmation BEFORE calling this tool. "
                "Use the exact name the user said (\"folder called test\" → '~/Downloads/test')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "folder_path": {
                        "type": "string",
                        "description": "Path for the new folder (e.g. '~/Downloads/test', '~/Documents/projects').",
                    },
                },
                "required": ["folder_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": (
                "Deletes a file by moving it to the Trash (recoverable). "
                "IMPORTANT: You MUST ask the user for verbal confirmation BEFORE calling this tool. "
                "Say something like 'I will delete the file X. Are you sure?' "
                "and ONLY call this tool AFTER the user confirms with 'yes', 'go ahead', 'do it', etc. "
                "NEVER delete without explicit user approval. "
                "Will refuse to delete non-empty directories for safety."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file to delete (e.g. '~/Desktop/notes.txt').",
                    }
                },
                "required": ["file_path"],
            },
        },
    },

    # ------------------------------------------------------------------
    # Web browsing
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "search_web",
            "description": (
                "Searches the web using DuckDuckGo and returns the top results "
                "with titles, URLs, and snippets. Use when the user asks to "
                "search for something online, look something up, or find "
                "information you don't know."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query (e.g. 'latest iPhone price', 'weather in Delhi').",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Number of results to return (default 5, max 10).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_webpage",
            "description": (
                "Fetches a webpage URL and extracts the main readable text "
                "content. Strips HTML tags, scripts, and navigation clutter. "
                "Use when the user asks to read a webpage, summarize a URL, "
                "or get content from a specific website."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The full URL to read (e.g. 'https://en.wikipedia.org/wiki/Python').",
                    }
                },
                "required": ["url"],
            },
        },
    },

    # ------------------------------------------------------------------
    # Persistent memory
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "system_check",
            "description": "Check the computer for problems and offer fixes: errors in the logs, failed "
                           "services, broken drivers/devices, broken files, full disks and space to free, "
                           "slow startup, missing updates, security issues. depth='deep' also scans for "
                           "viruses/rootkits and checks disk health (asks for the password in a terminal). "
                           "Use for 'check my system', 'optimize my computer', 'why is it slow', 'scan for viruses'.",
            "parameters": {"type": "object", "properties": {
                "depth": {"type": "string", "enum": ["quick", "deep"]},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "doctor_status",
            "description": "How the running system check is going, or what the last one found.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "doctor_fix",
            "description": "Fix the problems the last system check found (returns a plan to approve). "
                           "which='safe' (default) or 'all' (also updates, model and cache removals); "
                           "'diagnosis' = the fix the last troubleshoot investigation found.",
            "parameters": {"type": "object", "properties": {
                "which": {"type": "string", "enum": ["safe", "all", "diagnosis"]},
                "exclude": {"type": "string", "description": "Areas to leave alone, comma-separated: storage, "
                                                             "updates, security, errors, files, drivers"},
                "only": {"type": "string", "description": "Only these areas, comma-separated"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_skill",
            "description": "Look on GitHub for a skill (instructions in the open Agent Skills format) that teaches how to do something \u2014 'find a skill for Excel formulas'. Proposes one with a permissive license; nothing is added without a yes.",
            "parameters": {"type": "object", "properties": {"topic": {"type": "string", "description": "What the skill should be about"}}, "required": ["topic"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_skill",
            "description": "Remove a skill the user added ('forget the excel skill').",
            "parameters": {"type": "object", "properties": {"name": {"type": "string", "description": "The skill's name"}}, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_addons",
            "description": "The add-on tool servers (MCP) DEMASCAS can add \u2014 git, fetch, time, sqlite \u2014 and which are on.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_addon",
            "description": "Add an add-on tool server (MCP) from DEMASCAS's curated list ('add the git tools'). Says what it does and asks first.",
            "parameters": {"type": "object", "properties": {"name": {"type": "string", "description": "git | fetch | time | sqlite"}}, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_addon",
            "description": "Turn an add-on tool server off.",
            "parameters": {"type": "object", "properties": {"name": {"type": "string", "description": "The add-on's name"}}, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_snapshot",
            "description": "See the current web page as the browser's accessibility tree: headings, text, every list "
                           "row and link, numbered [n]. With `question` (e.g. 'problem 3', 'the Run button') the "
                           "matching parts come first. Use it to find things on a page, then browser_click_ref(n).",
            "parameters": {"type": "object", "properties": {
                "question": {"type": "string", "description": "What you're looking for on the page"}},
                "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click_ref",
            "description": "Click element [n] from the last browser_snapshot; says where the page went (check it).",
            "parameters": {"type": "object", "properties": {
                "ref": {"type": "integer", "description": "The number shown as [n] in browser_snapshot"}},
                "required": ["ref"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_document",
            "description": "Read a document file — PDF, Word, PowerPoint, Excel, HTML, CSV — as text with its tables. "
                           "With `question`, the parts about it come first. Find the file with find_file first.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "The file's path (~/… allowed)"},
                "question": {"type": "string", "description": "What you need from it"}},
                "required": ["path"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": "Compute maths or dates exactly — never do arithmetic in your head. A Python expression: "
                           "numbers, + - * / ** %, math functions (sqrt, log, round…), date(y, m, d), today(), now(), "
                           "days_between(a, b), months_between(a, b), add_days(d, n), add_months(d, n), weekday(d). "
                           "E.g. 'days until New Year' → days_between(today(), date(2027, 1, 1)).",
            "parameters": {"type": "object", "properties": {
                "expression": {"type": "string", "description": "The expression to compute"}},
                "required": ["expression"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "updates_check",
            "description": "Check for software/OS updates (system packages, security fixes, snaps) and offer to "
                           "install them — 'check for updates', 'is my Ubuntu up to date'.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "updates_install",
            "description": "Install the waiting updates (a plan: one terminal, one password).",
            "parameters": {"type": "object", "properties": {
                "security_only": {"type": "boolean"}}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "last_understanding",
            "description": "Say how DEMASCAS understood the last request (its route and the limits it kept) — "
                           "'what did you understand', 'what did you think I meant'.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "undo_change",
            "description": "Undo the last change DEMASCAS made (a setting, a fix, a command, a deleted file, closed "
                           "tabs, a quit app) — 'undo that', 'put it back', 'undo what you did'.",
            "parameters": {"type": "object", "properties": {
                "which": {"type": "string", "description": "'last' (default) or a change id"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_changes",
            "description": "Say what DEMASCAS changed on this computer: 'what did you change today'.",
            "parameters": {"type": "object", "properties": {
                "since": {"type": "string", "description": "'today' (default), 'yesterday', '3 pm', '2 hours'"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "undo_since",
            "description": "Undo every change DEMASCAS made since a time: 'undo everything you did today'.",
            "parameters": {"type": "object", "properties": {
                "when": {"type": "string", "description": "'today', '3 pm', '2 hours'"},
            }, "required": ["when"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "undo_plan",
            "description": "Undo all the changes the last plan made ('undo the plan').",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_specialist",
            "description": "Hand hard or specialised work to a much stronger model (runs in the background, "
                           "result checked by real tools, then saved and announced): presentations/slides, "
                           "posters/flyers, reports/essays, diagrams/flowcharts, data analysis of a CSV/Excel file, "
                           "PCB circuits, Verilog/FPGA designs, 3D-printable models, code with tests, hard maths, "
                           "careful reasoning ('think hard about…'). Use this instead of doing such work yourself.",
            "parameters": {"type": "object", "properties": {
                "task": {"type": "string", "description": "The full request in the user's words, with every detail they gave"},
                "pack": {"type": "string", "description": "Optional skill: slides, poster, document, diagram, data, pcb, verilog, cad3d, code, math, reason"},
            }, "required": ["task"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "specialist_status",
            "description": "How the current specialist job (slides, poster, maths…) is going.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "specialist_result",
            "description": "The last specialist job's result: the answer and its working, or what was made and where.",
            "parameters": {"type": "object", "properties": {
                "what": {"type": "string", "description": "'working' (default) or 'report' to open the full report"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_specialist",
            "description": "Stop the current specialist job ('stop thinking').",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_skills",
            "description": "Which specialist skills DEMASCAS has and which need installing.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skills_disk_usage",
            "description": "How much disk space the specialist skills and models use.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "install_skill",
            "description": "Install the tools a specialist skill needs (only after the user agreed).",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "Skill name: slides, poster, pcb, verilog, cad3d, diagram, data…"},
            }, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_skill",
            "description": "Uninstall what DEMASCAS installed for a skill, to free disk space.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "Skill name"},
            }, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "troubleshoot",
            "description": "Investigate a specific problem and fix it: 'my wifi keeps dropping', 'Brave keeps "
                           "crashing', 'the sound stopped', 'you stopped talking'. Reads logs, tests theories, "
                           "searches online if needed, fixes what's safe and asks for the rest. Runs in the "
                           "background and reports back by voice. Use this instead of guessing commands.",
            "parameters": {"type": "object", "properties": {
                "symptom": {"type": "string", "description": "The problem in the user's words"},
            }, "required": ["symptom"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "readiness_report",
            "description": "How prepared this computer is for emergencies: recent snapshot, root helper, rescue kit, "
                           "drivers built for the next reboot, disk space.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_rescue_kit",
            "description": "Prepare for emergencies: keep the working kernel/driver packages, firmware, offline help "
                           "pages and a recovery guide (≤5 GB), in the background.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "whats_connected",
            "description": "What's plugged in or paired right now: USB devices (phones, drives, boards, docks), "
                           "Bluetooth devices, external screens.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "device_status",
            "description": "Check whether a connected device works and why not: 'is my phone connected', 'why "
                           "isn't my Arduino showing up', 'is the USB drive OK'. Checks the driver and that it "
                           "appears where it should.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "The device in the user's words (phone, arduino, drive…)"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "watch_report",
            "description": "What DEMASCAS is watching on this computer (live logs, devices, network, power, checks) "
                           "and anything notable today.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_import_photos",
            "description": "Copy new photos and videos from a connected phone (Android or iPhone) to Pictures. "
                           "Never deletes anything from the phone.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scan_usb_drive",
            "description": "Virus-scan the USB drive that's plugged in (read-only).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "nearby_computers",
            "description": "Find other computers/phones nearby on the same network or a direct cable.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_to_device",
            "description": "Send one file to another computer or phone on the same network via a private link "
                           "that stops working after a few minutes.",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "The file to send"},
                "minutes": {"type": "integer", "description": "How long the link works (default 10)"},
            }, "required": ["path"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "troubleshoot_status",
            "description": "How the current investigation is going, or what the last one found.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "troubleshoot_cancel",
            "description": "Stop the current investigation.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_fix",
            "description": "Forget a fix the troubleshooter remembered ('forget that fix').",
            "parameters": {"type": "object", "properties": {
                "what": {"type": "string", "description": "Which problem's fix; empty = the last one"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "doctor_report",
            "description": "Open the full report of the last system check.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "doctor_cancel",
            "description": "Stop the running system check.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_routine",
            "description": "Run one of the user's learned routines by name: 'do my morning setup', "
                           "'start my usual', 'set up for coding'.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "The routine's name or what it's for"},
            }, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_routines",
            "description": "Say which routines DEMASCAS has learned from watching the user "
                           "('what routines have you learned', 'what do you know about how I work').",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "teach_routine",
            "description": "Learn a routine by watching: action='start' when the user says 'watch me, this is "
                           "my study setup'; action='stop' when they say 'done, save it'.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["start", "stop"]},
                "name": {"type": "string", "description": "What to call the routine"},
            }, "required": ["action"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_routine",
            "description": "Stop suggesting and drop a learned routine ('forget my evening routine').",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string"},
            }, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "activity_summary",
            "description": "What the user did on this computer, learned by watching apps, sites, "
                           "terminal commands and files: 'what did I do today', 'how long was I on "
                           "YouTube this week', 'what was I working on yesterday'.",
            "parameters": {"type": "object", "properties": {
                "period": {"type": "string", "description": "today, yesterday, this week, last hour, last 3 days"},
                "about": {"type": "string", "description": "Optional app or site to total, e.g. YouTube, VS Code"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pause_learning",
            "description": "Stop watching the user's activity for a while ('pause learning', 'stop watching me for an hour').",
            "parameters": {"type": "object", "properties": {
                "minutes": {"type": "number", "description": "How long, in minutes (default 60)"},
            }, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resume_learning",
            "description": "Start watching and learning from the user's activity again.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_activity",
            "description": "Delete recorded activity: 'forget today', 'forget the last hour', "
                           "'forget everything about YouTube', 'forget everything'.",
            "parameters": {"type": "object", "properties": {
                "scope": {"type": "string", "description": "today, yesterday, last hour, everything, or an app/site name"},
            }, "required": ["scope"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_memory",
            "description": (
                "Saves a piece of information to DEMASCAS's long-term memory. "
                "Use when the user tells you to remember something, states a "
                "preference, or shares personal info like their name, schedule, "
                "or favourite things."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The information to remember (e.g. 'User prefers dark mode', 'Meeting at 3 PM').",
                    }
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "retrieve_memories",
            "description": (
                "Searches DEMASCAS's long-term memory for relevant information. "
                "Use when the user asks 'do you remember', 'what did I tell you', "
                "or when context from past conversations would help answer a question."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "What to search for in memory (e.g. 'user preferences', 'meetings', 'name').",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "Max results to return (default 5).",
                    },
                },
                "required": ["query"],
            },
        },
    },

    # ------------------------------------------------------------------
    # Scroll & drag
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "scroll_direction",
            "description": (
                "Scrolls the frontmost application window in a given direction. "
                "Use when the user asks to scroll up, scroll down, scroll left, "
                "or scroll right on the current page or document."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "Scroll direction: 'up', 'down', 'left', or 'right'.",
                    },
                    "clicks": {
                        "type": "integer",
                        "description": "Number of scroll increments (default 5, range 1-20). Use higher for 'scroll a lot'.",
                    },
                },
                "required": ["direction"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "drag_element",
            "description": (
                "Drags one UI element to another in the frontmost application. "
                "Locates both elements by name in the accessibility tree and "
                "performs a mouse drag. Use for rearranging items, moving files, "
                "or drag-and-drop actions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "from_element": {
                        "type": "string",
                        "description": "The exact name of the UI element to drag FROM (from accessibility tree).",
                    },
                    "to_element": {
                        "type": "string",
                        "description": "The exact name of the UI element to drag TO (from accessibility tree).",
                    },
                },
                "required": ["from_element", "to_element"],
            },
        },
    },

    # ------------------------------------------------------------------
    # Multi-window vision
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "list_open_windows",
            "description": (
                "Lists all currently visible windows across all running "
                "applications, showing each app with its window titles. "
                "Use when the user asks 'what windows are open', 'show all "
                "windows', or you need to see what's on screen before "
                "switching to a specific window."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },

    # ------------------------------------------------------------------
    # New agentic tools — human-like OS control
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "wait_for_element",
            "description": (
                "Waits for a named UI element to appear in the frontmost app. "
                "Polls every 0.5s up to timeout. Use after actions that change "
                "the UI (opening dialogs, loading pages) to ensure the target "
                "element exists before clicking or typing into it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_name": {
                        "type": "string",
                        "description": "The exact name of the UI element to wait for.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Max seconds to wait (default 10, max 30).",
                    },
                },
                "required": ["element_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_for_app_ready",
            "description": (
                "Waits for an application to be running and have at least one "
                "window. Use after open_application to ensure the app is fully "
                "loaded before interacting with it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "The application name to wait for (e.g. 'Safari', 'Notes').",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Max seconds to wait (default 10, max 30).",
                    },
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_clipboard",
            "description": (
                "Returns the current contents of the macOS clipboard (text). "
                "Use when the user asks 'what did I copy', 'show clipboard', "
                "or you need to read clipboard data after a copy operation."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_clipboard",
            "description": (
                "Sets the macOS clipboard to the given text. "
                "Use when the user asks to 'copy this text', or you need "
                "to prepare text for pasting."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The text to copy to the clipboard.",
                    }
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_and_click",
            "description": (
                "Searches the frontmost window's UI tree for ANY element "
                "whose name CONTAINS the search text (case-insensitive partial match), "
                "then clicks the first match. More forgiving than click_ui_element "
                "which requires an exact name. Use when you're not sure of the "
                "exact element name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "search_text": {
                        "type": "string",
                        "description": "Partial text to search for in element names (e.g. 'Submit', 'Save', 'Next').",
                    }
                },
                "required": ["search_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "right_click_element",
            "description": (
                "Right-clicks (opens context menu) a named UI element. "
                "Use when you need to access right-click/context menu options "
                "on an element."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_name": {
                        "type": "string",
                        "description": "The exact name of the UI element to right-click.",
                    }
                },
                "required": ["element_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_and_submit",
            "description": (
                "Types text and presses Enter — convenience for search bars, "
                "address bars, login forms. Equivalent to type_text with "
                "press_enter=true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The text to type and submit.",
                    },
                    "app_name": {
                        "type": "string",
                        "description": "Optional: app to activate first.",
                    },
                    "focus_shortcut": {
                        "type": "string",
                        "description": "Optional: shortcut to press before typing (e.g. 'command+l').",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "switch_tab",
            "description": (
                "Switches to the next or previous browser/app tab. "
                "Use when the user says 'next tab', 'previous tab', "
                "'switch tab', etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "Tab direction: 'next' or 'previous' (default 'next').",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll_to_element",
            "description": (
                "Scrolls down in the frontmost window until a named element "
                "becomes visible in the accessibility tree. Use when you need "
                "to find an element that may be off-screen."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_name": {
                        "type": "string",
                        "description": "The exact name of the element to scroll to.",
                    },
                    "max_scrolls": {
                        "type": "integer",
                        "description": "Maximum scroll attempts (default 10, max 30).",
                    },
                },
                "required": ["element_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vision_execute",
            "description": (
                "Uses the vision-language model (VLM) to look at the screen and "
                "execute a visual action. Takes a screenshot, sends it to the VLM "
                "to locate elements by appearance, then clicks/types/scrolls at "
                "the pixel coordinates. Use when accessibility tree can't find "
                "an element but you know it's visually on screen."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "Natural language description of what to do. "
                            "e.g. 'Click the red submit button', 'Find the search bar and click it'."
                        ),
                    }
                },
                "required": ["action"],
            },
        },
    },

    # ------------------------------------------------------------------
    # Communication tools (JARVIS-grade)
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "read_current_email",
            "description": (
                "Uses AI vision to read and extract the email or message currently "
                "visible on screen. Works with Mail, Gmail, Outlook, etc. Returns "
                "structured data: sender, subject, body preview, timestamp. "
                "Use when the user says 'read this email', 'what does this email say', "
                "'who sent this', etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compose_email",
            "description": (
                "Composes an email draft using AI. Does NOT send — returns the draft "
                "for user confirmation. Use when the user asks to 'write an email', "
                "'compose an email to John', 'draft an email about the project', etc. "
                "After composing, the user can confirm to have it typed into the email app."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "recipient": {
                        "type": "string",
                        "description": "Who to send to (name or email address).",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject line (optional — will be auto-generated if empty).",
                    },
                    "key_points": {
                        "type": "string",
                        "description": "What the email should convey (e.g. 'thank them for the meeting, share next steps').",
                    },
                    "tone": {
                        "type": "string",
                        "description": "Tone: 'formal', 'casual', or 'professional' (default: professional).",
                    },
                },
                "required": ["key_points"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "smart_reply",
            "description": (
                "Reads the email/message currently on screen and generates a "
                "context-aware reply. Matches the tone of the original message. "
                "Use when the user says 'reply to this', 'respond to this email', "
                "'answer this message', etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "instructions": {
                        "type": "string",
                        "description": "Optional guidance for the reply (e.g. 'accept the meeting', 'decline politely', 'ask for more details').",
                    },
                    "tone": {
                        "type": "string",
                        "description": "Override tone: 'formal', 'casual', 'professional'. If empty, matches original.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confirm_and_execute",
            "description": (
                "Queues a potentially risky action for user confirmation before executing. "
                "Use this before actions that: delete files, send messages, modify settings, "
                "or make purchases. The system will ask the user 'Should I proceed?' and "
                "only execute after they confirm. "
                "IMPORTANT: Call this instead of directly executing risky actions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action_description": {
                        "type": "string",
                        "description": "Human-readable description of what will happen (e.g. 'Send email to john@example.com').",
                    },
                    "tool_name": {
                        "type": "string",
                        "description": "The actual tool to execute if confirmed.",
                    },
                    "tool_args": {
                        "type": "string",
                        "description": "JSON string of arguments for the tool.",
                    },
                },
                "required": ["action_description", "tool_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_contact",
            "description": (
                "Uses AI vision to extract contact information visible on screen. "
                "Works with email headers, contact cards, social profiles, signatures. "
                "Returns: name, email, phone, organization. "
                "Automatically saves the contact for future reference."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    # ------------------------------------------------------------------
    # File Search & Open
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "find_file",
            "description": (
                "Recursively searches a folder for files whose name contains a partial match. "
                "Returns up to 5 matching files with their full paths and a first_match_path field. "
                "Use this FIRST when the user asks to open, find, or locate a specific file. "
                "Then use open_file with the first_match_path from the result. "
                "Supports filtering by extension (pdf, pptx, docx, etc.). "
                "ALWAYS use ~, ~/Downloads, ~/Documents, ~/Desktop as folder paths — NEVER use /Users/name/ or /home/name/. "
                "If the user says 'home directory', use folder='~'. If the file isn't in the given folder, "
                "the whole home folder is searched automatically. "
                "If the user gives no specific filename, pass partial_name as empty string to list all files of that type. "
                "NEVER use 'FILE', 'file', 'a', 'the', or the extension word itself as partial_name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "The folder to search in (e.g. '~', '~/Downloads', '~/Desktop', '~/Documents').",
                    },
                    "partial_name": {
                        "type": "string",
                        "description": "Partial filename to search for, case-insensitive (e.g. 'SIH', 'report', 'budget').",
                    },
                    "extension": {
                        "type": "string",
                        "description": "Optional file extension filter without dot (e.g. 'pdf', 'pptx', 'docx'). Omit to search all file types.",
                    },
                },
                "required": ["folder", "partial_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_file",
            "description": (
                "Opens a file at the given absolute path using its default application. "
                "Use this AFTER find_file to open a file that was found — pass the first_match_path "
                "from find_file's result as the file_path. "
                "NEVER invent a filename or path (e.g. 'last_document.pdf') — only pass paths "
                "returned by find_file or list_files_in_folder. "
                "Works with any file type: PDFs, .docx, .pptx, images, etc. "
                "Path is automatically resolved — hallucinated usernames are corrected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Full path to the file, exactly as returned by find_file (e.g. '~/Downloads/SIH2025.pdf').",
                    },
                },
                "required": ["file_path"],
            },
        },
    },
    # ------------------------------------------------------------------
    # Smart Search & Realtime Information
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "smart_search",
            "description": (
                "Answer a question from the web: searches Google and DuckDuckGo, reads the best pages and answers "
                "in a few sentences, each checked against its source (sources are named). Use for any factual or "
                "current question: prices, people, events, versions, how something works. Repeat questions are instant."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The question, e.g. 'who is the PM of India'."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "research",
            "description": (
                "Research a topic thoroughly: more pages, the bigger model, every claim checked against its source, "
                "agreements between sources marked. Use when the user says 'research', 'find out everything about', "
                "'look into it properly', 'compare'. Slower (a minute or more)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "What to research"},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "Gets current weather for any location. Uses wttr.in (free, no API key). "
                "Returns temperature, conditions, humidity, and wind speed. "
                "If no location given, auto-detects from IP."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "City name or coordinates (e.g. 'Delhi', 'London', 'New York'). Leave empty for auto-detect.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_news",
            "description": (
                "Gets latest news headlines using DuckDuckGo News. "
                "Returns top headlines with source, date, and URL. "
                "If no topic given, returns general top headlines."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "News topic to search for (e.g. 'AI', 'cricket', 'elections'). Leave empty for top headlines.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Number of headlines to return (default 5, max 10).",
                    },
                },
                "required": [],
            },
        },
    },

    # ==================================================================
    # Brave Browser Automation (JavaScript in the page, over CDP)
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "browser_execute_js",
            "description": (
                "Execute arbitrary JavaScript in the active Brave Browser tab. "
                "Returns the JS return value. Use for custom browser automation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "js_code": {
                        "type": "string",
                        "description": "JavaScript code to execute. Must return a value.",
                    }
                },
                "required": ["js_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_get_url",
            "description": "Get the URL of the active Brave Browser tab.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_get_title",
            "description": "Get the title of the active Brave Browser tab.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_navigate",
            "description": (
                "Navigate the active Brave Browser tab to a URL. "
                "Adds https:// if missing. Use for quick navigation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL to navigate to (e.g. 'google.com', 'https://github.com').",
                    }
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_navigate_and_wait",
            "description": (
                "Navigate to a URL in Brave and wait for the page to fully load. "
                "Use when you need to interact with the page after navigation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL to navigate to.",
                    },
                    "wait_seconds": {
                        "type": "number",
                        "description": "Max seconds to wait for page load (default 3.0).",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_new_tab",
            "description": "Open a new tab in Brave Browser, optionally with a URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Optional URL to open in the new tab.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_close_tab",
            "description": "Close the active tab in Brave Browser.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "media_control",
            "description": "Pause, resume or skip whatever is playing (YouTube in the browser, Spotify, VLC…). "
                           "Use for 'pause the song', 'resume', 'next song', 'go back'.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["pause", "play", "toggle", "next", "previous", "stop"]},
            }, "required": ["action"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_tab_summary",
            "description": "Answer questions about the user's open Brave tabs: how many are open, "
                           "which sites, and how many are duplicates. Read-only — use this, never "
                           "keyboard shortcuts, to count or inspect tabs.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_close_duplicate_tabs",
            "description": "Close Brave tabs that show the same page as another open tab. "
                           "Asks the user to confirm first.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_list_tabs",
            "description": "List all open tabs in Brave Browser with titles and URLs.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_switch_to_tab",
            "description": "Switch to a Brave tab by its number (1-based, from browser_list_tabs) or by a word "
                           "from its title/address (match: 'whatsapp').",
            "parameters": {
                "type": "object",
                "properties": {
                    "tab_index": {
                        "type": "integer",
                        "description": "1-based index of the tab to switch to.",
                    },
                    "match": {"type": "string", "description": "A word from the tab's title or address."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_back",
            "description": "Navigate back in Brave Browser history.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_forward",
            "description": "Navigate forward in Brave Browser history.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_reload",
            "description": "Reload the current page in Brave Browser.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_get_page_text",
            "description": (
                "Extract the visible text content of the current Brave Browser page. "
                "Strips scripts, styles, and navigation. Use to read page content."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters to return (default 5000).",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_get_links",
            "description": "Get all links on the current page with text and URLs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_links": {
                        "type": "integer",
                        "description": "Maximum links to return (default 20).",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_get_inputs",
            "description": (
                "List all input fields, textareas, selects on the current Brave page. "
                "Returns name, type, placeholder for each. Useful before filling forms."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click",
            "description": (
                "Click an element in Brave Browser by CSS selector (e.g. '#submit', '.btn-primary'). "
                "If you only know the visible text (e.g. 'Compose', 'Sign In'), "
                "prefer browser_click_text instead — it is more reliable for text-based clicking. "
                "This tool auto-redirects to browser_click_text when the selector "
                "doesn't look like CSS."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector for the element (e.g. '#submit', '.btn-primary', 'button[type=submit]'). "
                                       "Do NOT use names like 'compose_button' — use browser_click_text for text labels.",
                    }
                },
                "required": ["selector"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click_text",
            "description": (
                "Click an element in Brave Browser by its visible text. "
                "Searches buttons, links, and clickable elements. "
                "PREFERRED over browser_click when you know the text label. "
                "Use exact visible text like 'Compose', 'Sign In', 'Next' — "
                "NOT snake_case like 'compose_button'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The visible text of the element to click (e.g. 'Submit', 'Sign In', 'Compose', 'Next').",
                    }
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_type",
            "description": (
                "Type text into a Brave Browser element by CSS selector. "
                "Dispatches 'input' AND 'change' events for React compatibility. "
                "Handles contenteditable elements with execCommand."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector for the input element.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Text to type into the element.",
                    },
                    "clear_first": {
                        "type": "boolean",
                        "description": "Clear existing content first (default true).",
                    },
                },
                "required": ["selector", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_type_by_label",
            "description": (
                "Type into a Brave Browser input by its label, placeholder, or aria-label. "
                "Use when you know the field label but not the CSS selector."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "label_or_placeholder": {
                        "type": "string",
                        "description": "Label, placeholder, or aria-label text of the input.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Text to type.",
                    },
                    "clear_first": {
                        "type": "boolean",
                        "description": "Clear existing content first (default true).",
                    },
                },
                "required": ["label_or_placeholder", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_press_key",
            "description": (
                "Dispatch a keyboard event in Brave Browser. "
                "Use for Enter, Tab, Escape, ArrowDown, etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "Key name (e.g. 'Enter', 'Tab', 'Escape', 'ArrowDown').",
                    },
                    "selector": {
                        "type": "string",
                        "description": "Optional CSS selector to target. Default: active element.",
                    },
                },
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_scroll",
            "description": (
                "Scroll the Brave Browser page in a direction. "
                "Supports up, down, left, right, top, bottom."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "Scroll direction: 'up', 'down', 'left', 'right', 'top', 'bottom'.",
                    },
                    "pixels": {
                        "type": "integer",
                        "description": "Pixels to scroll (default 500).",
                    },
                },
                "required": ["direction"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_fill_form",
            "description": (
                "Fill multiple form fields at once in Brave Browser. "
                "Pass a JSON mapping of CSS selectors to values."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "field_values": {
                        "type": "string",
                        "description": 'JSON mapping selector → value, e.g. \'{"#email": "user@example.com", "#password": "secret"}\'.',
                    }
                },
                "required": ["field_values"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_select_option",
            "description": "Select an option in a dropdown <select> element.",
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector for the select element.",
                    },
                    "value": {
                        "type": "string",
                        "description": "Option value or visible text to select.",
                    },
                },
                "required": ["selector", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_wait_for_element",
            "description": (
                "Wait for a CSS selector to appear on the Brave Browser page. "
                "Polls every 0.5s. Use after navigation or actions that change the page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector to wait for.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Max seconds to wait (default 10).",
                    },
                },
                "required": ["selector"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_get_dom_summary",
            "description": (
                "Get a structured summary of all interactive elements on the current "
                "Brave page — buttons, links, inputs, etc. Use to understand page layout."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "max_elements": {
                        "type": "integer",
                        "description": "Max elements to include (default 50).",
                    },
                    "question": {
                        "type": "string",
                        "description": "What you're looking for ('problem 2', 'the Run button') — those elements "
                                       "come first, from the whole page.",
                    },
                },
                "required": [],
            },
        },
    },

    # ==================================================================
    # Browser extras
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "browser_get_page_html",
            "description": "Get the raw HTML of the current browser page (truncated). Use only when page text is not enough.",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_chars": {
                        "type": "integer",
                        "description": "Max characters to return (default 10000)."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click_xpath",
            "description": "Click an element in the browser by XPath (e.g. \"//button[text()='Next']\"). Use when CSS selectors and visible text fail.",
            "parameters": {
                "type": "object",
                "properties": {
                    "xpath": {
                        "type": "string",
                        "description": "XPath of the element to click."
                    }
                },
                "required": [
                    "xpath"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "browser_check_checkbox",
            "description": "Check or uncheck a checkbox in the browser by CSS selector.",
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector of the checkbox."
                    },
                    "check": {
                        "type": "boolean",
                        "description": "true to check (default), false to uncheck."
                    }
                },
                "required": [
                    "selector"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "browser_submit_form",
            "description": "Submit a form on the current browser page (clicks its submit button).",
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector of the form (default 'form', the first form)."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "browser_wait_for_page_load",
            "description": "Wait until the current browser page has finished loading.",
            "parameters": {
                "type": "object",
                "properties": {
                    "timeout": {
                        "type": "number",
                        "description": "Max seconds to wait (default 10)."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "browser_element_exists",
            "description": "Check whether an element exists on the current browser page. Returns 'exists' or 'not_found'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector to check."
                    }
                },
                "required": [
                    "selector"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "browser_scroll_to_element",
            "description": "Scroll the browser page until the element matching a CSS selector is in view.",
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector of the element."
                    }
                },
                "required": [
                    "selector"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "web_ecommerce_search",
            "description": "Search a shopping site for a product and list the results with prices. Use for 'find a usb cable on amazon', 'search ebay for headphones'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "product": {
                        "type": "string",
                        "description": "Product to search for."
                    },
                    "site": {
                        "type": "string",
                        "description": "Shopping site domain (default 'amazon.com'), e.g. 'ebay.com', 'flipkart.com'."
                    }
                },
                "required": [
                    "product"
                ]
            }
        }
    },

    # ==================================================================
    # Gmail-specific (via Brave Browser JS injection)
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "gmail_compose_draft",
            "description": (
                "Open Gmail compose in Brave and fill To/Subject/Body as a DRAFT. "
                "NEVER auto-sends. The user must manually click Send. "
                "Use this tool DIRECTLY when the user asks to write/compose/draft an email. "
                "All fields are optional — call with just subject+body if recipient unknown, "
                "or with no args to open a blank compose window."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {
                        "type": "string",
                        "description": "Recipient email address (optional — opens blank compose if empty).",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject (optional).",
                    },
                    "body": {
                        "type": "string",
                        "description": "Email body text (optional).",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gmail_read_email",
            "description": (
                "Read the currently open Gmail email in Brave Browser. "
                "Extracts sender, subject, date, and body."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },

    # ==================================================================
    # Web Agent — autonomous browsing intelligence
    # ==================================================================
    {
        "type": "function",
        "function": {
            "name": "web_analyze_page",
            "description": (
                "Deep analysis of the current Brave page: classifies site type, "
                "lists interactive elements, detects obstacles (cookie banners, "
                "login walls, CAPTCHAs), and shows web memory context."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_scan_for_obstacles",
            "description": (
                "Scan the current page for obstacles: cookie banners, login walls, "
                "CAPTCHAs, popups, paywalls. Returns list of detected obstacles."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_handle_obstacle",
            "description": (
                "Handle a detected web obstacle. Auto-dismisses cookie banners "
                "and popups. Reports CAPTCHAs, login walls, and paywalls for "
                "manual user intervention."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "obstacle_type": {
                        "type": "string",
                        "description": "Type: 'cookie_banner', 'popup_modal', 'captcha', 'login_wall', 'paywall'. Empty = auto-detect.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_execute_goal",
            "description": (
                "Execute a high-level web browsing goal autonomously. "
                "Analyzes pages, handles obstacles, and takes action. "
                "Use for complex multi-step web tasks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "Natural language goal (e.g. 'Search for Python tutorials on YouTube').",
                    }
                },
                "required": ["goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_smart_click",
            "description": (
                "Smart click in Brave: uses learned selectors from memory, "
                "then text search, then DOM search. Best for clicking elements "
                "when you know the visible label or description."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_description": {
                        "type": "string",
                        "description": "Element text, label, or CSS selector to click.",
                    }
                },
                "required": ["element_description"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_youtube_search",
            "description": "Search YouTube for a query in Brave Browser.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "YouTube search query.",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_youtube_play_first",
            "description": "Play the first video from YouTube search results in Brave.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    # ------------------------------------------------------------------
    # Learning from the web + terminal (actuators/howto_agent.py, shell.py)
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "learn_how_to",
            "description": (
                "Find out how to do something on this computer when you don't know how: checks how-tos "
                "that worked before, else searches Google (incl. its AI Overview) and reads the top pages, "
                "and returns concrete steps for this machine. Call it FIRST whenever you're unsure how to "
                "do a task or a step — then follow the steps it returns."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "What to do, e.g. 'turn on night light'."},
                    "context": {"type": "string", "description": "Optional: what was already tried or the app involved."},
                },
                "required": ["task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "Run a terminal (bash) command on this computer. The user is always asked out loud first. "
                "Use for settings commands (e.g. gsettings), package queries and other shell steps."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The exact bash command."},
                    "reason": {"type": "string", "description": "Short purpose, spoken to the user (e.g. 'turn on night light')."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command_confirmed",
            "description": "INTERNAL — runs a command the user already approved. Never call this directly; use run_command.",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "classify_command",
            "description": "INTERNAL — the planner asks whether a command only reads (read_only), changes things, or is refused.",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_learned_howto",
            "description": "INTERNAL — the daemon remembers a how-to after all its steps worked. Never call this directly.",
            "parameters": {"type": "object", "properties": {"howto_id": {"type": "string"}}, "required": ["howto_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_howto",
            "description": "Forget a how-to DEMASCAS learned earlier (when it stopped working or the user asks).",
            "parameters": {
                "type": "object",
                "properties": {"task": {"type": "string", "description": "The task the how-to was for."}},
                "required": ["task"],
            },
        },
    },
    # ------------------------------------------------------------------
    # Assignment mode (actuators/assignment_agent.py)
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "do_assignment",
            "description": (
                "Do the assignment open in the user's current browser tab: reads the whole page, "
                "solves it (coding problems, written answers, MCQs) and fills in the answers / writes "
                "the code into the page's editor. Runs in the BACKGROUND and replies immediately; "
                "progress is spoken later. Never submits without asking the user. "
                "Use when the user says 'do this assignment', 'solve this problem', 'answer this quiz'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "instructions": {
                        "type": "string",
                        "description": "The user's request in their own words, including any language or "
                                       "scope they mentioned (e.g. 'solve it in C++', 'only question 2').",
                    },
                },
                "required": ["instructions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assignment_status",
            "description": "Report how the background assignment job is going.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_assignment",
            "description": "Stop the background assignment job.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assignment_submit",
            "description": (
                "Click Submit on the assignment page. ONLY call this after the user explicitly said "
                "yes to submitting."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    # ------------------------------------------------------------------
    # Screen tasks (actuators/screen_task.py)
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "do_screen_task",
            "description": (
                "Read what's on the user's screen — the WHOLE content (scrolled through), in any app: the browser "
                "tab, a text editor, a terminal, a document — work out what it asks and what the user wants, then "
                "DO it and check it: code into an editor or at the cursor, a written reply, answers, an "
                "explanation, or steps to carry out. Runs in the BACKGROUND; progress is spoken later. Use for "
                "'read the screen and …', 'look at this problem and write the code where my cursor is', "
                "'explain the error in my terminal', 'reply to this email on my screen'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "instructions": {"type": "string", "description": "The user's request in their own words."},
                    "context": {"type": "string",
                                "description": "Earlier turns as JSON [[user, reply], …] (optional)."},
                },
                "required": ["instructions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_followup",
            "description": "A change or next step for the screen task in progress ('use Python instead', "
                           "'make it shorter', 'now put it in the editor').",
            "parameters": {"type": "object", "properties": {
                "text": {"type": "string", "description": "What the user said."},
                "context": {"type": "string", "description": "Earlier turns as JSON (optional)."}},
                "required": ["text"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screen_task_status",
            "description": "Say what the current screen task is doing (or how it ended) and its goal.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_screen_task",
            "description": "Stop the screen task in progress.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    # ------------------------------------------------------------------
    # Finding things and strategies (core/locate.py, core/strategies.py)
    # ------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "open_chat",
            "description": ("Open the chat with a person or group in a messaging web app (WhatsApp by default; also "
                            "Telegram, Messenger, Instagram…): opens the app where it lives, searches the name "
                            "(tolerates misheard spellings), opens the closest match and checks it opened. Use for "
                            "'open Rohan's chat', 'open my chat with Riya on WhatsApp', 'open that chat'."),
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "The person or group; empty for 'that chat'."},
                "app": {"type": "string", "description": "The messaging app (default whatsapp)."},
                "context": {"type": "string", "description": "Earlier turns as JSON (optional)."}},
                "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "advise",
            "description": ("Thorough, concrete guidance like a mentor: how to start learning something, a roadmap, "
                            "what to study next, career or study advice — also for a friend the user mentions. Runs in "
                            "the background (thinks properly, then speaks a summary and saves the full guide)."),
            "parameters": {"type": "object", "properties": {
                "question": {"type": "string", "description": "What guidance is wanted, in the user's words."},
                "context": {"type": "string", "description": "Earlier turns as JSON [[user, reply], …] (optional)."}},
                "required": ["question"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ensure_open",
            "description": ("Open an app or site WHERE IT LIVES and wait until it's ready: an open window or Brave tab "
                            "is brought up, else the installed app is started, else its website opens in a new tab. "
                            "Says when it needs a login. Use before reading or doing something in WhatsApp, Gmail, "
                            "Telegram, Spotify, Notion…"),
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "The app or site, e.g. 'WhatsApp'."}}, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "locate",
            "description": "Say where an app or site is on this computer (open window, tab, installed, or website) "
                           "without opening it.",
            "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "answer_from_screen",
            "description": ("Read ALL of an app/site/window (opening it first when `name` is given; long lists are "
                            "scrolled, unread badges counted in code) and answer a question from what's there — e.g. "
                            "'which chats have unread messages' in WhatsApp."),
            "parameters": {"type": "object", "properties": {
                "question": {"type": "string"}, "name": {"type": "string", "description": "App or site (optional)."}},
                "required": ["question"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_strategies",
            "description": "List the approaches DEMASCAS learned from tasks that worked, and how often they worked.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_strategy",
            "description": "Forget a learned strategy (the one closest to what the user names).",
            "parameters": {"type": "object", "properties": {"about": {"type": "string"}}, "required": ["about"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "continue_screen_task",
            "description": "Run the last screen task again from its goal (after a restart or a failure).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]


# ── Linux wording ─────────────────────────────────────────────────────
# The descriptions above are written for macOS.  On Linux the same tools
# work (system_control_linux translates ⌘ shortcuts to GNOME ones), so only
# the app names the model is shown need adjusting.
if __import__("sys").platform.startswith("linux"):
    import json as _json

    _LINUX_WORDING = [
        ("a macOS browser", "a web browser"), ("a macOS application", "an application"),
        ("macOS application", "application"),
        ("macOS ", ""), ("Safari", "Firefox"), ("Finder", "Files"),
        ("Brave Browser", "the browser"), ("Brave page", "browser page"), ("in Brave", "in the browser"),
    ]
    _text = _json.dumps(TOOLS, ensure_ascii=False)
    for _mac, _linux in _LINUX_WORDING:
        _text = _text.replace(_mac, _linux)
    TOOLS = _json.loads(_text)
