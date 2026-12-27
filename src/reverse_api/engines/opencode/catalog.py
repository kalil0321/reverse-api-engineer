"""The models an OpenCode server offers, and the one a run asks for."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any, TypeGuard

import httpx2 as httpx

from ...config import DEFAULT_OPENCODE_PROVIDER
from .client import opencode_data, opencode_request, retry_stats
from .server import _auth_message
from .settings import OpenCodeAuthError, OpenCodeSetupError


def _tool_capable(model: dict[str, Any]) -> bool:
    capabilities = model.get("capabilities")
    return not isinstance(capabilities, dict) or capabilities.get("tools") is not False


def _active(model: dict[str, Any]) -> bool:
    return str(model.get("status") or "active").casefold() == "active" and model.get("enabled") is not False


def opencode_model_is_selectable(model: object) -> TypeGuard[dict[str, Any]]:
    """Return whether a catalog model is active and supports the tools RAE needs."""
    return isinstance(model, dict) and _active(model) and _tool_capable(model)


def opencode_model_is_free(provider_id: str, model_id: str, model: dict[str, Any]) -> bool:
    """Return whether a catalog entry is explicitly a free OpenCode model."""
    # One price per context tier.
    tiers = model.get("cost")
    tiers = [tiers] if isinstance(tiers, dict) else tiers
    if not isinstance(tiers, list) or not tiers or not all(isinstance(tier, dict) for tier in tiers):
        return (provider_id == "opencode" and model_id == "big-pickle") or model_id.casefold().endswith("-free")
    no_cost = all(tier.get("input") == 0 and tier.get("output") == 0 for tier in tiers)
    return no_cost and (provider_id == "opencode" or model_id.casefold().endswith("-free"))


def _model_references(
    providers: list[dict[str, Any]],
    defaults: dict[str, Any],
    *,
    provider_id: str | None = None,
    free_only: bool = False,
    limit: int = 5,
) -> list[str]:
    references: list[str] = []
    for provider in providers:
        current_provider = str(provider.get("id") or "")
        if not current_provider or (provider_id is not None and current_provider != provider_id):
            continue
        models = provider.get("models")
        if not isinstance(models, dict):
            continue
        ordered_ids = list(models)
        default_model = defaults.get(current_provider)
        if default_model in models:
            ordered_ids.remove(default_model)
            ordered_ids.insert(0, default_model)
        for model_id in ordered_ids:
            model = models.get(model_id)
            if not opencode_model_is_selectable(model):
                continue
            if free_only and not opencode_model_is_free(current_provider, str(model_id), model):
                continue
            reference = f"{current_provider}/{model_id}"
            if reference not in references:
                references.append(reference)
            if len(references) == limit:
                return references
    return references


async def get_opencode_model_catalog(
    client: httpx.AsyncClient, location: Mapping[str, str] | None = None, *, wait: float = 15.0
) -> dict[str, Any]:
    """OpenCode's usable models by provider: ``{"providers": [{"id", "name", "models": {id: model}}], "default": {provider: model}}``."""
    params = dict(location or {})
    try:
        # A server that just started lists its models a moment later.
        deadline = time.monotonic() + wait
        while True:
            models = opencode_data(await opencode_request(client, "GET", "/api/model", params=params, timeout=10.0))
            if models or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.5)
        providers = opencode_data(await opencode_request(client, "GET", "/api/provider", params=params, timeout=10.0))
        default = opencode_data(await opencode_request(client, "GET", "/api/model/default", params=params, timeout=10.0))
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            raise OpenCodeAuthError(_auth_message(str(client.base_url).rstrip("/"))) from e
        attempts, elapsed = retry_stats(e.response)
        suffix = f" after {attempts} attempts ({elapsed:.1f}s)" if attempts > 1 else ""
        raise OpenCodeSetupError(f"OpenCode could not list its models (HTTP {e.response.status_code} from {e.request.url.path}){suffix}.") from e
    except httpx.RequestError as e:
        raise OpenCodeSetupError(f"Could not read the OpenCode model catalog: {str(e) or type(e).__name__}") from e
    except ValueError as e:
        raise OpenCodeSetupError(f"OpenCode returned an invalid model catalog: {e}") from e
    if not isinstance(models, list):
        raise OpenCodeSetupError("OpenCode returned an invalid model catalog from /api/model.")

    names = {str(p.get("id")): str(p.get("name") or "") for p in providers if isinstance(p, dict)} if isinstance(providers, list) else {}
    grouped: dict[str, dict[str, Any]] = {}
    for model in models:
        if not isinstance(model, dict) or not model.get("providerID") or not model.get("id"):
            continue
        provider_id = str(model["providerID"])
        entry = grouped.setdefault(provider_id, {"id": provider_id, "name": names.get(provider_id, ""), "models": {}})
        entry["models"][str(model["id"])] = model
    defaults = (
        {str(default["providerID"]): str(default["id"])}
        if isinstance(default, dict) and default.get("providerID") and default.get("id")
        else {}
    )
    return {"providers": list(grouped.values()), "default": defaults}


def _offers(payload: dict[str, Any], provider_id: str, model_id: str) -> bool:
    provider = next((p for p in payload["providers"] if isinstance(p, dict) and p.get("id") == provider_id), None)
    return isinstance(provider, dict) and isinstance(_dict_of(provider.get("models")).get(model_id), dict)


def _resolve(payload: dict[str, Any], provider_id: str, model_id: str, aliases: Mapping[str, str] | None = None) -> tuple[str, str]:
    """The pair to use. A model the provider offers keeps its name; else a shorthand in ``aliases`` names the model
    it stands for. Under the default provider, a model written as `provider/model`, as OpenCode writes models, names a
    connected provider. Another configured provider is kept: gateway model IDs such as OpenRouter's `openai/gpt-5`
    start with the name of a provider too."""
    if _offers(payload, provider_id, model_id):
        return provider_id, model_id
    alias = (aliases or {}).get(model_id)
    if alias and _offers(payload, provider_id, alias):
        return provider_id, alias
    prefix, slash, rest = model_id.partition("/")
    connected = any(isinstance(p, dict) and p.get("id") == prefix for p in payload["providers"])
    if slash and rest and provider_id in (DEFAULT_OPENCODE_PROVIDER, prefix) and connected:
        alias = (aliases or {}).get(rest)
        if not _offers(payload, prefix, rest) and alias and _offers(payload, prefix, alias):
            return prefix, alias
        return prefix, rest
    return provider_id, model_id


def opencode_model_reference(provider_id: str, model_id: str) -> tuple[str, str]:
    """`ollama/<model>` under the default provider is an Ollama model, which rae checks and configures itself. Its name
    keeps the prefix: a model can be named so, and the full name is looked for before the one without it."""
    if provider_id == DEFAULT_OPENCODE_PROVIDER and isinstance(model_id, str) and model_id.startswith("ollama/"):
        return "ollama", model_id
    return provider_id, model_id


def _dict_of(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


async def validate_opencode_model(
    client: httpx.AsyncClient,
    provider_id: str,
    model_id: str,
    location: Mapping[str, str] | None = None,
    *,
    wait: float = 0.0,
    aliases: Mapping[str, str] | None = None,
    model_info: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Validate the configured pair before creating a session or starting agent work, and return the pair to use.

    ``wait`` gives a server that just started time to list the models of its slower providers.
    ``model_info`` receives the selected catalog entry for pricing.
    """

    payload = await get_opencode_model_catalog(client, location)
    deadline = time.monotonic() + wait
    while not _offers(payload, *_resolve(payload, provider_id, model_id, aliases)) and time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        payload = await get_opencode_model_catalog(client, location, wait=0)
    provider_id, model_id = _resolve(payload, provider_id, model_id, aliases)
    providers = [provider for provider in payload["providers"] if isinstance(provider, dict)]
    raw_defaults = payload.get("default")
    defaults = raw_defaults if isinstance(raw_defaults, dict) else {}
    provider = next((item for item in providers if item.get("id") == provider_id), None)
    free_models = _model_references(providers, defaults, free_only=True)

    if provider is None:
        available = ", ".join(str(item.get("id")) for item in providers if item.get("id")) or "none"
        raise OpenCodeSetupError(
            f"Invalid OpenCode model pairing: provider {provider_id!r} is not connected. "
            f"Connected providers: {available}.{_hints([], free_models)} Change OpenCode Provider and OpenCode Model in /settings."
        )

    models = provider.get("models")
    models = models if isinstance(models, dict) else {}
    model = models.get(model_id)
    if not isinstance(model, dict):
        suggestions = _model_references(providers, defaults, provider_id=provider_id)
        raise OpenCodeSetupError(
            f"Invalid OpenCode model pairing: {provider_id}/{model_id} is not available."
            f"{_hints(suggestions, free_models)} Change OpenCode Model in /settings."
        )
    if not _tool_capable(model):
        suggestions = _model_references(providers, defaults, provider_id=provider_id)
        raise OpenCodeSetupError(
            f"OpenCode model {provider_id}/{model_id} does not support tool calling, which RAE requires."
            f"{_hints(suggestions, free_models)}"
        )
    if model_info is not None:
        model_info.update(model)
    return provider_id, model_id


def _hints(suggestions: list[str], free_models: list[str]) -> str:
    free = [model for model in free_models if model not in suggestions]
    tried = f" Try: {', '.join(suggestions)}." if suggestions else ""
    return tried + (f" Free options currently available: {', '.join(free)}." if free else "")
