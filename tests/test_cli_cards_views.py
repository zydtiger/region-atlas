from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from region_atlas import dig, server
from region_atlas.cli import app
from region_atlas.store import data_dir, default_env_path, init_workspace, packs_dir

runner = CliRunner()


def test_cli_uses_xdg_data_dir_and_rejects_uninitialized_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uninit = runner.invoke(app, ["sql", "SELECT 1"])
    assert uninit.exit_code == 1
    assert str(Path.home() / ".local/share/region-atlas") not in uninit.output

    ok = runner.invoke(app, ["--json", "init"])
    assert ok.exit_code == 0, ok.output
    payload = json.loads(ok.stdout)
    assert payload["workspace"] == str(data_dir().resolve())

    custom = tmp_path / "alt-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(custom))
    ok2 = runner.invoke(app, ["--json", "init"])
    assert ok2.exit_code == 0, ok2.output
    assert json.loads(ok2.stdout)["workspace"] == str((custom / "region-atlas").resolve())


def test_sql_cli_is_read_only_and_skips_config_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_workspace(data_dir())
    monkeypatch.delenv("RA_SECRET_TOKEN", raising=False)
    env_file = default_env_path()
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("RA_SECRET_TOKEN=topsecret\n")

    res = runner.invoke(
        app,
        [
            "--json",
            "sql",
            "SELECT entity_id, name FROM entity WHERE kind = 'hub' ORDER BY entity_id",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "RA_SECRET_TOKEN" not in os.environ
    hubs = {r["entity_id"] for r in json.loads(res.stdout)}
    assert {
        "place:csa:288",
        "place:csa:548",
        "place:hub:shanghai",
        "place:hub:singapore",
        "place:hub:zurich-basel",
        "place:hub:dublin",
    }.issubset(hubs)

    blocked = runner.invoke(app, ["sql", "DELETE FROM topic"])
    assert blocked.exit_code == 1


def test_card_emit_show_and_export_cli(tmp_path: Path) -> None:
    vault, out = tmp_path / "vault", tmp_path / "out"
    init_workspace(data_dir())
    vault.mkdir()
    out.mkdir()
    note = vault / "Hao Chen.md"
    note.write_text("HKUST CSE PhD package includes RGC HKPFS nomination for Fall 2027.")

    first_payload = {
        "title": "HKUST CSE Fall 2027 check",
        "body": "Verified HKPFS nomination note.",
        "layer": "talent",
        "start": "2026-11-01",
        "end": "2026-12-02",
        "places": ["place:hub:hong-kong", {"place_id": "place:hub:shenzhen", "role": "target"}],
        "evidence": [
            {
                "source": str(note),
                "quote": "includes RGC HKPFS nomination for Fall 2027",
                "claim": "HKPFS route confirmed",
            }
        ],
    }
    res1 = runner.invoke(
        app,
        ["--json", "card", "emit", "--vault", str(vault), "-f", "-"],
        input=json.dumps(first_payload),
    )
    assert res1.exit_code == 0, res1.output
    rep1 = json.loads(res1.stdout)
    assert rep1["visibility"] == "private"
    assert rep1["evidence"][0]["verified"] is True

    # Superseding a private card preserves private visibility even without vault quotes.
    second_payload = {
        "title": "HKUST CSE Fall 2027 check v2",
        "body": "Updated with European attachment check.",
        "layer": "talent",
        "places": ["place:hub:hong-kong"],
        "evidence": [],
    }
    res2 = runner.invoke(
        app,
        ["--json", "card", "emit", "--supersedes", rep1["card_id"], "-f", "-"],
        input=json.dumps(second_payload),
    )
    assert res2.exit_code == 0, res2.output
    rep2 = json.loads(res2.stdout)
    assert rep2["visibility"] == "private"

    shown = runner.invoke(app, ["--json", "card", "show", rep2["card_id"]])
    assert shown.exit_code == 0
    assert json.loads(shown.stdout)["supersedes"] == rep1["card_id"]

    exported = runner.invoke(app, ["card", "export", rep2["card_id"], "--dir", str(out)])
    assert exported.exit_code == 0
    assert (out / "HKUST CSE Fall 2027 check v2.md").is_file()


def test_view_register_supersedes_and_serves_sandboxed_html(tmp_path: Path) -> None:
    ws = data_dir()
    init_workspace(ws)
    html1 = tmp_path / "v1.html"
    html2 = tmp_path / "v2.html"
    html1.write_text("<!doctype html><title>Atlas v1</title><h1>Version 1</h1>")
    html2.write_text("<!doctype html><title>Atlas v2</title><h1>Version 2</h1>")

    r1 = runner.invoke(
        app,
        [
            "--json",
            "view",
            "register",
            str(html1),
            "--slug",
            "phd-atlas",
            "--title",
            "Fall 2027 PhD Atlas",
            "--place",
            "place:hub:hong-kong",
            "--place",
            "place:csa:148:target",
            "--private",
        ],
    )
    assert r1.exit_code == 0, r1.output
    v1 = json.loads(r1.stdout)
    assert v1["pointer"] == "/views/phd-atlas"
    assert v1["visibility"] == "private"

    # Re-registering the same slug supersedes v1, preserves v1 archive, and keeps private flag.
    r2 = runner.invoke(
        app,
        [
            "--json",
            "view",
            "register",
            str(html2),
            "--slug",
            "phd-atlas",
            "--title",
            "Fall 2027 PhD Atlas",
            "--place",
            "place:hub:hong-kong",
        ],
    )
    assert r2.exit_code == 0, r2.output
    v2 = json.loads(r2.stdout)
    assert v2["supersedes"] == v1["card_id"]
    assert v2["visibility"] == "private"
    assert (packs_dir(ws) / "ai-bio" / "views" / "phd-atlas" / f"{v1['card_id']}.html").is_file()

    listed = runner.invoke(app, ["--json", "view", "list"])
    assert listed.exit_code == 0
    views = json.loads(listed.stdout)
    assert [v["card_id"] for v in views] == [v2["card_id"]]

    bad = runner.invoke(
        app,
        [
            "view",
            "register",
            str(html2),
            "--slug",
            "../escape",
            "--title",
            "Bad",
            "--place",
            "place:hub:hong-kong",
        ],
    )
    assert bad.exit_code == 1

    server.Handler.app = dig.Broker(ws)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/views/phd-atlas") as resp:
            body = resp.read().decode()
            csp = resp.headers.get("Content-Security-Policy", "")
            assert "Version 2" in body
            assert "sandbox allow-scripts" in csp
            assert "allow-same-origin" not in csp
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/views/..%2Fcards")
        assert exc_info.value.code == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
