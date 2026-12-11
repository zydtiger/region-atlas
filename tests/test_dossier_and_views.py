from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Iterator
from datetime import date
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from region_atlas import api, dig, server
from region_atlas.cli import app
from region_atlas.store import connect, data_dir, default_env_path, init_workspace, packs_dir

runner = CliRunner()
HUB = "place:csa:148"
OTHER = "place:hub:london"
COUNTRY = "place:iso:US"


def cli(*args: str) -> Any:
    result = runner.invoke(app, ["--json", *args])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.stdout)


@pytest.fixture
def registration(tmp_path: Path) -> list[str]:
    init_workspace(data_dir())
    html = tmp_path / "atlas.html"
    html.write_text("<title>Atlas</title>")
    return [
        "view",
        "register",
        str(html),
        "--title",
        "Regional analysis",
        "--slug",
        "atlas",
        "--place",
        HUB,
        "--place",
        OTHER,
        "--topic",
        "topic:ai.vision",
        "--summary",
        "Benchmark",
    ]


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> Iterator[HTTPConnection]:
    monkeypatch.setattr(server.Handler, "app", dig.Broker(data_dir()), raising=False)
    with ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        client = HTTPConnection("127.0.0.1", httpd.server_port)
        try:
            yield client
        finally:
            client.close()
            httpd.shutdown()
            thread.join()


def test_view_lifecycle(
    tmp_path: Path, registration: list[str], http: HTTPConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    md, data = tmp_path / "text.md", tmp_path / "values.json"
    md.write_bytes("# Résumé\r\n".encode())
    data.write_text('[0, {"x": false}]')
    monkeypatch.setenv("HOME", str(tmp_path))
    report = cli(*registration, "--private", "--markdown", "~/text.md", "--data", "~/values.json")
    card = cli("view", "show", report["card_id"])
    assert card == cli("view", "show", "atlas")
    assert card["markdown"].strip() == "# Résumé" and card["data"] == [0, {"x": False}]
    text = runner.invoke(app, ["view", "show", "atlas"]).stdout
    assert "[private]  /views/atlas  Regional analysis" in text
    assert "markdown: /views/atlas.md" in text and "data: /views/atlas.json" in text
    assert "# Résumé" in text
    for key, file, mime in [("markdown", md, "text/markdown"), ("data", data, "application/json")]:
        attrs = card["attrs"]
        assert attrs[key + "_pointer"] == report[key + "_pointer"]
        assert attrs[key + "_sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
        http.request("GET", report[key + "_pointer"])
        response = http.getresponse()
        assert response.status == 200 and response.read() == file.read_bytes()
        assert response.headers["Content-Type"] == mime + "; charset=utf-8"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
    for query, expected in [("LYSIS", 1), ("TLa", 1), ("CHMARK", 1), ("%25", 0)]:
        http.request("GET", "/api/views?q=" + query)
        assert len(json.load(http.getresponse())["views"]) == expected
    replacement = cli(*registration)
    assert replacement["supersedes"] == report["card_id"]
    assert replacement["visibility"] == "private"
    assert cli("view", "show", "atlas")["markdown"] is None
    assert "Benchmark" in runner.invoke(app, ["view", "show", "atlas"]).stdout
    assert runner.invoke(app, ["view", "show", report["card_id"]]).exit_code == 1
    base = packs_dir() / "ai-bio" / "views/atlas"
    for file, pointer in [(md, "index.md"), (data, "data.json")]:
        assert (base / (report["card_id"] + file.suffix)).read_bytes() == file.read_bytes()
        assert not (base / pointer).exists()
    for slug in [
        "atlas.md",
        "atlas.json",
        "../outside.md",
        "..%2foutside.json",
        "Bad.md",
        "atlas/index.md",
    ]:
        http.request("GET", "/views/" + slug)
        response = http.getresponse()
        assert response.status == 404 and "error" in json.load(response)
    (base / "index.md").symlink_to(md)
    http.request("GET", "/views/atlas.md")
    response = http.getresponse()
    assert response.status == 404 and json.load(response)["error"]
    with connect(data_dir()) as con:
        con.execute(
            "UPDATE card SET attrs=json_merge_patch(attrs, ?) WHERE card_id=?",
            [
                json.dumps({"markdown_file": str(md), "data_file": str(data)}),
                replacement["card_id"],
            ],
        )
    unsafe = cli("view", "show", "atlas")
    assert unsafe["markdown"] is None and unsafe["data"] is None


@pytest.mark.parametrize(
    ("flag", "content"),
    [
        ("--markdown", b"  "),
        ("--markdown", b"\xff"),
        ("--data", b""),
        ("--data", b"broken"),
        ("--data", b"\xff"),
    ],
)
def test_invalid_companion(
    tmp_path: Path, registration: list[str], flag: str, content: bytes
) -> None:
    first = cli(*registration)
    invalid = tmp_path / "invalid"
    invalid.write_bytes(content)
    assert runner.invoke(app, [*registration, flag, str(invalid)]).exit_code == 1
    assert cli("view", "show", "atlas")["card_id"] == first["card_id"]


@pytest.fixture
def cards(tmp_path: Path, registration: list[str], monkeypatch: pytest.MonkeyPatch) -> str:
    md = tmp_path / "view.md"
    md.write_text("companion needle")
    view = cli(*registration, "--markdown", str(md), "--private")
    with connect(data_dir()) as con:
        for cid, kind, place in [
            ("digest", "dig", COUNTRY),
            ("raw", "highlight", HUB),
            ("unrelated", "reading", OTHER),
        ]:
            con.execute(
                """INSERT INTO card(card_id, kind, layer, title, as_of, producer, attrs)
                        VALUES (?, ?, 'research', ?, '2099-01-01', 'test', ?)""",
                [cid, kind, "Observation " + cid, '{"trigger":{"topic":"topic:ai.vision"}}'],
            )
            con.execute("INSERT INTO card_place VALUES (?, ?, 'subject')", [cid, place])
        con.execute("""INSERT INTO evidence(evidence_id, source_ref, quote, claim)
                       VALUES ('e', 'example', 'unique quotation', 'specific claim')""")
        con.execute("INSERT INTO card_evidence VALUES ('digest', 'e')")
        corridor = f"corridor:{HUB}~{OTHER}"
        for scope, metric, counting, direction in [
            (HUB, "papers", "fractional", ""),
            (corridor, "talent_flow", "whole", f"{HUB}>{OTHER}"),
        ]:
            con.execute(
                """INSERT INTO metric(scope_id, topic_id, period_start, grain, metric_id, counting, direction, value)
                           VALUES (?, 'topic:*', '2026-11-30', 'week', ?, ?, ?, 7)""",
                [scope, metric, counting, direction],
            )
    cards_dir = packs_dir() / "ai-bio" / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    (cards_dir / "digest.md").write_text("x" * 4500 + " narrative match")
    monkeypatch.delenv("ATLAS_DOSSIER_TEST", raising=False)
    env = default_env_path()
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text("ATLAS_DOSSIER_TEST=loaded\n")
    return str(view["card_id"])


def test_search(cards: str) -> None:
    def search(*args: str) -> list[str]:
        return [c["card_id"] for c in cli("card", "search", *args)]

    assert search("-q", "NARRATIVE") == ["digest"]
    assert search("-q", "quotation") == search("-q", "specific claim") == ["digest"]
    assert search("-q", "needle") == [cards]
    assert search("-q", "analysis") == [cards]
    assert search("--place", HUB, "--layer", "research") == ["digest", "raw"]
    assert search("--place", COUNTRY, "--kind", "highlight") == ["raw"]
    assert search("--topic", "topic:ai") == [cards]
    assert search("--place", HUB, "--public-only") == ["digest", "raw"]
    assert set(search("--limit", "2")) == {"digest", cards}
    hit = cli("card", "search", "-q", "narrative")[0]
    assert "narrative match" in hit["excerpt"] and len(hit["excerpt"]) <= 200
    assert hit["evidence_counts"] == {"total": 1, "verified": 0}
    for option, value in [
        ("--limit", "0"),
        ("--limit", "101"),
        ("--kind", "other"),
        ("--layer", "other"),
        ("--place", "unknown"),
    ]:
        assert runner.invoke(app, ["card", "search", option, value]).exit_code == 1
    assert "ATLAS_DOSSIER_TEST" not in os.environ


def test_place_and_corridor_briefs(cards: str) -> None:
    with connect(data_dir()) as con:
        con.execute("""INSERT INTO entity(entity_id, entity_type, name, kind) VALUES
            ('instrument:test:rule', 'instrument', 'Rule', 'executive'),
            ('instrument:test:market', 'instrument', 'Forecast', 'market')""")
        con.execute("""INSERT INTO event(event_id, event_type, occurred_at, time_precision,
            derivation, source, producer, attrs) VALUES ('stage', 'instrument.stage_changed',
            '2026-11-30', 'day', 'source', 'test', 'test', '{"stage":"passed"}')""")
        con.execute("INSERT INTO event_entity VALUES ('stage', 'instrument:test:rule', 'subject')")
        con.execute(
            "INSERT INTO event_place VALUES ('stage', ?, 'issuer', 1, 'jurisdiction')", [HUB]
        )
        con.execute(
            "INSERT INTO relation(subject, predicate, object) VALUES ('instrument:test:market', 'concerns', ?)",
            [COUNTRY],
        )
        con.execute("INSERT INTO series VALUES ('instrument:test:market:yes', '2026-11-30', 0.75)")
    place = cli("brief", HUB, "--days", "14")
    assert [c["title"] for c in place["instruments"]] == ["Rule"]
    assert [c["value"] for c in place["markets"]] == [0.75]
    assert place["layers"]["policy"]["profile"]["not_ingested"] == ["test"]
    assert set(place["layers"]) == set(api.LAYERS)
    for entry in place["layers"].values():
        start, end = (date.fromisoformat(entry["window"][k]) for k in ("start", "end"))
        assert (end - start).days == 14
        assert "not_ingested" in entry["profile"]
    metric = place["layers"]["research"]["metrics"][0]
    assert metric["value"] == 7 and "series" not in metric
    by_id = {c["card_id"]: c for c in place["syntheses"]}
    assert set(by_id) == {"digest", cards}
    assert len(by_id["digest"]["body"]) == 4000 and by_id[cards]["body"] == "companion needle"
    public = cli("brief", HUB, "--topic", "topic:ai", "--public-only")
    assert [c["card_id"] for c in public["syntheses"]] == ["digest"]
    corridor = cli("brief", f"{OTHER}~{HUB}", "--days", "14")
    assert corridor["scope"] == f"corridor:{HUB}~{OTHER}"
    assert corridor == cli("brief", corridor["scope"], "--days", "14")
    assert [c["card_id"] for c in corridor["syntheses"]] == [cards]
    flow = corridor["layers"]["talent"]["metrics"][0]
    assert flow["value"] == 7 and list(flow["directions"].values()) == [7]
    assert "series" not in flow and "profile" not in corridor["layers"]["research"]
    for args in [[HUB, "--days", "0"], ["place:bad:id"], [f"{HUB}~{HUB}"]]:
        assert runner.invoke(app, ["brief", *args]).exit_code == 1
    assert "ATLAS_DOSSIER_TEST" not in os.environ


def test_pointer_update_rolls_back(
    tmp_path: Path, registration: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    md, values = tmp_path / "view.md", tmp_path / "view.json"
    md.write_text("first")
    values.write_text("false")
    opts = [*registration, "--markdown", str(md), "--data", str(values)]
    first = cli(*opts)
    base = packs_dir() / "ai-bio" / "views/atlas"
    before = {p.name: p.read_bytes() for p in base.iterdir()}
    md.write_text("second")
    replace = Path.replace

    def interrupt(path: Path, target: Path) -> Path:
        if target == base / "data.json" and path.name == "data.json":
            raise OSError("injected pointer failure")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", interrupt)
    failed = runner.invoke(app, opts)
    assert failed.exit_code == 1 and "injected pointer failure" in failed.output
    assert cli("view", "show", "atlas")["card_id"] == first["card_id"]
    assert {p.name: p.read_bytes() for p in base.iterdir()} == before
