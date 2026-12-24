"""The command that runs a generated client, for each language and shell."""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .base import BaseEngineer


class RunCommand:
    """Writes the command the agent tests its client with."""

    def __init__(self, engineer: BaseEngineer) -> None:
        self.engineer = engineer

    @staticmethod
    def quoted(path: str | Path) -> str:
        """The path quoted for the platform's shell. On Windows, cmd.exe's rules: a path holding `$` or a backtick
        is not supported there, since PowerShell expands both inside double quotes."""
        if sys.platform == "win32":
            return subprocess.list2cmdline([str(path)])
        return shlex.quote(str(path))

    def command(self) -> str:
        """The command for the run's language. The agent works outside the client's folder, so every language that
        needs a project file or a compiler gets full paths."""
        folder = self.engineer.scripts_dir.resolve()

        def at(name: str) -> str:
            return self.quoted(folder / name)

        match self.engineer.output_language:
            case "java":
                # exec:exec starts a real java process: exec:java cannot reach the package-private ApiClient class.
                return f"mvn -q -f {at('pom.xml')} compile exec:exec"
            case "csharp":
                return f"dotnet run --project {at('ApiClient.csproj')}"
            case "php":
                return f"php {at(self.engineer._get_client_filename())}"
            case "ruby":
                return f"ruby {at(self.engineer._get_client_filename())}"
            case "c":
                binary = at("api_client")
                return f"cc {at(self.engineer._get_client_filename())} {at('cJSON.c')} -lcurl -o {binary} && {binary}"
            case "powershell":
                # The client is a module, which cannot run by itself: Example.ps1 imports and calls it.
                return f"pwsh -NoProfile -File {at('Example.ps1')}"
            case "javascript":
                return "node api_client.js"
            case "typescript":
                return "npx tsx api_client.ts"
            case "go":
                return "go run api_client.go"
            case _:
                return "python api_client.py"
