import json
import subprocess

import pytest
from second_brain import agent_safety as safety


@pytest.fixture(autouse=True)
def private_report_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, "report_directory", lambda: tmp_path)


def test_known_secrets_are_masked_without_changing_offsets_or_normal_text(monkeypatch):
    monkeypatch.setattr(safety, "secret_lines", lambda lines: set())
    token = "glpat-" + "A" * 24
    original = "Start\npassword=fixture-value\n" + token + "\nEnd"
    payload = {"text": original, "next": {"char_offset": len(original)}, "token": "opaque-value"}
    result = safety.protect_payload(payload)
    assert token not in result["text"] and "fixture-value" not in result["text"]
    assert len(result["text"]) == len(original) and result["text"].splitlines()[0] == "Start"
    assert result["next"] == payload["next"] and payload["text"] == original
    assert result["token"] == "*" * len("opaque-value") and result["privacy"]["redacted"]


def test_additional_detector_masks_affected_line_and_preserves_line_boundaries(monkeypatch):
    monkeypatch.setattr(safety, "secret_lines", lambda lines: {1})
    result = safety.protect_payload({"text": "normal\nsensitive opaque value\nlast"})
    assert result["text"] == "normal\n" + "*" * len("sensitive opaque value") + "\nlast"
    assert result["privacy"]["redacted"]


def test_missing_scanner_and_scanner_failure_do_not_forward_data(monkeypatch):
    monkeypatch.setattr(safety.shutil, "which", lambda executable: None)
    with pytest.raises(safety.ProjectionError):
        safety.protect_payload({"text": "private input"})
    monkeypatch.setattr(safety.shutil, "which", lambda executable: "/trusted/gitleaks")
    monkeypatch.setattr(
        safety.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 2, "", "failure")
    )
    with pytest.raises(safety.ProjectionError):
        safety.protect_payload({"text": "private input"})


def test_scanner_uses_stdin_no_project_config_and_redacted_reports(monkeypatch):
    monkeypatch.setattr(safety.shutil, "which", lambda executable: "/trusted/gitleaks")

    def run(command, **kwargs):
        assert command[1] == "stdin" and "--redact=100" in command and "--ignore-gitleaks-allow" in command
        assert kwargs["cwd"] == "/" and kwargs["input"] == "text: first\ntext: second\n"
        assert not any(k.startswith("GITLEAKS_") for k in kwargs["env"])
        from pathlib import Path

        report = Path(command[command.index("--report-path") + 1])
        assert report.stat().st_mode & 0o777 == 0o600
        report.write_text(json.dumps([{"StartLine": 2, "EndLine": 2}]))
        return subprocess.CompletedProcess(command, 1, "", "")

    monkeypatch.setattr(safety.subprocess, "run", run)
    result = safety.protect_payload({"text": "first\nsecond"})
    assert result["text"] == "first\n******"


def test_multiline_private_key_is_masked_before_any_pagination(monkeypatch):
    monkeypatch.setattr(safety, "secret_lines", lambda lines: set())
    text = "-----BEGIN PRIVATE KEY-----\n" + "A" * 5000 + "\n-----END PRIVATE KEY-----"
    masked = safety.protect_payload({"text": text})["text"]
    assert len(masked) == len(text) and "A" * 100 not in masked[1000:3000]
    assert masked.count("\n") == text.count("\n")
