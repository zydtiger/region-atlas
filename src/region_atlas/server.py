"""Local HTTP server: static front end plus a JSON API over the store.

Each request opens and closes its own DuckDB connection, so CLI ingest jobs can write between
requests. A process-wide lock serializes store access inside the server.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import duckdb

from region_atlas import api, dig, store
from region_atlas.store import store_path

STATIC_TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
}


def parse_view(query: dict[str, list[str]], con: duckdb.DuckDBPyConnection) -> api.View:
    def one(key: str, default: str | None = None) -> str | None:
        return query.get(key, [default])[0]

    default_layer = api.default_layer(con)
    layer = one("layer", default_layer) or default_layer
    api.require_layer(con, layer)
    defaults = api.layer_windows(con)[layer]
    bbox = tuple(float(x) for x in (one("bbox") or "-180,-85,180,85").split(","))
    if len(bbox) != 4:
        raise ValueError("bbox needs west,south,east,north")
    return api.View(
        layer=layer,
        start=date.fromisoformat(one("start") or defaults["start"]),
        end=date.fromisoformat(one("end") or defaults["end"]),
        topic=one("topic") or api.ALL_TOPICS,
        zoom=float(one("zoom") or 2),
        bbox=bbox,  # type: ignore[arg-type]
        bloc=one("bloc") or None,
    )


class Handler(BaseHTTPRequestHandler):
    app: dig.Broker
    routes: dict[str, Callable[[Handler, dict[str, list[str]]], None]] = {}
    posts: dict[str, Callable[[Handler, dict[str, Any]], None]] = {}

    def local_host(self) -> bool:
        """Refuse requests whose Host is not this machine, which defeats DNS rebinding."""
        port = self.server.server_address[1]  # type: ignore[index]
        allowed = {f"{h}:{port}" for h in ("127.0.0.1", "localhost", "[::1]")}
        if self.headers.get("Host") in allowed:
            return True
        self.send_json({"error": "unexpected Host"}, HTTPStatus.FORBIDDEN)
        return False

    def do_POST(self) -> None:  # noqa: N802
        if not self.local_host():
            return
        url = urlparse(self.path)
        handler = self.posts.get(url.path)
        if handler is None:
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        if self.headers.get("Origin") not in (None, f"http://{self.headers.get('Host')}"):
            return self.send_json({"error": "cross-origin request refused"}, HTTPStatus.FORBIDDEN)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            handler(self, body)
        except (ValueError, KeyError, TypeError) as exc:  # malformed body: answer, never drop
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, default=str, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if not self.local_host():
            return
        url = urlparse(self.path)
        query = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                return self.send_static("index.html")
            if url.path.startswith("/static/"):
                return self.send_static(url.path.removeprefix("/static/"))
            if url.path.startswith("/views/"):
                return self.send_view(url.path.removeprefix("/views/"))
            route = self.routes.get(url.path)
            if route is None:
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            route(self, query)
        except (ValueError, KeyError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def send_static(self, name: str) -> None:
        web = resources.files("region_atlas.web")
        if "/" in name or name.startswith("."):
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        resource = web.joinpath(name)
        if not resource.is_file():
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        body = resource.read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type", STATIC_TYPES.get(Path(name).suffix, "application/octet-stream")
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_view(self, raw_slug: str) -> None:
        slug = raw_slug.removesuffix("/")
        filename, mime = "index.html", "text/html"
        for suffix, name, content_type in (
            (".md", "index.md", "text/markdown"),
            (".json", "data.json", "application/json"),
        ):
            if raw_slug.endswith(suffix):
                slug = raw_slug.removesuffix(suffix)
                filename, mime = name, content_type
                break
        if not dig.SLUG_RE.fullmatch(slug):
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        pack_name: str | None = None
        with self.app.db() as con:
            row = con.execute(
                "SELECT pack FROM card"
                " WHERE kind = 'view' AND attrs->>'slug' = ?"
                "   AND NOT EXISTS (SELECT 1 FROM card n WHERE n.supersedes = card.card_id)"
                " ORDER BY as_of DESC LIMIT 1",
                [slug],
            ).fetchone()
            if row and row[0]:
                pack_name = str(row[0])
        roots: list[Path] = []
        if pack_name:
            packs_root = store.packs_dir(self.app.workspace).resolve()
            pack_dir = (packs_root / pack_name).resolve()
            if pack_dir.is_relative_to(packs_root):
                roots.append((pack_dir / "views").resolve())
        roots.append((self.app.workspace / "views").resolve())
        target: Path | None = None
        for views_root in roots:
            candidate = views_root / slug / filename
            resolved = candidate.resolve()
            if resolved.is_relative_to(views_root) and resolved.is_file():
                target = resolved
                break
            if candidate.is_symlink():
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        if target is None:
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        try:
            body = target.read_bytes()
        except FileNotFoundError:
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        self.send_response(200)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        # Opaque sandbox origin: interactive scripts and CDN styles run, while same-origin
        # access to `/api/*` on the parent localhost server is blocked.
        self.send_header(
            "Content-Security-Policy",
            "sandbox allow-scripts allow-downloads; default-src 'self' https: data: blob: 'unsafe-inline'",
        )
        self.end_headers()
        self.wfile.write(body)


def post(path: str) -> Callable[[Callable[[Handler, dict[str, Any]], None]], Any]:
    def register(fn: Callable[[Handler, dict[str, Any]], None]) -> Any:
        Handler.posts[path] = fn
        return fn

    return register


def route(path: str) -> Callable[[Callable[[Handler, dict[str, list[str]]], None]], Any]:
    def register(fn: Callable[[Handler, dict[str, list[str]]], None]) -> Any:
        Handler.routes[path] = fn
        return fn

    return register


@route("/api/meta")
def get_meta(handler: Handler, query: dict[str, list[str]]) -> None:
    with handler.app.db() as con:
        # Ancestors let the page narrow the stream to a clicked country and the hubs inside it.
        places = [
            {**p, "ancestors": sorted(api.ancestors(con, [p["place_id"]], date.today()))}
            for p in api.places(con)
        ]
        handler.send_json(
            {
                **api.meta(con),
                "places": places,
                "vault": handler.app.vault is not None,
                "agents": dig.agent_catalog(),
            }
        )


@route("/api/map")
def get_map(handler: Handler, query: dict[str, list[str]]) -> None:
    with handler.app.db() as con:
        handler.send_json(api.map_layer(con, parse_view(query, con)))


@route("/api/cards")
def get_cards(handler: Handler, query: dict[str, list[str]]) -> None:
    with handler.app.db() as con:
        view = parse_view(query, con)
        handler.send_json(
            {
                "cards": api.cards(con, view),
                "unplaced": api.unplaced_cards(con, view, limit=0)["count"],
            }
        )


@route("/api/unplaced")
def get_unplaced(handler: Handler, query: dict[str, list[str]]) -> None:
    q = query.get("q", [""])[0].strip()[:200]
    with handler.app.db() as con:
        handler.send_json(api.unplaced_cards(con, parse_view(query, con), q))


def _scope(query: dict[str, list[str]]) -> api.Scope:
    def one(key: str) -> str | None:
        return query.get(key, [""])[0] or None

    return api.Scope(
        place=one("place"), corridor=one("corridor"), metric=one("metric"), entity=one("entity")
    )


@route("/api/events")
def get_events(handler: Handler, query: dict[str, list[str]]) -> None:
    def day(key: str) -> date | None:
        value = query.get(key, [""])[0]
        return date.fromisoformat(value) if value else None

    with handler.app.db() as con:
        handler.send_json(
            api.events(
                con,
                parse_view(query, con),
                _scope(query),
                start=day("from"),
                end=day("to"),
                offset=max(0, int(query.get("offset", ["0"])[0])),
                limit=min(200, max(1, int(query.get("limit", ["50"])[0]))),
            )
        )


@route("/api/profile")
def get_profile(handler: Handler, query: dict[str, list[str]]) -> None:
    with handler.app.db() as con:
        handler.send_json(api.profile(con, parse_view(query, con), query["place"][0]))


@route("/api/views")
def get_views(handler: Handler, query: dict[str, list[str]]) -> None:
    with handler.app.db() as con:
        handler.send_json({"views": dig.list_views(con, query.get("q", [""])[0])})


@route("/api/sessions")
def get_sessions(handler: Handler, query: dict[str, list[str]]) -> None:
    q = query.get("q", [""])[0].strip()[:200]
    with handler.app.db() as con:
        handler.send_json(api.sessions(con, q))


@route("/api/card-body")
def get_card_body(handler: Handler, query: dict[str, list[str]]) -> None:
    card_id = query["card_id"][0]
    with handler.app.db() as con:
        rows = api._rows(
            con,
            "SELECT card_id, kind, body_path, pointer, pack, attrs FROM card WHERE card_id = ?",
            [card_id],
        )
    if not rows:
        return handler.send_json({"error": "no body"}, HTTPStatus.NOT_FOUND)
    card = rows[0]
    card["attrs"] = json.loads(card["attrs"]) if card.get("attrs") else {}
    if card["kind"] not in ("view", "note") and not card.get("body_path"):
        return handler.send_json({"error": "no body"}, HTTPStatus.NOT_FOUND)
    markdown = api.card_body(handler.app.workspace, card)
    if markdown is None:
        return handler.send_json({"error": "no body"}, HTTPStatus.NOT_FOUND)
    handler.send_json({"card_id": card_id, "markdown": markdown})


@route("/api/timeline")
def get_timeline(handler: Handler, query: dict[str, list[str]]) -> None:
    handler.send_json(dig.card_timeline(handler.app, query["card_id"][0]))


@post("/api/dig/lookup")
def post_lookup(handler: Handler, body: dict[str, Any]) -> None:
    trigger = dig.Trigger.from_json(body)
    with handler.app.db() as con:
        api.require_layer(con, trigger.layer)
    handler.send_json({"question_key": trigger.key(), "cards": dig.lookup(handler.app, trigger)})


@post("/api/dig")
def post_dig(handler: Handler, body: dict[str, Any]) -> None:
    """Stream a dig session as server-sent events: step, text, summary, card, error."""
    trigger = dig.Trigger.from_json(body["trigger"])
    agent = str(body.get("agent") or dig.DEFAULT_AGENT)
    effort = body.get("effort")
    if effort is not None and not isinstance(effort, str):
        raise ValueError("effort must be a string")
    pack_name = body.get("pack")
    if pack_name is not None and (not isinstance(pack_name, str) or not pack_name.strip()):
        raise ValueError("pack must be a non-empty string")
    with handler.app.db() as con:
        api.require_layer(con, trigger.layer)
    dig.build_agent_command(agent, effort)  # validate before opening the SSE stream
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()

    def emit(event: str, data: dict[str, Any]) -> None:
        payload = json.dumps(data, default=str, ensure_ascii=False)
        try:
            handler.wfile.write(f"event: {event}\ndata: {payload}\n\n".encode())
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser left; the session still finishes and stores its card

    try:
        dig.run(
            handler.app,
            trigger,
            emit,
            refresh=body.get("refresh"),
            resume=body.get("resume"),
            agent=agent,
            effort=effort,
            pack=pack_name.strip() if isinstance(pack_name, str) else None,
        )
    except Exception as exc:  # the stream must end with an event the page can show
        emit("error", {"message": f"{type(exc).__name__}: {exc}"})
    handler.close_connection = True


@post("/api/export")
def post_export(handler: Handler, body: dict[str, Any]) -> None:
    path = dig.export_card(handler.app, body["card_id"])
    handler.send_json({"path": str(path)})


def serve(
    workspace: Path, host: str, port: int, vault: Path | None, export_dir: Path | None
) -> None:
    if not store_path(workspace).exists():
        raise FileNotFoundError(f"no store at {store_path(workspace)}")
    Handler.app = dig.Broker(workspace, vault=vault, export_dir=export_dir)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"region-atlas serving {workspace} at http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
