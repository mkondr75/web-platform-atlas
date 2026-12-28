#!/usr/bin/env python3
"""
index_wpt_from_snapshot.py — детерминированная переиндексация wpt_links
в db_v2/store/evidence/<spec_id>.db напрямую из датированного WPT .tar.gz снапшота.

Инварианты:
- 0 regex (stdlib HTMLParser для .html/.xhtml и строковый разбор '// META: spec=' для .js/.mjs).
- Строгая привязка к реальным уникальным anchor_url из db_v2/store/specs/<spec_id>.db:anchors.
- Никакой подмены составных WHATWG-якорей '#section:term' на правую часть '#term':
  сначала проверяется точный '#frag' (help_exact), затем для whatwg-html допускается
  только левая часть '#section' (help_section).
- Полная атомарная замена wpt_links в evidence/*.db с сохранением mdn_bcd и impl_refs,
  зачисткой осиротевших anchors и проверкой PRAGMA foreign_key_check = 0.
"""

from __future__ import annotations

import datetime
import os
import posixpath
import sqlite3
import sys
import tarfile
import time
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from io_kit import read_json

_HTML_EXTS = frozenset({".html", ".htm", ".xhtml"})
_JS_EXTS = frozenset({".js", ".mjs"})
_SUPPORT_DIR_NAMES = frozenset({"support", "resources", "tools"})
_CIRCLED_NUMS = "".join(chr(c) for c in range(0x2460, 0x2474)) + "\u24ea"

# Дополнительные исторические алиасы спецификаций (помимо автогенерации из catalog.db)
_EXTRA_URL_ALIASES: Dict[str, Tuple[str, ...]] = {
    "whatwg-html": (
        "www.w3.org/tr/html5",
        "www.w3.org/tr/html51",
        "www.w3.org/tr/html52",
        "www.w3.org/tr/html53",
        "w3c.github.io/html",
    ),
    "whatwg-dom": (
        "www.w3.org/tr/dom",
        "www.w3.org/tr/domcore",
        "www.w3.org/tr/dom-level-3-core",
    ),
    "w3c-uievents": (
        "www.w3.org/tr/dom-level-3-events",
        "dvcs.w3.org/hg/dom3events",
        "rawgit.com/w3c/uievents",
    ),
    "w3c-css-grid-1": ("www.w3.org/tr/css3-grid-layout",),
    "w3c-css-flexbox-1": ("www.w3.org/tr/css3-flexbox",),
    "w3c-css-box-4": ("www.w3.org/tr/css3-box",),
    "w3c-css-values-4": ("www.w3.org/tr/css3-values",),
    "w3c-css-cascade-4": ("www.w3.org/tr/css3-cascade",),
    "w3c-css-syntax-3": ("www.w3.org/tr/css3-syntax",),
}


def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


class _WptHelpHtmlParser(HTMLParser):
    """Извлекает <title> и <link rel='help' href='...'> из HTML-теста WPT без regex."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts: List[str] = []
        self.help_hrefs: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "title":
            self.in_title = True
            return
        if t != "link":
            return
        rel_val = ""
        href_val = ""
        for k, v in attrs:
            kl = k.lower()
            if kl == "rel":
                rel_val = (v or "").lower()
            elif kl == "href":
                href_val = (v or "").strip()
        if href_val and "help" in rel_val.split():
            self.help_hrefs.append(href_val)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)


def _extract_js_meta_specs(text: str) -> Tuple[str, List[str]]:
    """Извлекает // META: title=... и // META: spec=... из заголовка JS-теста WPT."""
    title = ""
    hrefs: List[str] = []
    for line in text.splitlines()[:40]:
        s = line.strip()
        if not s.startswith("//"):
            if s and not s.startswith("/*") and not s.startswith("*"):
                break
            continue
        body = s[2:].strip()
        if not body.startswith("META:"):
            continue
        meta_body = body[5:].strip()
        if meta_body.startswith("title="):
            title = meta_body[6:].strip()
        elif meta_body.startswith("spec="):
            val = meta_body[5:].strip()
            if val:
                hrefs.append(val)
    return title, hrefs


def _strip_dated_w3c_tr(host_path: str) -> str:
    """Нормализует www.w3.org/tr/2018/cr-css-flexbox-1-20181119 -> www.w3.org/tr/css-flexbox-1."""
    parts = host_path.split("/")
    if len(parts) < 4 or parts[0] != "www.w3.org" or parts[1] != "tr":
        return host_path
    year = parts[2]
    if len(year) != 4 or not year.isdigit():
        return host_path
    slug_part = parts[3]
    # Снимаем ведущий статус (wd-, cr-, pr-, rec-, note-, per-, ed-)
    for pref in ("wd-", "cr-", "pr-", "rec-", "note-", "per-", "ed-"):
        if slug_part.startswith(pref):
            slug_part = slug_part[len(pref) :]
            break
    # Снимаем конечную дату -YYYYMMDD
    if len(slug_part) > 9 and slug_part[-9] == "-" and slug_part[-8:].isdigit():
        slug_part = slug_part[:-9]
    if slug_part:
        return f"www.w3.org/tr/{slug_part}"
    return host_path


def _build_spec_url_rules(catalog_db: str) -> Tuple[List[Tuple[str, str, str]], Dict[str, str]]:
    """Строит отсортированный список (host_path_prefix, spec_id, canonical_base) для всех спек каталога."""
    conn = sqlite3.connect(f"file:{catalog_db}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT spec_id, base_url FROM specs ORDER BY spec_id").fetchall()
    finally:
        conn.close()

    rules_map: Dict[str, Tuple[str, str]] = {}
    canon_bases: Dict[str, str] = {}

    def _add_rule(prefix: str, spec_id: str, canon_base: str) -> None:
        p = prefix.strip().lower().rstrip("/")
        if p and p not in rules_map:
            rules_map[p] = (spec_id, canon_base)

    for sid_raw, base_raw in rows:
        sid = str(sid_raw).strip()
        canon_base = str(base_raw).strip().rstrip("/")
        if not sid or not canon_base:
            continue
        canon_bases[sid] = canon_base
        sp = urlsplit(canon_base)
        host = sp.netloc.lower()
        path = sp.path.lower().rstrip("/")
        hp = f"{host}{path}".rstrip("/")
        _add_rule(hp, sid, canon_base)

        # Автогенерация типовых W3C/CSSWG зеркал для каждой спеки
        if host == "drafts.csswg.org" and path.startswith("/"):
            slug = path.lstrip("/").split("/", 1)[0]
            _add_rule(f"www.w3.org/tr/{slug}", sid, canon_base)
            _add_rule(f"dev.w3.org/csswg/{slug}", sid, canon_base)
            if "-" in slug and slug.rsplit("-", 1)[1].isdigit():
                unver = slug.rsplit("-", 1)[0]
                _add_rule(f"drafts.csswg.org/{unver}", sid, canon_base)
                _add_rule(f"www.w3.org/tr/{unver}", sid, canon_base)
                _add_rule(f"dev.w3.org/csswg/{unver}", sid, canon_base)
        elif host == "w3c.github.io" and path.startswith("/"):
            slug = path.lstrip("/").split("/", 1)[0]
            _add_rule(f"www.w3.org/tr/{slug}", sid, canon_base)
        elif host == "www.w3.org" and path.startswith("/tr/"):
            slug = path[4:].split("/", 1)[0]
            _add_rule(f"w3c.github.io/{slug}", sid, canon_base)

        for alias in _EXTRA_URL_ALIASES.get(sid, ()):
            _add_rule(alias, sid, canon_base)

    # Самые длинные префиксы проверяются первыми
    rules = sorted(
        [(pref, val[0], val[1]) for pref, val in rules_map.items()],
        key=lambda x: (-len(x[0]), x[0]),
    )
    return rules, canon_bases


def _load_all_spec_anchors(store_dir: str, spec_ids: List[str]) -> Dict[str, Set[str]]:
    """Загружает канонические anchor_url из db_v2/store/specs/<spec_id>.db для всех спек."""
    out: Dict[str, Set[str]] = {}
    for sid in spec_ids:
        sp_path = os.path.join(store_dir, "specs", f"{sid}.db")
        if not os.path.isfile(sp_path):
            out[sid] = set()
            continue
        conn = sqlite3.connect(f"file:{sp_path}?mode=ro", uri=True)
        try:
            out[sid] = {
                str(r[0]).strip()
                for r in conn.execute("SELECT anchor_url FROM anchors").fetchall()
                if r[0]
            }
        finally:
            conn.close()
    return out


def _resolve_help_href(
    raw_href: str,
    url_rules: List[Tuple[str, str, str]],
    spec_anchors: Dict[str, Set[str]],
) -> Tuple[str, str, str]:
    """
    Сопоставляет raw_href с реальным anchor_url из spec_anchors.
    Возвращает (spec_id, resolved_anchor_url, status_kind):
      - 'help_exact': точное 1-в-1 совпадение с anchors спеки;
      - 'help_section': для whatwg-html '#section:term' -> левая часть '#section' есть в anchors;
      - 'no_fragment' / 'unknown_spec' / 'unmatched': в БД не пишется.
    """
    cleaned = raw_href.strip().rstrip(".,;:")
    if not cleaned:
        return "", "", "empty"
    sp = urlsplit(cleaned)
    if sp.scheme.lower() not in ("http", "https") or not sp.netloc:
        return "", "", "non_http"

    host = sp.netloc.lower()
    path = sp.path.lower()
    for suffix in ("/index.html", "/overview.html", "/index.htm", "/overview.htm"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    host_path = _strip_dated_w3c_tr(f"{host}{path}".rstrip("/"))

    matched_sid = ""
    canon_base = ""
    for prefix, sid, cbase in url_rules:
        if host_path == prefix or host_path.startswith(prefix + "/"):
            matched_sid = sid
            canon_base = cbase
            break
    if not matched_sid:
        return "", "", "unknown_spec"

    frag = sp.fragment.strip().lower()
    if ":~:" in frag:
        frag = frag.split(":~:", 1)[0].strip()
    if not frag:
        return matched_sid, "", "no_fragment"

    if matched_sid == "whatwg-html" and frag.endswith("-dev") and len(frag) > 4:
        frag = frag[:-4]
    if frag.startswith("ref-for-"):
        frag = frag[len("ref-for-") :].rstrip(_CIRCLED_NUMS).strip()

    valid_set = spec_anchors.get(matched_sid, set())
    exact_url = f"{canon_base}#{frag}"
    if exact_url in valid_set:
        return matched_sid, exact_url, "help_exact"

    # Для WHATWG HTML составной якорь '#section:term' -> ТОЛЬКО левая часть '#section', никогда правая!
    if matched_sid == "whatwg-html" and ":" in frag:
        lhs = frag.split(":", 1)[0].strip()
        if lhs:
            sec_url = f"{canon_base}#{lhs}"
            if sec_url in valid_set:
                return matched_sid, sec_url, "help_section"

    return matched_sid, exact_url, "unmatched"


def _scan_tar_wpt_links(
    tar_path: str,
    url_rules: List[Tuple[str, str, str]],
    spec_anchors: Dict[str, Set[str]],
    logger: Any,
) -> Dict[str, Any]:
    """Читает весь WPT .tar.gz в RAM-потоке и собирает проверенные привязки wpt_links по спекам."""
    per_spec_rows: Dict[str, Dict[Tuple[str, str], Tuple[str, str, str, str, str]]] = {}
    per_spec_exact: Dict[str, int] = {}
    per_spec_section: Dict[str, int] = {}
    per_spec_unmatched: Dict[str, int] = {}
    unmatched_sample: List[Dict[str, str]] = []

    files_scanned = 0
    html_files = 0
    js_files = 0
    raw_hrefs_seen = 0
    skipped_no_fragment = 0
    skipped_unknown_spec = 0

    with tarfile.open(tar_path, mode="r:gz") as tf:
        for member in tf:
            if not member.isfile():
                continue
            norm_name = posixpath.normpath(member.name).lstrip("/")
            rel_path = norm_name[4:] if norm_name.startswith("wpt/") else norm_name
            parts = rel_path.split("/")
            if any(seg in _SUPPORT_DIR_NAMES for seg in parts[:-1]):
                continue
            _, ext = posixpath.splitext(rel_path.lower())
            if ext not in _HTML_EXTS and ext not in _JS_EXTS:
                continue

            files_scanned += 1
            if files_scanned % 15000 == 0:
                logger.to_both(f"    ... проиндексировано {files_scanned:,} WPT-файлов из .tar.gz")

            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            raw_bytes = fobj.read(65536)
            text = raw_bytes.decode("utf-8", errors="replace")

            if ext in _HTML_EXTS:
                html_files += 1
                parser = _WptHelpHtmlParser()
                parser.feed(text)
                parser.close()
                title = " ".join("".join(parser.title_parts).split())[:300]
                hrefs = parser.help_hrefs
            else:
                js_files += 1
                title, hrefs = _extract_js_meta_specs(text)
                title = title[:300]

            if not hrefs:
                continue

            wpt_fyi_url = f"https://wpt.fyi/results/{rel_path}"
            for raw_href in hrefs:
                raw_hrefs_seen += 1
                sid, aurl, kind = _resolve_help_href(raw_href, url_rules, spec_anchors)
                if kind == "no_fragment":
                    skipped_no_fragment += 1
                    continue
                if kind in ("unknown_spec", "empty", "non_http"):
                    skipped_unknown_spec += 1
                    continue
                if kind == "unmatched":
                    per_spec_unmatched[sid] = per_spec_unmatched.get(sid, 0) + 1
                    if len(unmatched_sample) < 200:
                        unmatched_sample.append({
                            "spec_id": sid,
                            "test_path": rel_path,
                            "anchor_url": aurl,
                            "raw_href": raw_href,
                        })
                    continue

                bucket = per_spec_rows.setdefault(sid, {})
                pair_key = (aurl, rel_path)
                prev = bucket.get(pair_key)
                # Приоритет help_exact над help_section при совпадении пары
                if prev is None or (prev[2] != "help_exact" and kind == "help_exact"):
                    bucket[pair_key] = (aurl, rel_path, kind, title, wpt_fyi_url)

    for sid, bucket in per_spec_rows.items():
        ex_cnt = sum(1 for row in bucket.values() if row[2] == "help_exact")
        sec_cnt = sum(1 for row in bucket.values() if row[2] == "help_section")
        per_spec_exact[sid] = ex_cnt
        per_spec_section[sid] = sec_cnt

    return {
        "files_scanned": files_scanned,
        "html_files": html_files,
        "js_files": js_files,
        "raw_hrefs_seen": raw_hrefs_seen,
        "skipped_no_fragment": skipped_no_fragment,
        "skipped_unknown_spec": skipped_unknown_spec,
        "per_spec_rows": per_spec_rows,
        "per_spec_exact": per_spec_exact,
        "per_spec_section": per_spec_section,
        "per_spec_unmatched": per_spec_unmatched,
        "unmatched_sample": unmatched_sample,
    }


def _sync_spec_evidence_wpt(
    ev_path: str,
    spec_id: str,
    schema_sql: str,
    rows: List[Tuple[str, str, str, str, str]],
    snap_sha: str,
    snap_date: str,
    built_at: str,
) -> Tuple[int, int, int, int]:
    """
    Атомарно заменяет wpt_links в evidence/<spec_id>.db, не трогая mdn_bcd и impl_refs.
    Если файла evidence/<spec_id>.db ещё нет, инициализирует его по каноническому spec_evidence.sql.
    Возвращает (wpt_before, wpt_after, orphan_anchors_removed, fk_violations).
    """
    existed = os.path.isfile(ev_path)
    if not existed:
        os.makedirs(os.path.dirname(ev_path), exist_ok=True)
    conn = sqlite3.connect(ev_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        if not existed:
            conn.executescript(schema_sql)
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                [
                    ("schema_version", "2.1.0"),
                    ("spec_id", spec_id),
                    ("built_at", built_at),
                    ("mdn_count", "0"),
                    ("impl_count", "0"),
                ],
            )
        wpt_before = int(conn.execute("SELECT COUNT(*) FROM wpt_links").fetchone()[0])

        with conn:
            conn.execute("DELETE FROM wpt_links")

            anchor_map = {
                str(r[1]): int(r[0])
                for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors").fetchall()
            }
            next_aid = (max(anchor_map.values()) + 1) if anchor_map else 1

            new_anchors: List[Tuple[int, str]] = []
            wpt_insert: List[Tuple[int, str, str, str, str]] = []
            for aurl, tpath, lkind, title, fyi_url in rows:
                aid = anchor_map.get(aurl)
                if aid is None:
                    aid = next_aid
                    next_aid += 1
                    anchor_map[aurl] = aid
                    new_anchors.append((aid, aurl))
                wpt_insert.append((aid, tpath, lkind, title, fyi_url))

            if new_anchors:
                conn.executemany(
                    "INSERT INTO anchors (anchor_id, anchor_url) VALUES (?, ?)",
                    new_anchors,
                )
            if wpt_insert:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO wpt_links (anchor_id, test_path, link_kind, title, wpt_fyi_url)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    wpt_insert,
                )

            # Чистим осиротевшие anchors (не используемые ни в wpt_links, ни в mdn_bcd, ни в impl_refs)
            has_impl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='impl_refs'"
            ).fetchone() is not None
            if has_impl:
                cur_del = conn.execute(
                    """
                    DELETE FROM anchors
                    WHERE anchor_id NOT IN (SELECT anchor_id FROM wpt_links)
                      AND anchor_id NOT IN (SELECT anchor_id FROM mdn_bcd)
                      AND anchor_id NOT IN (SELECT anchor_id FROM impl_refs)
                    """
                )
            else:
                cur_del = conn.execute(
                    """
                    DELETE FROM anchors
                    WHERE anchor_id NOT IN (SELECT anchor_id FROM wpt_links)
                      AND anchor_id NOT IN (SELECT anchor_id FROM mdn_bcd)
                    """
                )
            orphan_removed = int(cur_del.rowcount or 0)

            wpt_after = int(conn.execute("SELECT COUNT(*) FROM wpt_links").fetchone()[0])
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                [
                    ("wpt_count", str(wpt_after)),
                    ("wpt_snapshot_sha", snap_sha),
                    ("wpt_snapshot_date", snap_date),
                    ("wpt_indexed_at", built_at),
                ],
            )

            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_rows:
                raise RuntimeError(f"FK violations in {ev_path}: {len(fk_rows)}")

        return wpt_before, wpt_after, orphan_removed, 0
    finally:
        conn.close()


class IndexWptFromSnapshotAutomaton(BaseAutomaton):
    NAME = "index_wpt_from_snapshot"
    DESCRIPTION = "Чистая переиндексация wpt_links в db_v2/store/evidence/*.db напрямую из WPT .tar.gz (0 regex)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--latest-json",
            default=os.path.join(_SCRIPT_DIR, "external", "wpt_snapshots", "latest.json"),
            help="Путь к fetchers/external/wpt_snapshots/latest.json",
        )
        self.parser.add_argument(
            "--store-dir",
            default=os.path.join(_ROOT_DIR, "db_v2", "store"),
            help="Папка db_v2/store (catalog.db, specs/*.db, evidence/*.db)",
        )

    def validate_inputs(self) -> None:
        self.latest_json_path = self.fail_fast_file(self.args.latest_json, "WPT latest.json")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.catalog_db = self.fail_fast_file(
            os.path.join(self.store_dir, "catalog.db"),
            "db_v2/store/catalog.db",
        )
        self.evidence_schema_path = self.fail_fast_file(
            os.path.join(_ROOT_DIR, "db_v2", "schemas", "spec_evidence.sql"),
            "DDL spec_evidence.sql",
        )
        latest = read_json(self.latest_json_path)
        tar_rel = str(latest.get("tar_file") or "")
        tar_abs = os.path.join(_ROOT_DIR, tar_rel) if tar_rel else ""
        self.tar_path = self.fail_fast_file(tar_abs, "WPT .tar.gz снапшот")
        self.snap_sha = str(latest.get("commit_sha") or "")
        self.snap_date = str(latest.get("date_stamp") or "")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        built_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

        url_rules, canon_bases = _build_spec_url_rules(self.catalog_db)
        spec_ids = sorted(canon_bases.keys())
        spec_anchors = _load_all_spec_anchors(self.store_dir, spec_ids)
        total_spec_anchors = sum(len(s) for s in spec_anchors.values())

        self.logger.to_both(
            f"[*] Снапшот: {_rel_posix(self.tar_path)} ({self.snap_date} @ {self.snap_sha[:10]}) | "
            f"Спек: {len(spec_ids)} | Якорей: {total_spec_anchors:,}"
        )

        scan = _scan_tar_wpt_links(self.tar_path, url_rules, spec_anchors, self.logger)
        per_spec_rows = scan["per_spec_rows"]

        spec_results: List[Dict[str, Any]] = []
        total_before = 0
        total_after = 0
        total_exact = 0
        total_section = 0
        total_unmatched = 0
        total_orphans_removed = 0
        total_fk_violations = 0

        with open(self.evidence_schema_path, "r", encoding="utf-8") as sf:
            evidence_schema_sql = sf.read()

        for sid in spec_ids:
            ev_path = os.path.join(self.store_dir, "evidence", f"{sid}.db")
            rows_list = sorted(per_spec_rows.get(sid, {}).values(), key=lambda x: (x[1], x[0]))
            if not os.path.isfile(ev_path) and not rows_list:
                continue
            w_before, w_after, orph_del, fk_v = _sync_spec_evidence_wpt(
                ev_path, sid, evidence_schema_sql, rows_list, self.snap_sha, self.snap_date, built_at
            )
            ex_cnt = scan["per_spec_exact"].get(sid, 0)
            sec_cnt = scan["per_spec_section"].get(sid, 0)
            unm_cnt = scan["per_spec_unmatched"].get(sid, 0)

            total_before += w_before
            total_after += w_after
            total_exact += ex_cnt
            total_section += sec_cnt
            total_unmatched += unm_cnt
            total_orphans_removed += orph_del
            total_fk_violations += fk_v

            spec_results.append({
                "spec_id": sid,
                "wpt_before": w_before,
                "wpt_after": w_after,
                "delta": w_after - w_before,
                "exact_count": ex_cnt,
                "section_count": sec_cnt,
                "unmatched_count": unm_cnt,
                "orphan_anchors_removed": orph_del,
            })

        elapsed = round(time.time() - t0, 2)
        self.logger.to_both(
            f"[+] Готово за {elapsed}s: wpt_links {total_before:,} -> {total_after:,} "
            f"(exact={total_exact:,}, section={total_section:,}, unmatched={total_unmatched:,}, "
            f"orphan_anchors_removed={total_orphans_removed:,}, fk_violations={total_fk_violations})"
        )

        md = self.create_markdown_report(f"WPT Snapshot Re-Index ({self.snap_date} @ {self.snap_sha[:10]})")
        md.kv([
            ("Снапшот", _rel_posix(self.tar_path)),
            ("Commit SHA", self.snap_sha),
            ("Файлов просканировано", f"{scan['files_scanned']:,} (HTML={scan['html_files']:,}, JS={scan['js_files']:,})"),
            ("wpt_links (было -> стало)", f"{total_before:,} -> {total_after:,} (delta {total_after - total_before:+,})"),
            ("Точные якоря (help_exact)", f"{total_exact:,}"),
            ("Секционные WHATWG (help_section)", f"{total_section:,}"),
            ("Непривязанные якоря (unmatched)", f"{total_unmatched:,}"),
            ("Удалено осиротевших anchors", f"{total_orphans_removed:,}"),
        ])
        md.h2("Diff по спецификациям")
        md.table(
            spec_results,
            [
                ("spec_id", "Spec", "left", "{}"),
                ("wpt_before", "Было", "right", "{:,}"),
                ("wpt_after", "Стало", "right", "{:,}"),
                ("delta", "Delta", "right", "{:+,}"),
                ("exact_count", "Exact", "right", "{:,}"),
                ("section_count", "Section", "right", "{:,}"),
                ("unmatched_count", "Unmatched", "right", "{:,}"),
            ],
        )
        md.save()

        return {
            "status": "ok",
            "tar_file": _rel_posix(self.tar_path),
            "snapshot_date": self.snap_date,
            "snapshot_commit_sha": self.snap_sha,
            "files_scanned_count": scan["files_scanned"],
            "html_files_count": scan["html_files"],
            "js_files_count": scan["js_files"],
            "raw_hrefs_seen_count": scan["raw_hrefs_seen"],
            "skipped_no_fragment_count": scan["skipped_no_fragment"],
            "skipped_unknown_spec_count": scan["skipped_unknown_spec"],
            "total_wpt_before": total_before,
            "total_wpt_after": total_after,
            "total_wpt_delta": total_after - total_before,
            "total_exact": total_exact,
            "total_section": total_section,
            "total_unmatched": total_unmatched,
            "total_orphan_anchors_removed": total_orphans_removed,
            "total_fk_violations": total_fk_violations,
            "spec_results_count": len(spec_results),
            "spec_results": spec_results,
            "unmatched_sample_count": len(scan["unmatched_sample"]),
            "unmatched_sample": scan["unmatched_sample"],
            "elapsed_seconds": elapsed,
        }


if __name__ == "__main__":
    IndexWptFromSnapshotAutomaton().run()
