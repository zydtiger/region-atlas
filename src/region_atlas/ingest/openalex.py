"""OpenAlex ingest: hub institutions, then `work.published` events for works in scope.

Anonymous requests share a small daily budget per IP and page only to 10,000 results.
With OPENALEX_API_KEY set, requests use the key's budget and cursor paging.
"""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import duckdb

from region_atlas.http import SourceError, get_json
from region_atlas.ids import event_id, work_id
from region_atlas.ingest.common import (
    Classifier,
    Hub,
    best_hub,
    clear_gaps,
    load_hubs,
    record_gap,
    record_window,
)
from region_atlas.store import insert_rows, upsert_entity

API = "https://api.openalex.org"
SOURCE = "openalex"
PRODUCER = "openalex@1"
MIN_INSTITUTION_WORKS = 2000
LINEAGE_LIMIT = 100  # OpenAlex caps OR filters at 100 values
WORK_FIELDS = "id,doi,ids,title,publication_date,type,primary_topic,authorships"


@dataclass
class Receipt:
    requests: int = 0
    works: int = 0
    new_events: int = 0
    skipped_no_id: int = 0
    gaps: list[str] = field(default_factory=list)


def short_id(url: str | None) -> str | None:
    return url.rsplit("/", 1)[-1] if url else None


def _params(extra: dict[str, Any]) -> dict[str, Any]:
    key = os.environ.get("OPENALEX_API_KEY")
    return {**extra, "api_key": key} if key else extra


def _pages(path: str, params: dict[str, Any], receipt: Receipt) -> list[dict[str, Any]]:
    """All results of a list query: cursor paging with a key, else basic paging.

    Anonymous requests cannot use cursors, and basic paging stops at 10,000 results.
    """
    keyed = bool(os.environ.get("OPENALEX_API_KEY"))
    results: list[dict[str, Any]] = []
    page: dict[str, Any] = {"cursor": "*"} if keyed else {"page": 1}
    while True:
        data = get_json(f"{API}/{path}", params=_params({**params, "per-page": 200, **page}))
        receipt.requests += 1
        results.extend(data["results"])
        count = data["meta"]["count"]
        if keyed:
            cursor = data["meta"].get("next_cursor")
            if not cursor or not data["results"]:
                return results
            page = {"cursor": cursor}
            continue
        if count > 10_000:
            raise SourceError(f"{count} results exceed the 10,000 paging limit; narrow the window")
        if page["page"] * 200 >= count or not data["results"]:
            return results
        page = {"page": page["page"] + 1}


def org_id_for(inst: dict[str, Any]) -> str:
    ror = short_id(inst.get("ror"))
    if ror:
        return f"org:ror:{ror}"
    return f"org:local:openalex-{short_id(inst['id']).lower()}"  # type: ignore[union-attr]


def person_id_for(author: dict[str, Any]) -> str:
    orcid = short_id(author.get("orcid"))
    return f"person:orcid:{orcid}" if orcid else f"person:openalex:{short_id(author['id'])}"


def refresh_institutions(
    con: duckdb.DuckDBPyConnection,
    hubs: list[Hub],
    receipt: Receipt,
    *,
    force: bool = False,
    target_ids: set[str] | None = None,
) -> int:
    """Attribute large OpenAlex institutions to hubs by country and distance."""
    populated = {
        row[0]
        for row in con.execute(
            "SELECT DISTINCT object FROM relation WHERE predicate = 'located_in' AND producer = ?",
            [PRODUCER],
        ).fetchall()
    }
    all_geo_hubs = [h for h in hubs if h.countries]
    scoped = [h for h in all_geo_hubs if target_ids is None or h.place_id in target_ids]
    targets = scoped if force else [h for h in scoped if h.place_id not in populated]
    if not targets:
        return 0
    target_places = {h.place_id for h in targets}
    matched = []
    for country in sorted({c for h in targets for c in h.countries}):
        rows = _pages(
            "institutions",
            {
                "filter": f"country_code:{country},works_count:>{MIN_INSTITUTION_WORKS}",
                "select": "id,ror,display_name,geo,works_count,type,lineage",
            },
            receipt,
        )
        for inst in rows:
            geo = inst.get("geo") or {}
            lat, lon = geo.get("latitude"), geo.get("longitude")
            hub = best_hub(all_geo_hubs, geo.get("country_code"), lat, lon)
            if hub is not None and (force or hub.place_id in target_places):
                matched.append((org_id_for(inst), inst, hub.place_id))

    con.begin()
    try:
        if force:
            predicate = "predicate = 'located_in' AND producer = ?"
            con.execute(
                f"DELETE FROM relation WHERE {predicate} AND object IN (SELECT unnest(?))",
                [PRODUCER, sorted(target_places)],
            )
            con.execute(
                f"DELETE FROM relation WHERE {predicate} AND subject IN (SELECT unnest(?))",
                [PRODUCER, sorted({org for org, _, _ in matched})],
            )
        for org, inst, place_id in matched:
            geo = inst["geo"]
            upsert_entity(
                con,
                org,
                "org",
                inst["display_name"],
                kind=inst.get("type"),
                lat=geo["latitude"],
                lon=geo["longitude"],
                attrs={"works_count": inst.get("works_count"), "city": geo.get("city")},
            )
            con.execute(
                "INSERT OR REPLACE INTO alias VALUES ('openalex', ?, ?)",
                [short_id(inst["id"]), org],
            )
            con.execute(
                "INSERT OR IGNORE INTO relation (subject, predicate, object, attrs, producer)"
                " VALUES (?, 'located_in', ?, ?, ?)",
                [org, place_id, '{"site_kind": "hq"}', PRODUCER],
            )
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return len(matched)


def institution_hubs(con: duckdb.DuckDBPyConnection) -> dict[str, tuple[str, int]]:
    """OpenAlex institution ID -> (hub place ID, works_count)."""
    rows = con.execute(
        """
        SELECT a.native_id, r.object, coalesce(CAST(e.attrs->>'works_count' AS INTEGER), 0)
        FROM relation r
        JOIN alias a ON a.entity_id = r.subject AND a.authority = 'openalex'
        JOIN entity e ON e.entity_id = r.subject
        WHERE r.predicate = 'located_in' AND r.producer = ?
        """,
        [PRODUCER],
    ).fetchall()
    return {inst: (hub, works) for inst, hub, works in rows}


def hub_weights(work: dict[str, Any], inst_hub: dict[str, tuple[str, int]]) -> dict[str, float]:
    """Fractional share of a work per hub: 1/n per author, split across that author's institutions.

    An institution counts for a hub if it, or any institution in its lineage, sits in the hub.
    """
    authorships = work.get("authorships") or []
    weights: dict[str, float] = defaultdict(float)
    if not authorships:
        return {}
    per_author = 1.0 / len(authorships)
    for authorship in authorships:
        institutions = authorship.get("institutions") or []
        if not institutions:
            continue
        per_inst = per_author / len(institutions)
        for inst in institutions:
            lineage = [short_id(x) for x in (inst.get("lineage") or [inst.get("id")])]
            hub = next((inst_hub[i][0] for i in lineage if i in inst_hub), None)
            if hub:
                weights[hub] += per_inst
    return {hub: round(w, 6) for hub, w in weights.items() if w > 0}


def _work_key(work: dict[str, Any]) -> str | None:
    ids = work.get("ids") or {}
    pmid = short_id(ids.get("pmid"))
    try:
        return work_id(doi=work.get("doi"), pmid=pmid)
    except ValueError:
        return None


def ingest_works(
    con: duckdb.DuckDBPyConnection,
    start: date,
    end: date,
    hub_ids: list[str] | None = None,
    *,
    force_institutions: bool = False,
) -> Receipt:
    receipt = Receipt()
    all_hubs = [h for h in load_hubs(con) if h.countries]
    hubs = [h for h in all_hubs if not hub_ids or h.place_id in hub_ids]
    classifier = Classifier.load(con)
    subfields = "|".join(sorted(classifier.maps["openalex_subfield"]))
    # Hub gaps carry the hub in their producer, so a run limited to some hubs clears only theirs.
    clear_gaps(con, SOURCE, start, end, PRODUCER)
    for hub in hubs:
        clear_gaps(con, SOURCE, start, end, f"{PRODUCER}#{hub.place_id}")
    try:
        refresh_institutions(
            con,
            all_hubs,
            receipt,
            force=force_institutions,
            target_ids=set(hub_ids) if hub_ids else None,
        )
    except SourceError as exc:
        record_gap(con, SOURCE, start, end, f"institutions: {exc}", PRODUCER)
        receipt.gaps.append(str(exc))
        return receipt
    inst_hub = institution_hubs(con)

    works: dict[str, dict[str, Any]] = {}
    for hub in hubs:
        top = sorted(
            (i for i, (h, _) in inst_hub.items() if h == hub.place_id),
            key=lambda i: -inst_hub[i][1],
        )[:LINEAGE_LIMIT]
        if not top:
            record_gap(
                con,
                SOURCE,
                start,
                end,
                f"{hub.name}: no institutions",
                f"{PRODUCER}#{hub.place_id}",
            )
            receipt.gaps.append(f"{hub.name}: no institutions")
            continue
        try:
            rows = _pages(
                "works",
                {
                    "filter": ",".join(
                        [
                            f"authorships.institutions.lineage:{'|'.join(top)}",
                            f"from_publication_date:{start}",
                            f"to_publication_date:{end}",
                            f"primary_topic.subfield.id:{subfields}",
                            "type:!dataset",
                        ]
                    ),
                    "select": WORK_FIELDS,
                },
                receipt,
            )
        except SourceError as exc:
            record_gap(con, SOURCE, start, end, f"{hub.name}: {exc}", f"{PRODUCER}#{hub.place_id}")
            receipt.gaps.append(f"{hub.name}: {exc}")
            continue
        for work in rows:
            works[work["id"]] = work
    receipt.works = len(works)
    receipt.new_events = _store_works(con, list(works.values()), inst_hub, classifier, receipt)
    record_window(con, SOURCE, start, end, PRODUCER)
    return receipt


def _store_works(
    con: duckdb.DuckDBPyConnection,
    works: list[dict[str, Any]],
    inst_hub: dict[str, tuple[str, int]],
    classifier: Classifier,
    receipt: Receipt,
) -> int:
    events, entities, aliases, edges, places, topics = [], [], [], [], [], []
    seen_entities: set[str] = set()

    def entity(eid: str, etype: str, name: str, kind: str | None = None) -> None:
        if eid not in seen_entities:
            seen_entities.add(eid)
            entities.append({"entity_id": eid, "entity_type": etype, "name": name, "kind": kind})

    for work in works:
        if work.get("type") == "dataset":
            continue
        wid = _work_key(work)
        if wid is None:
            receipt.skipped_no_id += 1
            continue
        _, authority, native = wid.split(":", 2)
        eid = event_id(authority, native)
        title = work.get("title") or ""
        primary = work.get("primary_topic") or {}
        events.append(
            {
                "event_id": eid,
                "event_type": "work.published",
                "occurred_at": work["publication_date"],
                "time_precision": "day",
                "derivation": "source",
                "source": SOURCE,
                "source_url": work.get("doi") or work["id"],
                "producer": PRODUCER,
                "title": title,
                "attrs": {
                    "openalex_id": short_id(work["id"]),
                    "type": work.get("type"),
                    "primary_topic": primary.get("display_name"),
                },
            }
        )
        entity(wid, "work", title[:500] or wid)
        aliases.append(
            {"authority": "openalex", "native_id": short_id(work["id"]), "entity_id": wid}
        )
        edges.append({"event_id": eid, "entity_id": wid, "role": "subject"})
        for authorship in work.get("authorships") or []:
            author = authorship.get("author") or {}
            if author.get("id"):
                pid = person_id_for(author)
                entity(pid, "person", author.get("display_name") or pid)
                aliases.append(
                    {"authority": "openalex", "native_id": short_id(author["id"]), "entity_id": pid}
                )
                edges.append({"event_id": eid, "entity_id": pid, "role": "author"})
            for inst in authorship.get("institutions") or []:
                if inst.get("id"):
                    oid = org_id_for(inst)
                    entity(oid, "org", inst.get("display_name") or oid, inst.get("type"))
                    edges.append({"event_id": eid, "entity_id": oid, "role": "affiliation"})
        for hub, weight in hub_weights(work, inst_hub).items():
            places.append(
                {
                    "event_id": eid,
                    "place_id": hub,
                    "role": "subject",
                    "weight": weight,
                    "basis": "affiliation",
                }
            )
        topic = classifier.mapped(
            "openalex_topic", short_id(primary.get("id"))
        ) or classifier.mapped(
            "openalex_subfield", short_id((primary.get("subfield") or {}).get("id"))
        )
        assigned = {topic} if topic else set()
        if topic:
            topics.append(
                {"event_id": eid, "topic_id": topic, "weight": 1.0, "method": "openalex_topic"}
            )
        for extra in classifier.keywords(title) - assigned:
            topics.append({"event_id": eid, "topic_id": extra, "weight": 1.0, "method": "keyword"})

    processed_eids = [event["event_id"] for event in events]
    con.begin()
    try:
        new = insert_rows(con, "event", events)
        insert_rows(con, "entity", entities)
        insert_rows(con, "alias", aliases)
        insert_rows(con, "event_entity", edges)
        con.execute(
            "DELETE FROM event_place WHERE role = 'subject' AND basis = 'affiliation'"
            " AND event_id IN (SELECT unnest(?))",
            [processed_eids],
        )
        insert_rows(con, "event_place", places)
        insert_rows(con, "event_topic", topics)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return new
