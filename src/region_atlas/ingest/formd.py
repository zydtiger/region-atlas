"""SEC Form D: `round.closed` and `fund.closed` events.

Listing uses EDGAR full-text search, which answers anonymous requests. Each filing's
`primary_doc.xml` (amount sold, industry, related persons) is on www.sec.gov/Archives, which
requires a User-Agent with a contact; it is fetched only when SEC_USER_AGENT is set, and
otherwise recorded as a gap.

Places: the issuer's address is the destination of a round and the subject of a fund. A
director whose address lies in a different seed hub is the round's origin, with basis
`related_person`: Form D does not name investors, and outside directors of venture-backed
companies are usually the investors' partners.
"""

from __future__ import annotations

import json
import os
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import duckdb

from region_atlas.http import SourceError, get_json, request
from region_atlas.ids import event_id, slug
from region_atlas.ingest.common import (
    Classifier,
    Hub,
    clear_gaps,
    hub_for_address,
    load_hubs,
    record_gap,
    record_window,
)
from region_atlas.store import insert_rows

SOURCE = "sec-form-d"
PRODUCER = "sec-form-d@1"
EFTS = "https://efts.sec.gov/LATEST/search-index"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data"
PAGE = 100

# SEC fair access allows 10 requests per second per client
SEC_INTERVAL_S = 0.15
# Filers that raise money for investment vehicles, not for an operating company.
VEHICLE_ENTITY_TYPES = {"Business Trust", "Other"}
FINANCIAL_INDUSTRIES = {
    "Commercial Banking",
    "Insurance",
    "Investing",
    "Investment Banking",
    "Other Banking and Financial Services",
    "Pooled Investment Fund",
    "REITS and Finance",
}


@dataclass
class Receipt:
    requests: int = 0
    filings: int = 0
    in_hubs: int = 0
    new_events: int = 0
    enriched: int = 0
    gaps: list[str] = field(default_factory=list)


@dataclass
class Person:
    name: str
    city: str | None
    state: str | None
    zip_code: str | None
    relationships: list[str]


@dataclass
class FormD:
    issuer: str
    city: str | None
    state: str | None
    zip_code: str | None
    industry: str | None
    entity_type: str | None
    is_fund: bool
    amount_sold: float | None
    first_sale: str | None
    persons: list[Person]

    @property
    def is_company(self) -> bool:
        """An operating company raising a round, as opposed to a pooled fund or a financial
        vehicle such as an insurance separate account or an investment trust."""
        return not (
            self.is_fund
            or self.entity_type in VEHICLE_ENTITY_TYPES
            or self.industry in FINANCIAL_INDUSTRIES
        )


def _text(node: ET.Element | None, path: str) -> str | None:
    if node is None:
        return None
    found = node.find(path)
    return found.text.strip() if found is not None and found.text else None


def parse_primary_doc(xml: bytes) -> FormD:
    root = ET.fromstring(xml)
    issuer = root.find("primaryIssuer")
    offering = root.find("offeringData")
    persons = []
    for info in root.iterfind("relatedPersonsList/relatedPersonInfo"):
        name = " ".join(
            filter(
                None,
                [
                    _text(info, "relatedPersonName/firstName"),
                    _text(info, "relatedPersonName/lastName"),
                ],
            )
        )
        persons.append(
            Person(
                name=name,
                city=_text(info, "relatedPersonAddress/city"),
                state=_text(info, "relatedPersonAddress/stateOrCountry"),
                zip_code=_text(info, "relatedPersonAddress/zipCode"),
                relationships=[
                    r.text or ""
                    for r in info.iterfind("relatedPersonRelationshipList/relationship")
                ],
            )
        )
    sold = _text(offering, "offeringSalesAmounts/totalAmountSold")
    return FormD(
        issuer=_text(issuer, "entityName") or "",
        city=_text(issuer, "issuerAddress/city"),
        state=_text(issuer, "issuerAddress/stateOrCountry"),
        zip_code=_text(issuer, "issuerAddress/zipCode"),
        industry=_text(offering, "industryGroup/industryGroupType"),
        entity_type=_text(issuer, "entityType"),
        is_fund=offering is not None
        and offering.find("industryGroup/investmentFundInfo") is not None,
        amount_sold=float(sold) if sold and sold.replace(".", "", 1).isdigit() else None,
        first_sale=_text(offering, "typeOfFiling/dateOfFirstSale/value"),
        persons=persons,
    )


def _hit_hub(hubs: list[Hub], hit: dict[str, Any]) -> Hub | None:
    for location in hit.get("biz_locations") or []:
        city, _, code = location.rpartition(",")
        hub = hub_for_address(hubs, city, code.strip(), None)
        if hub:
            return hub
    return None


def list_filings(
    start: date, end: date, codes: list[str], receipt: Receipt
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for code in codes:
        offset = 0
        while True:
            data = get_json(
                EFTS,
                params={
                    # "D" matches originals and amendments; "D,D/A" returns amendments only.
                    "forms": "D",
                    "dateRange": "custom",
                    "startdt": str(start),
                    "enddt": str(end),
                    "locationCodes": code,
                    "from": offset,
                },
            )
            receipt.requests += 1
            page = data["hits"]["hits"]
            hits += [{**h["_source"], "adsh": h["_source"]["adsh"]} for h in page]
            offset += len(page)
            total = data["hits"]["total"]["value"]
            if offset >= 10_000 and total > offset:
                raise SourceError(
                    f"{code}: {total} filings exceed the 10,000 search limit; narrow the window"
                )
            if not page or offset >= total:
                break
    unique = {h["adsh"]: h for h in hits}
    return list(unique.values())


def ingest_form_d(con: duckdb.DuckDBPyConnection, start: date, end: date) -> Receipt:
    receipt = Receipt()
    hubs = load_hubs(con)
    classifier = Classifier.load(con)
    clear_gaps(con, SOURCE, start, end, PRODUCER)
    codes = sorted({c for h in hubs for c in h.sec_codes})
    try:
        hits = list_filings(start, end, codes, receipt)
    except SourceError as exc:
        record_gap(con, SOURCE, start, end, f"listing: {exc}", PRODUCER)
        receipt.gaps.append(str(exc))
        return receipt
    receipt.filings = len(hits)
    events, entities, aliases, edges, places, topics = [], [], [], [], [], []
    # A filing already stored keeps the places its document set; the listing only adds new ones.
    known = {
        r[0]
        for r in con.execute("SELECT event_id FROM event WHERE source = ?", [SOURCE]).fetchall()
    }
    for hit in hits:
        hub = _hit_hub(hubs, hit)
        if hub is None:
            continue
        receipt.in_hubs += 1
        if event_id("sec", hit["adsh"]) in known:
            continue
        cik = hit["ciks"][0].lstrip("0")
        org = f"org:cik:{cik}"
        name = hit["display_names"][0].split("  (CIK")[0].strip()
        is_fund = any(item.startswith("3C") for item in hit.get("items") or [])
        eid = event_id("sec", hit["adsh"])
        events.append(
            {
                "event_id": eid,
                "event_type": "fund.closed" if is_fund else "round.closed",
                "occurred_at": hit["file_date"],
                "time_precision": "day",
                "derivation": "source",
                "source": SOURCE,
                "producer": PRODUCER,
                "title": f"{name} Form {hit['form']}",
                "source_url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{hit['adsh'].replace('-', '')}/",
                "attrs": {
                    "adsh": hit["adsh"],
                    "form": hit["form"],
                    "file_num": (hit.get("file_num") or [None])[0],
                    "items": hit.get("items"),
                    "enriched": False,
                },
            }
        )
        entities.append(
            {
                "entity_id": org,
                "entity_type": "org",
                "name": name,
                "kind": "fund" if is_fund else "company",
            }
        )
        aliases.append({"authority": "cik", "native_id": hit["ciks"][0], "entity_id": org})
        edges.append({"event_id": eid, "entity_id": org, "role": "issuer"})
        places.append(
            {
                "event_id": eid,
                "place_id": hub.place_id,
                "role": "subject" if is_fund else "destination",
                "weight": 1.0,
                "basis": "hq",
            }
        )
        topics += [
            {"event_id": eid, "topic_id": t, "weight": 1.0, "method": "keyword"}
            for t in sorted(classifier.keywords(name))
        ]
    receipt.new_events = insert_rows(con, "event", events)
    insert_rows(con, "entity", entities)
    insert_rows(con, "alias", aliases)
    insert_rows(con, "event_entity", edges)
    insert_rows(con, "event_place", places)
    insert_rows(con, "event_topic", topics)
    _supersede_amendments(con)
    enrich(con, start, end, hubs, classifier, receipt)
    record_window(con, SOURCE, start, end, PRODUCER)
    return receipt


def _supersede_amendments(con: duckdb.DuckDBPyConnection) -> None:
    """A later filing on the same offering (file number) supersedes the earlier one."""
    con.execute(
        """
        UPDATE event SET superseded_by = later.event_id
        FROM (
            SELECT event_id, attrs->>'file_num' AS file_num, occurred_at,
                   lead(event_id) OVER (PARTITION BY attrs->>'file_num' ORDER BY occurred_at, event_id) AS next_id
            FROM event WHERE source = 'sec-form-d' AND attrs->>'file_num' IS NOT NULL
        ) chain
        JOIN event later ON later.event_id = chain.next_id
        WHERE event.event_id = chain.event_id AND event.superseded_by IS NULL
        """
    )


def enrich(
    con: duckdb.DuckDBPyConnection,
    start: date,
    end: date,
    hubs: list[Hub],
    classifier: Classifier,
    receipt: Receipt,
) -> None:
    agent = os.environ.get("SEC_USER_AGENT")
    pending = con.execute(
        "SELECT event_id, attrs->>'adsh', source_url FROM event WHERE source = ? AND occurred_at"
        " BETWEEN ? AND ? AND NOT CAST(attrs->>'enriched' AS BOOLEAN)",
        [SOURCE, start, end],
    ).fetchall()
    if not pending:
        return
    if not agent:
        reason = f"{len(pending)} filings not enriched: SEC Archives require a contact User-Agent (SEC_USER_AGENT)"
        record_gap(con, SOURCE, start, end, reason, PRODUCER)
        receipt.gaps.append(reason)
        return
    for eid, adsh, folder in pending:
        time.sleep(SEC_INTERVAL_S)
        try:
            xml = request(
                f"{folder}primary_doc.xml",
                headers={"User-Agent": agent, "Accept": "application/xml"},
            )
            receipt.requests += 1
            doc = parse_primary_doc(xml)
        except (SourceError, ET.ParseError) as exc:
            record_gap(con, SOURCE, start, end, f"{adsh}: {exc}", PRODUCER)
            receipt.gaps.append(f"{adsh}: {exc}")
            continue
        apply_primary_doc(con, eid, doc, hubs, classifier)
        receipt.enriched += 1


def apply_primary_doc(
    con: duckdb.DuckDBPyConnection, eid: str, doc: FormD, hubs: list[Hub], classifier: Classifier
) -> None:
    con.execute(
        "UPDATE event SET event_type = ?, value = ?, unit = 'USD', currency = 'USD', value_usd = ?,"
        " value_kind = 'reported', attrs = json_merge_patch(attrs, ?) WHERE event_id = ?",
        [
            "round.closed" if doc.is_company else "fund.closed",
            doc.amount_sold,
            doc.amount_sold,
            json.dumps(
                {
                    "enriched": True,
                    "industry": doc.industry,
                    "entity_type": doc.entity_type,
                    "first_sale": doc.first_sale,
                }
            ),
            eid,
        ],
    )
    # The listing guessed the role from the exemption items; the document decides.
    con.execute(
        "UPDATE event_place SET role = ? WHERE event_id = ? AND basis = 'hq'",
        ["destination" if doc.is_company else "subject", eid],
    )
    issuer_hub = hub_for_address(hubs, doc.city, doc.state, doc.zip_code)
    edges, places = [], []
    for person in doc.persons:
        pid = f"person:local:{slug(person.name)}"
        con.execute(
            "INSERT OR IGNORE INTO entity (entity_id, entity_type, name) VALUES (?, 'person', ?)",
            [pid, person.name],
        )
        is_director = (
            "Director" in person.relationships and "Executive Officer" not in person.relationships
        )
        edges.append(
            {"event_id": eid, "entity_id": pid, "role": "director" if is_director else "executive"}
        )
        hub = hub_for_address(hubs, person.city, person.state, person.zip_code)
        if (
            is_director
            and doc.is_company
            and hub
            and issuer_hub
            and hub.place_id != issuer_hub.place_id
        ):
            places.append(
                {
                    "event_id": eid,
                    "place_id": hub.place_id,
                    "role": "origin",
                    "weight": 1.0,
                    "basis": "related_person",
                }
            )
    insert_rows(con, "event_entity", edges)
    # Fractional weight: several directors from different hubs share one origin.
    if places:
        unique = {p["place_id"]: p for p in places}
        for p in unique.values():
            p["weight"] = round(1.0 / len(unique), 6)
        insert_rows(con, "event_place", list(unique.values()))
    topic = classifier.mapped("sec_industry", doc.industry)
    if topic:
        con.execute(
            "INSERT OR IGNORE INTO event_topic VALUES (?, ?, 1.0, 'sec_industry')", [eid, topic]
        )
