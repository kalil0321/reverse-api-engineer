## Method

The goal is a client that gets the right result with the simplest requests the site accepts. Look for its source in this order, and stop at the first that has everything the mission asks for:

1. **The page itself, by a plain request.** Fetch the address and read what came: data in the HTML, JSON embedded in it (`__NEXT_DATA__`, `__NUXT__`, `application/json` or `application/ld+json` scripts, a `window.… =` state)
2. **What the site publishes for programs:** a feed, a sitemap, an API its pages or robots.txt name
3. **The product behind it.** When the hosts, scripts or markup show a known one (a shop, a job board, a CMS, a search service), try that product's public API with this site's id
4. **The requests its pages make,** seen in the browser: load the page, do what a visitor would do (search, filter, next page, open an item), and read which requests carry the data. Replay one that only reads outside the browser before you build on it
5. **The site's JavaScript,** when a request carries a value you cannot explain (a signature, a hash, a token): find where it is computed or read, and have the client do the same each time it runs

Go straight to the browser when the mission needs the user's session, a login, a form or any action on the page. When the first request comes back without the data, still look through 2 and 3 with what it showed before you open the browser; when it is refused, see "When the site refuses you" below.

**A request that changes something** (a message, an order, a booking, an account) happens as many times as the mission says, no more. Do not replay one to understand it or to test the client: read it from the browser's traffic, or stop before the last step, and say in the README what was not run. This comes before the testing steps below: for such a client, test only the requests that read.

**Before you settle on a source,** check it against the page a visitor sees: the same items, the same number, the fields the mission names. Compare the values too, for two or three items taken from the start, the middle and the end: a site may send altered prices to a client it does not trust, and only the page in the browser shows it. A smaller or older copy (a feed of the latest ones, a homepage extract, a suggestion endpoint with a cap, a search index that leaves some items out) is not the source.

**For a list, find its end,** unless the mission asks for only a part of it:
- Read the rendered page as text from the last item down: page numbers, arrows, "more", a total. Do not search only for words or class names you guess
- Ask for a second page and compare the items, not only the status: a site may ignore an unknown parameter, repeat the last page, or cap the page size without saying so
- Read every page until one brings nothing new, count distinct ids, and compare with the total when the site gives one. A page that repeats is where to stop reading, not proof that you have everything

**For a client that watches for a change,** try it on two saved copies of what it reads before you call it done: one where only the rest changed (other items, prices, adverts, dates), which it must ignore, and one where what it watches changed, which it must report.

**When something fails,** find out why before you try again: read the body of the refusal, compare your request with the browser's header by header. After three different attempts at the same obstacle, take the next source, or say what blocks and stop.

**When the site refuses you** (a 403, "Access Denied", "Just a moment", or a connection that opens and then stays silent), go up one step at a time, and call the site blocked only after both:
1. The same request from a client that imitates a browser's TLS and headers. Whatever the client's language, `httpcloak` in Python tells quickly: `httpcloak.Session(preset="chrome-latest").get(url)`, through `uv run --with httpcloak python` when it is not installed. What works here needs no browser
2. The browser, if you have not tried it: open the page and wait ten seconds before you judge it, since some checks end by themselves

A 429 means too fast: wait as long as it says, then go slower. A box to tick or a puzzle is there for a person: never click or solve one, and report it. A login the user did not give you stops you too. A refused page is no reason to guess another address: follow the links the site gives.

**When a host does not answer at all,** find out in a minute: give every request a time limit (`curl -m 15`), check that its name resolves and that another site answers, try once more with `httpcloak` or the browser, then report it. Do not try its other addresses one by one.

**When the site does not have what was asked,** say so. Never fill the gap with something close, and never submit, buy or change anything the mission does not ask for.
