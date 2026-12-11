from __future__ import annotations

import hashlib
import json
import shutil
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import duckdb
import pytest
from typer.testing import CliRunner

from region_atlas import dig, http, metrics, pack, server
from region_atlas.cli import app
from region_atlas.store import (
    WorkspaceError,
    config_path,
    connect,
    data_dir,
    init_workspace,
    load_config,
    packs_dir,
    registry_text,
    store_path,
)

runner = CliRunner()


def cli(*args: str, input_text: str | None = None) -> Any:
    res = runner.invoke(app, ["--json", *args], input=input_text)
    assert res.exit_code == 0, (res.output, res.exception)
    return json.loads(res.stdout)


@contextmanager
def _http_server(workspace: Path) -> Iterator[HTTPConnection]:
    prev = getattr(server.Handler, "app", None)
    server.Handler.app = dig.Broker(workspace)
    with ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", httpd.server_port)
        try:
            yield conn
        finally:
            conn.close()
            httpd.shutdown()
            thread.join()
            server.Handler.app = prev  # type: ignore[assignment]


def _get_json(conn: HTTPConnection, path: str) -> tuple[int, Any]:
    conn.request("GET", path)
    resp = conn.getresponse()
    body = resp.read()
    return resp.status, json.loads(body)


def test_config_resolution_and_runtime_workspace_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = data_dir()
    # 1. Default fallback: <XDG_DATA_HOME>/region-atlas/packs
    default_cfg = load_config()
    assert default_cfg.packs_dir == ws / "packs"
    assert default_cfg.default_pack == "ai-bio"
    assert default_cfg.vault_overlays == ()

    # 2. config.toml configures packs_dir (expanding ~), default_pack, and vault_overlays.
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))
    overlay_dir = tmp_path / "fake-home" / "Notes"
    overlay_dir.mkdir(parents=True)
    cfg_file = config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        'packs_dir = "~/AtlasPacks"\ndefault_pack = "custom-pack"\nvault_overlays = ["~/Notes"]\n',
        encoding="utf-8",
    )
    from_toml = load_config()
    assert from_toml.packs_dir == tmp_path / "fake-home" / "AtlasPacks"
    assert from_toml.default_pack == "custom-pack"
    assert from_toml.vault_overlays == (overlay_dir,)

    # 3. $REGION_ATLAS_PACKS_DIR overrides config.toml packs_dir while preserving other fields.
    override_dir = tmp_path / "env-packs"
    monkeypatch.setenv("REGION_ATLAS_PACKS_DIR", str(override_dir))
    from_env = load_config()
    assert from_env.packs_dir == override_dir
    assert from_env.default_pack == "custom-pack"
    assert from_env.vault_overlays == (overlay_dir,)
    assert packs_dir() == override_dir

    # 4. init creates only evidence/sha256, sessions, and store.duckdb inside $XDG_DATA_HOME.
    init_workspace(ws)
    assert (ws / "evidence" / "sha256").is_dir()
    assert (ws / "sessions").is_dir()
    assert store_path(ws).is_file()
    assert not (ws / "cards").exists()
    assert not (ws / "views").exists()
    assert {p.name for p in ws.iterdir()} == {"evidence", "sessions", "store.duckdb"}
    assert (override_dir / "places.toml").is_file()
    assert (override_dir / "ai-bio" / "pack.toml").is_file()


def test_zero_loss_store_deletion_and_offline_index_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packs_root = tmp_path / "packs"
    cfg_file = config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(f'packs_dir = "{packs_root}"\n', encoding="utf-8")

    ws = data_dir()
    cli("init")

    # Emit a card citing an HTTPS source captured into evidence/sha256/ during emit.
    source_text = (
        "Official notice: Shenzhen Bay medical imaging laboratories expanded clinical GPU clusters "
        "in November 2026 across three hospital consortia."
    )
    digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    monkeypatch.setattr(dig, "request", lambda *a, **kw: source_text.encode("utf-8"))

    # Emit a card with verified evidence + multiline and special-character frontmatter fields.
    special_title = 'Shenzhen: "GPU" & #1 Cluster — true: [v1]'
    special_question = "Line one: why did Shenzhen expand?\nLine two: 'quotes' & #comments"
    special_summary = "Summary: 100% verified — multiline\nspecial: [a, b]"
    special_body = "## Findings\n\nParagraph with --- separator and unicode: 深圳.\n"
    card_payload = {
        "title": special_title,
        "question": special_question,
        "summary": special_summary,
        "body": special_body,
        "layer": "research",
        "start": "2026-10-01",
        "end": "2026-11-30",
        "topic": "topic:ai.vision",
        "topics": ["topic:ai.vision"],
        "places": [
            {"place_id": "place:hub:shenzhen", "role": "subject"},
            {"place_id": "place:hub:hong-kong", "role": "target"},
        ],
        "evidence": [
            {
                "source": "https://example.test/shenzhen-notice",
                "quote": "expanded clinical GPU clusters in November 2026",
                "claim": "Clinical GPU clusters expanded in Nov 2026",
            }
        ],
    }
    emitted = cli("card", "emit", "-f", "-", input_text=json.dumps(card_payload))
    card_id = emitted["card_id"]
    assert emitted["evidence"][0]["verified"] is True
    assert (ws / "evidence" / "sha256" / digest).is_file()
    card_file = packs_root / "ai-bio" / "cards" / f"{card_id}.md"
    assert card_file.is_file()
    parsed_meta, parsed_body = pack.parse_card_file(card_file)
    assert parsed_meta["title"] == special_title
    assert parsed_meta["question"] == " ".join(special_question.split())
    assert parsed_meta["summary"] == special_summary
    assert "\n" in parsed_meta["summary"]
    assert parsed_body.strip() == special_body.strip()

    # Register a dual-representation view (v1 -> superseded by v2).
    html1 = tmp_path / "dual_v1.html"
    html2 = tmp_path / "dual_v2.html"
    md1 = tmp_path / "dual_v1.md"
    md2 = tmp_path / "dual_v2.md"
    data2 = tmp_path / "dual_v2.json"
    html1.write_text("<!doctype html><h1>Dual V1</h1>", encoding="utf-8")
    html2.write_text("<!doctype html><h1>Dual V2</h1>", encoding="utf-8")
    md1.write_text("# Dual V1 summary\n", encoding="utf-8")
    md2.write_text("# Dual V2 summary\n\nUpdated revision.\n", encoding="utf-8")
    data2.write_text('{"rev": 2, "hubs": ["shenzhen", "hong-kong"]}', encoding="utf-8")

    v1 = cli(
        "view",
        "register",
        str(html1),
        "--slug",
        "gba-dual-view",
        "--title",
        "GBA Dual View",
        "--summary",
        "First revision",
        "--place",
        "place:hub:shenzhen",
        "--markdown",
        str(md1),
        "--layer",
        "research",
    )
    v2 = cli(
        "view",
        "register",
        str(html2),
        "--slug",
        "gba-dual-view",
        "--title",
        "GBA Dual View",
        "--summary",
        "Second revision",
        "--place",
        "place:hub:shenzhen",
        "--place",
        "place:hub:hong-kong:target",
        "--markdown",
        str(md2),
        "--data",
        str(data2),
        "--layer",
        "research",
    )
    assert v2["supersedes"] == v1["card_id"]

    # Register a pure-HTML view without --markdown or --data (tests .meta.json recovery).
    pure_html = tmp_path / "pure.html"
    pure_html.write_text("<!doctype html><h1>Pure HTML View</h1>", encoding="utf-8")
    pure_v = cli(
        "view",
        "register",
        str(pure_html),
        "--slug",
        "gba-pure-html",
        "--title",
        "GBA Pure HTML",
        "--summary",
        "Standalone HTML without Markdown companion",
        "--place",
        "place:hub:shenzhen",
        "--layer",
        "research",
    )
    assert (
        packs_root / "ai-bio" / "views" / "gba-pure-html" / f"{pure_v['card_id']}.meta.json"
    ).is_file()
    assert not (packs_root / "ai-bio" / "views" / "gba-pure-html" / "index.md").exists()

    # Write events/*.jsonl, series/*.jsonl, and sessions/<id>/context.json.
    events_dir = packs_root / "ai-bio" / "events"
    series_dir = packs_root / "ai-bio" / "series"
    events_dir.mkdir(parents=True, exist_ok=True)
    series_dir.mkdir(parents=True, exist_ok=True)
    (events_dir / "_entities.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "record_type": "entity",
                        "entity_id": "org:local:sz-lab",
                        "entity_type": "org",
                        "name": "Shenzhen Imaging Lab",
                        "kind": "university",
                    }
                ),
                json.dumps(
                    {
                        "record_type": "entity",
                        "entity_id": "instrument:polymarket:gba-ai",
                        "entity_type": "instrument",
                        "name": "GBA AI Benchmark Market",
                        "kind": "market",
                    }
                ),
                json.dumps(
                    {
                        "record_type": "relation",
                        "subject": "instrument:polymarket:gba-ai",
                        "predicate": "concerns",
                        "object": "place:hub:shenzhen",
                        "producer": "test",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (events_dir / "openalex.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "record_type": "event",
                        "event_id": "evt:doi:10.1000/sz-001",
                        "event_type": "work.published",
                        "occurred_at": "2026-11-10",
                        "time_precision": "day",
                        "derivation": "source",
                        "source": "openalex",
                        "producer": "test-ingest",
                        "title": "Shenzhen clinical pathology foundation model",
                        "entities": [{"entity_id": "org:local:sz-lab", "role": "affiliation"}],
                        "places": [
                            {
                                "place_id": "place:hub:shenzhen",
                                "role": "subject",
                                "weight": 0.75,
                                "basis": "affiliation",
                            }
                        ],
                        "topics": [
                            {"topic_id": "topic:ai.vision", "weight": 1.0, "method": "test"}
                        ],
                    }
                ),
                json.dumps(
                    {
                        "record_type": "ingest_window",
                        "source": "openalex",
                        "period_start": "2026-10-01",
                        "period_end": "2026-11-30",
                        "producer": "test-ingest",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (series_dir / "polymarket.jsonl").write_text(
        json.dumps(
            {
                "record_type": "series",
                "series_id": "instrument:polymarket:gba-ai:yes",
                "ts": "2026-11-15 00:00:00.000000+00",
                "value": 0.64,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    sess_dir = ws / "sessions" / "01TESTSESSION0000000000000"
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / "context.json").write_text(
        json.dumps(
            {
                "places": ["place:hub:shenzhen"],
                "layer": "research",
                "question": "Check Shenzhen clusters",
                "resolved_agent": "codex/test-model",
            }
        ),
        encoding="utf-8",
    )

    # Initial index to establish baseline read-model state from all files.
    cli("index")

    def snapshot_queries() -> dict[str, Any]:
        with connect(ws, read_only=True) as con:
            sess_rows = con.execute(
                "SELECT session_id, agent_session_id, status, transcript_path"
                " FROM session ORDER BY session_id"
            ).fetchall()
            card_chain = con.execute(
                "SELECT card_id, supersedes, pack, visibility FROM card ORDER BY card_id"
            ).fetchall()
        return {
            "brief": cli("brief", "place:hub:shenzhen", "--days", "60"),
            "search": cli("card", "search", "--place", "place:hub:shenzhen"),
            "card_show": cli("card", "show", card_id),
            "dual_view": cli("view", "show", "gba-dual-view"),
            "pure_view": cli("view", "show", "gba-pure-html"),
            "metrics": cli(
                "metrics", "query", "--metric", "papers", "--scope", "place:hub:shenzhen"
            ),
            "sessions": sess_rows,
            "card_chain": card_chain,
        }

    before = snapshot_queries()
    assert {r["topic_id"]: r["value"] for r in before["metrics"]} == {
        "topic:*": pytest.approx(0.75),
        "topic:ai": pytest.approx(0.75),
        "topic:ai.vision": pytest.approx(0.75),
    }
    assert before["dual_view"]["supersedes"] == v1["card_id"]
    assert before["dual_view"]["data"] == {"rev": 2, "hubs": ["shenzhen", "hong-kong"]}
    assert before["pure_view"]["card_id"] == pure_v["card_id"]
    assert before["pure_view"]["markdown"] is None
    assert before["sessions"] == [
        (
            "01TESTSESSION0000000000000",
            "codex/test-model",
            "failed",
            "sessions/01TESTSESSION0000000000000/transcript.jsonl",
        )
    ]

    # Delete store.duckdb completely and disable network calls.
    db_file = store_path(ws)
    db_file.unlink()
    wal_file = db_file.with_name(db_file.name + ".wal")
    wal_file.unlink(missing_ok=True)
    assert not db_file.exists()

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is forbidden during offline index rebuild")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    monkeypatch.setattr(http, "request", _forbid_network)
    monkeypatch.setattr(dig, "request", _forbid_network)

    rebuilt = cli("index")
    assert rebuilt["evidence_checked"] >= 1
    assert rebuilt["evidence_not_found"] == 0
    assert db_file.is_file()

    after = snapshot_queries()
    assert after == before


def _write_cn_credit_pack(packs_root: Path) -> None:
    places_toml = packs_root / "places.toml"
    base_places = (
        places_toml.read_text(encoding="utf-8")
        if places_toml.is_file()
        else registry_text("places")
    )
    places_toml.write_text(
        base_places
        + """
[places."place:iso:CN-SD"]
name = "Shandong"
level = "subnational"
lat = 36.65
lon = 117.12
relations = [{ parent = "place:iso:CN", relation = "admin_parent" }]

[places."place:iso:CN-GZ"]
name = "Guizhou"
level = "subnational"
lat = 26.65
lon = 106.63
relations = [{ parent = "place:iso:CN", relation = "admin_parent" }]

[places."place:hub:zhuhai"]
name = "Zhuhai"
level = "hub"
lat = 22.27
lon = 113.57
relations = [
  { parent = "place:iso:CN-GD", relation = "admin_parent" },
  { parent = "place:bloc:gba", relation = "member_of", valid_from = "2019-02-18" },
]
""",
        encoding="utf-8",
    )

    cn_dir = packs_root / "cn-credit"
    cn_dir.mkdir(parents=True, exist_ok=True)
    (cn_dir / "pack.toml").write_text(
        """
[pack]
id = "cn-credit"
label = "China Local Credit"

[layers.credit]
label = "Credit"
color = "#d97706"
window_days = 180
place_metrics = ["bond_issuance_cny"]
corridor_metric = "offshore_issuance"
order = 10

[event_types]
"bond.issued" = { layer = "credit", description = "Onshore local bond issuance" }
"offshore.issued" = { layer = "credit", description = "Cross-border offshore bond issuance" }

[metrics.bond_issuance_cny]
label = "CNY bond issuance"
event_types = ["bond.issued"]
unit = "CNY"
currency = "CNY"
derivations = ["source"]
sources = ["cn-credit-feed"]
aggregate = "sum_value"
scope_kind = "place"
version = 1

[metrics.offshore_issuance]
label = "Offshore issuance (CNY)"
event_types = ["offshore.issued"]
unit = "CNY"
currency = "CNY"
derivations = ["source"]
sources = ["cn-credit-feed"]
aggregate = "sum_value"
scope_kind = "corridor"
version = 1

[topics.credit]
label = "Credit"

[topics."credit.lgfv"]
label = "LGFV"
""",
        encoding="utf-8",
    )


def test_multipack_cn_credit_sum_value_currency_safety_and_dynamic_api(tmp_path: Path) -> None:
    packs_root = tmp_path / "packs"
    cfg_file = config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(f'packs_dir = "{packs_root}"\n', encoding="utf-8")

    ws = data_dir()
    cli("init")
    _write_cn_credit_pack(packs_root)

    events_dir = packs_root / "cn-credit" / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    events = [
        # CNY events: Zhuhai (120M), Shandong (300M), Guizhou (80M) -> CN total 500M
        {
            "record_type": "event",
            "event_id": "evt:cn-credit:zhuhai-cny-1",
            "event_type": "bond.issued",
            "occurred_at": "2026-11-10",
            "time_precision": "day",
            "value": 120_000_000.0,
            "unit": "CNY",
            "currency": "CNY",
            "value_kind": "exact",
            "derivation": "source",
            "source": "cn-credit-feed",
            "producer": "cn-credit-ingest",
            "title": "Zhuhai LGFV MTN",
            "places": [
                {"place_id": "place:hub:zhuhai", "role": "subject", "weight": 1.0, "basis": "hq"}
            ],
            "topics": [{"topic_id": "topic:credit.lgfv", "weight": 1.0, "method": "source"}],
        },
        {
            "record_type": "event",
            "event_id": "evt:cn-credit:sd-cny-1",
            "event_type": "bond.issued",
            "occurred_at": "2026-11-11",
            "time_precision": "day",
            "value": 300_000_000.0,
            "unit": "CNY",
            "currency": "CNY",
            "value_kind": "exact",
            "derivation": "source",
            "source": "cn-credit-feed",
            "producer": "cn-credit-ingest",
            "title": "Shandong municipal bond",
            "places": [
                {"place_id": "place:iso:CN-SD", "role": "subject", "weight": 1.0, "basis": "hq"}
            ],
            "topics": [{"topic_id": "topic:credit.lgfv", "weight": 1.0, "method": "source"}],
        },
        {
            "record_type": "event",
            "event_id": "evt:cn-credit:gz-cny-1",
            "event_type": "bond.issued",
            "occurred_at": "2026-11-12",
            "time_precision": "day",
            "value": 80_000_000.0,
            "unit": "CNY",
            "currency": "CNY",
            "value_kind": "exact",
            "derivation": "source",
            "source": "cn-credit-feed",
            "producer": "cn-credit-ingest",
            "title": "Guizhou refinancing note",
            "places": [
                {"place_id": "place:iso:CN-GZ", "role": "subject", "weight": 1.0, "basis": "hq"}
            ],
            "topics": [{"topic_id": "topic:credit.lgfv", "weight": 1.0, "method": "source"}],
        },
        # USD event on Zhuhai — MUST NOT mix into CNY sum_value metric.
        {
            "record_type": "event",
            "event_id": "evt:cn-credit:zhuhai-usd-1",
            "event_type": "bond.issued",
            "occurred_at": "2026-11-10",
            "time_precision": "day",
            "value": 999_000_000.0,
            "unit": "USD",
            "currency": "USD",
            "value_usd": 999_000_000.0,
            "value_kind": "exact",
            "derivation": "source",
            "source": "cn-credit-feed",
            "producer": "cn-credit-ingest",
            "title": "Zhuhai USD note (excluded from CNY metric)",
            "places": [
                {"place_id": "place:hub:zhuhai", "role": "subject", "weight": 1.0, "basis": "hq"}
            ],
            "topics": [{"topic_id": "topic:credit.lgfv", "weight": 1.0, "method": "source"}],
        },
        # Inferred CNY event — MUST NOT enter metrics.
        {
            "record_type": "event",
            "event_id": "evt:cn-credit:zhuhai-inferred",
            "event_type": "bond.issued",
            "occurred_at": "2026-11-10",
            "time_precision": "day",
            "value": 50_000_000.0,
            "unit": "CNY",
            "currency": "CNY",
            "derivation": "inferred",
            "source": "agent",
            "producer": "dig",
            "places": [
                {
                    "place_id": "place:hub:zhuhai",
                    "role": "subject",
                    "weight": 1.0,
                    "basis": "mention",
                }
            ],
        },
        # Offshore CNY corridor: Zhuhai -> Hong Kong (rolls up to CN-GD -> CN-HK too).
        {
            "record_type": "event",
            "event_id": "evt:cn-credit:offshore-cny-1",
            "event_type": "offshore.issued",
            "occurred_at": "2026-11-13",
            "time_precision": "day",
            "value": 250_000_000.0,
            "unit": "CNY",
            "currency": "CNY",
            "value_kind": "exact",
            "derivation": "source",
            "source": "cn-credit-feed",
            "producer": "cn-credit-ingest",
            "title": "Guangdong offshore dim sum issuance via HK",
            "places": [
                {"place_id": "place:hub:zhuhai", "role": "origin", "weight": 1.0, "basis": "hq"},
                {
                    "place_id": "place:hub:hong-kong",
                    "role": "destination",
                    "weight": 1.0,
                    "basis": "jurisdiction",
                },
            ],
            "topics": [{"topic_id": "topic:credit.lgfv", "weight": 1.0, "method": "source"}],
        },
        # Offshore USD corridor — MUST NOT mix into CNY offshore_issuance.
        {
            "record_type": "event",
            "event_id": "evt:cn-credit:offshore-usd-1",
            "event_type": "offshore.issued",
            "occurred_at": "2026-11-13",
            "time_precision": "day",
            "value": 400_000_000.0,
            "unit": "USD",
            "currency": "USD",
            "value_usd": 400_000_000.0,
            "derivation": "source",
            "source": "cn-credit-feed",
            "producer": "cn-credit-ingest",
            "places": [
                {"place_id": "place:hub:zhuhai", "role": "origin", "weight": 1.0, "basis": "hq"},
                {
                    "place_id": "place:hub:hong-kong",
                    "role": "destination",
                    "weight": 1.0,
                    "basis": "jurisdiction",
                },
            ],
        },
    ]
    (events_dir / "cn-credit-feed.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )

    cli("index")

    # Register a cn-credit view in the second pack.
    html_file = tmp_path / "credit_stress.html"
    html_file.write_text("<!doctype html><h1>CN Local Credit Stress</h1>", encoding="utf-8")
    view_rep = cli(
        "view",
        "register",
        str(html_file),
        "--pack",
        "cn-credit",
        "--slug",
        "cn-local-credit-stress",
        "--title",
        "CN Local Credit Stress",
        "--summary",
        "Provincial and GBA LGFV spreads",
        "--layer",
        "credit",
        "--place",
        "place:hub:zhuhai",
        "--place",
        "place:iso:CN-SD",
    )
    assert view_rep["pack"] == "cn-credit"
    assert (packs_root / "cn-credit" / "views" / "cn-local-credit-stress" / "index.html").is_file()

    # Check CNY sum_value currency safety and roll-up from hub:zhuhai -> CN-GD, bloc:gba, CN.
    with connect(ws, read_only=True) as con:
        by_scope = {
            r["scope_id"]: r["value"]
            for r in metrics.query(
                con,
                metric_id="bond_issuance_cny",
                grain="month",
                topics=["topic:*"],
            )
        }
        assert by_scope["place:hub:zhuhai"] == pytest.approx(120_000_000.0)
        assert by_scope["place:iso:CN-GD"] == pytest.approx(120_000_000.0)
        assert by_scope["place:bloc:gba"] == pytest.approx(120_000_000.0)
        assert by_scope["place:iso:CN-SD"] == pytest.approx(300_000_000.0)
        assert by_scope["place:iso:CN-GZ"] == pytest.approx(80_000_000.0)
        assert by_scope["place:iso:CN"] == pytest.approx(500_000_000.0)

        corridors = {
            (r["scope_id"], r["direction"]): r["value"]
            for r in metrics.query(
                con,
                metric_id="offshore_issuance",
                grain="month",
                topics=["topic:*"],
            )
        }
        assert corridors[
            ("corridor:place:iso:CN-GD~place:iso:CN-HK", "place:iso:CN-GD>place:iso:CN-HK")
        ] == pytest.approx(250_000_000.0)
        assert corridors[
            (
                "corridor:place:hub:hong-kong~place:hub:zhuhai",
                "place:hub:zhuhai>place:hub:hong-kong",
            )
        ] == pytest.approx(250_000_000.0)

    # Verify /api/meta, /api/map?layer=credit, /api/cards?layer=credit, and /views/<slug> via HTTP.
    with _http_server(ws) as conn:
        status, meta = _get_json(conn, "/api/meta")
        assert status == 200
        assert "credit" in meta["layers"]
        assert meta["layer_defs"]["credit"]["color"] == "#d97706"
        assert meta["layer_defs"]["credit"]["label"] == "Credit"
        assert meta["metric_labels"]["bond_issuance_cny"] == "CNY bond issuance"

        status, map_payload = _get_json(
            conn, "/api/map?layer=credit&start=2026-10-01&end=2026-12-01&zoom=5"
        )
        assert status == 200
        bubbles = {p["place_id"]: p["value"] for p in map_payload["places"]}
        assert bubbles["place:hub:zhuhai"] == pytest.approx(120_000_000.0)
        arcs = {a["corridor_id"]: a for a in map_payload["corridors"]}
        cid = "corridor:place:hub:hong-kong~place:hub:zhuhai"
        assert cid in arcs
        assert arcs[cid]["value"] == pytest.approx(250_000_000.0)
        assert arcs[cid]["directions"] == {
            "place:hub:zhuhai>place:hub:hong-kong": pytest.approx(250_000_000.0)
        }

        status, cards_payload = _get_json(
            conn, "/api/cards?layer=credit&start=2026-10-01&end=2026-12-01&zoom=5"
        )
        assert status == 200
        card_ids = {c["card_id"] for c in cards_payload["cards"]}
        assert view_rep["card_id"] in card_ids

        conn.request("GET", "/views/cn-local-credit-stress")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "CN Local Credit Stress" in body
        assert "sandbox allow-scripts" in resp.headers.get("Content-Security-Policy", "")


@pytest.mark.parametrize(
    ("kind", "extra_toml", "match"),
    [
        (
            "layer",
            """
[pack]
id = "dup"
[layers.research]
label = "Dup"
color = "#000000"
window_days = 30
""",
            "layer 'research'",
        ),
        (
            "metric",
            """
[pack]
id = "dup"
[layers.dup_layer]
label = "Dup"
color = "#000000"
window_days = 30
[event_types]
"dup.event" = { layer = "dup_layer" }
[metrics.papers]
event_types = ["dup.event"]
unit = "items"
derivations = ["source"]
sources = ["dup"]
aggregate = "count"
scope_kind = "place"
version = 1
""",
            "metric 'papers'",
        ),
        (
            "topic",
            """
[pack]
id = "dup"
[topics.ai]
label = "Duplicate AI"
""",
            "topic 'ai'",
        ),
        (
            "sum_value_no_currency",
            """
[pack]
id = "dup"
[layers.dup_layer]
label = "Dup"
color = "#000000"
window_days = 30
[event_types]
"dup.event" = { layer = "dup_layer" }
[metrics.dup_sum]
event_types = ["dup.event"]
unit = "CNY"
derivations = ["source"]
sources = ["dup"]
aggregate = "sum_value"
scope_kind = "place"
version = 1
""",
            "needs a currency",
        ),
    ],
)
def test_cross_pack_collisions_and_invalid_sum_value_fail_fast(
    tmp_path: Path, kind: str, extra_toml: str, match: str
) -> None:
    packs_root = tmp_path / f"packs-{kind}"
    cfg_file = config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(f'packs_dir = "{packs_root}"\n', encoding="utf-8")

    ws = data_dir()
    init_workspace(ws)
    dup_dir = packs_root / "dup"
    dup_dir.mkdir(parents=True, exist_ok=True)
    (dup_dir / "pack.toml").write_text(extra_toml, encoding="utf-8")

    with pytest.raises(WorkspaceError, match=match):
        pack.rebuild_index(ws)


def test_cross_pack_view_slug_collision_fails_fast(tmp_path: Path) -> None:
    packs_root = tmp_path / "packs"
    cfg_file = config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(f'packs_dir = "{packs_root}"\n', encoding="utf-8")

    ws = data_dir()
    cli("init")
    _write_cn_credit_pack(packs_root)
    cli("index")

    html = tmp_path / "v.html"
    html.write_text("<h1>Shared slug</h1>", encoding="utf-8")
    cli(
        "view",
        "register",
        str(html),
        "--pack",
        "ai-bio",
        "--slug",
        "shared-slug",
        "--title",
        "AI Bio View",
        "--place",
        "place:hub:shenzhen",
    )

    # 1. Registering the same slug into a different pack fails fast via CLI.
    dup_res = runner.invoke(
        app,
        [
            "view",
            "register",
            str(html),
            "--pack",
            "cn-credit",
            "--slug",
            "shared-slug",
            "--title",
            "CN Credit View",
            "--place",
            "place:hub:zhuhai",
        ],
    )
    assert dup_res.exit_code == 1
    assert "shared-slug" in dup_res.output

    # 2. Duplicate slug on disk across two packs fails fast during index rebuild.
    dup_view_dir = packs_root / "cn-credit" / "views" / "shared-slug"
    dup_view_dir.mkdir(parents=True, exist_ok=True)
    pack.write_view_meta(
        dup_view_dir,
        "01COLLIDINGVIEW00000000000",
        {
            "card_id": "01COLLIDINGVIEW00000000000",
            "kind": "view",
            "title": "Colliding",
            "places": [{"place_id": "place:hub:zhuhai", "role": "subject"}],
        },
    )
    with pytest.raises(WorkspaceError, match="view slug 'shared-slug'"):
        pack.rebuild_index(ws)


def test_readonly_vault_overlays_index_private_notes_without_mutation(tmp_path: Path) -> None:
    packs_root = tmp_path / "packs"
    overlay_dir = tmp_path / "vault-overlay"
    overlay_dir.mkdir()

    cfg_file = config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        f'packs_dir = "{packs_root}"\nvault_overlays = ["{overlay_dir}"]\n',
        encoding="utf-8",
    )

    cli("init")
    _write_cn_credit_pack(packs_root)

    note = overlay_dir / "Shandong LGFV Field Notes.md"
    note_text = (
        "---\n"
        "title: Shandong LGFV Field Notes\n"
        "places: [place:iso:CN-SD]\n"
        "tags:\n"
        "  - credit/shandong\n"
        "---\n\n"
        "## Observation\n\n"
        "Private field observation about Shandong municipal refinancing.\n"
    )
    note.write_text(note_text, encoding="utf-8")
    ignored = overlay_dir / "Unplaced Scratch.md"
    ignored.write_text("---\ntitle: No places\n---\nIgnored note.\n", encoding="utf-8")

    before_bytes = note.read_bytes()
    before_mtime = note.stat().st_mtime_ns

    summary = cli("index")
    assert summary["notes"] == 1

    # Indexed as kind='note', visibility='private', linked to CN-SD.
    found = cli("card", "search", "--place", "place:iso:CN-SD", "--kind", "note")
    assert len(found) == 1
    assert found[0]["kind"] == "note"
    assert found[0]["visibility"] == "private"
    assert found[0]["title"] == "Shandong LGFV Field Notes"

    # Hidden under --public-only in both card search and brief.
    assert cli("card", "search", "--place", "place:iso:CN-SD", "--public-only") == []
    brief_all = cli("brief", "place:iso:CN-SD", "--days", "180")
    assert any(c["kind"] == "note" for c in brief_all["syntheses"])
    brief_public = cli("brief", "place:iso:CN-SD", "--days", "180", "--public-only")
    assert not any(c["kind"] == "note" for c in brief_public["syntheses"])

    # Overlay file was never modified on disk.
    assert note.read_bytes() == before_bytes
    assert note.stat().st_mtime_ns == before_mtime


def test_legacy_workspace_migrate_prune_and_zero_loss_rebuild(tmp_path: Path) -> None:
    ws = data_dir()
    ws.mkdir(parents=True, exist_ok=True)
    for sub in ("evidence/sha256", "sessions", "cards", "views/legacy-atlas", "opinion"):
        (ws / sub).mkdir(parents=True, exist_ok=True)
    (ws / "opinion" / "old.json").write_text("{}", encoding="utf-8")

    # Build a legacy store.duckdb (without pack column on card or layer_def table).
    init_workspace(ws)
    with connect(ws) as con:
        # Simulate pre-refactor schema by inserting full domain data into legacy store.
        con.execute(
            "INSERT INTO entity (entity_id, entity_type, name, kind) VALUES"
            " ('org:local:legacy-u', 'org', 'Legacy University', 'university'),"
            " ('instrument:polymarket:legacy-m', 'instrument', 'Legacy Market', 'market')"
        )
        con.execute("INSERT INTO alias VALUES ('domain', 'legacy.edu', 'org:local:legacy-u')")
        con.execute(
            "INSERT INTO relation (subject, predicate, object, producer) VALUES"
            " ('instrument:polymarket:legacy-m', 'concerns', 'place:csa:148', 'legacy')"
        )
        con.execute(
            "INSERT INTO event (event_id, event_type, occurred_at, time_precision, derivation,"
            " source, producer, title) VALUES"
            " ('evt:doi:10.1000/legacy-1', 'work.published', '2026-11-04', 'day', 'source',"
            "  'openalex', 'legacy-job', 'Legacy paper')"
        )
        con.execute(
            "INSERT INTO event_entity VALUES ('evt:doi:10.1000/legacy-1', 'org:local:legacy-u', 'affiliation')"
        )
        con.execute(
            "INSERT INTO event_place VALUES"
            " ('evt:doi:10.1000/legacy-1', 'place:csa:148', 'subject', 1.0, 'affiliation')"
        )
        con.execute(
            "INSERT INTO event_topic VALUES ('evt:doi:10.1000/legacy-1', 'topic:ai', 1.0, 'legacy')"
        )
        con.execute(
            "INSERT INTO ingest_window (source, period_start, period_end, producer) VALUES"
            " ('openalex', '2026-11-01', '2026-11-10', 'legacy-job')"
        )
        con.execute(
            "INSERT INTO source_gap (source, period_start, period_end, reason, producer) VALUES"
            " ('research-digest', '2026-11-02', '2026-11-08', 'timeout', 'legacy-digest')"
        )
        con.execute(
            "INSERT INTO series VALUES ('instrument:polymarket:legacy-m:yes', '2026-11-05 00:00:00+00', 0.42)"
        )
        # Legacy dig card with frontmatter-less workspace/cards/<id>.md and verified evidence snapshot.
        snap_text = "Legacy evidence snapshot containing verbatim quote for Boston hub."
        snap_hash = hashlib.sha256(snap_text.encode("utf-8")).hexdigest()
        snap_rel = f"evidence/sha256/{snap_hash}"
        (ws / snap_rel).write_text(snap_text, encoding="utf-8")
        con.execute(
            'INSERT INTO evidence (evidence_id, source_ref, start, "end", quote, claim, verified, snapshot_path)'
            " VALUES ('ev-legacy-1', ?, 36, 65, 'verbatim quote for Boston hub', 'Boston confirmed', TRUE, ?)",
            [f"https://example.test/legacy#sha256={snap_hash}", snap_rel],
        )
        con.execute(
            "INSERT INTO session (session_id, agent_session_id, trigger, transcript_path, status)"
            " VALUES ('01LEGACYSESSION00000000000', 'codex/legacy', '{\"layer\":\"research\"}',"
            "  'sessions/01LEGACYSESSION00000000000/transcript.jsonl', 'done')"
        )
        (ws / "sessions" / "01LEGACYSESSION00000000000").mkdir(parents=True, exist_ok=True)
        (ws / "sessions" / "01LEGACYSESSION00000000000" / "transcript.jsonl").write_text(
            '{"type":"ResultMessage","ts":1.0}\n', encoding="utf-8"
        )
        con.execute(
            "INSERT INTO card (card_id, kind, layer, title, question, body_path, window_start,"
            " window_end, as_of, session_id, status, visibility, producer, attrs)"
            " VALUES ('01LEGACYDIG000000000000000', 'dig', 'research', 'Legacy Dig', 'What happened?',"
            "  'cards/01LEGACYDIG000000000000000.md', '2026-11-01', '2026-11-10',"
            "  '2026-11-10 12:00:00+00', '01LEGACYSESSION00000000000', 'active', 'public', 'dig',"
            '  \'{"summary":"Legacy dig summary"}\')'
        )
        con.execute(
            "INSERT INTO card_place VALUES ('01LEGACYDIG000000000000000', 'place:csa:148', 'subject')"
        )
        con.execute("INSERT INTO card_topic VALUES ('01LEGACYDIG000000000000000', 'topic:ai')")
        con.execute(
            "INSERT INTO card_evidence VALUES ('01LEGACYDIG000000000000000', 'ev-legacy-1')"
        )
        (ws / "cards" / "01LEGACYDIG000000000000000.md").write_text(
            "Legacy plain Markdown body without frontmatter.\n", encoding="utf-8"
        )
        # Legacy views/<slug>/ without .meta.json (v1 superseded by v2).
        vdir = ws / "views" / "legacy-atlas"
        (vdir / "01LEGACYVIEW10000000000000.html").write_text(
            "<h1>Legacy V1</h1>", encoding="utf-8"
        )
        (vdir / "01LEGACYVIEW20000000000000.html").write_text(
            "<h1>Legacy V2</h1>", encoding="utf-8"
        )
        (vdir / "01LEGACYVIEW20000000000000.md").write_text("# Legacy V2 MD\n", encoding="utf-8")
        (vdir / "index.html").write_text("<h1>Legacy V2</h1>", encoding="utf-8")
        (vdir / "index.md").write_text("# Legacy V2 MD\n", encoding="utf-8")
        con.execute(
            "INSERT INTO card (card_id, kind, layer, title, pointer, as_of, status, visibility,"
            " producer, attrs) VALUES"
            " ('01LEGACYVIEW10000000000000', 'view', 'research', 'Legacy Atlas', '/views/legacy-atlas',"
            "  '2026-11-08 10:00:00+00', 'active', 'private', 'cli',"
            '  \'{"slug":"legacy-atlas","summary":"V1","file":"views/legacy-atlas/01LEGACYVIEW10000000000000.html"}\')'
        )
        con.execute(
            "INSERT INTO card (card_id, kind, layer, title, pointer, as_of, supersedes, status,"
            " visibility, producer, attrs) VALUES"
            " ('01LEGACYVIEW20000000000000', 'view', 'research', 'Legacy Atlas', '/views/legacy-atlas',"
            "  '2026-11-09 10:00:00+00', '01LEGACYVIEW10000000000000', 'active', 'private', 'cli',"
            '  \'{"slug":"legacy-atlas","summary":"V2","file":"views/legacy-atlas/01LEGACYVIEW20000000000000.html",'
            '    "markdown_file":"views/legacy-atlas/01LEGACYVIEW20000000000000.md","markdown_pointer":"/views/legacy-atlas.md"}\')'
        )
        for cid in ("01LEGACYVIEW10000000000000", "01LEGACYVIEW20000000000000"):
            con.execute("INSERT INTO card_place VALUES (?, 'place:csa:148', 'subject')", [cid])
        metrics.build(con)

    # Save a backup copy of the pre-migration store for strict post-rebuild parity checking.
    backup_db = tmp_path / "pre-migrate.duckdb"
    shutil.copy2(store_path(ws), backup_db)
    # Remove default packs dir so we simulate a pure legacy workspace.
    if (ws / "packs").exists():
        shutil.rmtree(ws / "packs")

    target_packs = tmp_path / "migrated-packs"
    report = cli("migrate", "--target", str(target_packs), "--prune-legacy")
    assert report["parity"] == "ok"
    assert set(report["pruned"]) == {"cards", "views", "opinion"}
    assert not (ws / "cards").exists()
    assert not (ws / "views").exists()
    assert not (ws / "opinion").exists()

    # Check migrated self-contained pack files.
    assert (target_packs / "places.toml").is_file()
    assert (target_packs / "ai-bio" / "pack.toml").is_file()
    hydrated_card = target_packs / "ai-bio" / "cards" / "01LEGACYDIG000000000000000.md"
    assert hydrated_card.is_file()
    meta, body = pack.parse_card_file(hydrated_card)
    assert meta["card_id"] == "01LEGACYDIG000000000000000"
    assert body == "Legacy plain Markdown body without frontmatter.\n"
    migrated_vdir = target_packs / "ai-bio" / "views" / "legacy-atlas"
    assert (migrated_vdir / "01LEGACYVIEW10000000000000.meta.json").is_file()
    assert (migrated_vdir / "01LEGACYVIEW20000000000000.meta.json").is_file()
    assert (migrated_vdir / "meta.json").is_file()
    assert (target_packs / "ai-bio" / "events" / "openalex.jsonl").is_file()
    assert (target_packs / "ai-bio" / "series" / "polymarket.jsonl").is_file()

    # Point config.toml at target_packs, delete store.duckdb, and rebuild via index.
    cfg_file = config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(f'packs_dir = "{target_packs}"\n', encoding="utf-8")
    store_path(ws).unlink()
    store_path(ws).with_name("store.duckdb.wal").unlink(missing_ok=True)

    rebuilt = cli("index")
    assert rebuilt["tables"]["event"] == 1
    assert rebuilt["tables"]["series"] == 1
    assert rebuilt["tables"]["card"] == 3

    # Exact parity against pre-migration backup across every domain table and metric row!
    assert pack.parity(store_path(ws), backup_db) == []

    # CLI verification on rebuilt store.
    shown_card = cli("card", "show", "01LEGACYDIG000000000000000")
    assert shown_card["body"] == "Legacy plain Markdown body without frontmatter.\n"
    assert shown_card["evidence"][0]["verified"] is True
    shown_view = cli("view", "show", "legacy-atlas")
    assert shown_view["card_id"] == "01LEGACYVIEW20000000000000"
    assert shown_view["supersedes"] == "01LEGACYVIEW10000000000000"
    assert shown_view["visibility"] == "private"
    assert shown_view["markdown"] == "# Legacy V2 MD\n"
    with (
        duckdb.connect(str(backup_db), read_only=True) as old_con,
        connect(ws, read_only=True) as new_con,
    ):
        assert old_con.execute("SELECT count(*) FROM metric").fetchone() == (
            new_con.execute("SELECT count(*) FROM metric").fetchone()
        )
