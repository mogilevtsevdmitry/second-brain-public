"""Model transports. Only the application prepares and validates evidence."""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .credentials import load_secret

MODEL = "qwen2.5:3b-instruct"
PROVIDER_TITLES = {
    "none": "Без генерации",
    "ollama": "Ollama",
    "codex": "Codex",
    "claude": "Claude Code",
    "openai": "OpenAI-совместимый API",
}


def cli_environment():
    return {
        key: value
        for key, value in os.environ.items()
        if key in {"HOME", "PATH", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_CTYPE", "SSL_CERT_FILE"}
    }


class Provider(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["none", "ollama", "codex", "claude", "openai"] = "ollama"
    model: str = Field(default="", max_length=200)
    executable: str = ""
    base_url: str = ""
    credential_ref: str = ""
    share_sources: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_transport(self):
        if self.kind in ("codex", "claude") and not Path(self.executable).is_absolute():
            raise ValueError("Укажите абсолютный путь к CLI")
        if self.kind == "openai":
            url = urlsplit(self.base_url)
            secure = url.scheme == "https" and url.port != 0
            loopback = url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")
            if (
                not (secure or loopback)
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.query
                or url.fragment
                or any(c.isspace() for c in self.base_url)
                or not self.model
            ):
                raise ValueError("Нужны URL HTTPS (HTTP только на loopback) без ключа в URL и имя модели")
        return self

    @property
    def external(self):
        return self.kind in ("codex", "claude", "openai")

    @property
    def model_name(self):
        return self.model or (MODEL if self.kind == "ollama" else self.kind)

    def request(self, system, payload, schema, max_tokens, *, token=None):
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]
        try:
            if self.kind in ("codex", "claude"):
                return self._cli(messages), {}
            with httpx.Client(
                timeout=httpx.Timeout(120, connect=3), trust_env=False, follow_redirects=False
            ) as client:
                if self.kind == "ollama":
                    response = client.post(
                        "http://127.0.0.1:11435/api/chat",
                        json={
                            "model": self.model_name,
                            "stream": False,
                            "keep_alive": 0,
                            "messages": messages,
                            "format": schema,
                            "options": {
                                "temperature": 0,
                                "num_ctx": 8192,
                                "num_predict": max_tokens,
                                "num_thread": 4,
                            },
                        },
                    )
                    response.raise_for_status()
                    data = response.json()
                    return data["message"]["content"], data
                if self.kind != "openai":
                    raise ValueError("Generation disabled")
                if token is None:
                    token = load_secret(self.credential_ref)["token"]
                endpoint = self.base_url.rstrip("/")
                if not endpoint.endswith("/chat/completions"):
                    endpoint += "/chat/completions"
                response = client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": self.model, "messages": messages, "max_tokens": max_tokens},
                )
                response.raise_for_status()
                data = response.json()
                usage = data.get("usage") or {}
                return data["choices"][0]["message"]["content"], {
                    "eval_count": usage.get("completion_tokens", 0),
                    "prompt_eval_count": usage.get("prompt_tokens", 0),
                }
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"Провайдер вернул HTTP {exc.response.status_code}.") from None
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            OSError,
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
        ):
            raise RuntimeError(
                "Провайдер недоступен. Проверьте вход, модель и настройки подключения."
            ) from None

    def _cli(self, messages):
        # Use the authenticated CLI without inheriting shell credentials or enabling agent tools.
        env = cli_environment()
        with TemporaryDirectory(prefix="second-brain-model-") as directory:
            prompt = messages[0]["content"] + "\n\n" + messages[1]["content"]
            model = ["--model", self.model] if self.model else []
            if self.kind == "codex":
                output = Path(directory) / "answer.json"
                subprocess.run(
                    [
                        self.executable,
                        "-a",
                        "never",
                        "-c",
                        'model_provider="openai"',
                        "-c",
                        'web_search="disabled"',
                        "-c",
                        "mcp_servers={}",
                        "--disable",
                        "shell_tool",
                        "--disable",
                        "apps",
                        "--disable",
                        "plugins",
                        "--disable",
                        "image_generation",
                        "--disable",
                        "workspace_dependencies",
                        "--disable",
                        "multi_agent_v2",
                        "--disable",
                        "code_mode",
                        "exec",
                        "--ephemeral",
                        "--ignore-user-config",
                        "--ignore-rules",
                        "--sandbox",
                        "read-only",
                        "--skip-git-repo-check",
                        "--output-last-message",
                        str(output),
                        *model,
                        "-",
                    ],
                    cwd=directory,
                    env=env,
                    input=prompt,
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=120,
                )
                return output.read_text()
            result = subprocess.run(
                [
                    self.executable,
                    "--print",
                    "--safe-mode",
                    "--restricted",
                    "--no-chrome",
                    "--strict-mcp-config",
                    "--tools",
                    "",
                    "--no-session-persistence",
                    "--permission-mode",
                    "dontAsk",
                    "--output-format",
                    "json",
                    *model,
                ],
                cwd=directory,
                env=env,
                input=prompt,
                text=True,
                capture_output=True,
                check=True,
                timeout=120,
            )
            data = json.loads(result.stdout)
            if data.get("is_error"):
                raise ValueError("Claude Code generation failed")
            return data["result"]
