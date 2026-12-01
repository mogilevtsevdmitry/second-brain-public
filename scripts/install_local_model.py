"""Install an idle, loopback-only model service on macOS; never changes another Ollama service."""

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx

LABEL = "com.dmitry.second-brain-model"
MODEL = "qwen2.5:3b-instruct"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--pull", action="store_true", help="Download public model weights if not already available"
    )
    args = parser.parse_args()
    if sys.platform != "darwin":
        raise SystemExit("Автоматическая установка службы поддерживается на macOS")
    executable = shutil.which("ollama")
    if not executable:
        raise SystemExit("Не найден Ollama. Поиск и подборка цитат продолжают работать без него.")
    user_root = Path.home()
    logs = user_root / ".local/share/second-brain/logs"
    logs.mkdir(parents=True, exist_ok=True)
    plist = user_root / "Library/LaunchAgents" / f"{LABEL}.plist"
    config = {
        "Label": LABEL,
        "ProgramArguments": [executable, "serve"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 60,
        "EnvironmentVariables": {
            "OLLAMA_HOST": "127.0.0.1:11435",
            "OLLAMA_MODELS": str(user_root / ".ollama/models"),
            "OLLAMA_NO_CLOUD": "1",
            "OLLAMA_DEBUG": "0",
            "OLLAMA_MAX_LOADED_MODELS": "1",
            "OLLAMA_NUM_PARALLEL": "1",
            "OLLAMA_CONTEXT_LENGTH": "4096",
            "OLLAMA_KEEP_ALIVE": "0",
            "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
        },
        "StandardOutPath": str(logs / "model.log"),
        "StandardErrorPath": str(logs / "model.log"),
    }
    if plist.exists():
        existing = plistlib.loads(plist.read_bytes())
        env = existing.get("EnvironmentVariables", {})
        if (
            existing.get("Label") != LABEL
            or env.get("OLLAMA_HOST") != "127.0.0.1:11435"
            or existing.get("ProgramArguments") != [executable, "serve"]
        ):
            raise SystemExit("Существующая служба отличается: нужна проверка настроек перед изменением.")
    else:
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(plistlib.dumps(config))
        plist.chmod(0o600)
    domain = f"gui/{os.getuid()}"
    loaded = subprocess.run(["launchctl", "print", domain + "/" + LABEL], capture_output=True).returncode == 0
    if not loaded:
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, check=True)
    with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
        for i in range(20):
            try:
                result = client.get("http://127.0.0.1:11435/api/tags")
                result.raise_for_status()
                data = result.json()
                break
            except (httpx.HTTPError, ValueError):
                if i == 19:
                    raise SystemExit("Локальная служба модели пока недоступна") from None
                time.sleep(0.25)
        ready = any(m.get("name") == MODEL for m in data.get("models", []))
    if not ready and args.pull:
        env = {**os.environ, "OLLAMA_HOST": "127.0.0.1:11435"}
        subprocess.run([executable, "pull", MODEL], env=env, check=True)
        ready = True
    print(
        json.dumps(
            {
                "service": LABEL,
                "loopback_only": True,
                "model": MODEL,
                "model_available": ready,
                "default_keep_alive": 0,
            }
        )
    )


if __name__ == "__main__":
    main()
