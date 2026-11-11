"""Talent: `affiliated_with` relations from OpenAlex author records, and `person.moved` events.

Step 1 fetches the authors with the most hub-attributed works and writes one `affiliated_with`
relation per (person, institution), valid over the years OpenAlex lists for it.
Step 2 derives moves from the relation table alone: when the set of seed hubs a person is
affiliated with changes between two observed years, and the new year drops the old hub, that is
a `person.moved` event from the old hub (origin) to the new one (destination).
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import duckdb

from region_atlas.http import SourceError
from region_atlas.ids import event_id, slug
from region_atlas.ingest.common import clear_producer_gaps, record_gap, record_window
from region_atlas.ingest.openalex import (
    Receipt as OpenAlexReceipt,
)
from region_atlas.ingest.openalex import (
    _pages,
    institution_hubs,
    org_id_for,
    person_id_for,
    short_id,
)
from region_atlas.store import insert_rows

SOURCE = "openalex-authors"
PRODUCER = "openalex-authors@1"
BATCH = 100


@dataclass
class Receipt:
    requests: int = 0
    authors: int = 0
    relations: int = 0
    new_moves: int = 0
    gaps: list[str] = field(default_factory=list)


def _candidates(con: duckdb.DuckDBPyConnection, limit: int) -> list[str]:
    rows = con.execute(
        """
        SELECT ee.entity_id FROM event_entity ee
        JOIN event_place ep ON ep.event_id = ee.event_id
        WHERE ee.role = 'author'
        GROUP BY ee.entity_id
        ORDER BY count(DISTINCT ee.event_id) DESC, ee.entity_id
        LIMIT ?
        """,
        [limit],
    ).fetchall()
    return [r[0] for r in rows]


def fetch_affiliations(con: duckdb.DuckDBPyConnection, max_authors: int, receipt: Receipt) -> None:
    people = _candidates(con, max_authors)
    orcids = [p.removeprefix("person:orcid:") for p in people if p.startswith("person:orcid:")]
    openalex = [
        p.removeprefix("person:openalex:") for p in people if p.startswith("person:openalex:")
    ]
    authors: list[dict[str, Any]] = []
    inner = OpenAlexReceipt()
    for key, values in (("orcid", orcids), ("ids.openalex", openalex)):
        for i in range(0, len(values), BATCH):
            authors += _pages(
                "authors",
                {
                    "filter": f"{key}:{'|'.join(values[i : i + BATCH])}",
                    "select": "id,orcid,display_name,affiliations",
                },
                inner,
            )
    receipt.requests = inner.requests
    wanted = set(people)
    relations, aliases = [], []
    for author in authors:
        pid = person_id_for(author)
        if pid not in wanted:
            continue  # an ORCID can match several OpenAlex profiles; keep the one we track
        aliases.append(
            {"authority": "openalex", "native_id": short_id(author["id"]), "entity_id": pid}
        )
        for aff in author.get("affiliations") or []:
            inst, years = aff.get("institution") or {}, aff.get("years") or []
            if not inst.get("id") or not years:
                continue
            relations.append(
                {
                    "subject": pid,
                    "predicate": "affiliated_with",
                    "object": org_id_for(inst),
                    "valid_from": date(min(years), 1, 1),
                    "valid_to": date(max(years), 12, 31),
                    "attrs": {
                        "years": sorted(years),
                        "openalex_institution": short_id(inst["id"]),
                        "lineage": [short_id(x) for x in inst.get("lineage") or []],
                    },
                    "producer": PRODUCER,
                }
            )
    receipt.authors = len({a["entity_id"] for a in aliases})
    insert_rows(con, "alias", aliases)
    receipt.relations = insert_rows(con, "relation", relations, replace=True)


def hub_years(con: duckdb.DuckDBPyConnection) -> dict[str, dict[int, set[str]]]:
    """person -> year -> seed hubs the person was affiliated with that year."""
    inst_hub = institution_hubs(con)
    out: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    for subject, attrs in con.execute(
        "SELECT subject, attrs FROM relation WHERE predicate = 'affiliated_with' AND producer = ?",
        [PRODUCER],
    ).fetchall():
        data = json.loads(attrs)
        hub = next(
            (
                inst_hub[i][0]
                for i in [data["openalex_institution"], *data["lineage"]]
                if i in inst_hub
            ),
            None,
        )
        if hub is None:
            continue
        for year in data["years"]:
            out[subject][year].add(hub)
    return out


def moves(years: dict[int, set[str]]) -> list[tuple[int, str, str]]:
    """(year, origin, destination) for each change of hub between consecutive observed years."""
    found = []
    observed = sorted(years)
    for prev, cur in zip(observed, observed[1:], strict=False):
        left, arrived = years[prev] - years[cur], years[cur] - years[prev]
        for origin in sorted(left):
            for destination in sorted(arrived):
                found.append((cur, origin, destination))
    return found


def derive_moves(con: duckdb.DuckDBPyConnection) -> int:
    events, edges, places, topics = [], [], [], []
    author_topics = defaultdict(set)
    for person, topic in con.execute(
        "SELECT DISTINCT ee.entity_id, et.topic_id FROM event_entity ee"
        " JOIN event_topic et ON et.event_id = ee.event_id WHERE ee.role = 'author'"
        " AND et.method = 'openalex_topic'"
    ).fetchall():
        author_topics[person].add(topic)
    names = dict(
        con.execute("SELECT entity_id, name FROM entity WHERE entity_type = 'person'").fetchall()
    )
    for person, years in hub_years(con).items():
        for year, origin, destination in moves(years):
            eid = event_id(
                "openalex",
                f"{person.split(':', 2)[2]}:moved:{year}",
                f"{slug(origin)}>{slug(destination)}",
            )
            events.append(
                {
                    "event_id": eid,
                    "event_type": "person.moved",
                    "occurred_at": date(year, 1, 1),
                    "time_precision": "year",
                    "derivation": "source",
                    "source": SOURCE,
                    "producer": PRODUCER,
                    "title": f"{names.get(person, person)} moved",
                }
            )
            edges.append({"event_id": eid, "entity_id": person, "role": "subject"})
            places += [
                {
                    "event_id": eid,
                    "place_id": origin,
                    "role": "origin",
                    "weight": 1.0,
                    "basis": "affiliation",
                },
                {
                    "event_id": eid,
                    "place_id": destination,
                    "role": "destination",
                    "weight": 1.0,
                    "basis": "affiliation",
                },
            ]
            topics += [
                {"event_id": eid, "topic_id": t, "weight": 1.0, "method": "author_works"}
                for t in sorted(author_topics.get(person, ()))
            ]
    new = insert_rows(con, "event", events)
    insert_rows(con, "event_entity", edges)
    insert_rows(con, "event_place", places)
    insert_rows(con, "event_topic", topics)
    return new


def ingest_talent(con: duckdb.DuckDBPyConnection, max_authors: int) -> Receipt:
    """Affiliation histories cover every year, so gaps and windows span all of history."""
    receipt = Receipt()
    start, end = date(1900, 1, 1), date.today()
    clear_producer_gaps(con, SOURCE, PRODUCER)
    try:
        fetch_affiliations(con, max_authors, receipt)
    except SourceError as exc:
        record_gap(con, SOURCE, start, end, f"authors: {exc}", PRODUCER)
        receipt.gaps.append(str(exc))
    receipt.new_moves = derive_moves(con)
    record_window(con, SOURCE, start, end, PRODUCER)
    return receipt
