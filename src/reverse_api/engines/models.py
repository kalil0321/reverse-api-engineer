"""The models the CLI and the session offer: Claude's choices for --model, and OpenCode's live catalog for the settings."""

from __future__ import annotations

import re
from typing import Any

import click

from ..runs import context
from ..ui.terminal import RETIRED_MODEL_IDS, get_model_choices
from .registry import sdk_for


class ModelChoice(click.Choice):
    """The models in the pickers, which help lists, and any other Claude id: Claude says itself when it does not have one.

    These are Claude's: with another sdk configured, the value is that sdk's own model id, such as a Codex model.
    """

    def __init__(self) -> None:
        self.current = [c["value"] for c in get_model_choices()]
        super().__init__(self.current + RETIRED_MODEL_IDS)

    def get_metavar(self, *args: Any, **kwargs: Any) -> str:
        return "[" + "|".join(self.current) + "]"

    def convert(self, value: Any, param: Any, ctx: Any) -> Any:
        if str(context.config_manager.get("sdk", "claude") or "claude").lower() != "claude":
            return value
        # --isolated is eager, so it is known here: an isolated run's model is a local one, which its policy checks.
        from ..isolation import policy as isolation

        try:
            if isolation.current(bool(ctx is not None and ctx.params.get("isolated"))).enabled:
                return value
        except isolation.IsolationError:
            return value  # the command refuses the run, with the reason
        if isinstance(value, str) and re.fullmatch(r"claude-[a-z0-9.-]+(?:\[1m\])?", value):
            return value
        return super().convert(value, param, ctx)


def default_model_for_configured_sdk(sdk: str | None = None) -> str:
    """The configured model of ``sdk``, else of the configured SDK. Empty for Codex: it picks the account's default."""
    # Exact names, as sdk_for reads them: "AGY" runs on Claude, so it must not take agy's model.
    return sdk_for(str(sdk or context.config_manager.get("sdk", "claude") or "claude")).configured_model(context.config_manager)


# A server that just started lists its slower providers' models over its first seconds.
_CATALOG_WAIT = 15.0  # at most this long after the start
_CATALOG_SETTLE = 3.0  # until no model was added for this long
_CATALOG_POLL = 1.0


async def load_opencode_catalog() -> dict:
    """Start or reuse OpenCode and load its live provider/model catalog."""
    import asyncio

    from .opencode.catalog import get_opencode_model_catalog
    from .opencode.client import opencode_client, opencode_location
    from .opencode.server import ensure_opencode_server
    from .opencode.settings import opencode_base_url

    base_url = opencode_base_url()
    location = opencode_location(base_url)
    async with opencode_client(base_url, 120.0) as client:
        # Reading the catalog takes the server as it runs: a run may be using it with its own provider settings.
        status = await ensure_opencode_server(client, base_url=base_url)
        catalog = await get_opencode_model_catalog(client, location)
        # The latest list is the one kept: a model can also change, its tools found after it was listed.
        loop = asyncio.get_running_loop()
        deadline, last_growth = loop.time() + _CATALOG_WAIT, loop.time()
        while status.started and loop.time() < deadline and loop.time() - last_growth < _CATALOG_SETTLE:
            await asyncio.sleep(_CATALOG_POLL)
            later = await get_opencode_model_catalog(client, location, wait=0)
            if _model_count(later) > _model_count(catalog):
                last_growth = loop.time()
            catalog = later
        return catalog


def _model_count(catalog: dict) -> int:
    return sum(len(p.get("models") or {}) for p in catalog.get("providers", []) if isinstance(p, dict))


def opencode_provider_choices(catalog: dict, local: bool = True) -> list[tuple[str, str]]:
    """(provider id, title) for each provider with a tool-capable model, plus ollama for this machine's models when the
    server runs on it too: a server on another machine offers only the Ollama models it reaches."""
    from .opencode.catalog import opencode_model_is_selectable

    choices = []
    for provider in catalog.get("providers", []):
        if not isinstance(provider, dict):
            continue
        models = provider.get("models")
        if not (provider.get("id") and isinstance(models, dict) and any(opencode_model_is_selectable(m) for m in models.values())):
            continue
        provider_id, name = str(provider["id"]), str(provider.get("name") or "")
        choices.append((provider_id, f"{provider_id} — {name}" if name and name != provider_id else provider_id))
    if local and "ollama" not in {provider_id for provider_id, _ in choices}:
        choices.append(("ollama", "ollama — installed local models"))
    return choices


def opencode_model_choices(catalog: dict, provider_id: str, current_model: str = "") -> list[tuple[str, str]]:
    """(model id, title) for a provider's tool-capable models, the current and default ones first."""
    from .opencode.catalog import opencode_model_is_free, opencode_model_is_selectable

    provider = next((p for p in catalog.get("providers", []) if isinstance(p, dict) and p.get("id") == provider_id), {})
    raw_models, raw_defaults = provider.get("models"), catalog.get("default")
    models: dict[str, Any] = raw_models if isinstance(raw_models, dict) else {}
    defaults: dict[str, Any] = raw_defaults if isinstance(raw_defaults, dict) else {}
    default_model = str(defaults.get(provider_id) or "")
    selectable = [str(m) for m, model in models.items() if opencode_model_is_selectable(model)]
    model_ids = sorted(selectable, key=lambda m: (m not in {current_model, default_model}, m))
    choices = []
    for model_id in model_ids:
        model = models[model_id]
        name = str(model.get("name") or "")
        title = f"{model_id} — {name}" if name and name != model_id else model_id
        markers = (["free"] if opencode_model_is_free(provider_id, model_id, model) else []) + (["default"] if model_id == default_model else [])
        choices.append((model_id, title + (f"  ({', '.join(markers)})" if markers else "")))
    return choices
