from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class Domain(str, Enum):
    NATIVE_ARM = "native_arm"
    ANDROID_INPUT = "android_input"
    ROOTFS_IMAGE = "rootfs_image"
    SERVICES_MCP_UI = "services_mcp_ui"
    AUDIT_SCRIPTS = "audit_scripts"
    PROJECT_SKILLS = "project_skills"
    ARTIFACTS_LOGS = "artifacts_logs"
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class ArtifactSpec:
    name: str
    domain: Domain
    is_dir: bool = False
    build_cmd: list[str] = field(default_factory=list)
    notes: str = ""


@dataclass
class BuildPlanItem:
    artifact: ArtifactSpec
    exists: bool
    action: str
    command: list[str]
