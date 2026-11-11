"""NIH RePORTER and NSF Awards ingest as `grant.awarded` events, attributed to hubs by ZIP."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import duckdb

from region_atlas.http import SourceError, get_json
from region_atlas.ids import event_id, slug
from region_atlas.ingest.common import (
    Classifier,
    Hub,
    clear_gaps,
    hub_for_zip,
    load_hubs,
    record_gap,
    record_window,
)
from region_atlas.store import insert_rows

NIH_API = "https://api.reporter.nih.gov/v2/projects/search"
NSF_API = "https://api.nsf.gov/services/v1/awards.json"
NIH_PAGE = 500
NSF_PAGE = 25
NSF_FIELDS = (
    "id,title,abstractText,awardeeName,awardeeCity,awardeeStateCode,awardeeZipCode,"
    "fundsObligatedAmt,date,startDate,expDate,agency,fundProgramName,ueiNumber,pdPIName"
)


@dataclass
class Receipt:
    source: str
    requests: int = 0
    fetched: int = 0
    in_hubs: int = 0
    in_scope: int = 0
    new_events: int = 0
    gaps: list[str] = field(default_factory=list)


@dataclass
class Grant:
    native_id: str
    title: str
    text: str
    occurred_at: date
    effective_from: date | None
    effective_to: date | None
    amount: float | None
    org_name: str
    uei: str | None
    zip_code: str | None
    url: str
    attrs: dict[str, Any]


def _us_states(con: duckdb.DuckDBPyConnection, hubs: list[Hub]) -> list[str]:
    """States of the hubs that carry ZIP rules; ZIP prefixes do the attribution."""
    zipped = [h.place_id for h in hubs if h.zip3]
    rows = con.execute(
        "SELECT DISTINCT parent FROM place_relation WHERE relation = 'admin_parent'"
        " AND parent LIKE 'place:iso:US-%' AND list_contains(?, child)",
        [zipped],
    ).fetchall()
    return sorted(r[0].removeprefix("place:iso:US-") for r in rows)


def _store(
    con: duckdb.DuckDBPyConnection,
    source: str,
    producer: str,
    grants: list[Grant],
    hubs: list[Hub],
    classifier: Classifier,
    fallback_topic: str | None,
    receipt: Receipt,
) -> None:
    rows: dict[str, list[dict[str, Any]]] = {
        k: [] for k in ("events", "entities", "aliases", "edges", "places", "topics")
    }
    events, entities, aliases = rows["events"], rows["entities"], rows["aliases"]
    edges, places, topics = rows["edges"], rows["places"], rows["topics"]
    for grant in grants:
        hub = hub_for_zip(hubs, grant.zip_code)
        if hub is None:
            continue
        receipt.in_hubs += 1
        found = classifier.keywords(f"{grant.title}\n{grant.text}")
        method = "keyword"
        if not found and fallback_topic:
            found, method = {fallback_topic}, "source_default"
        if not found:
            continue  # outside the AI and bio topic tree
        receipt.in_scope += 1
        eid = event_id(source, grant.native_id)
        org = f"org:local:{slug(grant.org_name)}"
        events.append(
            {
                "event_id": eid,
                "event_type": "grant.awarded",
                "occurred_at": grant.occurred_at,
                "time_precision": "day",
                "effective_from": grant.effective_from,
                "effective_to": grant.effective_to,
                "value": grant.amount,
                "unit": "USD" if grant.amount is not None else None,
                "currency": "USD" if grant.amount is not None else None,
                "value_usd": grant.amount,
                "value_kind": "exact" if grant.amount is not None else None,
                "derivation": "source",
                "source": source,
                "source_url": grant.url,
                "producer": producer,
                "title": grant.title,
                "attrs": grant.attrs,
            }
        )
        entities.append({"entity_id": org, "entity_type": "org", "name": grant.org_name})
        if grant.uei:
            aliases.append({"authority": "uei", "native_id": grant.uei, "entity_id": org})
        edges.append({"event_id": eid, "entity_id": org, "role": "recipient"})
        places.append(
            {
                "event_id": eid,
                "place_id": hub.place_id,
                "role": "subject",
                "weight": 1.0,
                "basis": "affiliation",
            }
        )
        topics.extend(
            {"event_id": eid, "topic_id": t, "weight": 1.0, "method": method} for t in sorted(found)
        )
    receipt.new_events = insert_rows(con, "event", events)
    insert_rows(con, "entity", entities)
    insert_rows(con, "alias", aliases)
    insert_rows(con, "event_entity", edges)
    insert_rows(con, "event_place", places)
    insert_rows(con, "event_topic", topics)


def _day(value: str | None) -> date | None:
    if not value:
        return None
    if "/" in value:
        return datetime.strptime(value, "%m/%d/%Y").date()
    return date.fromisoformat(value[:10])


def ingest_nih(con: duckdb.DuckDBPyConnection, start: date, end: date) -> Receipt:
    source, producer = "nih-reporter", "nih-reporter@1"
    receipt = Receipt(source)
    hubs = load_hubs(con)
    clear_gaps(con, source, start, end, producer)
    grants: list[Grant] = []
    offset = 0
    try:
        while True:
            data = get_json(
                NIH_API,
                body={
                    "criteria": {
                        "award_notice_date": {"from_date": str(start), "to_date": str(end)},
                        "org_states": _us_states(con, hubs),
                    },
                    "offset": offset,
                    "limit": NIH_PAGE,
                },
            )
            receipt.requests += 1
            for row in data["results"]:
                org = row.get("organization") or {}
                grants.append(
                    Grant(
                        native_id=str(row["appl_id"]),
                        title=row.get("project_title") or "",
                        text=" ".join(
                            filter(None, [row.get("abstract_text"), row.get("pref_terms")])
                        ),
                        occurred_at=_day(row["award_notice_date"]) or start,
                        effective_from=_day(row.get("budget_start")),
                        effective_to=_day(row.get("budget_end")),
                        amount=row.get("award_amount"),
                        org_name=org.get("org_name") or "unknown",
                        uei=org.get("primary_uei"),
                        zip_code=org.get("org_zipcode"),
                        url=f"https://reporter.nih.gov/project-details/{row['appl_id']}",
                        attrs={
                            "project_num": row.get("project_num"),
                            "activity_code": row.get("activity_code"),
                            "is_new": row.get("is_new"),
                            "pi": row.get("contact_pi_name"),
                        },
                    )
                )
            offset += NIH_PAGE
            # RePORTER refuses offsets past 14,999; a larger window must be split.
            if offset >= data["meta"]["total"] or offset > 14_500:
                if offset < data["meta"]["total"]:
                    raise SourceError("more than 15,000 results; use a shorter window")
                break
    except SourceError as exc:
        record_gap(con, source, start, end, str(exc), producer)
        receipt.gaps.append(str(exc))
    receipt.fetched = len(grants)
    _store(con, source, producer, grants, hubs, Classifier.load(con), "topic:bio", receipt)
    record_window(con, source, start, end, producer)
    return receipt


def ingest_nsf(con: duckdb.DuckDBPyConnection, start: date, end: date) -> Receipt:
    source, producer = "nsf-awards", "nsf-awards@1"
    receipt = Receipt(source)
    hubs = load_hubs(con)
    clear_gaps(con, source, start, end, producer)
    grants: list[Grant] = []
    try:
        for state in _us_states(con, hubs):
            offset = 1
            while True:
                data = get_json(
                    NSF_API,
                    params={
                        "dateStart": start.strftime("%m/%d/%Y"),
                        "dateEnd": end.strftime("%m/%d/%Y"),
                        "awardeeStateCode": state,
                        "printFields": NSF_FIELDS,
                        "rpp": NSF_PAGE,
                        "offset": offset,
                    },
                )
                receipt.requests += 1
                response = data.get("response", {})
                if response.get("serviceNotification"):
                    raise SourceError(str(response["serviceNotification"])[:500])
                rows = response.get("award", [])
                for row in rows:
                    amount = row.get("fundsObligatedAmt")
                    grants.append(
                        Grant(
                            native_id=str(row["id"]),
                            title=row.get("title") or "",
                            text=row.get("abstractText") or "",
                            occurred_at=_day(row["date"]) or start,
                            effective_from=_day(row.get("startDate")),
                            effective_to=_day(row.get("expDate")),
                            amount=float(amount) if amount else None,
                            org_name=row.get("awardeeName") or "unknown",
                            uei=row.get("ueiNumber"),
                            zip_code=row.get("awardeeZipCode"),
                            url=f"https://www.nsf.gov/awardsearch/showAward?AWD_ID={row['id']}",
                            attrs={
                                "program": row.get("fundProgramName"),
                                "pi": row.get("pdPIName"),
                            },
                        )
                    )
                if len(rows) < NSF_PAGE:
                    break
                offset += NSF_PAGE
    except SourceError as exc:
        record_gap(con, source, start, end, str(exc), producer)
        receipt.gaps.append(str(exc))
    receipt.fetched = len(grants)
    _store(con, source, producer, grants, hubs, Classifier.load(con), None, receipt)
    record_window(con, source, start, end, producer)
    return receipt
