from .models import ArtifactSpec, Domain

ARTIFACTS: tuple[ArtifactSpec, ...] = (
    # Nativo / C++ / Kernel / ARM
    ArtifactSpec("scale_kernel.cpp", Domain.NATIVE_ARM, notes="Fuente C++ de cómputo/escala"),
    ArtifactSpec("uinput_server.cpp", Domain.NATIVE_ARM, notes="Servidor de entrada en C++"),
    ArtifactSpec("uinput_server", Domain.NATIVE_ARM, notes="Binario o objetivo asociado a uinput"),
    ArtifactSpec("softplc.py", Domain.NATIVE_ARM, notes="Lógica PLC en Python"),
    ArtifactSpec("softplc.sh", Domain.NATIVE_ARM, notes="Wrapper de ejecución PLC"),
    ArtifactSpec("make", Domain.NATIVE_ARM, notes="Makefile o utilidad de construcción"),
    ArtifactSpec("test_wrapper.sh", Domain.NATIVE_ARM, notes="Arnés de pruebas"),

    # Android / Termux / Shizuku
    ArtifactSpec("AndroidManifest.xml", Domain.ANDROID_INPUT),
    ArtifactSpec("ScaleBridge.kt", Domain.ANDROID_INPUT, notes="Puente Kotlin"),
    ArtifactSpec("rish", Domain.ANDROID_INPUT),
    ArtifactSpec("rish_shizuku.dex", Domain.ANDROID_INPUT),
    ArtifactSpec("adb_inventory.sh", Domain.ANDROID_INPUT),

    # Rootfs / Kali / NetHunter
    ArtifactSpec("kali-arm64", Domain.ROOTFS_IMAGE, is_dir=True),
    ArtifactSpec("kali-nethunter-rootfs-full-arm64.tar.xz", Domain.ROOTFS_IMAGE),
    ArtifactSpec("kali-nethunter-rootfs-minimal-arm64.tar.xz", Domain.ROOTFS_IMAGE),
    ArtifactSpec("install-nethunter-termux", Domain.ROOTFS_IMAGE),

    # Servicios / MCP / UI / Reverse API
    ArtifactSpec("em_sonify_mcp.sh", Domain.SERVICES_MCP_UI),
    ArtifactSpec("em_sonify_mcp_server.py", Domain.SERVICES_MCP_UI),
    ArtifactSpec("nexus_ui.py", Domain.SERVICES_MCP_UI),
    ArtifactSpec("reverse-api-engineer", Domain.SERVICES_MCP_UI, is_dir=True),
    ArtifactSpec("sonify_wifi_scan.json", Domain.SERVICES_MCP_UI),

    # Auditoría / Inventario / Utilidades
    ArtifactSpec("audit_suid_sgid.sh", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("ncstatuscheck", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("globalhackmap", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("hotd0g", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("nukerat", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("rea", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("rscode", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("scorecard", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("sentinela", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("agent", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("jan", Domain.AUDIT_SCRIPTS),
    ArtifactSpec("johnny", Domain.AUDIT_SCRIPTS),

    # Skills / Flujos / Corridas
    ArtifactSpec("BMAD-METHOD", Domain.PROJECT_SKILLS, is_dir=True),
    ArtifactSpec("skills", Domain.PROJECT_SKILLS, is_dir=True),
    ArtifactSpec("skills-lock.json", Domain.PROJECT_SKILLS),
    ArtifactSpec("runs", Domain.PROJECT_SKILLS, is_dir=True),

    # Artefactos y reportes
    ArtifactSpec("summary.json", Domain.ARTIFACTS_LOGS),
    ArtifactSpec("summary.tsv", Domain.ARTIFACTS_LOGS),
)
