"""Read model for the map and the card stream. Every function takes an open connection.

The map is the query: viewport (bbox and zoom), time window, layer, and topic select both the
map features and the cards, so the two panes answer the same question.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import duckdb

from region_atlas.ids import corridor_places
from region_atlas.metrics import ALL_TOPICS
from region_atlas.store import rollup_cte

LAYERS = ("research", "capital", "talent", "policy", "opinion")
PLACE_METRICS = {"research": ["papers", "grants"], "capital": ["offerings", "capital_raised"]}
CORRIDOR_METRICS = {"capital": "capital_flow", "talent": "talent_flow", "policy": "policy_actions"}
MAX_METRIC_CARDS = 12
MAX_CARDS = 60


@dataclass(frozen=True)
class View:
    layer: str
    start: date
    end: date
    topic: str = ALL_TOPICS
    zoom: float = 2.0
    bbox: tuple[float, float, float, float] = (
        -180.0,
        -85.0,
        180.0,
        85.0,
    )  # west, south, east, north

    @property
    def level(self) -> str:
        if self.zoom < 2.5:
            return "world"
        return "region" if self.zoom < 7.5 else "hub"

    @property
    def place_levels(self) -> tuple[str, ...]:
        return {"world": ("country", "bloc"), "region": ("hub",), "hub": ("hub",)}[self.level]

    def crosses(self, a: dict[str, Any], b: dict[str, Any]) -> bool:
        """Whether the box spanned by two places overlaps the viewport (an arc may be in view)."""
        west, south, east, north = self.bbox
        lons, lats = sorted((a["lon"], b["lon"])), sorted((a["lat"], b["lat"]))
        if lons[1] - lons[0] > 180:  # the arc takes the short way across the antimeridian
            return south <= lats[1] and lats[0] <= north
        return lons[0] <= east and west <= lons[1] and lats[0] <= north and south <= lats[1]

    def contains(self, lat: float | None, lon: float | None) -> bool:
        if lat is None or lon is None:
            return False
        west, south, east, north = self.bbox
        return south <= lat <= north and west <= lon <= east


def _rows(
    con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None = None
) -> list[dict[str, Any]]:
    cursor = con.execute(sql, params or [])
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def latest_week(con: duckdb.DuckDBPyConnection) -> date:
    row = con.execute(
        "SELECT max(period_start) FROM metric WHERE grain = 'week' AND scope_id <> 'place:m49:001'"
    ).fetchone()
    return row[0] if row and row[0] else date.today() - timedelta(days=date.today().weekday())


def meta(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    topics = _rows(con, "SELECT topic_id, parent, label FROM topic ORDER BY topic_id")
    last = latest_week(con)
    return {
        "layers": LAYERS,
        "topics": [{"topic_id": ALL_TOPICS, "parent": None, "label": "All topics"}, *topics],
        "default_window": {
            "start": str(last - timedelta(weeks=7)),
            "end": str(last + timedelta(days=6)),
        },
    }


def places(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    return _rows(
        con,
        "SELECT entity_id AS place_id, name, kind AS level, lat, lon FROM entity"
        " WHERE entity_type = 'place' AND lat IS NOT NULL AND redirect_to IS NULL",
    )


def ancestors(con: duckdb.DuckDBPyConnection, place_ids: list[str], on: date) -> set[str]:
    """Places reachable upward from `place_ids` through relations valid on `on`."""
    if not place_ids:
        return set()
    rows = con.execute(
        """
        WITH RECURSIVE up(place_id) AS (
            SELECT unnest(?::VARCHAR[])
            UNION
            SELECT pr.parent FROM up JOIN place_relation pr ON pr.child = up.place_id
            WHERE ? BETWEEN pr.valid_from AND pr.valid_to AND pr.relation <> 'treated_as'
        )
        SELECT place_id FROM up
        """,
        [place_ids, on],
    ).fetchall()
    return {r[0] for r in rows}


def periods(view: View) -> tuple[str, list[tuple[date, date]]]:
    """Grain and (start, end) periods for the window: weeks up to half a year, then months,
    then quarters, so a multi-year window stays readable."""
    days = (view.end - view.start).days
    grain = "week" if days <= 183 else "month" if days <= 3 * 366 else "quarter"
    if grain == "week":
        cur = view.start - timedelta(days=view.start.weekday())
    else:
        month = view.start.month if grain == "month" else 3 * ((view.start.month - 1) // 3) + 1
        cur = date(view.start.year, month, 1)
    out = []
    step = {"week": 0, "month": 1, "quarter": 3}[grain]
    while cur <= view.end:
        if grain == "week":
            nxt = cur + timedelta(weeks=1)
        else:
            total = cur.month - 1 + step
            nxt = date(cur.year + total // 12, total % 12 + 1, 1)
        out.append((cur, nxt - timedelta(days=1)))
        cur = nxt
    return grain, out


def _metric_series(
    con: duckdb.DuckDBPyConnection,
    metric_id: str,
    scope_ids: list[str],
    view: View,
    counting: str = "fractional",
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Values per (scope, direction) and period over the window.

    A period no ingest job covered has value None, so it never reads as zero.
    """
    if not scope_ids:
        return {}
    grain, spans = periods(view)
    rows = _rows(
        con,
        """
        SELECT scope_id, direction, period_start, value, coverage FROM metric
        WHERE metric_id = ? AND grain = ? AND counting = ? AND topic_id = ?
          AND period_start BETWEEN ? AND ? AND list_contains(?, scope_id)
        """,
        [metric_id, grain, counting, view.topic, spans[0][0], spans[-1][0], scope_ids],
    )
    found: dict[tuple[str, str], dict[date, dict[str, Any]]] = {}
    for row in rows:
        found.setdefault((row["scope_id"], row["direction"]), {})[row["period_start"]] = row
    gaps, covered = _coverage(con, metric_id, spans)
    series: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, by_period in found.items():
        series[key] = [
            {
                "period": str(p),
                "grain": grain,
                "value": by_period[p]["value"]
                if p in by_period
                else (0.0 if p in covered else None),
                "gap": (by_period[p]["coverage"] == "gap") if p in by_period else p in gaps,
            }
            for p, _ in spans
        ]
    return series


def _coverage(
    con: duckdb.DuckDBPyConnection, metric_id: str, spans: list[tuple[date, date]]
) -> tuple[set[date], set[date]]:
    """Periods with a reported source gap, and periods some source of the metric was ingested for."""

    def rows(table: str) -> list[tuple[date, date]]:
        return [
            (r[0], r[1])
            for r in con.execute(
                f"SELECT t.period_start, t.period_end FROM {table} t JOIN metric_def d"
                " ON list_contains(CASE WHEN d.scope_kind = 'corridor' THEN d.sources"
                " ELSE d.place_sources END, t.source) WHERE d.metric_id = ?",
                [metric_id],
            ).fetchall()
        ]

    def hit(found: list[tuple[date, date]]) -> set[date]:
        return {p for p, end in spans for s, e in found if s <= end and e >= p}

    return hit(rows("source_gap")), hit(rows("ingest_window"))


def map_layer(con: duckdb.DuckDBPyConnection, view: View) -> dict[str, Any]:
    """Place values for the layer's first place metric, corridor arcs, and institutions."""
    all_places = places(con)
    by_id = {p["place_id"]: p for p in all_places}
    shown = [p for p in all_places if p["level"] in view.place_levels]
    metric_ids = PLACE_METRICS.get(view.layer, [])
    totals: dict[str, float] = {}
    if metric_ids:
        series = _metric_series(con, metric_ids[0], [p["place_id"] for p in shown], view)
        totals = {
            scope: sum(pt["value"] or 0.0 for pt in pts) for (scope, _), pts in series.items()
        }
    features = [
        {
            **p,
            "value": round(totals.get(p["place_id"], 0.0), 2),
            "metric": metric_ids[0] if metric_ids else None,
        }
        for p in shown
    ]
    corridors = _corridor_values(con, view, by_id)
    institutions = (
        _institutions(con, view) if view.level == "hub" and view.layer == "research" else []
    )
    return {
        "level": view.level,
        "places": features,
        "corridors": corridors,
        "institutions": institutions,
    }


def _corridor_values(
    con: duckdb.DuckDBPyConnection, view: View, by_id: dict[str, Any]
) -> list[dict[str, Any]]:
    metric_id = CORRIDOR_METRICS.get(view.layer)
    if metric_id is None:
        return []
    grain, spans = periods(view)
    rows = _rows(
        con,
        """
        SELECT scope_id, direction, sum(value) AS value FROM metric
        WHERE metric_id = ? AND grain = ? AND counting = 'whole' AND topic_id = ?
          AND period_start BETWEEN ? AND ?
        GROUP BY scope_id, direction
        """,
        [metric_id, grain, view.topic, spans[0][0], spans[-1][0]],
    )
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        a, b = corridor_places(row["scope_id"])
        if a not in by_id or b not in by_id:
            continue
        if {by_id[a]["level"], by_id[b]["level"]} - set(view.place_levels):
            continue
        item = out.setdefault(
            row["scope_id"],
            {
                "corridor_id": row["scope_id"],
                "metric": metric_id,
                "a": by_id[a],
                "b": by_id[b],
                "value": 0.0,
                "directions": {},
            },
        )
        item["value"] += row["value"]
        item["directions"][row["direction"]] = row["value"]
    return sorted(out.values(), key=lambda c: -c["value"])


def _institutions(con: duckdb.DuckDBPyConnection, view: View) -> list[dict[str, Any]]:
    rows = _rows(
        con,
        """
        SELECT o.entity_id AS org_id, o.name, o.lat, o.lon, r.object AS hub, count(DISTINCT e.event_id) AS works
        FROM relation r
        JOIN entity o ON o.entity_id = r.subject
        LEFT JOIN event_entity ee ON ee.entity_id = o.entity_id AND ee.role = 'affiliation'
        LEFT JOIN event e ON e.event_id = ee.event_id AND e.occurred_at BETWEEN ? AND ?
        WHERE r.predicate = 'located_in' AND o.lat IS NOT NULL
        GROUP BY ALL
        """,
        [view.start, view.end],
    )
    return [r for r in rows if view.contains(r["lat"], r["lon"])]


def cards(con: duckdb.DuckDBPyConnection, view: View) -> list[dict[str, Any]]:
    """Metric cards first, then stored cards whose footprint is in view."""
    all_places = places(con)
    by_id = {p["place_id"]: p for p in all_places}
    visible = [p["place_id"] for p in all_places if view.contains(p["lat"], p["lon"])]
    focus = [p for p in visible if by_id[p]["level"] in view.place_levels] or visible
    out = _metric_cards(con, view, focus, by_id)
    out += _corridor_cards(con, view, by_id)
    if view.layer == "policy":
        out += instrument_cards(con, view, sorted(ancestors(con, visible, view.end)), by_id)
    if view.layer == "opinion":
        out += market_cards(con, view, sorted(ancestors(con, visible, view.end)), by_id)
    out += stored_cards(con, view, visible, by_id)
    return out


def _metric_cards(
    con: duckdb.DuckDBPyConnection, view: View, scope_ids: list[str], by_id: dict[str, Any]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for metric_id in PLACE_METRICS.get(view.layer, []):
        unit = con.execute(
            "SELECT unit FROM metric_def WHERE metric_id = ?", [metric_id]
        ).fetchone()
        for (scope, _), pts in _metric_series(con, metric_id, scope_ids, view).items():
            total = sum(p["value"] or 0.0 for p in pts)
            out.append(
                {
                    "card_id": f"metric:{metric_id}:{scope}",
                    "kind": "metric",
                    "layer": view.layer,
                    "title": f"{by_id[scope]['name']} · {metric_id.replace('_', ' ')}",
                    "metric": metric_id,
                    "unit": unit[0] if unit else "",
                    "value": round(total, 2),
                    "series": pts,
                    "gap": any(p["gap"] for p in pts),
                    "places": [{**by_id[scope], "role": "subject"}],
                    "topic": view.topic,
                }
            )
    out.sort(key=lambda c: -float(c["value"]))
    return out[:MAX_METRIC_CARDS]


def _corridor_cards(
    con: duckdb.DuckDBPyConnection, view: View, by_id: dict[str, Any]
) -> list[dict[str, Any]]:
    metric_id = CORRIDOR_METRICS.get(view.layer)
    if metric_id is None:
        return []
    out = []
    series = _metric_series(con, metric_id, _corridor_ids(con, metric_id), view, counting="whole")
    merged: dict[str, dict[str, Any]] = {}
    flows: dict[str, dict[tuple[str, str], float]] = defaultdict(dict)
    for (scope, direction), pts in series.items():
        a, b = corridor_places(scope)
        if a not in by_id or b not in by_id or not view.crosses(by_id[a], by_id[b]):
            continue
        if {by_id[a]["level"], by_id[b]["level"]} - set(view.place_levels):
            continue
        card = merged.setdefault(
            scope,
            {
                "card_id": f"metric:{metric_id}:{scope}",
                "kind": "metric",
                "layer": view.layer,
                "title": f"{by_id[a]['name']} ↔ {by_id[b]['name']} · {metric_id.replace('_', ' ')}",
                "metric": metric_id,
                "corridor_id": scope,
                "value": 0.0,
                "series": [dict(p) for p in pts],
                "directions": {},
                "gap": False,
                "places": [{**by_id[a], "role": "origin"}, {**by_id[b], "role": "destination"}],
                "topic": view.topic,
            },
        )
        if card["value"] or card["directions"]:
            for mine, theirs in zip(card["series"], pts, strict=True):
                if theirs["value"] is not None:
                    mine["value"] = (mine["value"] or 0.0) + theirs["value"]
        total = sum(p["value"] or 0.0 for p in pts)
        src, dst = direction.split(">")
        card["directions"][f"{by_id[src]['name']} → {by_id[dst]['name']}"] = round(total, 2)
        card["value"] = round(card["value"] + total, 2)
        card["gap"] = card["gap"] or any(p["gap"] for p in pts)
        flows[scope][(src, dst)] = total
    for scope, card in merged.items():
        # Origin and destination follow the larger flow, not the order inside the corridor ID.
        src, dst = max(flows[scope], key=lambda k: flows[scope][k])
        card["places"] = [{**by_id[src], "role": "origin"}, {**by_id[dst], "role": "destination"}]
    out = sorted(merged.values(), key=lambda c: -c["value"])
    return out[:MAX_METRIC_CARDS]


def _corridor_ids(con: duckdb.DuckDBPyConnection, metric_id: str) -> list[str]:
    return [
        r[0]
        for r in con.execute(
            "SELECT DISTINCT scope_id FROM metric WHERE metric_id = ?", [metric_id]
        ).fetchall()
    ]


def instrument_cards(
    con: duckdb.DuckDBPyConnection, view: View, scope: list[str], by_id: dict[str, Any]
) -> list[dict[str, Any]]:
    """One card per instrument with a stage change in the window on a jurisdiction in view,
    carrying the instrument's whole stage sequence."""
    rows = _rows(
        con,
        """
        WITH hits AS (
            SELECT DISTINCT ee.entity_id AS instrument
            FROM event e
            JOIN event_entity ee ON ee.event_id = e.event_id AND ee.role = 'subject'
            JOIN event_place ep ON ep.event_id = e.event_id
            WHERE e.event_type = 'instrument.stage_changed' AND e.occurred_at BETWEEN ? AND ?
              AND list_contains(?, ep.place_id)
        )
        SELECT h.instrument, i.name, i.kind AS branch, e.event_id, e.occurred_at,
               e.attrs->>'stage' AS stage, e.source_url,
               (SELECT list(ep.place_id || '|' || ep.role) FROM event_place ep WHERE ep.event_id = e.event_id) AS places
        FROM hits h
        JOIN entity i ON i.entity_id = h.instrument
        JOIN event_entity ee ON ee.entity_id = h.instrument AND ee.role = 'subject'
        JOIN event e ON e.event_id = ee.event_id AND e.event_type = 'instrument.stage_changed'
        ORDER BY h.instrument, e.occurred_at, e.event_id
        """,
        [view.start, view.end, scope],
    )
    cards: dict[str, dict[str, Any]] = {}
    for row in rows:
        card = cards.setdefault(
            row["instrument"],
            {
                "card_id": f"instrument:{row['instrument']}",
                "kind": "instrument",
                "layer": "policy",
                "title": row["name"],
                "producer": row["branch"],
                "stages": [],
                "places": [],
                "as_of": None,
            },
        )
        card["stages"].append(
            {
                "date": str(row["occurred_at"]),
                "stage": row["stage"],
                "url": row["source_url"],
                "in_window": view.start <= row["occurred_at"] <= view.end,
            }
        )
        for item in row["places"] or []:
            place, role = item.split("|")
            if place in by_id and not any(
                p["place_id"] == place and p["role"] == role for p in card["places"]
            ):
                card["places"].append({**by_id[place], "role": role})
    out = list(cards.values())
    out.sort(key=lambda c: max(s["date"] for s in c["stages"] if s["in_window"]), reverse=True)
    return out[:MAX_CARDS]


def market_cards(
    con: duckdb.DuckDBPyConnection, view: View, scope: list[str], by_id: dict[str, Any]
) -> list[dict[str, Any]]:
    """Prediction-market contracts about a place in view, with their price over the window."""
    contracts = _rows(
        con,
        """
        SELECT i.entity_id, i.name, i.attrs->>'url' AS url,
               list(r.object || '|' || coalesce(r.attrs->>'role', 'subject')) AS places
        FROM entity i JOIN relation r ON r.subject = i.entity_id AND r.predicate = 'concerns'
        WHERE i.kind = 'market'
        GROUP BY ALL
        HAVING len(list_intersect(list(r.object), ?::VARCHAR[])) > 0
        """,
        [scope],
    )
    _, spans = periods(view)
    out = []
    for c in contracts:
        rows = con.execute(
            "SELECT series_id, ts::DATE, value FROM series WHERE starts_with(series_id, ?)"
            " AND ts::DATE BETWEEN ? AND ? ORDER BY ts",
            [c["entity_id"] + ":", spans[0][0], spans[-1][1]],
        ).fetchall()
        if not rows:
            continue
        last_in = {}
        for _, day, value in rows:
            period = next(p for p, e in spans if p <= day <= e)
            last_in[period] = value
        out.append(
            {
                "card_id": f"market:{c['entity_id']}",
                "kind": "market",
                "layer": "opinion",
                "title": c["name"],
                "producer": "polymarket",
                "value": round(rows[-1][2], 3),
                "unit": "probability",
                "series": [
                    {"period": str(p), "value": last_in.get(p), "gap": False} for p, _ in spans
                ],
                "url": c["url"],
                "outcome": rows[-1][0].rsplit(":", 1)[-1],
                "places": [
                    {**by_id[p.split("|")[0]], "role": p.split("|")[1]}
                    for p in c["places"]
                    if p.split("|")[0] in by_id
                ],
            }
        )
    return out


def stored_cards(
    con: duckdb.DuckDBPyConnection, view: View, visible: list[str], by_id: dict[str, Any]
) -> list[dict[str, Any]]:
    """Cards with a place in view, or on an ancestor of a place in view (a US card shows over Boston).

    Superseded cards are hidden. Cards without places never reach the main view.
    """
    scope = sorted(ancestors(con, visible, view.end))
    rows = _rows(
        con,
        """
        SELECT c.card_id, c.kind, c.layer, c.title, c.question, c.question_key, c.pointer, c.body_path,
               c.window_start, c.window_end, c.as_of::VARCHAR AS as_of, c.session_id, c.supersedes,
               c.status, c.visibility, c.producer, c.attrs
        FROM card c
        WHERE EXISTS (SELECT 1 FROM card_place cp WHERE cp.card_id = c.card_id AND list_contains(?, cp.place_id))
          AND NOT EXISTS (SELECT 1 FROM card n WHERE n.supersedes = c.card_id)
          AND (c.layer IS NULL OR c.layer = ?)
          AND (c.window_end IS NULL OR c.window_end >= ?)
          AND (c.window_start IS NULL OR c.window_start <= ?)
        ORDER BY c.as_of DESC
        LIMIT ?
        """,
        [scope, view.layer, view.start, view.end, MAX_CARDS],
    )
    return [hydrate(con, row, by_id) for row in rows]


def hydrate(
    con: duckdb.DuckDBPyConnection, row: dict[str, Any], by_id: dict[str, Any] | None = None
) -> dict[str, Any]:
    by_id = by_id or {p["place_id"]: p for p in places(con)}
    cid = row["card_id"]
    row["attrs"] = json.loads(row["attrs"]) if row.get("attrs") else {}
    row["places"] = [
        {**by_id[p], "role": role}
        for p, role in con.execute(
            "SELECT place_id, role FROM card_place WHERE card_id = ?", [cid]
        ).fetchall()
        if p in by_id
    ]
    row["topics"] = [
        r[0]
        for r in con.execute("SELECT topic_id FROM card_topic WHERE card_id = ?", [cid]).fetchall()
    ]
    row["entities"] = _rows(
        con,
        "SELECT ce.entity_id, ce.role, e.name FROM card_entity ce LEFT JOIN entity e USING (entity_id)"
        " WHERE ce.card_id = ?",
        [cid],
    )
    row["evidence"] = _rows(
        con,
        'SELECT ev.evidence_id, ev.source_ref, ev.quote, ev.claim, ev.verified, ev.start, ev."end"'
        " FROM card_evidence ce JOIN evidence ev USING (evidence_id) WHERE ce.card_id = ?",
        [cid],
    )
    # Staleness drives refresh, which only dig cards offer.
    row["staleness"] = staleness(con, cid) if row["kind"] == "dig" else 0
    for key in ("window_start", "window_end"):
        if row.get(key) is not None:
            row[key] = str(row[key])
    return row


def staleness(con: duckdb.DuckDBPyConnection, card_id: str) -> int:
    """Events observed on the card's footprint since the card's `as_of`."""
    row = con.execute(
        f"""
        WITH RECURSIVE {rollup_cte()}
        SELECT count(DISTINCT s.event_id) FROM event_scope s
        JOIN event e ON e.event_id = s.event_id
        JOIN card c ON c.card_id = ?
        JOIN card_place cp ON cp.card_id = c.card_id AND cp.place_id = s.scope_id
        JOIN event_type t ON t.event_type = e.event_type
        WHERE e.observed_at > c.as_of AND (c.layer IS NULL OR t.layer = c.layer)
          AND e.derivation <> 'inferred'
        """,
        [card_id],
    ).fetchone()
    return int(row[0]) if row else 0
