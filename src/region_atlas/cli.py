"""Command-line interface for region-atlas."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Any

import typer

from region_atlas import metrics as metric_build
from region_atlas.ingest import digest, formd, grants, markets, openalex, policy, talent
from region_atlas.store import WorkspaceError, connect, init_workspace, load_env

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Monitor regional activity in AI and biomedical research on a map.",
)
ingest_app = typer.Typer(help="Ingest sources into the store. Every job is idempotent.")
metrics_app = typer.Typer(help="Build and query metrics.")
app.add_typer(ingest_app, name="ingest")
app.add_typer(metrics_app, name="metrics")

Since = Annotated[str, typer.Option("--since", help="First day, YYYY-MM-DD.")]
Until = Annotated[str, typer.Option("--until", help="Last day, YYYY-MM-DD.")]


@dataclass(frozen=True)
class Context:
    workspace: Path
    as_json: bool


@app.callback()
def main(
    ctx: typer.Context,
    workspace: Annotated[
        Path, typer.Option("--workspace", help="Workspace directory holding store.duckdb.")
    ],
    as_json: Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")] = False,
) -> None:
    ctx.obj = Context(workspace=workspace.expanduser().resolve(), as_json=as_json)
    # Ingest credentials; `serve` skips them so dig sessions never inherit them.
    if ctx.invoked_subcommand != "serve":
        try:
            load_env(ctx.obj.workspace)
        except WorkspaceError as exc:
            fail(str(exc))


def emit(ctx: typer.Context, payload: Any, text: str) -> None:
    obj: Context = ctx.obj
    if obj.as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        typer.echo(text)


def fail(message: str) -> None:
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
) -> None:
    """Works published by institutions in the seed hubs."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, openalex.ingest_works(con, start, end, hub_ids=hub))


@ingest_app.command("nih")
def ingest_nih(ctx: typer.Context, since: Since, until: Until) -> None:
    """NIH RePORTER awards by award notice date."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, grants.ingest_nih(con, start, end))


@ingest_app.command("nsf")
def ingest_nsf(ctx: typer.Context, since: Since, until: Until) -> None:
    """NSF awards by award date."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, grants.ingest_nsf(con, start, end))


@ingest_app.command("form-d")
def ingest_form_d(ctx: typer.Context, since: Since, until: Until) -> None:
    """SEC Form D filings by issuers in the seed hubs (set SEC_USER_AGENT to enrich)."""
    start, end = _window(since, until)
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, formd.ingest_form_d(con, start, end))


@ingest_app.command("federal-register")
def ingest_federal_register(
    ctx: typer.Context,
    until: Annotated[str | None, typer.Option("--until", help="Last day; default today.")] = None,
) -> None:
    """Watched Federal Register rules, one instrument per RIN, from each watch's start date."""
    end = date.fromisoformat(until) if until else date.today()
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, policy.ingest_federal_register(con, end))


@ingest_app.command("eur-lex")
def ingest_eur_lex(ctx: typer.Context) -> None:
    """Stage dates of the watched EU acts and their proposals."""
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, policy.ingest_eur_lex(con))


@ingest_app.command("csl")
def ingest_csl(ctx: typer.Context) -> None:
    """Entity List additions whose address lies in a seed hub."""
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, policy.ingest_csl(con))


@ingest_app.command("polymarket")
def ingest_polymarket(ctx: typer.Context) -> None:
    """Daily prices of the watched prediction-market contracts."""
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, markets.ingest_polymarket(con))


@ingest_app.command("talent")
def ingest_talent(
    ctx: typer.Context,
    max_authors: Annotated[int, typer.Option("--max-authors")] = 3000,
) -> None:
    """Affiliation histories of the most active hub authors, and the moves they imply."""
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, talent.ingest_talent(con, max_authors))


@ingest_app.command("digest")
def ingest_digest(
    ctx: typer.Context,
    runs_dir: Annotated[Path, typer.Option("--runs-dir", help="research-digest runs directory.")],
) -> None:
    """Scan research-digest runs; each run is imported once."""
    if not runs_dir.is_dir():
        fail(f"not a directory: {runs_dir}")
    with connect(ctx.obj.workspace) as con:
        _receipt(ctx, digest.scan(con, runs_dir.expanduser()))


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
    days: Annotated[int, typer.Option("--days", help="Trailing window for dated sources.")] = 21,
    digest_runs: Annotated[
        Path | None, typer.Option("--digest-runs", help="research-digest runs directory to scan.")
    ] = None,
    max_authors: Annotated[int, typer.Option("--max-authors")] = 3000,
) -> None:
    """Run every ingest job over a trailing window, then rebuild metrics.

    A failing source is reported and the others still run; the exit code is 1 if any failed.
    """
    from datetime import timedelta

    end = date.today()
    start = end - timedelta(days=days)
    jobs: list[tuple[str, Any]] = [
        ("openalex", lambda con: openalex.ingest_works(con, start, end)),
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
