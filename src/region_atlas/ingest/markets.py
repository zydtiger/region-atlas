"""Prediction-market prices: watched Polymarket contracts into the `series` table.

Contracts are instruments; prices are a series, outside the event table. A contract's places
and topics are stored as relations so cards and the map can reach it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

import duckdb

from region_atlas.http import SourceError, get_json
from region_atlas.store import insert_rows, registry, upsert_entity

GAMMA = "https://gamma-api.polymarket.com/markets"
CLOB = "https://clob.polymarket.com/prices-history"
PRODUCER = "polymarket@1"


@dataclass
class Receipt:
    requests: int = 0
    contracts: int = 0
    new_points: int = 0
    gaps: list[str] = field(default_factory=list)


def ingest_polymarket(con: duckdb.DuckDBPyConnection) -> Receipt:
    receipt = Receipt()
    for watch in registry("markets")["polymarket"]:
        instrument = f"instrument:polymarket:{watch['slug']}"
        try:
            markets = get_json(GAMMA, params={"slug": watch["slug"]})
            receipt.requests += 1
            if not markets:
                raise SourceError("no such market")
            market = markets[0]
            token = json.loads(market["clobTokenIds"])[0]
            outcome = json.loads(market["outcomes"])[0].lower()
            history = get_json(CLOB, params={"market": token, "interval": "max", "fidelity": 1440})
            receipt.requests += 1
        except (SourceError, KeyError, ValueError) as exc:
            receipt.gaps.append(f"{watch['slug']}: {exc}")
            continue
        receipt.contracts += 1
        upsert_entity(
            con,
            instrument,
            "instrument",
            market["question"],
            kind="market",
            attrs={
                "branch": "market",
                "end_date": market.get("endDate"),
                "url": f"https://polymarket.com/market/{watch['slug']}",
            },
        )
        for place in watch.get("places", []):
            con.execute(
                "INSERT OR IGNORE INTO relation (subject, predicate, object, attrs, producer)"
                " VALUES (?, 'concerns', ?, ?, ?)",
                [instrument, place["place_id"], json.dumps({"role": place["role"]}), PRODUCER],
            )
        for topic in watch.get("topics", []):
            con.execute(
                "INSERT OR IGNORE INTO relation (subject, predicate, object, producer)"
                " VALUES (?, 'about', ?, ?)",
                [instrument, topic, PRODUCER],
            )
        points = [
            {
                "series_id": f"{instrument}:{outcome}",
                "ts": datetime.fromtimestamp(p["t"], UTC).isoformat(),
                "value": p["p"],
            }
            for p in history.get("history", [])
        ]
        receipt.new_points += insert_rows(con, "series", points)
    return receipt
