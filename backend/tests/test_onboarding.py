import importlib
import json
import stat
import sys
from pathlib import Path

import httpx
import pytest
from second_brain.answers import LocalGenerator
from second_brain.generation import Provider
from second_brain.settings import Settings


def test_external_generation_scopes_evidence_masks_keys_and_checks_exact_quotes(monkeypatch):
    seen = []

    def endpoint(request):
        body = json.loads(request.content)
        assert str(request.url) == "https://provider.example/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fixture-key"
        assert body["model"] == "fixture"
        payload = json.loads(body["messages"][1]["content"])
        seen.append(payload)
        quote = "Port 9000 was selected."
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "statements": [
                                        {"text": "Port 9000", "sources": [{"id": "e0", "quote": quote}]},
                                        {
                                            "text": "Private text",
                                            "sources": [{"id": "e1", "quote": "Disallowed source."}],
                                        },
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        "second_brain.generation.httpx.Client",
        lambda **options: client(transport=httpx.MockTransport(endpoint), **options),
    )
    monkeypatch.setattr("second_brain.generation.load_secret", lambda _ref: {"token": "fixture-key"})
    provider = Provider(
        kind="openai",
        base_url="https://provider.example/v1",
        model="fixture",
        credential_ref="fixture",
        share_sources=["codex"],
    )
    generator = LocalGenerator(provider=provider)
    evidence = [
        {"id": "e0", "source": "codex", "text": "Port 9000 was selected. api_key=fixture-secret"},
        {"id": "e1", "source": "gmail", "text": "Disallowed source."},
    ]
    with pytest.raises(RuntimeError, match="не разрешена"):
        generator.generate("Which port?", evidence[1:])
    result = generator.generate("Which port? token password=fixture-question-secret", evidence)
    assert result["invalid_statements_withheld"] == 1
    assert [row["text"] for row in result["statements"]] == ["Port 9000"]
    assert len(seen) == 1 and len(seen[0]["evidence"]) == 1
    assert "fixture-secret" not in repr(seen) and "fixture-question-secret" not in repr(seen)


@pytest.mark.parametrize("kind", ["codex", "claude"])
def test_authenticated_cli_receives_prompt_via_stdin_with_tools_disabled(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    executable = tmp_path / kind
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "assert 'OPENAI_API_KEY' not in os.environ and 'ANTHROPIC_API_KEY' not in os.environ\n"
        "assert 'Synthetic question' in sys.stdin.read()\n"
        "assert 'Synthetic question' not in repr(args)\n"
        "assert not list(Path.cwd().iterdir())\n"
        "if '--output-last-message' in args:\n"
        "    assert args[-1] == '-' and '--ignore-user-config' in args and '--ephemeral' in args\n"
        "    assert 'shell_tool' in args and 'mcp_servers={}' in args\n"
        "    Path(args[args.index('--output-last-message') + 1]).write_text('{}')\n"
        "else:\n"
        "    assert '--strict-mcp-config' in args and '--safe-mode' in args\n"
        "    assert args[args.index('--tools') + 1] == '' and '--no-session-persistence' in args\n"
        "    print(json.dumps({'result': '{}'}))\n"
    )
    executable.chmod(0o700)
    provider = Provider(kind=kind, executable=str(executable))
    assert provider.request("System prompt", {"question": "Synthetic question"}, {}, 800) == ("{}", {})


def test_first_install_persists_only_selected_sources_and_credential_reference(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    wizard = importlib.import_module("onboard")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    config = tmp_path / ".config/second-brain/config.json"
    monkeypatch.setattr(wizard, "CONFIG", config)
    monkeypatch.setattr(wizard.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(wizard.shutil, "which", lambda name: None if name == "git" else "/usr/bin/" + name)
    storage = wizard.storage_config(str(tmp_path / "Second Brain data"))
    roots = {"codex": [str(tmp_path / "synthetic history")]}
    provider = Provider(kind="openai", base_url="https://provider.example/v1", model="fixture")

    def failed_install(**kwargs):
        assert kwargs["mount"] is False
        raise RuntimeError("installation failed")

    monkeypatch.setattr(wizard, "install", failed_install)
    with pytest.raises(RuntimeError, match="installation failed"):
        wizard.provision(storage, roots, provider, "fixture-key")
    assert not config.exists()
    key_path = tmp_path / ".secrets/second-brain/generation.json"
    assert not key_path.exists()

    monkeypatch.setattr(wizard, "install", lambda **kwargs: None)
    wizard.provision(storage, roots, provider, "fixture-key")
    assert "fixture-key" not in config.read_text()
    monkeypatch.setenv("SECOND_BRAIN_CONFIG", str(config))
    settings = Settings.load()
    assert settings.roots == roots and settings.volume is None
    assert settings.generation["credential_ref"] == str(key_path)
    assert key_path.read_text() == '{\n  "token": "fixture-key"\n}\n'
    assert stat.S_IMODE(key_path.stat().st_mode) == stat.S_IMODE(config.stat().st_mode) == 0o600


@pytest.mark.parametrize("url", ["http://provider.example/v1", "https://name:key@provider.example/v1"])
def test_custom_provider_rejects_non_https_and_credentials_in_url(url):
    with pytest.raises(ValueError):
        Provider(kind="openai", base_url=url, model="fixture")


def test_encrypted_storage_remembers_selected_volume_and_rejects_another(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    storage = importlib.import_module("storage")
    external, mount = [tmp_path / name for name in ("External Disk", "Mounted image")]
    external.mkdir()
    mount.mkdir()
    config = tmp_path / "config.json"
    key = tmp_path / "secrets/storage.key"
    monkeypatch.setattr(storage, "CONFIG", config)
    monkeypatch.setattr(storage, "KEY", key)
    monkeypatch.setattr(storage, "MOUNT", mount)
    mounted = False
    volume_ids = {external: "external-uuid", mount: "image-uuid"}
    calls = []

    def run(command, **kwargs):
        nonlocal mounted
        assert command[0] == "hdiutil"
        calls.append(command[1])
        if command[1] == "create":
            Path(command[-1]).touch()
        else:
            mounted = True

    monkeypatch.setattr(storage.subprocess, "run", run)
    monkeypatch.setattr(storage, "info", lambda path: {"VolumeUUID": volume_ids[path]})
    monkeypatch.setattr(
        storage.os.path, "ismount", lambda path: path == external or path == mount and mounted
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["storage.py", "init", "--external-volume", str(external), "--external-uuid", volume_ids[external]],
    )
    storage.main()
    assert calls == ["create", "attach"]
    monkeypatch.setenv("SECOND_BRAIN_CONFIG", str(config))
    settings = Settings.load()
    assert settings.external_volume == str(external) and settings.external_uuid == "external-uuid"
    assert settings.volume == mount and settings.volume_uuid == "image-uuid"

    monkeypatch.setattr(sys, "argv", ["storage.py", "mount"])
    storage.main()
    assert calls == ["create", "attach"]
    volume_ids[external] = "unexpected-uuid"
    with pytest.raises(SystemExit, match="UUID"):
        storage.main()
