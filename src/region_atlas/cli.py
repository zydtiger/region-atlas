"""Command-line interface for region-atlas."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Any, NoReturn

import duckdb
import typer

from region_atlas import api, dig
from region_atlas import metrics as metric_build
from region_atlas import pack as pack_mod
from region_atlas.ingest import digest, formd, grants, markets, openalex, policy, talent
from region_atlas.store import WorkspaceError, connect, data_dir, init_workspace, load_env

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Monitor regional activity in AI and biomedical research on a map.",
)
ingest_app = typer.Typer(help="Ingest sources into the store. Every job is idempotent.")
metrics_app = typer.Typer(help="Build and query metrics.")
card_app = typer.Typer(help="Emit, inspect, and export evidence-backed cards.")
view_app = typer.Typer(help="Register and list standalone interactive HTML views.")
app.add_typer(ingest_app, name="ingest")
app.add_typer(metrics_app, name="metrics")
app.add_typer(card_app, name="card")
app.add_typer(view_app, name="view")

Since = Annotated[str, typer.Option("--since", help="First day, YYYY-MM-DD.")]
Until = Annotated[str, typer.Option("--until", help="Last day, YYYY-MM-DD.")]
PackOpt = Annotated[
    str | None, typer.Option("--pack", help="Domain pack ID (default: configured default_pack).")
]
NEEDS_ENV = {"ingest", "refresh"}


@dataclass(frozen=True)
class Context:
    workspace: Path
    as_json: bool


@app.callback()
def main(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")] = False,
) -> None:
    ctx.obj = Context(workspace=data_dir().resolve(), as_json=as_json)
    # Ingest credentials; non-ingest and session-facing commands skip them so dig sessions never inherit them.
    if ctx.invoked_subcommand in NEEDS_ENV:
        try:
            load_env()
        except WorkspaceError as exc:
            fail(str(exc))


def emit(ctx: typer.Context, payload: Any, text: str) -> None:
    obj: Context = ctx.obj
    if obj.as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        typer.echo(text)


def fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


@app.command()
def init(ctx: typer.Context) -> None:
    """Create or upgrade the workspace and reload registries."""
    obj: Context = ctx.obj
    try:
        counts = init_workspace(obj.workspace)
    except WorkspaceError as exc:
        fail(str(exc))
    lines = [f"workspace ready: {obj.workspace}"] + [f"  {k}: {v}" for k, v in counts.items()]
    emit(ctx, {"workspace": str(obj.workspace), "counts": counts}, "\n".join(lines))


@app.command("index")
def index_cmd(ctx: typer.Context) -> None:
    """Rebuild store.duckdb from self-contained pack files and configured vault overlays."""
    obj: Context = ctx.obj
    try:
        counts = pack_mod.rebuild_index(obj.workspace)
    except (OSError, WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    lines = [f"index rebuilt: {obj.workspace}"] + [f"  {k}: {v}" for k, v in counts.items()]
    emit(ctx, counts, "\n".join(lines))


@app.command("migrate")
def migrate_cmd(
    ctx: typer.Context,
    target: Annotated[
        Path | None,
        typer.Option(
            "--target", help="Target packs root directory (defaults to configured packs_dir)."
        ),
    ] = None,
    prune_legacy: Annotated[
        bool,
        typer.Option(
            "--prune-legacy",
            help="Remove legacy workspace cards/, views/, and opinion/ after parity verification.",
        ),
    ] = False,
) -> None:
    """Migrate a legacy workspace into self-contained pack files and verify parity."""
    obj: Context = ctx.obj
    try:
        report = pack_mod.migrate_workspace(
            obj.workspace,
            target_packs_root=target.expanduser() if target else None,
            prune_legacy=prune_legacy,
        )
    except (OSError, WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    lines = [f"migrated: {obj.workspace}"] + [f"  {k}: {v}" for k, v in report.items()]
    emit(ctx, report, "\n".join(lines))


def _dump_pack(
    workspace: Path, con: duckdb.DuckDBPyConnection, pack_name: str | None
) -> dict[str, int]:
    _, pack_dir = pack_mod.resolve_pack_dir(workspace, pack_name)
    return pack_mod.dump_pack_events(con, pack_dir)


def _window(since: str, until: str) -> tuple[date, date]:
    try:
        start, end = date.fromisoformat(since), date.fromisoformat(until)
    except ValueError as exc:
        fail(str(exc))
    if end < start:
        fail("--until is before --since")
    return start, end


def _receipt(ctx: typer.Context, receipt: object) -> None:
    payload = asdict(receipt)  # type: ignore[call-overload]
    emit(ctx, payload, "\n".join(f"{k}: {v}" for k, v in payload.items()))


@ingest_app.command("openalex")
def ingest_openalex(
    ctx: typer.Context,
    since: Since,
    until: Until,
    hub: Annotated[list[str] | None, typer.Option("--hub", help="Limit to a hub place ID.")] = None,
    refresh_institutions: Annotated[
        bool,
        typer.Option(
            "--refresh-institutions", help="Re-fetch OpenAlex institution-to-hub mappings."
        ),
    ] = False,
    pack: PackOpt = None,
) -> None:
    """Works published by institutions in the seed hubs."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        receipt = openalex.ingest_works(
            con, start, end, hub_ids=hub, force_institutions=refresh_institutions
        )
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("nih")
def ingest_nih(ctx: typer.Context, since: Since, until: Until, pack: PackOpt = None) -> None:
    """NIH RePORTER awards by award notice date."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        receipt = grants.ingest_nih(con, start, end)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("nsf")
def ingest_nsf(ctx: typer.Context, since: Since, until: Until, pack: PackOpt = None) -> None:
    """NSF awards by award date."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        receipt = grants.ingest_nsf(con, start, end)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("form-d")
def ingest_form_d(ctx: typer.Context, since: Since, until: Until, pack: PackOpt = None) -> None:
    """SEC Form D filings by issuers in the seed hubs (set SEC_USER_AGENT to enrich)."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        receipt = formd.ingest_form_d(con, start, end)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("federal-register")
def ingest_federal_register(
    ctx: typer.Context,
    until: Annotated[str | None, typer.Option("--until", help="Last day; default today.")] = None,
    pack: PackOpt = None,
) -> None:
    """Watched Federal Register rules, one instrument per RIN, from each watch's start date."""
    end = date.fromisoformat(until) if until else date.today()
    with connect(ctx.obj.workspace) as con:
        receipt = policy.ingest_federal_register(con, end)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("eur-lex")
def ingest_eur_lex(ctx: typer.Context, pack: PackOpt = None) -> None:
    """Stage dates of the watched EU acts and their proposals."""
    with connect(ctx.obj.workspace) as con:
        receipt = policy.ingest_eur_lex(con)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("csl")
def ingest_csl(ctx: typer.Context, pack: PackOpt = None) -> None:
    """Entity List additions whose address lies in a seed hub."""
    with connect(ctx.obj.workspace) as con:
        receipt = policy.ingest_csl(con)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("polymarket")
def ingest_polymarket(ctx: typer.Context, pack: PackOpt = None) -> None:
    """Daily prices of the watched prediction-market contracts."""
    with connect(ctx.obj.workspace) as con:
        receipt = markets.ingest_polymarket(con)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("talent")
def ingest_talent(
    ctx: typer.Context,
    max_authors: Annotated[int, typer.Option("--max-authors")] = 3000,
    pack: PackOpt = None,
) -> None:
    """Affiliation histories of the most active hub authors, and the moves they imply."""
    with connect(ctx.obj.workspace) as con:
        receipt = talent.ingest_talent(con, max_authors)
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@ingest_app.command("digest")
def ingest_digest(
    ctx: typer.Context,
    runs_dir: Annotated[Path, typer.Option("--runs-dir", help="research-digest runs directory.")],
    pack: PackOpt = None,
) -> None:
    """Scan research-digest runs; each run is imported once."""
    if not runs_dir.is_dir():
        fail(f"not a directory: {runs_dir}")
    with connect(ctx.obj.workspace) as con:
        receipt = digest.scan(con, runs_dir.expanduser())
        _dump_pack(ctx.obj.workspace, con, pack)
        _receipt(ctx, receipt)


@metrics_app.command("build")
def metrics_build(ctx: typer.Context) -> None:
    """Rebuild all metrics from events."""
    with connect(ctx.obj.workspace) as con:
        counts = metric_build.build(con)
    emit(ctx, counts, "\n".join(f"{k}: {v} rows" for k, v in counts.items()))


@metrics_app.command("query")
def metrics_query(
    ctx: typer.Context,
    metric: Annotated[str, typer.Option("--metric")],
    grain: Annotated[str, typer.Option("--grain")] = "week",
    counting: Annotated[str, typer.Option("--counting")] = "fractional",
    scope: Annotated[list[str] | None, typer.Option("--scope")] = None,
    topic: Annotated[list[str] | None, typer.Option("--topic")] = None,
    since: Annotated[str | None, typer.Option("--since")] = None,
    until: Annotated[str | None, typer.Option("--until")] = None,
) -> None:
    """Print metric rows."""
    with connect(ctx.obj.workspace, read_only=True) as con:
        rows = metric_build.query(
            con,
            metric_id=metric,
            grain=grain,
            counting=counting,
            scopes=scope,
            topics=topic,
            start=since,
            end=until,
        )
    text = "\n".join(
        f"{r['period_start']}  {r['scope_name']:<16} {r['topic_id']:<32} {r['direction']}"
        f"{r['value']:>10.2f}  {'' if r['coverage'] == 'complete' else 'GAP'}"
        for r in rows
    )
    emit(ctx, rows, text or "no rows")


@app.command()
def refresh(
    ctx: typer.Context,
    refresh_institutions: Annotated[
        bool,
        typer.Option(
            "--refresh-institutions", help="Re-fetch OpenAlex institution-to-hub mappings."
        ),
    ] = False,
    days: Annotated[int, typer.Option("--days", help="Trailing window for dated sources.")] = 21,
    digest_runs: Annotated[
        Path | None, typer.Option("--digest-runs", help="research-digest runs directory to scan.")
    ] = None,
    max_authors: Annotated[int, typer.Option("--max-authors")] = 3000,
    pack: PackOpt = None,
) -> None:
    """Run every ingest job over a trailing window, then rebuild metrics.

    A failing source is reported and the others still run; the exit code is 1 if any failed.
    """
    from datetime import timedelta

    end = date.today()
    start = end - timedelta(days=days)
    jobs: list[tuple[str, Any]] = [
        (
            "openalex",
            lambda con: openalex.ingest_works(
                con, start, end, force_institutions=refresh_institutions
            ),
        ),
        ("nih", lambda con: grants.ingest_nih(con, start, end)),
        ("nsf", lambda con: grants.ingest_nsf(con, start, end)),
        ("form-d", lambda con: formd.ingest_form_d(con, start, end)),
        ("federal-register", lambda con: policy.ingest_federal_register(con, end)),
        ("eur-lex", policy.ingest_eur_lex),
        ("csl", policy.ingest_csl),
        ("polymarket", markets.ingest_polymarket),
        ("talent", lambda con: talent.ingest_talent(con, max_authors)),
    ]
    if digest_runs is not None:
        jobs.append(("digest", lambda con: digest.scan(con, digest_runs.expanduser())))
    results: dict[str, Any] = {}
    failed = False
    with connect(ctx.obj.workspace) as con:
        for name, job in jobs:
            try:
                results[name] = asdict(job(con))
            except Exception as exc:  # one source must not stop the others
                results[name] = {"error": f"{type(exc).__name__}: {exc}"}
                failed = True
        _dump_pack(ctx.obj.workspace, con, pack)
        results["metrics"] = metric_build.build(con)
    summary = {"window": [str(start), str(end)], "jobs": results}
    lines = [
        f"{k}: {v.get('error') or v.get('new_events', v.get('new_moves', v.get('new_points', '')))}"
        for k, v in results.items()
        if k != "metrics"
    ]
    emit(ctx, summary, "\n".join(lines))
    if failed:
        raise typer.Exit(1)


@app.command()
def sql(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="Single read-only SELECT or WITH query.")],
) -> None:
    """Run one read-only SQL query against the workspace store."""
    try:
        with connect(ctx.obj.workspace, read_only=True) as con:
            rows = dig.query_con(con, query)
    except (WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    text = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in rows) or "no rows"
    emit(ctx, rows, text)


def _parse_place_arg(spec: str) -> dict[str, str]:
    # Place IDs contain colons (`place:hub:hong-kong`); an optional `:role` suffix names a role.
    roles = {"subject", "issuer", "target", "origin", "destination"}
    head, sep, tail = spec.rpartition(":")
    if sep and tail in roles and head.startswith("place:"):
        return {"place_id": head, "role": tail}
    return {"place_id": spec, "role": "subject"}


@card_app.command("emit")
def card_emit(
    ctx: typer.Context,
    file: Annotated[
        str,
        typer.Option("--file", "-f", help="JSON card payload path, or '-' for stdin."),
    ] = "-",
    session: Annotated[
        str | None, typer.Option("--session", help="Session ULID when emitting inside a dig.")
    ] = None,
    supersedes: Annotated[
        str | None, typer.Option("--supersedes", help="Earlier card ID this card replaces.")
    ] = None,
    vault: Annotated[
        Path | None,
        typer.Option("--vault", help="Vault root allowed for private note evidence."),
    ] = None,
    pack: PackOpt = None,
) -> None:
    """Validate places, verify evidence quotations, and store a card."""
    try:
        raw = sys.stdin.read() if file == "-" else Path(file).expanduser().read_text()
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            fail("card payload must be a JSON object")
        if vault is not None and not vault.expanduser().is_dir():
            fail(f"not a directory: {vault}")
        broker = dig.Broker(ctx.obj.workspace, vault=vault.expanduser() if vault else None)
        report = dig.emit_card_cli(
            broker, payload, session_id=session, supersedes=supersedes, pack=pack
        )
    except (OSError, json.JSONDecodeError, WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    verified = sum(1 for e in report["evidence"] if e["verified"])
    text = (
        f"card_id: {report['card_id']}\n"
        f"visibility: {report['visibility']}\n"
        f"evidence: {verified}/{len(report['evidence'])} verified"
    )
    emit(ctx, report, text)


@card_app.command("show")
def card_show(
    ctx: typer.Context,
    card_id: Annotated[str, typer.Argument(help="Card ID to inspect.")],
) -> None:
    """Show a stored card, its body, and its evidence verification status."""
    try:
        with connect(ctx.obj.workspace, read_only=True):
            pass
        card = dig.load_card(dig.Broker(ctx.obj.workspace), card_id)
    except (WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    text = f"{card['card_id']}  [{card['kind']}/{card['visibility']}]  {card['title']}\n\n{card.get('body', '').rstrip()}"
    emit(ctx, card, text)


@card_app.command("export")
def card_export(
    ctx: typer.Context,
    card_id: Annotated[str, typer.Argument(help="Dig card ID to export.")],
    export_dir: Annotated[
        Path, typer.Option("--dir", help="Target draft export directory (never overwrites).")
    ],
) -> None:
    """Export a dig card as a draft Markdown note."""
    target = export_dir.expanduser()
    if not target.is_dir():
        fail(f"not a directory: {target}")
    try:
        with connect(ctx.obj.workspace, read_only=True):
            pass
        path = dig.export_card(dig.Broker(ctx.obj.workspace, export_dir=target), card_id)
    except (WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    emit(ctx, {"card_id": card_id, "path": str(path)}, str(path))


@view_app.command("register")
def view_register(
    ctx: typer.Context,
    html_file: Annotated[Path, typer.Argument(help="Standalone HTML file to register.")],
    slug: Annotated[str, typer.Option("--slug", help="URL slug under /views/<slug>.")],
    title: Annotated[str, typer.Option("--title", help="Display title on the card stream.")],
    place: Annotated[
        list[str],
        typer.Option("--place", help="Place ID (optionally `:role`, e.g. place:hub:hong-kong)."),
    ],
    summary: Annotated[str | None, typer.Option("--summary", help="Short summary.")] = None,
    markdown: Annotated[
        Path | None, typer.Option("--markdown", help="Companion Markdown file.")
    ] = None,
    data: Annotated[Path | None, typer.Option("--data", help="Companion JSON file.")] = None,
    layer: Annotated[str | None, typer.Option("--layer", help="Optional layer filter.")] = None,
    since: Annotated[str | None, typer.Option("--since", help="Optional window start.")] = None,
    until: Annotated[str | None, typer.Option("--until", help="Optional window end.")] = None,
    topic: Annotated[list[str] | None, typer.Option("--topic", help="Optional topic ID.")] = None,
    private: Annotated[
        bool, typer.Option("--private", help="Mark view as containing personal context.")
    ] = False,
    pack: PackOpt = None,
) -> None:
    """Copy a standalone HTML artifact into the target pack and link it to map places."""
    try:
        w_start = date.fromisoformat(since) if since else None
        w_end = date.fromisoformat(until) if until else None
        broker = dig.Broker(ctx.obj.workspace)
        report = dig.register_view(
            broker,
            html_file.expanduser(),
            slug=slug,
            title=title,
            places=[_parse_place_arg(p) for p in place],
            summary=summary,
            markdown_path=markdown.expanduser() if markdown else None,
            data_path=data.expanduser() if data else None,
            layer=layer,
            window_start=w_start,
            window_end=w_end,
            topics=topic,
            private=private,
            pack=pack,
        )
    except (OSError, WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    text = f"{report['card_id']}  {report['pointer']}  ({report['visibility']})"
    emit(ctx, report, text)


@view_app.command("show")
def view_show(
    ctx: typer.Context, target: Annotated[str, typer.Argument(help="Active view slug or card ID.")]
) -> None:
    """Inspect an active view by slug or card ID."""
    try:
        card = dig.show_view(dig.Broker(ctx.obj.workspace), target)
    except (OSError, WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    lines = [f"{card['card_id']}  [{card['visibility']}]  {card['pointer']}  {card['title']}"]
    for key in ("markdown", "data"):
        if pointer := card["attrs"].get(f"{key}_pointer"):
            lines.append(f"{key}: {pointer}")
    lines.append(card["markdown"] or card["attrs"].get("summary") or "")
    emit(ctx, card, "\n".join(lines))


@card_app.command("search")
def card_search(
    ctx: typer.Context,
    place: Annotated[
        list[str] | None,
        typer.Option(
            "--place",
            help="Include this place, its ancestors and descendants. Repeat for more places.",
        ),
    ] = None,
    layer: Annotated[str | None, typer.Option("--layer", help="Filter by layer.")] = None,
    kind: Annotated[
        str | None,
        typer.Option("--kind", help="Card kind: dig, view, highlight, reading, or note."),
    ] = None,
    topic: Annotated[
        str | None, typer.Option("--topic", help="Topic ID, including descendant topics.")
    ] = None,
    query: Annotated[
        str, typer.Option("--query", "-q", help="Text to find in cards, Markdown or evidence.")
    ] = "",
    public_only: Annotated[bool, typer.Option(help="Return only public cards.")] = False,
    limit: Annotated[int, typer.Option("--limit", help="Maximum cards to return (1–100).")] = 20,
) -> None:
    """Search active cards, their evidence, and their archived text."""
    try:
        cards = dig.search_cards(
            dig.Broker(ctx.obj.workspace),
            places=place,
            layer=layer,
            kind=kind,
            topic=topic,
            query=query,
            public_only=public_only,
            limit=limit,
        )
    except (OSError, WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    emit(
        ctx,
        cards,
        "\n".join(
            f"{c['card_id']}  [{c['kind']}/{c['visibility']}]  {c['title']}\n  {c['excerpt']}"
            for c in cards
        )
        or "no cards",
    )


@app.command("brief")
def brief(
    ctx: typer.Context,
    scope: Annotated[str, typer.Argument(help="Place ID or corridor (place:A~place:B).")],
    topic: Annotated[str, typer.Option("--topic", help="Topic ID for the brief.")] = api.ALL_TOPICS,
    days: Annotated[
        int | None, typer.Option("--days", help="Days to look back from each layer's window end.")
    ] = None,
    public_only: Annotated[bool, typer.Option(help="Include only public syntheses.")] = False,
) -> None:
    """Summarize a place or corridor across layers."""
    try:
        with connect(ctx.obj.workspace, read_only=True) as con:
            report = api.brief(
                con, ctx.obj.workspace, scope, topic=topic, days=days, public_only=public_only
            )
    except (OSError, WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))
    lines = [f"{report['scope']}  [{topic}]"]
    for layer, entry in report["layers"].items():
        window = entry["window"]
        lines.append(f"\n{layer}  {window['start']} – {window['end']}")
        lines.extend(f"  {m['title']}: {m['value']} {m['unit']}" for m in entry["metrics"])
    for section in ("syntheses", "instruments", "markets"):
        lines.append(f"\n{section} ({len(report[section])})")
        lines.extend(f"  {c['title']}" for c in report[section])
    emit(ctx, report, "\n".join(lines))


@view_app.command("list")
def view_list(ctx: typer.Context) -> None:
    """List active registered HTML views."""
    try:
        with connect(ctx.obj.workspace, read_only=True) as con:
            views = dig.list_views(con)
    except (WorkspaceError, duckdb.Error) as exc:
        fail(str(exc))
    text = (
        "\n".join(
            f"{v['attrs'].get('slug', '?'):<24} {v['pointer']:<32} {v['visibility']:<8} {v['title']}"
            for v in views
        )
        or "no views"
    )
    emit(ctx, views, text)


@app.command("dig")
def dig_cmd(
    ctx: typer.Context,
    place: Annotated[list[str], typer.Option("--place", help="Place ID(s) on the footprint.")],
    layer: Annotated[str | None, typer.Option("--layer", help="Layer name.")] = None,
    question: Annotated[
        str, typer.Option("--question", "-q", help="Question to investigate.")
    ] = "",
    since: Annotated[str | None, typer.Option("--since", help="Window start YYYY-MM-DD.")] = None,
    until: Annotated[str | None, typer.Option("--until", help="Window end YYYY-MM-DD.")] = None,
    topic: Annotated[str, typer.Option("--topic", help="Topic ID.")] = "topic:*",
    agent: Annotated[
        str,
        typer.Option("--agent", help="profile:<name> or <runner>/<model> (default: profile:deep)."),
    ] = dig.DEFAULT_AGENT,
    effort: Annotated[
        str | None, typer.Option("--effort", help="Optional effort override for <runner>/<model>.")
    ] = None,
    refresh_card: Annotated[
        str | None, typer.Option("--refresh", help="Earlier card ID to supersede.")
    ] = None,
    vault: Annotated[
        Path | None, typer.Option("--vault", help="Optional read-only vault directory.")
    ] = None,
    pack: PackOpt = None,
) -> None:
    """Run one headless dig session through `agent-run` and store the resulting card."""
    try:
        with connect(ctx.obj.workspace, read_only=True) as con:
            target_layer = layer or api.default_layer(con)
            api.require_layer(con, target_layer)
            defaults = api.layer_windows(con).get(target_layer, {})
        start_s = since or defaults.get("start") or str(date.today())
        end_s = until or defaults.get("end") or start_s
        trigger = dig.Trigger.from_json(
            {
                "places": place,
                "layer": target_layer,
                "start": start_s,
                "end": end_s,
                "topic": topic,
                "question": question,
            }
        )
        if vault is not None and not vault.expanduser().is_dir():
            fail(f"not a directory: {vault}")
        dig.build_agent_command(agent, effort)
        broker = dig.Broker(ctx.obj.workspace, vault=vault.expanduser() if vault else None)
    except (WorkspaceError, ValueError, duckdb.Error) as exc:
        fail(str(exc))

    result_card: dict[str, Any] | None = None
    session_error: str | None = None

    def on_event(ev: str, data: dict[str, Any]) -> None:
        nonlocal result_card, session_error
        if ev == "card":
            result_card = data
        elif ev == "error":
            session_error = str(data.get("message") or "dig failed")

    dig.run(broker, trigger, on_event, refresh=refresh_card, agent=agent, effort=effort, pack=pack)
    if session_error:
        fail(session_error)
    if result_card is None:
        fail("dig finished without storing a card")
    text = f"{result_card['card_id']}  [{result_card['producer']}]  {result_card['title']}"
    emit(ctx, result_card, text)


@app.command()
def serve(
    ctx: typer.Context,
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8765,
    vault: Annotated[
        Path | None, typer.Option("--vault", help="Notes directory dig sessions may read.")
    ] = None,
    export_dir: Annotated[
        Path | None, typer.Option("--export-dir", help="Folder that receives exported card drafts.")
    ] = None,
) -> None:
    """Serve the map and card stream locally."""
    from region_atlas.server import serve as run_server

    for path in (vault, export_dir):
        if path is not None and not path.is_dir():
            fail(f"not a directory: {path}")
    try:
        run_server(ctx.obj.workspace, host, port, vault, export_dir)
    except FileNotFoundError as exc:
        fail(str(exc))


def run() -> None:
    app()
