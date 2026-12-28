-- ============================================================================
-- db_v2/schemas/glossary_en.sql (v2.1.0)
-- Отдельный масштабируемый EN-жаргонник корпуса: db_v2/store/glossary_en.db
-- Растёт независимо от catalog.db и specs/*.db (до 80+ MB на полном корпусе).
-- term_id — детерминированный int64 хэш от canonical_key (никогда не съезжает).
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS glossary_en (
    term_id                INTEGER PRIMARY KEY,
    canonical_key          TEXT NOT NULL UNIQUE,
    canonical_term         TEXT NOT NULL,
    canonical_template     TEXT NOT NULL DEFAULT '',
    term_class             TEXT NOT NULL DEFAULT '',
    translatable           INTEGER NOT NULL DEFAULT 1,
    frozen                 INTEGER NOT NULL DEFAULT 0,
    has_dfn                INTEGER NOT NULL DEFAULT 0,
    defining_spec          TEXT NOT NULL DEFAULT '',
    dfn_type               TEXT NOT NULL DEFAULT '',
    dfn_for                TEXT NOT NULL DEFAULT '',
    dfn_lt                 TEXT NOT NULL DEFAULT '',
    dfn_slot_id            TEXT NOT NULL DEFAULT '',
    dfn_chapter            TEXT NOT NULL DEFAULT '',
    definition_context     TEXT NOT NULL DEFAULT '',
    specs_referencing_json TEXT NOT NULL DEFAULT '[]',
    is_cross_spec          INTEGER NOT NULL DEFAULT 0,
    usages_count           INTEGER NOT NULL DEFAULT 0,
    pre_block_usages_count INTEGER NOT NULL DEFAULT 0,
    total_usages           INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_glossary_en_spec          ON glossary_en(defining_spec);
CREATE INDEX IF NOT EXISTS idx_glossary_en_class         ON glossary_en(term_class, translatable);
CREATE INDEX IF NOT EXISTS idx_glossary_en_term          ON glossary_en(canonical_term);
CREATE INDEX IF NOT EXISTS idx_glossary_en_dfn_type_term ON glossary_en(dfn_type, canonical_term COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_glossary_en_term_nocase   ON glossary_en(canonical_term COLLATE NOCASE);

-- Компактные внешние FTS5-индексы (0 дублирования текста) для Did-You-Mean навигатора:
-- 1) word BM25 (перестановки слов, многословные термины)
CREATE VIRTUAL TABLE IF NOT EXISTS glossary_en_fts_word USING fts5(
    canonical_term,
    dfn_lt,
    canonical_key,
    content='glossary_en',
    content_rowid='term_id',
    tokenize='unicode61'
);

-- 2) trigram (опечатки в любой позиции слова)
CREATE VIRTUAL TABLE IF NOT EXISTS glossary_en_fts_tri USING fts5(
    canonical_term,
    dfn_lt,
    content='glossary_en',
    content_rowid='term_id',
    tokenize='trigram'
);
