-- ============================================================================
-- db_v2/schemas/spec_evidence.sql (v2.0.0)
-- 1 спека = 1 БД внешних доказательств (db_v2/store/evidence/<spec_id>.db).
-- WPT, MDN BCD, ссылки на движки. Обновляется независимо от specs/<spec_id>.db.
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS anchors (
    anchor_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor_url TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS wpt_links (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor_id   INTEGER NOT NULL,
    test_path   TEXT NOT NULL,
    link_kind   TEXT NOT NULL DEFAULT 'help',
    title       TEXT NOT NULL DEFAULT '',
    wpt_fyi_url TEXT NOT NULL DEFAULT '',
    UNIQUE (anchor_id, test_path, link_kind),
    FOREIGN KEY (anchor_id) REFERENCES anchors(anchor_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ev_wpt_anchor ON wpt_links(anchor_id);

CREATE TABLE IF NOT EXISTS mdn_bcd (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor_id    INTEGER NOT NULL,
    bcd_path     TEXT NOT NULL,
    mdn_url      TEXT NOT NULL DEFAULT '',
    status_json  TEXT NOT NULL DEFAULT '{}',
    support_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (anchor_id, bcd_path),
    FOREIGN KEY (anchor_id) REFERENCES anchors(anchor_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ev_mdn_anchor ON mdn_bcd(anchor_id);

CREATE TABLE IF NOT EXISTS impl_refs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor_id       INTEGER NOT NULL,
    engine          TEXT NOT NULL,
    repo_file       TEXT NOT NULL,
    symbol          TEXT NOT NULL DEFAULT '',
    line_start      INTEGER NOT NULL DEFAULT 0,
    line_end        INTEGER NOT NULL DEFAULT 0,
    commit_sha      TEXT NOT NULL DEFAULT '',
    comment_snippet TEXT NOT NULL DEFAULT '',
    UNIQUE (anchor_id, engine, repo_file, line_start),
    FOREIGN KEY (anchor_id) REFERENCES anchors(anchor_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ev_impl_anchor ON impl_refs(anchor_id);
CREATE INDEX IF NOT EXISTS idx_ev_impl_engine ON impl_refs(engine);
