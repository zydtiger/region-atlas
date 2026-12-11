"""Self-contained domain packs: card files, view metadata, event exports, index rebuild, migration.

A pack is a directory `<packs_dir>/<pack>/` holding plain files that are the source of truth:

- `pack.toml`: layers, event types, metrics, topics, and topic maps (see `store.load_registries`).
- `cards/<card_id>.md`: YAML frontmatter (card row, places, entities, topics, evidence) + body.
- `views/<slug>/`: immutable `<card_id>.{html,md,json}` archives, `<card_id>.meta.json` with the
  same metadata as card frontmatter, and the active pointers `index.*`, `data.json`, `meta.json`.
- `events/<source>.jsonl` and `series/<source>.jsonl`: NDJSON records tagged by `record_type`.

`store.duckdb` is a derived index: `rebuild_index` recreates it from the packs, the session
directories, and optional read-only vault overlays, without network access.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import tomllib
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import IO, Any

import duckdb

from region_atlas import metrics
from region_atlas.evidence import locate
from region_atlas.ids import evidence_id, split_id
from region_atlas.store import (
    DEFAULT_PACK,
    WORKSPACE_DIRS,
    WorkspaceError,
    load_config,
    load_registries,
    materialize_seed,
    pack_files,
    registry,
    schema_sql,
    store_path,
)

TS_FORMAT = "%Y-%m-%d %H:%M:%S.%f+00"
CARD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]{0,200}$")
SHARED_PREFIX = "_"
FILE_KINDS = ("dig", "view", "note")  # cards whose source of truth is a .md or view file
OVERLAY_SKIP = {".git", ".obsidian", ".trash", "node_modules"}

# ---------- pack resolution ----------


def resolve_pack_dir(
    workspace: Path, pack_name: str | None = None, *, packs_root: Path | None = None
) -> tuple[str, Path]:
    """`(pack_id, <root>/<pack_id>)` for `pack_name`, else the configured default pack, else the
    first mounted pack. An explicitly named pack must exist; the default may be new."""
    config = load_config(workspace)
    root = packs_root if packs_root is not None else config.packs_dir
    if pack_name:
        if not _safe_name(pack_name):
            raise WorkspaceError(f"invalid pack name: {pack_name!r}")
        if not (root / pack_name / "pack.toml").is_file():
            raise WorkspaceError(f"no pack {pack_name!r} under {root}")
        return pack_name, root / pack_name
    mounted = [p.parent.name for p in pack_files(root)]
    if config.default_pack in mounted or not mounted:
        return config.default_pack, root / config.default_pack
    return mounted[0], root / mounted[0]


def _safe_name(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name)) and ".." not in name


# ---------- YAML frontmatter (a strict subset, stdlib only) ----------

_PLAIN_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?(\.\d+|\d+(\.\d*)?)([eE][-+]?\d+)?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?\s*(Z|z|[+-]\d{2}(:?\d{2})?)?$"
)
_DECODER = json.JSONDecoder(strict=False)


def _key(key: str) -> str:
    return key if _PLAIN_KEY.match(key) else json.dumps(key, ensure_ascii=False)


def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return ".nan"
        if math.isinf(value):
            return ".inf" if value > 0 else "-.inf"
        return repr(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    # Nested values are written as JSON, which is valid YAML flow syntax.
    return json.dumps(value, ensure_ascii=False, default=str)


def _is_scalar(value: Any) -> bool:
    return not isinstance(value, dict | list | tuple)


def dump_frontmatter(meta: dict[str, Any]) -> str:
    """Serialize a mapping as YAML: scalars, lists of scalars, lists of flat mappings, and flat
    mappings in block style; anything deeper as JSON flow values."""
    lines: list[str] = []
    for key, value in meta.items():
        if isinstance(value, tuple):
            value = list(value)
        if isinstance(value, list) and value:
            if all(_is_scalar(v) for v in value):
                lines.append(f"{_key(key)}:")
                lines += [f"  - {_scalar(v)}" for v in value]
            elif all(isinstance(v, dict) for v in value):
                lines.append(f"{_key(key)}:")
                for item in value:
                    if not item:
                        lines.append("  - {}")
                        continue
                    for n, (k, v) in enumerate(item.items()):
                        lines.append(f"{'  - ' if n == 0 else '    '}{_key(k)}: {_scalar(v)}")
            else:
                lines.append(f"{_key(key)}: {_scalar(value)}")
        elif isinstance(value, dict) and value:
            lines.append(f"{_key(key)}:")
            lines += [f"  {_key(k)}: {_scalar(v)}" for k, v in value.items()]
        elif isinstance(value, list):
            lines.append(f"{_key(key)}: []")
        elif isinstance(value, dict):
            lines.append(f"{_key(key)}: {{}}")
        else:
            lines.append(f"{_key(key)}: {_scalar(value)}")
    return "".join(line + "\n" for line in lines)


def _strip_comment(raw: str) -> str:
    """Drop a trailing ` # comment` from a plain scalar."""
    match = re.search(r"(^|\s)#", raw)
    return raw[: match.start()].rstrip() if match else raw.strip()


def _split_flow(inner: str) -> list[str]:
    """Split the inside of a flow collection on top-level commas, respecting quotes."""
    parts, depth, quote, cur = [], 0, "", []
    i = 0
    while i < len(inner):
        ch = inner[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(inner):
                cur.append(inner[i + 1])
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
            cur.append(ch)
        elif ch in "[{":
            depth += 1
            cur.append(ch)
        elif ch in "]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        parts.append("".join(cur))
    return [p.strip() for p in parts]


def _parse_flow(raw: str) -> Any:
    with contextlib.suppress(ValueError):
        return _DECODER.decode(raw)
    inner = raw[1:-1]
    if raw.startswith("["):
        return [parse_scalar(p) for p in _split_flow(inner)]
    out: dict[str, Any] = {}
    for part in _split_flow(inner):
        key, rest = _split_key(part)
        if key is None:
            raise ValueError(f"bad flow mapping entry: {part!r}")
        out[key] = parse_scalar(rest or "")
    return out


def parse_scalar(raw: str) -> Any:
    """Parse one YAML scalar or flow collection."""
    s = raw.strip()
    if not s:
        return None
    if s[0] == '"':
        try:
            value, end = _DECODER.raw_decode(s)
        except ValueError as exc:
            raise ValueError(f"bad double-quoted string: {s!r}") from exc
        if _strip_comment(s[end:]):
            raise ValueError(f"trailing text after string: {s!r}")
        return value
    if s[0] == "'":
        out, i = [], 1
        while i < len(s):
            if s[i] == "'":
                if s[i + 1 : i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                if _strip_comment(s[i + 1 :]):
                    raise ValueError(f"trailing text after string: {s!r}")
                return "".join(out)
            out.append(s[i])
            i += 1
        raise ValueError(f"unterminated single-quoted string: {s!r}")
    if s[0] in "[{":
        closing = "]" if s[0] == "[" else "}"
        body = s if s.endswith(closing) else _strip_comment(s)
        return _parse_flow(body)
    s = _strip_comment(s)
    if s in ("", "~", "null", "Null", "NULL"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if _INT.match(s):
        return int(s)
    if _FLOAT.match(s):
        return float(s)
    if s in (".inf", "+.inf", ".Inf"):
        return math.inf
    if s in ("-.inf", "-.Inf"):
        return -math.inf
    if s in (".nan", ".NaN"):
        return math.nan
    if _DATE.match(s):
        with contextlib.suppress(ValueError):
            return date.fromisoformat(s)
    if _DATETIME.match(s):
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(s.replace(" ", "T", 1).replace(" ", ""))
    return s


def _split_key(content: str) -> tuple[str | None, str | None]:
    """`(key, rest)` for a `key: value` line, `(key, None)` for `key:`, `(None, None)` if none."""
    if content.startswith('"'):
        try:
            key, end = _DECODER.raw_decode(content)
        except ValueError:
            return None, None
        tail = content[end:]
        if not isinstance(key, str) or not tail.startswith(":"):
            return None, None
        rest = tail[1:]
        if rest and not rest[0].isspace():
            return None, None
        return key, rest.strip() or None
    if not content or content[0] in "'[{#&*!|>%@`":
        return None, None
    if content.startswith("- ") or content == "-":
        return None, None
    match = re.match(r"^([^:#]+?)\s*:(\s+(.*))?$", content)
    if not match:
        return None, None
    return match.group(1).strip(), (match.group(3) or "").strip() or None


class _Yaml:
    def __init__(self, text: str) -> None:
        self.lines = [line.rstrip("\r") for line in text.split("\n")]
        self.i = 0

    @staticmethod
    def indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def skip(self) -> None:
        while self.i < len(self.lines):
            stripped = self.lines[self.i].strip()
            if stripped and not stripped.startswith("#"):
                return
            self.i += 1

    def peek(self) -> tuple[int, str] | None:
        self.skip()
        if self.i >= len(self.lines):
            return None
        line = self.lines[self.i]
        if "\t" in line[: self.indent(line) + 1] and line.lstrip(" ").startswith("\t"):
            raise ValueError(f"tab indentation on line {self.i + 1}")
        ind = self.indent(line)
        return ind, line[ind:]

    @staticmethod
    def is_item(content: str) -> bool:
        return content == "-" or content.startswith("- ")

    def node(self, ind: int) -> Any:
        head = self.peek()
        if head is None or head[0] < ind:
            return None
        return self.seq(head[0]) if self.is_item(head[1]) else self.mapping(head[0])

    def mapping(self, ind: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while (head := self.peek()) is not None:
            cur, content = head
            if cur < ind or self.is_item(content):
                break
            if cur > ind:
                raise ValueError(f"unexpected indentation on line {self.i + 1}")
            key, rest = _split_key(content)
            if key is None:
                raise ValueError(f"expected `key: value` on line {self.i + 1}: {content!r}")
            self.i += 1
            out[key] = self.after_key(rest, ind)
        return out

    def after_key(self, rest: str | None, ind: int) -> Any:
        if rest is None:
            head = self.peek()
            if head is not None:
                if head[0] > ind:
                    return self.node(head[0])
                if head[0] == ind and self.is_item(head[1]):
                    return self.seq(ind)
            return None
        if rest[0] in "|>":
            return self.block_scalar(rest, ind)
        return parse_scalar(rest)

    def block_scalar(self, header: str, ind: int) -> str:
        style, chomp = header[0], header[1:2]
        raw: list[str] = []
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if line.strip() and self.indent(line) <= ind:
                break
            raw.append(line)
            self.i += 1
        while raw and not raw[-1].strip():
            raw.pop()
            # trailing blank lines belong to the scalar only with `+`; keep simple
        width = min((self.indent(x) for x in raw if x.strip()), default=0)
        body = [x[width:] for x in raw]
        text = "\n".join(body) if style == "|" else " ".join(x.strip() for x in body if x.strip())
        return text if chomp == "-" else text + "\n"

    def seq(self, ind: int) -> list[Any]:
        out: list[Any] = []
        while (head := self.peek()) is not None:
            cur, content = head
            if cur != ind or not self.is_item(content):
                break
            item = content[1:].lstrip(" ")
            col = cur + len(content) - len(item)
            self.i += 1
            if not item:
                nxt = self.peek()
                out.append(self.node(nxt[0]) if nxt is not None and nxt[0] > ind else None)
                continue
            key, rest = _split_key(item)
            if key is not None:
                entry = {key: self.after_key(rest, col)}
                entry.update(self.mapping(col))
                out.append(entry)
            else:
                out.append(parse_scalar(item))
        return out


def parse_frontmatter(text: str) -> dict[str, Any]:
    if not text.strip():
        return {}
    parser = _Yaml(text)
    head = parser.peek()
    if head is None:
        return {}
    value = parser.node(head[0])
    if parser.peek() is not None:
        raise ValueError(f"unparsed YAML from line {parser.i + 1}")
    if not isinstance(value, dict):
        raise ValueError("frontmatter is not a mapping")
    return value


_FENCE = re.compile(r"^(?:---|\.\.\.)[ \t]*\r?$", re.M)


def split_frontmatter(text: str) -> tuple[str | None, str]:
    """`(yaml, body)`; `yaml` is None when the text has no leading `---` block."""
    t = text.removeprefix("\ufeff")
    first = t.split("\n", 1)[0].rstrip("\r")
    if first.rstrip() != "---" or "\n" not in t:
        return None, text
    start = t.index("\n") + 1
    match = _FENCE.search(t, start)
    if match is None:
        return None, text
    end = match.end()
    if t[end : end + 1] == "\n":
        end += 1
    return t[start : match.start()], t[end:]


def parse_card_file(path: Path) -> tuple[dict[str, Any], str]:
    """Frontmatter and body of a Markdown file. A file without frontmatter is `({}, text)`."""
    text = path.read_text(encoding="utf-8")
    yaml_text, body = split_frontmatter(text)
    if yaml_text is None:
        return {}, text
    try:
        return parse_frontmatter(yaml_text), body
    except (ValueError, IndexError, KeyError) as exc:
        raise WorkspaceError(f"{path}: bad frontmatter: {exc}") from exc


def _atomic_write(path: Path, data: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data.encode("utf-8") if isinstance(data, str) else data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _check_card_id(card_id: Any) -> str:
    if not isinstance(card_id, str) or not CARD_ID_RE.match(card_id) or ".." in card_id:
        raise WorkspaceError(f"invalid card_id for a file name: {card_id!r}")
    return card_id


def write_card_file(pack_dir: Path, meta: dict[str, Any], body: str) -> Path:
    """Write `<pack_dir>/cards/<card_id>.md` atomically: frontmatter, then `body` verbatim."""
    card_id = _check_card_id(meta.get("card_id"))
    path = pack_dir / "cards" / f"{card_id}.md"
    _atomic_write(path, "---\n" + dump_frontmatter(meta) + "---\n" + body)
    return path


def write_view_meta(view_dir: Path, card_id: str, meta: dict[str, Any]) -> None:
    """Write `<card_id>.meta.json`, then atomically point `meta.json` at the same content."""
    _check_card_id(card_id)
    text = json.dumps(meta, ensure_ascii=False, indent=2, default=str) + "\n"
    _atomic_write(view_dir / f"{card_id}.meta.json", text)
    _atomic_write(view_dir / "meta.json", text)


def read_view_meta(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise WorkspaceError(f"{path}: bad JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkspaceError(f"{path}: not a JSON object")
    return data


# ---------- card metadata from the store ----------


def _json_value(raw: str | None) -> Any:
    """A JSON column as an object when it re-serializes to the same text, else the raw text,
    so a rebuild reproduces the column byte for byte."""
    if raw is None:
        return None
    with contextlib.suppress(ValueError):
        value = json.loads(raw)
        if isinstance(value, dict | list) and json.dumps(value) == raw:
            return value
    return raw


def _json_text(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else json.dumps(value)


def _rows(
    con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    cursor = con.execute(sql, params or [])
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _ts(col: str) -> str:
    return f"strftime(timezone('UTC', {col}), '{TS_FORMAT}')"


CARD_COLUMNS = (
    "card_id, kind, layer, title, question, question_key, body_path, pointer,"
    " window_start::VARCHAR AS window_start, window_end::VARCHAR AS window_end,"
    f" {_ts('as_of')} AS as_of, session_id, supersedes, status, visibility, producer,"
    " attrs::VARCHAR AS attrs, pack"
)


def card_meta(con: duckdb.DuckDBPyConnection, card_id: str) -> dict[str, Any]:
    """The full metadata of a stored card, as written to card frontmatter or `.meta.json`."""
    rows = _rows(con, f"SELECT {CARD_COLUMNS} FROM card WHERE card_id = ?", [card_id])
    if not rows:
        raise WorkspaceError(f"no card {card_id}")
    return _card_meta(con, rows[0])


def _card_meta(con: duckdb.DuckDBPyConnection, row: dict[str, Any]) -> dict[str, Any]:
    cid = row["card_id"]
    attrs = _json_value(row["attrs"])
    places = [
        {"place_id": p, "role": r}
        for p, r in con.execute(
            "SELECT place_id, role FROM card_place WHERE card_id = ? ORDER BY place_id, role", [cid]
        ).fetchall()
    ]
    entities = [
        {k: v for k, v in (("entity_id", e), ("role", r), ("name", n)) if v is not None}
        for e, r, n in con.execute(
            "SELECT ce.entity_id, ce.role, x.name FROM card_entity ce"
            " LEFT JOIN entity x USING (entity_id) WHERE ce.card_id = ?"
            " ORDER BY ce.entity_id, ce.role",
            [cid],
        ).fetchall()
    ]
    topics = [
        r[0]
        for r in con.execute(
            "SELECT topic_id FROM card_topic WHERE card_id = ? ORDER BY topic_id", [cid]
        ).fetchall()
    ]
    evidence = [
        {k: v for k, v in ev.items() if v is not None}
        for ev in _rows(
            con,
            'SELECT ev.evidence_id, ev.source_ref, ev.start, ev."end", ev.quote, ev.claim,'
            f" ev.verified, ev.snapshot_path, {_ts('ev.captured_at')} AS captured_at"
            " FROM card_evidence ce JOIN evidence ev USING (evidence_id)"
            " WHERE ce.card_id = ? ORDER BY ev.evidence_id",
            [cid],
        )
    ]
    summary = attrs.get("summary") if isinstance(attrs, dict) else None
    meta: dict[str, Any] = {
        "card_id": cid,
        "kind": row["kind"],
        "layer": row["layer"],
        "title": row["title"],
        "question": row["question"],
        "question_key": row["question_key"],
        "summary": summary,
        "places": places,
        "entities": entities,
        "topics": topics,
        "window_start": row["window_start"],
        "window_end": row["window_end"],
        "as_of": row["as_of"],
        "session_id": row["session_id"],
        "supersedes": row["supersedes"],
        "status": row["status"],
        "visibility": row["visibility"],
        "producer": row["producer"],
        "pointer": row["pointer"],
        "body_path": row["body_path"],
        "attrs": attrs,
        "evidence": evidence,
    }
    return {
        k: v
        for k, v in meta.items()
        if k in ("card_id", "kind", "title", "places") or (v is not None and v != [])
    }


# ---------- event export ----------


def _sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@-]+", "_", name).strip("._") or "source"


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value


def _clean(record: dict[str, Any]) -> dict[str, Any]:
    return {k: _iso(v) for k, v in record.items() if v is not None and v != []}


class _Writer:
    """Collects NDJSON lines per file and writes each file atomically on close."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.handles: dict[Path, tuple[IO[str], str]] = {}
        self.counts: dict[str, int] = {}

    def write(self, rel: str, record: dict[str, Any]) -> None:
        path = self.root / rel
        if path not in self.handles:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
            self.handles[path] = (os.fdopen(fd, "w", encoding="utf-8"), tmp)
        self.handles[path][0].write(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
        kind = str(record["record_type"])
        self.counts[kind] = self.counts.get(kind, 0) + 1

    def close(self, ok: bool) -> None:
        for path, (handle, tmp) in self.handles.items():
            handle.close()
            if ok:
                os.replace(tmp, path)
            else:
                Path(tmp).unlink(missing_ok=True)


def _place_seed(packs_root: Path) -> dict[str, Any]:
    path = packs_root / "places.toml"
    data = tomllib.loads(path.read_text()) if path.is_file() else registry("places")
    return data.get("places") or {}


def _pack_ids(con: duckdb.DuckDBPyConnection) -> list[str]:
    return [r[0] for r in con.execute("SELECT DISTINCT pack FROM layer_def ORDER BY 1").fetchall()]


def _fallback_pack(con: duckdb.DuckDBPyConnection, pack_id: str) -> str:
    packs = _pack_ids(con)
    if DEFAULT_PACK in packs or not packs:
        return DEFAULT_PACK if packs else pack_id
    return packs[0]


EVENT_PACK = """
    event_pack AS (
        SELECT e.event_id, coalesce(l.pack, $fallback) AS pack
        FROM event e LEFT JOIN event_type t ON t.event_type = e.event_type
        LEFT JOIN layer_def l ON l.layer = t.layer
    ),
    entity_packs AS (
        SELECT ee.entity_id, list(DISTINCT ep.pack) AS packs
        FROM event_entity ee JOIN event_pack ep USING (event_id) GROUP BY ee.entity_id
    ),
    owned_entity AS (
        SELECT x.entity_id FROM entity x LEFT JOIN entity_packs p USING (entity_id)
        WHERE (p.packs IS NULL AND $pack = $fallback) OR list_contains(p.packs, $pack)
    )
"""


def dump_pack_events(
    con: duckdb.DuckDBPyConnection, pack_dir: Path, *, sources: set[str] | None = None
) -> dict[str, int]:
    """Export the pack's store records into `events/*.jsonl` and `series/*.jsonl`, sorted by key.

    - `events/<source>.jsonl`: events of the pack's event types (with inline `entities`,
      `places`, `topics`), and `ingest_window` and `source_gap` rows of sources the pack's
      events or metrics use. Only the files of `sources` are rewritten when given.
    - `events/_entities.jsonl`: entities not defined in `places.toml` (with their aliases and
      relations) that the pack's events reference, or that no event references when this is
      the fallback pack; plus mentions, extra place relations, and orphan event edges.
    - `events/_cards.jsonl`: the pack's pointer cards (digest highlights, readings) with
      places, entities, topics, and evidence. Dig and view cards live in `cards/` and `views/`.
    - `events/_imports.jsonl` and `events/_evidence.jsonl` (fallback pack): `import_log` rows,
      and evidence no card cites.
    - `series/<authority>.jsonl` (fallback pack, or the pack owning the instrument).
    """
    pack_id = pack_dir.name
    fallback = _fallback_pack(con, pack_id)
    is_fallback = pack_id == fallback
    params = {"pack": pack_id, "fallback": fallback}
    seed = _place_seed(pack_dir.parent)
    seed_ids = sorted(seed)
    seed_aliases = sorted(
        f"{a['authority']}\x1f{a['native_id']}\x1f{pid}"
        for pid, spec in seed.items()
        for a in spec.get("aliases", [])
    )
    seed_relations = sorted(
        "\x1f".join(
            [
                pid,
                r["parent"],
                r["relation"],
                r.get("regime", ""),
                str(r.get("valid_from", "0001-01-01")),
            ]
        )
        for pid, spec in seed.items()
        for r in spec.get("relations", [])
    )
    source_list = sorted(sources) if sources is not None else None
    writer = _Writer(pack_dir)
    ok = False
    try:
        # Sources this pack owns: those of its events and of its metrics.
        owned_sources = {
            r[0]
            for r in con.execute(
                f"WITH {EVENT_PACK} SELECT DISTINCT e.source FROM event e"
                " JOIN event_pack ep USING (event_id) WHERE ep.pack = $pack",
                params,
            ).fetchall()
        }
        owned_sources |= {
            r[0]
            for r in con.execute(
                "SELECT DISTINCT unnest(list_concat(m.sources, coalesce(m.place_sources, [])))"
                " FROM metric_def m WHERE EXISTS (SELECT 1 FROM event_type t JOIN layer_def l"
                " ON l.layer = t.layer WHERE l.pack = $pack AND list_contains(m.event_types,"
                " t.event_type))",
                {"pack": pack_id},
            ).fetchall()
        }
        all_claimed = {
            r[0]
            for r in con.execute(
                "SELECT DISTINCT unnest(list_concat(sources, coalesce(place_sources, [])))"
                " FROM metric_def"
            ).fetchall()
        } | {r[0] for r in con.execute("SELECT DISTINCT source FROM event").fetchall()}

        def source_owned(source: str) -> bool:
            if source_list is not None and source not in source_list:
                return False
            return source in owned_sources or (is_fallback and source not in all_claimed)

        _dump_events(con, writer, params, source_list)
        for table, kind in (("ingest_window", "ingest_window"), ("source_gap", "source_gap")):
            stamp = (
                ", " + _ts("ingested_at") + " AS ingested_at" if table == "ingest_window" else ""
            )
            extra = ", reason" if table == "source_gap" else ""
            for row in _rows(
                con,
                f"SELECT source, period_start::VARCHAR AS period_start,"
                f" period_end::VARCHAR AS period_end, producer{extra}{stamp} FROM {table}"
                " ORDER BY source, period_start, period_end, producer",
            ):
                if source_owned(row["source"]):
                    writer.write(
                        f"events/{_sanitize(row['source'])}.jsonl",
                        {"record_type": kind, **_clean(row)},
                    )
        _dump_entities(con, writer, params, seed_ids, seed_aliases, seed_relations, is_fallback)
        _dump_cards(con, writer, pack_id)
        if is_fallback:
            for row in _rows(
                con,
                f"SELECT producer, run_id, {_ts('imported_at')} AS imported_at,"
                " summary::VARCHAR AS summary FROM import_log ORDER BY producer, run_id",
            ):
                row["summary"] = _json_value(row["summary"])
                writer.write("events/_imports.jsonl", {"record_type": "import_log", **_clean(row)})
            for row in _rows(
                con,
                'SELECT evidence_id, source_ref, start, "end", quote, claim, verified,'
                f" snapshot_path, {_ts('captured_at')} AS captured_at FROM evidence ev"
                " WHERE NOT EXISTS (SELECT 1 FROM card_evidence ce"
                " WHERE ce.evidence_id = ev.evidence_id) ORDER BY evidence_id",
            ):
                writer.write("events/_evidence.jsonl", {"record_type": "evidence", **_clean(row)})
        _dump_series(con, writer, params)
        ok = True
    finally:
        writer.close(ok)
    return {**writer.counts, "files": len(writer.handles)}


def _dump_events(
    con: duckdb.DuckDBPyConnection,
    writer: _Writer,
    params: dict[str, str],
    source_list: list[str] | None,
) -> None:
    cursor = con.execute(
        f"""
        WITH {EVENT_PACK},
        ee AS (SELECT event_id, list({{'entity_id': entity_id, 'role': role}}
                                     ORDER BY entity_id, role) AS l
               FROM event_entity GROUP BY event_id),
        epl AS (SELECT event_id, list({{'place_id': place_id, 'role': role, 'weight': weight,
                                        'basis': basis}} ORDER BY place_id, role) AS l
                FROM event_place GROUP BY event_id),
        et AS (SELECT event_id, list({{'topic_id': topic_id, 'weight': weight, 'method': method}}
                                     ORDER BY topic_id) AS l
               FROM event_topic GROUP BY event_id)
        SELECT e.event_id, e.event_type, e.occurred_at::VARCHAR, e.time_precision,
               e.effective_from::VARCHAR, e.effective_to::VARCHAR, {_ts("e.observed_at")},
               e.revision, e.superseded_by, e.value, e.unit, e.currency, e.value_usd,
               e.value_kind, e.derivation, e.source, e.source_url, e.evidence_id, e.producer,
               e.title, e.attrs::VARCHAR, ee.l, epl.l, et.l
        FROM event e JOIN event_pack p USING (event_id)
        LEFT JOIN ee USING (event_id) LEFT JOIN epl USING (event_id) LEFT JOIN et USING (event_id)
        WHERE p.pack = $pack AND ($sources IS NULL OR list_contains($sources, e.source))
        ORDER BY e.source, e.event_id
        """,
        {**params, "sources": source_list},
    )
    names = [
        "event_id", "event_type", "occurred_at", "time_precision", "effective_from",
        "effective_to", "observed_at", "revision", "superseded_by", "value", "unit", "currency",
        "value_usd", "value_kind", "derivation", "source", "source_url", "evidence_id",
        "producer", "title", "attrs", "entities", "places", "topics",
    ]  # fmt: skip
    while batch := cursor.fetchmany(5000):
        for row in batch:
            record = dict(zip(names, row, strict=True))
            record["attrs"] = _json_value(record["attrs"])
            writer.write(
                f"events/{_sanitize(record['source'])}.jsonl",
                {"record_type": "event", **_clean(record)},
            )


def _dump_entities(
    con: duckdb.DuckDBPyConnection,
    writer: _Writer,
    params: dict[str, str],
    seed_ids: list[str],
    seed_aliases: list[str],
    seed_relations: list[str],
    is_fallback: bool,
) -> None:
    out = "events/_entities.jsonl"
    p = {**params, "seed": seed_ids}
    for row in _rows(
        con,
        f"""WITH {EVENT_PACK}
        SELECT entity_id, entity_type, name, kind, lat, lon, attrs::VARCHAR AS attrs, redirect_to,
               {_ts("created_at")} AS created_at
        FROM entity WHERE entity_id IN (SELECT entity_id FROM owned_entity)
          AND NOT list_contains($seed, entity_id)
        ORDER BY entity_id""",
        p,
    ):
        row["attrs"] = _json_value(row["attrs"])
        writer.write(out, {"record_type": "entity", **_clean(row)})
    for row in _rows(
        con,
        f"""WITH {EVENT_PACK}
        SELECT authority, native_id, entity_id FROM alias
        WHERE NOT list_contains($aliases, authority || chr(31) || native_id || chr(31) || entity_id)
          AND (entity_id IN (SELECT entity_id FROM owned_entity)
               OR (entity_id NOT IN (SELECT entity_id FROM entity) AND $pack = $fallback)
               OR (list_contains($seed, entity_id) AND $pack = $fallback))
        ORDER BY authority, native_id""",
        {**p, "aliases": seed_aliases},
    ):
        writer.write(out, {"record_type": "alias", **_clean(row)})
    for row in _rows(
        con,
        f"""WITH {EVENT_PACK}
        SELECT subject, predicate, object, valid_from::VARCHAR AS valid_from,
               valid_to::VARCHAR AS valid_to, evidence_id, attrs::VARCHAR AS attrs, producer
        FROM relation
        WHERE subject IN (SELECT entity_id FROM owned_entity WHERE NOT list_contains($seed, entity_id))
           OR ((subject NOT IN (SELECT entity_id FROM owned_entity)
                AND subject NOT IN (SELECT entity_id FROM entity_packs)) AND $pack = $fallback)
        ORDER BY subject, predicate, object, valid_from""",
        p,
    ):
        row["attrs"] = _json_value(row["attrs"])
        writer.write(out, {"record_type": "relation", **_clean(row)})
    if not is_fallback:
        return
    for row in _rows(
        con,
        "SELECT child, parent, relation, regime, valid_from::VARCHAR AS valid_from,"
        " valid_to::VARCHAR AS valid_to FROM place_relation"
        " WHERE NOT list_contains($rels, child || chr(31) || parent || chr(31) || relation"
        " || chr(31) || regime || chr(31) || valid_from::VARCHAR)"
        " ORDER BY child, parent, relation, regime, valid_from",
        {"rels": seed_relations},
    ):
        writer.write(out, {"record_type": "place_relation", **_clean(row)})
    for row in _rows(
        con,
        f"SELECT mention_id, surface, context, source_ref, event_id,"
        f" {_ts('observed_at')} AS observed_at FROM mention ORDER BY mention_id",
    ):
        writer.write(out, {"record_type": "mention", **_clean(row)})
    for table, cols, order in (
        ("event_entity", "event_id, entity_id, role", "event_id, entity_id, role"),
        ("event_place", "event_id, place_id, role, weight, basis", "event_id, place_id, role"),
        ("event_topic", "event_id, topic_id, weight, method", "event_id, topic_id"),
    ):
        for row in _rows(
            con,
            f"SELECT {cols} FROM {table} x WHERE NOT EXISTS"
            f" (SELECT 1 FROM event e WHERE e.event_id = x.event_id) ORDER BY {order}",
        ):
            writer.write(out, {"record_type": table, **_clean(row)})


def _dump_cards(con: duckdb.DuckDBPyConnection, writer: _Writer, pack_id: str) -> None:
    for row in _rows(
        con,
        f"SELECT {CARD_COLUMNS} FROM card WHERE coalesce(pack, ?) = ?"
        " AND NOT list_contains(?, kind) AND body_path IS NULL ORDER BY card_id",
        [DEFAULT_PACK, pack_id, list(FILE_KINDS)],
    ):
        writer.write("events/_cards.jsonl", {"record_type": "card", **_card_meta(con, row)})


def _dump_series(con: duckdb.DuckDBPyConnection, writer: _Writer, params: dict[str, str]) -> None:
    cursor = con.execute(
        f"""WITH {EVENT_PACK}
        SELECT series_id, {_ts("ts")} AS ts, value FROM series s
        WHERE (regexp_extract(series_id, '^(.*):[^:]*$', 1) IN (SELECT entity_id FROM owned_entity
               WHERE entity_id IN (SELECT entity_id FROM entity_packs)))
           OR ($pack = $fallback AND regexp_extract(series_id, '^(.*):[^:]*$', 1) NOT IN
               (SELECT entity_id FROM entity_packs))
        ORDER BY series_id, s.ts""",
        params,
    )
    while batch := cursor.fetchmany(5000):
        for series_id, ts, value in batch:
            parts = series_id.split(":")
            name = _sanitize(parts[1]) if len(parts) > 2 else "series"
            writer.write(
                f"series/{name}.jsonl",
                {"record_type": "series", "series_id": series_id, "ts": ts, "value": value},
            )


# ---------- index rebuild ----------

DATA_TABLES = (
    "entity",
    "alias",
    "mention",
    "place_relation",
    "relation",
    "event",
    "event_entity",
    "event_place",
    "event_topic",
    "source_gap",
    "ingest_window",
    "series",
    "evidence",
    "session",
    "card",
    "card_place",
    "card_entity",
    "card_topic",
    "card_evidence",
    "import_log",
)


class _Sinks:
    """One NDJSON staging file per table, bulk-inserted with `INSERT OR IGNORE` (first wins)."""

    def __init__(self, con: duckdb.DuckDBPyConnection, tmp: Path) -> None:
        self.con = con
        self.tmp = tmp
        self.handles: dict[str, IO[str]] = {}
        self.entities: set[str] = set()

    def add(self, table: str, row: dict[str, Any]) -> None:
        # A parallel INSERT OR IGNORE does not keep the first of two rows with one key, so
        # entities (full rows from JSONL, name-only stubs from cards) are deduplicated here.
        if table == "entity":
            if row["entity_id"] in self.entities:
                return
            self.entities.add(row["entity_id"])
        if table not in self.handles:
            self.handles[table] = (self.tmp / f"{table}.ndjson").open("w", encoding="utf-8")
        self.handles[table].write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    def flush(self) -> None:
        for table, handle in self.handles.items():
            handle.close()
            cols = self.con.execute(
                "SELECT column_name, data_type, column_default FROM duckdb_columns()"
                " WHERE table_name = ? AND schema_name = 'main' ORDER BY column_index",
                [table],
            ).fetchall()
            spec = ", ".join(f"'{n}': '{'VARCHAR' if t == 'JSON' else t}'" for n, t, _ in cols)
            select = ", ".join(
                f'coalesce("{n}", {d})' if d is not None else f'"{n}"' for n, _, d in cols
            )
            names = ", ".join(f'"{n}"' for n, _, _ in cols)
            self.con.execute(
                f"INSERT OR IGNORE INTO {table} ({names}) SELECT {select} FROM read_json(?,"
                f" format = 'newline_delimited', columns = {{{spec}}})",
                [str(self.tmp / f"{table}.ndjson")],
            )
        self.handles = {}


EVENT_FIELDS = (
    "event_id", "event_type", "occurred_at", "time_precision", "effective_from", "effective_to",
    "observed_at", "revision", "superseded_by", "value", "unit", "currency", "value_usd",
    "value_kind", "derivation", "source", "source_url", "evidence_id", "producer", "title",
)  # fmt: skip


def _load_record(sinks: _Sinks, rec: dict[str, Any], where: str) -> str:
    kind = rec.get("record_type")
    if kind == "event":
        row = {k: rec.get(k) for k in EVENT_FIELDS}
        row["attrs"] = _json_text(rec.get("attrs"))
        sinks.add("event", row)
        eid = rec["event_id"]
        for item in rec.get("entities") or []:
            sinks.add("event_entity", {"event_id": eid, **item})
        for item in rec.get("places") or []:
            sinks.add("event_place", {"event_id": eid, **item})
        for item in rec.get("topics") or []:
            sinks.add("event_topic", {"event_id": eid, **item})
    elif kind in ("entity", "relation", "import_log"):
        row = {k: v for k, v in rec.items() if k != "record_type"}
        for key in ("attrs", "summary"):
            if key in row:
                row[key] = _json_text(row[key])
        sinks.add(kind, row)
    elif kind in (
        "alias", "mention", "place_relation", "ingest_window", "source_gap", "series",
        "event_entity", "event_place", "event_topic", "evidence",
    ):  # fmt: skip
        sinks.add(kind, {k: v for k, v in rec.items() if k != "record_type"})
    elif kind == "card":
        return "card"
    else:
        raise WorkspaceError(f"{where}: unknown record_type {kind!r}")
    return str(kind)


def _iter_jsonl(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    with path.open(encoding="utf-8") as handle:
        for n, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError as exc:
                raise WorkspaceError(f"{path}:{n}: bad JSON: {exc}") from exc
            if not isinstance(rec, dict):
                raise WorkspaceError(f"{path}:{n}: not a JSON object")
            yield n, rec


class _Verifier:
    """Offline evidence check against captured snapshots under the workspace."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.texts: dict[str, str | None] = {}
        self.checked = 0
        self.failed = 0

    def text(self, snapshot: str) -> str | None:
        if snapshot not in self.texts:
            path = (self.workspace / snapshot).resolve()
            root = (self.workspace / "evidence" / "sha256").resolve()
            if not path.is_relative_to(root) or not path.is_file():
                self.texts[snapshot] = None
            else:
                from region_atlas.dig import html_text  # dig imports pack; import lazily

                decoded = path.read_bytes().decode("utf-8", errors="replace")
                self.texts[snapshot] = (
                    html_text(decoded) if "<html" in decoded[:2000].lower() else decoded
                )
        return self.texts[snapshot]

    def row(self, item: dict[str, Any]) -> dict[str, Any]:
        """An evidence row from a card's evidence item. A recorded `verified` flag stands unless
        the snapshot exists and no longer contains the quotation."""
        quote = str(item.get("quote") or "")
        source_ref = str(item.get("source_ref") or item.get("source") or "")
        if not quote or not source_ref:
            raise WorkspaceError(f"evidence item needs source_ref and quote: {item!r}")
        start, end = item.get("start"), item.get("end")
        snapshot = item.get("snapshot_path")
        span = None
        found: bool | None = None
        if snapshot and (text := self.text(str(snapshot))) is not None:
            self.checked += 1
            span = locate(quote, text)
            found = span is not None
            if not found:
                self.failed += 1
        if start is None and end is None and span is not None:
            start, end = span
        recorded = item.get("verified")
        verified = bool(found) if recorded is None else bool(recorded) and found is not False
        return {
            "evidence_id": item.get("evidence_id") or evidence_id(source_ref, start, end, quote),
            "source_ref": source_ref,
            "start": start,
            "end": end,
            "quote": quote,
            "claim": item.get("claim"),
            "verified": verified,
            "snapshot_path": snapshot,
            "captured_at": item.get("captured_at"),
        }


def _str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.isoformat(sep=" ")
        return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f+00")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _normalize_places(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for item in raw or []:
        if isinstance(item, str) and item.strip():
            out.append({"place_id": item.strip(), "role": "subject"})
        elif isinstance(item, dict) and item.get("place_id"):
            out.append(
                {"place_id": str(item["place_id"]), "role": str(item.get("role") or "subject")}
            )
    return out


def _index_card(
    sinks: _Sinks,
    verifier: _Verifier,
    meta: dict[str, Any],
    *,
    pack_id: str,
    where: str,
    defaults: dict[str, Any] | None = None,
) -> str:
    meta = {**(defaults or {}), **{k: v for k, v in meta.items() if v is not None}}
    card_id = meta.get("card_id")
    if not card_id or not meta.get("kind") or not meta.get("title"):
        raise WorkspaceError(f"{where}: a card needs card_id, kind, and title")
    attrs = meta.get("attrs")
    if attrs is None and meta.get("summary") is not None:
        attrs = {"summary": meta["summary"]}
    sinks.add(
        "card",
        {
            "card_id": card_id,
            "kind": meta["kind"],
            "layer": meta.get("layer"),
            "title": meta["title"],
            "question": meta.get("question"),
            "question_key": meta.get("question_key"),
            "body_path": meta.get("body_path"),
            "pointer": meta.get("pointer"),
            "window_start": _str(meta.get("window_start")),
            "window_end": _str(meta.get("window_end")),
            "as_of": _str(meta.get("as_of")) or datetime.now(UTC).strftime(TS_FORMAT),
            "session_id": meta.get("session_id"),
            "supersedes": meta.get("supersedes"),
            "status": meta.get("status") or "active",
            "visibility": meta.get("visibility") or "public",
            "producer": meta.get("producer") or "cli",
            "attrs": _json_text(attrs),
            "pack": pack_id,
        },
    )
    for place in _normalize_places(meta.get("places")):
        sinks.add("card_place", {"card_id": card_id, **place})
    for ent in meta.get("entities") or []:
        if isinstance(ent, str):
            ent = {"entity_id": ent}
        eid = ent.get("entity_id")
        if not eid:
            continue
        sinks.add(
            "card_entity",
            {"card_id": card_id, "entity_id": eid, "role": ent.get("role") or "subject"},
        )
        if ent.get("name"):
            with contextlib.suppress(ValueError):
                sinks.add(
                    "entity",
                    {"entity_id": eid, "entity_type": split_id(eid)[0], "name": ent["name"]},
                )
    for topic in meta.get("topics") or []:
        sinks.add("card_topic", {"card_id": card_id, "topic_id": topic})
    for item in meta.get("evidence") or []:
        row = verifier.row(item)
        sinks.add("evidence", row)
        sinks.add("card_evidence", {"card_id": card_id, "evidence_id": row["evidence_id"]})
    return str(card_id)


# ---------- sessions ----------

SESSION_COLUMNS = (
    "session_id, parent_session_id, agent_session_id, trigger::VARCHAR AS trigger,"
    f" transcript_path, status, {_ts('started_at')} AS started_at,"
    f" {_ts('ended_at')} AS ended_at"
)


def write_session_file(workspace: Path, con: duckdb.DuckDBPyConnection, session_id: str) -> Path:
    """Write the session row to `sessions/<id>/session.json`, so a rebuild restores it exactly."""
    rows = _rows(con, f"SELECT {SESSION_COLUMNS} FROM session WHERE session_id = ?", [session_id])
    if not rows:
        raise WorkspaceError(f"no session {session_id}")
    _check_card_id(session_id)
    row = rows[0]
    row["trigger"] = _json_value(row["trigger"])
    path = workspace / "sessions" / session_id / "session.json"
    _atomic_write(path, json.dumps(_clean(row), ensure_ascii=False, indent=2) + "\n")
    return path


def _session_from_context(
    directory: Path, card_sessions: dict[str, str | None], session_cards: set[str]
) -> dict[str, Any] | None:
    """Best-effort session row from `context.json` for sessions without `session.json`."""
    path = directory / "context.json"
    try:
        context = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(context, dict):
        return None
    session_id = directory.name
    trigger = {k: v for k, v in context.items() if k not in ("resolved_agent", "stderr")}
    finished = "resolved_agent" in context
    started = path.stat().st_mtime
    transcript = directory / "transcript.jsonl"
    if transcript.is_file():
        with transcript.open(encoding="utf-8") as handle, contextlib.suppress(ValueError):
            first = json.loads(handle.readline() or "{}")
            if isinstance(first, dict) and isinstance(first.get("ts"), int | float):
                started = float(first["ts"])
    target = context.get("refresh") or context.get("resume")
    return {
        "session_id": session_id,
        "parent_session_id": card_sessions.get(target) if target else None,
        "agent_session_id": context.get("resolved_agent"),
        "trigger": json.dumps(trigger),
        "transcript_path": f"sessions/{session_id}/transcript.jsonl",
        "status": ("done" if session_id in session_cards else "failed") if finished else "running",
        "started_at": datetime.fromtimestamp(started, UTC).strftime(TS_FORMAT),
        "ended_at": datetime.fromtimestamp(path.stat().st_mtime, UTC).strftime(TS_FORMAT)
        if finished
        else None,
    }


def _load_sessions(sinks: _Sinks, workspace: Path, card_sessions: dict[str, str | None]) -> int:
    root = workspace / "sessions"
    if not root.is_dir():
        return 0
    session_cards = {s for s in card_sessions.values() if s}
    count = 0
    for directory in sorted(p for p in root.iterdir() if p.is_dir()):
        saved = directory / "session.json"
        row: dict[str, Any] | None
        if saved.is_file():
            row = read_view_meta(saved)
            row["trigger"] = _json_text(row.get("trigger"))
            row.setdefault("session_id", directory.name)
        else:
            row = _session_from_context(directory, card_sessions, session_cards)
        if row is not None:
            sinks.add("session", row)
            count += 1
    return count


# ---------- index rebuild ----------


def _overlay_cards(
    con: duckdb.DuckDBPyConnection,
    sinks: _Sinks,
    verifier: _Verifier,
    overlays: Iterable[Path],
    pack_id: str,
) -> tuple[int, int]:
    """Index place-tagged notes under read-only overlay directories as private `note` cards."""
    known = {
        r[0]
        for r in con.execute("SELECT entity_id FROM entity WHERE entity_type = 'place'").fetchall()
    }
    topics = {r[0] for r in con.execute("SELECT topic_id FROM topic").fetchall()}
    layer_ids = {r[0] for r in con.execute("SELECT layer FROM layer_def").fetchall()}
    roles = {"subject", "issuer", "target", "origin", "destination"}
    indexed = skipped = 0
    for base in overlays:
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.md")):
            parts = path.relative_to(base).parts[:-1]
            if any(p in OVERLAY_SKIP or p.startswith(".") for p in parts) or not path.is_file():
                continue
            try:
                meta, _ = parse_card_file(path)
            except (WorkspaceError, OSError, UnicodeDecodeError):
                skipped += 1
                continue
            places = [
                {"place_id": p["place_id"], "role": p["role"] if p["role"] in roles else "subject"}
                for p in _normalize_places(meta.get("places"))
                if p["place_id"] in known
            ]
            if not places:
                continue
            resolved = path.resolve()
            stamp = meta.get("modified") or meta.get("updated")
            if isinstance(stamp, datetime):
                as_of: Any = stamp
            elif isinstance(stamp, date):
                as_of = datetime(stamp.year, stamp.month, stamp.day, tzinfo=UTC)
            else:
                as_of = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            tags = meta.get("tags")
            raw_topics = meta.get("topics") or []
            title = meta.get("title")
            attrs = {
                "path": str(resolved),
                "tags": [tags] if isinstance(tags, str) else tags,
                "summary": meta.get("summary") or meta.get("description"),
            }
            _index_card(
                sinks,
                verifier,
                {
                    "card_id": "note:" + hashlib.sha256(str(resolved).encode()).hexdigest()[:24],
                    "kind": "note",
                    "layer": meta.get("layer") if meta.get("layer") in layer_ids else None,
                    "title": title if isinstance(title, str) and title.strip() else path.stem,
                    "pointer": str(resolved),
                    "as_of": as_of,
                    "visibility": "private",
                    "producer": "vault-overlay",
                    "places": places,
                    "topics": [
                        t
                        for t in ([raw_topics] if isinstance(raw_topics, str) else raw_topics)
                        if t in topics
                    ],
                    "attrs": {k: v for k, v in attrs.items() if v is not None},
                },
                pack_id=pack_id,
                where=str(path),
            )
            indexed += 1
    return indexed, skipped


def _table_counts(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    tables = (
        "layer_def", "event_type", "metric_def", "topic", "topic_map", *DATA_TABLES, "metric",
    )  # fmt: skip
    out = {}
    for table in tables:
        row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
        out[table] = int(row[0]) if row else 0
    return out


def _build_store(
    db_path: Path,
    workspace: Path,
    root: Path,
    overlays: Iterable[Path],
    default_pack: str,
) -> dict[str, Any]:
    staging = Path(tempfile.mkdtemp(prefix=".index-", dir=workspace))
    con = duckdb.connect(str(db_path))
    try:
        con.execute(schema_sql())
        load_registries(con, root)
        sinks = _Sinks(con, staging)
        verifier = _Verifier(workspace)
        packs: dict[str, dict[str, int]] = {}
        pointer_cards: list[tuple[str, dict[str, Any], str]] = []
        dirs = [p.parent for p in pack_files(root)]
        for pack_dir in dirs:
            stats = packs.setdefault(pack_dir.name, {})
            for sub in ("events", "series"):
                for path in sorted((pack_dir / sub).glob("*.jsonl")):
                    for n, rec in _iter_jsonl(path):
                        kind = _load_record(sinks, rec, f"{path}:{n}")
                        if kind == "card":
                            pointer_cards.append((pack_dir.name, rec, f"{path}:{n}"))
                        stats[kind] = stats.get(kind, 0) + 1
        seen: dict[str, str] = {}
        card_sessions: dict[str, str | None] = {}

        def index(pack_id: str, meta: dict[str, Any], where: str, **defaults: Any) -> None:
            meta = {k: v for k, v in meta.items() if k != "record_type"}
            for key, value in defaults.items():
                meta.setdefault(key, value)
            card_id = str(meta.get("card_id"))
            if card_id in seen:
                raise WorkspaceError(f"card {card_id} appears in both {seen[card_id]} and {where}")
            seen[card_id] = where
            card_sessions[card_id] = meta.get("session_id")
            _index_card(sinks, verifier, meta, pack_id=pack_id, where=where)

        sinks.flush()  # full entity rows land before cards add name-only stubs
        for pack_id, rec, where in pointer_cards:
            index(pack_id, rec, where)
        slugs: dict[str, str] = {}
        skipped: list[str] = []
        for pack_dir in dirs:
            pack_id = pack_dir.name
            stats = packs[pack_id]
            for path in sorted((pack_dir / "cards").glob("*.md")):
                meta, _ = parse_card_file(path)
                if not meta:
                    skipped.append(str(path))
                    continue
                index(
                    pack_id,
                    meta,
                    str(path),
                    card_id=path.stem,
                    kind="dig",
                    body_path=f"cards/{path.name}",
                )
                stats["cards"] = stats.get("cards", 0) + 1
            views = pack_dir / "views"
            for view_dir in (
                sorted(p for p in views.iterdir() if p.is_dir()) if views.is_dir() else []
            ):
                slug = view_dir.name
                metas = sorted(view_dir.glob("*.meta.json"))
                if not metas and (view_dir / "meta.json").is_file():
                    metas = [view_dir / "meta.json"]
                if not metas:
                    skipped.append(str(view_dir))
                    continue
                if slug in slugs and slugs[slug] != pack_id:
                    raise WorkspaceError(
                        f"view slug {slug!r} is registered by both pack {slugs[slug]!r} and {pack_id!r}"
                    )
                slugs[slug] = pack_id
                for path in metas:
                    index(
                        pack_id,
                        read_view_meta(path),
                        str(path),
                        kind="view",
                        pointer=f"/views/{slug}",
                    )
                    stats["views"] = stats.get("views", 0) + 1
        sinks.flush()
        notes, notes_skipped = _overlay_cards(con, sinks, verifier, overlays, default_pack)
        sessions = _load_sessions(sinks, workspace, card_sessions)
        sinks.flush()
        built = metrics.build(con)
        return {
            "packs_dir": str(root),
            "packs": packs,
            "tables": _table_counts(con),
            "metrics": built,
            "sessions": sessions,
            "notes": notes,
            "notes_skipped": notes_skipped,
            "evidence_checked": verifier.checked,
            "evidence_not_found": verifier.failed,
            "skipped": skipped,
        }
    finally:
        con.close()
        shutil.rmtree(staging, ignore_errors=True)


def _wal(path: Path) -> Path:
    return path.with_name(path.name + ".wal")


def _replace_store(built: Path, target: Path) -> None:
    _wal(target).unlink(missing_ok=True)
    os.replace(built, target)


def rebuild_index(
    workspace: Path,
    *,
    packs_root: Path | None = None,
    vault_overlays: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """Recreate `store.duckdb` from scratch out of the packs, sessions, and overlays.

    The new store is built beside the old one and swapped in only when complete.
    """
    config = load_config(workspace)
    root = packs_root if packs_root is not None else config.packs_dir
    overlays = config.vault_overlays if vault_overlays is None else vault_overlays
    for sub in WORKSPACE_DIRS:
        (workspace / sub).mkdir(parents=True, exist_ok=True)
    materialize_seed(root)
    built = workspace / f".store.rebuild-{os.getpid()}.duckdb"
    built.unlink(missing_ok=True)
    try:
        summary = _build_store(built, workspace, root, overlays, config.default_pack)
        _replace_store(built, store_path(workspace))
    finally:
        built.unlink(missing_ok=True)
        _wal(built).unlink(missing_ok=True)
    summary["store"] = str(store_path(workspace))
    return summary


# ---------- legacy migration ----------

PARITY_EXCLUDE = {("entity", "created_at"), ("card", "pack")}
METRIC_KEYS = (
    "scope_id",
    "topic_id",
    "period_start",
    "grain",
    "metric_id",
    "counting",
    "direction",
)


def _columns(con: duckdb.DuckDBPyConnection, database: str, table: str) -> dict[str, str]:
    return dict(
        con.execute(
            "SELECT column_name, data_type FROM duckdb_columns()"
            " WHERE database_name = ? AND schema_name = 'main' AND table_name = ?"
            " ORDER BY column_index",
            [database, table],
        ).fetchall()
    )


def parity(new_db: Path, old_db: Path) -> list[str]:
    """Differences between two stores across every domain table and the metric table."""
    con = duckdb.connect(str(new_db), read_only=True)
    try:
        con.execute(f"ATTACH '{str(old_db).replace(chr(39), chr(39) * 2)}' AS old (READ_ONLY)")
        row = con.execute("SELECT current_database()").fetchone()
        main = str(row[0]) if row else "main"
        diffs: list[str] = []
        for table in DATA_TABLES:
            new_cols, old_cols = _columns(con, main, table), _columns(con, "old", table)
            if not old_cols:
                continue
            cols = [c for c in new_cols if c in old_cols and (table, c) not in PARITY_EXCLUDE]
            sel = ", ".join(f'"{c}"::VARCHAR' if new_cols[c] == "JSON" else f'"{c}"' for c in cols)
            counts = [
                int(r[0])
                for db in ("old", main)
                if (r := con.execute(f'SELECT count(*) FROM "{db}".main.{table}').fetchone())
            ]
            if counts[0] != counts[1]:
                diffs.append(f"{table}: {counts[0]} rows before, {counts[1]} after")
            for a, b, label in (("old", main, "missing"), (main, "old", "extra")):
                found = con.execute(
                    f'SELECT count(*) FROM (SELECT {sel} FROM "{a}".main.{table}'
                    f' EXCEPT SELECT {sel} FROM "{b}".main.{table})'
                ).fetchone()
                if found and found[0]:
                    diffs.append(f"{table}: {found[0]} rows {label} after rebuild")
        keys = " AND ".join(f"n.{k} = o.{k}" for k in METRIC_KEYS)
        found = con.execute(
            f"""SELECT count(*) FROM "{main}".main.metric n FULL JOIN old.main.metric o ON {keys}
            WHERE n.value IS NULL OR o.value IS NULL OR n.coverage <> o.coverage
               OR abs(n.value - o.value) > 1e-6 * greatest(1.0, abs(o.value))"""
        ).fetchone()
        if found and found[0]:
            diffs.append(f"metric: {found[0]} rows differ after rebuild")
        return diffs
    finally:
        con.close()


def _legacy_body(workspace: Path, pack_dir: Path, meta: dict[str, Any]) -> str:
    rel = meta.get("body_path") or f"cards/{meta['card_id']}.md"
    legacy = (workspace / rel).resolve()
    if legacy.is_relative_to((workspace / "cards").resolve()) and legacy.is_file():
        return legacy.read_text(encoding="utf-8")
    current = pack_dir / "cards" / f"{meta['card_id']}.md"
    return parse_card_file(current)[1] if current.is_file() else ""


def _view_slug(meta: dict[str, Any]) -> str:
    attrs = meta.get("attrs")
    slug = attrs.get("slug") if isinstance(attrs, dict) else None
    if not slug and isinstance(attrs, str):
        with contextlib.suppress(ValueError):
            slug = json.loads(attrs).get("slug")
    slug = slug or str(meta.get("pointer") or "").removeprefix("/views/")
    if not _safe_name(slug):
        raise WorkspaceError(f"view card {meta['card_id']} has no usable slug")
    return slug


def migrate_workspace(
    workspace: Path, *, target_packs_root: Path | None = None, prune_legacy: bool = False
) -> dict[str, Any]:
    """Move a legacy workspace (cards, views, and events only in `store.duckdb`) into packs.

    Writes `places.toml` and the default pack under the target, hydrates every dig card into
    `cards/<id>.md` with frontmatter, copies `views/<slug>/` and writes `.meta.json` for every
    view revision, writes `sessions/<id>/session.json`, exports events, entities, series, and
    pointer cards, rebuilds a store from the files alone, and swaps it in only when every
    domain table and metric matches the old store. `prune_legacy` then removes the legacy
    `cards/`, `views/`, and `opinion/` directories from the workspace.
    """
    legacy_store = store_path(workspace)
    if not legacy_store.is_file():
        raise WorkspaceError(f"no store at {legacy_store}")
    config = load_config(workspace)
    root = target_packs_root if target_packs_root is not None else config.packs_dir
    materialize_seed(root)
    pack_id, pack_dir = resolve_pack_dir(workspace, None, packs_root=root)
    if not (pack_dir / "pack.toml").is_file():
        raise WorkspaceError(f"default pack {pack_id!r} is not mounted under {root}")
    for sub in WORKSPACE_DIRS:
        (workspace / sub).mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".migrate-", dir=workspace))
    result: dict[str, Any] = {"packs_dir": str(root), "pack": pack_id}
    try:
        work = tmp / "legacy.duckdb"
        shutil.copy2(legacy_store, work)
        if _wal(legacy_store).is_file():
            shutil.copy2(_wal(legacy_store), _wal(work))
        con = duckdb.connect(str(work))
        try:
            con.execute(schema_sql())
            load_registries(con, root)
            con.execute("UPDATE card SET pack = ?", [pack_id])
            cards = 0
            for (card_id,) in con.execute(
                "SELECT card_id FROM card WHERE NOT list_contains(?, kind)"
                " AND (kind = 'dig' OR body_path IS NOT NULL) ORDER BY card_id",
                [["view", "note"]],
            ).fetchall():
                meta = card_meta(con, card_id)
                write_card_file(pack_dir, meta, _legacy_body(workspace, pack_dir, meta))
                cards += 1
            legacy_views = workspace / "views"
            if legacy_views.is_dir():
                for src in sorted(p for p in legacy_views.iterdir() if p.is_dir()):
                    shutil.copytree(src, pack_dir / "views" / src.name, dirs_exist_ok=True)
            revisions = 0
            active: dict[str, tuple[str, dict[str, Any]]] = {}
            for card_id, superseded in con.execute(
                "SELECT card_id, EXISTS (SELECT 1 FROM card n WHERE n.supersedes = c.card_id)"
                " FROM card c WHERE kind = 'view' ORDER BY as_of, card_id"
            ).fetchall():
                meta = card_meta(con, card_id)
                slug = _view_slug(meta)
                write_view_meta(pack_dir / "views" / slug, card_id, meta)
                revisions += 1
                if not superseded:
                    active[slug] = (card_id, meta)
            for slug, (card_id, meta) in active.items():
                write_view_meta(pack_dir / "views" / slug, card_id, meta)
            sessions = 0
            for (session_id,) in con.execute(
                "SELECT session_id FROM session ORDER BY 1"
            ).fetchall():
                write_session_file(workspace, con, session_id)
                sessions += 1
            result.update(
                cards=cards,
                view_revisions=revisions,
                views=len(active),
                sessions=sessions,
                exported=dump_pack_events(con, pack_dir),
            )
        finally:
            con.close()
        built = tmp / "store.duckdb"
        result["index"] = _build_store(built, workspace, root, (), config.default_pack)
        diffs = parity(built, legacy_store)
        if diffs:
            raise WorkspaceError(
                "migration parity check failed; the old store is unchanged: " + "; ".join(diffs)
            )
        _replace_store(built, legacy_store)
        result["parity"] = "ok"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    pruned = []
    if prune_legacy:
        for name in ("cards", "views", "opinion"):
            path = workspace / name
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
            else:
                continue
            pruned.append(name)
    result["pruned"] = pruned
    return result
