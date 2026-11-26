Write:
- the code itself (sensible file names for the language),
- tests that really exercise it: normal cases, edge cases (empty, one element, large, invalid input),
- README.md: what it does, how to run it, how to use it (short),
- run_tests.sh: builds if needed and runs the tests; it must print exactly `ALL TESTS PASSED` as its
  last line only when every test passed, and exit non-zero otherwise.
  Python: use `"$PY"` (DEMASCAS's Python 3.12; numpy available, no pip installs). Plain `assert`s or
  unittest — no pytest. C/C++: g++ / gcc are available (`g++ -O2 -std=c++17 -Wall`).
No network, no reading files outside the folder. If the task needs a library that isn't
available, write the code anyway and put the install command in NEXT_STEPS.
