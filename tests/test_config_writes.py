"""Settings writes when another process holds the lock."""

import json
import multiprocessing
import os
from contextlib import nullcontext
from unittest.mock import patch

from reverse_api.config import ConfigManager
from reverse_api.system import processes


def test_a_session_choice_stays_local_until_explicitly_saved(config_path):
    manager = ConfigManager(config_path)
    config_path.write_text('{"isolated": true}', encoding="utf-8")
    with patch.object(processes, "held_lock", return_value=nullcontext(False)):
        manager.update({"sdk": "codex", "isolated": False})
    manager.load()
    assert manager.get("sdk") == "codex" and manager.get("isolated") is True
    manager.save()
    assert ConfigManager(config_path).get("sdk") == "claude"

    manager.set("sdk", "opencode")
    assert ConfigManager(config_path).get("sdk") == "opencode"
    ConfigManager(config_path).set("sdk", "cursor")
    manager.load()
    assert manager.get("sdk") == "cursor"


def _enable_isolation(path, ready, release):
    replace = os.replace

    def pause_before_replace(source, target):
        ready.set()
        assert release.wait(10)
        replace(source, target)

    with patch.object(os, "replace", pause_before_replace):
        ConfigManager(path).set("isolated", True)


def test_two_processes_keep_isolation_and_the_other_setting(config_path, monkeypatch):
    config_path.write_text('{"isolated": false}', encoding="utf-8")
    preferences = ConfigManager(config_path)
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    writer = ctx.Process(target=_enable_isolation, args=(config_path, ready, release))
    try_lock = processes.try_lock

    def observe_contention(handle):
        acquired = try_lock(handle)
        if not acquired:
            release.set()
        return acquired

    monkeypatch.setattr(processes, "try_lock", observe_contention)
    writer.start()
    try:
        assert ready.wait(15)
        preferences.set("claude_effort", "high")
        assert release.is_set()
    finally:
        release.set()
        writer.join(15)
        if writer.is_alive():
            writer.kill()
            writer.join()

    assert writer.exitcode == 0
    assert json.loads(config_path.read_text(encoding="utf-8")) == {"isolated": True, "claude_effort": "high"}
