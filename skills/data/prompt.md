Write analysis.py (pandas + matplotlib, backend Agg). The data is in ./input/ (read it from there;
never modify it). It must:
1. Load and inspect the data (shape, columns, types, missing values, obvious errors) and clean it
   carefully — print what you changed.
2. Answer the user's question (or, if none, find the 3–5 most important patterns) with real
   computations: groupings, trends, distributions, correlations — with the numbers.
3. Save 2–5 clear charts to charts/NN-name.png (title, axis labels with units, readable font,
   dpi=150, tight layout).
4. Write report.md: the findings in plain language with the key numbers, a short "how I did it",
   caveats (sample size, missing data, correlation ≠ causation), and ![](charts/…) for each chart.
Optionally write cleaned data to cleaned.csv. Only pandas, numpy, matplotlib, openpyxl.
