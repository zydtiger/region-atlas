"""Metric build over place|corridor x topic x period, with fractional and whole counting.

The build is a full rebuild: metrics are a pure function of the event table and registries.
Topics roll up the tree, so `topic:ai` includes `topic:ai.language`; `topic:*` is every event.
`place:m49:001` (World) counts every event once, including events with no place.
"""

from __future__ import annotations

import duckdb

from region_atlas.store import rollup_cte

GRAINS = ("week", "month", "quarter")
WORLD = "place:m49:001"
ALL_TOPICS = "topic:*"
PLACE_ROLES = ("subject", "issuer", "destination")

TOPIC_CLOSURE = (
    """
topic_up(topic_id, ancestor) AS (
    SELECT topic_id, topic_id FROM topic
    UNION
    SELECT u.topic_id, t.parent FROM topic_up u JOIN topic t ON t.topic_id = u.ancestor
    WHERE t.parent IS NOT NULL
),
event_topics AS (
    SELECT DISTINCT et.event_id, u.ancestor AS topic_id
    FROM event_topic et JOIN topic_up u ON u.topic_id = et.topic_id
    UNION
    SELECT event_id, '"""
    + ALL_TOPICS
    + """' FROM event
)
"""
)


def build(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    con.execute("BEGIN")
    try:
        con.execute("DELETE FROM metric")
        for grain in GRAINS:
            _build_places(con, grain)
            _build_corridors(con, grain)
        _mark_coverage(con)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    rows = con.execute(
        "SELECT metric_id, count(*) FROM metric GROUP BY metric_id ORDER BY metric_id"
    ).fetchall()
    return {metric: int(n) for metric, n in rows}


# The magnitude a sum metric adds up: USD amounts, or native amounts in the metric's currency.
AMOUNT = "CASE WHEN m.aggregate = 'sum_value' THEN e.value ELSE e.value_usd END"
# Events a metric admits: every event for counts; for sums, only events carrying the amount
# (and, for `sum_value`, only in the metric's currency, so units and currencies never mix).
ADMITS = """(m.aggregate = 'count'
            OR (m.aggregate = 'sum_value_usd' AND e.value_usd IS NOT NULL)
            OR (m.aggregate = 'sum_value' AND e.value IS NOT NULL AND e.currency = m.currency))"""


def _value() -> str:
    # fractional: weight-scaled; whole: each event once per scope
    return f"""
        CASE WHEN m.aggregate = 'count' THEN
                CASE WHEN c.counting = 'fractional' THEN sum(s.weight) ELSE count(DISTINCT s.event_id) END
             ELSE
                CASE WHEN c.counting = 'fractional' THEN sum(s.weight * {AMOUNT})
                     ELSE sum({AMOUNT}) END
        END
    """


def _build_places(con: duckdb.DuckDBPyConnection, grain: str) -> None:
    roles = ", ".join(f"'{r}'" for r in PLACE_ROLES)
    con.execute(
        f"""
        INSERT INTO metric (scope_id, topic_id, period_start, grain, metric_id, counting, value)
        WITH RECURSIVE {rollup_cte()}, {TOPIC_CLOSURE},
        scoped AS (
            -- one row per (event, scope); a scope reached through two roles counts once
            SELECT event_id, scope_id, max(weight) AS weight FROM event_scope
            WHERE role IN ({roles}) GROUP BY event_id, scope_id
            UNION ALL
            SELECT event_id, '{WORLD}', 1.0 FROM event
        ),
        counting(counting) AS (VALUES ('fractional'), ('whole'))
        SELECT s.scope_id, t.topic_id, date_trunc('{grain}', e.occurred_at)::DATE, '{grain}',
               m.metric_id, c.counting, {_value()}
        FROM scoped s
        JOIN event e ON e.event_id = s.event_id
        JOIN event_topics t ON t.event_id = s.event_id
        JOIN metric_def m ON m.scope_kind = 'place'
            AND list_contains(m.event_types, e.event_type)
            AND list_contains(m.derivations, e.derivation)
        CROSS JOIN counting c
        WHERE e.superseded_by IS NULL
          AND {ADMITS}
        GROUP BY s.scope_id, t.topic_id, date_trunc('{grain}', e.occurred_at), m.metric_id, m.aggregate, c.counting
        """
    )


def _build_corridors(con: duckdb.DuckDBPyConnection, grain: str) -> None:
    """Corridor rows pair each origin scope with each destination scope of the same level."""
    con.execute(
        f"""
        INSERT INTO metric (scope_id, topic_id, period_start, grain, metric_id, counting,
                            direction, value)
        WITH RECURSIVE {rollup_cte()}, {TOPIC_CLOSURE},
        ends AS (
            SELECT s.event_id, s.scope_id, s.role, s.weight, p.kind AS level
            FROM event_scope s JOIN entity p ON p.entity_id = s.scope_id
            WHERE s.role IN ('origin', 'destination', 'issuer', 'target')
        ),
        pairs AS (
            SELECT o.event_id, o.scope_id AS src, d.scope_id AS dst, o.weight * d.weight AS weight
            FROM ends o JOIN ends d
              ON o.event_id = d.event_id AND o.level = d.level AND o.scope_id <> d.scope_id
             AND ((o.role = 'origin' AND d.role = 'destination')
               OR (o.role = 'issuer' AND d.role = 'target'))
        ),
        scoped AS (
            SELECT event_id,
                   'corridor:' || least(src, dst) || '~' || greatest(src, dst) AS scope_id,
                   src || '>' || dst AS direction,
                   sum(weight) AS weight
            FROM pairs GROUP BY ALL
        ),
        counting(counting) AS (VALUES ('fractional'), ('whole'))
        SELECT s.scope_id, t.topic_id, date_trunc('{grain}', e.occurred_at)::DATE, '{grain}',
               m.metric_id, c.counting, s.direction, {_value()}
        FROM scoped s
        JOIN event e ON e.event_id = s.event_id
        JOIN event_topics t ON t.event_id = s.event_id
        JOIN metric_def m ON m.scope_kind = 'corridor'
            AND list_contains(m.event_types, e.event_type)
            AND list_contains(m.derivations, e.derivation)
        CROSS JOIN counting c
        WHERE e.superseded_by IS NULL
          AND {ADMITS}
        GROUP BY s.scope_id, t.topic_id, date_trunc('{grain}', e.occurred_at), m.metric_id, m.aggregate, c.counting,
                 s.direction
        """
    )


def _mark_coverage(con: duckdb.DuckDBPyConnection) -> None:
    """Mark a row as a gap when a source of its metric reported a gap in the period.

    Place rows take gaps only from `place_sources`, the sources that attribute places (a source
    without geography, such as research-digest, cannot leave a hub short). World and corridor
    rows take gaps from every source of the metric.
    """
    con.execute(
        f"""
        UPDATE metric SET coverage = 'gap'
        FROM metric_def d
        WHERE d.metric_id = metric.metric_id
          AND EXISTS (
            SELECT 1 FROM source_gap g
            WHERE list_contains(
                    CASE WHEN d.scope_kind = 'corridor' OR metric.scope_id = '{WORLD}'
                         THEN d.sources ELSE d.place_sources END, g.source)
              AND g.period_start < metric.period_start + CASE metric.grain
                    WHEN 'week' THEN INTERVAL 7 DAY
                    WHEN 'month' THEN INTERVAL 1 MONTH
                    ELSE INTERVAL 3 MONTH END
              AND g.period_end >= metric.period_start
          )
        """
    )


def query(
    con: duckdb.DuckDBPyConnection,
    *,
    metric_id: str,
    grain: str = "week",
    counting: str = "fractional",
    scopes: list[str] | None = None,
    topics: list[str] | None = None,
    start: str | None = None,
    end: str | None = None,
) -> list[dict[str, object]]:
    sql = """
        SELECT m.scope_id, coalesce(e.name, m.scope_id) AS scope_name, m.topic_id, m.period_start,
               m.direction, m.value, m.coverage
        FROM metric m LEFT JOIN entity e ON e.entity_id = m.scope_id
        WHERE m.metric_id = ? AND m.grain = ? AND m.counting = ?
    """
    params: list[object] = [metric_id, grain, counting]
    if scopes:
        sql += " AND list_contains(?, m.scope_id)"
        params.append(scopes)
    if topics:
        sql += " AND list_contains(?, m.topic_id)"
        params.append(topics)
    if start:
        sql += " AND m.period_start >= ?"
        params.append(start)
    if end:
        sql += " AND m.period_start <= ?"
        params.append(end)
    sql += " ORDER BY m.scope_id, m.topic_id, m.period_start, m.direction"
    cursor = con.execute(sql, params)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
