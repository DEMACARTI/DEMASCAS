Write diagram.dot (Graphviz DOT).
- Pick the right engine layout via graph attributes (rankdir=TB/LR), splines=ortho or spline,
  nodesep/ranksep for breathing room.
- Consistent node styles by role (shape, style=filled,rounded, fillcolor from one palette,
  fontname="Inter"), short labels (≤ 5 words; use \n for two lines), labelled edges where meaning
  isn't obvious, clusters (subgraph cluster_x) for groups.
- Correctness first: every step/component from the request appears, the flow matches reality.
