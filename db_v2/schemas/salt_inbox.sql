-- ============================================================================
-- db_v2/schemas/salt_inbox.sql (v2.1.0 — content-addressed live-update safe)
-- Буфер реверса в общий котёл («отбор соли»):
-- db_v2/store/salt_inbox.db
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- target_kind: slot_translation | curated_note | glossary_translation
-- auto_check_status: pending | ok | failed_markers | failed_glossary
-- review_status: pending | approved | rejected | promoted
CREATE TABLE IF NOT EXISTS salt_proposals (
    proposal_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    target_kind       TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    spec_id           TEXT NOT NULL DEFAULT '',
    semantic_id       TEXT NOT NULL DEFAULT '',
    last_slot_id      TEXT NOT NULL DEFAULT '',
    term_id           INTEGER NOT NULL DEFAULT 0,
    lang              TEXT NOT NULL,
    orig_hash         BLOB NOT NULL DEFAULT X'',
    old_canon_text    TEXT NOT NULL DEFAULT '',
    proposed_text     TEXT NOT NULL,
    proposed_hash     BLOB NOT NULL,
    auto_check_status TEXT NOT NULL DEFAULT 'pending',
    auto_check_error  TEXT NOT NULL DEFAULT '',
    consensus_count   INTEGER NOT NULL DEFAULT 1,
    votes_up          INTEGER NOT NULL DEFAULT 0,
    votes_down        INTEGER NOT NULL DEFAULT 0,
    review_status     TEXT NOT NULL DEFAULT 'pending',
    reviewed_by       TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    promoted_at       TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_salt_prop_queue     ON salt_proposals(review_status, lang, target_kind);
CREATE INDEX IF NOT EXISTS idx_salt_prop_consensus ON salt_proposals(spec_id, lang, orig_hash, proposed_hash);
CREATE INDEX IF NOT EXISTS idx_salt_prop_user      ON salt_proposals(user_id);

CREATE TABLE IF NOT EXISTS salt_votes (
    proposal_id INTEGER NOT NULL,
    user_id     TEXT NOT NULL,
    vote        INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (proposal_id, user_id),
    FOREIGN KEY (proposal_id) REFERENCES salt_proposals(proposal_id) ON DELETE CASCADE
);

-- Защита «соли» при обновлении спеки: если orig_hash слота сменился,
-- прежний curated_gold перевод/заметка попадает сюда с диффом EN-оригинала.
CREATE TABLE IF NOT EXISTS reverify_queue (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    spec_id        TEXT NOT NULL,
    semantic_id    TEXT NOT NULL DEFAULT '',
    last_slot_id   TEXT NOT NULL DEFAULT '',
    lang           TEXT NOT NULL,
    old_orig_hash  BLOB NOT NULL,
    new_orig_hash  BLOB NOT NULL,
    old_orig_text  TEXT NOT NULL,
    new_orig_text  TEXT NOT NULL,
    old_salt_text  TEXT NOT NULL,
    similarity_pct REAL NOT NULL DEFAULT 0.0,
    status         TEXT NOT NULL DEFAULT 'needs_reverify',
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reverify_status ON reverify_queue(status, lang, spec_id);
