from pathlib import Path
from .models import ArtifactSpec, BuildPlanItem, Domain


def plan_artifact(root: Path, spec: ArtifactSpec) -> BuildPlanItem:
    target = root / spec.name
    exists = target.exists()

    if not exists:
        return BuildPlanItem(spec, False, "skip_missing", [])

    if spec.name == "scale_kernel.cpp":
        cmd = ["g++", "-O2", "-Wall", "-Wextra", str(target), "-o", "build/scale_kernel"]
        return BuildPlanItem(spec, True, "compile_cpp", cmd)

    if spec.name == "uinput_server.cpp":
        cmd = ["g++", "-O2", "-Wall", "-Wextra", str(target), "-o", "build/uinput_server"]
        return BuildPlanItem(spec, True, "compile_cpp", cmd)

    if spec.domain == Domain.SERVICES_MCP_UI and spec.name.endswith(".py"):
        return BuildPlanItem(spec, True, "syntax_check", ["python3", "-m", "py_compile", str(target)])

    if spec.domain in (Domain.AUDIT_SCRIPTS, Domain.NATIVE_ARM) and spec.name.endswith(".sh"):
        return BuildPlanItem(spec, True, "shell_check", ["sh", "-n", str(target)])

    if spec.domain == Domain.ROOTFS_IMAGE:
        return BuildPlanItem(spec, True, "checksum_only", ["sha256sum", str(target)])

    return BuildPlanItem(spec, True, "inventory_only", [])
