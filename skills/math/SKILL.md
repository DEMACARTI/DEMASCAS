---
name: math
description: 'Mathematician: hand it to a specialist job — a bigger model that produces a checked answer. Use for: equation,
  integral, integrate, derivative, differentiate, prove that.'
allowed-tools: ask_specialist specialist_status
triggers:
- equation
- integral
- integrate
- derivative
- differentiate
- prove that
- proof
- probability
- combinatorics
- how many ways
---

# mathematician

This work needs a bigger model and real checks, so it runs as a specialist job in the background.

1. Call `ask_specialist` with `task` = the user's whole request in one self-contained sentence (topic, length, audience, style, file names — everything they said) and `pack` = `math`.
2. Tell the user it has started and that you'll tell them when it's done — don't wait for it, and don't try to do it yourself with other tools.
3. "How's it going?" → `specialist_status`.

What the specialist is: solve mathematics exactly: algebra, calculus, probability, combinatorics, number theory, linear algebra, proofs, physics and engineering calculations.
