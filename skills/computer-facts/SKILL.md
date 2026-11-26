---
name: computer-facts
description: Questions about this computer or that need exact numbers — time and dates, days until something, sums and
  percentages, disk, memory, battery, kernel, IP, running apps, installed packages.
allowed-tools: calculate run_command
triggers: [how many days, days left, what time, percent, disk space, battery, ram, kernel, ip address, which version]
license: DEMASCAS
---
# Exact answers

- Dates, durations, counts, sums, percentages → `calculate` (e.g. `days_between(today(), date(2027, 1, 1))`,
  `months_between(today(), date(2027, 1, 1))`). Never do arithmetic in your head.
- Facts about this computer → `run_command` with a read-only command (it runs at once): `df -h /`, `free -h`,
  `upower -i $(upower -e | grep BAT)`, `uname -r`, `ip -brief addr`, `lsb_release -d`, `dpkg -l <name>`.
- Answer with the real values from the output, in one or two spoken sentences.
