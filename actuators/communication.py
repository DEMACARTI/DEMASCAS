"""
DEMASCAS — actuators/communication.py
JARVIS-Grade Communication Tools — email, messaging, contacts, research.

These tools make DEMASCAS feel like JARVIS by enabling:
  - Read the current email/message on screen (VLM-powered)
  - Compose emails using task-specific prompts
  - Smart reply to visible messages
  - Confirm-and-execute safety gate
  - Extract contact info from screen/conversation
  - Web research with structured reports

All tools use EXISTING infrastructure:
  - the vision model for screen reading (Ollama)
  - the text model for drafting (Ollama)
  - the GNOME desktop bridge (AT-SPI) and Brave over CDP for UI automation
  - No new models, no extra RAM

RAM BUDGET: 0 MB extra.
"""

from __future__ import annotations

import json

from sensors.vision import take_screenshot_base64, vision_query

from core import llm


# ═══════════════════════════════════════════════════════════════════════
# 1. READ CURRENT EMAIL — extracts email content from screen via VLM
# ═══════════════════════════════════════════════════════════════════════

def read_current_email() -> str:
    """
    Uses the VLM to read and extract the email/message currently visible
    on screen. Works with Mail, Gmail in browser, Outlook, etc.

    Returns:
        JSON string with: {from, subject, body_preview, timestamp}
        or error message.
    """
    print("[📧 COMM] Reading current email from screen...")

    screenshot = take_screenshot_base64()
    if screenshot.startswith("[-]"):
        return screenshot

    vlm_prompt = (
        "Look at this screen and extract the email/message content. "
        "Return ONLY a JSON object:\n"
        '{"from":"<sender name or email>","subject":"<subject line>",'
        '"body_preview":"<first 300 chars of email body>",'
        '"timestamp":"<date/time if visible>","app":"<email app name>"}\n'
        "If no email is visible, return: "
        '{"error":"No email visible on screen"}\n'
        "Output ONLY the JSON."
    )

    resp = vision_query(vlm_prompt, screenshot)
    if resp.startswith("[-]"):
        return resp

    # Try to parse and return structured data
    try:
        first_brace = resp.find("{")
        last_brace = resp.rfind("}")
        if first_brace >= 0 and last_brace > first_brace:
            parsed = json.loads(resp[first_brace:last_brace + 1])
            if "error" in parsed:
                return f"[-] {parsed['error']}"
            return json.dumps(parsed, indent=2)
    except (json.JSONDecodeError, KeyError):
        pass

    return f"[-] Could not parse email from screen: {resp[:200]}"


# ═══════════════════════════════════════════════════════════════════════
# 2. COMPOSE EMAIL — creates an email draft using task-specific prompts
# ═══════════════════════════════════════════════════════════════════════

def compose_email(
    recipient: str = "",
    subject: str = "",
    key_points: str = "",
    tone: str = "professional",
) -> str:
    """
    Composes an email draft. Does NOT send — returns the draft for
    user confirmation via the CONFIRMING state.

    Uses the LLM text model with the compose_email prompt template
    for high-quality output from the 3B model.

    Args:
        recipient: Who to send to (name or email)
        subject: Email subject (optional — will be generated if empty)
        key_points: What the email should convey
        tone: "formal", "casual", or "professional" (default)

    Returns:
        JSON string with: {subject, body, to, tone, confirm}
    """

    print(f"[📧 COMM] Composing email to '{recipient}' about '{key_points[:50]}'...")

    from core.prompt_templates import compose_email_prompt
    from core.screen_context import get_screen_context_block

    screen_ctx = get_screen_context_block()

    # Build prompt
    system_prompt = compose_email_prompt(
        screen_context=screen_ctx,
    )

    user_msg = f"Write an email"
    if recipient:
        user_msg += f" to {recipient}"
    if subject:
        user_msg += f" with subject '{subject}'"
    if key_points:
        user_msg += f". Key points: {key_points}"
    user_msg += f". Tone: {tone}."

    try:
        content = llm.chat(llm.TEXT_MODEL, system_prompt, user_msg,
                       max_tokens=300, temperature=0.3, timeout=15)

        # Try to extract JSON
        first_brace = content.find("{")
        last_brace = content.rfind("}")
        if first_brace >= 0 and last_brace > first_brace:
            parsed = json.loads(content[first_brace:last_brace + 1])
            # Ensure required fields
            result = {
                "subject": parsed.get("subject", subject or "No subject"),
                "body": parsed.get("body", content),
                "to": parsed.get("to", recipient),
                "tone": parsed.get("tone", tone),
                "confirm": parsed.get("confirm",
                    f"I've drafted an email to {recipient or 'them'}. Want me to proceed?"),
            }
            return json.dumps(result, indent=2)

        # If no JSON, wrap raw content
        return json.dumps({
            "subject": subject or "Email",
            "body": content,
            "to": recipient,
            "tone": tone,
            "confirm": f"I've drafted an email. Want me to proceed?",
        }, indent=2)

    except Exception as e:
        return f"[-] Email composition failed: {e}"


# ═══════════════════════════════════════════════════════════════════════
# 3. SMART REPLY — reads email on screen, generates context-aware reply
# ═══════════════════════════════════════════════════════════════════════

def smart_reply(
    instructions: str = "",
    tone: str = "",
) -> str:
    """
    Reads the email/message currently on screen and generates a reply.
    Combines VLM (to read the screen) + text model (to draft reply).

    Args:
        instructions: Optional guidance (e.g. "accept the meeting", "decline politely")
        tone: Override tone (otherwise matches the original message's tone)

    Returns:
        JSON string with: {reply, original_subject, tone, confirm}
    """

    print("[📧 COMM] Smart reply — reading screen and drafting...")

    # Step 1: Read the email on screen
    email_data = read_current_email()
    if email_data.startswith("[-]"):
        return email_data

    # Step 2: Draft reply using task template
    from core.prompt_templates import smart_reply_prompt
    from core.screen_context import get_screen_context_block

    screen_ctx = get_screen_context_block()

    system_prompt = smart_reply_prompt(
        email_content=email_data,
        screen_context=screen_ctx,
    )

    user_msg = "Write a reply to the email shown on screen."
    if instructions:
        user_msg += f" Instructions: {instructions}"
    if tone:
        user_msg += f" Use a {tone} tone."

    try:
        content = llm.chat(llm.TEXT_MODEL, system_prompt, user_msg,
                       max_tokens=300, temperature=0.3, timeout=15)

        # Parse reply JSON
        first_brace = content.find("{")
        last_brace = content.rfind("}")
        if first_brace >= 0 and last_brace > first_brace:
            parsed = json.loads(content[first_brace:last_brace + 1])
            result = {
                "reply": parsed.get("reply", content),
                "tone": parsed.get("tone", tone or "matched"),
                "confirm": parsed.get("confirm",
                    "I've drafted a reply. Shall I type it in?"),
            }
            return json.dumps(result, indent=2)

        return json.dumps({
            "reply": content,
            "tone": tone or "auto",
            "confirm": "I've drafted a reply. Shall I type it in?",
        }, indent=2)

    except Exception as e:
        return f"[-] Smart reply failed: {e}"


# ═══════════════════════════════════════════════════════════════════════
# 4. CONFIRM AND EXECUTE — safety gate for risky actions
# ═══════════════════════════════════════════════════════════════════════

def confirm_and_execute(
    action_description: str,
    tool_name: str,
    tool_args: str = "{}",
) -> str:
    """
    Stores a pending action for user confirmation.
    The Rust daemon will enter CONFIRMING state, speak the description,
    and wait for yes/no.

    This tool does NOT execute anything — it returns the confirmation
    request. The daemon handles the yes/no flow.

    Args:
        action_description: Human-readable description of what will happen
        tool_name: Tool to execute if confirmed
        tool_args: JSON string of tool arguments

    Returns:
        JSON with: {status, confirm_speech, pending_tool, pending_args}
    """
    print(f"[⚠️ CONFIRM] Queuing: {action_description}")

    try:
        args = json.loads(tool_args) if isinstance(tool_args, str) else tool_args
    except json.JSONDecodeError:
        args = {}

    return json.dumps({
        "status": "pending_confirmation",
        "confirm_speech": action_description,
        "pending_tool": tool_name,
        "pending_args": args,
    })


# ═══════════════════════════════════════════════════════════════════════
# 5. EXTRACT CONTACT — pulls contact info from screen or conversation
# ═══════════════════════════════════════════════════════════════════════

def extract_contact() -> str:
    """
    Uses the VLM to extract contact information visible on screen.
    Works with: email headers, contact cards, social profiles,
    business cards, signatures, etc.

    Returns:
        JSON string with: {name, email, phone, organization, source}
    """
    print("[👤 COMM] Extracting contact info from screen...")

    screenshot = take_screenshot_base64()
    if screenshot.startswith("[-]"):
        return screenshot

    vlm_prompt = (
        "Look at this screen and extract any contact information visible. "
        "Return ONLY a JSON object:\n"
        '{"name":"<full name>","email":"<email address or null>",'
        '"phone":"<phone number or null>","organization":"<company/org or null>",'
        '"source":"<where you found this info>"}\n'
        'If no contact info is visible: {"error":"No contact information visible"}\n'
        "Output ONLY the JSON."
    )

    resp = vision_query(vlm_prompt, screenshot)
    if resp.startswith("[-]"):
        return resp

    try:
        first_brace = resp.find("{")
        last_brace = resp.rfind("}")
        if first_brace >= 0 and last_brace > first_brace:
            parsed = json.loads(resp[first_brace:last_brace + 1])
            if "error" in parsed:
                return f"[-] {parsed['error']}"

            # Auto-save to people graph
            try:
                from core.learning import add_person
                name = parsed.get("name", "")
                if name:
                    add_person(
                        name=name,
                        email=parsed.get("email"),
                        phone=parsed.get("phone"),
                        organization=parsed.get("organization"),
                        source="screen_extraction",
                    )
            except Exception:
                pass  # non-fatal

            return json.dumps(parsed, indent=2)
    except (json.JSONDecodeError, KeyError):
        pass

    return f"[-] Could not extract contact info: {resp[:200]}"


# ═══════════════════════════════════════════════════════════════════════
# 6. WEB RESEARCH AND REPORT — structured research with synthesis
# ═══════════════════════════════════════════════════════════════════════

