"""Workspace layout, DuckDB store, registries, place roll-up, and entity redirects."""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

import duckdb

from region_atlas.ids import split_id

APP_NAME = "region-atlas"
WORKSPACE_DIRS = ("evidence/sha256", "sessions", "cards", "views")
ROLLUP_RELATIONS = ("admin_parent", "member_of")


class WorkspaceError(Exception):
    pass


def _xdg_dir(var: str, fallback: str, environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    raw = env.get(var, "")
    # The XDG specification requires ignoring relative values.
    if raw and Path(raw).is_absolute():
        return Path(raw) / APP_NAME
    return Path.home() / fallback / APP_NAME


def data_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Data directory under an absolute XDG_DATA_HOME, else ~/.local/share/region-atlas."""
    return _xdg_dir("XDG_DATA_HOME", ".local/share", environ)


def config_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Config directory under an absolute XDG_CONFIG_HOME, else ~/.config/region-atlas."""
    return _xdg_dir("XDG_CONFIG_HOME", ".config", environ)


def store_path(workspace: Path) -> Path:
    return workspace / "store.duckdb"


def default_env_path(environ: Mapping[str, str] | None = None) -> Path:
    return config_dir(environ) / "env"


def load_env(path: Path | None = None) -> None:
    """Read `KEY=VALUE` lines from `$XDG_CONFIG_HOME/region-atlas/env`; variables already set win."""
    env_file = default_env_path() if path is None else path
    if not env_file.exists():
        return
    for n, raw in enumerate(env_file.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        if not sep or not key.strip().isidentifier():
            raise WorkspaceError(f"{env_file}:{n}: expected KEY=VALUE")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def registry(name: str) -> dict[str, Any]:
    text = resources.files("region_atlas.registry").joinpath(f"{name}.toml").read_text()
    return tomllib.loads(text)


@contextmanager
def connect(workspace: Path, *, read_only: bool = False) -> Iterator[duckdb.DuckDBPyConnection]:
    path = store_path(workspace)
    if not path.exists():
        raise WorkspaceError(f"no store at {path}; run `region-atlas init`")
    con = duckdb.connect(str(path), read_only=read_only)
    try:
        yield con
    finally:
        con.close()


def init_workspace(workspace: Path) -> dict[str, int]:
    """Create or upgrade a workspace and reload the registries. Safe to rerun."""
    workspace.mkdir(parents=True, exist_ok=True)
    for sub in WORKSPACE_DIRS:
        (workspace / sub).mkdir(parents=True, exist_ok=True)
    schema = resources.files("region_atlas").joinpath("schema.sql").read_text()
    con = duckdb.connect(str(store_path(workspace)))
    try:
        con.execute(schema)
        load_registries(con)
        return {
            table: _count(con, table)
            for table in (
                "event_type",
                "metric_def",
                "topic",
                "topic_map",
                "entity",
                "place_relation",
            )
        }
    finally:
        con.close()


def _count(con: duckdb.DuckDBPyConnection, table: str) -> int:
    row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
    assert row is not None
    return int(row[0])


def load_registries(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("BEGIN")
    try:
        _load_event_types(con)
        _load_metrics(con)
        _load_topics(con)
        _load_places(con)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def _load_event_types(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("DELETE FROM event_type")
    for name, spec in registry("event_types")["event_types"].items():
        con.execute(
            "INSERT INTO event_type VALUES (?, ?, ?)", [name, spec["layer"], spec["description"]]
        )


def _load_metrics(con: duckdb.DuckDBPyConnection) -> None:
    types = {row[0] for row in con.execute("SELECT event_type FROM event_type").fetchall()}
    con.execute("DELETE FROM metric_def")
    for metric_id, spec in registry("metrics")["metrics"].items():
        unknown = set(spec["event_types"]) - types
        if unknown:
            raise WorkspaceError(f"metric {metric_id} names unknown event types {sorted(unknown)}")
        if "inferred" in spec["derivations"]:
            raise WorkspaceError(f"metric {metric_id} may not include inferred events")
        con.execute(
            "INSERT INTO metric_def (metric_id, event_types, unit, derivations, sources, aggregate,"
            " scope_kind, version, description, place_sources) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                metric_id,
                spec["event_types"],
                spec["unit"],
                spec["derivations"],
                spec["sources"],
                spec["aggregate"],
                spec["scope_kind"],
                spec["version"],
                spec["description"],
                spec.get("place_sources", spec["sources"]),
            ],
        )


def topic_parent(key: str) -> str | None:
    return key.rsplit(".", 1)[0] if "." in key else None


def _load_topics(con: duckdb.DuckDBPyConnection) -> None:
    data = registry("topics")
    topics: dict[str, Any] = data["topics"]
    con.execute("DELETE FROM topic")
    con.execute("DELETE FROM topic_map")
    for key, spec in topics.items():
        parent = topic_parent(key)
        if parent is not None and parent not in topics:
            raise WorkspaceError(f"topic {key} has no parent {parent}")
        con.execute(
            "INSERT INTO topic VALUES (?, ?, ?, ?)",
            [
                f"topic:{key}",
                f"topic:{parent}" if parent else None,
                spec["label"],
                spec.get("keywords", []),
            ],
        )
    for authority, mapping in data["map"].items():
        for native_id, key in mapping.items():
            if key not in topics:
                raise WorkspaceError(f"{authority} {native_id} maps to unknown topic {key}")
            con.execute(
                "INSERT INTO topic_map VALUES (?, ?, ?)", [authority, native_id, f"topic:{key}"]
            )


def _load_places(con: duckdb.DuckDBPyConnection) -> None:
    places: dict[str, Any] = registry("places")["places"]
    for place_id, spec in places.items():
        if split_id(place_id)[0] != "place":
            raise WorkspaceError(f"not a place ID: {place_id}")
        attrs = {"match": spec["match"]} if "match" in spec else {}
        upsert_entity(
            con,
            place_id,
            "place",
            spec["name"],
            kind=spec["level"],
            lat=spec.get("lat"),
            lon=spec.get("lon"),
            attrs=attrs,
        )
        for alias in spec.get("aliases", []):
            con.execute(
                "INSERT OR REPLACE INTO alias VALUES (?, ?, ?)",
                [alias["authority"], alias["native_id"], place_id],
            )
        con.execute("DELETE FROM place_relation WHERE child = ?", [place_id])
        for rel in spec.get("relations", []):
            if rel["parent"] not in places:
                raise WorkspaceError(f"{place_id} names unknown parent {rel['parent']}")
            if rel["relation"] == "treated_as" and not rel.get("regime"):
                raise WorkspaceError(f"{place_id} treated_as row needs a regime")
            con.execute(
                "INSERT INTO place_relation VALUES (?, ?, ?, ?, ?, ?)",
                [
                    place_id,
                    rel["parent"],
                    rel["relation"],
                    rel.get("regime", ""),
                    date.fromisoformat(rel.get("valid_from", "0001-01-01")),
                    date.fromisoformat(rel.get("valid_to", "9999-12-31")),
                ],
            )


def upsert_entity(
    con: duckdb.DuckDBPyConnection,
    entity_id: str,
    entity_type: str,
    name: str,
    *,
    kind: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    attrs: dict[str, Any] | None = None,
) -> None:
    """Insert an entity, or refresh its descriptive fields. Never touches `redirect_to`."""
    if split_id(entity_id)[0] != entity_type:
        raise ValueError(f"{entity_id} is not a {entity_type}")
    con.execute(
        """
        INSERT INTO entity (entity_id, entity_type, name, kind, lat, lon, attrs)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (entity_id) DO UPDATE SET
            name = excluded.name,
            kind = coalesce(excluded.kind, entity.kind),
            lat = coalesce(excluded.lat, entity.lat),
            lon = coalesce(excluded.lon, entity.lon),
            attrs = coalesce(excluded.attrs, entity.attrs)
        """,
        [entity_id, entity_type, name, kind, lat, lon, json.dumps(attrs) if attrs else None],
    )


def resolve(con: duckdb.DuckDBPyConnection, entity_id: str) -> str:
    """Follow merge redirects to the canonical ID."""
    seen: set[str] = set()
    current = entity_id
    while True:
        row = con.execute(
            "SELECT redirect_to FROM entity WHERE entity_id = ?", [current]
        ).fetchone()
        if row is None or row[0] is None:
            return current
        if current in seen:
            raise WorkspaceError(f"redirect cycle at {current}")
        seen.add(current)
        current = row[0]


def merge_entities(con: duckdb.DuckDBPyConnection, loser: str, winner: str) -> None:
    """Merge `loser` into `winner`: the loser keeps its row and gains a redirect."""
    loser, winner = resolve(con, loser), resolve(con, winner)
    if loser == winner:
        return
    types = con.execute(
        "SELECT entity_id, entity_type FROM entity WHERE entity_id IN (?, ?)", [loser, winner]
    ).fetchall()
    if len(types) != 2:
        raise WorkspaceError("both entities must exist to merge")
    if types[0][1] != types[1][1]:
        raise WorkspaceError("cannot merge entities of different types")
    con.execute("UPDATE entity SET redirect_to = ? WHERE entity_id = ?", [winner, loser])
    con.execute("UPDATE entity SET redirect_to = ? WHERE redirect_to = ?", [winner, loser])
    con.execute("UPDATE alias SET entity_id = ? WHERE entity_id = ?", [winner, loser])


def insert_rows(
    con: duckdb.DuckDBPyConnection, table: str, rows: list[dict[str, Any]], *, replace: bool = False
) -> int:
    """Bulk insert rows (dicts keyed by column) through a temporary NDJSON file.

    Existing keys are kept (`OR IGNORE`) unless `replace` is set. Returns the number of rows
    that are new to the table.
    """
    if not rows:
        return 0
    described = con.execute(f"DESCRIBE {table}").fetchall()
    types = {name: ("VARCHAR" if typ == "JSON" else typ) for name, typ, *_ in described}
    columns = sorted({key for row in rows for key in row})
    unknown = set(columns) - set(types)
    if unknown:
        raise ValueError(f"{table} has no columns {sorted(unknown)}")
    before = _count(con, table)
    with tempfile.NamedTemporaryFile("w", suffix=".ndjson", delete=False) as handle:
        for row in rows:
            handle.write(
                json.dumps(
                    {
                        k: (
                            json.dumps(v)
                            if types[k] == "VARCHAR" and isinstance(v, dict | list)
                            else v
                        )
                        for k, v in row.items()
                    },
                    default=str,
                )
            )
            handle.write("\n")
        path = handle.name
    try:
        spec = "{" + ", ".join(f"'{c}': '{types[c]}'" for c in columns) + "}"
        verb = "OR REPLACE" if replace else "OR IGNORE"
        quoted = ", ".join(f'"{c}"' for c in columns)
        con.execute(
            f"INSERT {verb} INTO {table} ({quoted}) "
            f"SELECT {quoted} FROM read_json(?, format = 'newline_delimited', columns = {spec})",
            [path],
        )
    finally:
        Path(path).unlink()
    return _count(con, table) - before


def lookup_alias(con: duckdb.DuckDBPyConnection, authority: str, native_id: str) -> str | None:
    row = con.execute(
        "SELECT entity_id FROM alias WHERE authority = ? AND native_id = ?", [authority, native_id]
    ).fetchone()
    return resolve(con, row[0]) if row else None


def rollup_cte(regime: str | None = None) -> str:
    """SQL for `event_scope(event_id, scope_id, role, weight)`.

    Each event place is expanded to every ancestor reachable through `place_relation` rows
    valid on the event's date. `treated_as` edges count only under the named regime. Weights
    from distinct leaves add up, so a paper split 0.5/0.5 across two hubs counts 1.0 for
    their shared country.
    """
    treated = (
        f"OR (pr.relation = 'treated_as' AND pr.regime = '{_sql_literal(regime)}')"
        if regime
        else ""
    )
    relations = ", ".join(f"'{r}'" for r in ROLLUP_RELATIONS)
    return f"""
    event_walk(event_id, leaf, place_id, role, weight, occurred_at, depth) AS (
        SELECT ep.event_id, ep.place_id, ep.place_id, ep.role, ep.weight, e.occurred_at, 0
        FROM event_place ep JOIN event e ON e.event_id = ep.event_id
        UNION
        SELECT w.event_id, w.leaf, pr.parent, w.role, w.weight, w.occurred_at, w.depth + 1
        FROM event_walk w
        JOIN place_relation pr ON pr.child = w.place_id
        WHERE w.occurred_at BETWEEN pr.valid_from AND pr.valid_to
          AND (pr.relation IN ({relations}) {treated})
          AND w.depth < 8
    ),
    event_scope AS (
        -- A place and its descendant can both be leaves (a rule naming China and Hong Kong);
        -- one event never weighs more than 1 for a scope.
        SELECT event_id, place_id AS scope_id, role, least(sum(weight), 1.0) AS weight
        FROM (SELECT DISTINCT event_id, leaf, place_id, role, weight FROM event_walk)
        GROUP BY event_id, place_id, role
    )
    """


def _sql_literal(value: str) -> str:
    if not value.replace("-", "").replace("_", "").isalnum():
        raise ValueError(f"invalid regime name: {value}")
    return value
