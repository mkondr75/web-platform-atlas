-- ============================================================================
-- db_v2/schemas/lang_spec.sql (v2.1.0 — content-addressed live-update safe)
-- Канонический языковой пакет для одной спеки:
-- db_v2/store/langs/<lang>/<spec_id>.db
-- Первичный ключ переводов = orig_hash (16B BLOB), а НЕ порядковый slot_id!
-- При сдвиге абзацев в Living Standard неизменённые переводы выживают на 100%
-- без пересборки langs/.
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- quality_tier: 0=machine_raw, 1=byok_cached, 2=human_edited, 3=curated_gold
CREATE TABLE IF NOT EXISTS slot_translations (
    orig_hash    BLOB PRIMARY KEY,
    last_slot_id TEXT NOT NULL DEFAULT '',
    text         TEXT NOT NULL,
    quality_tier INTEGER NOT NULL DEFAULT 0,
    model        TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT '',
    author_id    TEXT NOT NULL DEFAULT 'system',
    version      INTEGER NOT NULL DEFAULT 1,
    updated_at   TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_lang_slot_tier ON slot_translations(quality_tier);

-- Отобранная «соль» сообщества: привязка к стабильному semantic_id + orig_hash
CREATE TABLE IF NOT EXISTS curated_notes (
    note_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    semantic_id TEXT NOT NULL,
    orig_hash   BLOB NOT NULL DEFAULT X'',
    anchor_url  TEXT NOT NULL DEFAULT '',
    note_kind   TEXT NOT NULL DEFAULT 'explanation',
    body_md     TEXT NOT NULL,
    author_id   TEXT NOT NULL,
    upvotes     INTEGER NOT NULL DEFAULT 0,
    promoted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_curated_notes_sem  ON curated_notes(semantic_id);
CREATE INDEX IF NOT EXISTS idx_curated_notes_hash ON curated_notes(orig_hash);
