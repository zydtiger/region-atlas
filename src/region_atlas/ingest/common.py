"""Shared ingest helpers: topic classification, hub matching, and source gaps."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import duckdb


@dataclass
class Classifier:
    """Maps external classifications and free text to topic IDs."""

    maps: dict[str, dict[str, str]]
    patterns: list[tuple[str, re.Pattern[str]]]

    @classmethod
    def load(cls, con: duckdb.DuckDBPyConnection) -> Classifier:
        maps: dict[str, dict[str, str]] = {}
        for authority, native, topic in con.execute(
            "SELECT authority, native_id, topic_id FROM topic_map"
        ).fetchall():
            maps.setdefault(authority, {})[native] = topic
        patterns = []
        for topic, keywords in con.execute(
            "SELECT topic_id, keywords FROM topic WHERE len(keywords) > 0 ORDER BY topic_id"
        ).fetchall():
            alternation = "|".join(re.escape(k) for k in sorted(keywords, key=len, reverse=True))
            patterns.append((topic, re.compile(rf"(?<![\w-])(?:{alternation})(?![\w-])", re.I)))
        return cls(maps, patterns)

    def mapped(self, authority: str, native_id: str | None) -> str | None:
        return self.maps.get(authority, {}).get(native_id) if native_id else None

    def keywords(self, text: str | None) -> set[str]:
        if not text:
            return set()
        return {topic for topic, pattern in self.patterns if pattern.search(text)}


@dataclass
class Hub:
    place_id: str
    name: str
    lat: float
    lon: float
    country: str | None
    radius_km: float | None
    zip3: set[str] = field(default_factory=set)
    cities: set[str] = field(default_factory=set)
    sec_codes: set[str] = field(default_factory=set)
    countries: set[str] = field(default_factory=set)
    min_lat: float | None = None
    max_lat: float | None = None

    def __post_init__(self) -> None:
        if not self.countries and self.country:
            self.countries = {self.country}

    def contains(self, country: str | None, lat: float | None, lon: float | None) -> bool:
        if country is None or country not in self.countries or lat is None or lon is None:
            return False
        assert self.radius_km is not None
        return (
            (self.min_lat is None or lat >= self.min_lat)
            and (self.max_lat is None or lat <= self.max_lat)
            and haversine_km(self.lat, self.lon, lat, lon) <= self.radius_km
        )


def best_hub(
    hubs: list[Hub], country: str | None, lat: float | None, lon: float | None
) -> Hub | None:
    if lat is None or lon is None:
        return None
    return min(
        (h for h in hubs if h.contains(country, lat, lon)),
        key=lambda h: (haversine_km(h.lat, h.lon, lat, lon), h.place_id),
        default=None,
    )


def load_hubs(con: duckdb.DuckDBPyConnection) -> list[Hub]:
    hubs = []
    for place_id, name, lat, lon, attrs in con.execute(
        "SELECT entity_id, name, lat, lon, attrs FROM entity WHERE kind = 'hub' ORDER BY entity_id"
    ).fetchall():
        match: dict[str, Any] = json.loads(attrs or "{}").get("match", {})
        hubs.append(
            Hub(
                place_id,
                name,
                lat,
                lon,
                match.get("country"),
                match.get("radius_km"),
                set(match.get("zip3", [])),
                set(match.get("cities", [])),
                set(match.get("sec_codes", [])),
                countries=set(
                    match.get("countries") or ([match["country"]] if match.get("country") else [])
                ),
                min_lat=match.get("min_lat"),
                max_lat=match.get("max_lat"),
            )
        )
    return hubs


def hub_for_zip(hubs: list[Hub], zip_code: str | None) -> Hub | None:
    if not zip_code:
        return None
    prefix = zip_code.strip()[:3]
    return next((h for h in hubs if prefix in h.zip3), None)


def hub_for_address(
    hubs: list[Hub], city: str | None, state: str | None, zip_code: str | None
) -> Hub | None:
    """Hub of an EDGAR address: ZIP prefix for US hubs, else city name within the country code."""
    if zip_code and state and len(state) == 2 and state.isalpha() and state.isupper():
        by_zip = hub_for_zip(hubs, zip_code)
        if by_zip:
            return by_zip
    name = (city or "").strip().lower()
    for hub in hubs:
        if name in hub.cities and (state or "").upper() in hub.sec_codes:
            return hub
    return None


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def clear_gaps(
    con: duckdb.DuckDBPyConnection, source: str, start: date, end: date, producer: str
) -> None:
    """A rerun over [start, end] re-records its failures, so earlier gaps inside it are stale."""
    con.execute(
        "DELETE FROM source_gap WHERE source = ? AND period_start >= ? AND period_end <= ?"
        " AND producer = ?",
        [source, start, end, producer],
    )


def clear_producer_gaps(con: duckdb.DuckDBPyConnection, source: str, producer: str) -> None:
    """For jobs that cover all of history each run: drop every earlier gap of this producer."""
    con.execute("DELETE FROM source_gap WHERE source = ? AND producer = ?", [source, producer])


def record_gap(
    con: duckdb.DuckDBPyConnection, source: str, start: date, end: date, reason: str, producer: str
) -> None:
    con.execute(
        "INSERT INTO source_gap VALUES (?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET"
        " reason = source_gap.reason || '; ' || excluded.reason",
        [source, start, end, reason[:2000], producer],
    )


def record_window(
    con: duckdb.DuckDBPyConnection, source: str, start: date, end: date, producer: str
) -> None:
    con.execute(
        "INSERT OR IGNORE INTO ingest_window (source, period_start, period_end, producer)"
        " VALUES (?, ?, ?, ?)",
        [source, start, end, producer],
    )
