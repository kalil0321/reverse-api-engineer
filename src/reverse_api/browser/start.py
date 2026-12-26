"""The page a manual capture opens on when no address was given: it asks which site to go to."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..repl.words import host_in

# Written into the empty tab, so that no request, script or binding of rae's reaches a site. The browser opens
# what was typed, not this page: a site then sees a visit that comes from nowhere, as with the address bar.
# Nor is it written into a site the user went to meanwhile: it holds what they asked for.
_SHOW = """(({html, asked, site, refused, shown}) => {
  if (location.href !== "about:blank") return null;
  if (!shown) { document.open(); document.write(html); document.close(); }
  const form = document.querySelector("form");
  if (!form) return null;
  const where = document.getElementById("where"), said = document.getElementById("asked");
  if (!shown) {
    if (asked) { said.querySelector("em").textContent = asked; said.hidden = false; }
    document.getElementById("refused").hidden = !refused;
    where.value = site; where.focus(); where.select();
  }
  return new Promise(done => form.addEventListener("submit", event => {
    event.preventDefault();
    document.getElementById("refused").hidden = true;
    if (where.value.replaceAll("/", "").trim()) done(where.value);
  }));
})(%s)"""


def start_page(prompt: str, refused: str | None = None, shown: bool = False) -> str:
    """The script that shows the page in an empty tab. Its promise gives what the user typed, nothing in any other tab.
    ``refused`` is an address typed there that Chrome does not open.
    ``shown`` listens again to the page already there: written anew, it would call off a visit still under way."""
    html = Path(__file__).with_name("start.html").read_text(encoding="utf-8")
    asked = " ".join(prompt.split())[:300]
    return _SHOW % json.dumps({"html": html, "asked": asked, "site": refused or _site(prompt), "refused": bool(refused), "shown": shown})


def _site(prompt: str) -> str:
    """The site a prompt names, without the rest of its address, which can hold a token. As it was written: the host
    of an http:// address or of an intranet would open elsewhere without its scheme."""
    given = re.search(r"(?i)(https?://)(?:[^\s/?#@]*@)?([^\s/?#]+)", prompt)
    if not given and (host := host_in(prompt)):
        given = re.search(rf"()({re.escape(host)}(?:\.[\w-]+)*(?::\d+)?)", prompt)  # shop.com.au, shop.com:8443
    return given[1] + given[2].rstrip(".,;:!)\"'") if given else ""
