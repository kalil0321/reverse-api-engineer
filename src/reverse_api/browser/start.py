"""The page a manual capture opens on when no address was given: it asks which site to go to."""

from __future__ import annotations

import json
from pathlib import Path

from ..repl.words import host_in

# Written into the empty tab, so that no request, script or binding of rae's reaches a site. The browser opens
# what was typed, not this page: a site then sees a visit that comes from nowhere, as with the address bar.
_SHOW = """(({html, asked, site}) => {
  document.open(); document.write(html); document.close();
  const form = document.querySelector("form"), where = document.getElementById("where"), said = document.getElementById("asked");
  if (asked) { said.querySelector("em").textContent = asked; said.hidden = false; }
  where.value = site; where.focus(); where.select();
  return new Promise(done => form.addEventListener("submit", event => {
    event.preventDefault();
    if (where.value.trim()) done(where.value);
  }));
})(%s)"""


def start_page(prompt: str) -> str:
    """The script that shows the page in an empty tab. Its promise gives what the user typed."""
    html = Path(__file__).with_name("start.html").read_text(encoding="utf-8")
    return _SHOW % json.dumps({"html": html, "asked": " ".join(prompt.split())[:300], "site": host_in(prompt)})
