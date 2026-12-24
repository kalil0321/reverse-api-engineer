

**Check the values, not only that it runs:** a client that runs can still return wrong data. Before you call it working, read what it really returned and compare it with what the site shows.
- Each field holds the one thing its name says. No HTML tags or entities, no label, no neighbouring text
- When the site puts several things in one element, split them into fields of their own. When it does not give a value, leave that field empty and say so in the README, rather than filling it with something close
- When it returns a list, read some of the first items, some from the middle, the last ones and the longest value of each field, and count the empty and the repeated values. If the task asks for all of them, compare their number with the total the site shows and check that the last page was reached
- Never conclude that a list has a single page because one attempt found no more: a button that changed nothing may belong to a cookie banner or a filter. When the list is on a page you can open, scroll the rendered page to the end of the list and read what is there: page numbers, arrows, "next", "more". Follow the addresses these really use, and look in the page's own data for a total or a page count. Few items for a large organization, or a round number of them, usually means there are more
- Fix the client and run it again until all of this holds