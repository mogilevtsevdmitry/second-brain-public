from __future__ import annotations

import json
import os
import plistlib
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Settings:
    data_dir: Path = Path("/Volumes/SecondBrainData/SecondBrain")
    volume: Path | None = Path("/Volumes/SecondBrainData")
    volume_uuid: str | None = None
    external_volume: str | None = None
    external_uuid: str | None = None
    model: str = "intfloat/multilingual-e5-small"
    github_repo: str | None = None
    auto_push: bool = False
    interval: int = 300
    backup_timezone: str = "Asia/Yekaterinburg"
    connections: dict = field(default_factory=dict)
    backup_targets: dict = field(default_factory=dict)
    generation: dict = field(default_factory=dict)
    _checked_device: int | None = field(default=None, init=False, repr=False)
    config_file: Path | None = field(default=None, init=False, repr=False)
    roots: dict = field(
        default_factory=lambda: {
            "codex": [str(Path.home() / ".codex/sessions"), str(Path.home() / ".codex/archived_sessions")],
            "claude": [
                str(Path.home() / ".claude/projects"),
                str(Path.home() / "Library/Application Support/Claude/local-agent-mode-sessions"),
            ],
            "kimi": [
                str(Path.home() / p)
                for p in (
                    ".kimi/sessions",
                    ".kimi-code/sessions",
                    "Library/Application Support/kimi-desktop/daimon-share/daimon/runtime/kimi-code/home/sessions",
                )
            ],
            "opencode": [str(Path.home() / ".local/share/opencode/opencode.db")],
            "cursor": [
                str(Path.home() / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"),
                str(Path.home() / "Library/Application Support/Cursor/User/workspaceStorage"),
            ],
            "obsidian": [str(Path.home() / "Library/Mobile Documents/iCloud~md~obsidian/Documents")],
        }
    )

    @classmethod
    def load(cls):
        p = Path(os.environ.get("SECOND_BRAIN_CONFIG", Path.home() / ".config/second-brain/config.json"))
        d = json.loads(p.read_text()) if p.exists() else {}
        for key in ("data_dir", "volume"):
            if key in d and d[key] is not None:
                d[key] = Path(d[key]).expanduser()
        if "SECOND_BRAIN_DATA" in os.environ:
            d["data_dir"] = Path(os.environ["SECOND_BRAIN_DATA"])
        settings = cls(**d)
        settings.config_file = p
        return settings

    def check_storage(self):
        if self.volume is not None:
            if not os.path.ismount(self.volume):
                raise RuntimeError("Хранилище не подключено. Подключите выбранный том.")
            device = self.volume.stat().st_dev
            if self.volume_uuid and device != self._checked_device:
                r = subprocess.run(
                    ["diskutil", "info", "-plist", str(self.volume)], capture_output=True, check=True
                )
                if plistlib.loads(r.stdout).get("VolumeUUID") != self.volume_uuid:
                    raise RuntimeError("Подключён другой том. Запись остановлена.")
                self._checked_device = device
            if self.volume_uuid:
                marker = self.data_dir / ".volume-id"
                if not marker.is_file() or marker.read_text().strip() != self.volume_uuid:
                    raise RuntimeError("Не совпадает идентификатор хранилища. Запись остановлена.")
            if not self.data_dir.resolve().is_relative_to(self.volume.resolve()):
                raise RuntimeError("Каталог данных находится вне подключённого тома.")
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def refresh_operational(self):
        if self.config_file is None or not self.config_file.exists():
            return
        values = json.loads(self.config_file.read_text())
        for key in ("connections", "backup_targets", "roots"):
            if key in values and isinstance(values[key], dict):
                setattr(self, key, values[key])
        for key in ("auto_push", "github_repo", "backup_timezone"):
            if key in values:
                setattr(self, key, values[key])
        if isinstance(values.get("interval"), int) and 30 <= values["interval"] <= 3600:
            self.interval = values["interval"]

    def storage_status(self):
        return {"connected": True, "path": str(self.data_dir), "managed_volume": self.volume is not None}

    @property
    def db_path(self):
        return self.data_dir / "catalog/brain.db"
