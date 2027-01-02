"""`agent --dry-run`: what a run would do, and whether its configuration, environment and tools allow it, without starting
a browser or a model."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .. import inputs
from ..engines import sandbox
from ..engines.models import default_model_for_configured_sdk
from ..engines.registry import SDKS, budget_refusal, sdk_for
from ..isolation import policy as isolation
from ..output.payload import AGENT_JSON_SCHEMA_VERSION
from ..paths import get_base_output_dir, is_run_id
from ..runs import context
from ..runs.clients import client_language
from ..runs.records import capture_path, output_for_run


def build_dry_run_payload(
    *,
    prompt: str | None,
    url: str | None,
    model: str | None,
    output_dir: str | None,
    headless: bool,
    max_cost: float | None = None,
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

    from ..browser.agentbrowser import check_agent_browser_runtime
    from ..engines.agent import PROVIDERS

    checks: list[dict] = []
    saved_provider = context.config_manager.get("agent_provider", "chrome-mcp")
    agent_provider = saved_provider if saved_provider in PROVIDERS else "auto"  # so that the other checks have one
    global_agent_browser = shutil.which("agent-browser")

    # 1. Prompt
    if not prompt or not prompt.strip():
        checks.append({"name": "prompt", "status": "error", "message": "--prompt is required"})
    else:
        checks.append({"name": "prompt", "status": "ok", "message": f"{len(prompt)} chars"})

    # 2. URL (optional, but if given it must look reasonable)
    if url:
        problem = inputs.address_problem(url)
        if problem is None:
            checks.append({"name": "url", "status": "ok", "message": url})
        else:
            checks.append({
                "name": "url",
                "status": "error",
                "message": f"{url!r} cannot be opened: {problem}",
            })
    else:
        checks.append({"name": "url", "status": "ok", "message": "(none — agent will pick a start)"})

    # 3. Agent provider
    if agent_provider == saved_provider:
        checks.append({"name": "agent_provider", "status": "ok", "message": agent_provider})
    else:
        checks.append({
            "name": "agent_provider",
            "status": "error",
            "message": f"{saved_provider!r} {inputs.setting_problem('agent_provider', saved_provider)}",
        })

    # 4. SDK + API key presence (we only check env var existence, not validity).
    sdk = context.config_manager.get("sdk", "claude")
    if max_cost is not None:
        checks.append(_budget_check(sdk, max_cost))
    checks.append(_sdk_check(sdk))
    checks += _settings_check(sdk, model=model, language=context.config_manager.get("output_language"))

    held = sandbox.agent_refusal(context.config_manager, headless=headless, url=url)
    if sandbox.wanted(context.config_manager):
        checks.append(_sandbox_check(held))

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
        from ..browser.chrome import check_chrome_connection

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

    folder = output_dir or context.config_manager.get("output_dir")
    base: Path | str = folder or "the default output directory"
    try:
        if folder and (problem := inputs.folder_problem(folder)):
            raise ValueError(problem)
        base = get_base_output_dir(folder)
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

    misuse: tuple[str, ...] = ("prompt", "url", "max_cost")
    if held and held["error_kind"] == "misuse":
        misuse += ("sandbox",)
    final_error, error_kind = _outcome(checks, misuse)

    # `would_run.model` resolution mirrors the live capture path: each SDK
    # has its own model config key, so picking `claude_code_model` for an
    # opencode/copilot session would misreport what would actually run.
    # None: the SDK picks its default (Codex without codex_model).
    resolved_model = model or (sdk and default_model_for_configured_sdk(sdk)) or None

    return {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if final_error else "ok",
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


def _client_language(run_id: str | None, output_dir: str | None, fresh: bool) -> str:
    """The language a run would write in: its existing client's, else the setting's."""
    setting = str(context.config_manager.get("output_language", "python"))
    if fresh or not run_id or not is_run_id(run_id):
        return setting
    return client_language(run_id, output_dir) or setting


def _settings_check(sdk: str, *, model: str | None, language: str | None) -> list[dict[str, str]]:
    """The first setting a run on this SDK could not start with."""
    if sdk not in SDKS or inputs.agent_refusal(sdk):
        return []  # the check of the SDK says it
    refused = inputs.settings_refusal(context.config_manager, sdk, model=model, language=language)
    return [{"name": "settings", "status": "error", "message": refused["error"]}] if refused else []


def _budget_check(sdk: str, max_cost: float) -> dict[str, str]:
    refused = budget_refusal(sdk, max_cost)
    return {"name": "max_cost", "status": "error" if refused else "ok", "message": refused["error"] if refused else f"limit of ${max_cost:g}"}


def _sandbox_check(refused: dict[str, Any] | None) -> dict[str, str]:
    message = refused["error"] if refused else "the agent's commands and files are held in a sandbox"
    return {"name": "sandbox", "status": "error" if refused else "ok", "message": message}


def _sdk_check(sdk: str, kind: str = "agent") -> dict[str, str]:
    """Whether the configured SDK can sign in for a run of ``kind``. Codex, Hermes and agy authenticate through their
    own setup, so their checks are their own, not a key."""
    spec = SDKS.get(sdk) if isinstance(sdk, str) else None
    if refused := inputs.agent_refusal(sdk):
        return {"name": f"sdk:{sdk}" if sdk else "sdk", "status": "error", "message": refused["error"]}
    if spec is not None and spec.name == "agy" and kind == "engineer":
        from ..engines.agy.program import AGY_BIN_ENV, INSTALL_HINT, agy_binary

        if agy_binary() is None:
            return {"name": "sdk:agy", "status": "error", "message": f"{INSTALL_HINT}, or set {AGY_BIN_ENV}"}
        return {"name": "sdk:agy", "status": "ok", "message": "agy found; it runs on your agy sign-in"}
    if spec is not None and spec.name == "hermes" and kind == "engineer":
        from ..engines.hermes.engineer import HERMES_BIN_ENV, hermes_binary, install_command

        if hermes_binary() is None:
            return {"name": "sdk:hermes", "status": "error", "message": f"install Hermes Agent with `{install_command()}` or set {HERMES_BIN_ENV}"}
        return {"name": "sdk:hermes", "status": "ok", "message": "hermes found"}
    sdk_env_var = spec.key_env if spec else None
    if spec is not None and spec.check is not None:
        return spec.check(context.config_manager)
    if sdk_env_var is None:
        return {
            "name": "sdk",
            "status": "error",
            "message": f"unknown sdk {sdk!r}; expected 'claude', 'opencode', 'copilot', 'cursor', 'codex', 'hermes', 'agy', or 'antigravity'",
        }
    if not os.environ.get(sdk_env_var):
        return {
            "name": f"sdk:{sdk}",
            "status": "warn",
            "message": f"{sdk_env_var} not set in env (the SDK may still resolve auth via a config file)",
        }
    return {"name": f"sdk:{sdk}", "status": "ok", "message": f"{sdk_env_var} present"}


def _capture_checks(run_id: str | None, output_dir: str | None) -> list[dict[str, str]]:
    """Whether ``run_id`` names a run whose HAR engineer can read, looked up as engineer does. Creates nothing."""
    if not run_id:
        return [{"name": "run", "status": "error", "message": "RUN_ID is required"}]
    if not is_run_id(run_id):
        return [{"name": "run", "status": "error", "message": "RUN_ID is not a run id"}]
    run = context.session_manager.get_run(run_id)
    try:
        har = capture_path(run_id, run, output_dir)
    except ValueError as error:
        return [{"name": "har", "status": "error", "message": str(error)}]
    if run is None:
        if har.is_file():
            return [
                {"name": "run", "status": "ok", "message": f"{run_id} (not in history)"},
                {"name": "har", "status": "ok", "message": "recording.har"},
            ]
        return [{"name": "run", "status": "error", "message": f"no run {run_id}"}]
    found = [{"name": "run", "status": "ok", "message": run_id}]
    if har.is_file():
        found.append({"name": "har", "status": "ok", "message": "recording.har"})
    else:
        found.append({"name": "har", "status": "error", "message": f"run {run_id} has no HAR to engineer"})
    return found


def _outcome(checks: list[dict[str, str]], misuse: tuple[str, ...]) -> tuple[str | None, str | None]:
    first = next((c for c in checks if c["status"] == "error"), None)
    if first is None:
        return None, None
    return f"{first['name']}: {first['message']}", "misuse" if first["name"] in misuse else "config_invalid"


def build_engineer_dry_run_payload(
    *, run_id: str | None, model: str | None, output_dir: str | None, fresh: bool = False, max_cost: float | None = None
) -> dict[str, Any]:
    """`engineer --dry-run`: whether the run can be engineered with this configuration, without starting a model."""
    output_dir = output_for_run(context.session_manager.get_run(run_id) if run_id and is_run_id(run_id) else None, output_dir)
    sdk = context.config_manager.get("sdk", "claude")
    spec = SDKS.get(sdk) if isinstance(sdk, str) else None
    chosen = spec.model_for_engineer(context.config_manager, model, None) if spec else model
    if output_dir and (problem := inputs.setting_problem("output_dir", output_dir)):
        language, checks = None, [{"name": "output_dir", "status": "error", "message": problem}]
    else:
        language, checks = _client_language(run_id, output_dir, fresh), _capture_checks(run_id, output_dir)
    if max_cost is not None:
        checks.append(_budget_check(sdk, max_cost))
    checks.append(_sdk_check(sdk, "engineer"))
    if language is not None:
        checks += _settings_check(sdk, model=chosen, language=language)
    misuse: tuple[str, ...] = ("run", "har", "max_cost")
    if language and sandbox.wanted(context.config_manager):
        held = sandbox.refusal(sdk_for(sdk).name, language=language)
        checks.append(_sandbox_check(held))
        if held and held["error_kind"] == "misuse":
            misuse += ("sandbox",)
    error, error_kind = _outcome(checks, misuse)
    return {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if error else "ok",
        "run_id": run_id or None,
        "prompt": None,
        "fresh": fresh,
        "mode": "dry-run",
        "script_path": None,
        "usage": {},
        "error": error,
        "error_kind": error_kind,
        "would_run": {
            "sdk": sdk,
            "model": chosen or None,
            "output_dir": output_dir,
        },
        "checks": checks,
    }


def build_isolated_dry_run_payload(
    kind: str,
    policy: isolation.Policy | isolation.IsolationError,
    *,
    url: str | None = None,
    run_id: str | None = None,
    model: str | None = None,
    output_dir: str | None = None,
    fresh: bool = False,
) -> dict[str, Any]:
    """Check isolation and any capture without starting a model or echoing the prompt or URL."""
    if kind == "engineer":
        output_dir = output_dir or context.config_manager.get("output_dir")
    if isinstance(policy, isolation.IsolationError):
        checks = [{"name": "isolated", "status": "error", "message": str(policy).removeprefix("isolated: ")}]
        would_run: dict[str, Any] = {"isolation": None, "output_dir": output_dir}
    else:
        checks = isolation.checks(policy, kind, url=url, model=model)
        if kind == "engineer":
            refused = inputs.refusal(context.config_manager, None, output_dir=output_dir, language=context.config_manager.get("output_language"))
            checks[1:1] = [{"name": "settings", "status": "error", "message": refused["error"]}] if refused else _capture_checks(run_id, output_dir)
        summary = policy.summary(model)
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
        "run_id": run_id if run_id and is_run_id(run_id) else None,
        "prompt": None,
    }
    if kind == "agent":
        payload.update({"url": None, "har_path": None})
    else:
        payload["fresh"] = fresh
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
