---
name: reason
description: 'Careful reasoner: hand it to a specialist job — a bigger model that produces a checked answer. Use for: think
  hard, think harder, think carefully, think deeply, think it through, big brain.'
allowed-tools: ask_specialist specialist_status
triggers:
- think hard
- think harder
- think carefully
- think deeply
- think it through
- big brain
- solve this properly
- reason through
- reason about
- critical thinking
---

# careful reasoner

This work needs a bigger model and real checks, so it runs as a specialist job in the background.

1. Call `ask_specialist` with `task` = the user's whole request in one self-contained sentence (topic, length, audience, style, file names — everything they said) and `pack` = `reason`.
2. Tell the user it has started and that you'll tell them when it's done — don't wait for it, and don't try to do it yourself with other tools.
3. "How's it going?" → `specialist_status`.

What the specialist is: solve hard problems that need real critical thinking: logic, planning, trade-offs, puzzles, estimates, decisions.
