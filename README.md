# region-atlas

[![Release](https://img.shields.io/github/v/release/zydtiger/region-atlas)](https://github.com/zydtiger/region-atlas/releases)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/)
[![DuckDB](https://img.shields.io/badge/DuckDB-2.0%2B-FFF000?logo=duckdb&logoColor=000)](https://duckdb.org/)
[![Nix Flake](https://img.shields.io/badge/nix-flake-5277C3?logo=nixos&logoColor=white)](flake.nix)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A local, map-centric monitor of regional activity in AI, biotech, and medical research. Research
output, grants, capital, talent, policy, and opinion land on one `place × topic × period`
cube; the map is the query and the card stream is the answer. Clicking a place, an arc, or a
boxed region starts a local agent session that fetches what the data lacks and stores the
answer as a card with checked evidence.

![Hub-level research profile and institution map](docs/assets/research-hub.webp)

| Verbatim-checked dig cards & staleness | Cross-hub talent mobility corridors | US–China policy & export-control stages |
| --- | --- | --- |
| ![Verified dig card and model selector](docs/assets/dig-card.webp) | ![Talent mobility corridors](docs/assets/talent-corridors.webp) | ![US-China policy corridor](docs/assets/policy-corridor.webp) |

## Setup

Data is stored under `$XDG_DATA_HOME/region-atlas` (`~/.local/share/region-atlas`).

```bash
uv sync --group dev
uv run region-atlas init
```

## Ingest

Every job is idempotent and records source gaps rather than zeros.

```bash
uv run region-atlas ingest openalex --since 2026-10-26 --until 2026-11-08
uv run region-atlas ingest nih --since 2026-09-01 --until 2026-11-08
uv run region-atlas ingest nsf --since 2026-09-01 --until 2026-11-08
uv run region-atlas ingest digest --runs-dir ~/.local/state/research-digest/runs
uv run region-atlas ingest talent
uv run region-atlas ingest form-d --since 2026-10-01 --until 2026-11-08
uv run region-atlas ingest federal-register
uv run region-atlas ingest eur-lex
uv run region-atlas ingest csl
uv run region-atlas ingest polymarket
uv run region-atlas metrics build
```

`refresh --days N` runs all of them over a trailing window and rebuilds metrics.

Credentials live in `$XDG_CONFIG_HOME/region-atlas/env` (`~/.config/region-atlas/env`) as
`KEY=VALUE` lines (keep it mode 600); variables already set in the environment win, and
`serve`, `sql`, `card`, and `view` do not load the file:

- `OPENALEX_API_KEY`: own OpenAlex budget and cursor paging.
- `SEC_USER_AGENT`: a User-Agent with contact details, required by SEC to fetch Form D documents.

## Query, Cards, and Views

Start with a `brief` for a place or corridor, then search existing cards or query individual
metrics and store tables.

```bash
uv run region-atlas --json brief place:hub:hong-kong --topic topic:ai --days 90 --public-only
uv run region-atlas --json card search --place place:hub:hong-kong --kind dig -q "AI" --public-only
uv run region-atlas metrics query --metric papers --topic topic:ai --scope place:csa:148
uv run region-atlas sql "SELECT entity_id, name FROM entity WHERE kind = 'hub'"
uv run region-atlas card emit --file card.json
```

Register interactive HTML with optional Markdown and JSON companions. Open the HTML from the
map's **Views** list or read the active revision and its companions with `view show`.

```bash
uv run region-atlas view register report.html --slug report --title "Report" \
  --place place:hub:hong-kong --markdown summary.md --data data.json
uv run region-atlas --json view show report
```

## Map

```bash
uv run region-atlas serve --vault /path/to/notes --export-dir /path/to/drafts
```

Open `http://127.0.0.1:8765`. `--vault` is the notes directory dig sessions may read (never
write); `--export-dir` receives a card draft only when you press Export on a card.

See [docs/DESIGN.md](docs/DESIGN.md) for the design, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
for how the code realizes it, and [docs/STATUS.md](docs/STATUS.md) for what works today.
