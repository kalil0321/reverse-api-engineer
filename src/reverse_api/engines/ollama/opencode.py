"""OpenCode's settings for a model served by Ollama."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import httpx2 as httpx

from ..opencode.urls import display_url
from .runtime import OllamaProviderSetup, OllamaSetupError, ollama_base_url


def opencode_ollama_env(setup: OllamaProviderSetup) -> dict[str, str]:
    """Inline OpenCode config, merged into the user's: the Ollama rae checked, and the context rae gave an Ollama it
    started or that Ollama runs the model with, both smaller than what the models report.

    The address is always given, so that an ``ollama`` provider in the user's own config cannot send the run to
    another server offering a model of the same name.
    """

    settings = {"baseURL": f"{setup.status.base_url}/v1"}
    # A model can carry its own address too, which would win over the provider's.
    limits: dict[str, Any] = {model.name: {"settings": dict(settings)} for model in setup.status.compatible_models}
    limits.setdefault(setup.model.name, {"settings": dict(settings)})
    if setup.status.allocated_context_length is not None:
        for model in setup.status.compatible_models:
            context_length = min(model.context_length, setup.status.allocated_context_length)
            limits[model.name]["limit"] = {"context": context_length, "output": min(context_length, 8192)}
    if setup.runtime_context_length is not None:
        # OpenCode plans for the model's own limit unless told the smaller one Ollama really gives it.
        context_length = min(setup.model.context_length, setup.runtime_context_length)
        limits[setup.model.name]["limit"] = {"context": context_length, "output": min(context_length, 8192)}

    raw = os.environ.get("OPENCODE_CONFIG_CONTENT", "").strip()
    try:
        config = json.loads(raw) if raw else {}
    except json.JSONDecodeError as e:
        raise OllamaSetupError(f"OPENCODE_CONFIG_CONTENT is not valid JSON: {e}") from e
    if not isinstance(config, dict):
        raise OllamaSetupError("OPENCODE_CONFIG_CONTENT must contain a JSON object.")
    providers = config.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise OllamaSetupError("OPENCODE_CONFIG_CONTENT field 'providers' must be a JSON object.")
    ollama = providers.setdefault("ollama", {})
    if not isinstance(ollama, dict):
        raise OllamaSetupError("OPENCODE_CONFIG_CONTENT field 'providers.ollama' must be a JSON object.")
    for field, values in (("settings", settings), ("models", limits)):
        if not values:
            continue
        current = ollama.setdefault(field, {})
        if not isinstance(current, dict):
            raise OllamaSetupError(f"OPENCODE_CONFIG_CONTENT field 'providers.ollama.{field}' must be a JSON object.")
        _merge(current, values)
    return {"OPENCODE_CONFIG_CONTENT": json.dumps(config, separators=(",", ":"), sort_keys=True)}


def _merge(mine: dict[str, Any], rae: dict[str, Any]) -> None:
    """Puts rae's settings into the user's, keeping everything of theirs that rae does not set."""
    for key, value in rae.items():
        current = mine.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _merge(current, value)
        else:
            mine[key] = value


async def validate_opencode_ollama_provider(
    client: httpx.AsyncClient,
    model_name: str,
    location: dict[str, str] | None = None,
    *,
    wait: float = 15.0,
    base_url: str | None = None,
) -> None:
    """Waits for OpenCode to have found the selected Ollama model, which it does every so often, and checks that it
    sends it to the Ollama rae checked: a server rae did not start may be configured for another one."""

    from ..opencode.catalog import get_opencode_model_catalog

    checked = (base_url or ollama_base_url()).rstrip("/")
    deadline = time.monotonic() + wait
    while True:
        catalog = await get_opencode_model_catalog(client, location, wait=0)
        ollama = next((p for p in catalog["providers"] if p.get("id") == "ollama"), None)
        model = (ollama or {}).get("models", {}).get(model_name)
        # A model named in config is listed before OpenCode has found how to reach it.
        if isinstance(model, dict) and model.get("package"):
            settings = model.get("settings")
            address = str(settings.get("baseURL") or "") if isinstance(settings, dict) else ""
            if address and address.rstrip("/").removesuffix("/v1") != checked:
                raise OllamaSetupError(
                    f"OpenCode sends ollama/{model_name} to {display_url(address)}, not to the Ollama rae checked at {display_url(checked)}. "
                    "Stop that OpenCode server so rae can start its own, or set ollama_base_url to that Ollama."
                )
            return
        if time.monotonic() >= deadline:
            raise OllamaSetupError(
                f"OpenCode does not list ollama/{model_name}. Check that OpenCode reaches Ollama at "
                f"{display_url(checked)}, or stop the OpenCode server so rae can start one that does."
            )
        await asyncio.sleep(1.0)
