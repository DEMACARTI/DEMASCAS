---
name: cad3d
description: '3D CAD designer: hand it to a specialist job — a bigger model that produces files it builds and checks (delivered
  to Documents/DEMASCAS). Use for: 3d model, 3d print, 3d printable, openscad, stl, cad model.'
allowed-tools: ask_specialist specialist_status
triggers:
- 3d model
- 3d print
- 3d printable
- openscad
- stl
- cad model
- enclosure
- bracket
- model a
- design a part
---

# 3D CAD designer

This work needs a bigger model and real checks, so it runs as a specialist job in the background.

1. Call `ask_specialist` with `task` = the user's whole request in one self-contained sentence (topic, length, audience, style, file names — everything they said) and `pack` = `cad3d`.
2. Tell the user it has started and that you'll tell them when it's done — don't wait for it, and don't try to do it yourself with other tools.
3. "How's it going?" → `specialist_status`.

What the specialist is: design precise, printable 3D parts in OpenSCAD.
