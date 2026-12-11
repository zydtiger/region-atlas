# Repository contract

## Purpose and ownership

- This repository owns the `region-atlas` package and CLI: self-contained domain packs, ingest
  jobs, the derived DuckDB store and index rebuild, the metric build, the local map server, and
  the dig-session broker.
- Domain packs live under `<packs_dir>` (resolved from `$REGION_ATLAS_PACKS_DIR`, then
  `$XDG_CONFIG_HOME/region-atlas/config.toml` `packs_dir`, falling back to
  `$XDG_DATA_HOME/region-atlas/packs`). Machine runtime state (`store.duckdb`, `evidence/sha256/`,
  `sessions/`) lives in `$XDG_DATA_HOME/region-atlas` (`~/.local/share/region-atlas`), and
  configuration and ingest credentials live in `$XDG_CONFIG_HOME/region-atlas/{config.toml,env}`.
  CLI commands use those XDG locations directly without a `--workspace` flag; tests isolate state
  through `XDG_DATA_HOME`, `XDG_CONFIG_HOME`, and `REGION_ATLAS_PACKS_DIR`.
- `papers-cli`, `research-digest`, `social-digest`, and `finresearch` are consumed at their
  artifact boundary only. Never modify them. Notes vaults are never modified; vault content enters
  the store only as private cards from a dig session or through optional read-only
  `vault_overlays` directories in `config.toml` (indexed as `kind = 'note'`, `visibility = 'private'`).
- Keep personal paths, contact details, and credentials out of tracked files. Ingest jobs send no
  contact details; `OPENALEX_API_KEY` and `SEC_USER_AGENT` are read from `$XDG_CONFIG_HOME/region-atlas/env` or the environment when set.

## Layout

- `src/region_atlas/schema.sql`: the derived store schema (`layer_def`, `metric_def` with
  `currency`/`label`/`sum_value`, `card.pack`, and the core tables). Table and column names follow
  `docs/DESIGN.md` "## Keys"; change both together.
- `src/region_atlas/store.py`: workspace and `config.toml` loader (`packs_dir`, `default_pack`,
  `vault_overlays`), DuckDB helpers, and `init_workspace` (which materializes seed `places.toml`
  and `ai-bio/pack.toml` when `<packs_dir>` has no packs yet).
- `src/region_atlas/pack.py`: self-contained pack protocol — YAML frontmatter `cards/*.md`,
  `views/<slug>/*.meta.json`, deterministic `events/*.jsonl` and `series/*.jsonl` dumps,
  offline `region-atlas index` rebuild, read-only `vault_overlays`, and `region-atlas migrate`.
- `src/region_atlas/registry/*.toml`: bundled seed templates for `places.toml` and the `ai-bio`
  pack (`pack.toml`).
- `src/region_atlas/ingest/`: one module per source. Jobs are idempotent through deterministic
  `event_id`s, record `source_gap` rows instead of reporting zero, record `ingest_window`, and
  persist normalized JSONL files under `<packs_dir>/<pack>/`.
- `src/region_atlas/metrics.py`: full rebuild of the metric table from events (`count`,
  `sum_value_usd`, and currency-locked `sum_value`).
- `src/region_atlas/api.py`, `server.py`, `web/`: the dynamic `layer_def`-backed read model, the
  stdlib HTTP server resolving pack cards and sandboxed views, and the MapLibre front end.
- `src/region_atlas/dig.py`: the `agent-run` multi-model session broker, read-only SQL helper,
  evidence quotation checks, file-first card emission and dual-representation view registration
  (`--pack`), and card export.

## Setup and validation

```bash
uv sync --group dev
uv run ruff format src tests && uv run ruff check src tests
uv run pytest
```

Run the tests for what you change. Live ingest jobs spend shared API budgets (OpenAlex's
anonymous budget is per IP and small), so do not run them in tests.

## Rules that carry the design

- `store.duckdb` is a pure derived index rebuilt from `<packs_dir>` by `region-atlas index`
  without network calls when snapshots exist in `evidence/sha256/`.
- `derivation: inferred` events never enter a metric; the pack loader rejects a metric that allows
  them. `sum_value` metrics require an explicit `currency` and sum only matching-currency rows.
- Identifiers (`layer`, `event_type`, `metric_id`, `topic_id`, and view `slug`) are unique across
  all mounted packs; collisions fail fast.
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
