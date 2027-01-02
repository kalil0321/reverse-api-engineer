# Setup and configuration

## Requirements

- Python 3.11+ and `uv` (or `pipx` / `pip`).
- Node.js 20.19+ with `npx` on `PATH` for agent mode.
- Headed `chrome-mcp` runs: Chrome 146+ running, with remote debugging enabled at `chrome://inspect/#remote-debugging`.
- Manual mode only: `uv tool install "reverse-api-engineer[manual]"`, then `playwright install chromium`.

## Model access

rae calls a model through the SDK selected in its config:

| `sdk` | Auth |
|---|---|
| `claude` | `ANTHROPIC_API_KEY`, or an existing Claude Code login; install with `uv tool install "reverse-api-engineer[claude]"` |
| `opencode` | An OpenCode server rae starts or reuses. Defaults to a free model; can route to local models through Ollama |
| `copilot` | GitHub Copilot credentials (`GITHUB_COPILOT_TOKEN`) |
| `cursor` | `CURSOR_API_KEY` |
| `codex` | A Codex sign-in (`codex login` or the Codex app); install with `uv tool install "reverse-api-engineer[codex]"` |
| `agy` | The Antigravity CLI's own sign-in (`agy login`) |
| `antigravity` | `GEMINI_API_KEY`; install with `uv tool install "reverse-api-engineer[antigravity]"` |

No agent is chosen on a new install: the user picks one by running `reverse-api-engineer` in a terminal. A script uses `claude` when its extra is installed, and stops with an error otherwise.

`agent --dry-run` reports which of these it can see. A missing env var is a warning, not an error, because some SDKs find credentials on their own.

## Settings

The settings are the user's: read them, never write them. For one run, use the options of the command: `-m/--model`, `--effort`, `-o/--output-dir`, `--max-cost`, `--sandbox`. For anything else, tell the user which setting to change and why; they do it by running `reverse-api-engineer` and typing `/settings`. `agent --dry-run` shows the ones in use. The settings that matter most:

| Key | Values |
|---|---|
| `agent_provider` | `chrome-mcp` (the user's real Chrome, no HAR; default for new configs in recent versions), `auto` (Playwright MCP, records a HAR; the default in older versions), `agent-browser` (Vercel agent-browser CLI, records a HAR) |
| `output_language` | `python`, `javascript`, `typescript`, `go`, `java`, `csharp`, `php`, `ruby`, `c`, `powershell` |
| `sdk` | `claude`, `opencode`, `copilot`, `cursor`, `codex`, `hermes`, `agy`, `antigravity` |
| `claude_code_model` | Model for the `claude` SDK; `agent -m` overrides it per run |
| `output_dir` | Where runs are stored; `null` means `~/.reverse-api/runs` |

Language notes: C needs a POSIX toolchain with libcurl headers. PowerShell needs `pwsh` 7+.
