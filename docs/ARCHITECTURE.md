# Architecture

`DESIGN.md` is the specification. This document records how the code realizes it and where the
code adds detail the design left open.

## Flow

```text
<packs_dir> (places.toml, <pack>/{pack.toml, cards/*.md, views/<slug>/, events/*.jsonl, series/*.jsonl})
  + optional vault_overlays + $XDG_DATA_HOME/region-atlas/{evidence/sha256, sessions}
                               │
                     pack.py (index rebuild)  ◀── file-first writes (dig.py, ingest/*.py)
                               ▼
                         store.duckdb (derived read-model index)
                               │
                     metrics.py (full rebuild: count, sum_value_usd, sum_value)
                               ▼
                         metric table ──api.py──▶ server.py ──▶ web/ (map + card stream)
                                                     │
                                         dig.py ◀────┘  POST /api/dig (server-sent events)
                                           │
                     agent-run (--profile deep|light or --model runner/model,
                                --permissions read-only, --output events)
```

## Domain packs and configuration

Domain schemas and deliverables live as self-contained plain files under `<packs_dir>`, while
machine runtime state (`store.duckdb`, `evidence/sha256/`, `sessions/`) stays under
`$XDG_DATA_HOME/region-atlas`. `store.duckdb` is a pure derived index: deleting it loses no domain
data, and `region-atlas index` rebuilds every table offline when evidence snapshots exist in
`evidence/sha256/`.

- **Config resolution (`store.load_config`):** `$REGION_ATLAS_PACKS_DIR` overrides `packs_dir`
  from `$XDG_CONFIG_HOME/region-atlas/config.toml` (`packs_dir`, `default_pack`, optional
  `vault_overlays`, expanding `~`), falling back to `$XDG_DATA_HOME/region-atlas/packs`.
- **Shared geography (`<packs_dir>/places.toml`):** Defines canonical places, aliases, hub match
  rules, and dated `place_relation` edges across all mounted packs. `init` materializes it (and
  seed `<packs_dir>/ai-bio/pack.toml`) from bundled `registry/*.toml` when `<packs_dir>` has no
  packs yet.
- **Pack layout (`<packs_dir>/<pack>/`):**
  - `pack.toml`: declares `pack.id`, `layers.<id>` (`label`, `color`, `window_days`,
    `place_metrics`, `corridor_metric`, `order`), `event_types`, `metrics` (with optional `label`
    and `currency`), `topics`, and `topic_map`. Duplicate `layer`, `event_type`, `metric_id`,
    `topic_id`, or view `slug` across mounted packs fail fast.
  - `cards/<card_id>.md`: UTF-8 Markdown with YAML frontmatter carrying card metadata, `places`,
    `entities`, `topics`, and `evidence` (`source_ref`, `quote`, `claim`, `verified`,
    `snapshot_path`), followed by the Markdown body.
  - `views/<slug>/`: immutable `<card_id>.html` (plus optional `<card_id>.md` and `<card_id>.json`)
    paired with `<card_id>.meta.json` and atomic active pointers (`index.html`, `index.md`,
    `data.json`, `meta.json`).
  - `events/<source>.jsonl` and `series/<source>.jsonl`: deterministic NDJSON records (`entity`,
    `alias`, `relation`, `event` with inline edges, `ingest_window`, `source_gap`, `import_log`,
    non-dig/non-view `card`, and `series`) written after ingest jobs and during migration.
- **Read-only `vault_overlays`:** Markdown notes under configured overlay directories that declare
  `places:` in YAML frontmatter index as `kind = 'note'`, `visibility = 'private'` cards without
  copying or mutating the source files.
- **Migration (`region-atlas migrate`):** Exports a legacy `store.duckdb` workspace (`cards/`,
  `views/`, events, series, windows, gaps, sessions) into self-contained pack files, runs
  `region-atlas index`, verifies exact table-count and metric-sum parity against the legacy store,
  and removes legacy `cards/`, `views/`, and `opinion/` only when `--prune-legacy` is passed.

## Store

`schema.sql` holds every table in "## Keys" plus five the design implies:

| Table | Why |
| --- | --- |
| `layer_def`, `event_type`, `metric_def`, `topic`, `topic_map` | Pack registries, loaded from `<packs_dir>/*/pack.toml` on `init` and `index` |
| `source_gap` | A source's reported failure for a period; marks metric `coverage` |
| `ingest_window` | Periods a job covered, so an uncovered period shows as no data, not zero |
| `import_log` | Digest runs already imported, keyed by run directory |

Additions to "## Keys" columns: `place_relation.regime` names the regime of a `treated_as` row;
`metric.direction` is part of the key so both directions of a corridor coexist (`''` for places);
`metric_def.currency` locks `sum_value` metrics to one native currency and `metric_def.label`
supplies the display name; `card.pack` records the owning pack; `event.title` holds a display
label; `entity.kind` holds the place level, `org_kind`, or the instrument `branch`. Corridor rows
are not entities; their IDs are derived on demand.

Dates are `DATE`; timestamps are `TIMESTAMPTZ` and are cast to text before leaving DuckDB.

## Identity

`ids.py` builds `type:authority:native-id` IDs. Authorities in use: `iso`, `csa`, `hub`, `bloc`,
`m49` (World) for places; `ror`, `cik`, `local` for orgs; `orcid`, `openalex`, `local` for
persons; `doi`, `arxiv`, `pmid` for works; `fr`, `celex`, `polymarket` for instruments.
arXiv DOIs (`10.48550/arxiv.*`) become `work:arxiv:*`, which matches research-digest IDs, so
an OpenAlex work and a digest item share one `event_id`. A Federal Register instrument is named
after the first document seen for its RIN and keeps that ID; later documents become aliases.

## Places and roll-up

Places, their parents, and the hub matching rules live in `<packs_dir>/places.toml` (seeded from
bundled `registry/places.toml` on `init`). A hub attributes sources by OpenAlex institution
distance and country, US ZIP prefix, or EDGAR city and state or country code. `store.rollup_cte()`
expands each `event_place` row to every ancestor reachable through `place_relation` rows valid on
the event date; `treated_as` rows count only when a regime is named. Weights from distinct leaves
add, so a paper split across Boston and the Bay Area counts once for the US.

## Metrics

`metrics.build` rebuilds the table for week, month, and quarter grains, both countings, every
topic and its ancestors (`topic:*` is every event), and every scope: places through the
roll-up, World (`place:m49:001`, every event including those without a place), and corridors.
Aggregations support `count`, `sum_value_usd`, and currency-locked `sum_value` (`e.currency =
m.currency AND e.value IS NOT NULL`, requiring a non-null `currency` on `metric_def`) so non-USD
packs aggregate natively without mixing units.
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
| `ingest form-d` | EDGAR full-text search, Form D XML | `round.closed`, `fund.closed` | Listing is anonymous; enrichment needs `SEC_USER_AGENT`; only operating companies raise rounds, while pooled funds, `Business Trust` and `Other` entity types, and financial industries are funds; directors of a company in another hub are the origin (`basis: related_person`); amendments supersede |
| `ingest federal-register`, `ingest eur-lex` | Federal Register, EUR-Lex SPARQL | `instrument.stage_changed` | Watched in `registry/policy.toml`; targets from title and abstract |
| `ingest csl` | Consolidated Screening List | `listing.added` | Entity List entries with an address in a seed hub |
| `ingest polymarket` | Polymarket | none | Contract prices into `series`; contracts are instruments related to places |
| `refresh` | all of the above | | Trailing window, then `metrics build`; one failing source does not stop the rest |

## Map and card stream

`api.View` is the query: layer, window, topic, zoom, bounding box, and an optional bloc. Each
zoom level shows one place level, and corridors only between places of that level: countries
below zoom 2.5, hubs below 7.5, and hubs with their institutions above. A bloc is never a
bubble; selecting one rings its members at the current level (membership dated to the window's
end) and puts the bloc's metric cards first. The window picks the grain: weeks up to half a
year, months up to three years, then quarters.

Each layer's label, color, default span (`window_days`), place metrics, corridor metric, and
order come from `layer_def` (exposed by `/api/meta` via `layers`, `layer_defs`, and
`metric_labels`), so mounting a new pack adds its layers to the API and UI without code edits.
Each layer opens on its own default window (`api.layer_windows`), which ends at the layer's
latest data and spans its configured `window_days` (for the seed `ai-bio` pack: 56 days for
research, capital, and opinion, 1096 days for policy, and 3653 days for talent). Once the user
sets dates, switching layers keeps them; an empty window says so in the stream with the layer's
data range and an offer to show its default window.

The UI orders the stream with the pinned card first, then metric cards, view and dig syntheses,
instrument and market cards, and highlight and reading cards. Place metrics stay in registry
order, so company rounds come before funds, followed by metrics for corridors whose arcs cross
the view. When available, the selection's profile appears just below the pinned card or at the
top. The `All | Syntheses | Highlights` filter pills keep metrics and the profile visible.
`Syntheses` shows view and dig cards, and `Highlights` shows the other non-metric cards.
Stored cards match places in view or their ancestors, and superseded cards are hidden. The
stream header counts unplaced cards on the layer and window, and `/api/unplaced` lists them
with a text filter.

The top-bar **Views** list fetches active view cards from `/api/views`. Its `q` filter matches
the title, slug, or summary. Choosing a view pins it and focuses its places on the map. An
inline preview opens a sandboxed `<iframe class="view-frame">` with scripts enabled. Stream
updates keep the open iframe attached to the DOM, including while its card is hidden, so the
view retains its browsing context and interaction state.

The map accepts `region-atlas:focus` messages when `event.source` matches the `contentWindow`
of a visible view preview. It validates `place_id` or a `corridor_id` with two distinct ends
against known places, then focuses the map and pins the sending view.

A bounding box with west greater than east crosses the antimeridian; the page wraps MapLibre's
unbounded longitudes into one. Metrics whose events are all year-precision (`person.moved`) use
year periods summed from the stored quarters, since the metric table has no year grain. Each
metric card carries `previous`, its total over the window of equal length ending before the
first period, or null when that window has a source gap or a period no job ingested.

The selected place or corridor narrows the stream and is drawn in blue on the map; it is dropped
when its places are not drawn at the current zoom. `api.Scope` names what a drill-down is about
(a place or a corridor, optionally a metric and an entity), and `_scoped_sql` selects its events
the way the metrics count them: the place's fractional weight through the same roll-up and place
roles, or weight 1 for events between a corridor's ends. `/api/events` pages those events (a
metric card's events sum to its value), `/api/profile` ranks a place's entities per layer group
(an event's share splits evenly among its entities of the group) and topics against the previous
window and lists sources not ingested for it, and `/api/sessions` lists current dig cards. The
page keeps layer, topic, bloc, picked dates, map centre and zoom, and the selection in the URL
hash with `history.replaceState`.

## Dig sessions

`dig.run` invokes an external runner CLI (`agent-run` by default, or `$REGION_ATLAS_AGENT_CMD`)
with `--permissions read-only --output events` in a subprocess:

- `agent` selects either a fallback profile (`profile:deep`, the default, or `profile:light`) or
  an explicit `<runner>/<model>` (with optional `--effort`) discovered via `<runner-cmd> --list`
  and exposed to the page on `/api/meta` (`agents.options`). Both the map dig popup and each stored
  dig card provide a model `<select>` element so the user can either keep automatic quota/auth
  fallback or pin a specific model for a new dig or card refresh.
- Before launching the runner, `dig.py` builds a read-only JSON snapshot of the footprint's
  store metrics, entity/topic profiles, and recent events and includes it in the prompt, so
  runners need no shell or write permissions. When `--vault` is attached, `cwd` is the vault
  (under the runner's `read-only` permission set) and, if available on `PATH`, the project skill
  inventory helper (`agent-skill-inventory --project <vault>`, or
  `$REGION_ATLAS_SKILL_INVENTORY_CMD`) is appended; without `--vault`, `cwd` is the session
  directory and personal notes are unavailable.
- The runner returns one structured card JSON block in its final reply. `dig.py` extracts it,
  fetches each evidence source (`evidence/sha256/` snapshot, `work:arxiv:` abstract page, or
  vault file), verifies each quotation with `evidence.locate`, marks the card `private` if any
  step or evidence touched the vault, and writes self-contained YAML frontmatter + Markdown to
  `<packs_dir>/<pack>/cards/<id>.md` before indexing `store.duckdb`. `proposed_events` are stored
  as `inferred`.

The server answers only requests whose `Host` is 127.0.0.1, localhost, or [::1] on its port,
which defeats DNS rebinding, and POSTs must come from the same origin.

`question_key` hashes the sorted footprint, layer, topic, and normalized question. A click first
calls `/api/dig/lookup`, which returns cards with that key or asked about the same places, layer,
and an overlapping window (the trigger is stored on the card). Refresh starts a new session
(using the model or profile chosen on the card's selector) whose card supersedes the old one.
Staleness counts non-inferred events of the card's layer observed on its places since `as_of`.
Export writes a draft into `--export-dir` and refuses to overwrite (exclusive-create mode).

Each session writes `sessions/<id>/context.json` and `transcript.jsonl` (one runner event or
broker note per line with a `ts`); `steps.Timeline` parses `claude`, `codex`, `pi`, and
`antigravity` event streams as well as legacy SDK transcripts.

### Progress timeline

`/api/dig` streams server-sent events: `step` (one row per tool call or narration block, upserted
by id), `text` (narration deltas from the SDK's partial messages, `include_partial_messages`),
`card` (as soon as `emit_card` stores it), `summary`, and `error`. `steps.Timeline` turns SDK
messages into steps: a plain-language label from the tool and its key argument, status paired from
the tool result (`running`, `done`, `failed`), timing, and details (SQL and row count, URL, search
query and result count, an excerpt). A step that touched the vault is private: its excerpt is
withheld from the live stream and from the stored timeline of a public card. `/api/timeline`
rebuilds a stored card's steps from its transcript with the same class. The page shows the steps
open while streaming, collapses them to a summary line when the card arrives, and keeps failed
steps and unverified quotations visible when collapsed.

### Markdown

Card bodies and narration render through `web/markdown.js`: vendored marked 18.2.0 and DOMPurify
3.4.17 (served from `/static/`, no CDN). Raw HTML in the source is escaped, DOMPurify keeps a
short tag list, and links keep only http(s) and relative targets and open in a new tab with
`rel="noopener noreferrer"`. `tests/web/markdown_check.js` is an assert-based check to run in the
served page's console.

## Evidence check

`evidence.locate` compares the sequence of letters and digits, casefolded, and maps the match
back to source offsets. Parsed PDFs drop dashes and Markdown adds emphasis marks, so punctuation
cannot be part of the check; a quotation of fewer than 12 letters or digits never verifies.

## Headless brief, SQL, cards, and dual-representation views

These CLI commands skip loading `$XDG_CONFIG_HOME/region-atlas/env`.

- `brief` assembles a read-only dossier for a place or corridor using the map's per-layer
  windows. `--days` changes each lookback from its layer's window end. The dossier includes
  compact metrics with coverage gaps and previous values, corridor directions, place profiles
  where available, policy instruments, markets, and active view and dig syntheses with evidence
  counts. `--topic` selects the topic and `--public-only` filters the syntheses by visibility.
- `sql` runs `dig.query_con` on a read-only connection with external access disabled inside
  a rolled-back transaction and caps output at 200 rows.
- `card search` returns active cards (including `note` cards from `vault_overlays`) with excerpts
  and evidence counts. It matches text case-insensitively in titles, questions, summaries,
  archived Markdown, evidence quotations and claims, and card attributes. Filters include place
  (with ancestors and descendants), layer (validated against `layer_def`), kind, topic (with
  descendants), and public visibility.
- `card emit`, `card show`, and `card export` handle card storage, inspection, and draft export.
  Emission accepts `--pack` (defaulting to `default_pack`), validates places and layer, checks
  quotations with `evidence.locate`, writes `<packs_dir>/<pack>/cards/<card_id>.md` with YAML
  frontmatter, and preserves `private` visibility across `supersedes`.
- `view register` takes standalone HTML and optional `--markdown` and `--data` companions, plus
  optional `--pack`. Slugs are unique across all packs. Under `<packs_dir>/<pack>/views/<slug>/`,
  it writes immutable `<card_id>.{html,md,json,meta.json}` archives for the supplied files and
  atomically replaces each current pointer (`index.html`, `index.md`, `data.json`, `meta.json`).
  Re-registering the slug supersedes its active card, inherits private visibility, and removes
  the pointers for omitted companions. If registration fails, it rolls back the database
  transaction, restores the previous pointers, and removes the new archives.
- `view list` lists active views. `view show <slug_or_card_id>` resolves an active revision and
  returns its metadata, archived Markdown text, and parsed JSON data when present.

The local server resolves active view files from `<packs_dir>/<pack>/views/<slug>/` via `card.pack`
and serves them at `/views/<slug>` (HTML), `/views/<slug>.md` (Markdown), and `/views/<slug>.json`
(JSON). These routes use `Content-Security-Policy: sandbox` with scripts allowed and an opaque
origin, which isolates view scripts from the map's same-origin `/api/*` endpoints.
