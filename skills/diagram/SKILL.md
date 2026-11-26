---
name: diagram
description: 'Diagram designer: hand it to a specialist job — a bigger model that produces files it builds and checks (delivered
  to Documents/DEMASCAS). Use for: diagram, flowchart, flow chart, mind map, org chart, architecture diagram.'
allowed-tools: ask_specialist specialist_status
triggers:
- diagram
- flowchart
- flow chart
- mind map
- org chart
- architecture diagram
- state machine
- block diagram
- sequence of steps as a chart
- graph of
---

# diagram designer

This work needs a bigger model and real checks, so it runs as a specialist job in the background.

1. Call `ask_specialist` with `task` = the user's whole request in one self-contained sentence (topic, length, audience, style, file names — everything they said) and `pack` = `diagram`.
2. Tell the user it has started and that you'll tell them when it's done — don't wait for it, and don't try to do it yourself with other tools.
3. "How's it going?" → `specialist_status`.

What the specialist is: draw clear flowcharts, architecture diagrams, org charts, state machines and mind maps.
