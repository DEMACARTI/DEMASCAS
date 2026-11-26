---
name: web-lists
description: Find and open one item on a web page — a problem, a result, a video, a row in a long list ("open problem
  number 3", "click the second result", "open the Two Sum problem").
allowed-tools: browser_snapshot browser_click_ref browser_switch_to_tab browser_list_tabs ensure_open
triggers: [problem number, open problem, the first result, second result, click on the problem, in the list, locate problem, click problem, click on problem, problem with number]
license: DEMASCAS
---
# Finding an item on a page

1. Be on the right tab first: if the site isn't in front, `ensure_open` it (it switches to an open tab — never open a
   second copy).
2. `browser_snapshot` with a `question` naming the item ("problem 3", "Add Two Numbers"). The MOST RELEVANT part lists
   the matching rows and links with numbers [n].
3. Pick the LINK whose text is the item ("3. Longest Substring …"), not a tag, filter or menu that only contains the
   number. A spoken title may be misheard ("add to now" = "Add Two Numbers"): match the number first, then the closest
   title.
4. `browser_click_ref` with that n. Its result says where the page went — the title/address must now be the item.
   "The address didn't change" = it didn't open: take a new snapshot and try the item's own link.
5. Don't call `browser_get_dom_summary` for lists (it shows only the first 50 controls — menus, not the rows), and
   never navigate to a guessed URL when the item is on the page.
