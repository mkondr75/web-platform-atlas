#!/usr/bin/env python3
"""
db_v2/pack_wpt_previews.py — Упаковщик витринной RO SQLite БД эталонных PNG
из laba_09/oracle_db/chrome_oracle.sqlite -> db_v2/store/wpt_previews.db.

Восстанавливает маппинг case_hash <-> test_path детерминированно прямо из
WPT MANIFEST-*.json.gz (по соли laba09-blind-exam-v1), связывает test + ref
через reftest_checks и дедуплицирует png_blob по png_sha256.
"""

from __future__ import annotations

import datetime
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
from io_kit import read_json

_DEFAULT_ORACLE_DB = os.path.join(_ROOT_DIR, "laba_09", "oracle_db", "chrome_oracle.sqlite")
_DEFAULT_LATEST_PTR = os.path.join(_ROOT_DIR, "fetchers", "external", "wpt_snapshots", "latest.json")
_DEFAULT_SCHEMA = os.path.join(_SCRIPT_DIR, "schemas", "wpt_previews.sql")
_DEFAULT_STORE_DIR = os.path.join(_SCRIPT_DIR, "store")
_DEFAULT_SALT = "laba09-blind-exam-v1"


def _make_case_hash(salt: str, case_id: str) -> str:
    return hashlib.sha256(f"{salt}:{case_id}".encode("utf-8")).hexdigest()[:16]


def _resolve_manifest_gz(latest_or_gz: str) -> str:
    if latest_or_gz.endswith(".gz"):
        return latest_or_gz
    ptr = read_json(latest_or_gz)
    rel = str(ptr.get("wpt_manifest_gz") or ptr.get("file") or "").strip()
    if not rel:
        raise ValueError(f"В {latest_or_gz} нет ключа 'wpt_manifest_gz'/'file'")
    return rel if os.path.isabs(rel) else os.path.join(_ROOT_DIR, rel)


def _index_manifest_hashes(
    manifest_gz: str, salt: str
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Строит test_hash -> {test_path, url, refs} и ref_hash -> ref_path из MANIFEST.json.gz."""
    with gzip.open(manifest_gz, "rt", encoding="utf-8") as fh:
        doc = json.load(fh)
    items = doc.get("items") or {}
    by_test_hash: Dict[str, Dict[str, Any]] = {}
    by_ref_hash: Dict[str, str] = {}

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
            raw_url = str(entry[0] or "")
            clean_url = raw_url.lstrip("/") or rel_file
            test_rel = _strip_qf(clean_url) or rel_file
            refs: List[Tuple[str, str]] = []
            if ttype in ("reftest", "print-reftest") and len(entry) >= 2 and isinstance(entry[1], list):
                for r in entry[1]:
                    if isinstance(r, list) and len(r) >= 2:
                        r_path = _strip_qf(str(r[0] or ""))
                        r_rel = str(r[1] or "==")
                        if r_path:
                            refs.append((r_path, r_rel))
                            rh = _make_case_hash(salt, f"ref:{r_path}")
                            by_ref_hash.setdefault(rh, r_path)

            cid = (
                f"{ttype}:{clean_url}"
                if (v_idx > 0 or "?" in clean_url or "#" in clean_url)
                else f"{ttype}:{test_rel}"
            )
            info = {"test_path": test_rel, "url": clean_url, "case_id": cid, "test_type": ttype, "refs": refs}
            by_test_hash.setdefault(_make_case_hash(salt, cid), info)
            if cid != f"{ttype}:{test_rel}":
                by_test_hash.setdefault(_make_case_hash(salt, f"{ttype}:{test_rel}"), info)

    for ttype in ("reftest", "visual", "crashtest", "manual", "testharness", "print-reftest"):
        sub = items.get(ttype)
        if isinstance(sub, dict):
            _walk(sub, [], ttype)
    return by_test_hash, by_ref_hash


def _collect_evidence_wpt_paths(store_dir: str) -> Set[str]:
    ev_dir = os.path.join(store_dir, "evidence")
    out: Set[str] = set()
    if not os.path.isdir(ev_dir):
        return out
    for fn in sorted(os.listdir(ev_dir)):
        if not fn.endswith(".db"):
            continue
        conn = sqlite3.connect(f"file:{os.path.join(ev_dir, fn)}?mode=ro", uri=True)
        try:
            for (tp,) in conn.execute("SELECT DISTINCT test_path FROM wpt_links"):
                norm = posixpath.normpath(str(tp or "").strip().replace("\\", "/")).lstrip("/")
                if norm and norm != ".":
                    out.add(norm)
        finally:
            conn.close()
    return out


class PackWptPreviewsAutomaton(BaseAutomaton):
    NAME = "pack_wpt_previews"
    DESCRIPTION = "Упаковка дедуплицированной витрины PNG-превью WPT (db_v2/store/wpt_previews.db) из chrome_oracle.sqlite"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--oracle-db",
            default=_DEFAULT_ORACLE_DB,
            help="Путь к laba_09/oracle_db/chrome_oracle.sqlite",
        )
        self.parser.add_argument(
            "--latest-json",
            default=_DEFAULT_LATEST_PTR,
            help="Путь к fetchers/external/wpt_snapshots/latest.json или MANIFEST-*.json.gz",
        )
        self.parser.add_argument(
            "--store-dir",
            default=_DEFAULT_STORE_DIR,
            help="Папка db_v2/store (выход: <store_dir>/wpt_previews.db)",
        )
        self.parser.add_argument(
            "--schema",
            default=_DEFAULT_SCHEMA,
            help="Путь к db_v2/schemas/wpt_previews.sql",
        )
        self.parser.add_argument(
            "--salt",
            default=_DEFAULT_SALT,
            help="Соль case_hash (по умолчанию laba09-blind-exam-v1)",
        )
        self.parser.add_argument(
            "--only-evidence",
            action="store_true",
            help="Паковать только те WPT-тесты, которые привязаны в db_v2/store/evidence/*.db",
        )

    def validate_inputs(self) -> None:
        self.oracle_db = self.fail_fast_file(self.args.oracle_db, "Chrome Oracle SQLite DB")
        self.latest_ptr = self.fail_fast_file(self.args.latest_json, "WPT latest.json / MANIFEST")
        self.manifest_gz = self.fail_fast_file(_resolve_manifest_gz(self.latest_ptr), "WPT MANIFEST-*.json.gz")
        self.schema_file = self.fail_fast_file(self.args.schema, "DDL wpt_previews.sql")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.db_out = os.path.join(self.store_dir, "wpt_previews.db")

    def process(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        built_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.logger.to_both("[*] Индексация WPT MANIFEST (восстановление case_hash -> test_path)...")
        by_test_hash, by_ref_hash = _index_manifest_hashes(self.manifest_gz, self.args.salt)
        evidence_paths = _collect_evidence_wpt_paths(self.store_dir)
        self.logger.to_both(
            f"[*] MANIFEST: {len(by_test_hash):,} test hashes, {len(by_ref_hash):,} ref hashes | "
            f"evidence WPT paths: {len(evidence_paths):,}"
        )

        with open(self.schema_file, "r", encoding="utf-8") as sf:
            schema_sql = sf.read()

        tmp_db = self.db_out + ".tmp"
        if os.path.exists(tmp_db):
            os.remove(tmp_db)
        out_conn = sqlite3.connect(tmp_db)
        out_conn.execute("PRAGMA journal_mode=OFF")
        out_conn.execute("PRAGMA synchronous=OFF")
        out_conn.execute("PRAGMA foreign_keys=ON")
        out_conn.executescript(schema_sql)

        src_conn = sqlite3.connect(f"file:{self.oracle_db}?mode=ro", uri=True)
        try:
            ref_checks: Dict[str, Tuple[str, str, int]] = {}
            for th, rh, rel, cm in src_conn.execute(
                "SELECT test_hash, ref_hash, relation, chrome_match FROM reftest_checks"
            ).fetchall():
                th_s = str(th)
                if th_s not in ref_checks or int(cm) == 1:
                    ref_checks[th_s] = (str(rh), str(rel), int(cm))

            ref_png_meta: Dict[str, Tuple[str, bytes]] = {}
            for chash, psha, pblob in src_conn.execute(
                "SELECT case_hash, png_sha256, png_blob FROM snapshots "
                "WHERE role = 'ref' AND status = 'ok' AND png_blob IS NOT NULL"
            ).fetchall():
                raw_b = bytes(pblob)
                sha = str(psha or "").strip() or hashlib.sha256(raw_b).hexdigest()
                ref_png_meta[str(chash)] = (sha, raw_b)

            seen_blobs: Set[str] = set()
            inserted_paths: Set[str] = set()
            raw_blob_bytes = 0
            dedup_blob_bytes = 0
            unresolved_hashes = 0
            skipped_non_evidence = 0
            evidence_matched_count = 0
            with_ref_png_count = 0
            suite_counts: Counter[str] = Counter()

            def _ensure_blob(sha: str, data: bytes) -> None:
                nonlocal dedup_blob_bytes
                if sha not in seen_blobs:
                    out_conn.execute(
                        "INSERT INTO png_blobs (png_sha256, byte_size, png_blob) VALUES (?, ?, ?)",
                        (sha, len(data), sqlite3.Binary(data)),
                    )
                    seen_blobs.add(sha)
                    dedup_blob_bytes += len(data)

            cur = src_conn.execute(
                "SELECT case_hash, suite, test_type, png_sha256, png_blob, non_white_pixels, wpt_rev "
                "FROM snapshots "
                "WHERE role = 'test' AND status = 'ok' AND png_blob IS NOT NULL "
                "ORDER BY case_hash"
            )
            for chash, suite, ttype, psha, pblob, nwp, wrev in cur:
                chash_s = str(chash)
                info = by_test_hash.get(chash_s)
                if info is None:
                    unresolved_hashes += 1
                    continue
                tpath = info["test_path"]
                if tpath in inserted_paths:
                    continue
                is_ev = tpath in evidence_paths
                if self.args.only_evidence and not is_ev:
                    skipped_non_evidence += 1
                    continue

                raw_b = bytes(pblob)
                sha = str(psha or "").strip() or hashlib.sha256(raw_b).hexdigest()
                raw_blob_bytes += len(raw_b)
                _ensure_blob(sha, raw_b)

                ref_path = ""
                ref_sha = ""
                relation = ""
                chrome_match = -1

                rc_hit = ref_checks.get(chash_s)
                if rc_hit is not None:
                    r_hash, relation, chrome_match = rc_hit
                    ref_path = by_ref_hash.get(r_hash, "")
                    r_blob_hit = ref_png_meta.get(r_hash)
                    if r_blob_hit is not None:
                        ref_sha, r_bytes = r_blob_hit
                        raw_blob_bytes += len(r_bytes)
                        _ensure_blob(ref_sha, r_bytes)
                        with_ref_png_count += 1
                elif info["refs"]:
                    ref_path, relation = info["refs"][0]
                    for cand_rh in (_make_case_hash(self.args.salt, f"ref:{ref_path}"), _make_case_hash(self.args.salt, ref_path)):
                        r_blob_hit = ref_png_meta.get(cand_rh)
                        if r_blob_hit is not None:
                            ref_sha, r_bytes = r_blob_hit
                            raw_blob_bytes += len(r_bytes)
                            _ensure_blob(ref_sha, r_bytes)
                            with_ref_png_count += 1
                            break

                out_conn.execute(
                    "INSERT INTO wpt_previews ("
                    "test_path, case_hash, suite, test_type, png_sha256, "
                    "ref_path, ref_png_sha256, relation, chrome_match, non_white_pixels, wpt_rev"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        tpath,
                        chash_s,
                        str(suite or ""),
                        str(ttype or info["test_type"]),
                        sha,
                        ref_path,
                        ref_sha,
                        relation,
                        int(chrome_match),
                        int(nwp),
                        str(wrev or ""),
                    ),
                )
                inserted_paths.add(tpath)
                suite_counts[str(suite or "")] += 1
                if is_ev:
                    evidence_matched_count += 1
        finally:
            src_conn.close()

        meta_rows = [
            ("schema_version", "1.0.0"),
            ("built_at", built_at),
            ("previews_count", str(len(inserted_paths))),
            ("unique_png_blobs_count", str(len(seen_blobs))),
            ("evidence_matched_count", str(evidence_matched_count)),
            ("only_evidence", "1" if self.args.only_evidence else "0"),
        ]
        out_conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)
        out_conn.commit()
        fk_err = len(out_conn.execute("PRAGMA foreign_key_check").fetchall())
        out_conn.close()

        os.replace(tmp_db, self.db_out)
        db_bytes = os.path.getsize(self.db_out)
        db_mb = round(db_bytes / (1024.0 * 1024.0), 2)
        raw_mb = round(raw_blob_bytes / (1024.0 * 1024.0), 2)
        dedup_mb = round(dedup_blob_bytes / (1024.0 * 1024.0), 2)
        dedup_ratio = round((1.0 - (dedup_blob_bytes / raw_blob_bytes)) * 100.0, 2) if raw_blob_bytes > 0 else 0.0
        elapsed = round(time.perf_counter() - t0, 2)

        suites_table = [{"suite": s, "previews_count": c} for s, c in suite_counts.most_common()]

        md = self.create_markdown_report("Упаковка витрины WPT PNG (`db_v2/store/wpt_previews.db`)")
        md.h2("1. Сводка")
        md.kv([
            ("БД", f"`db_v2/store/wpt_previews.db` ({db_mb} MB)"),
            ("Упаковано WPT-тестов с PNG", f"{len(inserted_paths):,} (из них с Ref PNG: {with_ref_png_count:,})"),
            ("Покрыто тестов из `evidence/*.db` (64 спеки)", f"{evidence_matched_count:,} из {len(evidence_paths):,}"),
            ("Уникальных PNG-блобов", f"{len(seen_blobs):,} (сырых {raw_mb} MB → дедуп {dedup_mb} MB, экономия {dedup_ratio}%)"),
            ("Нераспознанных хэшей из oracle", str(unresolved_hashes)),
            ("FK violations", str(fk_err)),
            ("Время", f"{elapsed}s"),
        ])
        md.h2("2. По сьютам")
        md.table(suites_table, [("suite", "Сьют", "left", None), ("previews_count", "PNG превью", "right", None)])
        md_path = md.save()

        self.logger.to_both(
            f"[+] wpt_previews.db готова ({db_mb} MB, {elapsed}s): {len(inserted_paths):,} превью "
            f"({len(seen_blobs):,} уник. PNG, экономия {dedup_ratio}%), "
            f"в evidence 64 спек: {evidence_matched_count:,}/{len(evidence_paths):,} | Отчёт: {md_path}"
        )

        return {
            "status": "ok" if fk_err == 0 else "error",
            "file": "db_v2/store/wpt_previews.db",
            "source_file": os.path.relpath(self.oracle_db, _ROOT_DIR).replace("\\", "/"),
            "db_size_bytes": db_bytes,
            "db_size_mb": db_mb,
            "previews_count": len(inserted_paths),
            "with_ref_png_count": with_ref_png_count,
            "unique_png_blobs_count": len(seen_blobs),
            "raw_png_mb": raw_mb,
            "dedup_png_mb": dedup_mb,
            "dedup_savings_pct": dedup_ratio,
            "evidence_total_paths": len(evidence_paths),
            "evidence_matched_count": evidence_matched_count,
            "unresolved_hashes_count": unresolved_hashes,
            "skipped_non_evidence_count": skipped_non_evidence,
            "fk_violations": fk_err,
            "suites_count": len(suites_table),
            "suites": suites_table,
            "elapsed_seconds": elapsed,
        }


if __name__ == "__main__":
    PackWptPreviewsAutomaton().run()
