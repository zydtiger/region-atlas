"""Read model for the map and the card stream. Every function takes an open connection.

The map is the query: viewport (bbox and zoom), time window, layer, and topic select both the
map features and the cards, so the two panes answer the same question.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb

from region_atlas import store
from region_atlas.ids import corridor_id, corridor_places
from region_atlas.metrics import ALL_TOPICS, PLACE_ROLES, TOPIC_CLOSURE
from region_atlas.store import rollup_cte

# Fallback defaults used only if `layer_def` has not been populated yet.
LAYERS = ("research", "capital", "talent", "policy", "opinion")
_FALLBACK_LAYERS: tuple[dict[str, Any], ...] = (
    {
        "layer": "research",
        "pack": "ai-bio",
        "label": "research",
        "color": "#1f6feb",
        "window_days": 56,
        "place_metrics": ["papers", "grants"],
        "corridor_metric": None,
        "sort_order": 0,
    },
    {
        "layer": "capital",
        "pack": "ai-bio",
        "label": "capital",
        "color": "#b5651d",
        "window_days": 56,
        "place_metrics": ["round_usd", "rounds", "fund_usd"],
        "corridor_metric": "capital_flow",
        "sort_order": 1,
    },
    {
        "layer": "talent",
        "pack": "ai-bio",
        "label": "talent",
        "color": "#2e8b57",
        "window_days": 3653,
        "place_metrics": [],
        "corridor_metric": "talent_flow",
        "sort_order": 2,
    },
    {
        "layer": "policy",
        "pack": "ai-bio",
        "label": "policy",
        "color": "#8e44ad",
        "window_days": 1096,
        "place_metrics": [],
        "corridor_metric": "policy_actions",
        "sort_order": 3,
    },
    {
        "layer": "opinion",
        "pack": "ai-bio",
        "label": "opinion",
        "color": "#c0392b",
        "window_days": 56,
        "place_metrics": [],
        "corridor_metric": None,
        "sort_order": 4,
    },
)
_FALLBACK_METRIC_LABELS = {
    "round_usd": "raised in company rounds",
    "rounds": "company rounds",
    "fund_usd": "raised by funds and vehicles",
}
MAX_METRIC_CARDS = 12
MAX_CARDS = 60


def layer_defs(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    rows = store.layers(con)
    return rows if rows else [dict(r) for r in _FALLBACK_LAYERS]


def layer_names(con: duckdb.DuckDBPyConnection) -> list[str]:
    return [row["layer"] for row in layer_defs(con)]


def layer_def(con: duckdb.DuckDBPyConnection, layer: str) -> dict[str, Any] | None:
    return next((row for row in layer_defs(con) if row["layer"] == layer), None)


def default_layer(con: duckdb.DuckDBPyConnection) -> str:
    names = layer_names(con)
    return "research" if "research" in names else names[0]


def require_layer(con: duckdb.DuckDBPyConnection, layer: str) -> dict[str, Any]:
    found = layer_def(con, layer)
    if found is None:
        raise ValueError(f"unknown layer: {layer}")
    return found


def metric_labels(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    rows = con.execute(
        "SELECT metric_id, label FROM metric_def WHERE label IS NOT NULL AND trim(label) <> ''"
    ).fetchall()
    return {str(m_id): str(label) for m_id, label in rows}


@dataclass(frozen=True)
class View:
    layer: str
    start: date
    end: date
    topic: str = ALL_TOPICS
    zoom: float = 2.0
    bloc: str | None = None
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
        """One place level per zoom level; blocs are a selection, never a bubble."""
        return {"world": ("country",), "region": ("hub",), "hub": ("hub",)}[self.level]

    # A bbox with west > east crosses the antimeridian (the Pacific is in the middle of the view).

    def crosses(self, a: dict[str, Any], b: dict[str, Any]) -> bool:
        """Whether the box spanned by two places overlaps the viewport (an arc may be in view)."""
        west, south, east, north = self.bbox
        lats = sorted((a["lat"], b["lat"]))
        if lats[0] > north or lats[1] < south:
            return False
        lo, hi = sorted((a["lon"], b["lon"]))
        if hi - lo > 180:  # the arc takes the short way across the antimeridian
            lo, hi = hi, lo + 360
        east = east if west <= east else east + 360
        return any(lo <= east + k and west + k <= hi for k in (-360, 0, 360))

    def contains(self, lat: float | None, lon: float | None) -> bool:
        if lat is None or lon is None:
            return False
        west, south, east, north = self.bbox
        if not south <= lat <= north:
            return False
        return west <= lon <= east if west <= east else (lon >= west or lon <= east)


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
    layer_rows = layer_defs(con)
    names = [row["layer"] for row in layer_rows]
    topics = _rows(con, "SELECT topic_id, parent, label FROM topic ORDER BY topic_id")
    windows = layer_windows(con)
    default_l = "research" if "research" in windows else names[0]
    blocs = _rows(
        con,
        "SELECT entity_id AS place_id, name FROM entity WHERE entity_type = 'place' AND kind = 'bloc'"
        " AND redirect_to IS NULL ORDER BY name",
    )
    return {
        "layers": names,
        "layer_defs": {row["layer"]: row for row in layer_rows},
        "metric_labels": metric_labels(con),
        "topics": [{"topic_id": ALL_TOPICS, "parent": None, "label": "All topics"}, *topics],
        "default_window": {k: windows[default_l][k] for k in ("start", "end")},
        "layer_windows": windows,
        "blocs": blocs,
    }


def layer_windows(con: duckdb.DuckDBPyConnection) -> dict[str, dict[str, Any]]:
    """Per layer: a default window ending at the layer's latest data (never after the latest
    ingested week), and the first and last dates of its data."""
    layer_rows = layer_defs(con)
    week_end = latest_week(con) + timedelta(days=6)
    ranges = {
        layer: (first, last)
        for layer, first, last in con.execute(
            "SELECT t.layer, min(e.occurred_at), max(e.occurred_at) FROM event e"
            " JOIN event_type t USING (event_type) WHERE e.derivation <> 'inferred'"
            " AND e.superseded_by IS NULL GROUP BY t.layer"
        ).fetchall()
    }
    series = con.execute("SELECT min(ts)::DATE, max(ts)::DATE FROM series").fetchone()
    if series and series[0] and any(row["layer"] == "opinion" for row in layer_rows):
        ranges.setdefault("opinion", series)
    out: dict[str, dict[str, Any]] = {}
    for row in layer_rows:
        layer = row["layer"]
        span = timedelta(days=int(row["window_days"]))
        first, last = ranges.get(layer, (None, None))
        end = min(last, week_end) if last else week_end
        out[layer] = {
            "start": str(end - span),
            "end": str(end),
            "first": str(first) if first else None,
            "last": str(last) if last else None,
        }
    return out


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


def periods(view: View, precision: str = "day") -> tuple[str, list[tuple[date, date]]]:
    """Grain and (start, end) periods for the window: weeks up to half a year, then months,
    then quarters, so a multi-year window stays readable. Events known only to the year
    (`precision` "year") get yearly periods, so they do not read as one spike per January."""
    days = (view.end - view.start).days
    grain = "week" if days <= 183 else "month" if days <= 3 * 366 else "quarter"
    if precision == "year":
        grain = "year"
    if grain == "week":
        cur = view.start - timedelta(days=view.start.weekday())
    else:
        month = 3 * ((view.start.month - 1) // 3) + 1 if grain == "quarter" else 1
        cur = date(view.start.year, view.start.month if grain == "month" else month, 1)
    out = []
    step = {"week": 0, "month": 1, "quarter": 3, "year": 12}[grain]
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
    grain, spans = periods(view, _precision(con, metric_id))
    rows = _rows(
        con,
        """
        SELECT scope_id, direction, period_start, value, coverage FROM metric
        WHERE metric_id = ? AND grain = ? AND counting = ? AND topic_id = ?
          AND period_start BETWEEN ? AND ? AND list_contains(?, scope_id)
        """,
        [
            metric_id,
            STORED_GRAIN.get(grain, grain),
            counting,
            view.topic,
            spans[0][0],
            spans[-1][1],
            scope_ids,
        ],
    )
    # Year periods are summed from the stored quarters.
    found: dict[tuple[str, str], dict[date, dict[str, Any]]] = {}
    for row in rows:
        period = next(p for p, e in spans if p <= row["period_start"] <= e)
        cell = found.setdefault((row["scope_id"], row["direction"]), {}).setdefault(
            period, {"value": 0.0, "gap": False}
        )
        cell["value"] += row["value"]
        cell["gap"] = cell["gap"] or row["coverage"] == "gap"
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
                "gap": by_period[p]["gap"] if p in by_period else p in gaps,
            }
            for p, _ in spans
        ]
    return series


# The metric table has no year grain; year periods sum its quarters.
STORED_GRAIN = {"year": "quarter"}


def _precision(con: duckdb.DuckDBPyConnection, metric_id: str) -> str:
    """ "year" when every event behind the metric is known only to the year, else "day"."""
    row = con.execute(
        "SELECT bool_and(e.time_precision = 'year') FROM event e JOIN metric_def d"
        " ON list_contains(d.event_types, e.event_type) WHERE d.metric_id = ?",
        [metric_id],
    ).fetchone()
    return "year" if row and row[0] else "day"


def previous_view(view: View, precision: str = "day") -> View:
    """The window of equal length that ends just before the first period of `view`."""
    _, spans = periods(view, precision)
    end = spans[0][0] - timedelta(days=1)
    return replace(view, start=end - (view.end - view.start), end=end)


def _previous_totals(
    con: duckdb.DuckDBPyConnection,
    metric_id: str,
    scope_ids: list[str],
    view: View,
    counting: str = "fractional",
) -> dict[str, float | None]:
    """Per scope, the total over the previous window of equal length. All None when a period
    of it has a source gap or was never ingested: no change against a partial baseline."""
    prev = previous_view(view, _precision(con, metric_id))
    _, spans = periods(prev, _precision(con, metric_id))
    gaps, covered = _coverage(con, metric_id, spans)
    if gaps or not all(p in covered for p, _ in spans):
        return dict.fromkeys(scope_ids)
    out: dict[str, float | None] = dict.fromkeys(scope_ids, 0.0)
    for (scope, _), pts in _metric_series(con, metric_id, scope_ids, prev, counting).items():
        out[scope] = (out[scope] or 0.0) + sum(p["value"] or 0.0 for p in pts)
    return out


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
    ldef = layer_def(con, view.layer)
    metric_ids = list(ldef["place_metrics"]) if ldef else []
    totals: dict[str, float] = {}
    if metric_ids:
        series = _metric_series(con, metric_ids[0], [p["place_id"] for p in shown], view)
        totals = {
            scope: sum(pt["value"] or 0.0 for pt in pts) for (scope, _), pts in series.items()
        }
    members = bloc_members(con, view, [p["place_id"] for p in shown])
    features = [
        {
            **p,
            "value": round(totals.get(p["place_id"], 0.0), 2),
            "metric": metric_ids[0] if metric_ids else None,
            "in_bloc": p["place_id"] in members,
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


def bloc_members(con: duckdb.DuckDBPyConnection, view: View, place_ids: list[str]) -> set[str]:
    """Places among `place_ids` that belong to the selected bloc on the window's end date."""
    if not view.bloc:
        return set()
    return {p for p in place_ids if view.bloc in ancestors(con, [p], view.end)}


def _corridor_values(
    con: duckdb.DuckDBPyConnection, view: View, by_id: dict[str, Any]
) -> list[dict[str, Any]]:
    ldef = layer_def(con, view.layer)
    metric_id = ldef["corridor_metric"] if ldef else None
    if not metric_id:
        return []
    grain, spans = periods(view, _precision(con, metric_id))
    rows = _rows(
        con,
        """
        SELECT scope_id, direction, sum(value) AS value FROM metric
        WHERE metric_id = ? AND grain = ? AND counting = 'whole' AND topic_id = ?
          AND period_start BETWEEN ? AND ?
        GROUP BY scope_id, direction
        """,
        [metric_id, STORED_GRAIN.get(grain, grain), view.topic, spans[0][0], spans[-1][1]],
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
    bloc = [view.bloc] if view.bloc and view.bloc in by_id else []
    out = _metric_cards(con, view, bloc, by_id) if bloc else []
    out += _metric_cards(con, view, focus, by_id)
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
    ldef = layer_def(con, view.layer)
    order = list(ldef["place_metrics"]) if ldef else []
    labels = metric_labels(con)
    for metric_id in order:
        unit = con.execute(
            "SELECT unit FROM metric_def WHERE metric_id = ?", [metric_id]
        ).fetchone()
        previous = _previous_totals(con, metric_id, scope_ids, view)
        label = (
            labels.get(metric_id)
            or _FALLBACK_METRIC_LABELS.get(metric_id)
            or metric_id.replace("_", " ")
        )
        for (scope, _), pts in _metric_series(con, metric_id, scope_ids, view).items():
            total = sum(p["value"] or 0.0 for p in pts)
            out.append(
                {
                    "card_id": f"metric:{metric_id}:{scope}",
                    "kind": "metric",
                    "layer": view.layer,
                    "title": f"{by_id[scope]['name']} · {label}",
                    "metric": metric_id,
                    "unit": unit[0] if unit else "",
                    "value": round(total, 2),
                    "previous": previous.get(scope),
                    "series": pts,
                    "gap": any(p["gap"] for p in pts),
                    "places": [{**by_id[scope], "role": "subject"}],
                    "topic": view.topic,
                }
            )
    # The layer's headline metric first (company rounds before funds), then the largest values.
    out.sort(key=lambda c: (order.index(c["metric"]), -float(c["value"])))
    return out[:MAX_METRIC_CARDS]


def _corridor_cards(
    con: duckdb.DuckDBPyConnection, view: View, by_id: dict[str, Any], target: str | None = None
) -> list[dict[str, Any]]:
    ldef = layer_def(con, view.layer)
    metric_id = ldef["corridor_metric"] if ldef else None
    if not metric_id:
        return []
    labels = metric_labels(con)
    label = labels.get(metric_id) or metric_id.replace("_", " ")
    unit_row = con.execute(
        "SELECT unit FROM metric_def WHERE metric_id = ?", [metric_id]
    ).fetchone()
    unit = unit_row[0] if unit_row else ""
    out = []
    corridor_ids = [target] if target else _corridor_ids(con, metric_id)
    series = _metric_series(con, metric_id, corridor_ids, view, counting="whole")
    previous = _previous_totals(con, metric_id, corridor_ids, view, counting="whole")
    merged: dict[str, dict[str, Any]] = {}
    flows: dict[str, dict[tuple[str, str], float]] = defaultdict(dict)
    for (scope, direction), pts in series.items():
        a, b = corridor_places(scope)
        if a not in by_id or b not in by_id:
            continue
        if not target and (
            not view.crosses(by_id[a], by_id[b])
            or {by_id[a]["level"], by_id[b]["level"]} - set(view.place_levels)
        ):
            continue
        card = merged.setdefault(
            scope,
            {
                "card_id": f"metric:{metric_id}:{scope}",
                "kind": "metric",
                "layer": view.layer,
                "title": f"{by_id[a]['name']} ↔ {by_id[b]['name']} · {label}",
                "metric": metric_id,
                "unit": unit,
                "corridor_id": scope,
                "value": 0.0,
                "previous": previous.get(scope),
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
               (SELECT list(ep.place_id || '|' || ep.role ORDER BY ep.place_id, ep.role)
                FROM event_place ep WHERE ep.event_id = e.event_id) AS places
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
               list(r.object || '|' || coalesce(r.attrs->>'role', 'subject') ORDER BY r.object) AS places
        FROM entity i JOIN relation r ON r.subject = i.entity_id AND r.predicate = 'concerns'
        WHERE i.kind = 'market'
        GROUP BY ALL
        HAVING len(list_intersect(list(r.object), ?::VARCHAR[])) > 0
        ORDER BY i.entity_id
        """,
        [scope],
    )
    _, spans = periods(view)
    out = []
    for c in contracts:
        rows = con.execute(
            "SELECT series_id, ts::DATE, value FROM series WHERE starts_with(series_id, ?)"
            " AND ts::DATE BETWEEN ? AND ? ORDER BY ts, series_id",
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
               c.status, c.visibility, c.producer, c.attrs, c.pack
        FROM card c
        WHERE EXISTS (SELECT 1 FROM card_place cp WHERE cp.card_id = c.card_id AND list_contains(?, cp.place_id))
          AND NOT EXISTS (SELECT 1 FROM card n WHERE n.supersedes = c.card_id)
          AND (c.layer IS NULL OR c.layer = ?)
          AND (c.window_end IS NULL OR c.window_end >= ?)
          AND (c.window_start IS NULL OR c.window_start <= ?)
        ORDER BY c.as_of DESC, c.card_id DESC
        LIMIT ?
        """,
        [scope, view.layer, view.start, view.end, MAX_CARDS],
    )
    return [hydrate(con, row, by_id) for row in rows]


def unplaced_cards(
    con: duckdb.DuckDBPyConnection, view: View, q: str = "", limit: int = MAX_CARDS
) -> dict[str, Any]:
    """Cards on the layer and window that carry no place, matched against `q` in title,
    question, and summary. They never reach the map, so this list is how they are found."""
    where = """
        FROM card c
        WHERE NOT EXISTS (SELECT 1 FROM card_place cp WHERE cp.card_id = c.card_id)
          AND NOT EXISTS (SELECT 1 FROM card n WHERE n.supersedes = c.card_id)
          AND (c.layer IS NULL OR c.layer = ?)
          AND (c.window_end IS NULL OR c.window_end >= ?)
          AND (c.window_start IS NULL OR c.window_start <= ?)
          AND (? = '' OR concat_ws(' ', c.title, c.question, c.attrs) ILIKE '%' || ? || '%')
    """
    params = [view.layer, view.start, view.end, q, q]
    row = con.execute(f"SELECT count(*) {where}", params).fetchone()
    rows = _rows(
        con,
        f"""
        SELECT c.card_id, c.kind, c.layer, c.title, c.question, c.question_key, c.pointer, c.body_path,
               c.window_start, c.window_end, c.as_of::VARCHAR AS as_of, c.session_id, c.supersedes,
               c.status, c.visibility, c.producer, c.attrs, c.pack
        {where} ORDER BY c.as_of DESC, c.card_id LIMIT ?
        """,
        [*params, limit],
    )
    return {"count": int(row[0]) if row else 0, "cards": [hydrate(con, r) for r in rows]}


def hydrate(
    con: duckdb.DuckDBPyConnection, row: dict[str, Any], by_id: dict[str, Any] | None = None
) -> dict[str, Any]:
    by_id = by_id or {p["place_id"]: p for p in places(con)}
    cid = row["card_id"]
    row["attrs"] = json.loads(row["attrs"]) if row.get("attrs") else {}
    row["places"] = [
        {**by_id[p], "role": role}
        for p, role in con.execute(
            "SELECT place_id, role FROM card_place WHERE card_id = ? ORDER BY place_id, role",
            [cid],
        ).fetchall()
        if p in by_id
    ]
    row["topics"] = [
        r[0]
        for r in con.execute(
            "SELECT topic_id FROM card_topic WHERE card_id = ? ORDER BY topic_id", [cid]
        ).fetchall()
    ]
    row["entities"] = _rows(
        con,
        "SELECT ce.entity_id, ce.role, e.name FROM card_entity ce LEFT JOIN entity e USING (entity_id)"
        " WHERE ce.card_id = ? ORDER BY ce.entity_id, ce.role",
        [cid],
    )
    row["evidence"] = _rows(
        con,
        'SELECT ev.evidence_id, ev.source_ref, ev.quote, ev.claim, ev.verified, ev.start, ev."end"'
        " FROM card_evidence ce JOIN evidence ev USING (evidence_id)"
        " WHERE ce.card_id = ? ORDER BY ev.evidence_id",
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


# ---------- drill-down: profile and events behind a number ----------

# Entity groups a place profile ranks, per layer: (label, entity type, event roles).
PROFILE_GROUPS: dict[str, list[tuple[str, str, tuple[str, ...]]]] = {
    "research": [
        ("Institutions", "org", ("affiliation", "recipient")),
        ("People", "person", ("author",)),
    ],
    "capital": [("Issuers", "org", ("issuer",)), ("People", "person", ("executive", "director"))],
    "talent": [("People who moved", "person", ("subject",))],
    "policy": [("Issuers", "org", ("issuer",)), ("Listed entities", "org", ("subject",))],
    "opinion": [],
}
DEFAULT_PROFILE_GROUPS: list[tuple[str, str, tuple[str, ...] | None]] = [
    ("Organizations", "org", None),
    ("People", "person", None),
]
PROFILE_ROWS = 8


@dataclass(frozen=True)
class Scope:
    """What a drill-down is about: a place or a corridor, optionally one metric and one entity."""

    place: str | None = None
    corridor: str | None = None
    metric: str | None = None
    entity: str | None = None

    def __post_init__(self) -> None:
        if (self.place is None) == (self.corridor is None):
            raise ValueError("give exactly one of place or corridor")


def _scoped_sql(
    con: duckdb.DuckDBPyConnection, view: View, scope: Scope, start: date, end: date
) -> tuple[str, list[Any]]:
    """A `WITH` clause ending in `scoped(event_id, weight)`: current, non-inferred events of the
    layer (or of the metric's types and derivations) in the topic and dates, on the scope.

    A place counts events the way its place metrics do (subject, issuer, destination) on the
    layers that have place metrics, and through any role elsewhere; `weight` is the place's
    fractional share. A corridor counts events running between its two ends, weight 1.
    """
    params: list[Any] = []
    if scope.place:
        ldef = layer_def(con, view.layer)
        has_place_metrics = bool(ldef and ldef.get("place_metrics"))
        roles = PLACE_ROLES if has_place_metrics or scope.metric else None
        hits = (
            "SELECT event_id, max(weight) AS weight FROM event_scope WHERE scope_id = ?"
            + (" AND list_contains(?, role)" if roles else "")
            + " GROUP BY event_id"
        )
        params += [scope.place, *([list(roles)] if roles else [])]
    else:
        a, b = corridor_places(scope.corridor or "")
        hits = """
            SELECT o.event_id, 1.0::DOUBLE AS weight FROM event_scope o
            JOIN event_scope d ON d.event_id = o.event_id
            WHERE ((o.role = 'origin' AND d.role = 'destination') OR (o.role = 'issuer' AND d.role = 'target'))
              AND ((o.scope_id = ? AND d.scope_id = ?) OR (o.scope_id = ? AND d.scope_id = ?))
            GROUP BY o.event_id
        """
        params += [a, b, b, a]
    kind = (
        "list_contains(d.event_types, e.event_type) AND list_contains(d.derivations, e.derivation)"
        if scope.metric
        else "t.layer = ?"
    )
    sql = f"""
        WITH RECURSIVE {rollup_cte()}, {TOPIC_CLOSURE},
        hits AS ({hits}),
        scoped AS (
            SELECT h.event_id, h.weight FROM hits h
            JOIN event e ON e.event_id = h.event_id
            JOIN event_type t ON t.event_type = e.event_type
            {"JOIN metric_def d ON d.metric_id = ?" if scope.metric else ""}
            WHERE e.derivation <> 'inferred' AND e.superseded_by IS NULL
              AND e.occurred_at BETWEEN ? AND ? AND {kind}
              AND EXISTS (SELECT 1 FROM event_topics et WHERE et.event_id = e.event_id AND et.topic_id = ?)
              AND (? IS NULL OR EXISTS (SELECT 1 FROM event_entity ee
                                        WHERE ee.event_id = e.event_id AND ee.entity_id = ?))
        )
    """
    params += [*([scope.metric] if scope.metric else []), start, end]
    params += [] if scope.metric else [view.layer]
    params += [view.topic, scope.entity, scope.entity]
    return sql, params


def events(
    con: duckdb.DuckDBPyConnection,
    view: View,
    scope: Scope,
    start: date | None = None,
    end: date | None = None,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """The events behind a number, newest first, paged. `start`/`end` narrow the window to one
    period. `weight` is the scope's share of the event, so weights sum to the metric's value."""
    with_sql, params = _scoped_sql(con, view, scope, start or view.start, end or view.end)
    total = con.execute(
        f"{with_sql} SELECT count(*), sum(s.weight), sum(s.weight * e.value_usd) FROM scoped s"
        " JOIN event e USING (event_id)",
        params,
    ).fetchone()
    rows = _rows(
        con,
        f"""{with_sql}
        SELECT e.event_id, e.event_type, coalesce(e.title, e.event_type) AS title,
               e.occurred_at::VARCHAR AS date, e.time_precision, e.value, e.currency,
               e.value_usd, e.source, e.source_url, round(s.weight, 3) AS weight
        FROM scoped s JOIN event e USING (event_id)
        ORDER BY e.occurred_at DESC, e.event_id LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    )
    for row in rows:
        if not str(row["source_url"] or "").startswith(("http://", "https://")):
            row["source_url"] = None
    return {
        "total": int(total[0]) if total else 0,
        "weight": round(total[1] or 0.0, 2) if total else 0.0,
        "usd": round(total[2], 2) if total and total[2] is not None else None,
        "events": rows,
    }


def profile(con: duckdb.DuckDBPyConnection, view: View, place_id: str) -> dict[str, Any]:
    """Who and what is behind a place on the layer: its top entities per group and its top
    topics, each against the previous window of equal length. Computed from the store only."""
    prev = previous_view(view)
    with_sql, params = _scoped_sql(con, view, Scope(place=place_id), prev.start, view.end)
    usd = view.layer == "capital"
    groups = []
    custom_layer = view.layer not in PROFILE_GROUPS
    spec_groups: list[tuple[str, str, tuple[str, ...] | None]] = (
        list(PROFILE_GROUPS[view.layer]) if not custom_layer else DEFAULT_PROFILE_GROUPS
    )
    for label, entity_type, roles in spec_groups:
        # An event's share is split evenly among its entities of the group (fractional works).
        role_clause = "AND list_contains(?, ee.role)" if roles is not None else ""
        role_params: list[Any] = [list(roles)] if roles is not None else []
        rows = _rows(
            con,
            f"""{with_sql},
            members AS (
                SELECT ee.event_id, ee.entity_id FROM event_entity ee
                JOIN entity x ON x.entity_id = ee.entity_id
                WHERE x.entity_type = ? {role_clause}
                GROUP BY ALL
            ),
            shares AS (
                SELECT m.event_id, m.entity_id, e.value_usd, e.occurred_at >= ? AS cur,
                       s.weight / count(*) OVER (PARTITION BY m.event_id) AS share
                FROM members m JOIN scoped s USING (event_id) JOIN event e USING (event_id)
            )
            SELECT sh.entity_id, x.name,
                   sum(sh.share) FILTER (WHERE sh.cur) AS score,
                   sum(sh.share) FILTER (WHERE NOT sh.cur) AS previous,
                   sum(sh.share * sh.value_usd) FILTER (WHERE sh.cur) AS usd,
                   count(*) FILTER (WHERE sh.cur) AS events
            FROM shares sh JOIN entity x ON x.entity_id = sh.entity_id
            GROUP BY ALL HAVING bool_or(sh.cur)
            ORDER BY {"usd DESC NULLS LAST" if usd else "score DESC"}, sh.entity_id
            LIMIT ?
            """,
            [*params, entity_type, *role_params, view.start, PROFILE_ROWS],
        )
        if custom_layer and not rows:
            continue
        groups.append({"label": label, "rows": [_rounded(r) for r in rows]})
    topics = _rows(
        con,
        f"""{with_sql},
        weights AS (
            SELECT s.event_id, s.weight, e.occurred_at >= ? AS cur FROM scoped s JOIN event e USING (event_id)
        )
        SELECT et.topic_id, tp.label,
               sum(w.weight * et.weight) FILTER (WHERE w.cur) AS score,
               sum(w.weight * et.weight) FILTER (WHERE NOT w.cur) AS previous,
               (SELECT sum(weight) FROM weights WHERE cur) AS total,
               (SELECT sum(weight) FROM weights WHERE NOT cur) AS previous_total
        FROM weights w JOIN event_topic et USING (event_id) JOIN topic tp ON tp.topic_id = et.topic_id
        GROUP BY ALL HAVING sum(w.weight) FILTER (WHERE w.cur) > 0
        ORDER BY score DESC, et.topic_id LIMIT ?
        """,
        [*params, view.start, PROFILE_ROWS],
    )
    for t in topics:
        t["share"] = round(t["score"] / t["total"], 3) if t["total"] else None
        t["previous_share"] = (
            round((t["previous"] or 0.0) / t["previous_total"], 3) if t["previous_total"] else None
        )
    return {
        "place_id": place_id,
        "layer": view.layer,
        "window": [str(view.start), str(view.end)],
        "previous_window": [str(prev.start), str(prev.end)],
        "previous_missing": _uncovered_sources(con, with_sql, params, prev),
        "not_ingested": _uncovered_sources(con, with_sql, params, view),
        "groups": groups,
        "topics": [_rounded(t) for t in topics],
    }


def _uncovered_sources(
    con: duckdb.DuckDBPyConnection, with_sql: str, params: list[Any], window: View
) -> list[str]:
    """Scoped event sources with incomplete ingest coverage during the given window."""
    sources = [
        r[0]
        for r in con.execute(
            f"{with_sql} SELECT DISTINCT e.source FROM scoped s JOIN event e USING (event_id)"
            " ORDER BY 1",
            params,
        ).fetchall()
    ]
    missing = []
    for source in sources:
        gap = con.execute(
            "SELECT count(*) FROM source_gap WHERE source = ? AND period_start <= ? AND period_end >= ?",
            [source, window.end, window.start],
        ).fetchone()
        windows = con.execute(
            "SELECT period_start, period_end FROM ingest_window WHERE source = ?"
            " AND period_start <= ? AND period_end >= ? ORDER BY period_start",
            [source, window.end, window.start],
        ).fetchall()
        reached = window.start
        for start, end in windows:
            if start > reached:
                break
            reached = max(reached, end + timedelta(days=1))
        if (gap and gap[0]) or reached <= window.end:
            missing.append(source)
    return missing


def _rounded(row: dict[str, Any]) -> dict[str, Any]:
    return {k: round(v, 3) if isinstance(v, float) else v for k, v in row.items()}


def sessions(con: duckdb.DuckDBPyConnection, q: str = "", limit: int = 200) -> dict[str, Any]:
    """Every current dig card, newest first, matched against `q`: the way back to an earlier
    conversation wherever its places are."""
    rows = _rows(
        con,
        """
        SELECT c.card_id, c.kind, c.layer, c.title, c.question, c.question_key, c.pointer, c.body_path,
               c.window_start, c.window_end, c.as_of::VARCHAR AS as_of, c.session_id, c.supersedes,
               c.status, c.visibility, c.producer, c.attrs, c.pack
        FROM card c
        WHERE c.kind = 'dig' AND NOT EXISTS (SELECT 1 FROM card n WHERE n.supersedes = c.card_id)
          AND (? = '' OR concat_ws(' ', c.title, c.question, c.attrs) ILIKE '%' || ? || '%')
        ORDER BY c.as_of DESC, c.card_id LIMIT ?
        """,
        [q, q, limit],
    )
    by_id = {p["place_id"]: p for p in places(con)}
    return {"cards": [hydrate(con, r, by_id) for r in rows]}


def related_places(con: duckdb.DuckDBPyConnection, ids: list[str]) -> set[str]:
    """Union of ancestors and descendants, without expanding into siblings."""
    today = date.today()
    down = con.execute(
        """
        WITH RECURSIVE down(id) AS (
            SELECT unnest(?::VARCHAR[]) UNION
            SELECT pr.child FROM down JOIN place_relation pr ON pr.parent = down.id
            WHERE ? BETWEEN pr.valid_from AND pr.valid_to AND pr.relation <> 'treated_as'
        ) SELECT id FROM down""",
        [ids, today],
    ).fetchall()
    return ancestors(con, ids, today) | {r[0] for r in down}


def require_places(con: duckdb.DuckDBPyConnection, ids: list[str]) -> dict[str, Any]:
    rows = _rows(
        con,
        """SELECT entity_id AS place_id, kind AS level, name, lat, lon FROM entity
                        WHERE entity_type = 'place' AND list_contains(?, entity_id)""",
        [ids],
    )
    found = {r["place_id"]: r for r in rows}
    if missing := set(ids) - found.keys():
        raise ValueError(f"unknown place IDs: {sorted(missing)}")
    return found


def _resolve_archive(
    workspace: Path, directory: str, relative: str | None, *, pack_name: str | None = None
) -> Path | None:
    if not relative:
        return None
    roots: list[Path] = []
    if pack_name:
        packs_root = store.packs_dir(workspace).resolve()
        pack_dir = (packs_root / pack_name).resolve()
        if pack_dir.is_relative_to(packs_root):
            roots.append(pack_dir)
    roots.append(workspace.resolve())
    for base in roots:
        allowed = (base / directory).resolve()
        path = (base / relative).resolve()
        if path.is_relative_to(allowed) and path.is_file():
            return path
    return None


def archive_text(
    workspace: Path, directory: str, relative: str | None, *, pack_name: str | None = None
) -> str | None:
    path = _resolve_archive(workspace, directory, relative, pack_name=pack_name)
    return path.read_text(encoding="utf-8") if path is not None else None


def card_body(workspace: Path, card: dict[str, Any]) -> str | None:
    pack_name = card.get("pack")
    if card["kind"] == "view":
        return archive_text(
            workspace, "views", card["attrs"].get("markdown_file"), pack_name=pack_name
        )
    path: Path | None = None
    if card["kind"] == "note":
        raw_path = card.get("body_path") or card.get("pointer")
        if raw_path and Path(raw_path).is_absolute():
            resolved = Path(raw_path).resolve()
            overlays = store.load_config(workspace).vault_overlays
            if any(resolved.is_relative_to(o.resolve()) for o in overlays) and resolved.is_file():
                path = resolved
        else:
            path = _resolve_archive(workspace, "cards", raw_path, pack_name=pack_name)
    else:
        relative = card.get("body_path") or f"cards/{card['card_id']}.md"
        path = _resolve_archive(workspace, "cards", relative, pack_name=pack_name)
    if path is None:
        return None
    text = path.read_text(encoding="utf-8")
    if text.startswith(("---\n", "---\r\n")):
        from region_atlas import pack

        _, body = pack.parse_card_file(path)
        return body
    return text


def evidence_counts(card: dict[str, Any]) -> dict[str, int]:
    items = card["evidence"]
    return {"verified": sum(bool(e["verified"]) for e in items), "total": len(items)}


def active_card_rows(
    con: duckdb.DuckDBPyConnection,
    *,
    footprints: list[set[str]],
    kinds: list[str],
    layer: str | None,
    topic: str | None,
    public_only: bool,
    attrs_topics: bool = False,
) -> list[dict[str, Any]]:
    conditions = ["NOT EXISTS (SELECT 1 FROM card n WHERE n.supersedes = c.card_id)"]
    params: list[Any] = []
    for footprint in footprints:
        conditions.append("""EXISTS (SELECT 1 FROM card_place cp WHERE cp.card_id = c.card_id
                                  AND list_contains(?, cp.place_id))""")
        params.append(sorted(footprint))
    if kinds:
        conditions.append("list_contains(?, c.kind)")
        params.append(kinds)
    if layer:
        conditions.append("c.layer = ?")
        params.append(layer)
    if public_only:
        conditions.append("c.visibility = 'public'")
    prefix = ""
    if topic and topic != ALL_TOPICS:
        prefix = f"WITH RECURSIVE {TOPIC_CLOSURE}"
        match = "EXISTS (SELECT 1 FROM card_topic ct WHERE ct.card_id = c.card_id AND ct.topic_id = t.topic_id)"
        if attrs_topics:
            match += """ OR t.topic_id IN (c.attrs->>'topic', c.attrs->>'$.trigger.topic')
                         OR json_contains(c.attrs->'topics', to_json(t.topic_id))"""
        conditions.append(f"EXISTS (SELECT 1 FROM topic_up t WHERE t.ancestor = ? AND ({match}))")
        params.append(topic)
    return _rows(
        con,
        f"""{prefix} SELECT c.* REPLACE (as_of::VARCHAR AS as_of) FROM card c
        WHERE {" AND ".join(conditions)}
        ORDER BY c.kind IN ('view', 'dig', 'note') DESC, c.as_of DESC, c.card_id DESC""",
        params,
    )


def brief(
    con: duckdb.DuckDBPyConnection,
    workspace: Path,
    scope_spec: str,
    *,
    topic: str = ALL_TOPICS,
    days: int | None = None,
    public_only: bool = False,
) -> dict[str, Any]:
    if days is not None and days < 1:
        raise ValueError("days must be at least 1")
    if "~" in scope_spec or scope_spec.startswith("corridor:"):
        a, b = corridor_places("corridor:" + scope_spec.removeprefix("corridor:"))
        scope = corridor_id(a, b)
        ids = [a, b]
    else:
        scope = scope_spec
        ids = [scope]
    targets = require_places(con, ids)
    corridor = len(ids) == 2
    zoom = 5.0 if any(p["level"] in ("hub", "subnational") for p in targets.values()) else 1.5
    footprints = (
        [ancestors(con, [p], date.today()) for p in ids] if corridor else [related_places(con, ids)]
    )
    touching = sorted(set.union(*footprints))
    by_id = {p["place_id"]: p for p in places(con)} | targets
    windows = layer_windows(con)
    layers: dict[str, Any] = {}
    result: dict[str, Any] = {
        "scope": scope,
        "topic": topic,
        "layers": layers,
        "syntheses": [],
        "instruments": [],
        "markets": [],
    }
    for layer in layer_names(con):
        end = date.fromisoformat(windows[layer]["end"])
        start = (
            end - timedelta(days=days)
            if days is not None
            else date.fromisoformat(windows[layer]["start"])
        )
        view = View(layer, start, end, topic, zoom)
        metrics = (
            _corridor_cards(con, view, targets, scope)
            if corridor
            else _metric_cards(con, view, ids, targets)
        )
        compact = []
        for metric in metrics:
            item = {k: metric[k] for k in ("metric", "title", "value", "previous", "gap")}
            if corridor:
                unit = con.execute(
                    "SELECT unit FROM metric_def WHERE metric_id = ?", [metric["metric"]]
                ).fetchone()
                item.update(unit=unit[0] if unit else "", directions=metric["directions"])
            else:
                item["unit"] = metric["unit"]
            compact.append(item)
        entry: dict[str, Any] = {
            "window": {"start": str(start), "end": str(end)},
            "metrics": compact,
        }
        layers[layer] = entry
        if not corridor and scope != "place:m49:001":
            detail = profile(con, view, scope)
            entry["profile"] = {
                "groups": [{**g, "rows": g["rows"][:5]} for g in detail["groups"]],
                "topics": detail["topics"][:5],
                "not_ingested": detail["not_ingested"],
            }
        if layer == "policy":
            result["instruments"] = instrument_cards(con, view, touching, by_id)[:5]
        if layer == "opinion":
            result["markets"] = market_cards(con, view, touching, by_id)[:5]
    for row in active_card_rows(
        con,
        footprints=footprints,
        kinds=["dig", "view", "note"],
        layer=None,
        topic=topic,
        public_only=public_only,
        attrs_topics=True,
    ):
        card = hydrate(con, row, by_id)
        body = card_body(workspace, card)
        card.update(
            summary=card["attrs"].get("summary"),
            body=body[:4000] if body else body,
            evidence_counts=evidence_counts(card),
        )
        result["syntheses"].append(card)
    return result
