#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetchers/index_mdn_to_evidence.py — Детерминированный индексатор MDN Browser Compat Data
(fetchers/external/mdn_bcd/data.json) напрямую в db_v2/store/evidence/<spec_id>.db
для всех спецификаций каталога без использования regex и без legacy db/specs.db.
"""

import json
import os
import sqlite3
import sys
from collections import defaultdict
from typing import Any, Dict, List, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
for _p in (_TOOLS_DIR, _SCRIPT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton
from index_wpt_from_snapshot import (
    _build_spec_url_rules,
    _load_all_spec_anchors,
    _resolve_help_href,
)
from io_kit import read_json


def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _scan_mdn_bcd_to_specs(
    mdn_path: str,
    url_rules: List[Tuple[str, str, str]],
    spec_anchors: Dict[str, Set[str]],
) -> Tuple[Dict[str, List[Tuple[str, str, str, str, str]]], Dict[str, int]]:
    """Рекурсивно обходит mdn_bcd/data.json и раскладывает __compat записи по spec_id."""
    doc = read_json(mdn_path)
    if not isinstance(doc, dict):
        raise ValueError(f"Ожидался JSON-объект в {mdn_path}")

    per_spec: Dict[str, Dict[Tuple[str, str], Tuple[str, str, str, str, str]]] = defaultdict(dict)
    stats: Dict[str, int] = {
        "compat_nodes_seen": 0,
        "spec_urls_seen": 0,
        "skipped_no_fragment": 0,
        "skipped_unknown_spec": 0,
        "matched_exact": 0,
        "matched_unverified_anchor": 0,
    }

    def _walk(node: Any, path_parts: List[str]) -> None:
        if not isinstance(node, dict):
            return
        compat = node.get("__compat")
        if isinstance(compat, dict):
            stats["compat_nodes_seen"] += 1
            raw_spec_url = compat.get("spec_url")
            urls: List[str] = []
            if isinstance(raw_spec_url, str) and raw_spec_url.strip():
                urls = [raw_spec_url.strip()]
            elif isinstance(raw_spec_url, list):
                urls = [str(u).strip() for u in raw_spec_url if isinstance(u, str) and u.strip()]

            if urls:
                bcd_path = ".".join(path_parts)
                mdn_url = str(compat.get("mdn_url") or "")
                status_json = _compact_json(compat.get("status") or {})
                support_json = _compact_json(compat.get("support") or {})
                for u in urls:
                    stats["spec_urls_seen"] += 1
                    spec_id, anchor_url, match_kind = _resolve_help_href(u, url_rules, spec_anchors)
                    if not spec_id:
                        if match_kind == "no_fragment":
                            stats["skipped_no_fragment"] += 1
                        else:
                            stats["skipped_unknown_spec"] += 1
                        continue
                    if match_kind in ("help_exact", "help_section"):
                        stats["matched_exact"] += 1
                    else:
                        stats["matched_unverified_anchor"] += 1
                    key = (anchor_url, bcd_path)
                    if key not in per_spec[spec_id]:
                        per_spec[spec_id][key] = (
                            anchor_url,
                            bcd_path,
                            mdn_url,
                            status_json,
                            support_json,
                        )

        for k, v in node.items():
            if k in ("__compat", "__meta", "browsers"):
                continue
            if isinstance(v, dict):
                path_parts.append(k)
                _walk(v, path_parts)
                path_parts.pop()

    _walk(doc, [])
    out: Dict[str, List[Tuple[str, str, str, str, str]]] = {
        sid: sorted(entries.values(), key=lambda r: (r[0], r[1]))
        for sid, entries in per_spec.items()
    }
    return out, stats


def _sync_spec_evidence_mdn(
    evidence_db_path: str,
    schema_sql: str,
    rows: List[Tuple[str, str, str, str, str]],
    bcd_version: str,
    bcd_timestamp: str,
) -> Tuple[int, int]:
    """Атомарно обновляет таблицу mdn_bcd в evidence/<spec_id>.db, не трогая wpt_links и impl_refs."""
    os.makedirs(os.path.dirname(evidence_db_path), exist_ok=True)
    conn = sqlite3.connect(evidence_db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(schema_sql)
        before_count = int(conn.execute("SELECT COUNT(*) FROM mdn_bcd").fetchone()[0])

        with conn:
            conn.execute("DELETE FROM mdn_bcd")
            anchor_cache: Dict[str, int] = {
                str(r[1]): int(r[0])
                for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors").fetchall()
            }
            for anchor_url, bcd_path, mdn_url, status_json, support_json in rows:
                aid = anchor_cache.get(anchor_url)
                if aid is None:
                    cur = conn.execute(
                        "INSERT INTO anchors(anchor_url) VALUES (?)",
                        (anchor_url,),
                    )
                    aid = int(cur.lastrowid)
                    anchor_cache[anchor_url] = aid
                conn.execute(
                    "INSERT OR REPLACE INTO mdn_bcd("
                    "anchor_id, bcd_path, mdn_url, status_json, support_json"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (aid, bcd_path, mdn_url, status_json, support_json),
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('mdn_bcd_version', ?)",
                (bcd_version,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('mdn_bcd_timestamp', ?)",
                (bcd_timestamp,),
            )
            after_count = int(conn.execute("SELECT COUNT(*) FROM mdn_bcd").fetchone()[0])
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('mdn_count', ?)",
                (str(after_count),),
            )

        return before_count, after_count
    finally:
        conn.close()


class IndexMdnToEvidenceAutomaton(BaseAutomaton):
    NAME = "index_mdn_to_evidence"
    DESCRIPTION = "Индексатор MDN BCD напрямую в db_v2/store/evidence/<spec_id>.db для всех спек каталога (0 regex)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--mdn-file",
            default=os.path.join(_SCRIPT_DIR, "external", "mdn_bcd", "data.json"),
            help="Путь к fetchers/external/mdn_bcd/data.json",
        )
        self.parser.add_argument(
            "--store-dir",
            default=os.path.join(_ROOT_DIR, "db_v2", "store"),
            help="Корневая папка хранилища db_v2/store",
        )
        self.parser.add_argument(
            "--schema",
            default=os.path.join(_ROOT_DIR, "db_v2", "schemas", "spec_evidence.sql"),
            help="Путь к DDL-схеме db_v2/schemas/spec_evidence.sql",
        )

    def validate_inputs(self) -> None:
        self.mdn_file = self.fail_fast_file(self.args.mdn_file, "MDN BCD data.json")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "Хранилище db_v2/store")
        self.catalog_db = self.fail_fast_file(
            os.path.join(self.store_dir, "catalog.db"),
            "Каталог db_v2/store/catalog.db",
        )
        self.schema_file = self.fail_fast_file(self.args.schema, "DDL spec_evidence.sql")

    def process(self) -> Dict[str, Any]:
        self.logger.to_both(f"[*] MDN BCD источник: {_rel_posix(self.mdn_file)}")
        self.logger.to_both(f"[*] Хранилище: {_rel_posix(self.store_dir)}")

        with open(self.schema_file, "r", encoding="utf-8") as fh:
            schema_sql = fh.read()

        mdn_meta_path = os.path.join(os.path.dirname(self.mdn_file), "manifest.json")
        bcd_version = ""
        bcd_timestamp = ""
        if os.path.isfile(mdn_meta_path):
            m_doc = read_json(mdn_meta_path)
            if isinstance(m_doc, dict):
                bcd_version = str(m_doc.get("bcd_version") or "")
                bcd_timestamp = str(m_doc.get("bcd_timestamp") or "")

        url_rules, canon_bases = _build_spec_url_rules(self.catalog_db)
        spec_ids = sorted(canon_bases.keys())
        spec_anchors = _load_all_spec_anchors(self.store_dir, spec_ids)
        self.logger.to_both(f"[*] Загружено спек каталога: {len(spec_ids)}, правил URL: {len(url_rules)}")

        per_spec_rows, scan_stats = _scan_mdn_bcd_to_specs(self.mdn_file, url_rules, spec_anchors)

        specs_rows: List[Dict[str, Any]] = []
        total_before = 0
        total_after = 0
        specs_with_mdn = 0

        for sid in spec_ids:
            rows = per_spec_rows.get(sid, [])
            ev_path = os.path.join(self.store_dir, "evidence", f"{sid}.db")
            if not rows and not os.path.isfile(ev_path):
                specs_rows.append({
                    "spec_id": sid,
                    "mdn_before": 0,
                    "mdn_after": 0,
                    "mdn_delta": 0,
                })
                continue
            before_n, after_n = _sync_spec_evidence_mdn(
                ev_path, schema_sql, rows, bcd_version, bcd_timestamp
            )
            total_before += before_n
            total_after += after_n
            if after_n > 0:
                specs_with_mdn += 1
            specs_rows.append({
                "spec_id": sid,
                "mdn_before": before_n,
                "mdn_after": after_n,
                "mdn_delta": after_n - before_n,
            })

        report = self.create_markdown_report("Индексация MDN BCD → db_v2/store/evidence/")
        report.kv([
            ("MDN BCD", f"v{bcd_version} ({bcd_timestamp})"),
            ("Спек в каталоге", len(spec_ids)),
            ("Спек с MDN-записями", specs_with_mdn),
            ("MDN записей до / после", f"{total_before} -> {total_after} (delta {total_after - total_before:+d})"),
            ("Точное совпадение якоря", scan_stats["matched_exact"]),
            ("Без точного якоря в specs/*.db", scan_stats["matched_unverified_anchor"]),
        ])
        report.table(
            sorted(specs_rows, key=lambda r: (-r["mdn_after"], r["spec_id"])),
            [
                ("spec_id", "Спека", "l", None),
                ("mdn_before", "До", "r", None),
                ("mdn_after", "После", "r", None),
                ("mdn_delta", "Дельта", "r", None),
            ],
        )
        md_path = report.save()
        self.logger.to_both(
            f"[OK] MDN BCD v{bcd_version}: {total_before} -> {total_after} записей "
            f"({specs_with_mdn}/{len(spec_ids)} спек) | Отчёт: {_rel_posix(md_path)}"
        )

        return {
            "mdn_bcd_version": bcd_version,
            "mdn_bcd_timestamp": bcd_timestamp,
            "specs_total": len(spec_ids),
            "specs_with_mdn": specs_with_mdn,
            "total_mdn_before": total_before,
            "total_mdn_after": total_after,
            "total_mdn_delta": total_after - total_before,
            "compat_nodes_seen": scan_stats["compat_nodes_seen"],
            "spec_urls_seen": scan_stats["spec_urls_seen"],
            "matched_exact": scan_stats["matched_exact"],
            "matched_unverified_anchor": scan_stats["matched_unverified_anchor"],
            "skipped_no_fragment": scan_stats["skipped_no_fragment"],
            "skipped_unknown_spec": scan_stats["skipped_unknown_spec"],
            "specs_rows_count": len(specs_rows),
            "specs_rows": specs_rows,
        }


if __name__ == "__main__":
    IndexMdnToEvidenceAutomaton().run()
