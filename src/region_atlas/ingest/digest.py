"""Scan import of research-digest run directories.

Each run is imported once, keyed by its directory name. `scored.jsonl` papers become
`work.published` events with topics but no places (OpenAlex adds places for the same event ID).
`cards.json` and `readings.json` become pointer cards; reading claims become evidence,
re-verified against the run's `texts/`. Card places are re-attached on every scan, because
OpenAlex attribution of new preprints lags.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from region_atlas.evidence import store_evidence
from region_atlas.ids import event_id, work_id
from region_atlas.ingest.common import Classifier, clear_gaps, record_gap, record_window
from region_atlas.store import insert_rows

PRODUCER = "research-digest"
SOURCE = "research-digest"


@dataclass
class Receipt:
    runs_seen: int = 0
    runs_imported: list[str] = field(default_factory=list)
    new_events: int = 0
    cards: int = 0
    evidence: int = 0
    evidence_verified: int = 0
    gaps: list[str] = field(default_factory=list)
    places_attached: int = 0


def card_id(run_id: str, kind: str, item_id: str) -> str:
    return f"card:{PRODUCER}:{run_id}:{kind}:{item_id}"


def _work(item_id: str) -> str | None:
    if item_id.startswith("arxiv:"):
        return work_id(arxiv=item_id.removeprefix("arxiv:"))
    if item_id.startswith("doi:"):
        return work_id(doi=item_id.removeprefix("doi:"))
    return None


def scan(con: duckdb.DuckDBPyConnection, runs_dir: Path) -> Receipt:
    receipt = Receipt()
    classifier = Classifier.load(con)
    for run in sorted(p for p in runs_dir.iterdir() if (p / "manifest.json").is_file()):
        receipt.runs_seen += 1
        done = con.execute(
            "SELECT 1 FROM import_log WHERE producer = ? AND run_id = ?", [PRODUCER, run.name]
        ).fetchone()
        manifest = json.loads((run / "manifest.json").read_text())
        if done or "score" not in manifest.get("completed", []):
            continue
        con.execute("BEGIN")
        try:
            summary = _import_run(con, run, manifest, classifier, receipt)
            con.execute(
                "INSERT INTO import_log (producer, run_id, summary) VALUES (?, ?, ?)",
                [PRODUCER, run.name, json.dumps(summary)],
            )
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        receipt.runs_imported.append(run.name)
    receipt.places_attached = attach_card_places(con)
    return receipt


def _import_run(
    con: duckdb.DuckDBPyConnection,
    run: Path,
    manifest: dict[str, Any],
    classifier: Classifier,
    receipt: Receipt,
) -> dict[str, Any]:
    # `until` is exclusive: the next weekly run starts on that day.
    since = date.fromisoformat(manifest["since"])
    until = date.fromisoformat(manifest["until"]) - timedelta(days=1)
    producer = f"{PRODUCER}:{run.name}"
    clear_gaps(con, SOURCE, since, until, producer)
    record_window(con, SOURCE, since, until, producer)
    for name, reason in (manifest.get("gaps") or {}).items():
        record_gap(con, SOURCE, since, until, f"{name}: {reason}", producer)
        receipt.gaps.append(name)

    events: list[dict[str, Any]] = []
    entities: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    topics: list[dict[str, Any]] = []
    for line in (run / "scored.jsonl").read_text().splitlines():
        item = json.loads(line)
        wid = _work(item["id"]) if item.get("kind") == "paper" else None
        if wid is None or not item.get("published"):
            continue
        _, authority, native = wid.split(":", 2)
        eid = event_id(authority, native)
        events.append(
            {
                "event_id": eid,
                "event_type": "work.published",
                "occurred_at": item["published"][:10],
                "time_precision": "day",
                "derivation": "source",
                "source": SOURCE,
                "source_url": item.get("url"),
                "producer": producer,
                "title": item.get("title"),
            }
        )
        entities.append(
            {"entity_id": wid, "entity_type": "work", "name": (item.get("title") or wid)[:500]}
        )
        edges.append({"event_id": eid, "entity_id": wid, "role": "subject"})
        assigned: dict[str, str] = {}
        field_topic = classifier.mapped("digest_field", (item.get("scores") or {}).get("field"))
        if field_topic:
            assigned[field_topic] = "digest_field"
        for category in item.get("categories") or []:
            mapped = classifier.mapped("arxiv", category)
            if mapped:
                assigned.setdefault(mapped, "arxiv")
        for extra in classifier.keywords(item.get("title")):
            assigned.setdefault(extra, "keyword")
        topics.extend(
            {"event_id": eid, "topic_id": t, "weight": 1.0, "method": m}
            for t, m in assigned.items()
        )
    receipt.new_events += insert_rows(con, "event", events)
    insert_rows(con, "entity", entities)
    insert_rows(con, "event_entity", edges)
    insert_rows(con, "event_topic", topics)

    as_of = datetime.fromtimestamp((run / "manifest.json").stat().st_mtime).astimezone()
    cards = _highlight_cards(con, run, since, until, as_of, classifier)
    cards += _reading_cards(con, run, since, until, as_of, receipt)
    receipt.cards += cards
    return {"events": len(events), "cards": cards, "gaps": sorted(manifest.get("gaps") or {})}


def _insert_card(
    con: duckdb.DuckDBPyConnection,
    cid: str,
    kind: str,
    title: str,
    pointer: str,
    since: date,
    until: date,
    as_of: datetime,
    attrs: dict[str, Any],
    work: str | None,
    topic: str | None,
) -> None:
    con.execute(
        "INSERT OR IGNORE INTO card (card_id, kind, layer, title, pointer, window_start, window_end,"
        " as_of, producer, attrs) VALUES (?, ?, 'research', ?, ?, ?, ?, ?, ?, ?)",
        [cid, kind, title, pointer, since, until, as_of, PRODUCER, json.dumps(attrs)],
    )
    if work:
        con.execute("INSERT OR IGNORE INTO card_entity VALUES (?, ?, 'subject')", [cid, work])
    if topic:
        con.execute("INSERT OR IGNORE INTO card_topic VALUES (?, ?)", [cid, topic])


def _highlight_cards(
    con: duckdb.DuckDBPyConnection,
    run: Path,
    since: date,
    until: date,
    as_of: datetime,
    classifier: Classifier,
) -> int:
    path = run / "cards.json"
    if not path.is_file():
        return 0
    items = json.loads(path.read_text())
    for item in items:
        _insert_card(
            con,
            card_id(run.name, "highlight", item["id"]),
            "highlight",
            item.get("title") or item["id"],
            f"{path}#{item['id']}",
            since,
            until,
            as_of,
            {
                k: item.get(k)
                for k in ("url", "field", "lane", "novelty", "impact", "credibility", "reason")
            },
            _work(item["id"]),
            classifier.mapped("digest_field", item.get("field")),
        )
    return len(items)


def _reading_cards(
    con: duckdb.DuckDBPyConnection,
    run: Path,
    since: date,
    until: date,
    as_of: datetime,
    receipt: Receipt,
) -> int:
    path = run / "readings.json"
    if not path.is_file():
        return 0
    items = json.loads(path.read_text())
    for item in items:
        cid = card_id(run.name, "reading", item["id"])
        summary = item.get("summary") or {}
        work = _work(item["id"])
        _insert_card(
            con,
            cid,
            "reading",
            item.get("title") or item["id"],
            f"{path}#{item['id']}",
            since,
            until,
            as_of,
            {
                "url": item.get("url"),
                "what_it_is": summary.get("what_it_is"),
                "why_it_matters": summary.get("why_it_matters"),
            },
            work,
            None,
        )
        text_path = run / "texts" / f"{item['id'].replace(':', '_').replace('/', '_')}.md"
        text = text_path.read_text() if text_path.is_file() else None
        for claim in item.get("claims") or []:
            if not claim.get("verified") or not claim.get("quote"):
                continue
            eid, ok = store_evidence(
                con,
                work or item["id"],
                claim["quote"],
                text,
                claim=claim.get("claim"),
                snapshot_path=str(text_path) if text else None,
            )
            con.execute("INSERT OR IGNORE INTO card_evidence VALUES (?, ?)", [cid, eid])
            receipt.evidence += 1
            receipt.evidence_verified += ok
    return len(items)


def attach_card_places(con: duckdb.DuckDBPyConnection) -> int:
    """Give digest cards the places of their work's event, once OpenAlex has attributed it."""
    before = con.execute("SELECT count(*) FROM card_place").fetchone()
    con.execute(
        """
        INSERT OR IGNORE INTO card_place
        SELECT DISTINCT c.card_id, ep.place_id, 'subject'
        FROM card c
        JOIN card_entity ce ON ce.card_id = c.card_id AND ce.role = 'subject'
        JOIN event_entity ee ON ee.entity_id = ce.entity_id AND ee.role = 'subject'
        JOIN event_place ep ON ep.event_id = ee.event_id
        WHERE c.producer = ?
        """,
        [PRODUCER],
    )
    after = con.execute("SELECT count(*) FROM card_place").fetchone()
    assert before is not None and after is not None
    return int(after[0] - before[0])
