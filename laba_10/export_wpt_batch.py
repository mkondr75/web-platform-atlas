#!/usr/bin/env python3
"""
laba_10/export_wpt_batch.py — Генератор JSONL-манифестов (dev / holdout)
из признаковой картотеки xray_wpt_css_XX.sqlite + WPT MANIFEST-*.json.gz
и (опционально) db_v2/store/evidence/*.db.

Выходные JSONL полностью совместимы с laba_09/build_oracle_db.py и гейтами laba_09
(сохраняют case_id, file, url, suite, test_type, tier, refs и детерминированный
70/30 сплит по file с солью laba09-blind-exam-v1).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import posixpath
import sqlite3
import sys
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
for _p in (_TOOLS_DIR, _ROOT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton
from io_kit import atomic_write_jsonl, discover_latest_artifact, read_json

_DEFAULT_LATEST_PTR = os.path.join(_ROOT_DIR, "fetchers", "external", "wpt_snapshots", "latest.json")
_DEFAULT_STORE_DIR = os.path.join(_ROOT_DIR, "db_v2", "store")
_DEFAULT_ORACLE_DB = os.path.join(_ROOT_DIR, "laba_09", "oracle_db", "chrome_oracle.sqlite")
_DEFAULT_SALT = "laba09-blind-exam-v1"

_TYPE_TO_TIER: Dict[str, str] = {
    "reftest": "R",
    "visual": "V",
    "manual": "M",
    "crashtest": "C",
    "testharness": "T",
    "print-reftest": "P",
}

_WAVE_PROFILES: Dict[str, Tuple[str, ...]] = {
    "wave1a": ("W1a_c1_c6_c8_active",),
    "wave1": ("W1a_c1_c6_c8_active", "W1b_c7_pos_tables_pseudo"),
    "visual_64": (
        "W1a_c1_c6_c8_active",
        "W1b_c7_pos_tables_pseudo",
        "W2_c9_flex_grid",
        "W3_secondary_static_css",
    ),
    "visual_64_plus_evidence": (
        "W1a_c1_c6_c8_active",
        "W1b_c7_pos_tables_pseudo",
        "W2_c9_flex_grid",
        "W3_secondary_static_css",
    ),
}


def _make_case_hash(salt: str, case_id: str) -> str:
    return hashlib.sha256(f"{salt}:{case_id}".encode("utf-8")).hexdigest()[:16]


def _pick_split(salt: str, rel_file: str, holdout_pct: int) -> str:
    digest = hashlib.sha256(f"{salt}:{rel_file}".encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:4], "big") % 10000
    return "holdout" if bucket < (holdout_pct * 100) else "dev"


def _resolve_manifest_gz(latest_or_gz: str) -> str:
    if latest_or_gz.endswith(".gz"):
        return latest_or_gz
    ptr = read_json(latest_or_gz)
    rel = str(ptr.get("wpt_manifest_gz") or ptr.get("file") or "").strip()
    if not rel:
        raise ValueError(f"В {latest_or_gz} нет ключа 'wpt_manifest_gz'/'file'")
    return rel if os.path.isabs(rel) else os.path.join(_ROOT_DIR, rel)


def _walk_manifest_all(manifest_gz: str) -> Dict[str, Dict[str, Any]]:
    """Индексирует MANIFEST.json.gz по каноническому case_id (<test_type>:<rel_or_url>)."""
    with gzip.open(manifest_gz, "rt", encoding="utf-8") as fh:
        doc = json.load(fh)
    items = doc.get("items") or {}
    out: Dict[str, Dict[str, Any]] = {}

    def _strip_qf(raw: str) -> str:
        s = raw.lstrip("/")
        for sep in ("#", "?"):
            idx = s.find(sep)
            if idx >= 0:
                s = s[:idx]
        return s

    def _walk(node: Any, parts: List[str], ttype: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                _walk(v, parts + [k], ttype)
            return
        if not isinstance(node, list) or len(node) < 2:
            return
        rel_file = "/".join(parts)
        for v_idx, entry in enumerate(node[1:]):
            if not isinstance(entry, list) or not entry:
                continue
            clean_url = str(entry[0] or "").lstrip("/") or rel_file
            test_rel = _strip_qf(clean_url) or rel_file
            refs: List[List[str]] = []
            if ttype in ("reftest", "print-reftest") and len(entry) >= 2 and isinstance(entry[1], list):
                for r in entry[1]:
                    if isinstance(r, list) and len(r) >= 2:
                        r_path = _strip_qf(str(r[0] or ""))
                        r_rel = str(r[1] or "==")
                        if r_path and r_rel in ("==", "!="):
                            refs.append([r_path, r_rel])
            cid = (
                f"{ttype}:{clean_url}"
                if (v_idx > 0 or "?" in clean_url or "#" in clean_url)
                else f"{ttype}:{test_rel}"
            )
            p_seg = test_rel.split("/")
            suite = "/".join(p_seg[:2]) if len(p_seg) >= 2 else p_seg[0]
            out[cid] = {
                "case_id": cid,
                "file": test_rel,
                "url": clean_url,
                "test_type": ttype,
                "tier": _TYPE_TO_TIER.get(ttype, "X"),
                "suite": suite,
                "refs": refs,
            }

    for ttype in _TYPE_TO_TIER:
        sub = items.get(ttype)
        if isinstance(sub, dict):
            _walk(sub, [], ttype)
    return out


def _collect_evidence_wpt_paths(store_dir: str) -> Set[str]:
    """Собирает все уникальные test_path из db_v2/store/evidence/*.db."""
    ev_dir = os.path.join(store_dir, "evidence")
    out: Set[str] = set()
    if not os.path.isdir(ev_dir):
        return out
    for fn in sorted(os.listdir(ev_dir)):
        if not fn.endswith(".db"):
            continue
        db_p = os.path.join(ev_dir, fn)
        conn = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True)
        try:
            for (tp,) in conn.execute("SELECT DISTINCT test_path FROM wpt_links"):
                norm = posixpath.normpath(str(tp or "").strip().replace("\\", "/")).lstrip("/")
                if norm and norm != ".":
                    out.add(norm)
        finally:
            conn.close()
    return out


def _load_existing_oracle_ok_hashes(oracle_db: str) -> Set[str]:
    if not oracle_db or not os.path.isfile(oracle_db):
        return set()
    conn = sqlite3.connect(f"file:{oracle_db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT case_hash FROM snapshots WHERE status = 'ok' AND png_blob IS NOT NULL"
        ).fetchall()
        return {str(r[0]) for r in rows}
    finally:
        conn.close()


def _select_smoke_case_ids(conn: sqlite3.Connection, cap: int = 3) -> List[str]:
    """Быстрый 2-фазный Set Cover по готовым V1_static_reftest_or_visual кейсам Wave 1."""
    rows = conn.execute(
        "SELECT case_id, props_json, at_rules_json, funcs_json, help_specs_json, byte_size "
        "FROM tests "
        "WHERE engine_wave IN ('W1a_c1_c6_c8_active', 'W1b_c7_pos_tables_pseudo') "
        "AND layer_bucket = 'V1_static_reftest_or_visual' "
        "ORDER BY byte_size ASC, case_id ASC"
    ).fetchall()
    parsed: List[Tuple[str, Set[str], int]] = []
    for cid, pj, aj, fj, sj, bsz in rows:
        atoms: Set[str] = set()
        for p in json.loads(pj or "[]"):
            atoms.add(f"p:{p}")
        for a in json.loads(aj or "[]"):
            atoms.add(f"a:{a}")
        for f in json.loads(fj or "[]"):
            atoms.add(f"f:{f}")
        for s in json.loads(sj or "[]"):
            atoms.add(f"s:{s}")
        if atoms:
            parsed.append((str(cid), atoms, int(bsz)))

    counts: Counter[str] = Counter()
    chosen: List[str] = []
    chosen_set: Set[str] = set()
    for target_cap in (1, cap):
        if target_cap < 1:
            continue
        while True:
            best_idx = -1
            best_gain = 0
            best_size = 10**12
            for idx, (cid, atoms, bsz) in enumerate(parsed):
                if cid in chosen_set:
                    continue
                gain = sum(1 for a in atoms if counts[a] < target_cap)
                if gain > best_gain or (gain == best_gain and gain > 0 and bsz < best_size):
                    best_gain = gain
                    best_idx = idx
                    best_size = bsz
            if best_idx < 0 or best_gain <= 0:
                break
            cid, atoms, _ = parsed[best_idx]
            chosen.append(cid)
            chosen_set.add(cid)
            for a in atoms:
                counts[a] += 1
    return chosen


class ExportWptBatchAutomaton(BaseAutomaton):
    NAME = "export_wpt_batch"
    DESCRIPTION = "Экспорт признаковых батчей WPT (dev/holdout JSONL) из xray_wpt_css.sqlite + MANIFEST для Chrome Oracle и laba_09"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--profile",
            choices=("smoke", "wave1a", "wave1", "visual_64", "evidence_visual", "visual_64_plus_evidence"),
            default="visual_64_plus_evidence",
            help="Профиль выборки WPT-кейсов (по умолчанию visual_64_plus_evidence)",
        )
        self.parser.add_argument(
            "--xray-db",
            default="",
            help="Путь к xray_wpt_css_XX.sqlite (пусто = автопоиск последней в laba_10/out)",
        )
        self.parser.add_argument(
            "--latest-json",
            default=_DEFAULT_LATEST_PTR,
            help="Путь к fetchers/external/wpt_snapshots/latest.json или MANIFEST-*.json.gz",
        )
        self.parser.add_argument(
            "--store-dir",
            default=_DEFAULT_STORE_DIR,
            help="Путь к db_v2/store (для профилей с evidence)",
        )
        self.parser.add_argument(
            "--oracle-db",
            default=_DEFAULT_ORACLE_DB,
            help="Путь к chrome_oracle.sqlite для подсчёта дельты досъёма",
        )
        self.parser.add_argument(
            "--suites",
            default="",
            help="Опциональный фильтр сьютов через запятую (например css/css-text,css/css-position)",
        )
        self.parser.add_argument(
            "--holdout-pct",
            type=int,
            default=30,
            help="Доля holdout-сплита в процентах (по умолчанию 30)",
        )
        self.parser.add_argument(
            "--salt",
            default=_DEFAULT_SALT,
            help="Соль детерминированного сплита и case_hash",
        )
        self.parser.add_argument(
            "--dev-out",
            default="",
            help="Явный путь для dev JSONL (пусто = <out_dir>/batch_<profile>_dev.jsonl)",
        )
        self.parser.add_argument(
            "--holdout-out",
            default="",
            help="Явный путь для holdout JSONL (пусто = <out_dir>/batch_<profile>_holdout.jsonl)",
        )

    def validate_inputs(self) -> None:
        if self.args.xray_db.strip():
            self.xray_db = self.fail_fast_file(self.args.xray_db.strip(), "Xray WPT SQLite DB")
        else:
            found = discover_latest_artifact(os.path.join(_SCRIPT_DIR, "out"), "xray_wpt_css", ".sqlite")
            if not found:
                self._abort("Не найден xray_wpt_css_XX.sqlite в laba_10/out — сначала прогоните laba_10/xray_wpt_css.py.")
            self.xray_db = self.fail_fast_file(found, "Xray WPT SQLite DB (auto)")

        self.latest_ptr = self.fail_fast_file(self.args.latest_json, "WPT latest.json / MANIFEST")
        self.manifest_gz = self.fail_fast_file(_resolve_manifest_gz(self.latest_ptr), "WPT MANIFEST-*.json.gz")
        self.dev_out = self.args.dev_out.strip() or os.path.join(
            self.out_dir, f"batch_{self.args.profile}_dev.jsonl"
        )
        self.holdout_out = self.args.holdout_out.strip() or os.path.join(
            self.out_dir, f"batch_{self.args.profile}_holdout.jsonl"
        )

    def _select_case_ids(
        self,
        xray_conn: sqlite3.Connection,
        manifest_idx: Dict[str, Dict[str, Any]],
        evidence_paths: Set[str],
    ) -> Tuple[List[str], Dict[str, int]]:
        prof = self.args.profile
        selected: Set[str] = set()
        stats = {"from_xray_wave": 0, "from_evidence": 0, "skipped_missing_in_manifest": 0}

        if prof == "smoke":
            cids = _select_smoke_case_ids(xray_conn, cap=3)
            selected.update(cids)
            stats["from_xray_wave"] = len(cids)
        elif prof in _WAVE_PROFILES:
            waves = _WAVE_PROFILES[prof]
            ph = ",".join("?" for _ in waves)
            rows = xray_conn.execute(
                f"SELECT case_id FROM tests "
                f"WHERE engine_wave IN ({ph}) AND layer_bucket = 'V1_static_reftest_or_visual'",
                waves,
            ).fetchall()
            for (cid,) in rows:
                selected.add(str(cid))
            stats["from_xray_wave"] = len(rows)

        if prof in ("evidence_visual", "visual_64_plus_evidence"):
            ev_added = 0
            for cid, rec in manifest_idx.items():
                if rec["test_type"] not in ("reftest", "visual"):
                    continue
                if rec["file"] in evidence_paths or cid in evidence_paths:
                    if cid not in selected:
                        selected.add(cid)
                        ev_added += 1
            stats["from_evidence"] = ev_added

        suites_filter = {s.strip() for s in self.args.suites.split(",") if s.strip()}
        final_ids: List[str] = []
        for cid in sorted(selected):
            rec = manifest_idx.get(cid)
            if rec is None:
                stats["skipped_missing_in_manifest"] += 1
                continue
            if suites_filter and rec["suite"] not in suites_filter:
                continue
            final_ids.append(cid)
        return final_ids, stats

    def process(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        self.logger.to_both(
            f"[*] Экспорт батча WPT | profile={self.args.profile} | xray={os.path.basename(self.xray_db)}"
        )
        manifest_idx = _walk_manifest_all(self.manifest_gz)
        evidence_paths = (
            _collect_evidence_wpt_paths(self.args.store_dir)
            if "evidence" in self.args.profile
            else set()
        )
        existing_ok_png = _load_existing_oracle_ok_hashes(self.args.oracle_db)

        conn = sqlite3.connect(f"file:{self.xray_db}?mode=ro", uri=True)
        try:
            case_ids, sel_stats = self._select_case_ids(conn, manifest_idx, evidence_paths)
        finally:
            conn.close()

        dev_rows: List[Dict[str, Any]] = []
        holdout_rows: List[Dict[str, Any]] = []
        suite_counts: Counter[str] = Counter()
        type_counts: Counter[str] = Counter()
        already_png = 0
        need_capture = 0

        for cid in case_ids:
            rec = manifest_idx[cid]
            split = _pick_split(self.args.salt, rec["file"], self.args.holdout_pct)
            chash = _make_case_hash(self.args.salt, cid)
            if chash in existing_ok_png:
                already_png += 1
            else:
                need_capture += 1
            out_rec = {
                "case_id": cid,
                "case_hash": chash,
                "file": rec["file"],
                "url": rec["url"],
                "suite": rec["suite"],
                "test_type": rec["test_type"],
                "tier": rec["tier"],
                "refs": rec["refs"],
            }
            if split == "holdout":
                holdout_rows.append(out_rec)
            else:
                dev_rows.append(out_rec)
            suite_counts[rec["suite"]] += 1
            type_counts[rec["test_type"]] += 1

        atomic_write_jsonl(self.dev_out, dev_rows)
        atomic_write_jsonl(self.holdout_out, holdout_rows)

        suites_table = [
            {"suite": s, "cases_count": c}
            for s, c in suite_counts.most_common()
        ]
        elapsed = round(time.perf_counter() - t0, 2)

        md = self.create_markdown_report(f"Экспорт WPT-батча `{self.args.profile}`")
        md.h2("1. Сводка")
        md.kv([
            ("Профиль", self.args.profile),
            ("Xray БД", os.path.relpath(self.xray_db, _ROOT_DIR).replace("\\", "/")),
            ("WPT MANIFEST", os.path.relpath(self.manifest_gz, _ROOT_DIR).replace("\\", "/")),
            ("Всего кейсов", f"{len(case_ids):,} (dev={len(dev_rows):,}, holdout={len(holdout_rows):,})"),
            ("Уже с PNG в chrome_oracle", f"{already_png:,}"),
            ("Дельта к досъёму PNG", f"{need_capture:,}"),
            ("Файлы вывода", f"`{os.path.relpath(self.dev_out, _ROOT_DIR).replace(chr(92), '/')}`, `{os.path.relpath(self.holdout_out, _ROOT_DIR).replace(chr(92), '/')}`"),
        ])
        md.h2("2. Распределение по сьютам")
        md.table(suites_table, [("suite", "Сьют", "left", None), ("cases_count", "Кейсов", "right", None)])
        md_path = md.save()

        self.logger.to_both(
            f"[+] Экспорт готов ({elapsed}s): {len(case_ids):,} кейсов "
            f"(dev={len(dev_rows):,}, holdout={len(holdout_rows):,}) | "
            f"уже с PNG: {already_png:,} | дельта досъёма: {need_capture:,} | Отчёт: {md_path}"
        )

        return {
            "status": "ok",
            "profile": self.args.profile,
            "source_file": os.path.relpath(self.xray_db, _ROOT_DIR).replace("\\", "/"),
            "manifest_file": os.path.relpath(self.manifest_gz, _ROOT_DIR).replace("\\", "/"),
            "dev_file": os.path.relpath(self.dev_out, _ROOT_DIR).replace("\\", "/"),
            "holdout_file": os.path.relpath(self.holdout_out, _ROOT_DIR).replace("\\", "/"),
            "total_cases": len(case_ids),
            "dev_cases": len(dev_rows),
            "holdout_cases": len(holdout_rows),
            "already_with_png_count": already_png,
            "delta_to_capture_count": need_capture,
            "evidence_paths_seen_count": len(evidence_paths),
            "selection_breakdown": sel_stats,
            "by_type": dict(type_counts),
            "suites_breakdown_count": len(suites_table),
            "suites_breakdown": suites_table,
            "elapsed_seconds": elapsed,
        }


if __name__ == "__main__":
    ExportWptBatchAutomaton().run()
