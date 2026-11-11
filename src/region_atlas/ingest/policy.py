"""Policy: instruments and their stage changes (Federal Register, EUR-Lex) and list additions
(Consolidated Screening List). All three sources need no credential."""

from __future__ import annotations

import csv
import io
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import duckdb

from region_atlas.http import SourceError, get_json, request
from region_atlas.ids import event_id, slug
from region_atlas.ingest.common import (
    Classifier,
    clear_producer_gaps,
    hub_for_address,
    load_hubs,
    record_gap,
    record_window,
)
from region_atlas.store import insert_rows, lookup_alias, registry

FR_API = "https://www.federalregister.gov/api/v1/documents.json"
SPARQL = "https://publications.europa.eu/webapi/rdf/sparql"
FR_FIELDS = [
    "document_number",
    "type",
    "title",
    "abstract",
    "publication_date",
    "effective_on",
    "regulation_id_numbers",
    "action",
    "html_url",
]
# Federal Register documents that change no rule text.
SKIP_ACTION = re.compile(r"briefing|procedures for access|extension of comment|correct", re.I)


@dataclass
class Receipt:
    source: str
    requests: int = 0
    documents: int = 0
    instruments: int = 0
    new_events: int = 0
    gaps: list[str] = field(default_factory=list)


@dataclass
class Batch:
    events: list[dict[str, Any]] = field(default_factory=list)
    entities: list[dict[str, Any]] = field(default_factory=list)
    aliases: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    places: list[dict[str, Any]] = field(default_factory=list)
    topics: list[dict[str, Any]] = field(default_factory=list)

    def stage(
        self,
        eid: str,
        instrument: str,
        stage: str,
        when: str,
        *,
        source: str,
        producer: str,
        title: str,
        url: str | None,
        issuer: str,
        targets: set[str],
        topics: set[str],
        attrs: dict[str, Any],
    ) -> None:
        self.events.append(
            {
                "event_id": eid,
                "event_type": "instrument.stage_changed",
                "occurred_at": when,
                "time_precision": "day",
                "derivation": "source",
                "source": source,
                "source_url": url,
                "producer": producer,
                "title": f"{title} ({stage})",
                "attrs": {"stage": stage, **attrs},
            }
        )
        self.edges.append({"event_id": eid, "entity_id": instrument, "role": "subject"})
        self.places.append(
            {
                "event_id": eid,
                "place_id": issuer,
                "role": "issuer",
                "weight": 1.0,
                "basis": "jurisdiction",
            }
        )
        self.places += [
            {
                "event_id": eid,
                "place_id": t,
                "role": "target",
                "weight": 1.0,
                "basis": "jurisdiction",
            }
            for t in sorted(targets)
        ]
        self.topics += [
            {"event_id": eid, "topic_id": t, "weight": 1.0, "method": "keyword"}
            for t in sorted(topics)
        ]

    def store(self, con: duckdb.DuckDBPyConnection) -> int:
        new = insert_rows(con, "event", self.events)
        insert_rows(con, "entity", self.entities)
        insert_rows(con, "alias", self.aliases)
        insert_rows(con, "event_entity", self.edges)
        insert_rows(con, "event_place", self.places)
        insert_rows(con, "event_topic", self.topics)
        return new


def target_places(text: str, rules: dict[str, list[str]]) -> set[str]:
    found = set()
    for place, words in rules.items():
        pattern = r"(?<![\w-])(?:" + "|".join(re.escape(w) for w in words) + r")(?![\w-])"
        if re.search(pattern, text, re.I):
            found.add(place)
    return found


def fr_stages(doc: dict[str, Any]) -> list[tuple[str, str]]:
    """(stage, date) pairs for one Federal Register document."""
    if SKIP_ACTION.search(doc.get("action") or ""):
        return []
    if doc["type"] == "Proposed Rule":
        return [("proposed", doc["publication_date"])]
    if doc["type"] == "Rule":
        stages = [("passed", doc["publication_date"])]
        if doc.get("effective_on"):
            stages.append(("in_effect", doc["effective_on"]))
        return stages
    return []


def ingest_federal_register(con: duckdb.DuckDBPyConnection, until: date) -> Receipt:
    receipt = Receipt("federal-register")
    producer = "federal-register@1"
    config = registry("policy")
    classifier = Classifier.load(con)
    batch = Batch()
    clear_producer_gaps(con, receipt.source, producer)
    for watch in config["federal_register"]:
        since = date.fromisoformat(watch["since"])
        docs: dict[str, dict[str, Any]] = {}
        try:
            for term in watch["terms"]:
                params: list[tuple[str, str]] = [
                    ("conditions[agencies][]", watch["agency"]),
                    ("conditions[term]", f'"{term}"'),
                    ("conditions[publication_date][gte]", str(since)),
                    ("conditions[publication_date][lte]", str(until)),
                    ("per_page", "1000"),
                    ("order", "oldest"),
                    *[("fields[]", f) for f in FR_FIELDS],
                ]
                url: str | None = f"{FR_API}?{urllib.parse.urlencode(params)}"
                while url:
                    data = get_json(url)
                    receipt.requests += 1
                    docs.update({d["document_number"]: d for d in data.get("results", [])})
                    url = data.get("next_page_url")
        except SourceError as exc:
            record_gap(con, receipt.source, since, until, str(exc), producer)
            receipt.gaps.append(str(exc))
            continue
        receipt.documents += len(docs)
        issuer_org = f"org:local:{slug(watch['issuer_org'])}"
        batch.entities.append(
            {
                "entity_id": issuer_org,
                "entity_type": "org",
                "name": watch["issuer_org"],
                "kind": "agency",
            }
        )
        for doc in sorted(
            docs.values(), key=lambda d: (d["publication_date"], d["document_number"])
        ):
            instrument = _fr_instrument(con, batch, doc)
            text = f"{doc['title']}\n{doc.get('abstract') or ''}"
            for stage, when in fr_stages(doc):
                eid = event_id("fr", doc["document_number"], stage)
                batch.stage(
                    eid,
                    instrument,
                    stage,
                    when,
                    source=receipt.source,
                    producer=producer,
                    title=doc["title"],
                    url=doc.get("html_url"),
                    issuer=watch["issuer"],
                    targets=target_places(text, config["targets"]),
                    topics=classifier.keywords(text),
                    attrs={"document_number": doc["document_number"], "action": doc.get("action")},
                )
                batch.edges.append({"event_id": eid, "entity_id": issuer_org, "role": "issuer"})
        record_window(con, receipt.source, since, until, producer)
    receipt.instruments = len(
        {e["entity_id"] for e in batch.entities if e["entity_type"] == "instrument"}
    )
    receipt.new_events = batch.store(con)
    return receipt


def _fr_instrument(con: duckdb.DuckDBPyConnection, batch: Batch, doc: dict[str, Any]) -> str:
    """One instrument per RIN. Its ID is the first document number seen for that RIN, so the
    ID stays stable when a later run reaches further back."""
    rins = [r for r in doc.get("regulation_id_numbers") or [] if not r.startswith("0694-XC")]
    known = None
    for rin in rins:
        known = lookup_alias(con, "rin", rin) or next(
            (
                a["entity_id"]
                for a in batch.aliases
                if a["authority"] == "rin" and a["native_id"] == rin
            ),
            None,
        )
        if known:
            break
    instrument = known or f"instrument:fr:{doc['document_number']}"
    if not known:
        batch.entities.append(
            {
                "entity_id": instrument,
                "entity_type": "instrument",
                "name": doc["title"][:300],
                "kind": "executive",
                "attrs": {"branch": "executive", "rins": rins},
            }
        )
    batch.aliases += [{"authority": "rin", "native_id": r, "entity_id": instrument} for r in rins]
    batch.aliases.append(
        {"authority": "fr", "native_id": doc["document_number"], "entity_id": instrument}
    )
    return instrument


def _sparql_dates(celex: str) -> dict[str, list[str]]:
    query = f"""
    PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
    SELECT ?p ?o WHERE {{
      ?w cdm:resource_legal_id_celex "{celex}"^^<http://www.w3.org/2001/XMLSchema#string> .
      ?w ?p ?o . FILTER(isLiteral(?o))
    }}"""
    raw = request(
        SPARQL,
        params={"query": query, "format": "application/sparql-results+json"},
        headers={"Accept": "application/sparql-results+json"},
    )
    out: dict[str, list[str]] = {}
    for row in json.loads(raw)["results"]["bindings"]:
        out.setdefault(row["p"]["value"].split("#")[-1], []).append(row["o"]["value"])
    return out


def eur_lex_stages(
    act: dict[str, list[str]], proposal: dict[str, list[str]]
) -> list[tuple[str, str]]:
    """Proposal date, signature (adoption), and each entry-into-force date of a phased act."""
    stages = [("proposed", d) for d in proposal.get("work_date_document", [])[:1]]
    stages += [
        ("passed", d)
        for d in (act.get("resource_legal_date_signature") or act.get("work_date_document", []))[:1]
    ]
    stages += [
        ("in_effect", d) for d in sorted(set(act.get("resource_legal_date_entry-into-force", [])))
    ]
    return stages


def ingest_eur_lex(con: duckdb.DuckDBPyConnection) -> Receipt:
    receipt = Receipt("eur-lex")
    producer = "eur-lex@1"
    config = registry("policy")
    classifier = Classifier.load(con)
    batch = Batch()
    clear_producer_gaps(con, receipt.source, producer)
    for watch in config["eur_lex"]:
        try:
            act, proposal = _sparql_dates(watch["celex"]), _sparql_dates(watch["proposal"])
            receipt.requests += 2
        except SourceError as exc:
            receipt.gaps.append(f"{watch['celex']}: {exc}")
            record_gap(
                con,
                receipt.source,
                date(1990, 1, 1),
                date.today(),
                f"{watch['celex']}: {exc}",
                producer,
            )
            continue
        receipt.documents += 2
        instrument = f"instrument:celex:{watch['celex']}"
        title = (act.get("work_title") or [watch["name"]])[0]
        batch.entities.append(
            {
                "entity_id": instrument,
                "entity_type": "instrument",
                "name": watch["name"],
                "kind": "legislative",
                "attrs": {"branch": "legislative", "title": title[:500]},
            }
        )
        batch.aliases.append(
            {"authority": "celex", "native_id": watch["proposal"], "entity_id": instrument}
        )
        for stage, when in eur_lex_stages(act, proposal):
            batch.stage(
                event_id("celex", watch["celex"], f"{stage}:{when}"),
                instrument,
                stage,
                when,
                source=receipt.source,
                producer=producer,
                title=watch["name"],
                url=f"https://eur-lex.europa.eu/eli/reg/{watch['celex'][1:5]}/{int(watch['celex'][6:])}/oj",
                issuer="place:bloc:eu",
                targets=set(),
                topics=classifier.keywords(title),
                attrs={"celex": watch["celex"]},
            )
    receipt.instruments = len(config["eur_lex"])
    record_window(con, receipt.source, date(1990, 1, 1), date.today(), producer)
    receipt.new_events = batch.store(con)
    return receipt


def ingest_csl(con: duckdb.DuckDBPyConnection) -> Receipt:
    """Entity List entries with an address in a seed hub become `listing.added` events."""
    receipt = Receipt("trade-csl")
    producer = "trade-csl@1"
    config = registry("policy")["csl"]
    hubs = load_hubs(con)
    start, end = date(1990, 1, 1), date.today()
    clear_producer_gaps(con, receipt.source, producer)
    try:
        raw = request(config["url"], headers={"Accept": "text/csv"}, timeout=180)
        receipt.requests += 1
    except SourceError as exc:
        record_gap(con, receipt.source, start, end, str(exc), producer)
        receipt.gaps.append(str(exc))
        return receipt
    batch = Batch()
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8", errors="replace"))):
        if row["source"] not in config["lists"] or not row["start_date"]:
            continue
        receipt.documents += 1
        targets = {
            hub.place_id
            for address in row["addresses"].split(";")
            if (hub := _address_hub(hubs, address))
        }
        if not targets:
            continue
        eid = event_id("csl", row["_id"])
        org = f"org:local:{slug(row['name'])[:80]}"
        batch.entities.append({"entity_id": org, "entity_type": "org", "name": row["name"][:300]})
        batch.events.append(
            {
                "event_id": eid,
                "event_type": "listing.added",
                "occurred_at": row["start_date"],
                "time_precision": "day",
                "derivation": "source",
                "source": receipt.source,
                "source_url": row["source_list_url"],
                "producer": producer,
                "title": f"{row['name'][:200]} added to the Entity List",
                "attrs": {
                    "list": row["source"],
                    "federal_register_notice": row["federal_register_notice"],
                    "license_policy": row["license_policy"],
                },
            }
        )
        batch.edges.append({"event_id": eid, "entity_id": org, "role": "subject"})
        batch.places.append(
            {
                "event_id": eid,
                "place_id": config["issuer"],
                "role": "issuer",
                "weight": 1.0,
                "basis": "jurisdiction",
            }
        )
        batch.places += [
            {
                "event_id": eid,
                "place_id": t,
                "role": "target",
                "weight": round(1 / len(targets), 6),
                "basis": "hq",
            }
            for t in sorted(targets)
        ]
    receipt.new_events = batch.store(con)
    record_window(con, receipt.source, start, end, producer)
    return receipt


def _address_hub(hubs: list[Any], address: str) -> Any:
    """Addresses look like 'Street, City, Postcode, CC'; match the city against hub city lists."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if not parts:
        return None
    country = parts[-1].upper()
    code = {"CN": "F4", "HK": "K3", "GB": "X0"}.get(country)
    for part in parts[:-1]:
        hub = hub_for_address(hubs, part, code, None) if code else None
        if hub:
            return hub
    return None
