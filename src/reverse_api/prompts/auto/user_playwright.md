<mission>
{prompt}
</mission>
{start_url_block}
<output_directory>
{scripts_dir}
</output_directory>

{include:_method}

## The browser

- `browser_navigate` opens an address. `browser_snapshot` gives the page as text, with the references that `browser_click` and `browser_type` take. Prefer it to `browser_take_screenshot`, which must stay under 1MB
- `browser_network_requests` lists the requests made so far: look for the ones that carry the data, and for auth patterns (cookies, tokens, headers)
- `browser_evaluate` runs JavaScript in the page, which can also scroll it or replay one of its requests
- Reverse API Engineer records every request and response the browser makes to `{har_path}`. The file is written when the browser closes, so if you used the browser, call `browser_close` once you have browsed what the mission needs. The recording is kept for the user whether or not you read it. When you need full headers or response bodies, read `{har_path}` after closing the browser. The recording is not part of your summary unless reading it failed
