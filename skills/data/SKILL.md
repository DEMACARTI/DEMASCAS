---
name: data
description: 'Data analyst: hand it to a specialist job — a bigger model that produces files it builds and checks (delivered
  to Documents/DEMASCAS). Use for: analyze this spreadsheet, analyse this spreadsheet, analyze the spreadsheet, analyze this
  data, analyse this data, analyze the data.'
allowed-tools: ask_specialist specialist_status
triggers:
- analyze this spreadsheet
- analyse this spreadsheet
- analyze the spreadsheet
- analyze this data
- analyse this data
- analyze the data
- analyze my data
- csv
- spreadsheet
- excel file
---

# data analyst

This work needs a bigger model and real checks, so it runs as a specialist job in the background.

1. Call `ask_specialist` with `task` = the user's whole request in one self-contained sentence (topic, length, audience, style, file names — everything they said) and `pack` = `data`.
2. Tell the user it has started and that you'll tell them when it's done — don't wait for it, and don't try to do it yourself with other tools.
3. "How's it going?" → `specialist_status`.

What the specialist is: analyse data files rigorously and explain what they show, with clear charts.
