-- ============================================================================
-- db_v2/schemas/spec_core.sql (v2.1.0)
-- 1 спека = 1 Read-Only БД (db_v2/store/specs/<spec_id>.db).
-- Только языко-независимый EN-скелет: главы, нормализованные якоря, слоты
-- (без переводов и без избыточного spec_id в каждой строке), дерево суперсущностей
-- units, снайперские slot_anchors и граф ссылок slot_links.
-- ============================================================================

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chapters (
    chapter            TEXT PRIMARY KEY,
    chapter_ord        INTEGER NOT NULL,
    section_number     TEXT NOT NULL DEFAULT '',
    semantic_id        TEXT NOT NULL DEFAULT '',
    anchor_url         TEXT NOT NULL DEFAULT '',
    title              TEXT NOT NULL DEFAULT '',
    level              INTEGER NOT NULL DEFAULT 0,
    html_line_start    INTEGER NOT NULL DEFAULT 0,
    html_line_end      INTEGER NOT NULL DEFAULT 0,
    html_byte_start    INTEGER NOT NULL DEFAULT 0,
    html_byte_end      INTEGER NOT NULL DEFAULT 0,
    bs_line_start      INTEGER NOT NULL DEFAULT 0,
    bs_line_end        INTEGER NOT NULL DEFAULT 0,
    src_byte_start     INTEGER NOT NULL DEFAULT 0,
    src_byte_end       INTEGER NOT NULL DEFAULT 0,
    match_method       TEXT NOT NULL DEFAULT '',
    oracle_found       INTEGER NOT NULL DEFAULT 0,
    oracle_lines       INTEGER NOT NULL DEFAULT 0,
    oracle_chars       INTEGER NOT NULL DEFAULT 0,
    slots_total        INTEGER NOT NULL DEFAULT 0,
    slots_translatable INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_core_chapters_ord ON chapters(chapter_ord);

CREATE TABLE IF NOT EXISTS anchors (
    anchor_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor_url TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS chapter_anchors (
    anchor_id INTEGER NOT NULL,
    chapter   TEXT NOT NULL,
    kind      TEXT NOT NULL DEFAULT 'html_id',
    PRIMARY KEY (anchor_id, chapter),
    FOREIGN KEY (anchor_id) REFERENCES anchors(anchor_id) ON DELETE CASCADE,
    FOREIGN KEY (chapter) REFERENCES chapters(chapter) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_core_ch_anchors_ch ON chapter_anchors(chapter);

CREATE TABLE IF NOT EXISTS slots (
    slot_id      TEXT PRIMARY KEY,
    slot_ord     INTEGER NOT NULL,
    chapter      TEXT NOT NULL,
    role         TEXT NOT NULL,
    unit_kind    TEXT NOT NULL,
    unit_id      TEXT NOT NULL,
    list_depth   INTEGER NOT NULL DEFAULT 0,
    translatable INTEGER NOT NULL DEFAULT 1,
    line_start   INTEGER NOT NULL,
    line_end     INTEGER NOT NULL,
    byte_start   INTEGER NOT NULL,
    byte_end     INTEGER NOT NULL,
    orig         TEXT NOT NULL,
    orig_hash    BLOB NOT NULL,
    tokens_count INTEGER NOT NULL DEFAULT 0,
    tokens_json  TEXT NOT NULL DEFAULT '[]',
    FOREIGN KEY (chapter) REFERENCES chapters(chapter) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_core_slots_chapter_ord ON slots(chapter, slot_ord);
CREATE INDEX IF NOT EXISTS idx_core_slots_unit        ON slots(unit_id, slot_ord);
CREATE INDEX IF NOT EXISTS idx_core_slots_orig_hash   ON slots(orig_hash);

-- Граф ссылок внутри слотов: term_id ссылается на catalog.glossary_en.term_id
-- Без дублирующего индекса (slot_id — уже префикс PRIMARY KEY).
CREATE TABLE IF NOT EXISTS slot_links (
    slot_id   TEXT NOT NULL,
    token_idx INTEGER NOT NULL,
    tag       TEXT NOT NULL,
    is_dfn    INTEGER NOT NULL DEFAULT 0,
    term_id   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (slot_id, token_idx),
    FOREIGN KEY (slot_id) REFERENCES slots(slot_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_core_slot_links_term ON slot_links(term_id);

-- Дерево 12 канонических суперсущностей (idl, algorithm, spec_def, grammar,
-- example, code_sample, switch, domintro, note, table, definition_list, dfn)
-- с произвольной глубиной вложенности через parent_unit_id.
CREATE TABLE IF NOT EXISTS units (
    unit_id        TEXT PRIMARY KEY,
    parent_unit_id TEXT NOT NULL DEFAULT '',
    depth          INTEGER NOT NULL DEFAULT 1,
    chapter        TEXT NOT NULL,
    entity_type    TEXT NOT NULL,
    raw_class      TEXT NOT NULL DEFAULT '',
    anchor_id      INTEGER NOT NULL DEFAULT 0,
    slot_ord_start INTEGER NOT NULL DEFAULT 0,
    slot_ord_end   INTEGER NOT NULL DEFAULT 0,
    slots_count    INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (chapter) REFERENCES chapters(chapter) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_core_units_chapter ON units(chapter, slot_ord_start);
CREATE INDEX IF NOT EXISTS idx_core_units_type    ON units(entity_type);
CREATE INDEX IF NOT EXISTS idx_core_units_parent  ON units(parent_unit_id);

-- Снайперская привязка каждого DOM id="..." (<dfn>, h1-h6, pre.idl, span, li, p)
-- к конкретному слоту и юниту (для точных MDN BCD / WPT / impl_refs).
CREATE TABLE IF NOT EXISTS slot_anchors (
    anchor_id  INTEGER NOT NULL,
    slot_id    TEXT NOT NULL,
    unit_id    TEXT NOT NULL DEFAULT '',
    owner_kind TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (anchor_id, slot_id),
    FOREIGN KEY (anchor_id) REFERENCES anchors(anchor_id) ON DELETE CASCADE,
    FOREIGN KEY (slot_id) REFERENCES slots(slot_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_core_slot_anchors_slot ON slot_anchors(slot_id);
CREATE INDEX IF NOT EXISTS idx_core_slot_anchors_unit ON slot_anchors(unit_id);
