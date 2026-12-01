#!/usr/bin/env python3
"""Provision a new encrypted APFS image without formatting the external disk.

The recovery key is written exclusively to ~/.secrets/second-brain, never stdout.
Keep an independent secure copy of that key: losing it makes the archive unrecoverable.
"""

import argparse
import json
import os
import plistlib
import secrets
import subprocess
from pathlib import Path

MOUNT = Path("/Volumes/SecondBrainData")
KEY = Path.home() / ".secrets/second-brain/storage.key"
CONFIG = Path.home() / ".config/second-brain/config.json"


def info(path):
    r = subprocess.run(["diskutil", "info", "-plist", str(path)], check=True, capture_output=True)
    return plistlib.loads(r.stdout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["init", "mount"])
    parser.add_argument("--github-repo")
    parser.add_argument("--auto-push", action="store_true")
    parser.add_argument("--external-volume", type=Path)
    parser.add_argument("--external-uuid")
    args = parser.parse_args()
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    configured_volume = cfg.get("external_volume")
    external = args.external_volume or (Path(configured_volume) if configured_volume else None)
    external_uuid = args.external_uuid or cfg.get("external_uuid")
    if not external or not external_uuid:
        parser.error("Для первой настройки нужны --external-volume и --external-uuid.")
    external = external.expanduser()
    if (
        not external.is_absolute()
        or not os.path.ismount(external)
        or info(external).get("VolumeUUID") != external_uuid
    ):
        raise SystemExit("Том отсутствует или его UUID отличается. Запись остановлена.")
    mounted = os.path.ismount(MOUNT)
    if mounted and (not cfg.get("volume_uuid") or info(MOUNT).get("VolumeUUID") != cfg["volume_uuid"]):
        raise SystemExit("В точке монтирования уже находится другой или неизвестный том.")
    image = external / "SecondBrain/storage.sparsebundle"
    if args.action == "init" and not image.exists():
        if KEY.exists():
            raise SystemExit("Ключ уже существует без образа. Нужна проверка восстановления.")
        KEY.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        KEY.parent.chmod(0o700)
        fd = os.open(KEY, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        password = secrets.token_urlsafe(48)
        with os.fdopen(fd, "w") as out:
            out.write(password)
        image.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-size",
                "128g",
                "-type",
                "SPARSEBUNDLE",
                "-fs",
                "APFS",
                "-volname",
                "SecondBrainData",
                "-encryption",
                "AES-256",
                "-stdinpass",
                str(image),
            ],
            input=(password + "\0").encode(),
            check=True,
            capture_output=True,
        )
    if not image.exists() or not KEY.is_file() or KEY.is_symlink():
        raise SystemExit("Нет образа или защищённого ключа хранилища. Сначала выполните init.")
    KEY.chmod(0o600)
    if not mounted:
        subprocess.run(
            ["hdiutil", "attach", str(image), "-mountpoint", str(MOUNT), "-nobrowse", "-stdinpass"],
            input=(KEY.read_text() + "\0").encode(),
            check=True,
            capture_output=True,
        )
    volume_uuid = info(MOUNT).get("VolumeUUID")
    if not volume_uuid or (cfg.get("volume_uuid") and cfg["volume_uuid"] != volume_uuid):
        raise SystemExit("UUID подключённого тома отличается от сохранённого.")
    root = MOUNT / "SecondBrain"
    root.mkdir(exist_ok=True, mode=0o700)
    marker = root / ".volume-id"
    if marker.exists() and marker.read_text().strip() != volume_uuid:
        raise SystemExit("Идентификатор каталога данных не совпадает с томом.")
    marker.write_text(volume_uuid + "\n")
    for directory in (
        "archive",
        "objects",
        "knowledge",
        "catalog",
        "indexes",
        "operations",
        "snapshots",
        "inbox",
    ):
        (root / directory).mkdir(exist_ok=True, mode=0o700)
    cfg.update(
        data_dir=str(root),
        volume=str(MOUNT),
        volume_uuid=volume_uuid,
        external_volume=str(external),
        external_uuid=external_uuid,
    )
    if args.github_repo:
        cfg["github_repo"] = args.github_repo
    if args.auto_push:
        cfg["auto_push"] = True
    CONFIG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = CONFIG.with_suffix(".tmp")
    temporary.write_text(json.dumps(cfg, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(CONFIG)
    print("Зашифрованное хранилище подключено:", root)
    print("Ключ восстановления сохранён в защищённом хранилище; его значение не выводится.")


if __name__ == "__main__":
    main()
