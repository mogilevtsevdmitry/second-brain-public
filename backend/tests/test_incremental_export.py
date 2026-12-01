import subprocess
from pathlib import Path

import pytest
from second_brain import exporter
from second_brain.settings import Settings
from second_brain.store import connection, save_record


def seed(settings, text="CREDENTIAL_FIXTURE", identity="one"):
    with connection(settings) as c:
        save_record(
            settings,
            c,
            {
                "source": "fixture",
                "external_id": identity,
                "title": "Example",
                "project": "A",
                "updated_at": "2026-01-01",
                "messages": [{"role": "user", "text": text}],
            },
        )


def test_scanned_revision_is_reused_without_reading_archive_or_restoring_secret(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    seed(s)
    calls = []

    def scan(root, *args, **kwargs):
        files = list(root.rglob("*.md"))
        calls.append(len(files))
        for p in files:
            p.write_text(p.read_text().replace("CREDENTIAL_FIXTURE", "[SCANNED]"))
        return 1

    monkeypatch.setattr(exporter, "scan_and_redact", scan)
    first = exporter.export_texts(s)
    assert calls == [1]
    read = Path.read_text

    def guarded(path, *args, **kwargs):
        if "archive" in path.parts:
            raise AssertionError("Unchanged archive version reread")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    second = exporter.export_texts(s)
    assert (
        first["commit"] == second["commit"]
        and second["reused_versions"] == 1
        and second["scanned_files"] == 0
    )
    assert calls == [1]
    assert "[SCANNED]" in next((s.data_dir / "exports/github/conversations").rglob("*.md")).read_text()


def test_export_tampering_is_regenerated_and_new_versions_are_scanned(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    seed(s, "First revision")
    calls = []
    monkeypatch.setattr(
        exporter, "scan_and_redact", lambda root, *a, **kw: calls.append(len(list(root.rglob("*.md")))) or 0
    )
    exporter.export_texts(s)
    target = next((s.data_dir / "exports/github/conversations").rglob("*.md"))
    target.write_text("TAMPERED")
    exporter.export_texts(s)
    assert "TAMPERED" not in target.read_text()
    seed(s, "Second revision")
    result = exporter.export_texts(s)
    assert result["reused_versions"] == 1 and result["scanned_files"] == 1 and calls == [1, 1, 1]


def test_scan_failure_does_not_acknowledge_or_commit_new_versions(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    seed(s)
    monkeypatch.setattr(exporter, "scan_and_redact", lambda *a, **kw: 0)
    first = exporter.export_texts(s)
    cache = s.data_dir / "operations/text-export-cache.json"
    previous = cache.read_bytes()
    seed(s, "New revision")

    def failed(*args, **kwargs):
        raise RuntimeError("scanner unavailable")

    monkeypatch.setattr(exporter, "scan_and_redact", failed)
    with pytest.raises(RuntimeError, match="scanner unavailable"):
        exporter.export_texts(s)
    assert cache.read_bytes() == previous
    head = subprocess.check_output(
        ["git", "-C", str(s.data_dir / "exports/github"), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == first["commit"]


def test_unexpected_files_are_not_published(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    seed(s)
    monkeypatch.setattr(exporter, "scan_and_redact", lambda *a, **kw: 0)
    exporter.export_texts(s)
    (s.data_dir / "exports/github/private.key").write_text("fixture")
    with pytest.raises(RuntimeError, match="непредусмотренные"):
        exporter.export_texts(s)


def test_corrupt_immutable_archive_is_not_published(tmp_path, monkeypatch):
    import json

    s = Settings(data_dir=tmp_path / "memory", volume=None)
    seed(s)
    source = next((s.data_dir / "archive").rglob("*.json"))
    value = json.loads(source.read_text())
    value["title"] = "Corrupted"
    source.write_text(json.dumps(value))
    monkeypatch.setattr(exporter, "scan_and_redact", lambda *a, **kw: 0)
    with pytest.raises(RuntimeError, match="целостность"):
        exporter.export_texts(s)
    assert not (s.data_dir / "operations/text-export-cache.json").exists()


def test_missing_scanner_blocks_push_even_with_existing_export_cache(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    seed(s)
    monkeypatch.setattr(exporter, "scan_and_redact", lambda *a, **kw: 0)
    exporter.export_texts(s)
    s.github_repo = "fixture/private-memory"
    real_which = exporter.shutil.which
    monkeypatch.setattr(
        exporter.shutil, "which", lambda name: None if name == "gitleaks" else real_which(name)
    )
    with pytest.raises(RuntimeError, match="gitleaks"):
        exporter.export_texts(s, push=True)
