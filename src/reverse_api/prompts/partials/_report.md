

**Run report:** a program reads the outcome of this run. Once the client is checked, or when you stop without one, write `{report_path}`, a single JSON object with these keys:
- `endpoints`: list of `{{"method", "url", "body", "purpose"}}`, the ones the client calls, each as an example request that worked: its full URL with its query, and its body as text or null
- `outcome`: "ok"; "partial" when the client misses some of what was asked; "empty" when the site has it but lists nothing now; "not_found" when the site does not have what was asked; "blocked" when it kept you out
- `reason`: one short sentence when `outcome` is not "ok", else null
- `blocked_by`: null unless `outcome` is "blocked", else what kept you out: "dns" (its name does not resolve), "timeout" (no answer), "refused" (a 403 or a page that denies access), "challenge" (a check meant for a person), "login" or "other"
- `platform`: `{{"vendor", "tenant", "url"}}`: the product behind the site when you recognize it ("rexx systems", "Greenhouse", "Shopify"), from the hosts, scripts and requests you saw; this site's id on it, as it stands in those addresses or requests, never the company's name, null when you saw none; and the address of its board or store there. Null when you recognize no product
- `auth`: "none", or what the client needs, in a few words
- `access`: `{{"needs", "note"}}`: the least that worked in a request you made: "http" (plain requests), "browser_tls" (a client that imitates a browser's TLS), "session" (a cookie or token; say in `note` where it comes from) or "browser" (a real one)

These are for a client that returns a list of things. For any other task (one record, a form, a login, an action), set them all to null:
- `pagination`: `{{"type", "param", "page_size"}}` with type "page", "offset", "cursor" or "none"; null when it does not apply
- `items`: `{{"count", "repeated", "limited", "site_total", "total_source", "complete", "check"}}`: how many different items your last run of the client returned; how many more the site gave a second time, which the client left out; whether that run returned only some of them because the task or your check asked for no more, which is not the same as a client that cannot get the rest; the total the site itself announces and where it does (an API field, a text on the page), both null when it announces none, never your own count; whether the client can return all of them; and `check`, below
- `items.check`: `{{"method", "source", "count"}}`, what shows that nothing is missing. When the site announces a total for the whole list, that total is enough and `check` can be null. A number in a page's JSON-LD (`numberOfItems`) often counts that page only: give a `check` too. When it announces none and you have none of these, `complete` is null:
  - "past_the_end": paging works, since an earlier page gave you new items, and you asked for the page after the last one; `source` is that request, `count` the items it gave. The same items again show nothing: the site may ignore that parameter
  - "end_marker": the last response says itself that there is no more; `source` is the field and its value, such as "hasNextPage: false", `count` is null
  - "page_end": the list is on one page; `source` is the text that follows the last item on the rendered page, copied as it stands, up to 200 characters, `count` is null. Not when that text holds page numbers, arrows or a button for more: then there is paging
  - "second_source": somewhere else on the site lists the same items, such as its sitemap or a feed of all of them, or the same request with a page size larger than the number of items, once you saw that this parameter changes the result; `source` is where, `count` how many it lists
- `item`: `{{"id_field", "url_template"}}`: the field that identifies an item from one run to the next, and the address of its public page with `{{field}}` where a value goes; `url_template` is null when that address only comes from the list, or when you did not open one built this way
- `detail`: `{{"source", "request"}}`: where an item's full content comes from, "list", "endpoint" or "page", and one example request for it; null when items have no more to them
- `fields`: for each field of an item, `{{"filled", "wrong", "note"}}`: how many items have a value for it, counted by code on that run; how many of these values hold something else or more than the name says, such as a sentence in a town; and a note when its values need one, else null
- `sample`: the first 3 items exactly as the client returned them, written by code, never retyped or cleaned up, and never left empty when it returned some

And for every task:
- `other_sources`: list of `{{"type", "url"}}`: other places on the site with the same data that you came across, such as a sitemap, JSON-LD, RSS or JSON embedded in a page
- `robots`: `{{"status", "crawl_delay", "disallowed", "blocked_agents", "terms_url"}}`: request the site's robots.txt once; `status` is "read", "none" when it has none, "unreadable" when it did not come, or null when you did not ask; its delay in seconds or null; the list of the client's paths it disallows for everyone; the list of HTTP clients and bots it names to keep out, such as "python-requests"; and the site's terms if you saw a link to them
- `notes`: list of short sentences on limits and caveats

Take the numbers from that run, never from memory, and write them as numbers, without quotes; use null for what you do not know. No credential, cookie or token goes in it.