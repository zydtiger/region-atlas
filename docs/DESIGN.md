# Region Atlas design

Copied from the design note of 2026-11-10. This is the specification; `ARCHITECTURE.md` records where the code deviates or adds detail.

## Goal

A map-centric, card-centric spatial frontend over self-contained domain packs. The seed pack monitors regional activity in AI, biotech, and medical research across research output, capital, talent, policy, and opinion for hubs such as the Bay Area, Boston, Hong Kong, and Shenzhen, and additional packs (such as regional fiscal credit or infrastructure) mount alongside it over the same place graph. The dashboard is incomplete by design: exploring a place or a relationship sends an agent to fetch what is missing, and the answer stays on the map for next time.

## Decisions

- Standalone project outside the notes vault. The dashboard does not index or parse the vault by default. Vault content reaches it either as private cards from a local agent session or as an explicit read-only overlay of place-tagged notes.
- Domain definitions and research deliverables live as self-contained plain files inside domain packs (`<packs_dir>/<pack>/`). Runtime state (`store.duckdb`, `evidence/sha256/`, `sessions/`) stays separate under `$XDG_DATA_HOME/region-atlas`, and `store.duckdb` is a pure derived index that can be deleted and rebuilt from the pack files.
- Existing CLIs and automations are reused at the artifact boundary. The dashboard consumes their outputs and changes none of them.
- Geography is a required dimension of every card, shared across all packs through one canonical `places.toml` graph.
- Corridors, meaning relationships between two places, are entities alongside places.
- The interface has two bound panes, the map and the card stream. There is no separate hub panel.
- The notes vault is written only on explicit export, into a configured draft directory.

## Geographic Model

Places nest in four levels:

| Level | Examples |
| --- | --- |
| Hub | Bay Area, Boston, Hong Kong, Shenzhen |
| Subnational | California, Guangdong |
| Country | US, CN |
| Bloc | EU, GBA, Five Eyes |

A corridor is a pair of places, for example US-CN, HK-Shenzhen, or Bay Area-Boston. It is drawn as an arc and carries four kinds of flow:

| Flow | Endpoints | Source |
| --- | --- | --- |
| Capital | Investor HQ to company HQ | SEC Form D, news extraction |
| Talent | Affiliation moves, cross-border coauthorship | OpenAlex |
| Control | Issuing jurisdiction to target jurisdiction | BIS Entity List, OFAC, CFIUS, MOFCOM |
| Supply | Supplier to buyer | Filings, UN Comtrade |

Hong Kong shows why corridors are needed: its state is set mostly by its corridors with Shenzhen and with the US, which hub-level metrics do not show.

## Data Model

Three kinds of record: entities (things that persist), events (things that happen, the fact table), and relations (slowly changing links between entities). Metrics are aggregates of events over `place × topic × period`. Everything shown must land on that cube.

Agent-written narrative is stored apart from source-derived metrics. An agent may propose new events, but they carry a provenance mark and do not enter aggregates directly.

## Keys

### Identity

IDs are namespaced strings of the form `type:authority:native-id`. An existing authority is reused wherever one exists; a local ID is minted only when none does. An `alias` table maps every other external ID to the canonical one, unique on `(authority, native_id)`.

| Entity type | Canonical authority | Example | Fallback |
| --- | --- | --- | --- |
| `place` country | ISO 3166-1 | `place:iso:US` | None needed |
| `place` subnational | ISO 3166-2 | `place:iso:US-CA` | None needed |
| `place` hub | US CBSA or CSA code | `place:csa:488` | `place:hub:shenzhen`, with GeoNames ID as alias |
| `place` bloc | Minted | `place:bloc:eu` | None needed |
| `org` | ROR for research bodies, LEI or SEC CIK for companies and funds | `org:ror:00za53h95` | `org:local:<slug>`, with web domain as alias |
| `person` | ORCID, else OpenAlex author ID | `person:orcid:0000-0002-1825-0097` | `person:local:<slug>` |
| `work` | DOI, else arXiv, else PMID, written as the `papers` reference | `work:arxiv:2611.03815` | None needed |
| `instrument` | Congress bill number, Federal Register document number, CELEX, CourtListener docket | `instrument:celex:32024R1689` | `instrument:local:<slug>` |
| `topic` | Own controlled tree | `topic:ai.compute.chips` | None needed |
| `corridor` | Derived from two place IDs, sorted | `corridor:place:iso:CN~place:iso:US` | None needed |

Choices behind the table:

- `org` is one type with an `org_kind` attribute (university, company, fund, agency, court, legislature). The same organization can be a company, a research institution, and an investor, so the role belongs on the edge to an event, not on the entity.
- `instrument` is an entity because a bill, rule, or case persists across many events. Introduction, passage, an injunction, and a reversal are stage-change events on one instrument.
- Tickers are aliases, not IDs, because they change. Security-level data stays in finresearch.
- A corridor has no direction. Direction lives on the event.
- `work` IDs drop the arXiv version suffix and match the `id` field in the research-digest run files, so the join needs no mapping.
- Merging two entities writes a redirect on the losing ID. IDs are never deleted.
- A name that cannot be resolved with confidence goes into a `mention` table with its surface string and context, instead of being forced onto an entity.

### Place hierarchy

Places form a graph, not a tree. A `place_relation` row has `child`, `parent`, `relation`, `valid_from`, and `valid_to`.

| Relation | Meaning | Example |
| --- | --- | --- |
| `admin_parent` | Administrative containment | Guangdong under CN |
| `member_of` | Bloc or region membership | Hong Kong in GBA |
| `treated_as` | Legal treatment under a named regime | Hong Kong treated as CN under US export controls |

The validity interval matters: legal treatment changes over time, and a roll-up must use the hierarchy that was valid at the event's time.

### Topic

One small controlled tree, on the order of fifty nodes, shared across all layers, for example `ai.foundation-models`, `ai.compute.chips`, `bio.pathology.computational`. Mapping tables translate OpenAlex topics, arXiv categories, and the research-digest `field` label into it. Free-form keywords are a separate `term` table used for burst detection and are not topics.

### Event

One core `event` table with the shared keys, and a JSON `attrs` column for type-specific detail.

| Key | Content |
| --- | --- |
| `event_id` | Deterministic: `evt:<authority>:<native-id>[:<subtype>]`. Re-ingesting the same source record yields the same ID |
| `event_type` | Controlled registry, for example `work.published`, `grant.awarded`, `round.closed`, `fund.closed`, `instrument.stage_changed`, `listing.added`, `person.moved`, `opinion.signal` |
| `occurred_at`, `time_precision` | When it happened, and whether that is known to the day, month, quarter, or year |
| `effective_from`, `effective_to` | Validity period, for policy and grants |
| `observed_at` | When the dashboard ingested it |
| `revision`, `superseded_by` | Amended filings and corrected records |
| `value`, `unit`, `currency`, `value_usd`, `value_kind` | Magnitude. `value_kind` is `exact`, `reported`, `estimated`, or `range` |
| `derivation` | `source` (structured feed), `extracted` (model output with a verified quotation), or `inferred` (agent proposal) |
| `source`, `source_url`, `evidence_id`, `producer` | Provenance. `producer` is an ingest job and version, or a session ID |

`layer` is a property of the `event_type` registry entry, not a field on the event. Layers, event types, topics, and metric definitions are declared in each pack's `pack.toml` rather than hardcoded in the frontend or read model.

Three edge tables hang off an event:

| Table | Keys | Purpose |
| --- | --- | --- |
| `event_entity` | `event_id`, `entity_id`, `role` | Who took part, for example `author`, `affiliation`, `lead_investor`, `investor`, `recipient`, `funder`, `sponsor`, `plaintiff`, `defendant`, `court` |
| `event_place` | `event_id`, `place_id`, `role`, `weight`, `basis` | Where it counts. `role` is `subject`, `issuer`, `target`, `origin`, or `destination` |
| `event_topic` | `event_id`, `topic_id`, `weight`, `method` | What it is about |

`event_place` is stored at the finest known level and rolled up through `place_relation` at query time. `weight` holds the fractional share, so a paper from three institutions in two hubs does not count three times; whole counting stays available by ignoring it. `basis` records how the place was assigned (`affiliation`, `hq`, `jurisdiction`, `mention`).

### Relation

`relation(subject, predicate, object, valid_from, valid_to, evidence_id)` for slowly changing links: `affiliated_with`, `subsidiary_of`, `located_in`, `advises`. `located_in` carries a `site_kind` of `hq`, `lab`, or `office`, because headquarters and activity often sit in different hubs. A change in a person's `affiliated_with` across two hubs is what generates a `person.moved` event and a talent flow on the corridor.

### Metric

A metric row is keyed by `(scope_id, topic_id, period_start, grain, metric_id, counting)`.

- `scope_id` is a place or a corridor. Corridor rows also carry `direction`.
- `grain` is week, month, or quarter.
- `metric_id` points to a registry entry that fixes the event types, unit (and required currency when aggregating non-USD native amounts via `sum_value`), allowed `derivation` values, and a definition version.
- `counting` is `fractional` or `whole`.
- `coverage` marks periods where a source reported a gap.

Sums never mix `value_kind` values or units.

### Opinion and prices

Posts are evidence, not events. An `opinion.signal` event is a cluster of posts about one target (an entity or an instrument) with a `stance` and a `public` key of `x` or `xhs`. Prediction-market contracts are `instrument` entities, and their prices sit in a separate `series(series_id, ts, value)` table, outside the event table.

### Evidence, session, card

- `evidence_id` is the SHA-256 of `(source_ref, start, end, quote)`. `source_ref` is a `work` ID, a social item ID in the social-digest form (`x:…`, `xhs:…`), or a URL with a capture hash.
- `session_id` and `card_id` are ULIDs, so they sort by time.
- A dig card also has a `question_key`, the hash of its sorted footprint, layer, topic, and normalized question. A repeated click finds the earlier card through this key.
- `card_place`, `card_entity`, and `card_topic` mirror the event edge tables, so the card stream and the metrics answer the same map query.

## Layers and Sources

| Layer | Census source | Geo attribution | Reliability |
| --- | --- | --- | --- |
| Research | OpenAlex, arXiv, bioRxiv, medRxiv, PubMed | Institution affiliation | High |
| Grant | NIH RePORTER, NSF Awards, HK RGC and ITF | Institution | High |
| Capital | SEC Form D, news extraction, optional paid data | Company and investor HQ | Medium |
| Policy | Federal Register, Congress.gov, CourtListener, BIS, OFAC, State Council, MOFCOM, CAC, HK LegCo, EUR-Lex, GDELT | Issuer and target jurisdiction | High |
| Opinion | X, Xiaohongshu, HN, prediction markets | The place being discussed, not the author's location | Low |

Each policy instrument carries a `branch` (legislative, executive, judicial), and each of its stage-change events carries a `stage` (proposed, passed, in effect, enjoined, struck down). One regulation from proposal to court reversal is one instrument with a sequence of events.

For opinion, X and Xiaohongshu are two publics. The same event shown side by side from both is itself a geopolitical view. Prediction markets are preferred over sentiment scores because they are priced.

## Interface

- The map is the query. Viewport, time window, and layer decide what the card stream shows.
- The card stream is the result. Hovering a card highlights its footprint on the map, a place or an arc.
- Semantic zoom: world level shows countries, blocs, and corridors; region level shows hubs; hub level shows institutions and companies as points.
- Metrics are cards of `kind: metric` with a sparkline, sorted to the top of the stream.
- A card without `places` does not appear in the main view, only in search.

## Cards, Sessions, Evidence

Evidence is one claim with an exact quotation, a source reference, offsets, and a `verified` flag set by a program check that the quotation occurs in the source. This is the shape both digests already use.

A session is one agent run. It records the trigger context (footprint, layer, window, question), the parent session, the agent session ID for resume, the transcript path, and status. Sessions are append-only.

A card is the unit the interface shows. Fields: question, body or pointer, `places[]` with roles (`subject`, `issuer`, `target`, `origin`, `destination`), entities, topic, covered time window, `as_of`, evidence IDs, producing session, `supersedes`, status, and `kind`.

| Producer | Stored in `store.duckdb` | Source of truth on disk |
| --- | --- | --- |
| Dig session or `card emit` | Derived index row | `<packs_dir>/<pack>/cards/<id>.md` (YAML frontmatter + Markdown body) |
| Registered view | Derived index row | `<packs_dir>/<pack>/views/<slug>/` (`<id>.{html,md,json,meta.json}` + active pointers) |
| Ingest job or external feed | Derived index rows | `<packs_dir>/<pack>/events/*.jsonl` and `series/*.jsonl` |
| Digest run | Derived index row and pointer | Run directory (or exported pack JSONL) |
| finresearch case | Derived index row and pointer | Case `reports/` |

Rules:

- Clicking looks up cards by `places × layer × time window`. This is how earlier conversations come back.
- Refresh creates a new card that supersedes the old one. Cards are never edited in place.
- Staleness depends on how many new events landed on the footprint since `as_of`, not on a fixed TTL.

```text
<packs_dir>/                   # configured in $XDG_CONFIG_HOME/region-atlas/config.toml
│                              # (e.g. ~/Documents/Region Atlas; fallback $XDG_DATA_HOME/region-atlas/packs)
├── places.toml                # shared place graph and roll-up relations across all packs
└── <pack>/                    # e.g. ai-bio, cn-credit
    ├── pack.toml              # layers, event_types, metrics, topics, topic_map
    ├── cards/<id>.md          # self-contained YAML frontmatter + Markdown synthesis
    ├── views/<slug>/          # index.html, index.md, data.json, meta.json + <id>.* archives
    ├── events/<source>.jsonl  # idempotent event, entity, relation, window, and gap records
    └── series/<source>.jsonl  # instrument price / indicator series

$XDG_DATA_HOME/region-atlas/   # default ~/.local/share/region-atlas (machine runtime & index)
├── store.duckdb               # pure derived read-model index rebuilt from <packs_dir>
├── evidence/sha256/           # content-addressed source snapshots for offline verification
└── sessions/<id>/             # context.json, transcript.jsonl

$XDG_CONFIG_HOME/region-atlas/ # default ~/.config/region-atlas
├── config.toml                # packs_dir, default_pack, optional read-only vault overlays
└── env                        # mode 0600 ingest credentials (never loaded by serve/dig/brief)
```

Human- and agent-readable domain files live in `<packs_dir>`, runtime index and verification snapshots live in `$XDG_DATA_HOME/region-atlas`, and configuration and credentials live in `$XDG_CONFIG_HOME/region-atlas`. Deleting `store.duckdb` loses no domain data; `region-atlas index` rebuilds the entire store from `<packs_dir>` and re-verifies citations against `evidence/sha256/`.

## AI Integration

Batch tier, scheduled through `automationctl`: ingestion, entity resolution, topic classification, funding extraction from news, and periodic digests. Its outputs are facts in the store.

Interactive tier:

1. A place, a corridor, or a boxed region with a time range offers a dig action. The dashboard packs footprint, layer, and window into a prompt.
2. A local broker starts a headless agent session on this machine. It has the machine's own skills and file access, plus two dashboard tools: query the local store, and emit a card.
3. The reply streams into the card stream and is saved as a card with evidence, timestamp, and session ID.
4. The next click on the same footprint shows existing cards with their staleness, then offers refresh or resuming the original session.

A dig on a public company opens or creates a finresearch case instead of a generic session, so valuation work keeps its lineage and validation.

## Reuse of Existing Tools

Three layers: the CLI owns logic, `automationctl` owns the schedule, the dashboard owns the store and the view. Dashboard ingestion follows the same shape: a standalone CLI invoked by scheduled `automationctl` tasks.

| Tool | Role | Gap |
| --- | --- | --- |
| `papers-cli` | Canonical paper ID and full text; called inside dig sessions | No affiliation or citation data |
| `research-digest` | Topic-level stream and weekly highlights | Authors are names only |
| `social-digest` | Opinion evidence and cards | Current config is too narrow |
| `finresearch` | Company deep dives, linked by `case_id` | None |
| `agent-news-alert` | RSS source list only | Not worth integrating further |

Digest runs are imported by a scan in the dashboard's own ingest task, idempotent by run ID. The existing digest tasks stay untouched and their success does not depend on the dashboard.

Findings from the run directories:

- `research-digest` writes to `~/.local/state/research-digest/runs/<date>/`. The 2026-11-09 run had 5207 collected and 4364 scored items, each with `field`, `novelty`, `impact`, `credibility`, and a papers reference as `id`. `scored.jsonl` is usable for `topic × week` counts. `cards.json` (30 items) and `readings.json` (9 items with verified claims) are highlights only.
- Hub attribution for those items needs a join to OpenAlex on `id`, which lags for new preprints.
- `manifest.json` records `gaps`. Counts must carry the gap mark, or a failed source reads as zero.
- `social-digest` writes to `~/.local/state/social-digest/runs/<since>_<until>/`. The last weekly run had 20 collected items and 2 cards from one X query and one Xiaohongshu query. The Opinion layer needs a separate config and run directory through `--config`, with queries written per corridor issue in each provider's language. This costs provider credits.

## Relation to the Vault

The dashboard and the vault are separate systems. The dashboard has no vault adapter, no knowledge of note formats, and no scheduled import of notes. The only bridge is a local agent session.

- A session started from the dashboard is an ordinary local agent session. It discovers notes through whatever workspace or user skills are installed on the host, the same way any other session does.
- When a vault path is attached, the broker starts the session with read-only access to the vault directory, so project skills defined in the vault load alongside host skills.
- What the session finds comes back as ordinary dig cards. A card built from a note holds the excerpt as evidence, with the note path as `source_ref`, and is marked `visibility: private`.
- A private card is a snapshot. It goes stale like any other card and is refreshed by running the session again. Nothing in the dashboard updates when a note changes.
- Personal context on the map, such as watched PIs or application deadlines, is a saved dig question that can be rerun, not a standing layer.
- A session that has read vault notes keeps personal details out of its web search queries.
- Writes to the vault happen only on an explicit export of a card into the configured draft directory.

Scheduled note-writing automations inside a vault are not card producers; their Markdown notes are reachable through a dig session like any other note when `--vault` is attached.

Digest run directories are different: they are machine artifacts with stable schemas outside the vault, so the scan import above still applies to them.

## Stack and First Scope

Local-first: DuckDB and Parquet, Python ingestion, MapLibre or deck.gl for the map, and one local server that brokers agent sessions.

First scope: five or six hubs, the Research and Grant layers, and the dig action with local sessions. Capital comes second, then Policy and Opinion with corridors.

## Open Questions

- Whether to pay for private funding data, which sets the ceiling of the Capital layer.
- Whether biotech and pathology form a topic tree parallel to AI or only the intersection with AI is tracked.
- Project name and repository.
