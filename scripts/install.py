#!/usr/bin/env python3
"""Install a committed build outside the development worktree, with a macOS LaunchAgent."""

import io
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path
from tempfile import mkdtemp

ROOT = Path(__file__).resolve().parent.parent
INSTALL = Path.home() / ".local/share/second-brain"
APP = INSTALL / "app"
LABEL = "com.dmitry.second-brain"
PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
RUN = INSTALL / "run.sh"
RELEASE = INSTALL / "release.json"


def check_install_paths():
    if any(path.exists() or path.is_symlink() for path in (APP, PLIST, RUN, RELEASE)):
        raise SystemExit("Уже есть файлы установки Second Brain. Перезапись запрещена.")


def install(*, mount=True, extra_paths=()):
    check_install_paths()
    if not (ROOT / "web/dist/index.html").is_file():
        raise SystemExit("Сначала соберите интерфейс: npm --prefix web run build")
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("Не найден uv")
    revision = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    archive = subprocess.check_output(["git", "-C", str(ROOT), "archive", revision])
    domain = f"gui/{os.getuid()}"
    if subprocess.run(["launchctl", "print", domain + "/" + LABEL], capture_output=True).returncode == 0:
        raise SystemExit("Уже запущен LaunchAgent Second Brain.")
    INSTALL.mkdir(parents=True, mode=0o700, exist_ok=True)
    releases = INSTALL / "releases"
    releases.mkdir(mode=0o700, exist_ok=True)
    log_dir = INSTALL / "logs"
    log_dir.mkdir(mode=0o700, exist_ok=True)
    launcher_log = log_dir / "launcher.log"
    launcher_log.touch(mode=0o600, exist_ok=True)
    launcher_log.chmod(0o600)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    version = Path(mkdtemp(prefix=revision[:12] + "-", dir=releases))
    created = []
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(version, filter="data")
        shutil.copytree(ROOT / "web/dist", version / "web/dist")
        subprocess.run([uv, "sync", "--frozen", "--no-dev", "--python", "3.12"], cwd=version, check=True)
        APP.symlink_to(version, target_is_directory=True)
        created.append(APP)
        with RELEASE.open("x") as release:
            created.append(RELEASE)
            json.dump({"commit": revision, "app": str(APP), "release": str(version)}, release, indent=2)
        with RUN.open("x") as run:
            created.append(RUN)
            os.fchmod(run.fileno(), 0o700)
            run.write("#!/bin/sh\nset -eu\n")
            if mount:
                run.write(
                    shlex.join([str(APP / ".venv/bin/python"), str(APP / "scripts/storage.py"), "mount"])
                    + "\n"
                )
            run.write("exec " + shlex.join([str(APP / ".venv/bin/second-brain"), "serve"]) + "\n")
        system_path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        payload = {
            "Label": LABEL,
            "ProgramArguments": ["/bin/sh", str(RUN)],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 60,
            "WorkingDirectory": str(APP),
            "EnvironmentVariables": {"PATH": ":".join([*extra_paths, system_path])},
            "StandardOutPath": str(launcher_log),
            "StandardErrorPath": str(launcher_log),
        }
        with PLIST.open("xb") as out:
            created.append(PLIST)
            plistlib.dump(payload, out)
        subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True)
    except BaseException:
        if PLIST in created:
            subprocess.run(["launchctl", "bootout", domain + "/" + LABEL], capture_output=True)
        for path in reversed(created):
            path.unlink()
        shutil.rmtree(version)
        raise


def main():
    install()
    print("Second Brain установлен:", APP)
    print("Открыть: http://127.0.0.1:8765")


if __name__ == "__main__":
    main()
