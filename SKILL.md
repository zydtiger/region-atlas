---
name: region-atlas
description: Use region-atlas for one-shot regional `brief` dossiers, `card search`, verified evidence cards, multi-model digs, and dual-representation `view` artifacts with standalone HTML and optional Markdown/JSON.
---

# Use region-atlas

Use the installed `region-atlas` executable (or `uv run region-atlas` when working directly inside the `region-atlas` source checkout). Run `region-atlas --help` and `<subcommand> --help` before relying on remembered syntax.

Pass the root `--json` flag (`region-atlas --json <command> ...`) whenever structured IDs, counts, or verification statuses are needed.

## Storage and security boundaries

- **Domain packs directory (`<packs_dir>`):** Resolved from `$REGION_ATLAS_PACKS_DIR`, then `$XDG_CONFIG_HOME/region-atlas/config.toml` (`packs_dir`, `default_pack`, optional read-only `vault_overlays`), falling back to `$XDG_DATA_HOME/region-atlas/packs`. Holds shared `places.toml` and one `<pack>/` subdirectory per domain pack (`pack.toml`, `cards/*.md` with YAML frontmatter, `views/<slug>/` with `<card_id>.meta.json` and active pointers, `events/*.jsonl`, and `series/*.jsonl`).
- **Runtime data directory (`$XDG_DATA_HOME/region-atlas`):** Defaults to `~/.local/share/region-atlas`. Holds `store.duckdb` (a pure derived read-model index rebuildable offline via `region-atlas index`), `evidence/sha256/` (immutable content-addressed source snapshots), and `sessions/`.
- **Config & ingest credentials (`$XDG_CONFIG_HOME/region-atlas/`):** `config.toml` configures `packs_dir`, `default_pack`, and optional read-only `vault_overlays`; `env` (mode `0600`) holds `OPENALEX_API_KEY` and `SEC_USER_AGENT`. Non-ingest commands (`brief`, `sql`, `card`, `view`, `dig`, `serve`, `index`, `migrate`) never load `env`.
- **Immutability & provenance:**
  - `derivation = 'inferred'` events proposed by agents never enter aggregated metrics.
  - `sum_value` metrics lock to a single `currency` so native-currency series (such as `CNY`) never mix with `USD` or other units.
  - Pack identifiers (`layer`, `event_type`, `metric_id`, `topic_id`, and view `slug`) must be unique across mounted packs; collisions fail fast.
  - Cards and views are never edited in place; updates set `supersedes` to replace the older card ID while keeping history intact.
  - `verified = true` on an evidence row is set strictly by `evidence.locate` matching at least 12 letters/digits verbatim in the fetched source snapshot or note. Paraphrases fail verification.
  - Referencing any file under `--vault` marks the resulting card `private`, and any later refresh or superseding card inherits `private`. Read-only `vault_overlays` notes with `places:` in YAML frontmatter index as `kind = 'note'`, `visibility = 'private'` without mutating the vault.
- **Notes vault handoff:** When a task needs `--vault` (read-only personal notes context) or `--dir` (`card export` draft target), resolve the vault root and draft export directory from caller instructions or active workspace conventions—never guess or hardcode personal filesystem paths.

## Core commands

### 1. Initialize, index, migrate, and refresh sources

```bash
region-atlas --json init
region-atlas --json index
region-atlas --json migrate [--target /path/to/packs] [--prune-legacy]
region-atlas --json refresh --days 21 [--pack PACK]
region-atlas --json ingest <openalex|nih|nsf|form-d|federal-register|eur-lex|csl|polymarket|talent|digest> [--pack PACK] ...
region-atlas --json metrics build
```

`index` rebuilds `store.duckdb` deterministically from `<packs_dir>/places.toml`, every `<packs_dir>/<pack>/`, optional `vault_overlays`, and `sessions/*/context.json`, verifying citations offline against `evidence/sha256/`. `migrate` exports a legacy `store.duckdb` workspace into self-contained pack files, rebuilds and checks full parity, and removes legacy `cards/`, `views/`, and `opinion/` when `--prune-legacy` is passed.

### 2. Survey a region, then query metrics or store tables (read-only)

Start with `brief` to survey a place or corridor across layers before writing custom SQL.

```bash
region-atlas --json brief <place_or_corridor> [--topic TOPIC] [--days N] [--public-only]
```

Use a place ID or a corridor such as `place:hub:hong-kong~place:hub:london`.
The dossier includes per-layer windows and metrics, place profiles where available, policy
instruments, markets, and active dig and view cards. `--days` looks back from each layer's
window end. `--public-only` limits the synthesis cards to public ones.

```bash
region-atlas --json metrics query --metric papers --topic topic:ai --scope place:csa:148 --grain week
region-atlas --json sql "SELECT entity_id, name, kind FROM entity WHERE entity_type = 'place' ORDER BY kind, entity_id"
```

`sql` accepts a single `SELECT` or `WITH` query, disables external DuckDB access, runs inside a rolled-back read-only transaction, and returns at most 200 rows. Key tables:
- `layer_def(layer, pack, label, color, window_days, place_metrics, corridor_metric, sort_order)` and `metric_def(metric_id, event_types, unit, currency, label, aggregate, scope_kind, ...)`
- `entity(entity_id, entity_type, name, kind, lat, lon, attrs, redirect_to)` and `place_relation(child, parent, relation, regime, valid_from, valid_to)`
- `event(event_id, event_type, occurred_at, value, currency, value_usd, derivation, source, source_url, producer, title, attrs)` with edge tables `event_entity`, `event_place`, `event_topic`
- `metric(scope_id, topic_id, period_start, grain, metric_id, counting, direction, value, coverage)`
- `card` (including `pack`, `kind` in `dig|view|highlight|reading|note`), `card_place`, `card_entity`, `card_topic`, `card_evidence`, and `evidence`

### 3. Search and archive evidence cards (`card`)

Search active cards by metadata, archived Markdown, or evidence quotations and claims.
Repeat `--place` to include several places and their ancestors and descendants. A `--topic`
filter also matches descendant topics. `--limit` defaults to 20 and accepts 1–100.

```bash
region-atlas --json card search [--place PLACE ...] [--layer LAYER] [--kind KIND] [--topic TOPIC] [-q QUERY] [--public-only] [--limit N]
```

Emit a structured regional synthesis card with verbatim-checked quotations (from `http(s)://` URLs, `work:arxiv:<id>`, or an allowed `--vault` note path):

```bash
region-atlas --json card emit --file card.json [--pack PACK] [--vault /path/to/vault] [--supersedes <old_card_id>]
region-atlas --json card show <card_id>
region-atlas card export <card_id> --dir /path/to/drafts
```

`card.json` schema:

```json
{
  "title": "Short headline answer",
  "summary": "One-sentence takeaway",
  "body": "Markdown synthesis",
  "layer": "policy",
  "start": "2026-01-01",
  "end": "2026-12-02",
  "topic": "topic:bio.pathology.computational",
  "question": "Question this card answers",
  "places": [
    {"place_id": "place:hub:hong-kong", "role": "subject"},
    {"place_id": "place:iso:US", "role": "issuer"}
  ],
  "topics": ["topic:bio.pathology.computational"],
  "evidence": [
    {
      "source": "https://www.ecfr.gov/...",
      "quote": "exact verbatim substring of at least 12 letters or digits",
      "claim": "Specific factual claim backed by this quotation"
    }
  ],
  "private": false
}
```

Always check the returned `evidence[].verified` booleans in the `--json` output and fix any paraphrased or truncated quote that failed verification.

### 4. Run multi-model dig investigations (`dig`)

Delegate an end-to-end regional investigation through the configured multi-model runner (`agent-run` by default, overridable via `$REGION_ATLAS_AGENT_CMD`):

```bash
region-atlas --json dig \
  --place place:hub:hong-kong \
  --layer talent \
  --question "What changed in cross-border hospital AI hiring?" \
  [--pack PACK] \
  --agent profile:deep
```

`--agent` accepts either a fallback chain (`profile:deep`, `profile:light`) or a pinned `<runner>/<model>` (with optional `--effort low|medium|high`).

### 5. Register dual-representation views (`view`)

Register standalone HTML for interactive use and optional Markdown and JSON for headless use.
The view appears in the map stream. Re-registering the same `--slug` supersedes the previous
revision.

```bash
region-atlas --json view register dashboard.html \
  --slug global-hub-audit \
  --title "Global Hub Audit" \
  --summary "Interactive comparison across hubs" \
  --place place:hub:hong-kong \
  --place place:csa:148:target \
  [--pack PACK] \
  [--markdown summary.md] [--data data.json] \
  [--topic topic:ai] \
  [--private]

region-atlas --json view list
region-atlas --json view show <slug_or_card_id>
```

`view show` reads the active revision and returns its metadata, Markdown text, and parsed JSON
when those companions are available.

Standalone HTML views open in a normal browser tab or a sandboxed iframe. Define the view's own
`:root` CSS variables, fonts, and styles so it renders independently of chat or IDE iframe theme
tokens. An inline preview can steer the map from its script with `postMessage`.

```js
window.parent.postMessage({type: "region-atlas:focus", place_id: "place:hub:hong-kong"}, "*");
```

Use `corridor_id` with a `corridor:<place_id>~<place_id>` value to focus a corridor.

### 6. Serve the local map and sandboxed views

```bash
region-atlas serve [--host 127.0.0.1] [--port 8765] [--vault /path/to/vault] [--export-dir /path/to/drafts]
```

Serves the MapLibre + card-stream UI at `http://127.0.0.1:8765` and serves registered HTML artifacts at `/views/<slug>` inside an isolated `Content-Security-Policy: sandbox` origin.
