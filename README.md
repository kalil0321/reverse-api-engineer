<div align="center">
  <img src="https://raw.githubusercontent.com/kalil0321/reverse-api-engineer/main/assets/reverse-api-banner.png" alt="Reverse API Engineer Banner">
  <br><br>
  <a href="https://pypi.org/project/reverse-api-engineer/"><img src="https://img.shields.io/pypi/v/reverse-api-engineer?style=flat&color=e50d75&labelColor=1f1f1f" alt="PyPI"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11+-e50d75?style=flat&labelColor=1f1f1f" alt="Python"></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/license-MIT-e50d75?style=flat&labelColor=1f1f1f" alt="License"></a>
  <br>

[![Greptile: The War on Bugs](https://www.greptile.com/badge.svg)](https://www.greptile.com/?utm_source=oss_badge&utm_medium=readme&utm_campaign=greptile_for_open_source)

</div>

# Reverse API Engineer

> **Turn websites into APIs.** Browse (or let an agent browse), and get a clean, typed client for the endpoints the site actually uses.

<p align="center">
  <img src="https://raw.githubusercontent.com/kalil0321/reverse-api-engineer/main/assets/rae-agent-steam.gif" alt="Agent mode turning Steam's charts page into an API client">
  <br>
  <em>Agent mode</em>
</p>

---

## How it works

1. You give it a website and a goal ("fetch all Apple jobs").
2. A browser visits the site, either driven by you or by an AI agent.
3. Network traffic is captured to a HAR file.
4. Your configured model reads the traffic and writes a working API client in Python, JavaScript, TypeScript, Go, Java, C#, PHP, Ruby, C, or PowerShell.

No more manually opening DevTools, copying cURL commands, and gluing together a client.

## RAE Desktop preview

Watch RAE Desktop turn an Airbnb search into a Python client that returns 18 New York City stays with prices and ratings.

[![RAE Desktop recording an Airbnb search and running the generated Python client](assets/rae-desktop-demo.gif)](https://reverseapi.dev/demo/desktop-dark.mp4)

[Watch the full-resolution demo (46 seconds, 4.8 MB)](https://reverseapi.dev/demo/desktop-dark.mp4)

## Install

```bash
uv tool install reverse-api-engineer   # or: pip install reverse-api-engineer
```

The secured cryptography dependency no longer supports Intel macOS or 32-bit Windows. Use Linux (including on Intel hardware), Apple Silicon macOS, or 64-bit Windows. Installing on the retired platforms may attempt an unsupported source build requiring Rust and OpenSSL development tools; this is not a supported installation path. Do not downgrade cryptography to restore old wheels. See the [upstream platform changes](https://cryptography.io/en/latest/changelog/#v49-0-0).

Agent mode (the default) captures through Node.js browser tooling: browser MCP
servers (Playwright or Chrome DevTools), which rae installs once per pinned version
under `~/.reverse-api/node`, or the Vercel `agent-browser` CLI. It needs no extra
Python packages. **Manual mode** opens the Google Chrome you have installed. On a machine
without it, the optional `[manual]` extra brings Playwright's browser:

```bash
uv tool install "reverse-api-engineer[manual]"   # or: pip install "reverse-api-engineer[manual]"
playwright install chromium
```

### Use it from your coding agent

Install the skill so Claude Code, Codex, Cursor, OpenCode and other agents know how to drive the CLI:

```bash
npx skills add kalil0321/reverse-api-engineer
```

Then ask your agent for what you need, for example "get me a typed client for the job search on this careers page". The skill lives in [`skills/reverse-api-engineer`](skills/reverse-api-engineer/SKILL.md).

## Quick start

```bash
reverse-api-engineer
> fetch all apple jobs from their careers page

# Browser opens. Navigate, interact, close when done.
# → ./scripts/apple_jobs_api/  (api_client.py, README.md, example_usage.py)
```

Cycle modes with **Shift+Tab**:

| Mode | What it does |
|------|--------------|
| `manual` | You drive the browser; AI generates the client from captured traffic. |
| `agent` | An AI agent drives capture autonomously (Playwright or Chrome MCP, or Vercel agent-browser CLI). |
| `engineer` | Re-run generation on a previous capture (`engineer <run_id>`). In the session it works on your latest run with a HAR, named above the input; `/engineer` picks another. Needs a HAR, so it works on `auto`, `agent-browser` and manual runs, not chrome-mcp runs. |

Manual mode records every tab and popup of its window, in the browser you choose the first time (`manual_browser` in the config, or `/settings`):
- **rae**: a separate Chrome with a profile of its own, in `~/.reverse-api/chrome`. Sites you sign in to stay signed in for the next capture.
- **mine**: a new window of your own Chrome, already signed in. rae attaches to that window's tabs and to the popups they open, not to your other windows. Turn on remote debugging once at `chrome://inspect/#remote-debugging`, and click Allow when Chrome asks. A tab opened there by a link can load before rae follows it: rae then says so, and reloading it records all of it.

The recording holds the cookies and tokens of the sites you visit in that window.

Agent mode providers:
- **chrome-mcp** (default for new configs; an existing `config.json` keeps its provider): drives your real Chrome so you keep existing sessions/cookies. Needs Node.js 20.19+; headed runs also need Chrome 146+ open with auto-connect enabled at `chrome://inspect/#remote-debugging`, and someone at the machine to accept Chrome's connection prompt when the run starts. For headed runs, rae checks before launching that Chrome's remote debugging port is reachable (not the Chrome or Node version) and stops with setup steps if it isn't; `agent --dry-run` shows the same check. Headless runs skip it. `--headless` starts a separate headless Chrome without your sessions. For a Chrome on another machine or in a container, set `chrome_browser_url` (or `RAE_CHROME_BROWSER_URL`, or `/settings`) to its DevTools address, e.g. `http://172.17.0.1:9222`; rae attaches there instead of auto-connecting. No HAR file is saved, so `engineer <run_id>` cannot regenerate these runs; run `agent` again instead.
- **auto**: Playwright MCP, records a HAR and needs no Chrome setup.
- **agent-browser**: [Vercel agent-browser](https://github.com/vercel-labs/agent-browser) **CLI** (not a Reverse API Engineer browser MCP server). At session start RAE uses whatever `agent-browser` is already on `PATH`, otherwise runs **`npm install -g <pin>`** (same pin as config / `RAE_AGENT_BROWSER_PACKAGE`), prints a yellow notice, validates with **`--help`**, and only then falls back to **`npx -y <pin>`** if npm cannot install. Prompts embed the resolved shell prefix alongside **`skills get core --full`**, **`skills list`**, HAR phases, cloud notes from `agent_browser_notes`. Tune with `agent_browser_npx_package` (optional), env `RAE_AGENT_BROWSER_*`. First Chromium fetch: **`agent-browser install`** (add `--with-deps` on trimmed Linux).


Optional sanity checks:

```bash
agent-browser doctor --offline --quick || true
agent-browser skills list >/dev/null
```

## Configuration

Settings live in `~/.reverse-api/config.json` and can be edited via `/settings` in the CLI:

```json
{
  "agent_provider": "chrome-mcp",
  "agent_browser_npx_package": "agent-browser@0.45.1",
  "agent_browser_notes": "",
  "antigravity_model": "gemini-4-hydrogen",
  "antigravity_thinking_level": null,
  "claude_code_model": "claude-sonnet-5-6",
  "claude_setting_sources": [],
  "manual_browser": null,
  "ollama_auto_start": true,
  "ollama_base_url": "http://127.0.0.1:11434",
  "opencode_auto_start": true,
  "opencode_base_url": "http://127.0.0.1:4096",
  "opencode_model": "big-pickle",
  "agy_model": null,
  "hermes_max_turns": null,
  "hermes_model": null,
  "hermes_provider": null,
  "opencode_npx_package": "@opencode/cli@2.6.6",
  "opencode_provider": "opencode",
  "opencode_silence_limit": null,
  "copilot_model": "gpt-5",
  "copilot_silence_limit": null,
  "codex_model": null,
  "codex_effort": null,
  "codex_home": null,
  "cursor_model": "composer-2.5",
  "output_dir": null,
  "output_language": "python",
  "real_time_sync": true,
  "generate_cli": false,
  "generate_mcp": false,
  "hide_credentials": true,
  "sandbox": false,
  "sdk": "claude"
}
```

A run checks the settings it uses before it starts a browser or a model. It refuses one it cannot use, such as an unknown language or an address that is not one, and says what it expects; `agent --dry-run` says it too.

- **Models**: Sonnet 5.6 (the default), Sonnet 5.5, Opus 5.6 (most capable), Opus 5.5, Opus 4.6 and Haiku 5.5 (fastest). Sonnet 4.6 and Haiku 4.5 are still accepted in config and by `--model`. For OpenCode see [models.dev](https://models.dev).
- **SDK**: `claude` (default), `opencode`, `codex` (OpenAI Codex), `cursor`, `copilot` (GitHub Copilot), `hermes`, `agy` (the Antigravity CLI, on your agy sign-in), or `antigravity` (the Antigravity SDK, with a Gemini API key).
- **Copilot**: a session runs as long as Copilot keeps sending events. `copilot_silence_limit` (seconds, or `RAE_COPILOT_SILENCE_LIMIT`) sets how long it may send nothing before the session stops; `null` keeps 600 seconds.
- **Hermes**: engineers a saved capture through the [`hermes` CLI](https://hermes-agent.nousresearch.com/docs) instead of an SDK. It needs Hermes Agent v2026.9.21 or later from the official installer (the PyPI package is older): `curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash` on macOS, Linux and WSL2, `iex (irm https://hermes-agent.nousresearch.com/install.ps1)` in PowerShell on Windows. It needs no API key in rae: the model, the provider and the authentication are your own Hermes configuration. `hermes_model` and `hermes_provider` override which model that configuration runs; leaving them `null` uses whatever Hermes already selects. `hermes_max_turns` overrides the turn cap from your Hermes config. Runs start with `--ignore-rules`, so an `AGENTS.md` or `CLAUDE.md` in the workspace cannot steer the run. Cost is estimated from the token counts the CLI reports, and stays at 0 for a model with no known price. It covers `engineer` only: while `sdk` is `hermes` the `agent` command stops before opening a browser, so capture with `claude`, `opencode`, `copilot` or `cursor`, then switch `sdk` back to `hermes` to engineer that run. `agent --dry-run` reports the same thing.
- **agy (Antigravity CLI)**: runs through Google's `agy` CLI, on your own agy sign-in (`agy login`): rae needs no API key, and the run counts against your Antigravity plan, so its cost shows as 0. `agy_model` picks another model your account offers (`agy models`); `null` keeps its default. Like the other backends, the run approves agy's tools on its own. It covers `agent` runs too: agy takes MCP servers only from its own configuration, so the run adds rae's browser server there as `rae-browser-<pid>-<run id>` and removes it after, with the tool list agy keeps for it, and a server left by a run that crashed is removed by the next. While the run lasts, your other agy sessions see that server too.
- **Antigravity with a Gemini API key**: the Antigravity SDK, for engineer and agent runs. Install with `uv tool install "reverse-api-engineer[antigravity]"` (or `pip install "reverse-api-engineer[antigravity]"`), set `GEMINI_API_KEY`, and set `"sdk": "antigravity"` (or pick it in `/settings`). Defaults to `gemini-4-hydrogen`; override with `antigravity_model` or `--model`, and optionally set `antigravity_thinking_level` (`"minimal"`, `"low"`, `"medium"`, `"high"`, or `"xhigh"`).
- **Claude settings isolation**: Claude sessions don't load your Claude Code settings files, `CLAUDE.md`, hooks, plugins, permission rules or MCP servers, so your personal setup doesn't steer the agent. Organization-managed policy still applies, and Claude Code still reads its own state such as `~/.claude.json` and auto memory. If `~/.claude/settings.json` provides your authentication (`apiKeyHelper`, or Bedrock, Vertex or proxy variables under `env`), set `claude_setting_sources` to the layers to load, e.g. `["user"]` or `["user", "project", "local"]`. Each layer you list is loaded in full, including its hooks, plugins, permission rules and MCP servers.
- **Claude auto-compaction** is enabled for isolated sessions even if you turned it off in `~/.claude.json`. RAE leaves that file unchanged and skips the override when you opt into settings with `claude_setting_sources`. To disable auto-compaction for a run, set `DISABLE_AUTO_COMPACT=1` in the environment.
- **OpenCode setup**: with `sdk: "opencode"`, RAE needs OpenCode 2 (tested with 2.6.6). It reuses an existing server or downloads/starts `@opencode/cli@2.6.6` (a pinned release) through `npx`; a global OpenCode installation is not required. An OpenCode 1 server is refused with what to do. Fresh configurations default to the free `opencode/big-pickle` model. `/settings` shows a loading list, then offers a searchable **opencode provider / model** list populated from the server's connected, tool-capable catalog and marks free OpenCode options. Before creating a session, RAE validates the saved pair again and suggests currently available free models when configuration is invalid. Older OpenCode 2 releases are reused with a version warning. Node.js 20+ is required for automatic startup. For a server you start yourself, set `OPENCODE_PASSWORD` to its password (user `opencode`). Override startup with `OPENCODE_BASE_URL`, `RAE_OPENCODE_PACKAGE`, or `RAE_OPENCODE_AUTO_START=0`. `opencode_silence_limit` (seconds, or `RAE_OPENCODE_SILENCE_LIMIT`) sets how long OpenCode may send nothing before the turn stops; `null` keeps 600 seconds.
- **Codex setup**: install with `uv tool install "reverse-api-engineer[codex]"` (it brings its own Codex runtime) and sign in once with `codex login` or the Codex app. RAE runs Codex in its own home, `~/.reverse-api/codex`, whose `auth.json` links to your Codex sign-in, so your Codex `config.toml`, MCP servers, hooks, skills and `AGENTS.md`, and the apps connected to your ChatGPT account, don't steer the agent and RAE's runs stay out of your Codex history. Set `codex_home` (for example `"~/.codex"`) to run in a Codex home as it is, with all of its setup; that is also how to share a sign-in kept in the system keyring, or on Windows without permission to create symbolic links. `codex_model: null` uses your account's default model; `/settings` lists the models your account offers. `codex_effort: null` uses the model's default reasoning effort; `/effort` lists the levels the model offers. Like the other backends, the agent runs without Codex's sandbox or approval prompts.
- **Ollama through OpenCode**: choose provider `ollama` in `/settings`; RAE starts an installed Ollama daemon if needed, lists only installed models with tool calling and 64k+ context, and supplies OpenCode's provider config inline. Models are never downloaded silently. Override with `RAE_OLLAMA_BASE_URL` or `RAE_OLLAMA_AUTO_START=0`.
- **Output language**: `python`, `javascript`, `typescript`, `go`, `java`, `csharp`, `php`, `ruby`, `c`, or `powershell`. C needs a POSIX toolchain (`cc`, libcurl headers) — macOS/Linux, or WSL/MSYS2 on Windows. PowerShell needs `pwsh` 7+ (PowerShell Core, not Windows PowerShell 5.1). Its runner executes the generated `Example.ps1` beside `api_client.psm1`; argument overrides are not supported. Edit the example or import the module to call its exported functions with your own arguments.
- **A CLI and an MCP server**: with `generate_cli` and `generate_mcp` (or `/settings`), a Python, JavaScript or TypeScript run also writes `cli.<ext>`, one subcommand per operation with JSON output, and `mcp_server.<ext>`, one tool per operation over stdio with the official MCP SDK, both on top of the client and its `.env`, and tests them. The server only reads unless you set its `<PREFIX>_MCP_ALLOW_WRITES=1`, and the README it writes shows how to register it (`claude mcp add ...`). Run the CLI with `rae run <run_id> --file cli.py -- <subcommand>`. The settings apply to new runs; a resumed conversation keeps the brief it started with.

### Hidden credentials

rae recognizes a site's credentials (cookies, tokens, keys and passwords) by their name, their place or their form, and hides those it recognizes from the model. In what the browser and the recording show, it puts a stand-in such as `hidden_session_3fa2b7c901` in their place. The model writes the stand-in in the client's `.env`, and rae puts the real value there, on your machine.

It is on by default, with Playwright MCP, with your own Chrome (`chrome-mcp`), and in engineer mode. `--show-credentials`, or `"hide_credentials": false`, turns it off, for a site whose sign-in the model has to study with the real values. The flag holds for its command; in the session it opens, until you change the setting in `/settings`.

It is no guarantee. These reach the model as they are:

- **Your prompt and the start address**: put no password in them, nor an address that signs you in.
- **The rest of the page**: names, messages, orders; and screenshots.
- **The earlier turns of a reopened conversation** that began before this feature or with `--show-credentials`. rae says so when it reopens one; a new run starts without them.
- **What the agent's own commands print**, with the `agy`, `antigravity` and `hermes` SDKs, with an OpenCode server that you started yourself, with `codex`, `copilot` and `cursor` on Windows, and with `cursor` when the output folder is under `/tmp`: rae says so when the run starts. Elsewhere it is masked, except what a tool other than the shell says when it fails.
- **Some new values that a command prints**: one with nothing around it that says what it is, and a password that reads like ordinary words. A password saved in the client's `.env` is hidden wherever it is printed, unless it is one plain word, such as `sunshine`, or shorter than six characters. One saved under a name that does not say so, such as `SITE_LOGIN`, is not hidden everywhere.
- **Everything**, with `agent-browser` or an OpenCode server on another machine: rae says so when the run starts.

The HAR and the client's `.env` on your disk hold the real values. `reverse-api-engineer purge` removes what rae recorded of a run, with these copies of its conversation:

- **rae's own**: the message log of the run.
- **`claude`**: its session, in `~/.claude/projects` or under `CLAUDE_CONFIG_DIR`.
- **`codex`**: its session, in rae's Codex home (`~/.reverse-api/codex`). One in a `codex_home` you set stays.
- **`antigravity`**: its session, in `~/.reverse-api/antigravity_sessions`.

What `opencode`, `copilot`, `cursor`, `hermes` and `agy` keep themselves stays, and so does what the model's provider keeps on its side.

For a recording that must not leave your machine, see [isolated runs](#isolated-runs).

### Isolated runs

For sites with accounts or personal data, `"isolated": true` in the settings (or `RAE_ISOLATED=1`, or `--isolated`) makes `engineer` work on this machine alone:

```json
{
  "isolated": true,
  "isolated_model": "qwen3-coder:30b",
  "allowed_origins": ["https://app.example.com", "https://api.example.com"]
}
```

Here is what an isolated `engineer RUN_ID` does:
- It reads the run's HAR itself and reduces it to its structure: methods, routes, header, cookie and field names, and value types. Credentials, cookies, tokens and personal values are replaced before anything else sees them. A credential seen anywhere in the capture is also kept out of every name.
- It sends that structure to `isolated_model` on your local Ollama in one request. There is no agent, no tool and no fallback to a hosted model. Ollama's cloud models are refused, and so is an `ollama_base_url` on another machine.
- It writes the client, a `README.md`, a `.env.example` and the dependency file to an `isolated` folder in the run's scripts folder, only once the secret scan passes. Each run replaces that folder as a whole, and a client written earlier without isolation is left alone. Nothing is run, nothing is copied to `./scripts`, and the run's history is left as it is.
- It keeps only the requests to `allowed_origins`, and lists the other sites it left out, so you can allow the ones the client needs. With no list, every site of the capture is kept, its values replaced.

Isolation also changes what else rae will do:
- `engineer --isolated RUN_ID --dry-run` checks the run, the policy and the model without starting anything.
- Agent and manual capture, resuming a run, the interactive session and `rae run` are refused under isolation for now, before anything starts.
- A settings file that cannot be read refuses every run, since rae cannot tell whether it asked for isolation.

The reduction keeps names that read as structure, so a username written in lowercase in a URL path, or a person's name used as a JSON key, can still reach the model. The model runs locally, and you review the client before you run it.

## CLI

`reverse-api-engineer` opens a full-screen session; `agent` and `engineer` open it too when run in a terminal, and stay plain with `--json` or `--no-interactive`. Type `/` for the commands:
- `/model`, `/effort`, `/mode`: switch the model, how hard it thinks, and the mode (also Shift+Tab, ctrl+e).
- `/engineer [run_id]`: the run engineer mode works on, by default the latest with a HAR.
- `/settings`: SDK, agent provider, models, output and sync, changed in place in the session.
- `/history`: past runs with their details, to resume or re-engineer.
- `/resume [run_id]`: show a past run's conversation as it was and continue it where it stopped, on any SDK. Works for agent and engineer runs from this version on, which save their SDK session.
- `/output` (ctrl+o): everything from the session, unfolded. `/open`: the latest client.
- `/help` (or `/commands`): what rae does, its modes, commands and keys.
- `/new`, `/clear`, `/exit` (or `/quit`).

Scriptable subcommands (pipe to `jq`):

```bash
reverse-api-engineer agent --prompt "capture the public jobs api" \
  --url https://example.com/jobs --json | jq

reverse-api-engineer list --json
reverse-api-engineer show <run_id> --json
reverse-api-engineer run <run_id> --file api_client.py \
  --no-interactive --auto-install -- --org acme
```

Many sites at once, each in its own process and with its own browser:

```bash
reverse-api-engineer batch sites.txt -p "list every open job of {url}: title, town, link" \
  --parallel 4 --max-cost 0.50 --max-total-cost 10 > results.ndjson
```

`sites.txt` holds a URL a line, or a JSON object with `url`, its own `prompt` if needed, and anything else you want back as `input` in its result. Each finished run is one NDJSON line: the fields below plus `outcome` (`ok`, `partial`, `unverified` when nothing shows the list to be complete, `empty`, `not_found`, `blocked`, `unreachable` when it did not answer or is down, `budget`, `error`), `reason`, `cost_usd`, `duration_s`, `model`, `rae_version` and `output_dir`. The last line is a summary. `--resume results.ndjson` skips the sites an earlier batch succeeded on.

`--effort high` sets how hard the model thinks for that command, on `agent`, `engineer` and `batch`; a level the model does not take is refused.

`--sandbox` holds the agent, on `agent`, `engineer` and `batch`; `"sandbox": true` in the config does it for every run. Its commands and file edits write only in the run's folders (and the system's temporary folder), read nothing else of your home folder but the tools they need, don't see your API keys, and reach public sites only, plus the host of `--url` when it is a name on your network. A run that cannot be held is refused before it starts.
- It works with the `claude` and `opencode` SDKs, on macOS as it is and on Linux or WSL with `bubblewrap` and `socat` installed (`opencode` also needs `ripgrep`). It is not available on Windows.
- The client can be in Python, JavaScript (Node 24 or later), PHP, Ruby or C: the agent could not test the others in the sandbox.
- Claude signs in with `ANTHROPIC_API_KEY` or your Claude Code login: `claude_setting_sources` is not loaded, as those settings could let a command out.
- OpenCode gets a server of its own for the run, with your OpenCode login and none of its other settings, and Node.js 22.12 or later. Its commands are held by Anthropic's [Sandbox Runtime](https://github.com/anthropic-experimental/sandbox-runtime), which rae installs under `~/.reverse-api/node` the first time.
- The browser runs outside it, with an empty profile: rae keeps the agent from opening local files and private addresses with it, but a page's own scripts are held by the browser alone. Headed `chrome-mcp`, which drives your own Chrome, and `agent-browser` are refused.
- The generated client is held while the agent tests it, not when you run it yourself, `reverse-api-engineer run` included.

`--max-cost` stops a run once it has spent that many USD (`claude` and `opencode` SDKs; a run can go slightly over, by the call in progress). The result keeps its cost, and the client written so far if there is one.

Pass `--no-interactive` (and/or `--json`) to skip prompts. With `--json`, stdout is one JSON document and logs go to stderr.

### `agent --json` schema

| Field            | Type                | Notes                                                                  |
|------------------|---------------------|------------------------------------------------------------------------|
| `schema_version` | `int`               | Currently `1`.                                                         |
| `status`         | `"ok"` \| `"error"` | Top-level result.                                                      |
| `run_id`         | `string` \| `null`  | Use with `show` / `engineer` / `run`.                                  |
| `prompt`         | `string`            |                                                                        |
| `url`            | `string` \| `null`  |                                                                        |
| `mode`           | `string` \| `null`  | `"auto"`, `"chrome-mcp"`, or `"agent-browser"`.                                        |
| `har_path`       | `string` \| `null`  | Captured HAR.                                                          |
| `script_path`    | `string` \| `null`  | Generated client; exists whenever `status` is `"ok"`.                 |
| `report`         | `object` \| `null`  | What the agent found: see below. `null` when it wrote none; see `warnings`. |
| `browser`        | `object` \| `null`  | `{status, calls, error}`, status `"ok"`, `"failed"` (no call ever worked) or `"unused"`. `null` with `agent-browser`. |
| `warnings`       | `array`             | `{code, message}` each: `browser_failed`, `credentials_shown`, `credentials_in_earlier_turns`, `credentials_in_prompt`, `stand_ins_left`, `credential_misread`, `report_missing`, `report_unreadable`, `secret_in_report`, `html_in_values`, `no_items`, `incomplete_items`, `completeness_unverified`, `sample_missing`, `wrong_values`, `mostly_empty_fields`. A run can be `"ok"` with warnings. |
| `usage`          | `object`            | `{input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, total_cost_usd}`, each present only when the SDK reports it, plus the SDK's own usage under `raw`. |
| `error`          | `string` \| `null`  | When `status == "error"`.                                              |

`report` always has the same keys; one that does not apply (a task that returns no list has no `items`), or that the agent could not answer, is `null` or empty:

| Field | Holds |
|---|---|
| `outcome`, `reason` | `ok`, `partial`, `empty`, `not_found` (the site does not have what was asked) or `blocked`, and why |
| `blocked_by`, `to_unblock` | When `blocked`: `dns`, `timeout`, `refused`, `challenge` (a check meant for a person, such as a captcha), `login`, `site_down` (down for everyone, worth another try later) or `other`; and what could get through, such as a run without `--headless` in your own Chrome |
| `endpoints` | `{method, url, body, purpose}` of each call the client makes, as an example that worked |
| `platform` | `{vendor, tenant, url}`: the product behind the site and the site's id on it |
| `auth`, `access` | What the client needs; `access.needs` is `http`, `browser_tls`, `session` or `browser` |
| `pagination` | `{type, param, page_size}` |
| `items` | `{count, repeated, limited, listed, lists, site_total, total_source, complete, check}`: what the client returned against what the site has; `limited` when the check fetched only part on purpose, `listed` then being how many items the list's pages gave without opening each: the size of the list, `count` being only the part opened. `lists` is `{found, read}` when the task covers several, such as one per country. `complete` is `true` when the site's total or `check` (`{method, source, count}`: the page after the last one, the site's own end marker, the text after a single page's last item, or a second source) shows it, `false` when the client cannot return every item, and `null` when nothing settles it |
| `item`, `detail` | `{id_field, url_template}` of an item, and `{source, request}` for its full content |
| `fields`, `sample` | For each field, how many items have a value (`filled`) and how many of those are not what its name says (`wrong`); and the first 3 items as returned |
| `other_sources` | `{type, url}` of other places with the same data: sitemap, JSON-LD, RSS |
| `robots` | `{status, crawl_delay, disallowed, blocked_agents, terms_url}`; `status` is `read`, `none`, `unreadable`, or `null` when it was not requested |
| `notes` | Limits and caveats |

### Exit codes

| Code | Meaning |
|------|---------|
| `0` | Success. |
| `1` | Runtime error. |
| `2` | Missing required arg under `--no-interactive` / `--json`. |

For `run`, the exit code is the underlying script's return code on success, `1` if no script was found, or non-zero if `--no-interactive` would have had to prompt.

### Debugging agent failures

Set the `RAE_DEBUG` environment variable to `1` to print the Python traceback
for unexpected agent capture failures to stderr. Normal error messages remain
concise by default, and `--json` / `--json-stream` stdout remains machine-readable.

## Output locations

- `~/.reverse-api/runs/scripts/{run_id}/`: permanent storage
- `./scripts/{descriptive_name}/`: local copy with a readable name, unless `--json`, `--json-stream` or `--output-dir` is given

## Caveats

- Generated code runs locally via Claude Code, so review before executing.
- Sites with aggressive bot detection may block capture or require manual interaction.

## Development

```bash
git clone https://github.com/kalil0321/reverse-api-engineer.git
cd reverse-api-engineer
uv sync
uv run reverse-api-engineer
```

Build: `./scripts/clean_build.sh`. Requires Python 3.11+ and an API key for agent mode. Manual mode needs Google Chrome, or the `[manual]` extra plus `playwright install chromium`.

## License

MIT. See [LICENSE](LICENSE).
