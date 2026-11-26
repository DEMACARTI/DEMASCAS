"""
DEMASCAS — actuators/network.py
Web search and page reading capabilities.

  - search_web(query)   → ranked results from core/research.py (the one place that searches)
  - read_webpage(url)   → main content of any URL as markdown (actuators/web_scraper.py:
                          concurrent fetch, 24 h cache, browser rendering for JS pages)

Text is truncated to 6 000 chars to stay within the LLM context budget.
"""


# Suppress SSL warnings for local assistant use
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_MAX_TEXT_CHARS = 6000  # keep LLM context lean


def search_web(query: str, max_results: int = 5) -> str:
    """Ranked web results (titles, URLs, snippets) from core/research.py — Google in your Brave + DuckDuckGo."""
    from core.research import search_text
    return search_text(query, max_results=min(max_results, 10))


def read_webpage(url: str) -> str:
    """
    Fetches a webpage and extracts the main readable content as markdown
    (numbered steps, headings and code blocks kept). Cached for 24 h;
    JavaScript-only pages are rendered in the browser when one is attached.

    Args:
        url: The full URL to read (e.g. 'https://en.wikipedia.org/wiki/Python').

    Returns:
        The extracted text content (truncated to ~6 000 chars), or an error message.
    """
    from actuators.web_scraper import fetch_page

    print(f"[*] DEMASCAS is reading webpage: '{url}'...")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    page = fetch_page(url, max_chars=_MAX_TEXT_CHARS + 1)
    if not page["ok"]:
        return f"[-] Failed to read webpage: {page['error'] or 'no response'}"
    text = page["text"].strip()
    if not text:
        return f"[-] No readable text content found at {url}."
    if len(text) > _MAX_TEXT_CHARS:
        text = text[:_MAX_TEXT_CHARS] + "\n\n[...truncated — page has more content]"
    return f"Content from {url}:\n\n{text}"


