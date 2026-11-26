---
name: coding-sites
description: Coding problems on LeetCode, InterviewBit, HackerRank and similar — open a problem, write the solution in
  the site's editor, run it, submit after the user says yes.
allowed-tools: do_screen_task task_followup assignment_status assignment_submit browser_snapshot browser_click_ref ensure_open
triggers: [leetcode, lead code, interviewbit, hackerrank, codeforces, solve this problem, write the solution, run the code]
license: DEMASCAS
---
# Coding sites

- To solve the problem on screen, call `do_screen_task` with the user's words — it reads the whole problem, writes
  the code into the page's editor, runs the samples and the site's Run, and asks before Submit. Don't write code into
  files or the terminal, and don't "generate a solution" yourself in the chat.
- A follow-up ("use Python", "run it again", "it's wrong") → `task_followup`. "How's it going" → `assignment_status`.
- Submit only with the user's yes → `assignment_submit`.
- To open a problem first: the coding site's tab (`ensure_open`), then the web-lists way: `browser_snapshot` with the
  problem's number/title → `browser_click_ref`.
