-- ============================================================================
-- db_v2/schemas/wpt_previews.sql (v1.0.0)
-- Витринная RO SQLite БД эталонных PNG-рендеров Chrome для WPT-тестов
-- (db_v2/store/wpt_previews.db).
-- Дедупликация одинаковых PNG (общие *-ref.html и типовые зелёные квадраты)
-- через content-addressed таблицу png_blobs(png_sha256).
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS png_blobs (
    png_sha256 TEXT PRIMARY KEY,
    byte_size  INTEGER NOT NULL,
    png_blob   BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS wpt_previews (
    test_path        TEXT PRIMARY KEY,
    case_hash        TEXT NOT NULL,
    suite            TEXT NOT NULL,
    test_type        TEXT NOT NULL,
    png_sha256       TEXT NOT NULL,
    ref_path         TEXT NOT NULL DEFAULT '',
    ref_png_sha256   TEXT NOT NULL DEFAULT '',
    relation         TEXT NOT NULL DEFAULT '',
    chrome_match     INTEGER NOT NULL DEFAULT -1,
    non_white_pixels INTEGER NOT NULL DEFAULT -1,
    wpt_rev          TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (png_sha256) REFERENCES png_blobs(png_sha256)
);

CREATE INDEX IF NOT EXISTS idx_wpt_previews_suite ON wpt_previews(suite);
CREATE INDEX IF NOT EXISTS idx_wpt_previews_png ON wpt_previews(png_sha256);
