Write circuit.py using SKiDL with KiCad 9 libraries:
    import os
    os.environ.setdefault("KICAD9_SYMBOL_DIR", "/usr/share/kicad/symbols")
    os.environ.setdefault("KICAD9_FOOTPRINT_DIR", "/usr/share/kicad/footprints")
    from skidl import *
    set_default_tool(KICAD9)
- Use standard symbols (Device:R, Device:C, Device:LED, Device:D, Timer:NE555P, Connector:… etc.)
  and give EVERY part a real footprint ("Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
  "Package_DIP:DIP-8_W7.62mm", "Resistor_SMD:R_0805_2012Metric"…). Values with units and ratings.
- Correct engineering: compute component values (show the formula in comments), current limits,
  power ratings, decoupling capacitors at every IC, pull-ups where needed, a power connector and
  power flags (net.drive = POWER for supply nets) so ERC passes.
- At the end: ERC(); generate_netlist(file_="circuit.net"); and write bom.csv
  (reference, value, footprint, quantity, notes) yourself from the parts.
Also write README.md: what the circuit does, how it works, the key calculations, the BOM, and how
to lay it out (KiCad PCB Editor → File → Import → Netlist → circuit.net), with safety notes.
