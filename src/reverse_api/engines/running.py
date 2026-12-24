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
        """Shell-quote a path for the platform's default shell.

        shlex.quote is POSIX-only: cmd.exe/PowerShell pass its single quotes
        through literally, so a spaced Windows path would break apart.
        list2cmdline applies the double-quoting rules cmd.exe/CreateProcess
        parse. Known boundary: PowerShell still expands `$` and backtick
        inside double quotes, and no quoting satisfies cmd.exe and PowerShell
        simultaneously for such paths — cmd-safe is the chosen baseline, and
        paths whose components contain `$`/backtick are not supported on
        Windows.
        """
        if sys.platform == "win32":
            return subprocess.list2cmdline([str(path)])
        return shlex.quote(str(path))

    def command(self) -> str:
        """Return the command to run the generated client."""
        if self.engineer.output_language == "java":
            # Unlike python/node/npx (which happily take a plain relative
            # filename regardless of the agent's actual cwd, scripts_dir.
            # parent.parent — see analyze_and_generate's ClaudeAgentOptions),
            # Maven hard-fails immediately if invoked from a directory with
            # no pom.xml, no upward search. -f points it straight at the
            # right project file regardless of cwd, rather than relying on
            # the agent to cd there itself first. shlex.quote(), not manual
            # double-quoting — output_dir (and so scripts_dir) isn't
            # guaranteed free of shell metacharacters, and naive f'"{path}"'
            # still lets $()/backticks expand inside double quotes.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing -f at the wrong, doubly-nested location.
            # exec:exec (spawn a real java process), not exec:java —
            # exec:java invokes main() reflectively in-process, which fails
            # on the package-private ApiClient class the Java partial
            # requires ("symbolic reference class is not accessible").
            pom = self.quoted(str(self.engineer.scripts_dir.resolve() / "pom.xml"))
            return f"mvn -q -f {pom} compile exec:exec"
        if self.engineer.output_language == "csharp":
            # Unlike python/node/npx (which happily take a plain relative
            # filename regardless of the agent's actual cwd, scripts_dir.
            # parent.parent — see analyze_and_generate's ClaudeAgentOptions),
            # a bare `dotnet run` only looks for a project file in the
            # current directory. --project points it straight at this run's
            # own .csproj regardless of cwd, rather than relying on the
            # agent to cd there itself first. shlex.quote(), not manual
            # double-quoting — output_dir (and so scripts_dir) isn't
            # guaranteed free of shell metacharacters, and naive f'"{path}"'
            # still lets $()/backticks expand inside double quotes.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing --project at the wrong, doubly-nested location.
            csproj = self.quoted(str(self.engineer.scripts_dir.resolve() / "ApiClient.csproj"))
            return f"dotnet run --project {csproj}"
        if self.engineer.output_language == "php":
            # Full path, not a bare relative "php api_client.php": the
            # agent's cwd for the whole session is scripts_dir.parent.parent
            # (see analyze_and_generate's ClaudeAgentOptions), not
            # scripts_dir itself where the script is actually saved. python/
            # node/npx get away with a bare relative filename here since
            # this is already how they're shipped and evidently work in
            # practice, but there's no reason to leave a new language
            # exposed to the same ambiguity when it's this cheap to remove.
            # shlex.quote(), not manual double-quoting — output_dir (and so
            # scripts_dir) isn't guaranteed free of shell metacharacters,
            # and naive f'"{path}"' still lets $()/backticks expand inside
            # double quotes (confirmed live: shlex.quote handles this, plain
            # double-quoting doesn't).
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing this command at the wrong, doubly-nested location.
            path = self.quoted(str(self.engineer.scripts_dir.resolve() / self.engineer._get_client_filename()))
            return f"php {path}"
        if self.engineer.output_language == "ruby":
            # Full path, not a bare relative "ruby api_client.rb": the
            # agent's cwd for the whole session is scripts_dir.parent.parent
            # (see analyze_and_generate's ClaudeAgentOptions), not
            # scripts_dir itself where the script is actually saved — the
            # same working-directory ambiguity fixed for Go/Java/C#/PHP.
            # shlex.quote (not manual double-quoting) so shell metacharacters
            # in the path can't be interpreted as command substitution.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing this command at the wrong, doubly-nested location.
            path = self.quoted(str(self.engineer.scripts_dir.resolve() / self.engineer._get_client_filename()))
            return f"ruby {path}"
        if self.engineer.output_language == "c":
            # Unlike every other language here, C needs an explicit compile
            # step before it can run at all — one shell command chains
            # both. Full paths throughout, not bare relative filenames: the
            # agent's cwd for the whole session is scripts_dir.parent.parent
            # (see analyze_and_generate's ClaudeAgentOptions), not
            # scripts_dir where the source/output actually live.
            # shlex.quote (not manual double-quoting) so shell metacharacters
            # in any of these three paths can't be interpreted as command
            # substitution. .resolve(): a relative --output-dir would
            # otherwise be re-interpreted against the agent's cwd (scripts_
            # dir.parent.parent) instead of the original cwd it was relative
            # to, pointing all three at the wrong, doubly-nested location.
            resolved = self.engineer.scripts_dir.resolve()
            source = self.quoted(str(resolved / self.engineer._get_client_filename()))
            cjson = self.quoted(str(resolved / "cJSON.c"))
            binary = self.quoted(str(resolved / "api_client"))
            return f"cc {source} {cjson} -lcurl -o {binary} && {binary}"
        if self.engineer.output_language == "powershell":
            # Unlike python/node/npx (which happily take a plain relative
            # filename regardless of the agent's actual cwd, scripts_dir.
            # parent.parent — see analyze_and_generate's ClaudeAgentOptions),
            # the module itself (api_client.psm1) isn't runnable — the
            # command targets the fixed companion Example.ps1, which Imports
            # the module and calls its exported functions, the same
            # project-file indirection used for Java's pom.xml and C#'s
            # csproj. shlex.quote()-equivalent via quoted(), not manual
            # double-quoting — output_dir (and so scripts_dir) isn't
            # guaranteed free of shell metacharacters, and naive f'"{path}"'
            # still lets $()/backticks expand inside double quotes.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing -File at the wrong, doubly-nested location.
            example = self.quoted(str(self.engineer.scripts_dir.resolve() / "Example.ps1"))
            return f"pwsh -NoProfile -File {example}"
        return {
            "python": "python api_client.py",
            "javascript": "node api_client.js",
            "typescript": "npx tsx api_client.ts",
            "go": "go run api_client.go",
        }.get(self.engineer.output_language, "python api_client.py")
