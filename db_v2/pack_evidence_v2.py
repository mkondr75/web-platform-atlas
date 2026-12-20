"""
pack_evidence_v2.py (Fail-Fast Automaton)
Упаковщик слоя доказательств db_v2/store/evidence/<spec_id>.db (1 спека = 1 БД):
в режиме strictly read-only читает wpt_links, mdn_bcd, impl_refs из старой db/specs.db
и нормализует их по anchor_id INTEGER без изменения старой БД.
"""
from __future__ import annotations

from collections import defaultdict
import datetime
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Dict, List, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
for _cand in (_SCRIPT_DIR, os.path.join(_ROOT_DIR, "tools")):
    _cand_abs = os.path.abspath(_cand)
    if os.path.isdir(_cand_abs) and _cand_abs not in sys.path:
        sys.path.insert(0, _cand_abs)

from base_automaton import BaseAutomaton


def _rel_posix(abs_path: str) -> str:
    return os.path.relpath(abs_path, _ROOT_DIR).replace("\\", "/")


def _open_tmp_sqlite(target_path: str, schema_sql: str) -> Tuple[sqlite3.Connection, str]:
    Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    tmp_path = f"{target_path}.tmp.{os.getpid()}"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    conn = sqlite3.connect(tmp_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.execute("PRAGMA journal_mode = MEMORY;")
    conn.executescript(schema_sql)
    return conn, tmp_path


def _finalize_atomic_sqlite(
    conn: sqlite3.Connection,
    tmp_path: str,
    target_path: str,
) -> Tuple[bool, int, int]:
    conn.commit()
    conn.execute("PRAGMA journal_mode = DELETE;")
    conn.execute("PRAGMA synchronous = FULL;")
    conn.execute("ANALYZE;")
    conn.execute("VACUUM;")
    ic_rows = conn.execute("PRAGMA integrity_check;").fetchall()
    integrity_ok = len(ic_rows) == 1 and str(ic_rows[0][0]).lower() == "ok"
    fk_violations = len(conn.execute("PRAGMA foreign_key_check;").fetchall())
    conn.close()
    if not integrity_ok or fk_violations > 0:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        return False, fk_violations, 0
    os.replace(tmp_path, target_path)
    return True, 0, int(os.path.getsize(target_path))


def _dir_db_bytes(base_dir: str) -> int:
    total = 0
    if not os.path.isdir(base_dir):
        return 0
    for root, _dirs, files in os.walk(base_dir):
        for fname in files:
            if fname.endswith(".db"):
                total += int(os.path.getsize(os.path.join(root, fname)))
    return total


def _pack_spec_evidence(
    spec_id: str,
    target_path: str,
    schema_sql: str,
    wpt_list: List[Tuple[Any, ...]],
    mdn_list: List[Tuple[Any, ...]],
    impl_list: List[Tuple[Any, ...]],
    built_at: str,
) -> Tuple[bool, int, int, int]:
    anchor_map: Dict[str, int] = {}

    def _get_aid(aurl: str) -> int:
        aid = anchor_map.get(aurl)
        if aid is None:
            aid = len(anchor_map) + 1
            anchor_map[aurl] = aid
        return aid

    wpt_rows = [(_get_aid(r[0]), r[1], r[2], r[3], r[4]) for r in wpt_list]
    mdn_rows = [(_get_aid(r[0]), r[1], r[2], r[3], r[4]) for r in mdn_list]
    impl_rows = [(_get_aid(r[0]), r[1], r[2], r[3], r[4], r[5], r[6], r[7]) for r in impl_list]

    conn, tmp_path = _open_tmp_sqlite(target_path, schema_sql)
    if anchor_map:
        conn.executemany(
            "INSERT INTO anchors (anchor_id, anchor_url) VALUES (?, ?)",
            [(aid, aurl) for aurl, aid in anchor_map.items()],
        )
    if wpt_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO wpt_links (anchor_id, test_path, link_kind, title, wpt_fyi_url)
            VALUES (?, ?, ?, ?, ?)
            """,
            wpt_rows,
        )
    if mdn_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO mdn_bcd (anchor_id, bcd_path, mdn_url, status_json, support_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            mdn_rows,
        )
    if impl_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO impl_refs (
                anchor_id, engine, repo_file, symbol, line_start, line_end, commit_sha, comment_snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            impl_rows,
        )
    conn.executemany(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        [
            ("schema_version", "2.1.0"),
            ("spec_id", spec_id),
            ("built_at", built_at),
            ("wpt_count", str(len(wpt_rows))),
            ("mdn_count", str(len(mdn_rows))),
            ("impl_count", str(len(impl_rows))),
        ],
    )
    ok, fk_v, fsize = _finalize_atomic_sqlite(conn, tmp_path, target_path)
    return ok, fk_v, fsize, len(anchor_map)


def _render_evidence_md(
    built_at: str,
    legacy_bytes: int,
    total_store_bytes: int,
    total_ev_bytes: int,
    specs_summary: List[Dict[str, Any]],
) -> str:
    to_mb = lambda b: b / (1024 * 1024)
    saving_pct = (1.0 - total_store_bytes / legacy_bytes) * 100.0 if legacy_bytes else 0.0
    lines: List[str] = [
        "# Отчёт упаковки слоя доказательств `db_v2/store/evidence/*.db`",
        "",
        f"- **Сборка:** `{built_at}`",
        f"- **Итого `evidence/*.db`:** `{to_mb(total_ev_bytes):.2f} MB` (`{total_ev_bytes:,}` байт)",
        f"- **Весь `db_v2/store/` (catalog + glossary_en + specs + langs + evidence + salt_inbox):** "
        f"**`{to_mb(total_store_bytes):.2f} MB`** vs старая `db/specs.db` = **`{to_mb(legacy_bytes):.2f} MB`** (`{saving_pct:+.1f}%`)",
        "",
        "| Спека | Уник. якорей | WPT | MDN BCD | Impl refs | Evidence DB (KB) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for s in specs_summary:
        lines.append(
            f"| `{s['spec_id']}` | {s['anchors_count']:,} | {s['wpt_count']:,} | "
            f"{s['mdn_count']:,} | {s['impl_count']:,} | {s['evidence_db_bytes']/1024.0:.1f} |"
        )
    return "\n".join(lines) + "\n"


class PackEvidenceV2Automaton(BaseAutomaton):
    NAME = "pack_evidence_v2"
    DESCRIPTION = (
        "Упаковщик db_v2/store/evidence/<spec_id>.db (WPT, MDN BCD, impl_refs) "
        "из read-only источника db/specs.db с нормализацией anchor_id"
    )
    VERSION = "2.1.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--source-db",
            default=os.path.join(_ROOT_DIR, "db", "specs.db"),
            help="Read-only источник таблиц wpt_links/mdn_bcd/impl_refs (default: db/specs.db)",
        )
        self.parser.add_argument(
            "--store-dir",
            default=os.path.join(_SCRIPT_DIR, "store"),
            help="Корневая папка хранилища db_v2/store",
        )
        self.parser.add_argument(
            "-s",
            "--specs",
            default="",
            help="Опциональный фильтр spec_id через запятую",
        )

    def validate_inputs(self) -> None:
        self.source_db = self.fail_fast_file(self.args.source_db, "Read-only источник db/specs.db")
        self.schema_path = self.fail_fast_file(
            os.path.join(_SCRIPT_DIR, "schemas", "spec_evidence.sql"),
            "DDL-схема spec_evidence.sql",
        )
        self.store_dir = os.path.abspath(self.args.store_dir)
        self.md_report_path = self.register_custom_artifact("md_report", ".md")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        built_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        with open(self.schema_path, "r", encoding="utf-8") as fh:
            schema_sql = fh.read()

        spec_filter = (
            {s.strip() for s in self.args.specs.split(",") if s.strip()}
            if self.args.specs
            else set()
        )

        wpt_by_spec: Dict[str, List[Tuple[Any, ...]]] = defaultdict(list)
        mdn_by_spec: Dict[str, List[Tuple[Any, ...]]] = defaultdict(list)
        impl_by_spec: Dict[str, List[Tuple[Any, ...]]] = defaultdict(list)
        all_spec_ids: Set[str] = set()

        src_conn = sqlite3.connect(f"file:{self.source_db}?mode=ro", uri=True)
        try:
            existing = {
                r[0]
                for r in src_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "specs" in existing:
                for (sid,) in src_conn.execute("SELECT spec_id FROM specs").fetchall():
                    if sid:
                        all_spec_ids.add(str(sid))
            if "wpt_links" in existing:
                for row in src_conn.execute(
                    "SELECT spec_id, anchor_url, test_path, link_kind, title, wpt_fyi_url FROM wpt_links"
                ).fetchall():
                    sid = str(row[0] or "_unmapped")
                    wpt_by_spec[sid].append(row[1:])
                    all_spec_ids.add(sid)
            if "mdn_bcd" in existing:
                for row in src_conn.execute(
                    "SELECT spec_id, anchor_url, bcd_path, mdn_url, status_json, support_json FROM mdn_bcd"
                ).fetchall():
                    sid = str(row[0] or "_unmapped")
                    mdn_by_spec[sid].append(row[1:])
                    all_spec_ids.add(sid)
            if "impl_refs" in existing:
                for row in src_conn.execute(
                    "SELECT spec_id, anchor_url, engine, repo_file, symbol, line_start, line_end, commit_sha, comment_snippet FROM impl_refs"
                ).fetchall():
                    sid = str(row[0] or "_unmapped")
                    impl_by_spec[sid].append(row[1:])
                    all_spec_ids.add(sid)
        finally:
            src_conn.close()

        target_ids = sorted(sid for sid in all_spec_ids if (not spec_filter or sid in spec_filter))
        self.logger.to_both(
            f"[*] Упаковка evidence/*.db -> {_rel_posix(self.store_dir)} | спек: {len(target_ids)}"
        )

        specs_summary: List[Dict[str, Any]] = []
        for sid in target_ids:
            ev_path = os.path.join(self.store_dir, "evidence", f"{sid}.db")
            w_list = wpt_by_spec.get(sid) or []
            m_list = mdn_by_spec.get(sid) or []
            i_list = impl_by_spec.get(sid) or []
            ok, fk_v, fsize, anchors_cnt = _pack_spec_evidence(
                sid, ev_path, schema_sql, w_list, m_list, i_list, built_at
            )
            if not ok:
                self._abort(f"Integrity/FK check failed for {ev_path} (fk={fk_v})")
            specs_summary.append(
                {
                    "spec_id": sid,
                    "anchors_count": anchors_cnt,
                    "wpt_count": len(w_list),
                    "mdn_count": len(m_list),
                    "impl_count": len(i_list),
                    "evidence_db_bytes": fsize,
                }
            )
            self.logger.to_both(
                f"  [{sid:<18}] ev={fsize/1024:>7.1f} KB | "
                f"wpt={len(w_list):>5} | mdn={len(m_list):>5} | impl={len(i_list):>5}"
            )

        total_ev_bytes = sum(s["evidence_db_bytes"] for s in specs_summary)
        total_store_bytes = _dir_db_bytes(self.store_dir)
        legacy_bytes = int(os.path.getsize(self.source_db))

        md_text = _render_evidence_md(
            built_at=built_at,
            legacy_bytes=legacy_bytes,
            total_store_bytes=total_store_bytes,
            total_ev_bytes=total_ev_bytes,
            specs_summary=specs_summary,
        )
        with open(self.md_report_path, "w", encoding="utf-8") as fh:
            fh.write(md_text)

        saving_pct = (1.0 - total_store_bytes / legacy_bytes) * 100.0 if legacy_bytes else 0.0
        self.logger.to_both(
            f"[+] evidence/*.db: {total_ev_bytes/(1024*1024):.2f} MB | "
            f"ВЕСЬ db_v2/store/: {total_store_bytes/(1024*1024):.2f} MB "
            f"vs старая db/specs.db: {legacy_bytes/(1024*1024):.2f} MB ({saving_pct:+.1f}%) | "
            f"время: {time.time() - t0:.2f}s"
        )
        self.logger.to_both(f"[+] Полный отчёт: {self.md_report_path}")

        return {
            "built_at": built_at,
            "source_db": _rel_posix(self.source_db),
            "store_dir": _rel_posix(self.store_dir),
            "md_report_file": _rel_posix(self.md_report_path),
            "total_evidence_bytes": total_ev_bytes,
            "total_store_bytes": total_store_bytes,
            "legacy_db_bytes": legacy_bytes,
            "specs_summary": specs_summary,
            "specs_summary_count": len(specs_summary),
        }


if __name__ == "__main__":
    PackEvidenceV2Automaton().run()
