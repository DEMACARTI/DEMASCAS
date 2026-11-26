Write build.py: a python-pptx (1.0) script that creates `presentation.pptx`.
- 16:9: prs.slide_width = Inches(13.333), prs.slide_height = Inches(7.5). Use the blank layout
  (prs.slide_layouts[6]) and place every element yourself — exact positions, nothing off the slide.
- Design: one consistent palette (background, primary, accent, text — define them once as RGBColor),
  generous margins (≥ 0.6 in), a clear hierarchy (title 36–44 pt, body 18–24 pt, captions ≥ 14 pt),
  one idea per slide, at most 5 bullets of ≤ 12 words. Mix layouts: title slide, section dividers,
  two-column, big number/stat, quote, timeline/process (shapes + connectors), comparison table, chart
  (pptx.chart with real data from the brief), closing slide.
- Text boxes: tf = box.text_frame; tf.word_wrap = True; set every run's font.size, font.name and
  colour explicitly. Size each box so its text fits: about (box width in pt) / (0.55 × font pt)
  characters per line and 1.25 × font pt per line. No overlapping text boxes.
- Fonts available: Inter, Lato, Ubuntu, DejaVu Sans, DejaVu Serif, Liberation Sans, Liberation Serif, Noto Sans, Noto Serif, FiraCode Nerd Font (code). No network: no downloaded images or fonts — build visuals from shapes
  (MSO_SHAPE rectangles, rounded rectangles, ovals, chevrons, lines), colour bands and charts.
- Add speaker notes (slide.notes_slide.notes_text_frame.text) with what to say.
- Content must be accurate and specific to the topic — real facts, no lorem ipsum, no placeholders.

python-pptx 1.0 API notes (these are the real names — others don't exist):
    from pptx import Presentation
    from pptx.util import Inches, Pt, Emu
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE, MSO_CONNECTOR
    from pptx.enum.text import PP_ALIGN, MSO_ANCHOR, MSO_AUTO_SIZE
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    shape = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, w, h)
    shape.fill.solid(); shape.fill.fore_color.rgb = RGBColor(0x12, 0x34, 0x56); shape.line.fill.background()
    box = slide.shapes.add_textbox(x, y, w, h); tf = box.text_frame
    tf.word_wrap = True; tf.auto_size = MSO_AUTO_SIZE.NONE; tf.vertical_anchor = MSO_ANCHOR.TOP
    tf.margin_left = tf.margin_right = Inches(0.1)
    p = tf.paragraphs[0]            # a new text frame already has one empty paragraph — use it
    p.alignment = PP_ALIGN.LEFT; p.space_after = Pt(8)
    r = p.add_run(); r.text = "First line"       # always add_run() — p.runs is EMPTY until a run exists
    r.font.size = Pt(20); r.font.name = "Inter"; r.font.bold = True; r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    p2 = tf.add_paragraph(); p2.level = 1
    r2 = p2.add_run(); r2.text = "Next line"; r2.font.size = Pt(18)
    tf.clear()                       # removes all text but keeps one empty paragraph (there is no remove_paragraph)
    line = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, x1, y1, x2, y2)   # the ONLY way to draw a line
    line.line.color.rgb = RGBColor(…); line.line.width = Pt(2)
    # MSO_SHAPE has NO line members (no LINE, STRAIGHT_LINE…). Common MSO_SHAPE names: RECTANGLE, ROUNDED_RECTANGLE,
    # OVAL, CHEVRON, PENTAGON, RIGHT_ARROW, ISOSCELES_TRIANGLE, DONUT, FLOWCHART_PROCESS. Positions are EMU — always
    # wrap numbers in Inches()/Pt() (Inches(2.0) + Inches(0.3) * i, never Inches(2.0) + 0.3).
    cd = CategoryChartData(); cd.categories = ["A", "B"]; cd.add_series("Series", (1.0, 2.0))
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, x, y, w, h, cd).chart
    slide.background.fill.solid(); slide.background.fill.fore_color.rgb = RGBColor(…)
    prs.save("presentation.pptx")
