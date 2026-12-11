-- region-atlas store schema. Table and column names follow docs/DESIGN.md "## Keys".
-- Every statement is idempotent so `init` can run on an existing workspace.

-- Entities: places, orgs, persons, works, instruments, corridors.
-- `kind` holds the type-specific class: place level, org_kind, instrument branch.
CREATE TABLE IF NOT EXISTS entity (
    entity_id   VARCHAR PRIMARY KEY,
    entity_type VARCHAR NOT NULL,
    name        VARCHAR NOT NULL,
    kind        VARCHAR,
    lat         DOUBLE,
    lon         DOUBLE,
    attrs       JSON,
    redirect_to VARCHAR,          -- set on the losing ID of a merge; IDs are never deleted
    created_at  TIMESTAMPTZ NOT NULL DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS alias (
    authority VARCHAR NOT NULL,
    native_id VARCHAR NOT NULL,
    entity_id VARCHAR NOT NULL,
    PRIMARY KEY (authority, native_id)
);

-- Names that could not be resolved with confidence.
CREATE TABLE IF NOT EXISTS mention (
    mention_id  VARCHAR PRIMARY KEY,  -- sha256 of (source_ref, surface, context)
    surface     VARCHAR NOT NULL,
    context     VARCHAR,
    source_ref  VARCHAR,
    event_id    VARCHAR,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT current_timestamp
);

-- Place graph. `regime` names the legal regime of a `treated_as` row.
CREATE TABLE IF NOT EXISTS place_relation (
    child      VARCHAR NOT NULL,
    parent     VARCHAR NOT NULL,
    relation   VARCHAR NOT NULL CHECK (relation IN ('admin_parent', 'member_of', 'treated_as')),
    regime     VARCHAR NOT NULL DEFAULT '',
    valid_from DATE NOT NULL DEFAULT DATE '0001-01-01',
    valid_to   DATE NOT NULL DEFAULT DATE '9999-12-31',
    PRIMARY KEY (child, parent, relation, regime, valid_from)
);

CREATE TABLE IF NOT EXISTS relation (
    subject     VARCHAR NOT NULL,
    predicate   VARCHAR NOT NULL,
    object      VARCHAR NOT NULL,
    valid_from  DATE NOT NULL DEFAULT DATE '0001-01-01',
    valid_to    DATE NOT NULL DEFAULT DATE '9999-12-31',
    evidence_id VARCHAR,
    attrs       JSON,             -- e.g. {"site_kind": "hq"} on located_in
    producer    VARCHAR,
    PRIMARY KEY (subject, predicate, object, valid_from)
);

-- Registries, loaded from each pack's pack.toml on init and index.
CREATE TABLE IF NOT EXISTS layer_def (
    layer           VARCHAR PRIMARY KEY,
    pack            VARCHAR NOT NULL,
    label           VARCHAR NOT NULL,
    color           VARCHAR NOT NULL,
    window_days     INTEGER NOT NULL,
    place_metrics   VARCHAR[] NOT NULL,   -- the first one sizes the map bubbles
    corridor_metric VARCHAR,
    sort_order      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS event_type (
    event_type  VARCHAR PRIMARY KEY,
    layer       VARCHAR NOT NULL,
    description VARCHAR
);

CREATE TABLE IF NOT EXISTS metric_def (
    metric_id   VARCHAR PRIMARY KEY,
    event_types VARCHAR[] NOT NULL,
    unit        VARCHAR NOT NULL,
    derivations VARCHAR[] NOT NULL,
    sources     VARCHAR[] NOT NULL,     -- a gap in any of these marks World and corridor rows
    aggregate   VARCHAR NOT NULL,   -- count | sum_value_usd | sum_value (native `currency`)
    scope_kind  VARCHAR NOT NULL,   -- place | corridor
    version     INTEGER NOT NULL,
    description VARCHAR
);

-- Sources that attribute places; only their gaps mark place rows.
ALTER TABLE metric_def ADD COLUMN IF NOT EXISTS place_sources VARCHAR[];
-- Required for `sum_value`: only events in this currency are summed, so units never mix.
ALTER TABLE metric_def ADD COLUMN IF NOT EXISTS currency VARCHAR;
ALTER TABLE metric_def ADD COLUMN IF NOT EXISTS label VARCHAR;

CREATE TABLE IF NOT EXISTS topic (
    topic_id VARCHAR PRIMARY KEY,   -- topic:ai.compute.chips
    parent   VARCHAR,
    label    VARCHAR NOT NULL,
    keywords VARCHAR[]
);

-- Maps an external classification (openalex_subfield, arxiv, digest_field) to a topic.
CREATE TABLE IF NOT EXISTS topic_map (
    authority VARCHAR NOT NULL,
    native_id VARCHAR NOT NULL,
    topic_id  VARCHAR NOT NULL,
    PRIMARY KEY (authority, native_id)
);

-- Fact table.
CREATE TABLE IF NOT EXISTS event (
    event_id       VARCHAR PRIMARY KEY,
    event_type     VARCHAR NOT NULL,
    occurred_at    DATE NOT NULL,
    time_precision VARCHAR NOT NULL CHECK (time_precision IN ('day', 'month', 'quarter', 'year')),
    effective_from DATE,
    effective_to   DATE,
    observed_at    TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    revision       INTEGER NOT NULL DEFAULT 0,
    superseded_by  VARCHAR,
    value          DOUBLE,
    unit           VARCHAR,
    currency       VARCHAR,
    value_usd      DOUBLE,
    value_kind     VARCHAR CHECK (value_kind IN ('exact', 'reported', 'estimated', 'range')),
    derivation     VARCHAR NOT NULL CHECK (derivation IN ('source', 'extracted', 'inferred')),
    source         VARCHAR NOT NULL,
    source_url     VARCHAR,
    evidence_id    VARCHAR,
    producer       VARCHAR NOT NULL,
    title          VARCHAR,
    attrs          JSON
);

CREATE TABLE IF NOT EXISTS event_entity (
    event_id  VARCHAR NOT NULL,
    entity_id VARCHAR NOT NULL,
    role      VARCHAR NOT NULL,
    PRIMARY KEY (event_id, entity_id, role)
);

CREATE TABLE IF NOT EXISTS event_place (
    event_id VARCHAR NOT NULL,
    place_id VARCHAR NOT NULL,
    role     VARCHAR NOT NULL CHECK (role IN ('subject', 'issuer', 'target', 'origin', 'destination')),
    weight   DOUBLE NOT NULL DEFAULT 1.0,
    basis    VARCHAR NOT NULL,
    PRIMARY KEY (event_id, place_id, role)
);

CREATE TABLE IF NOT EXISTS event_topic (
    event_id VARCHAR NOT NULL,
    topic_id VARCHAR NOT NULL,
    weight   DOUBLE NOT NULL DEFAULT 1.0,
    method   VARCHAR NOT NULL,
    PRIMARY KEY (event_id, topic_id)
);

-- Source gaps, so a failed source never reads as zero.
CREATE TABLE IF NOT EXISTS source_gap (
    source       VARCHAR NOT NULL,
    period_start DATE NOT NULL,
    period_end   DATE NOT NULL,
    reason       VARCHAR NOT NULL,
    producer     VARCHAR NOT NULL,
    PRIMARY KEY (source, period_start, period_end, producer)
);

-- Windows each source has been ingested for, so a week no job covered reads as "no data"
-- rather than zero.
CREATE TABLE IF NOT EXISTS ingest_window (
    source       VARCHAR NOT NULL,
    period_start DATE NOT NULL,
    period_end   DATE NOT NULL,
    producer     VARCHAR NOT NULL,
    ingested_at  TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (source, period_start, period_end, producer)
);

-- Aggregates over place|corridor x topic x period. `direction` is '' for places
-- and `<from>><to>` for corridor rows; it is part of the key so both directions coexist.
CREATE TABLE IF NOT EXISTS metric (
    scope_id     VARCHAR NOT NULL,
    topic_id     VARCHAR NOT NULL,
    period_start DATE NOT NULL,
    grain        VARCHAR NOT NULL CHECK (grain IN ('week', 'month', 'quarter')),
    metric_id    VARCHAR NOT NULL,
    counting     VARCHAR NOT NULL CHECK (counting IN ('fractional', 'whole')),
    direction    VARCHAR NOT NULL DEFAULT '',
    value        DOUBLE NOT NULL,
    coverage     VARCHAR NOT NULL DEFAULT 'complete' CHECK (coverage IN ('complete', 'gap')),
    built_at     TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (scope_id, topic_id, period_start, grain, metric_id, counting, direction)
);

CREATE TABLE IF NOT EXISTS series (
    series_id VARCHAR NOT NULL,
    ts        TIMESTAMPTZ NOT NULL,
    value     DOUBLE NOT NULL,
    PRIMARY KEY (series_id, ts)
);

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id   VARCHAR PRIMARY KEY,   -- sha256 of (source_ref, start, end, quote)
    source_ref    VARCHAR NOT NULL,
    start         INTEGER,
    "end"         INTEGER,
    quote         VARCHAR NOT NULL,
    claim         VARCHAR,
    verified      BOOLEAN NOT NULL DEFAULT false,
    snapshot_path VARCHAR,
    captured_at   TIMESTAMPTZ NOT NULL DEFAULT current_timestamp
);

-- One agent run. Rows are never deleted; status moves forward only.
CREATE TABLE IF NOT EXISTS session (
    session_id        VARCHAR PRIMARY KEY,   -- ULID
    parent_session_id VARCHAR,
    agent_session_id  VARCHAR,
    trigger           JSON NOT NULL,         -- footprint, layer, window, question
    transcript_path   VARCHAR,
    status            VARCHAR NOT NULL CHECK (status IN ('running', 'done', 'failed')),
    started_at        TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    ended_at          TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS card (
    card_id      VARCHAR PRIMARY KEY,   -- ULID, or a deterministic key for imported pointer cards
    kind         VARCHAR NOT NULL,      -- metric | dig | highlight | reading | ...
    layer        VARCHAR,
    title        VARCHAR NOT NULL,
    question     VARCHAR,
    question_key VARCHAR,
    body_path    VARCHAR,               -- dig cards: cards/<id>.md
    pointer      VARCHAR,               -- other producers: path or URL of the body
    window_start DATE,
    window_end   DATE,
    as_of        TIMESTAMPTZ NOT NULL,
    session_id   VARCHAR,
    supersedes   VARCHAR,
    status       VARCHAR NOT NULL DEFAULT 'active',
    visibility   VARCHAR NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'private')),
    producer     VARCHAR NOT NULL,
    attrs        JSON
);

-- The pack whose files hold the card (`<packs_dir>/<pack>/cards|views/...`). DuckDB cannot add
-- a NOT NULL column with IF NOT EXISTS; writers always set it.
ALTER TABLE card ADD COLUMN IF NOT EXISTS pack VARCHAR DEFAULT 'ai-bio';

CREATE TABLE IF NOT EXISTS card_place (
    card_id  VARCHAR NOT NULL,
    place_id VARCHAR NOT NULL,
    role     VARCHAR NOT NULL CHECK (role IN ('subject', 'issuer', 'target', 'origin', 'destination')),
    PRIMARY KEY (card_id, place_id, role)
);

CREATE TABLE IF NOT EXISTS card_entity (
    card_id   VARCHAR NOT NULL,
    entity_id VARCHAR NOT NULL,
    role      VARCHAR NOT NULL,
    PRIMARY KEY (card_id, entity_id, role)
);

CREATE TABLE IF NOT EXISTS card_topic (
    card_id  VARCHAR NOT NULL,
    topic_id VARCHAR NOT NULL,
    PRIMARY KEY (card_id, topic_id)
);

CREATE TABLE IF NOT EXISTS card_evidence (
    card_id     VARCHAR NOT NULL,
    evidence_id VARCHAR NOT NULL,
    PRIMARY KEY (card_id, evidence_id)
);

-- Imported artifacts (digest runs), so scans are idempotent by run ID.
CREATE TABLE IF NOT EXISTS import_log (
    producer    VARCHAR NOT NULL,
    run_id      VARCHAR NOT NULL,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    summary     JSON,
    PRIMARY KEY (producer, run_id)
);
