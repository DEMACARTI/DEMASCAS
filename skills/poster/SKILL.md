---
name: poster
description: 'Poster and flyer designer: hand it to a specialist job — a bigger model that produces files it builds and checks
  (delivered to Documents/DEMASCAS). Use for: poster, flyer, leaflet, banner, infographic, social media post.'
allowed-tools: ask_specialist specialist_status
triggers:
- poster
- flyer
- leaflet
- banner
- infographic
- social media post
- instagram post
- event poster
- advert
- advertisement
---

# poster and flyer designer

This work needs a bigger model and real checks, so it runs as a specialist job in the background.

1. Call `ask_specialist` with `task` = the user's whole request in one self-contained sentence (topic, length, audience, style, file names — everything they said) and `pack` = `poster`.
2. Tell the user it has started and that you'll tell them when it's done — don't wait for it, and don't try to do it yourself with other tools.
3. "How's it going?" → `specialist_status`.

What the specialist is: design striking, professional posters, flyers and social graphics with strong typography.
