# region-atlas

A local, map-centric monitor of regional activity in AI, biotech, and medical research. Research
output, grants, capital, talent, policy, and opinion land on one `place × topic × period`
cube; the map is the query and the card stream is the answer. Clicking a place, an arc, or a
boxed region starts a local Claude Code session that fetches what the data lacks and stores the
answer as a card with checked evidence.

## Setup

```bash
uv sync --group dev
uv run region-atlas --workspace ~/atlas init
```

## Ingest

Every job is idempotent and records source gaps rather than zeros.

```bash
uv run region-atlas --workspace ~/atlas ingest openalex --since 2026-10-26 --until 2026-11-08
uv run region-atlas --workspace ~/atlas ingest nih --since 2026-09-01 --until 2026-11-08
uv run region-atlas --workspace ~/atlas ingest nsf --since 2026-09-01 --until 2026-11-08
uv run region-atlas --workspace ~/atlas ingest digest --runs-dir ~/.local/state/research-digest/runs
uv run region-atlas --workspace ~/atlas ingest talent
uv run region-atlas --workspace ~/atlas ingest form-d --since 2026-10-01 --until 2026-11-08
uv run region-atlas --workspace ~/atlas ingest federal-register
uv run region-atlas --workspace ~/atlas ingest eur-lex
uv run region-atlas --workspace ~/atlas ingest csl
uv run region-atlas --workspace ~/atlas ingest polymarket
uv run region-atlas --workspace ~/atlas metrics build
```

`refresh --days N` runs all of them over a trailing window and rebuilds metrics.

Credentials live in `<workspace>/env` as `KEY=VALUE` lines (keep it mode 600); variables already
set in the environment win, and `serve` does not load the file:

- `OPENALEX_API_KEY`: own OpenAlex budget and cursor paging.
- `SEC_USER_AGENT`: a User-Agent with contact details, required by SEC to fetch Form D documents.

## Query

```bash
uv run region-atlas --workspace ~/atlas metrics query --metric papers --topic topic:ai --scope place:csa:148
```

## Map

```bash
uv run region-atlas --workspace ~/atlas serve --vault /path/to/notes --export-dir /path/to/drafts
```

Open `http://127.0.0.1:8765`. `--vault` is the notes directory dig sessions may read (never
write); `--export-dir` receives a card draft only when you press Export on a card.

See [docs/DESIGN.md](docs/DESIGN.md) for the design, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
for how the code realizes it, and [docs/STATUS.md](docs/STATUS.md) for what works today.
