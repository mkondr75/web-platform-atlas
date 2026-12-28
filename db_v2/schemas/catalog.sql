-- ============================================================================
-- db_v2/schemas/catalog.sql (v2.1.0)
-- Компактный глобальный каталог корпуса: реестр спек, тиры Hot/Cold,
-- история ревизий и оглавление глав. EN-глоссарий вынесен в glossary_en.db.
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS specs (
    spec_id             TEXT PRIMARY KEY,
    shortname           TEXT NOT NULL,
    title               TEXT NOT NULL,
    organization        TEXT NOT NULL,
    compiler            TEXT NOT NULL,
    date_stamp          TEXT NOT NULL,
    base_url            TEXT NOT NULL,
    source_url          TEXT NOT NULL DEFAULT '',
    series_shortname    TEXT NOT NULL DEFAULT '',
    series_composition  TEXT NOT NULL DEFAULT 'full',
    series_previous     TEXT NOT NULL DEFAULT '',
    series_next         TEXT NOT NULL DEFAULT '',
    standing            TEXT NOT NULL DEFAULT 'good',
    storage_tier        TEXT NOT NULL DEFAULT 'hot',
    source_sha256       TEXT NOT NULL DEFAULT '',
    html_sha256         TEXT NOT NULL DEFAULT '',
    source_bytes        INTEGER NOT NULL DEFAULT 0,
    html_bytes          INTEGER NOT NULL DEFAULT 0,
    chapters_count      INTEGER NOT NULL DEFAULT 0,
    slots_total         INTEGER NOT NULL DEFAULT 0,
    slots_translatable  INTEGER NOT NULL DEFAULT 0,
    core_db_relpath     TEXT NOT NULL DEFAULT '',
    evidence_db_relpath TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_catalog_specs_shortname ON specs(shortname);
CREATE INDEX IF NOT EXISTS idx_catalog_specs_base_url  ON specs(base_url);
CREATE INDEX IF NOT EXISTS idx_catalog_specs_series    ON specs(series_shortname);
CREATE INDEX IF NOT EXISTS idx_catalog_specs_tier      ON specs(storage_tier);

CREATE TABLE IF NOT EXISTS spec_revisions (
    spec_id       TEXT NOT NULL,
    date_stamp    TEXT NOT NULL,
    html_sha256   TEXT NOT NULL,
    source_sha256 TEXT NOT NULL DEFAULT '',
    html_bytes    INTEGER NOT NULL DEFAULT 0,
    slots_total   INTEGER NOT NULL DEFAULT 0,
    built_at      TEXT NOT NULL,
    PRIMARY KEY (spec_id, date_stamp, html_sha256),
    FOREIGN KEY (spec_id) REFERENCES specs(spec_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS chapters (
    spec_id            TEXT NOT NULL,
    chapter            TEXT NOT NULL,
    chapter_ord        INTEGER NOT NULL,
    section_number     TEXT NOT NULL DEFAULT '',
    semantic_id        TEXT NOT NULL DEFAULT '',
    title              TEXT NOT NULL DEFAULT '',
    level              INTEGER NOT NULL DEFAULT 0,
    slots_total        INTEGER NOT NULL DEFAULT 0,
    slots_translatable INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (spec_id, chapter),
    FOREIGN KEY (spec_id) REFERENCES specs(spec_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_catalog_chapters_ord ON chapters(spec_id, chapter_ord);

-- Внешний FTS5-индекс оглавления глав для тематических запросов без скана slots.orig
CREATE VIRTUAL TABLE IF NOT EXISTS chapters_fts USING fts5(
    title,
    semantic_id,
    content='chapters',
    content_rowid='rowid',
    tokenize='unicode61'
);
