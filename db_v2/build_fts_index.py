"""
build_fts_index.py (Fail-Fast Automaton)
Быстрая ин-плейс сборка FTS5-индексов (glossary_en_fts_word, glossary_en_fts_tri,
chapters_fts) и композитных B-tree индексов на db_v2/store/ без перепаковки спек.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from typing import Any, Dict

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if os.path.isdir(_TOOLS_DIR) and _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton


class BuildFtsIndexAutomaton(BaseAutomaton):
    NAME = "build_fts_index"
    DESCRIPTION = "Build/rebuild FTS5 (word BM25 + trigram) and structural B-tree indexes in glossary_en.db and catalog.db"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--store-v2",
            default="db_v2/store",
            help="Path to db_v2 store directory (default: db_v2/store)",
        )

    def validate_inputs(self) -> None:
        self.store_dir = self.fail_fast_dir(self.args.store_v2, "db_v2 store directory")
        self.glossary_db = self.fail_fast_file(
            os.path.join(self.store_dir, "glossary_en.db"),
            "glossary_en.db",
        )
        self.catalog_db = self.fail_fast_file(
            os.path.join(self.store_dir, "catalog.db"),
            "catalog.db",
        )

    def process(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        self.logger.to_both(f"[*] Building FTS5 indexes in {self.store_dir}")

        # 1) glossary_en.db
        g_conn = sqlite3.connect(self.glossary_db)
        try:
            g_conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_glossary_en_dfn_type_term "
                "ON glossary_en(dfn_type, canonical_term COLLATE NOCASE)"
            )
            g_conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_glossary_en_term_nocase "
                "ON glossary_en(canonical_term COLLATE NOCASE)"
            )
            g_conn.execute("DROP TABLE IF EXISTS glossary_en_fts_word")
            g_conn.execute(
                "CREATE VIRTUAL TABLE glossary_en_fts_word USING fts5("
                "canonical_term, dfn_lt, canonical_key, "
                "content='glossary_en', content_rowid='term_id', tokenize='unicode61')"
            )
            g_conn.execute("INSERT INTO glossary_en_fts_word(glossary_en_fts_word) VALUES('rebuild')")

            g_conn.execute("DROP TABLE IF EXISTS glossary_en_fts_tri")
            g_conn.execute(
                "CREATE VIRTUAL TABLE glossary_en_fts_tri USING fts5("
                "canonical_term, dfn_lt, "
                "content='glossary_en', content_rowid='term_id', tokenize='trigram')"
            )
            g_conn.execute("INSERT INTO glossary_en_fts_tri(glossary_en_fts_tri) VALUES('rebuild')")
            g_conn.commit()
            glossary_rows = int(g_conn.execute("SELECT COUNT(*) FROM glossary_en").fetchone()[0])
        finally:
            g_conn.close()

        # 2) catalog.db
        c_conn = sqlite3.connect(self.catalog_db)
        try:
            c_conn.execute("DROP TABLE IF EXISTS chapters_fts")
            c_conn.execute(
                "CREATE VIRTUAL TABLE chapters_fts USING fts5("
                "title, semantic_id, "
                "content='chapters', content_rowid='rowid', tokenize='unicode61')"
            )
            c_conn.execute("INSERT INTO chapters_fts(chapters_fts) VALUES('rebuild')")
            c_conn.commit()
            chapters_rows = int(c_conn.execute("SELECT COUNT(*) FROM chapters").fetchone()[0])
        finally:
            c_conn.close()

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self.logger.to_both(
            f"[OK] FTS5 built in {elapsed_ms}ms | glossary_en={glossary_rows} rows | catalog.chapters={chapters_rows} rows"
        )
        return {
            "status": "ok",
            "glossary_rows_count": glossary_rows,
            "chapters_rows_count": chapters_rows,
            "elapsed_ms": elapsed_ms,
        }


if __name__ == "__main__":
    BuildFtsIndexAutomaton().run()
