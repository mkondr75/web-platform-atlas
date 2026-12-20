-- ============================================================================
-- db_v2/schemas/user_overlay.sql (v2.1.0 — content-addressed live-update safe)
-- Персональный Read-Write оверлей пользователя:
-- db_v2/store/users/<user_id>.db
-- Все правки привязаны к orig_hash, заметки и прогресс — к semantic_id + orig_hash.
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_profile (
    user_id             TEXT PRIMARY KEY,
    primary_lang        TEXT NOT NULL DEFAULT 'ru',
    fallback_langs_json TEXT NOT NULL DEFAULT '["en"]',
    enabled_specs_json  TEXT NOT NULL DEFAULT '[]',
    prefs_json          TEXT NOT NULL DEFAULT '{}',
    updated_at          TEXT NOT NULL DEFAULT ''
);

-- edit_kind: byok_translate | manual_edit | fix_typo
-- status:    private | proposed | promoted | rejected | reverted
CREATE TABLE IF NOT EXISTS user_slot_edits (
    spec_id      TEXT NOT NULL,
    lang         TEXT NOT NULL,
    orig_hash    BLOB NOT NULL,
    last_slot_id TEXT NOT NULL DEFAULT '',
    text         TEXT NOT NULL,
    base_version INTEGER NOT NULL DEFAULT 0,
    edit_kind    TEXT NOT NULL DEFAULT 'manual_edit',
    model        TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'private',
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (spec_id, lang, orig_hash)
);

CREATE INDEX IF NOT EXISTS idx_usr_edits_status ON user_slot_edits(status, lang);

-- visibility: private | public_candidate | promoted
CREATE TABLE IF NOT EXISTS user_notes (
    note_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    spec_id     TEXT NOT NULL,
    semantic_id TEXT NOT NULL,
    orig_hash   BLOB NOT NULL DEFAULT X'',
    lang        TEXT NOT NULL DEFAULT 'ru',
    visibility  TEXT NOT NULL DEFAULT 'private',
    note_kind   TEXT NOT NULL DEFAULT 'note',
    body_md     TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_usr_notes_sem ON user_notes(spec_id, semantic_id);
CREATE INDEX IF NOT EXISTS idx_usr_notes_vis ON user_notes(visibility, lang);

CREATE TABLE IF NOT EXISTS user_glossary_edits (
    term_id    INTEGER NOT NULL,
    lang       TEXT NOT NULL,
    text       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'private',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (term_id, lang)
);

CREATE TABLE IF NOT EXISTS user_study_state (
    spec_id      TEXT NOT NULL,
    semantic_id  TEXT NOT NULL,
    orig_hash    BLOB NOT NULL DEFAULT X'',
    state        TEXT NOT NULL DEFAULT 'reading',
    progress_pct REAL NOT NULL DEFAULT 0.0,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (spec_id, semantic_id, orig_hash)
);
