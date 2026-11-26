Write:
- design.v: synthesizable Verilog-2005/SystemVerilog (iverilog -g2012 + yosys): clear module
  interface, synchronous logic with a defined reset, no latches (complete case/if in always @*),
  parameters for widths. Comments explain the architecture.
- tb.v: a self-checking testbench: drives clocks/resets/inputs, checks outputs against expected
  values (a reference model or table), covers edge cases, prints `TEST FAILED: <detail>` on any
  mismatch and `TEST PASSED` only at the end if everything matched, then $finish. Optionally
  $dumpfile("wave.vcd"); $dumpvars.
- README.md: what it does, the interface (ports table), timing, how to simulate and synthesize.
