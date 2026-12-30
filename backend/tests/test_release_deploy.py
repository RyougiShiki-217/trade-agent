"""Verification tests for GitHub Actions release workflow, systemd unit, and deploy scripts."""

from __future__ import annotations

import os
import stat
import subprocess
import tarfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_shell_scripts_syntax_and_systemd_template() -> None:
    scripts = [
        PROJECT_ROOT / "start.sh",
        PROJECT_ROOT / "stop.sh",
        PROJECT_ROOT / "deploy" / "install.sh",
        PROJECT_ROOT / "deploy" / "upgrade.sh",
    ]
    for s in scripts:
        assert s.is_file(), f"Missing script: {s}"
        proc = subprocess.run(["bash", "-n", str(s)], capture_output=True, text=True)
        assert proc.returncode == 0, f"bash -n failed for {s}: {proc.stderr}"
        mode = s.stat().st_mode
        assert mode & stat.S_IXUSR, f"Script is not executable: {s}"

    unit_file = PROJECT_ROOT / "deploy" / "trade-agent.service"
    unit_text = unit_file.read_text(encoding="utf-8")
    assert "TimeoutStopSec=infinity" in unit_text
    assert "KillMode=process" in unit_text
    assert "KillSignal=SIGTERM" in unit_text
    assert "Restart=on-failure" in unit_text
    assert "-m app.main" in unit_text
    assert "XDG_RUNTIME_DIR=/run/user/__RUN_UID__" in unit_text
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/__RUN_UID__/bus" in unit_text
    assert "XDG_CONFIG_HOME=__RUN_HOME__/.config" in unit_text
    assert "USER=__RUN_USER__" in unit_text

    install_text = (PROJECT_ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert "SUDO_USER" in install_text
    assert "__RUN_UID__" in install_text
    assert "enable-linger" in install_text

    wf_file = PROJECT_ROOT / ".github" / "workflows" / "release.yml"
    wf_text = wf_file.read_text(encoding="utf-8")
    assert "bun run build" in wf_text
    assert "pytest" in wf_text
    assert "trade-agent-bundle.tar.gz" in wf_text
    assert "sha256sum" in wf_text
    assert "contents: write" in wf_text


def test_upgrade_script_preserves_data_and_env_from_local_bundle(tmp_path: Path) -> None:
    # 1. Build a realistic pre-built release bundle tarball
    bundle_src = tmp_path / "bundle_src"
    (bundle_src / "backend" / "app").mkdir(parents=True)
    (bundle_src / "frontend" / "dist").mkdir(parents=True)
    (bundle_src / "deploy").mkdir(parents=True)

    (bundle_src / "backend" / "app" / "main.py").write_text("# new main v2\n", encoding="utf-8")
    (bundle_src / "backend" / "pyproject.toml").write_text("[project]\nname='trade-agent'\n", encoding="utf-8")
    (bundle_src / "frontend" / "dist" / "index.html").write_text("<html>NEW_SPA_V2</html>", encoding="utf-8")
    (bundle_src / "start.sh").write_text("#!/usr/bin/env bash\necho start-v2\n", encoding="utf-8")
    (bundle_src / "stop.sh").write_text("#!/usr/bin/env bash\necho stop-v2\n", encoding="utf-8")
    (bundle_src / "deploy" / "install.sh").write_text("#!/usr/bin/env bash\necho install-v2\n", encoding="utf-8")
    (bundle_src / "deploy" / "upgrade.sh").write_text(
        (PROJECT_ROOT / "deploy" / "upgrade.sh").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (bundle_src / "VERSION").write_text("tag=v0.2.0\ncommit=abc1234\n", encoding="utf-8")

    tar_path = tmp_path / "trade-agent-bundle.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for item in bundle_src.iterdir():
            tf.add(item, arcname=item.name)

    # 2. Prepare existing install_dir with sensitive data/ and .env
    install_dir = tmp_path / "opt_trade_agent"
    (install_dir / "data").mkdir(parents=True)
    (install_dir / "backend" / "app").mkdir(parents=True)
    (install_dir / "frontend" / "dist").mkdir(parents=True)

    db_bytes = b"SQLITE_REAL_DB_CONTENT_123456"
    key_bytes = b"MASTER_FERNET_KEY_BYTES_999"
    env_text = "BINANCE_PROXY=http://127.0.0.1:7890\n"

    (install_dir / "data" / "trade_agent.db").write_bytes(db_bytes)
    (install_dir / "data" / ".master.key").write_bytes(key_bytes)
    (install_dir / ".env").write_text(env_text, encoding="utf-8")
    (install_dir / "backend" / "app" / "main.py").write_text("# old main v1\n", encoding="utf-8")
    (install_dir / "backend" / "app" / "obsolete_module.py").write_text("# remove me\n", encoding="utf-8")
    (install_dir / "frontend" / "dist" / "index.html").write_text("<html>OLD_SPA_V1</html>", encoding="utf-8")

    # 3. Run upgrade.sh in offline local-bundle mode
    proc = subprocess.run(
        [
            "bash",
            str(PROJECT_ROOT / "deploy" / "upgrade.sh"),
            "--dir",
            str(install_dir),
            "--from-file",
            str(tar_path),
            "--no-pip",
            "--no-start",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"upgrade.sh failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"

    # 4. Verify data/ and .env are strictly preserved byte-for-byte
    assert (install_dir / "data" / "trade_agent.db").read_bytes() == db_bytes
    assert (install_dir / "data" / ".master.key").read_bytes() == key_bytes
    assert (install_dir / ".env").read_text(encoding="utf-8") == env_text

    # 5. Verify app code, obsolete file cleanup, frontend/dist, VERSION, and exec bits
    assert (install_dir / "backend" / "app" / "main.py").read_text(encoding="utf-8") == "# new main v2\n"
    assert not (install_dir / "backend" / "app" / "obsolete_module.py").exists()
    assert (install_dir / "frontend" / "dist" / "index.html").read_text(encoding="utf-8") == "<html>NEW_SPA_V2</html>"
    assert "tag=v0.2.0" in (install_dir / "VERSION").read_text(encoding="utf-8")
    for rel in ("start.sh", "stop.sh", "deploy/install.sh", "deploy/upgrade.sh"):
        assert os.access(install_dir / rel, os.X_OK), f"{rel} lost executable bit"
