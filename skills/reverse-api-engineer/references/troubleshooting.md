# Troubleshooting

Failed runs return `status: "error"` with an `error` message and an `error_kind`:

| `error_kind` | Usual cause | What to do |
|---|---|---|
| `misuse` | Missing `-p` in scripted mode, bad flag, invalid URL, `engineer` on a run without a HAR | Fix the command; `--dry-run` shows which check fails |
| `config_invalid` | Bad value in `~/.reverse-api/config.json`, unknown SDK or provider | Run `agent --dry-run`, fix the named key |
| `permission_denied` | The OS or host refused a file or process ("permission denied") | Check write access to `~/.reverse-api` and the working directory |
| `network` | Site or model API unreachable, a request timed out, proxy issues | Retry once; if it persists, check connectivity before rerunning |
| `engine_failure` | The browser tooling or model session failed mid-run | Rerun with `RAE_DEBUG=1` to get a traceback on stderr |
| `interrupted` | The run was cancelled (Ctrl+C or SIGINT) | Rerun in the background (SKILL.md step 4) if a foreground command was cut off |
| `unknown` | Anything else, including rejected model credentials | Read the `error` text; for auth errors check the SDK auth in [setup](setup.md). Do not retry blindly |

Other cases:

- **`config_invalid` with "Chrome remote debugging is not enabled" or "Chrome is not running"**: the `chrome-mcp` provider could not reach the user's Chrome. Ask them to open Chrome 146+ and enable auto-connect at `chrome://inspect/#remote-debugging`, or add `--headless` when the site does not need their login.
- **A headed `chrome-mcp` run ends within a minute without a client, and `rae-run.log` shows `new_page` timing out**: Chrome's connection prompt went unanswered. Ask the user to watch Chrome and accept the prompt, then run again. For public data, `--headless` avoids the prompt. Older rae versions report such a run as `status: ok` with a `script_path` that does not exist, so check that the file exists.
- **`engineer` exits `2` with "captured with chrome-mcp"**: that run has no HAR. Run `agent` again with a more specific goal instead.
- **The run stalls right after the agent closes the browser**, and `<runs>/har/<run_id>/` only holds `recording.har.tmp`: the `auto` provider ran a `rae-playwright-mcp` older than 0.0.9, which hangs on Node 26. Run `npx -y rae-playwright-mcp@latest --version` to fetch the fixed release (it prints `Version 0.0.9` or later), then rerun.
- **No browser on the machine**: add `--headless`.
- **`node` or `npx` not found**: agent mode needs Node.js 20.19+; install it only with the user's approval.
- **The client runs but returns empty or wrong data**: the capture probably missed the request. Rerun `agent` with a goal that exercises it (for example "scroll to load page 2"), or, when the run has a HAR, check `har_path` for the endpoint before re-engineering.
- **Auth works once, then fails**: captured cookies or tokens expired. Make the client take fresh credentials instead of embedding them.
- **`run` picks the wrong file or asks which script to run**: pass `--file` explicitly; `run <run_id> --ls` lists the files.

- **Target returns HTTP 200 "maintenance" page or 403 from this host IP, and the capture agent starts testing public free-proxy lists**: stop that approach — it loops on proxy timeouts and ends in `ReadTimeout`/`engine_failure` with no HAR/client. Probe the user-configured proxy transport once (token from env, reported redacted); if it returns the real page, relaunch with the transport paragraph in the goal (SKILL.md steps 3–4: pre-configure via `agent_browser_notes`/`RAE_AGENT_BROWSER_NOTES`, reuse proxy cookie headers, browser leg via the proxy host, free proxies and direct fetches banned).
- **Configured proxy works in your probe but the generated client ignores it** (direct requests, hardcoded token, or a free-proxy URL): do not ship it. Fix with `engineer <run_id>` stating the transport rules (HAR runs), or one fresh configured-transport run; then re-verify (token read at runtime and never printed; live sample returns real data).
- **Required cookie missing on a listing, or header-driven pagination stalls**: retry the visit until the cookie is present, send cookies on API calls, and carry any pagination-context/cursor header between pages; parse embedded page JSON (e.g. `window.__myx`) when no JSON API call is captured. Cap variant tests and document the limitation rather than stalling (see the write-first rule in SKILL.md step 4).
- **Capture run dies `ReadTimeout`/`engine_failure` ("Agent analysis produced no result") after long probe calls, with empty HAR/scripts dirs**: the sub-agent explores first and generates last, so the timeout loses all output. Salvage the run's messages/artifacts, compare variants offline, then ONE narrower write-first, request-capped rerun with `RAE_DEBUG=1` and verified shapes injected; on a second `engine_failure`, the driving agent builds directly from the salvaged shapes instead of a third blind retry. Trust the NDJSON `result` line plus files on disk over `show`'s `status: ok`.

Do not retry an unchanged command that already failed twice. Report the `error` text to the user instead.
