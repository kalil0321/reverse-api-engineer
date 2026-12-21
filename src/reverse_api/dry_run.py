"""`agent --dry-run`: what a run would do, and whether its configuration, environment and tools allow it, without starting
a browser or a model."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import context, isolation
from .json_output import AGENT_JSON_SCHEMA_VERSION
from .model_choices import default_model_for_configured_sdk
from .sdks import SDKS
from .utils import _validate_path_component, get_base_output_dir


def build_dry_run_payload(
    *,
    prompt: str | None,
    url: str | None,
    model: str | None,
    output_dir: str | None,
    headless: bool,
) -> dict:
    """Validate config / env / deps without launching a browser.

    Returns a payload with the same top-level shape as `_build_agent_payload`
    plus a `checks` array (each item: name, status: ok|warn|error, message)
    and a `would_run` sub-object showing what an actual `agent` invocation
    would do with these inputs. Status is `error` if any check is `error`,
    otherwise `ok`. Misuse errors (missing prompt) get `error_kind=misuse`;
    runtime issues (missing API key, missing node) get `config_invalid`.
    """
    import shutil
    import subprocess

    from .agent_browser import check_agent_browser_runtime

    checks: list[dict] = []
    agent_provider = context.config_manager.get("agent_provider", "chrome-mcp")
    global_agent_browser = shutil.which("agent-browser")

    # 1. Prompt
    if not prompt or not prompt.strip():
        checks.append({"name": "prompt", "status": "error", "message": "--prompt is required"})
    else:
        checks.append({"name": "prompt", "status": "ok", "message": f"{len(prompt)} chars"})

    # 2. URL (optional, but if given it must look reasonable)
    if url:
        if url.startswith("http://") or url.startswith("https://"):
            checks.append({"name": "url", "status": "ok", "message": url})
        else:
            checks.append({
                "name": "url",
                "status": "error",
                "message": f"url must start with http:// or https://, got {url!r}",
            })
    else:
        checks.append({"name": "url", "status": "ok", "message": "(none — agent will pick a start)"})

    # 3. Agent provider
    if agent_provider in ("auto", "chrome-mcp", "agent-browser"):
        checks.append({"name": "agent_provider", "status": "ok", "message": agent_provider})
    else:
        checks.append({
            "name": "agent_provider",
            "status": "error",
            "message": f"unknown agent_provider {agent_provider!r}; expected 'auto', 'chrome-mcp', or 'agent-browser'",
        })

    # 4. SDK + API key presence (we only check env var existence, not validity).
    sdk = context.config_manager.get("sdk", "claude")
    checks.append(_sdk_check(sdk))

    # 5. Node.js + npx — MCP providers need both; agent-browser with a global binary does not.
    node = shutil.which("node")
    needs_node_for_browser = agent_provider != "agent-browser" or global_agent_browser is None
    if node is None:
        if needs_node_for_browser:
            checks.append({
                "name": "node",
                "status": "error",
                "message": "node not found in PATH; required for agent-mode browser tooling "
                "(MCP browser servers plus Vercel agent-browser install/bootstrap)",
            })
        else:
            checks.append({
                "name": "node",
                "status": "ok",
                "message": "not on PATH (optional while global `agent-browser` is installed)",
            })
    else:
        try:
            ver = subprocess.run(
                [node, "--version"], capture_output=True, text=True, errors="replace", timeout=5
            ).stdout.strip()
            checks.append({"name": "node", "status": "ok", "message": ver})
        except Exception as e:
            checks.append({"name": "node", "status": "warn", "message": f"could not query version: {e}"})

    npx = shutil.which("npx")
    needs_npx_for_browser = agent_provider in ("auto", "chrome-mcp") or (
        agent_provider == "agent-browser" and global_agent_browser is None
    )
    if npx is None:
        if needs_npx_for_browser:
            checks.append({
                "name": "npx",
                "status": "error",
                "message": "npx not found in PATH; required so npm can spawn MCP helpers and "
                "fetch/run the pinned agent-browser CLI when no global binary is present",
            })
        else:
            checks.append({
                "name": "npx",
                "status": "ok",
                "message": "not on PATH (optional while global `agent-browser` is installed)",
            })
    else:
        checks.append({"name": "npx", "status": "ok", "message": npx})

    # 6. Headed chrome-mcp attaches to the user's running Chrome: through auto-connect,
    #    or through chrome_browser_url when Chrome runs elsewhere
    if agent_provider == "chrome-mcp" and not headless:
        from .chrome_mcp import check_chrome_connection

        check_name, connection = check_chrome_connection(context.config_manager.get)
        checks.append({
            "name": check_name,
            "status": "ok" if connection.ok else "error",
            "message": connection.message,
        })

    # 7. agent-browser CLI: read-only validation (no npm install during dry-run).
    if agent_provider == "agent-browser":
        ab_setup = check_agent_browser_runtime()
        parts: list[str] = []
        if ab_setup.error:
            parts.append(ab_setup.error)
        elif ab_setup.ok:
            parts.append("`agent-browser` CLI reachable (`--help` OK)")
        if ab_setup.notices:
            parts.extend(ab_setup.notices)
        checks.append({
            "name": "agent-browser:cli",
            "status": "error" if not ab_setup.ok else "ok",
            "message": " | ".join(parts) if parts else "configured",
        })

    # 8. Output dir writability — probe with a unique filename so we never
    # clobber a real user file (a fixed name like `.dry_run_write_probe`
    # could legitimately exist in someone's output dir).
    import secrets

    base: Path | str = output_dir or context.config_manager.get("output_dir") or "the default output directory"
    try:
        base = get_base_output_dir(output_dir or context.config_manager.get("output_dir"))
        base.mkdir(parents=True, exist_ok=True)
        probe = base / f".rae_dry_run_probe_{os.getpid()}_{secrets.token_hex(4)}"
        # If somehow this exact filename already exists, refuse to touch it.
        if probe.exists():
            raise FileExistsError(f"unique probe path collision: {probe}")
        probe.write_text("")
        probe.unlink()
        checks.append({"name": "output_dir", "status": "ok", "message": str(base)})
    except Exception as e:
        checks.append({
            "name": "output_dir",
            "status": "error",
            "message": f"{base}: {e}",
        })

    # Aggregate
    has_error = any(c["status"] == "error" for c in checks)
    final_error = None
    error_kind = None
    if has_error:
        first_err = next(c for c in checks if c["status"] == "error")
        final_error = f"{first_err['name']}: {first_err['message']}"
        # Misuse for prompt/url; config_invalid otherwise
        error_kind = "misuse" if first_err["name"] in ("prompt", "url") else "config_invalid"

    # `would_run.model` resolution mirrors the live capture path: each SDK
    # has its own model config key, so picking `claude_code_model` for an
    # opencode/copilot session would misreport what would actually run.
    # None: the SDK picks its default (Codex without codex_model).
    resolved_model = model or default_model_for_configured_sdk(sdk) or None

    return {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if has_error else "ok",
        "run_id": None,
        "prompt": prompt,
        "url": url,
        "mode": "dry-run",
        "har_path": None,
        "script_path": None,
        "usage": {},
        "error": final_error,
        "error_kind": error_kind,
        "would_run": {
            "agent_provider": agent_provider,
            "sdk": sdk,
            "model": resolved_model,
            "output_dir": str(base),
            "headless": headless,
        },
        "checks": checks,
    }


def _sdk_check(sdk: str) -> dict[str, str]:
    """Whether the configured SDK can sign in. Codex and Hermes authenticate through their own setup, so their checks
    are their own, not a key."""
    spec = SDKS.get(sdk)
    sdk_env_var = spec.key_env if spec else None
    if spec is not None and spec.check is not None:
        return spec.check(context.config_manager)
    if sdk_env_var is None:
        return {
            "name": "sdk",
            "status": "error",
            "message": f"unknown sdk {sdk!r}; expected 'claude', 'opencode', 'copilot', 'cursor', 'codex', or 'hermes'",
        }
    if not os.environ.get(sdk_env_var):
        return {
            "name": f"sdk:{sdk}",
            "status": "warn",
            "message": f"{sdk_env_var} not set in env (the SDK may still resolve auth via a config file)",
        }
    return {"name": f"sdk:{sdk}", "status": "ok", "message": f"{sdk_env_var} present"}


def _capture_checks(run_id: str | None) -> list[dict[str, str]]:
    """Whether ``run_id`` names a run whose HAR engineer can read. Creates nothing on the way."""
    if not run_id:
        return [{"name": "run", "status": "error", "message": "RUN_ID is required"}]
    try:
        _validate_path_component(run_id)
    except ValueError:
        return [{"name": "run", "status": "error", "message": f"{run_id!r} is not a run id"}]
    run = context.session_manager.get_run(run_id)
    if run is None:
        if (get_base_output_dir(None) / "har" / run_id / "recording.har").exists():
            return [
                {"name": "run", "status": "ok", "message": f"{run_id} (not in history)"},
                {"name": "har", "status": "ok", "message": "recording.har"},
            ]
        return [{"name": "run", "status": "error", "message": f"no run {run_id}"}]
    found = [{"name": "run", "status": "ok", "message": str(run["run_id"])}]
    har_dir = (run.get("paths") or {}).get("har_dir")
    har = Path(har_dir) if har_dir else get_base_output_dir(None) / "har" / run_id
    if (har / "recording.har").exists():
        found.append({"name": "har", "status": "ok", "message": "recording.har"})
    else:
        found.append({"name": "har", "status": "error", "message": f"run {run_id} has no HAR to engineer"})
    return found


def _outcome(checks: list[dict[str, str]], misuse: tuple[str, ...]) -> tuple[str | None, str | None]:
    first = next((c for c in checks if c["status"] == "error"), None)
    if first is None:
        return None, None
    return f"{first['name']}: {first['message']}", "misuse" if first["name"] in misuse else "config_invalid"


def build_engineer_dry_run_payload(*, run_id: str | None, model: str | None, output_dir: str | None) -> dict[str, Any]:
    """`engineer --dry-run`: whether the run can be engineered with this configuration, without starting a model."""
    sdk = context.config_manager.get("sdk", "claude")
    checks = [*_capture_checks(run_id), _sdk_check(sdk)]
    error, error_kind = _outcome(checks, ("run", "har"))
    return {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if error else "ok",
        "run_id": run_id or None,
        "prompt": None,
        "fresh": False,
        "mode": "dry-run",
        "script_path": None,
        "usage": {},
        "error": error,
        "error_kind": error_kind,
        "would_run": {"sdk": sdk, "model": model or default_model_for_configured_sdk(sdk) or None, "output_dir": output_dir},
        "checks": checks,
    }


def build_isolated_dry_run_payload(
    kind: str,
    policy: isolation.Policy | isolation.IsolationError,
    *,
    url: str | None = None,
    run_id: str | None = None,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """--dry-run of an isolated run: the policy's checks only. Nothing is probed, started or written, and the prompt
    and URL are not echoed back."""
    if isinstance(policy, isolation.IsolationError):
        checks = [{"name": "isolated", "status": "error", "message": str(policy)}]
        would_run: dict[str, Any] = {"isolation": None, "output_dir": output_dir}
    else:
        checks = isolation.checks(policy, kind, url=url)
        if kind == "engineer":
            checks[1:1] = _capture_checks(run_id)
        summary = policy.summary()
        if kind == "agent":
            try:
                summary["allowed_origins"] = list(isolation.allowed_origins(policy, url))
            except isolation.IsolationError:
                pass
        would_run = {"isolation": summary, "output_dir": output_dir}
    error, error_kind = _outcome(checks, ("run", "har"))
    payload: dict[str, Any] = {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if error else "ok",
        "run_id": run_id or None,
        "prompt": None,
    }
    if kind == "agent":
        payload.update({"url": None, "har_path": None})
    else:
        payload["fresh"] = False
    payload.update({
        "mode": "dry-run",
        "script_path": None,
        "usage": {},
        "error": error,
        "error_kind": error_kind,
        "would_run": would_run,
        "checks": checks,
    })
    return payload
