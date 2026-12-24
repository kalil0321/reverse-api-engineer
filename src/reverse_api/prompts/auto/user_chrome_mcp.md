<mission>
{prompt}
</mission>
{start_url_block}
<output_directory>
{scripts_dir}
</output_directory>

{browser_kind}

{include:_method}

## The browser

- Start with `new_page` (url: "...") to open your own tab, and pass the `pageId` it returns to every later call. Do not navigate or close tabs the user already had open. Move on with `navigate_page`, and close your tab with `close_page` when you are done
- `take_snapshot` gives the page as text, with the uids that `click` and `fill` take. Prefer it to screenshots, which must stay under 1MB
- `list_network_requests` shows the traffic of the page, XHR and fetch first of all; `get_network_request` gives the headers and bodies of one. Do this before you leave the page. There is no HAR file: what you do not read is lost
- `evaluate_script` runs JavaScript in the page, which can also replay one of its requests

{no_connection} A "Navigation timeout" is different: the browser is connected and the page was only slow to finish loading. Open it again once with `new_page`, which usually works, and carry on. Do not retry in a loop.
