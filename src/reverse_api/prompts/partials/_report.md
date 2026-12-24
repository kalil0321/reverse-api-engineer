

**Run report:** a program reads the outcome of this run. Once the client is checked, write `{report_path}`, a single JSON object with these keys:
- `endpoints`: list of `{{"method", "url", "purpose"}}`, the ones the client calls, with their full URL
- `platform`: the product behind the site when you recognize it ("rexx systems", "Greenhouse", "Shopify"), else null
- `auth`: "none", or what the client needs, in a few words
- `pagination`: `{{"type", "param", "page_size"}}` with type "page", "offset", "cursor" or "none"; null when it does not apply
- `items`: `{{"count", "site_total", "complete"}}`: how many items your last run of the client returned, the total the site announces (null when it announces none), and whether the client returns all of them
- `fields`: for each field of an item, `{{"filled", "note"}}`: how many items have a value for it, counted by code on that run, and a note when its values need one, else null
- `sample`: the first 3 items exactly as the client returned them, written by code, never retyped or cleaned up
- `notes`: list of short sentences on limits and caveats

Take the numbers from that run, never from memory; use null for what you do not know. No credential, cookie or token goes in it.