"""rae installed without Anthropic's claude-agent-sdk."""

import subprocess
import sys

IMPORTS = """
import importlib, pkgutil, sys

class Absent:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] == "claude_agent_sdk":
            raise ModuleNotFoundError(name=name)

sys.meta_path.insert(0, Absent())
import reverse_api

for module in pkgutil.walk_packages(reverse_api.__path__, "reverse_api."):
    if module.name.endswith("__main__"):
        continue
    try:
        importlib.import_module(module.name)
    except ModuleNotFoundError as e:
        if (e.name or "").startswith("claude_agent_sdk"):
            print(module.name)
"""


def test_only_the_claude_engine_imports_it():
    done = subprocess.run([sys.executable, "-c", IMPORTS], capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    need_it = done.stdout.split()
    assert need_it and all(name.startswith("reverse_api.engines.claude.") for name in need_it), need_it
