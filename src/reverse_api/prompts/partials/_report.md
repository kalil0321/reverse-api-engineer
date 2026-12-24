

**Run report:** a program reads the outcome of this run. Once the client is checked, write `{report_path}`, a single JSON object with these keys:
- `endpoints`: list of `{{"method", "url", "body", "purpose"}}`, the ones the client calls, each as an example request that worked: its full URL with its query, and its body as text or null
- `outcome`: "ok"; "partial" when the client misses some of what was asked; "empty" when the site has it but lists nothing now; "not_found" when the site does not have what was asked; "blocked" when it kept you out
- `reason`: one short sentence when `outcome` is not "ok", else null
- `platform`: `{{"vendor", "tenant", "url"}}`: the product behind the site when you recognize it ("rexx systems", "Greenhouse", "Shopify"), this site's id on it, and the address of its board or store there; null when you recognize none
- `auth`: "none", or what the client needs, in a few words
- `access`: `{{"needs", "note"}}`: the least that worked in a request you made: "http" (plain requests), "browser_tls" (a client that imitates a browser's TLS), "session" (a cookie or token; say in `note` where it comes from) or "browser" (a real one)

These are for a client that returns a list of things. For any other task (one record, a form, a login, an action), set them all to null:
- `pagination`: `{{"type", "param", "page_size"}}` with type "page", "offset", "cursor" or "none"; null when it does not apply
- `items`: `{{"count", "limited", "site_total", "total_source", "complete"}}`: how many items your last run of the client returned; whether that run was meant to return only some of them; the total the site itself announces and where it does (an API field, a text on the page), both null when it announces none, never your own count; and whether the client can return all of them
- `item`: `{{"id_field", "url_template"}}`: the field that identifies an item from one run to the next, and the address of its public page with `{{field}}` where a value goes
- `detail`: `{{"source", "request"}}`: where an item's full content comes from, "list", "endpoint" or "page", and one example request for it; null when items have no more to them
- `fields`: for each field of an item, `{{"filled", "note"}}`: how many items have a value for it, counted by code on that run, and a note when its values need one, else null
- `sample`: the first 3 items exactly as the client returned them, written by code, never retyped or cleaned up

And for every task:
- `other_sources`: list of `{{"type", "url"}}`: other places on the site with the same data that you came across, such as a sitemap, JSON-LD, RSS or JSON embedded in a page
- `robots`: `{{"crawl_delay", "disallowed", "terms_url"}}`: read the site's robots.txt once; its delay in seconds or null, which of the client's paths it disallows, and the site's terms if you saw a link to them
- `notes`: list of short sentences on limits and caveats

Take the numbers from that run, never from memory; use null for what you do not know. No credential, cookie or token goes in it.