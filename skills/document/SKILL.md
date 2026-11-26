---
name: document
description: 'Writer and document designer: hand it to a specialist job — a bigger model that produces files it builds and
  checks (delivered to Documents/DEMASCAS). Use for: write a report, write an essay, essay on, essay about, report on, report
  about.'
allowed-tools: ask_specialist specialist_status
triggers:
- write a report
- write an essay
- essay on
- essay about
- report on
- report about
- write a letter
- cover letter
- write a document
- whitepaper
---

# writer and document designer

This work needs a bigger model and real checks, so it runs as a specialist job in the background.

1. Call `ask_specialist` with `task` = the user's whole request in one self-contained sentence (topic, length, audience, style, file names — everything they said) and `pack` = `document`.
2. Tell the user it has started and that you'll tell them when it's done — don't wait for it, and don't try to do it yourself with other tools.
3. "How's it going?" → `specialist_status`.

What the specialist is: write well-researched, well-structured reports, essays, letters and guides, and lay them out beautifully.
