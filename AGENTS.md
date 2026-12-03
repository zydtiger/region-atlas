# Repository contract

## Purpose and ownership

- This repository owns the `region-atlas` package and CLI: ingest jobs, the DuckDB store, the
  metric build, the local map server, and the dig-session broker.
- Data lives in `$XDG_DATA_HOME/region-atlas` (`~/.local/share/region-atlas`), and ingest
  credentials live in `$XDG_CONFIG_HOME/region-atlas/env` (`~/.config/region-atlas/env`). CLI
  commands use those XDG locations directly without a `--workspace` flag; tests isolate state
  through `XDG_DATA_HOME` and `XDG_CONFIG_HOME`.
- `papers-cli`, `research-digest`, `social-digest`, and `finresearch` are consumed at their
  artifact boundary only. Never modify them, and never parse or index an attached notes vault:
  vault content reaches the store only as private cards from a dig session.
- Keep personal paths, contact details, and credentials out of tracked files. Ingest jobs send no
  contact details; `OPENALEX_API_KEY` and `SEC_USER_AGENT` are read from `$XDG_CONFIG_HOME/region-atlas/env` or the environment when set.

## Layout

- `src/region_atlas/schema.sql`: the store schema. Table and column names follow
  `docs/DESIGN.md` "## Keys"; change both together.
- `src/region_atlas/registry/*.toml`: event types, metrics, the topic tree with its mapping
  tables, and seed places. These are data, loaded by `init`.
- `src/region_atlas/ingest/`: one module per source. Jobs are idempotent through deterministic
  `event_id`s, record `source_gap` rows instead of reporting zero, and record `ingest_window`.
- `src/region_atlas/metrics.py`: full rebuild of the metric table from events.
- `src/region_atlas/api.py`, `server.py`, `web/`: the read model, the stdlib HTTP server, and the
  MapLibre front end.
- `src/region_atlas/dig.py`: the `agent-run` multi-model session broker, read-only SQL helper,
  evidence quotation checks, standalone HTML view registration, and card export.

## Setup and validation

```bash
uv sync --group dev
uv run ruff format src tests && uv run ruff check src tests
uv run pytest
```

Run the tests for what you change. Live ingest jobs spend shared API budgets (OpenAlex's
anonymous budget is per IP and small), so do not run them in tests.

## Rules that carry the design

- `derivation: inferred` events never enter a metric; the registry loader rejects a metric
  that allows them.
- Cards are never edited in place: refresh writes a new card with `supersedes`.
- `verified` on evidence is set only by `evidence.locate` finding the quotation in its source.
- A card without places never reaches the main view.

## Git

- The base branch is `main`. Do not commit, push, merge, tag, or add a remote without explicit
  authorization.
- Commit subjects use `prefix: imperative summary` with a lowercase first word and no trailing
  period. Prefixes: `feat`, `fix`, `docs`, `refactor`, `test`, `build`, `chore`.

## Releases

Versions are `0.x` under active development: breaking changes are expected between releases. A
release is an annotated `vX.Y.Z` tag matching the `pyproject.toml` version, with a GitHub Release
whose notes summarize the changes. Nothing is published to PyPI. The GitHub ruleset
`Protect release tags` protects `refs/tags/v*` against deletion, updates, and non-fast-forward
changes. To release from a clean `main` synchronized with `origin/main`: bump the version in
`pyproject.toml`, run `uv lock`, commit both files, run validation (`ruff`, `mypy`, `pytest`, and
`nix build`), tag that commit, push the tag, and publish the GitHub Release from it. Never move a
published tag. Each release needs its own explicit authorization.

## Documentation

`docs/DESIGN.md` is the specification, copied from the design note. `docs/ARCHITECTURE.md`
describes how the code realizes it, and `docs/STATUS.md` holds the current state per phase.
Overwrite status rows; do not append history. Update the owning document in the change that
alters its subject.
