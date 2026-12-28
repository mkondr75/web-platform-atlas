-- ============================================================================
-- db_v2/schemas/lang_glossary.sql (v2.0.0)
-- Переводы терминов глоссария для одного языка:
-- db_v2/store/langs/<lang>/_glossary.db
-- Связывается с catalog.db:glossary_en по term_id.
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS glossary_translations (
    term_id      INTEGER PRIMARY KEY,
    text         TEXT NOT NULL,
    quality_tier INTEGER NOT NULL DEFAULT 0,
    model        TEXT NOT NULL DEFAULT '',
    author_id    TEXT NOT NULL DEFAULT 'system',
    updated_at   TEXT NOT NULL DEFAULT ''
);
