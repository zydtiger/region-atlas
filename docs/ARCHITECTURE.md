# Architecture

`DESIGN.md` is the specification. This document records how the code realizes it and where the
code adds detail the design left open.

## Flow

```text
sources ──ingest/*.py──▶ store.duckdb (entity, event, edges, relation, series, evidence)
                               │
                     metrics.py (full rebuild)
                               ▼
                         metric table ──api.py──▶ server.py ──▶ web/ (map + card stream)
                                                     │
                                         dig.py ◀────┘  POST /api/dig (server-sent events)
                                           │
                     Claude Agent SDK session (cwd = workspace, vault read-only)
                     tools: mcp__atlas__query_store, mcp__atlas__emit_card
```

## Store

`schema.sql` holds every table in "## Keys" plus four the design implies:

| Table | Why |
| --- | --- |
| `event_type`, `metric_def`, `topic`, `topic_map` | The registries, loaded from `registry/*.toml` on `init` |
| `source_gap` | A source's reported failure for a period; marks metric `coverage` |
| `ingest_window` | Periods a job covered, so an uncovered period shows as no data, not zero |
| `import_log` | Digest runs already imported, keyed by run directory |

Additions to "## Keys" columns: `place_relation.regime` names the regime of a `treated_as` row;
`metric.direction` is part of the key so both directions of a corridor coexist (`''` for places);
`event.title` holds a display label; `entity.kind` holds the place level, `org_kind`, or the
instrument `branch`. Corridor rows are not entities; their IDs are derived on demand.

Dates are `DATE`; timestamps are `TIMESTAMPTZ` and are cast to text before leaving DuckDB.

## Identity

`ids.py` builds `type:authority:native-id` IDs. Authorities in use: `iso`, `csa`, `hub`, `bloc`,
`m49` (World) for places; `ror`, `cik`, `local` for orgs; `orcid`, `openalex`, `local` for
persons; `doi`, `arxiv`, `pmid` for works; `fr`, `celex`, `polymarket` for instruments.
arXiv DOIs (`10.48550/arxiv.*`) become `work:arxiv:*`, which matches research-digest IDs, so
an OpenAlex work and a digest item share one `event_id`. A Federal Register instrument is named
after the first document seen for its RIN and keeps that ID; later documents become aliases.

## Places and roll-up

Seed places, their parents, and the hub matching rules live in `registry/places.toml`. A hub
attributes sources by OpenAlex institution distance and country, US ZIP prefix, or EDGAR
city and state or country code. `store.rollup_cte()` expands each `event_place` row to every
ancestor reachable through `place_relation` rows valid on the event date; `treated_as` rows
count only when a regime is named. Weights from distinct leaves add, so a paper split across
Boston and the Bay Area counts once for the US.

## Metrics

`metrics.build` rebuilds the table for week, month, and quarter grains, both countings, every
topic and its ancestors (`topic:*` is every event), and every scope: places through the
roll-up, World (`place:m49:001`, every event including those without a place), and corridors.
A corridor row pairs an origin with a destination, or an issuer with a target, at the same
place level, and records `direction`. Events with `derivation` outside the metric's list
(always excluding `inferred`) and superseded events are left out. One event weighs at most 1
for a scope, even when a place and its descendant are both named. A place row is marked `gap`
when one of the metric's `place_sources` (the sources that attribute places) reported a gap in
the period; World and corridor rows take gaps from every source of the metric. A windowed job
clears its producer's earlier gaps that lie inside the new window before it runs. Jobs that cover
all of history each run (talent, policy) clear all of their earlier gaps first; OpenAlex hub
gaps carry the hub in their producer, so a run limited to some hubs clears only theirs.

## Ingest jobs

| Command | Source | Events | Notes |
| --- | --- | --- | --- |
| `ingest openalex` | OpenAlex | `work.published` | Hub institutions with over 2,000 works, then works by up to 100 of them per hub, in mapped subfields; fractional affiliation weights |
| `ingest nih`, `ingest nsf` | NIH RePORTER, NSF Awards | `grant.awarded` | Hub by ZIP prefix; topics by keyword, NIH falls back to `topic:bio` |
| `ingest digest` | research-digest runs | `work.published` without place | Topics from `field` and arXiv categories; highlight and reading cards with re-verified evidence |
| `ingest talent` | OpenAlex authors | `person.moved` | `affiliated_with` relations from affiliation years; a move is a change of hub between observed years |
| `ingest form-d` | EDGAR full-text search, Form D XML | `round.closed`, `fund.closed` | Listing is anonymous; enrichment needs `SEC_USER_AGENT`; directors in another hub are the origin (`basis: related_person`); amendments supersede |
| `ingest federal-register`, `ingest eur-lex` | Federal Register, EUR-Lex SPARQL | `instrument.stage_changed` | Watched in `registry/policy.toml`; targets from title and abstract |
| `ingest csl` | Consolidated Screening List | `listing.added` | Entity List entries with an address in a seed hub |
| `ingest polymarket` | Polymarket | none | Contract prices into `series`; contracts are instruments related to places |
| `refresh` | all of the above | | Trailing window, then `metrics build`; one failing source does not stop the rest |

## Map and card stream

`api.View` is the query: layer, window, topic, zoom, and bounding box. Zoom below 2.5 shows
countries and blocs, below 7.5 hubs, and above that hubs with their institutions. The window
picks the grain: weeks up to half a year, months up to three years, then quarters. The stream
puts metric cards first (place metrics, then corridors whose arc crosses the view), then
instrument cards (policy) or market cards (opinion), then stored cards whose place, or an
ancestor of a place in view, is in view. Superseded cards and cards without places are hidden.

## Dig sessions

`dig.run` starts a `ClaudeSDKClient` in the handler thread with:

- `cwd` the workspace and `add_dirs` the vault; the `Write`, `Edit`, and `NotebookEdit` tools
  removed; `Edit(//<vault>/**)`, `Edit(//<workspace>/**)`, and `Read(//<workspace>/env)` deny
  rules (`serve` never loads `env`, so sessions do not inherit the ingest credentials); Bash only inside the
  OS sandbox with unsandboxed commands disallowed, so the deny rules hold for shell writes;
  `permission_mode="dontAsk"`.
- `query_store`: a single `SELECT`/`WITH` statement, keyword-filtered, run with external access
  disabled inside a rolled-back transaction, at most 200 rows.
- `emit_card`: validates places against the store, fetches each evidence source (URL snapshot
  to `evidence/sha256/`, `work:arxiv:` abstract page, a vault file, or a captured snapshot;
  card bodies and transcripts are the agent's own output and never count as sources),
  checks each quotation with `evidence.locate`, stores the card, and writes `cards/<id>.md`.
  Vault evidence makes the card private, and a refresh or resume of a private card stays
  private. `proposed_events` are stored as `inferred`.

The server answers only requests whose `Host` is 127.0.0.1, localhost, or [::1] on its port,
which defeats DNS rebinding, and POSTs must come from the same origin.

`question_key` hashes the sorted footprint, layer, topic, and normalized question. A click first
calls `/api/dig/lookup`, which returns cards with that key or asked about the same places, layer,
and an overlapping window (the trigger is stored on the card). Refresh starts a new session whose card supersedes the old one; resume
reopens the agent session by its ID. Staleness counts non-inferred events of the card's layer
observed on its places since `as_of`. Export writes a draft into `--export-dir` and refuses to
overwrite (the file is opened in exclusive-create mode).

Each session writes `sessions/<id>/context.json` and `transcript.jsonl`; the context records the
agent's own transcript path.

## Evidence check

`evidence.locate` compares the sequence of letters and digits, casefolded, and maps the match
back to source offsets. Parsed PDFs drop dashes and Markdown adds emphasis marks, so punctuation
cannot be part of the check; a quotation of fewer than 12 letters or digits never verifies.
