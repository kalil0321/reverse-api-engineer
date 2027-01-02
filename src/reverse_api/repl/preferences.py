"""The settings menu of a session, and the pickers of each backend's models."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..browser.chrome import INVALID_BROWSER_URL, is_browser_url
from ..engines import effort
from ..engines import models as model_choices
from ..engines.registry import sdk_for
from ..inputs import setting_problem
from ..runs import context
from ..system.installation import by_hand
from . import settings
from .state import Picker

if TYPE_CHECKING:
    from .app import Session


class Preferences:
    """Opens the settings menu and saves what is picked in it."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def open_settings(self, at: str | None = None) -> None:
        """Every setting with its value; enter changes the highlighted one and comes back here."""
        cfg = context.config_manager
        items = [(key, label, settings.shown(cfg, key)) for key, label, _ in settings.SETTINGS]
        index = next((i for i, (key, _, _) in enumerate(items) if key == at), 0)
        title = "settings · enter changes one, esc closes"
        self.session.st.picker = Picker(title, items, None, self.change_setting, index, search=True, hint="type to filter")
        self.session.invalidate()

    def change_setting(self, key: str | None) -> None:
        if key is None:
            return
        cfg, kind, label = context.config_manager, settings.KINDS[key], settings.LABELS[key]

        def picked(value: str | None) -> None:
            if key == "chrome_browser_url" and value and not is_browser_url(value):
                self.session.view.notice(f"not saved: {INVALID_BROWSER_URL}")
            elif value and (problem := setting_problem(key, value)):
                self.session.view.notice(f"not saved: {label} {problem}")
            elif value is not None:
                # "" clears the setting, not sets it: the default folder or app, the Hermes or agy default model, auto-connect.
                cleared = ("output_dir", "hermes_model", "agy_model", "chrome_browser_url", "editor")
                self.save_setting(key, None if key in cleared and not value else value)
            self.open_settings(key)

        if kind == "toggle":
            self.save_setting(key, settings.shown(cfg, key) != "on")
            self.open_settings(key)
        elif kind == "choice":
            from ..ui.terminal import get_model_choices

            current = cfg.get(key)
            items = settings.choices(key, get_model_choices(), current)
            index = next((i for i, (value, _, _) in enumerate(items) if value == current), 0)
            self.session.st.picker = Picker(label, items, current, picked, index, search=True, hint="type to filter")
        elif kind == "text":
            items = list(settings.SUGGESTIONS.get(key, ()))
            hint = {
                "output_dir": "type a path, or pick the default below",
                "chrome_browser_url": "type a Chrome DevTools address, e.g. http://127.0.0.1:9222, or pick auto-connect",
            }.get(key, "type a model id, or pick one below")
            current = cfg.get(key) or ""
            if current and current not in [value for value, _, _ in items]:
                items.insert(0, (current, current, "current"))
            index = next((i for i, (value, _, _) in enumerate(items) if value == current), 0)
            self.session.st.picker = Picker(label, items, current, picked, index, typed=True, hint=hint)
        elif key == "codex_model":
            self.pick_codex_model()
        elif key == "codex_effort":
            self.pick_codex_effort(key)
        else:
            self.pick_opencode()

    def save_setting(self, key: str, value: Any, values: dict[str, Any] | None = None) -> None:
        """Saves a setting, or the config ``values`` behind it, and notes the change in the conversation."""
        cfg = context.config_manager
        values = values or {key: value}
        old = settings.shown(cfg, key)
        if key == "hide_credentials":
            from ..privacy import run as privacy

            privacy.choose(False)  # from here on the setting decides, not --show-credentials
        elif key not in effort.SETTINGS.values() and all(cfg.get(k) == v for k, v in values.items()):
            return
        cfg.update(values)
        self.reload_settings()
        later = self.session.st.run_open and key != "editor"
        self.session.view.event(settings.LABELS[key], old, settings.shown(cfg, key), "from the next run" if later else "")
        if key in ("claude_code_model", "sdk"):
            self.session.menus.fit_effort()
        if key == "sdk" and not (chosen := sdk_for(value)).installed:
            then = f"rae {'installs it' if chosen.name == 'claude' else 'asks to install it'} the next time it opens"
            self.session.view.notice(f"{chosen.name} needs {chosen.package}, {chosen.brings} · {by_hand(chosen.name, str(chosen.package)) or then}")
        if key == "agent_provider" and value in settings.NOTES:
            self.session.view.notice(settings.NOTES[value])

    def loading(self, title: str, key: str | None = "opencode") -> Picker:
        """A list that only says something loads, so typing meanwhile is not sent as a prompt.

        esc goes back to the settings at ``key``, or with no key, back to the conversation.
        """

        def picked(value: str | None) -> None:
            if value is None:
                if key:
                    self.open_settings(key)
            else:
                self.session.st.picker = p  # enter while loading: keep waiting

        p = Picker(title, [("", "loading…", "")], None, picked)
        self.session.st.picker = p
        self.session.invalidate()
        return p

    def when_loaded(self, p: Picker, then: Callable[[], None]) -> None:
        """From a loading thread: go on only while its loading list is open; esc gave up on it otherwise."""

        def go() -> None:
            if self.session.st.picker is p:
                self.session.buf.reset()  # what was typed while it loaded would filter the list that replaces it
                then()

        self.session.call_soon(go)

    def settings_failed(self, message: str, key: str | None = "opencode") -> None:
        """Says why a list could not load and leaves its loading list: for the settings at ``key``, else closed."""
        self.session.view.notice(message)
        if key:
            self.open_settings(key)
        else:
            self.session.st.picker = None
            self.session.invalidate()

    def pick_opencode(self) -> None:
        """OpenCode's providers and models come from its server, which may have to start first."""
        p = self.loading("opencode provider · starting opencode and reading its models")

        def load() -> None:
            try:
                catalog = asyncio.run(model_choices.load_opencode_catalog())
            except Exception as exc:  # noqa: BLE001  # shown in the conversation, the settings stay open
                message = f"could not load opencode models: {exc}"
                self.when_loaded(p, lambda: self.settings_failed(message))
                return
            self.when_loaded(p, lambda: self.pick_opencode_provider(catalog))

        threading.Thread(target=load, name="rae-opencode-catalog", daemon=True).start()

    def pick_opencode_provider(self, catalog: dict[str, Any]) -> None:
        from ..engines.opencode.settings import opencode_base_url
        from ..engines.opencode.urls import is_local_url

        cfg = context.config_manager
        # A server on another machine runs its own Ollama: its catalog says which models, not this machine.
        local = is_local_url(opencode_base_url())
        items = [(provider_id, title, "") for provider_id, title in model_choices.opencode_provider_choices(catalog, local)]

        def picked(provider_id: str | None) -> None:
            if provider_id is None:
                self.open_settings("opencode")
            elif provider_id == "ollama" and local:
                self.pick_ollama_model()
            else:
                self.pick_opencode_model(catalog, provider_id)

        current = cfg.get("opencode_provider")
        index = next((i for i, (value, _, _) in enumerate(items) if value == current), 0)
        self.session.st.picker = Picker("opencode provider", items, current, picked, index, search=True, hint="type to filter")
        self.session.invalidate()

    def pick_opencode_model(self, catalog: dict[str, Any], provider_id: str) -> None:
        cfg = context.config_manager
        current = cfg.get("opencode_model") if cfg.get("opencode_provider") == provider_id else ""
        items = [(model_id, title, "") for model_id, title in model_choices.opencode_model_choices(catalog, provider_id, current or "")]
        default = str((catalog.get("default") or {}).get(provider_id) or "") if isinstance(catalog.get("default"), dict) else ""
        ids = [model_id for model_id, _, _ in items]
        index = ids.index(current) if current in ids else ids.index(default) if default in ids else 0  # enter keeps what is set
        save = lambda model_id: self.save_opencode(provider_id, model_id)  # noqa: E731
        self.session.st.picker = Picker(f"{provider_id} model", items, current, save, index, search=True, hint="type to filter")
        self.session.invalidate()

    def pick_ollama_model(self) -> None:
        p = self.loading("ollama model · looking for installed models")

        def load() -> None:
            from ..engines.ollama.runtime import ensure_ollama_models

            try:
                models = asyncio.run(ensure_ollama_models()).compatible_models
            except Exception as exc:  # noqa: BLE001  # shown in the conversation, the settings stay open
                message = f"ollama: {exc}"
                self.when_loaded(p, lambda: self.settings_failed(message))
                return
            if not models:
                none = "no installed ollama model supports tools with at least 64k context · pull one, then retry"
                self.when_loaded(p, lambda: self.settings_failed(none))
                return
            items = [(m.name, m.name, f"{m.parameter_size or '?'} · {m.context_length // 1024}k context") for m in models]
            current = context.config_manager.get("opencode_model")

            def show() -> None:
                save = lambda name: self.save_opencode("ollama", name)  # noqa: E731
                self.session.st.picker = Picker("ollama model", items, current, save, search=True, hint="type to filter")
                self.session.invalidate()

            self.when_loaded(p, show)

        threading.Thread(target=load, name="rae-ollama-models", daemon=True).start()

    def with_codex_models(self, title: str, key: str | None, then: Callable[[list[Any]], None]) -> None:
        """Codex's models are the signed-in account's, which Codex has to start to read."""
        p = self.loading(f"{title} · starting codex and reading its models", key)

        def load() -> None:
            from ..engines.codex.engineer import codex_models

            try:
                models = asyncio.run(codex_models(context.config_manager.get("codex_home")))
            except Exception as exc:  # noqa: BLE001  # shown in the conversation, the settings stay open
                message = f"could not load codex models: {exc}"
                self.when_loaded(p, lambda: self.settings_failed(message, key))
                return
            self.when_loaded(p, lambda: then(models))

        threading.Thread(target=load, name="rae-codex-models", daemon=True).start()

    def pick_codex_model(self) -> None:
        cfg = context.config_manager

        def show(models: list[Any]) -> None:
            default = next((m.name for m in models if m.is_default), "")
            # "" is Codex's default, which follows the account rather than a model rae saved.
            items = [("", "default", default), *((m.model, m.model, m.name) for m in models)]
            current = cfg.get("codex_model") or ""
            if current and current not in [m.model for m in models]:
                items.insert(1, (current, current, "current"))

            def picked(model: str | None) -> None:
                if model is not None:
                    chosen = next((m for m in models if (m.model == model if model else m.is_default)), None)
                    level = cfg.get("codex_effort")
                    if level and chosen is not None and level not in [e for e, _ in chosen.efforts]:
                        effort.choose("codex", None)
                        self.session.st.codex_effort = None
                        self.session.view.notice(f"codex effort back to default · {chosen.model} offers no {level}")
                    self.save_setting("codex_model", model or None)
                self.open_settings("codex_model")

            index = next((i for i, (value, _, _) in enumerate(items) if value == current), 0)
            self.session.st.picker = Picker("codex model", items, current, picked, index, search=True, hint="type to filter")
            self.session.invalidate()

        self.with_codex_models("codex model", "codex_model", show)

    def pick_codex_effort(self, key: str | None = None) -> None:
        """The efforts the Codex model offers; from /settings with ``key``, else from /effort."""
        cfg = context.config_manager

        def show(models: list[Any]) -> None:
            model = cfg.get("codex_model")
            chosen = next((m for m in models if (m.model == model if model else m.is_default)), None)
            efforts = chosen.efforts if chosen else ()
            items = [("", "default", chosen.default_effort if chosen else "the model's own"), *((e, e, note) for e, note in efforts)]
            current = cfg.get("codex_effort") or ""
            if current and current not in [e for e, _ in efforts]:
                items.insert(1, (current, current, "current"))

            def picked(effort: str | None) -> None:
                if effort is not None:
                    self.save_setting("codex_effort", effort or None)
                if key:
                    self.open_settings(key)

            index = next((i for i, (value, _, _) in enumerate(items) if value == current), 0)
            title = f"how hard {chosen.model if chosen else model or 'the model'} thinks"
            self.session.st.picker = Picker(title, items, current, picked, index)
            self.session.invalidate()

        self.with_codex_models("codex effort", key, show)

    def save_opencode(self, provider_id: str, model_id: str | None) -> None:
        if model_id:
            self.save_setting("opencode", None, {"opencode_provider": provider_id, "opencode_model": model_id})
        self.open_settings("opencode")

    def reload_settings(self) -> None:
        cfg = context.config_manager
        cfg.load()
        self.session.st.sdk = cfg.get("sdk", "claude")
        self.session.st.model = model_choices.default_model_for_configured_sdk(self.session.st.sdk)
        self.session.st.effort = cfg.get("claude_effort")
        self.session.st.codex_effort = cfg.get("codex_effort")
