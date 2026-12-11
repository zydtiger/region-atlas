"""Workspace layout, config, DuckDB store, pack registries, place roll-up, and entity redirects.

Domain definitions live in `<packs_dir>/places.toml` and `<packs_dir>/<pack>/pack.toml`; the
bundled `region_atlas.registry` TOML files are the seed for both. Runtime state (`store.duckdb`,
`evidence/sha256/`, `sessions/`) lives in the workspace under `$XDG_DATA_HOME/region-atlas`.
"""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

import duckdb

from region_atlas.ids import split_id

APP_NAME = "region-atlas"
WORKSPACE_DIRS = ("evidence/sha256", "sessions")
ROLLUP_RELATIONS = ("admin_parent", "member_of")
DEFAULT_PACK = "ai-bio"
PACKS_ENV = "REGION_ATLAS_PACKS_DIR"
AGGREGATES = ("count", "sum_value_usd", "sum_value")
SCOPE_KINDS = ("place", "corridor")
# Bundled registry files that make up the seed pack's pack.toml, in order.
SEED_PACK_PARTS = ("layers", "event_types", "metrics", "topics")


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
    return tomllib.loads(registry_text(name))


def registry_text(name: str) -> str:
    return resources.files("region_atlas.registry").joinpath(f"{name}.toml").read_text()


def seed_pack_text(pack_id: str = DEFAULT_PACK) -> str:
    """The seed pack's pack.toml, assembled from the bundled registry files."""
    header = (
        "# Seed pack: AI, biotech, and medical research. Declares layers, event types, metrics,\n"
        "# topics, and topic maps; identifiers must be unique across mounted packs.\n\n"
        f'[pack]\nid = "{pack_id}"\nlabel = "AI and biomedicine"\n'
    )
    return "\n".join([header, *(registry_text(part) for part in SEED_PACK_PARTS)])


@dataclass(frozen=True)
class WorkspaceConfig:
    packs_dir: Path
    default_pack: str = DEFAULT_PACK
    vault_overlays: tuple[Path, ...] = ()


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    return config_dir(environ) / "config.toml"


def _expand(raw: str, base: Path) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else base / path


def load_config(
    workspace: Path | None = None, environ: Mapping[str, str] | None = None
) -> WorkspaceConfig:
    """Read `$XDG_CONFIG_HOME/region-atlas/config.toml` (`packs_dir`, `default_pack`,
    `vault_overlays`). `$REGION_ATLAS_PACKS_DIR` overrides `packs_dir`; without either, packs
    live in `<workspace>/packs` (the workspace defaults to the XDG data directory)."""
    env = os.environ if environ is None else environ
    path = config_path(environ)
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise WorkspaceError(f"{path}: {exc}") from exc
    base = path.parent
    packs: Path
    if env.get(PACKS_ENV):
        packs = _expand(env[PACKS_ENV], Path.cwd())
    elif data.get("packs_dir"):
        packs = _expand(str(data["packs_dir"]), base)
    else:
        packs = (workspace if workspace is not None else data_dir(environ)) / "packs"
    overlays = data.get("vault_overlays") or []
    if isinstance(overlays, str):
        overlays = [overlays]
    default_pack = str(data.get("default_pack") or DEFAULT_PACK)
    return WorkspaceConfig(
        packs_dir=packs,
        default_pack=default_pack,
        vault_overlays=tuple(_expand(str(p), base) for p in overlays),
    )


def packs_dir(workspace: Path | None = None, environ: Mapping[str, str] | None = None) -> Path:
    return load_config(workspace, environ).packs_dir


def pack_files(packs_root: Path) -> list[Path]:
    """Every mounted `<packs_root>/<pack>/pack.toml`, sorted by pack directory name."""
    if not packs_root.is_dir():
        return []
    return sorted(p for p in packs_root.glob("*/pack.toml") if p.is_file())


def materialize_seed(packs_root: Path) -> list[Path]:
    """Write `places.toml` and `ai-bio/pack.toml` from the bundled registries when absent.
    Returns the files written."""
    written = []
    packs_root.mkdir(parents=True, exist_ok=True)
    places = packs_root / "places.toml"
    if not places.exists():
        places.write_text(registry_text("places"))
        written.append(places)
    if not pack_files(packs_root):
        pack = packs_root / DEFAULT_PACK / "pack.toml"
        pack.parent.mkdir(parents=True, exist_ok=True)
        pack.write_text(seed_pack_text())
        written.append(pack)
    return written


def layers(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Layer definitions of the mounted packs, in display order."""
    cursor = con.execute(
        "SELECT layer, pack, label, color, window_days, place_metrics, corridor_metric, sort_order"
        " FROM layer_def ORDER BY sort_order, layer"
    )
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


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


SCHEMA_TABLES = (
    "layer_def",
    "event_type",
    "metric_def",
    "topic",
    "topic_map",
    "entity",
    "place_relation",
)


def schema_sql() -> str:
    return resources.files("region_atlas").joinpath("schema.sql").read_text()


def init_workspace(workspace: Path, *, packs_root: Path | None = None) -> dict[str, int]:
    """Create or upgrade a workspace and reload the registries from the packs. Safe to rerun.

    The packs root (default: the configured `packs_dir`) gets the seed `places.toml` and
    `ai-bio/pack.toml` when it has no pack yet.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    for sub in WORKSPACE_DIRS:
        (workspace / sub).mkdir(parents=True, exist_ok=True)
    root = packs_root if packs_root is not None else packs_dir(workspace)
    materialize_seed(root)
    con = duckdb.connect(str(store_path(workspace)))
    try:
        con.execute(schema_sql())
        load_registries(con, root)
        return {table: _count(con, table) for table in SCHEMA_TABLES}
    finally:
        con.close()


def _count(con: duckdb.DuckDBPyConnection, table: str) -> int:
    row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
    assert row is not None
    return int(row[0])


@dataclass(frozen=True)
class PackSpec:
    pack_id: str
    path: Path
    data: dict[str, Any]


def read_pack(path: Path) -> PackSpec:
    """Parse `<root>/<pack>/pack.toml`. `pack.id`, when given, must name the directory."""
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise WorkspaceError(f"{path}: {exc}") from exc
    pack_id = path.parent.name
    declared = (data.get("pack") or {}).get("id")
    if declared is not None and declared != pack_id:
        raise WorkspaceError(f"{path}: pack.id {declared!r} does not match directory {pack_id!r}")
    return PackSpec(pack_id, path, data)


def load_packs(packs_root: Path | None) -> tuple[dict[str, Any], list[PackSpec]]:
    """The place graph and the mounted packs. Without a root, the bundled seed."""
    if packs_root is None:
        seed = PackSpec(
            DEFAULT_PACK, Path(DEFAULT_PACK) / "pack.toml", tomllib.loads(seed_pack_text())
        )
        return registry("places"), [seed]
    places_file = packs_root / "places.toml"
    try:
        places = (
            tomllib.loads(places_file.read_text()) if places_file.is_file() else registry("places")
        )
    except tomllib.TOMLDecodeError as exc:
        raise WorkspaceError(f"{places_file}: {exc}") from exc
    specs = [read_pack(path) for path in pack_files(packs_root)]
    if not specs:
        raise WorkspaceError(f"no packs under {packs_root}; run `region-atlas init`")
    return places, specs


def _merge(specs: list[PackSpec], section: str, what: str) -> dict[str, tuple[str, Any]]:
    """Union of one table across packs, keyed by identifier; a key in two packs is an error."""
    out: dict[str, tuple[str, Any]] = {}
    for spec in specs:
        for key, value in (spec.data.get(section) or {}).items():
            if key in out:
                raise WorkspaceError(
                    f"{what} {key!r} is declared by both pack {out[key][0]!r} and {spec.pack_id!r}"
                )
            out[key] = (spec.pack_id, value)
    return out


def load_registries(con: duckdb.DuckDBPyConnection, packs_root: Path | None = None) -> None:
    """Reload layers, event types, metrics, topics, topic maps, and places from the packs.

    Identifiers (layer, event type, metric, topic, topic map key) must be unique across packs.
    """
    places, specs = load_packs(packs_root)
    con.execute("BEGIN")
    try:
        _load_layers_and_types(con, specs)
        _load_metrics(con, specs)
        _load_topics(con, specs)
        _check_layer_metrics(con)
        _load_places(con, places)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def _load_layers_and_types(con: duckdb.DuckDBPyConnection, specs: list[PackSpec]) -> None:
    con.execute("DELETE FROM layer_def")
    con.execute("DELETE FROM event_type")
    layer_specs = _merge(specs, "layers", "layer")
    for layer, (pack_id, spec) in layer_specs.items():
        try:
            con.execute(
                "INSERT INTO layer_def VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    layer,
                    pack_id,
                    spec.get("label") or layer.title(),
                    spec.get("color") or "#888888",
                    int(spec["window_days"]),
                    list(spec.get("place_metrics") or []),
                    spec.get("corridor_metric"),
                    int(spec.get("order", 0)),
                ],
            )
        except KeyError as exc:
            raise WorkspaceError(f"layer {layer} in pack {pack_id} needs {exc.args[0]}") from exc
    for name, (pack_id, spec) in _merge(specs, "event_types", "event type").items():
        if spec["layer"] not in layer_specs:
            raise WorkspaceError(
                f"event type {name} in pack {pack_id} names unknown layer {spec['layer']}"
            )
        con.execute(
            "INSERT INTO event_type VALUES (?, ?, ?)",
            [name, spec["layer"], spec.get("description")],
        )


def _load_metrics(con: duckdb.DuckDBPyConnection, specs: list[PackSpec]) -> None:
    types = {row[0] for row in con.execute("SELECT event_type FROM event_type").fetchall()}
    con.execute("DELETE FROM metric_def")
    for metric_id, (pack_id, spec) in _merge(specs, "metrics", "metric").items():
        where = f"metric {metric_id} in pack {pack_id}"
        unknown = set(spec["event_types"]) - types
        if unknown:
            raise WorkspaceError(f"{where} names unknown event types {sorted(unknown)}")
        if "inferred" in spec["derivations"]:
            raise WorkspaceError(f"{where} may not include inferred events")
        if spec["aggregate"] not in AGGREGATES:
            raise WorkspaceError(f"{where} has unknown aggregate {spec['aggregate']!r}")
        if spec["scope_kind"] not in SCOPE_KINDS:
            raise WorkspaceError(f"{where} has unknown scope_kind {spec['scope_kind']!r}")
        currency = spec.get("currency")
        if spec["aggregate"] == "sum_value" and not currency:
            raise WorkspaceError(f"{where} aggregates sum_value and needs a currency")
        con.execute(
            "INSERT INTO metric_def (metric_id, event_types, unit, derivations, sources, aggregate,"
            " scope_kind, version, description, place_sources, currency, label)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                metric_id,
                spec["event_types"],
                spec["unit"],
                spec["derivations"],
                spec["sources"],
                spec["aggregate"],
                spec["scope_kind"],
                spec["version"],
                spec.get("description"),
                spec.get("place_sources", spec["sources"]),
                currency,
                spec.get("label"),
            ],
        )


def _check_layer_metrics(con: duckdb.DuckDBPyConnection) -> None:
    kinds = dict(con.execute("SELECT metric_id, scope_kind FROM metric_def").fetchall())
    for row in layers(con):
        for metric_id in row["place_metrics"]:
            if kinds.get(metric_id) != "place":
                raise WorkspaceError(
                    f"layer {row['layer']} place metric {metric_id} is not a place metric"
                )
        corridor = row["corridor_metric"]
        if corridor is not None and kinds.get(corridor) != "corridor":
            raise WorkspaceError(
                f"layer {row['layer']} corridor metric {corridor} is not a corridor metric"
            )


def topic_parent(key: str) -> str | None:
    return key.rsplit(".", 1)[0] if "." in key else None


def _load_topics(con: duckdb.DuckDBPyConnection, specs: list[PackSpec]) -> None:
    topics = _merge(specs, "topics", "topic")
    con.execute("DELETE FROM topic")
    con.execute("DELETE FROM topic_map")
    for key, (pack_id, spec) in topics.items():
        parent = topic_parent(key)
        if parent is not None and parent not in topics:
            raise WorkspaceError(f"topic {key} in pack {pack_id} has no parent {parent}")
        con.execute(
            "INSERT INTO topic VALUES (?, ?, ?, ?)",
            [
                f"topic:{key}",
                f"topic:{parent}" if parent else None,
                spec["label"],
                spec.get("keywords", []),
            ],
        )
    seen: dict[tuple[str, str], str] = {}
    for spec in specs:
        for authority, mapping in (spec.data.get("map") or {}).items():
            for native_id, key in mapping.items():
                if (authority, native_id) in seen:
                    raise WorkspaceError(
                        f"topic map {authority} {native_id!r} is declared by both pack "
                        f"{seen[(authority, native_id)]!r} and {spec.pack_id!r}"
                    )
                seen[(authority, native_id)] = spec.pack_id
                if key not in topics:
                    raise WorkspaceError(f"{authority} {native_id} maps to unknown topic {key}")
                con.execute(
                    "INSERT INTO topic_map VALUES (?, ?, ?)", [authority, native_id, f"topic:{key}"]
                )


def _iso_date(value: Any, default: str) -> date:
    if value is None:
        return date.fromisoformat(default)
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _load_places(con: duckdb.DuckDBPyConnection, data: dict[str, Any]) -> None:
    places: dict[str, Any] = data.get("places") or {}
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
                    _iso_date(rel.get("valid_from"), "0001-01-01"),
                    _iso_date(rel.get("valid_to"), "9999-12-31"),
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
