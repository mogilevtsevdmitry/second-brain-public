"""Exercise the actual importer over HTTP against the local Postman dependency simulation."""

import json
import tempfile
import urllib.request
from pathlib import Path
from unittest.mock import patch

from second_brain.importers import import_sources
from second_brain.remote_sources import ReadOnlyHTTP, SourceError, page_items
from second_brain.settings import Settings
from second_brain.store import connection, get_state, put_state

BASE = "http://127.0.0.1:18865/gitlab"


def mode(value):
    request = urllib.request.Request(
        BASE + "/__test/state",
        data=json.dumps({"mode": value}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        json.load(response)


def main():
    production = Settings.load()
    production.check_storage()
    root = Path(tempfile.mkdtemp(prefix="source-simulation-", dir=production.data_dir / "snapshots"))
    home = root / "home"
    (home / ".secrets").mkdir(parents=True)
    secret = home / ".secrets/gitlab.env"
    secret.write_text("GITLAB_TOKEN=fixture-token\n")
    secret.chmod(0o600)
    cfg = {
        "enabled": True,
        "batch_repositories": 1,
        "accounts": [{"name": "fixture", "base_url": BASE, "credential_ref": str(secret)}],
    }
    settings = Settings(data_dir=root / "memory", volume=None, roots={}, connections={"gitlab": cfg})
    with patch.object(Path, "home", return_value=home):
        with connection(settings) as conn:
            put_state(conn, "gitlab:cursor:fixture", {"offset": 41, "pages": {}})
        mode("notes-500")
        failed = import_sources(settings, "gitlab")
        with connection(settings) as conn:
            assert get_state(conn, "gitlab:cursor:fixture")["offset"] == 41
            assert get_state(conn, "source:gitlab")["error_code"] == "http_500"
        assert failed["errors"] == 1
        mode("ok")
        recovered = import_sources(settings, "gitlab")
        assert recovered["errors"] == 0
        with connection(settings) as conn:
            count = conn.execute("SELECT count(*) FROM records").fetchone()[0]
        assert count == 2
        import_sources(settings, "gitlab")
        with connection(settings) as conn:
            assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == count
        mode("rate-429")
        limited = import_sources(settings, "gitlab")
        assert limited["errors"] == 1
        with connection(settings) as conn:
            assert get_state(conn, "source:gitlab")["error_code"] == "rate_limited"
        mode("disconnect")
        assert import_sources(settings, "gitlab")["errors"] == 1
        with connection(settings) as conn:
            assert get_state(conn, "source:gitlab")["error_code"] == "http_502"
        mode("ok")
        try:
            ReadOnlyHTTP("http://127.0.0.1:1").get("/unreachable")
        except SourceError as exc:
            assert exc.code == "network_unavailable"
        else:
            raise AssertionError("connection failure was not reported")
        client = ReadOnlyHTTP(BASE, {"PRIVATE-TOKEN": "fixture-token"})
        try:
            client.get("/__test/redirect")
        except SourceError as exc:
            assert exc.code == "unsafe_redirect"
        else:
            raise AssertionError("cross-origin redirect was allowed")
        mode("paged-projects")
        projects = page_items(ReadOnlyHTTP(BASE + "/api/v4", {"PRIVATE-TOKEN": "fixture-token"}), "/projects")
        assert len(projects) == 2078 and projects[-1]["id"] == 2078
        mode("disabled-resources")
        assert import_sources(settings, "gitlab")["errors"] == 0
        mode("ok")
    receipt = {
        "notes_500_cursor_preserved": True,
        "recovered_records": count,
        "retry_idempotent": True,
        "rate_limit_detected": True,
        "network_failure_detected": True,
        "simulation_gateway_502_detected": True,
        "unsafe_redirect_blocked": True,
        "real_services_called": False,
        "project_pagination_over_1000": len(projects),
        "disabled_resources_not_requested": True,
    }
    output = production.data_dir / "operations/source-simulation-result.json"
    output.write_text(json.dumps(receipt, indent=2))
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
