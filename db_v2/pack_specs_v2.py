"""
pack_specs_v2.py (Fail-Fast Automaton)
Новый модульный упаковщик db_v2/store/: 1 спека = 1 Read-Only БД,
раздельные языковые пакеты langs/<lang>/<spec_id>.db + _glossary.db,
глобальный catalog.db и буфер реверса salt_inbox.db (без zip и без трогания старой db/).
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
for _cand in (
    _SCRIPT_DIR,
    os.path.join(_ROOT_DIR, "tools"),
    os.path.join(_ROOT_DIR, "compiler"),
):
    _cand_abs = os.path.abspath(_cand)
    if os.path.isdir(_cand_abs) and _cand_abs not in sys.path:
        sys.path.insert(0, _cand_abs)

from base_automaton import BaseAutomaton
from html_jargon_vocab import _canonicalize_jargon_key, _normalize_url_base
from html_slot_extractor import _verify_orig_markers


def _build_prev_ru_lookup(
    prev_slots: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Строит 3-уровневый content-aware индекс готовых переводов для безопасной миграции между снимками спецификаций."""
    by_id: Dict[str, Dict[str, Any]] = {}
    by_ch_orig: Dict[Tuple[str, str], Dict[str, Any]] = {}
    by_orig: Dict[str, Dict[str, Any]] = {}
    for p_sl in prev_slots:
        if not isinstance(p_sl, dict):
            continue
        ru_val = str(p_sl.get("ru") or "").strip()
        orig_val = str(p_sl.get("orig") or "")
        if not ru_val or not orig_val:
            continue
        sid = str(p_sl.get("id") or "")
        ch = str(p_sl.get("chapter") or "")
        if sid:
            by_id[sid] = p_sl
        if (ch, orig_val) not in by_ch_orig:
            by_ch_orig[(ch, orig_val)] = p_sl
        if orig_val not in by_orig:
            by_orig[orig_val] = p_sl
    return by_id, by_ch_orig, by_orig


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _orig_hash_16(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()[:16]

def _stable_term_id(canonical_key: str) -> int:
    digest = hashlib.sha256(canonical_key.encode("utf-8")).digest()[:8]
    val = int.from_bytes(digest, byteorder="big", signed=True)
    return val if val != 0 else 1


def _resolve_abs_path(rel_or_abs: str) -> str:
    if not rel_or_abs or rel_or_abs == "none":
        return ""
    if os.path.isabs(rel_or_abs):
        return rel_or_abs
    return os.path.abspath(os.path.join(_ROOT_DIR, rel_or_abs))


def _rel_posix(abs_path: str) -> str:
    return os.path.relpath(abs_path, _ROOT_DIR).replace("\\", "/")


def _chapter_sort_key(ch: str) -> Tuple[int, List[int], str]:
    if ch == "0000_preamble":
        return (0, [0], ch)
    end_i = 0
    n = len(ch)
    while end_i < n and (ch[end_i].isdigit() or ch[end_i] == "."):
        end_i += 1
    head = ch[:end_i].rstrip(".")
    if head:
        segs = head.split(".")
        if all(p.isdigit() for p in segs):
            return (1, [int(p) for p in segs], ch)
    return (2, [], ch)


def _find_latest_glossary_ru(compiler_dir: str) -> str:
    best_ver = -1
    best_path = ""
    prefix = "html_jargon_glossary_ru_"
    suffix = ".json"
    if os.path.isdir(compiler_dir):
        for name in os.listdir(compiler_dir):
            if name.startswith(prefix) and name.endswith(suffix):
                mid = name[len(prefix):-len(suffix)]
                if mid.isdigit():
                    ver = int(mid)
                    if ver > best_ver:
                        best_ver = ver
                        best_path = os.path.join(compiler_dir, name)
    return best_path


def _discover_latest_slots_ru(ru_dir: str) -> Dict[str, Tuple[int, str]]:
    found: Dict[str, Tuple[int, str]] = {}
    if not os.path.isdir(ru_dir):
        return found
    marker = "_slots_ru_"
    suffix = ".json"
    for name in os.listdir(ru_dir):
        if not name.endswith(suffix):
            continue
        stem = name[:-len(suffix)]
        idx = stem.rfind(marker)
        if idx <= 0:
            continue
        ver_str = stem[idx + len(marker):]
        if not ver_str.isdigit():
            continue
        spec_id = stem[:idx]
        ver = int(ver_str)
        prev = found.get(spec_id)
        if prev is None or ver > prev[0]:
            found[spec_id] = (ver, os.path.join(ru_dir, name))
    return found


def _load_browser_specs_meta(browser_specs_path: str) -> Dict[str, Dict[str, str]]:
    meta_by_short: Dict[str, Dict[str, str]] = {}
    if not browser_specs_path or not os.path.isfile(browser_specs_path):
        return meta_by_short
    with open(browser_specs_path, "r", encoding="utf-8") as fh:
        entries = json.load(fh)
    for e in entries:
        sname = str(e.get("shortname") or "").strip().lower()
        if not sname:
            continue
        series = e.get("series") or {}
        meta_by_short[sname] = {
            "series_shortname": str(series.get("shortname") or sname),
            "series_composition": str(e.get("seriesComposition") or "full"),
            "series_previous": str(e.get("seriesPrevious") or ""),
            "series_next": str(e.get("seriesNext") or ""),
            "standing": str(e.get("standing") or "good"),
        }
    return meta_by_short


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

_CATALOG_SPEC_COLS = (
    "spec_id, shortname, title, organization, compiler, date_stamp, "
    "base_url, source_url, series_shortname, series_composition, "
    "series_previous, series_next, standing, storage_tier, "
    "source_sha256, html_sha256, source_bytes, html_bytes, "
    "chapters_count, slots_total, slots_translatable, "
    "core_db_relpath, evidence_db_relpath"
)
_CATALOG_CH_COLS = (
    "spec_id, chapter, chapter_ord, section_number, semantic_id, "
    "title, level, slots_total, slots_translatable"
)


def _load_existing_lang_spec(
    lang_db_path: str,
) -> Tuple[Dict[bytes, Tuple[Any, ...]], List[Tuple[Any, ...]]]:
    """Читает существующие slot_translations и curated_notes из langs/<lang>/<spec_id>.db."""
    if not os.path.isfile(lang_db_path):
        return {}, []
    conn = sqlite3.connect(f"file:{lang_db_path}?mode=ro", uri=True)
    try:
        tr_map: Dict[bytes, Tuple[Any, ...]] = {}
        rows = conn.execute(
            "SELECT orig_hash, last_slot_id, text, quality_tier, model, source, author_id, version, updated_at "
            "FROM slot_translations"
        ).fetchall()
        for r in rows:
            if r[0]:
                tr_map[bytes(r[0])] = (bytes(r[0]), *r[1:])
        notes = conn.execute(
            "SELECT semantic_id, orig_hash, anchor_url, note_kind, body_md, author_id, upvotes, promoted_at "
            "FROM curated_notes"
        ).fetchall()
        return tr_map, [tuple(n) for n in notes]
    finally:
        conn.close()


def _load_existing_lang_glossary(lang_gloss_path: str) -> Dict[int, Tuple[Any, ...]]:
    """Читает существующие glossary_translations из langs/<lang>/_glossary.db."""
    if not os.path.isfile(lang_gloss_path):
        return {}
    conn = sqlite3.connect(f"file:{lang_gloss_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT term_id, text, quality_tier, model, author_id, updated_at FROM glossary_translations"
        ).fetchall()
        return {int(r[0]): tuple(r) for r in rows if r[0] is not None}
    finally:
        conn.close()


def _load_existing_catalog_state(
    catalog_path: str,
) -> Tuple[Dict[str, Tuple[Any, ...]], Dict[str, List[Tuple[Any, ...]]], List[Tuple[Any, ...]]]:
    """Читает существующие specs, chapters и spec_revisions из catalog.db для инкрементального режима."""
    if not os.path.isfile(catalog_path):
        return {}, {}, []
    conn = sqlite3.connect(f"file:{catalog_path}?mode=ro", uri=True)
    try:
        specs_map: Dict[str, Tuple[Any, ...]] = {}
        for r in conn.execute(f"SELECT {_CATALOG_SPEC_COLS} FROM specs").fetchall():
            specs_map[str(r[0])] = tuple(r)
        ch_map: Dict[str, List[Tuple[Any, ...]]] = {}
        for r in conn.execute(f"SELECT {_CATALOG_CH_COLS} FROM chapters").fetchall():
            ch_map.setdefault(str(r[0]), []).append(tuple(r))
        revs = [
            tuple(r)
            for r in conn.execute(
                "SELECT spec_id, date_stamp, html_sha256, source_sha256, html_bytes, slots_total, built_at "
                "FROM spec_revisions"
            ).fetchall()
        ]
        return specs_map, ch_map, revs
    finally:
        conn.close()


def _copy_catalog_spec_rows(
    cat_conn: sqlite3.Connection,
    spec_row: Tuple[Any, ...],
    ch_rows: List[Tuple[Any, ...]],
) -> None:
    """Переносит существующие строки specs и chapters для неизменённой спеки в новый catalog.db."""
    ph_s = ",".join("?" for _ in _CATALOG_SPEC_COLS.split(","))
    cat_conn.execute(f"INSERT OR REPLACE INTO specs ({_CATALOG_SPEC_COLS}) VALUES ({ph_s})", spec_row)
    if ch_rows:
        ph_c = ",".join("?" for _ in _CATALOG_CH_COLS.split(","))
        cat_conn.executemany(f"INSERT OR REPLACE INTO chapters ({_CATALOG_CH_COLS}) VALUES ({ph_c})", ch_rows)


def _resolve_slot_translation(
    spec_id: str,
    slot_id: str,
    chapter: str,
    orig: str,
    tokens: List[Dict[str, Any]],
    by_id: Dict[str, Dict[str, Any]],
    by_ch_orig: Dict[Tuple[str, str], Dict[str, Any]],
    by_orig: Dict[str, Dict[str, Any]],
    ru_breakdown: Dict[str, int],
    rejected_warnings: List[Dict[str, Any]],
) -> Tuple[Optional[str], str, str, str]:
    cand: Optional[Dict[str, Any]] = None
    match_kind = ""
    p_exact = by_id.get(slot_id)
    if p_exact is not None and str(p_exact.get("orig") or "") == orig:
        cand = p_exact
        match_kind = "exact_id"
    elif (chapter, orig) in by_ch_orig:
        cand = by_ch_orig[(chapter, orig)]
        match_kind = "chapter_orig"
    elif orig in by_orig:
        cand = by_orig[orig]
        match_kind = "global_orig"

    if cand is None:
        return None, "", "", ""

    cand_text = str(cand.get("ru") or "").strip()
    if not cand_text:
        return None, "", "", ""

    ok_m, m_err = _verify_orig_markers(cand_text, tokens)
    if not ok_m:
        ru_breakdown["rejected_marker_mismatch"] += 1
        rejected_warnings.append(
            {
                "spec_id": spec_id,
                "slot_id": slot_id,
                "chapter": chapter,
                "reason": f"{match_kind}: {m_err}",
            }
        )
        return None, "", "", ""

    tr_model = str(cand.get("translation_model") or "")
    tr_updated = str(cand.get("translation_updated_at") or "")
    tr_source = "auto_passthrough" if tr_model == "auto_passthrough" else match_kind
    ru_breakdown[match_kind] += 1
    return cand_text, tr_model, tr_source, tr_updated


def _build_chapter_rows(
    base_url: str,
    all_chapter_keys: set,
    oracle_chapters: Dict[str, Dict[str, Any]],
    slots_chapters: Dict[str, Dict[str, Any]],
    ch_stats: Dict[str, List[int]],
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[Any, ...]], Dict[str, int]]:
    sorted_chapters = sorted(all_chapter_keys, key=_chapter_sort_key)
    core_rows: List[Tuple[Any, ...]] = []
    catalog_rows: List[Tuple[Any, ...]] = []
    anchor_map: Dict[str, int] = {}

    for ch_ord, ch_key in enumerate(sorted_chapters):
        ora = oracle_chapters.get(ch_key) or {}
        sl_ch = slots_chapters.get(ch_key) or {}
        sem_id = str(ora.get("semantic_id") or sl_ch.get("semantic_id") or "")
        if ch_key == "0000_preamble" and not sem_id:
            sem_id = "0000_preamble"
        anchor_url = (
            f"{base_url}#{sem_id.lower()}"
            if (sem_id and sem_id != "0000_preamble")
            else ""
        )
        if anchor_url and anchor_url not in anchor_map:
            anchor_map[anchor_url] = len(anchor_map) + 1

        title = str(
            ora.get("title")
            or sl_ch.get("title")
            or ("Preamble" if ch_key == "0000_preamble" else "")
        )
        c_tot, c_tr = ch_stats[ch_key]
        core_rows.append(
            (
                ch_key,
                ch_ord,
                str(ora.get("section_number") or ""),
                sem_id,
                anchor_url,
                title,
                int(ora.get("level") or 0),
                int(ora.get("html_line_start") or sl_ch.get("line_start") or 0),
                int(ora.get("html_line_end") or sl_ch.get("line_end") or 0),
                int(ora.get("html_byte_start") or 0),
                int(ora.get("html_byte_end") or 0),
                int(ora.get("bs_line_start") or 0),
                int(ora.get("bs_line_end") or 0),
                int(ora.get("src_byte_start") or 0),
                int(ora.get("src_byte_end") or 0),
                str(
                    ora.get("match_method")
                    or ("preamble" if ch_key == "0000_preamble" else "")
                ),
                1 if ora.get("oracle_found") else 0,
                int(ora.get("lines_count") or 0),
                int(ora.get("char_count") or 0),
                c_tot,
                c_tr,
            )
        )
        catalog_rows.append(
            (
                ch_key,
                ch_ord,
                str(ora.get("section_number") or ""),
                sem_id,
                title,
                int(ora.get("level") or 0),
                c_tot,
                c_tr,
            )
        )
    return core_rows, catalog_rows, anchor_map

def _build_units_and_slot_anchors(
    base_url: str,
    slots_list: List[Dict[str, Any]],
    units_raw: List[Dict[str, Any]],
    valid_chapters: Set[str],
    anchor_map: Dict[str, int],
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[int, str, str, str]], List[Tuple[int, str, str]]]:
    """Собирает строки таблиц units, slot_anchors и дополнительные chapter_anchors, интернируя anchor_id в anchor_map."""
    base_clean = base_url.rstrip("/")
    next_aid = max(anchor_map.values(), default=0) + 1

    def _intern(frag: str) -> int:
        nonlocal next_aid
        f = frag.strip().lstrip("#")
        if not f:
            return 0
        aurl = f"{base_clean}#{f}"
        aid = anchor_map.get(aurl)
        if aid is None:
            aid = next_aid
            next_aid += 1
            anchor_map[aurl] = aid
        return aid

    unit_rows: List[Tuple[Any, ...]] = []
    for u in units_raw:
        ch = str(u.get("chapter") or "0000_preamble")
        if ch not in valid_chapters:
            continue
        aid = _intern(str(u.get("anchor_frag") or ""))
        unit_rows.append((
            str(u["unit_id"]),
            str(u.get("parent_unit_id") or ""),
            int(u.get("depth") or 1),
            ch,
            str(u.get("entity_type") or ""),
            str(u.get("raw_class") or ""),
            aid,
            int(u.get("slot_ord_start") or 0),
            int(u.get("slot_ord_end") or 0),
            int(u.get("slots_count") or 0),
        ))

    slot_anchor_rows: List[Tuple[int, str, str, str]] = []
    extra_ch_anchors: List[Tuple[int, str, str]] = []
    for u in units_raw:
        extra_frags = u.get("extra_anchor_frags") or []
        if not extra_frags:
            continue
        ch = str(u.get("chapter") or "0000_preamble")
        if ch not in valid_chapters:
            continue
        s_ord = int(u.get("slot_ord_start") or 0)
        slot_id = str(slots_list[s_ord - 1].get("id") or f"s_{s_ord:06d}") if 1 <= s_ord <= len(slots_list) else ""
        uid = str(u["unit_id"])
        for ef in extra_frags:
            aid = _intern(str(ef or ""))
            if aid and slot_id:
                slot_anchor_rows.append((aid, slot_id, uid, "unit_heading"))
                extra_ch_anchors.append((aid, ch, "unit_heading"))
    for ord_idx, sl in enumerate(slots_list):
        anc_list = sl.get("anchors")
        if not anc_list:
            continue
        slot_id = str(sl.get("id") or f"s_{ord_idx + 1:06d}")
        chapter = str(sl.get("chapter") or "0000_preamble")
        unit_id = str(sl.get("unit_id") or "")
        for anc in anc_list:
            aid = _intern(str(anc.get("frag") or ""))
            if not aid:
                continue
            okind = str(anc.get("owner_kind") or "")
            slot_anchor_rows.append((aid, slot_id, unit_id, okind))
            if chapter in valid_chapters:
                extra_ch_anchors.append((aid, chapter, okind or "slot_id"))

    return unit_rows, slot_anchor_rows, extra_ch_anchors


def _render_report_md(
    built_at: str,
    lang: str,
    store_dir: str,
    catalog_bytes: int,
    glossary_en_bytes: int,
    glossary_lang_bytes: int,
    salt_inbox_bytes: int,
    total_v2_bytes: int,
    legacy_db_bytes: int,
    glossary_stats: Dict[str, Any],
    specs_summary: List[Dict[str, Any]],
) -> str:
    to_mb = lambda b: b / (1024 * 1024)
    total_html = sum(s["html_bytes"] for s in specs_summary)
    total_core = sum(s["core_db_bytes"] for s in specs_summary)
    total_lang = sum(s["lang_db_bytes"] for s in specs_summary)
    ratio_v2 = (total_v2_bytes / total_html) if total_html else 0.0

    lines: List[str] = [
        "# Отчёт упаковки db_v2 (1 спека = 1 БД + раздельные языки)",
        "",
        f"- **Сборка:** `{built_at}` | **Язык:** `{lang}` | **Хранилище:** `{store_dir}`",
        f"- **Глоссарий:** `{glossary_stats['total']:,}` терминов "
        f"(переведено `{glossary_stats['translated']:,}/{glossary_stats['translatable']:,}` = `{glossary_stats['coverage_pct']:.2f}%`)",
        "",
        "## 1. Сводка веса хранилища (без zip)",
        "",
        "| Компонент | Размер (MB) | Размер (bytes) |",
        "|---|---:|---:|",
        f"| Исходный HTML корпуса ({len(specs_summary)} спек) | {to_mb(total_html):.2f} | {total_html:,} |",
        f"| `catalog.db` (реестр спек + оглавление глав) | {to_mb(catalog_bytes):.2f} | {catalog_bytes:,} |",
        f"| `glossary_en.db` (EN-жаргонник корпуса) | {to_mb(glossary_en_bytes):.2f} | {glossary_en_bytes:,} |",
        f"| `specs/*.db` ({len(specs_summary)} файлов EN-ядра) | {to_mb(total_core):.2f} | {total_core:,} |",
        f"| `langs/{lang}/*.db` (переводы слотов) | {to_mb(total_lang):.2f} | {total_lang:,} |",
        f"| `langs/{lang}/_glossary.db` (переводы глоссария) | {to_mb(glossary_lang_bytes):.2f} | {glossary_lang_bytes:,} |",
        f"| `salt_inbox.db` (буфер реверса «соли») | {to_mb(salt_inbox_bytes):.2f} | {salt_inbox_bytes:,} |",
        f"| **ИТОГО `db_v2/store/` (EN + {lang})** | **{to_mb(total_v2_bytes):.2f}** | **{total_v2_bytes:,}** |",
    ]
    if legacy_db_bytes > 0:
        saving_pct = (1.0 - total_v2_bytes / legacy_db_bytes) * 100.0
        lines.append(
            f"| Старая монолитная `db/specs.db` (для сравнения, включает WPT/MDN/impl) | "
            f"{to_mb(legacy_db_bytes):.2f} | {legacy_db_bytes:,} |"
        )
        lines.append(
            f"| **Коэффициент `db_v2 / HTML`:** `x{ratio_v2:.2f}` | **Дельта vs монолит:** `{saving_pct:+.1f}%` | — |"
        )
    else:
        lines.append(f"| **Коэффициент `db_v2 / HTML`:** `x{ratio_v2:.2f}` | — | — |")

    lines.extend(
        [
            "",
            "## 2. Поспековая раскладка (`db_v2/store/specs/` и `langs/`)",
            "",
            "| Спека | Глав | Слотов | Перев. | HTML (KB) | Core DB (KB) | Lang DB (KB) | Core/HTML |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for sp in specs_summary:
        h_kb = sp["html_bytes"] / 1024.0
        c_kb = sp["core_db_bytes"] / 1024.0
        l_kb = sp["lang_db_bytes"] / 1024.0
        ratio = (sp["core_db_bytes"] / sp["html_bytes"]) if sp["html_bytes"] else 0.0
        lines.append(
            f"| `{sp['spec_id']}` | {sp['chapters_count']} | {sp['slots_total']:,} | "
            f"{sp['slots_translated']:,} ({sp['coverage_pct']:.1f}%) | "
            f"{h_kb:.1f} | {c_kb:.1f} | {l_kb:.1f} | x{ratio:.2f} |"
        )
    return "\n".join(lines) + "\n"


class PackSpecsV2Automaton(BaseAutomaton):
    NAME = "pack_specs_v2"
    DESCRIPTION = (
        "Модульный упаковщик db_v2/store/: 1 спека = 1 Read-Only БД, "
        "раздельные языковые пакеты langs/<lang>/<spec_id>.db и catalog.db"
    )
    VERSION = "2.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "-m",
            "--manifest",
            default=os.path.join(_ROOT_DIR, "fetchers", "downloads", "master_downloads.json"),
            help="Путь к fetchers/downloads/master_downloads.json",
        )
        self.parser.add_argument(
            "--browser-specs",
            default=os.path.join(_ROOT_DIR, "fetchers", "browser_specs.json"),
            help="Опциональный путь к fetchers/browser_specs.json (метаданные серий/дельт)",
        )
        self.parser.add_argument(
            "--slots-dir",
            default=os.path.join(_ROOT_DIR, "compiler", "html_slots"),
            help="Папка с актуальными <spec_id>_slots.json",
        )
        self.parser.add_argument(
            "--lang",
            default="ru",
            help="Код языка для упаковки языковых пакетов (default: ru)",
        )
        self.parser.add_argument(
            "--lang-dir",
            default=os.path.join(_ROOT_DIR, "compiler", "html_slots_ru"),
            help="Папка с переведёнными <spec_id>_slots_ru_XX.json",
        )
        self.parser.add_argument(
            "--glossary",
            default="",
            help="Путь к html_jargon_glossary_ru_XX.json (автопоиск последней версии в compiler/)",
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
            help="Опциональный фильтр spec_id через запятую (по умолчанию все из манифеста)",
        )
        self.parser.add_argument(
            "--incremental",
            action="store_true",
            help="Инкрементальный режим: пропускать неизменённые по html_sha256 specs/*.db и сохранять нетронутые спеки в catalog.db",
        )
        self.parser.add_argument(
            "--skip-glossary",
            action="store_true",
            help="Не пересобирать glossary_en.db и langs/<lang>/_glossary.db — читать key_to_term_id из живой БД (read-only)",
        )
        self.parser.add_argument(
            "--legacy-db",
            default=os.path.join(_ROOT_DIR, "db", "specs.db"),
            help="Путь к старой db/specs.db (только read-only сравнение размера, не изменяется)",
        )

    def validate_inputs(self) -> None:
        self.manifest_path = self.fail_fast_file(self.args.manifest, "Манифест master_downloads.json")
        self.slots_dir = self.fail_fast_dir(self.args.slots_dir, "Папка слотов")
        self.schemas_dir = self.fail_fast_dir(os.path.join(_SCRIPT_DIR, "schemas"), "Папка DDL-схем db_v2/schemas")
        for sname in (
            "catalog.sql",
            "glossary_en.sql",
            "spec_core.sql",
            "lang_spec.sql",
            "lang_glossary.sql",
            "salt_inbox.sql",
        ):
            self.fail_fast_file(os.path.join(self.schemas_dir, sname), f"DDL-схема {sname}")

        en_gloss_default = os.path.join(_ROOT_DIR, "compiler", "html_jargon_glossary.json")
        glossary_cand = self.args.glossary or (
            en_gloss_default if os.path.isfile(en_gloss_default) else _find_latest_glossary_ru(os.path.join(_ROOT_DIR, "compiler"))
        )
        self.glossary_path = self.fail_fast_file(glossary_cand, "Эталонный глоссарий")
        self.store_dir = os.path.abspath(self.args.store_dir)
        self.md_report_path = self.register_custom_artifact("md_report", ".md")

    def _read_schema(self, name: str) -> str:
        with open(os.path.join(self.schemas_dir, name), "r", encoding="utf-8") as fh:
            return fh.read()

    def _pack_glossary(
        self,
        lang: str,
        built_at: str,
    ) -> Tuple[Dict[str, Any], Dict[str, int], int, int]:
        en_gloss_path = os.path.join(self.store_dir, "glossary_en.db")
        lang_gloss_path = os.path.join(self.store_dir, "langs", lang, "_glossary.db")
        if getattr(self.args, "skip_glossary", False) and os.path.isfile(en_gloss_path) and os.path.isfile(lang_gloss_path):
            en_ro = sqlite3.connect(f"file:{en_gloss_path}?mode=ro", uri=True)
            lg_ro = sqlite3.connect(f"file:{lang_gloss_path}?mode=ro", uri=True)
            try:
                rows_en = en_ro.execute("SELECT canonical_key, term_id, translatable FROM glossary_en").fetchall()
                key_to_term_id = {str(r[0]): int(r[1]) for r in rows_en}
                translatable_cnt = sum(1 for r in rows_en if int(r[2] or 0) == 1)
                frozen_cnt = len(rows_en) - translatable_cnt
                translated_cnt = int(lg_ro.execute("SELECT COUNT(*) FROM glossary_translations").fetchone()[0])
            finally:
                en_ro.close()
                lg_ro.close()
            en_bytes = int(os.path.getsize(en_gloss_path))
            lg_bytes = int(os.path.getsize(lang_gloss_path))
            self.logger.to_both(
                f"[*] --skip-glossary: сохранён живой словарь ({len(rows_en)} EN, {translated_cnt} {lang.upper()})"
            )
            cov_pct = round((translated_cnt / translatable_cnt * 100.0), 2) if translatable_cnt else 0.0
            stats = {
                "glossary_file": _rel_posix(en_gloss_path),
                "total": len(rows_en),
                "translatable": translatable_cnt,
                "translated": translated_cnt,
                "frozen": frozen_cnt,
                "coverage_pct": cov_pct,
            }
            return stats, key_to_term_id, en_bytes, lg_bytes

        with open(self.glossary_path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        entries: Dict[str, Dict[str, Any]] = doc.get("entries") or {}
        if not entries:
            self._abort(f"Пустой словарь entries в глоссарии: {self.glossary_path}")

        en_conn, en_tmp = _open_tmp_sqlite(en_gloss_path, self._read_schema("glossary_en.sql"))
        lg_conn, lg_tmp = _open_tmp_sqlite(lang_gloss_path, self._read_schema("lang_glossary.sql"))

        en_rows: List[Tuple[Any, ...]] = []
        tr_rows: List[Tuple[Any, ...]] = []
        key_to_term_id: Dict[str, int] = {}
        translatable_cnt = 0
        translated_cnt = 0
        frozen_cnt = 0

        used_term_ids: Dict[int, str] = {}
        for canon_key, entry in entries.items():
            term_id = _stable_term_id(canon_key)
            prev_key = used_term_ids.get(term_id)
            if prev_key is not None and prev_key != canon_key:
                self._abort(f"term_id hash collision: {prev_key} vs {canon_key}")
            used_term_ids[term_id] = canon_key
            key_to_term_id[canon_key] = term_id
            is_trans = bool(entry.get("translatable", False))
            ct = entry.get("canonical_translation") or {}
            tr_val = str(ct.get(lang) or ct.get("ru") or "").strip() if isinstance(ct, dict) else ""
            model_val = str(ct.get("model") or "").strip() if isinstance(ct, dict) else ""
            upd_val = str(ct.get("updated_at") or "").strip() if isinstance(ct, dict) else ""

            if is_trans:
                translatable_cnt += 1
                if tr_val:
                    translated_cnt += 1
            else:
                frozen_cnt += 1

            en_rows.append(
                (
                    term_id,
                    canon_key,
                    str(entry.get("canonical_term") or ""),
                    str(entry.get("canonical_template") or ""),
                    str(entry.get("term_class") or ""),
                    1 if is_trans else 0,
                    0 if is_trans else 1,
                    1 if entry.get("has_dfn", False) else 0,
                    str(entry.get("defining_spec") or ""),
                    str(entry.get("dfn_type") or ""),
                    str(entry.get("dfn_for") or ""),
                    str(entry.get("dfn_lt") or ""),
                    str(entry.get("dfn_slot_id") or ""),
                    str(entry.get("dfn_chapter") or ""),
                    str(entry.get("definition_context") or ""),
                    _compact_json(entry.get("specs_referencing") or []),
                    1 if entry.get("is_cross_spec", False) else 0,
                    int(entry.get("usages_count") or 0),
                    int(entry.get("pre_block_usages_count") or 0),
                    int(entry.get("total_usages") or 0),
                )
            )
            if tr_val:
                tr_rows.append((term_id, tr_val, 0, model_val, "system", upd_val or built_at))

        en_conn.executemany(
            """
            INSERT INTO glossary_en (
                term_id, canonical_key, canonical_term, canonical_template, term_class,
                translatable, frozen, has_dfn, defining_spec, dfn_type, dfn_for, dfn_lt,
                dfn_slot_id, dfn_chapter, definition_context, specs_referencing_json,
                is_cross_spec, usages_count, pre_block_usages_count, total_usages
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            en_rows,
        )
        en_conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", "2.1.0"),
                ("built_at", built_at),
                ("terms_total", str(len(en_rows))),
            ],
        )
        en_conn.execute("INSERT INTO glossary_en_fts_word(glossary_en_fts_word) VALUES('rebuild')")
        en_conn.execute("INSERT INTO glossary_en_fts_tri(glossary_en_fts_tri) VALUES('rebuild')")
        ok_en, fk_en, en_bytes = _finalize_atomic_sqlite(en_conn, en_tmp, en_gloss_path)
        if not ok_en:
            self._abort(f"Integrity/FK check failed for {en_gloss_path} (fk={fk_en})")

        existing_gl = _load_existing_lang_glossary(lang_gloss_path)
        merged_gl: Dict[int, Tuple[Any, ...]] = dict(existing_gl)
        for row in tr_rows:
            tid = int(row[0])
            prev = merged_gl.get(tid)
            if prev is None or int(row[2]) >= int(prev[2]):
                merged_gl[tid] = row
        final_gl_rows = list(merged_gl.values())

        lg_conn.executemany(
            """
            INSERT INTO glossary_translations (
                term_id, text, quality_tier, model, author_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            final_gl_rows,
        )
        lg_conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", "2.1.0"),
                ("lang", lang),
                ("built_at", built_at),
                ("terms_translated", str(len(final_gl_rows))),
            ],
        )
        ok, fk_v, lg_bytes = _finalize_atomic_sqlite(lg_conn, lg_tmp, lang_gloss_path)
        if not ok:
            self._abort(f"Integrity/FK check failed for {lang_gloss_path} (fk={fk_v})")

        cov_pct = round((translated_cnt / translatable_cnt * 100.0), 2) if translatable_cnt else 0.0
        stats = {
            "glossary_file": _rel_posix(self.glossary_path),
            "total": len(en_rows),
            "translatable": translatable_cnt,
            "translated": translated_cnt,
            "frozen": frozen_cnt,
            "coverage_pct": cov_pct,
        }
        return stats, key_to_term_id, en_bytes, lg_bytes

    def _pack_single_spec(
        self,
        cat_conn: sqlite3.Connection,
        spec_id: str,
        spec_info: Dict[str, Any],
        bs_meta: Dict[str, str],
        lang: str,
        latest_ru_map: Dict[str, Tuple[int, str]],
        key_to_term_id: Dict[str, int],
        ru_breakdown: Dict[str, int],
        rejected_warnings: List[Dict[str, Any]],
        built_at: str,
    ) -> Dict[str, Any]:
        slots_path = os.path.join(self.slots_dir, f"{spec_id}_slots.json")
        if not os.path.isfile(slots_path):
            self._abort(f"Отсутствует файл слотов для '{spec_id}': {slots_path}")

        with open(slots_path, "r", encoding="utf-8") as fh:
            slots_doc = json.load(fh)
        slots_list: List[Dict[str, Any]] = slots_doc.get("slots") or []
        slots_chapters: Dict[str, Dict[str, Any]] = slots_doc.get("chapters") or {}

        paths_info = spec_info.get("paths") or {}
        metrics_info = spec_info.get("metrics") or {}
        upstream_info = spec_info.get("upstream") or {}
        html_url = str(upstream_info.get("html_url") or "").strip()
        base_url = _normalize_url_base(html_url) if html_url else f"spec://{spec_id}"

        oracle_chapters: Dict[str, Dict[str, Any]] = {}
        oracle_idx_abs = _resolve_abs_path(str(paths_info.get("oracle_index") or ""))
        if oracle_idx_abs and os.path.isfile(oracle_idx_abs):
            with open(oracle_idx_abs, "r", encoding="utf-8") as fo:
                oracle_chapters = (json.load(fo)).get("chapters_by_number") or {}

        by_id: Dict[str, Dict[str, Any]] = {}
        by_ch_orig: Dict[Tuple[str, str], Dict[str, Any]] = {}
        by_orig: Dict[str, Dict[str, Any]] = {}
        if spec_id in latest_ru_map:
            _, ru_abs = latest_ru_map[spec_id]
            with open(ru_abs, "r", encoding="utf-8") as fr:
                by_id, by_ch_orig, by_orig = _build_prev_ru_lookup((json.load(fr)).get("slots") or [])
        has_ru_lookup = bool(by_id or by_ch_orig or by_orig)

        all_chapter_keys = set(oracle_chapters.keys()) | set(slots_chapters.keys())
        for sl in slots_list:
            all_chapter_keys.add(str(sl.get("chapter") or "0000_preamble"))

        ch_stats: Dict[str, List[int]] = {ch: [0, 0] for ch in all_chapter_keys}
        slot_rows: List[Tuple[Any, ...]] = []
        link_rows: List[Tuple[Any, ...]] = []
        tr_rows: List[Tuple[Any, ...]] = []
        spec_translatable = 0

        for ord_idx, sl in enumerate(slots_list):
            slot_id = str(sl.get("id") or f"s_{ord_idx + 1:06d}")
            chapter = str(sl.get("chapter") or "0000_preamble")
            orig = str(sl.get("orig") or "")
            tokens = sl.get("tokens") or []
            is_trans = bool(sl.get("translatable", True))
            ohash = _orig_hash_16(orig)

            ch_stats[chapter][0] += 1
            if is_trans:
                spec_translatable += 1
                ch_stats[chapter][1] += 1
                if has_ru_lookup:
                    tr_text, tr_model, tr_source, tr_upd = _resolve_slot_translation(
                        spec_id, slot_id, chapter, orig, tokens,
                        by_id, by_ch_orig, by_orig,
                        ru_breakdown, rejected_warnings,
                    )
                    if tr_text is not None:
                        tr_rows.append(
                            (ohash, slot_id, tr_text, 0, tr_model, tr_source, "system", 1, tr_upd or built_at)
                        )

            slot_rows.append(
                (
                    slot_id,
                    ord_idx,
                    chapter,
                    str(sl.get("role") or ""),
                    str(sl.get("unit_kind") or ""),
                    str(sl.get("unit_id") or ""),
                    int(sl.get("list_depth") or 0),
                    1 if is_trans else 0,
                    int(sl.get("line_start") or 0),
                    int(sl.get("line_end") or 0),
                    int(sl.get("byte_start") or 0),
                    int(sl.get("byte_end") or 0),
                    orig,
                    ohash,
                    int(sl.get("tokens_count") or len(tokens)),
                    _compact_json(tokens),
                )
            )

            for tok in tokens:
                if tok.get("kind") != "L":
                    continue
                raw_jk = str(tok.get("jargon_key") or "").strip()
                if not raw_jk:
                    continue
                canon_key, skip_reason = _canonicalize_jargon_key(raw_jk, spec_id, base_url)
                if not canon_key or skip_reason:
                    continue
                tok_tag = str(tok.get("tag") or "")
                link_rows.append(
                    (
                        slot_id,
                        int(tok.get("idx") or 0),
                        tok_tag,
                        1 if tok_tag == "dfn" else 0,
                        int(key_to_term_id.get(canon_key, 0)),
                    )
                )

        core_ch_rows, cat_ch_rows, anchor_map = _build_chapter_rows(
            base_url, all_chapter_keys, oracle_chapters, slots_chapters, ch_stats
        )
        valid_ch_set = {r[0] for r in core_ch_rows}
        unit_rows, slot_anchor_rows, extra_ch_anchors = _build_units_and_slot_anchors(
            base_url, slots_list, slots_doc.get("units") or [], valid_ch_set, anchor_map
        )

        # 1. Записываем specs/<spec_id>.db
        core_db_path = os.path.join(self.store_dir, "specs", f"{spec_id}.db")
        c_conn, c_tmp = _open_tmp_sqlite(core_db_path, self._read_schema("spec_core.sql"))
        c_conn.executemany(
            """
            INSERT INTO chapters (
                chapter, chapter_ord, section_number, semantic_id, anchor_url, title, level,
                html_line_start, html_line_end, html_byte_start, html_byte_end,
                bs_line_start, bs_line_end, src_byte_start, src_byte_end, match_method,
                oracle_found, oracle_lines, oracle_chars, slots_total, slots_translatable
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            core_ch_rows,
        )
        if anchor_map:
            c_conn.executemany(
                "INSERT INTO anchors (anchor_id, anchor_url) VALUES (?, ?)",
                [(aid, aurl) for aurl, aid in anchor_map.items()],
            )
            ch_anchor_rows = [
                (anchor_map[r[4]], r[0], "chapter_heading")
                for r in core_ch_rows
                if r[4] and r[4] in anchor_map
            ]
            c_conn.executemany(
                "INSERT OR IGNORE INTO chapter_anchors (anchor_id, chapter, kind) VALUES (?, ?, ?)",
                ch_anchor_rows + extra_ch_anchors,
            )
        c_conn.executemany(
            """
            INSERT INTO slots (
                slot_id, slot_ord, chapter, role, unit_kind, unit_id, list_depth,
                translatable, line_start, line_end, byte_start, byte_end,
                orig, orig_hash, tokens_count, tokens_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            slot_rows,
        )
        c_conn.executemany(
            """
            INSERT OR IGNORE INTO slot_links (slot_id, token_idx, tag, is_dfn, term_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            link_rows,
        )
        if unit_rows:
            c_conn.executemany(
                """
                INSERT OR IGNORE INTO units (
                    unit_id, parent_unit_id, depth, chapter, entity_type,
                    raw_class, anchor_id, slot_ord_start, slot_ord_end, slots_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                unit_rows,
            )
        if slot_anchor_rows:
            c_conn.executemany(
                """
                INSERT OR IGNORE INTO slot_anchors (anchor_id, slot_id, unit_id, owner_kind)
                VALUES (?, ?, ?, ?)
                """,
                slot_anchor_rows,
            )
        c_conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", "2.1.0"),
                ("spec_id", spec_id),
                ("date_stamp", str(spec_info.get("date_stamp") or "")),
                ("built_at", built_at),
                ("slots_total", str(len(slot_rows))),
                ("units_total", str(len(unit_rows))),
                ("slot_anchors_total", str(len(slot_anchor_rows))),
            ],
        )
        ok_c, fk_c, core_bytes = _finalize_atomic_sqlite(c_conn, c_tmp, core_db_path)
        if not ok_c:
            self._abort(f"Integrity/FK check failed for {core_db_path} (fk={fk_c})")

        # 2. Записываем langs/<lang>/<spec_id>.db с сохранением существующих переводов и curated_notes
        lang_db_path = os.path.join(self.store_dir, "langs", lang, f"{spec_id}.db")
        existing_tr, existing_notes = _load_existing_lang_spec(lang_db_path)
        merged_tr: Dict[bytes, Tuple[Any, ...]] = dict(existing_tr)
        for row in tr_rows:
            oh = bytes(row[0])
            prev = merged_tr.get(oh)
            if prev is None or int(row[3]) >= int(prev[3]):
                merged_tr[oh] = row
        final_tr_rows = list(merged_tr.values())

        l_conn, l_tmp = _open_tmp_sqlite(lang_db_path, self._read_schema("lang_spec.sql"))
        l_conn.executemany(
            """
            INSERT OR IGNORE INTO slot_translations (
                orig_hash, last_slot_id, text, quality_tier, model, source, author_id, version, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            final_tr_rows,
        )
        if existing_notes:
            l_conn.executemany(
                """
                INSERT INTO curated_notes (
                    semantic_id, orig_hash, anchor_url, note_kind, body_md, author_id, upvotes, promoted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                existing_notes,
            )
        l_conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", "2.0.0"),
                ("spec_id", spec_id),
                ("lang", lang),
                ("built_at", built_at),
                ("slots_translated", str(len(final_tr_rows))),
                ("curated_notes_count", str(len(existing_notes))),
            ],
        )
        ok_l, fk_l, lang_bytes = _finalize_atomic_sqlite(l_conn, l_tmp, lang_db_path)
        if not ok_l:
            self._abort(f"Integrity/FK check failed for {lang_db_path} (fk={fk_l})")

        # 3. Регистрируем в catalog.db
        shortname = str(spec_info.get("shortname") or spec_id)
        html_bytes = int(metrics_info.get("html_bytes") or 0)
        cat_conn.execute(
            """
            INSERT INTO specs (
                spec_id, shortname, title, organization, compiler, date_stamp,
                base_url, source_url, series_shortname, series_composition,
                series_previous, series_next, standing,
                source_sha256, html_sha256, source_bytes, html_bytes,
                chapters_count, slots_total, slots_translatable,
                core_db_relpath, evidence_db_relpath
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                spec_id,
                shortname,
                str(spec_info.get("title") or spec_id),
                str(spec_info.get("organization") or ""),
                str(spec_info.get("compiler") or ""),
                str(spec_info.get("date_stamp") or ""),
                base_url,
                str(upstream_info.get("source_url") or ""),
                bs_meta.get("series_shortname", shortname),
                bs_meta.get("series_composition", "full"),
                bs_meta.get("series_previous", ""),
                bs_meta.get("series_next", ""),
                bs_meta.get("standing", "good"),
                str(metrics_info.get("source_sha256") or ""),
                str(metrics_info.get("html_sha256") or ""),
                int(metrics_info.get("source_bytes") or 0),
                html_bytes,
                len(core_ch_rows),
                len(slot_rows),
                spec_translatable,
                f"specs/{spec_id}.db",
                f"evidence/{spec_id}.db",
            ),
        )
        cat_conn.execute(
            """
            INSERT OR IGNORE INTO spec_revisions (
                spec_id, date_stamp, html_sha256, source_sha256, html_bytes, slots_total, built_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                spec_id,
                str(spec_info.get("date_stamp") or ""),
                str(metrics_info.get("html_sha256") or ""),
                str(metrics_info.get("source_sha256") or ""),
                html_bytes,
                len(slot_rows),
                built_at,
            ),
        )
        cat_conn.executemany(
            """
            INSERT INTO chapters (
                spec_id, chapter, chapter_ord, section_number, semantic_id,
                title, level, slots_total, slots_translatable
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(spec_id, *r) for r in cat_ch_rows],
        )

        cov_pct = round((len(final_tr_rows) / spec_translatable * 100.0), 2) if spec_translatable else 0.0
        return {
            "spec_id": spec_id,
            "shortname": shortname,
            "chapters_count": len(core_ch_rows),
            "slots_total": len(slot_rows),
            "slots_translatable": spec_translatable,
            "slots_translated": len(final_tr_rows),
            "coverage_pct": cov_pct,
            "slot_links_count": len(link_rows),
            "html_bytes": html_bytes,
            "core_db_bytes": core_bytes,
            "lang_db_bytes": lang_bytes,
        }

    def _ensure_salt_inbox(self, built_at: str) -> int:
        inbox_path = os.path.join(self.store_dir, "salt_inbox.db")
        if os.path.isfile(inbox_path):
            chk = sqlite3.connect(f"file:{inbox_path}?mode=ro", uri=True)
            try:
                ver_row = chk.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
                cnt_row = chk.execute("SELECT COUNT(*) FROM salt_proposals").fetchone()
                ver = str(ver_row[0]) if ver_row else ""
                cnt = int(cnt_row[0]) if cnt_row else 0
            finally:
                chk.close()
            if ver == "2.1.0" or cnt > 0:
                return int(os.path.getsize(inbox_path))
        s_conn, s_tmp = _open_tmp_sqlite(inbox_path, self._read_schema("salt_inbox.sql"))
        s_conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            [("schema_version", "2.1.0"), ("created_at", built_at)],
        )
        ok, fk_v, s_bytes = _finalize_atomic_sqlite(s_conn, s_tmp, inbox_path)
        if not ok:
            self._abort(f"Integrity/FK check failed for {inbox_path} (fk={fk_v})")
        return s_bytes

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        built_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        lang = str(self.args.lang).strip().lower()

        with open(self.manifest_path, "r", encoding="utf-8") as fm:
            manifest = json.load(fm)
        all_specs: Dict[str, Dict[str, Any]] = manifest.get("specs") or {}
        if not all_specs:
            self._abort(f"В манифесте нет секции specs: {self.manifest_path}")

        spec_filter = (
            {s.strip() for s in self.args.specs.split(",") if s.strip()}
            if self.args.specs
            else set()
        )
        target_ids = [sid for sid in all_specs.keys() if (not spec_filter or sid in spec_filter)]
        if not target_ids:
            self._abort(f"По фильтру --specs='{self.args.specs}' не найдено ни одной спеки.")

        bs_meta_map = _load_browser_specs_meta(self.args.browser_specs)
        latest_ru_map = _discover_latest_slots_ru(self.args.lang_dir)
        self.logger.to_both(
            f"[*] Упаковка db_v2 -> {_rel_posix(self.store_dir)} | "
            f"спек: {len(target_ids)} | язык: {lang} | оверлеев: {len(latest_ru_map)}"
        )

        catalog_path = os.path.join(self.store_dir, "catalog.db")
        existing_specs, existing_chapters, existing_revisions = _load_existing_catalog_state(catalog_path)
        incremental = bool(getattr(self.args, "incremental", False))

        cat_conn, cat_tmp = _open_tmp_sqlite(catalog_path, self._read_schema("catalog.sql"))

        glossary_stats, key_to_term_id, glossary_en_bytes, lang_gloss_bytes = self._pack_glossary(lang, built_at)
        ru_breakdown: Dict[str, int] = {
            "exact_id": 0,
            "chapter_orig": 0,
            "global_orig": 0,
            "rejected_marker_mismatch": 0,
        }
        rejected_warnings: List[Dict[str, Any]] = []
        specs_summary: List[Dict[str, Any]] = []
        skipped_unchanged = 0

        if incremental:
            target_set = set(target_ids)
            for ex_sid, ex_row in existing_specs.items():
                if ex_sid not in target_set:
                    _copy_catalog_spec_rows(cat_conn, ex_row, existing_chapters.get(ex_sid) or [])

        for sid in target_ids:
            s_info = all_specs[sid]
            new_html_sha = str((s_info.get("metrics") or {}).get("html_sha256") or "")
            core_db_path = os.path.join(self.store_dir, "specs", f"{sid}.db")
            lang_db_path = os.path.join(self.store_dir, "langs", lang, f"{sid}.db")
            ex_row = existing_specs.get(sid)
            if (
                incremental
                and not self.args.force_mismatch
                and ex_row is not None
                and new_html_sha
                and str(ex_row[15]) == new_html_sha
                and os.path.isfile(core_db_path)
            ):
                _copy_catalog_spec_rows(cat_conn, ex_row, existing_chapters.get(sid) or [])
                skipped_unchanged += 1
                core_b = int(os.path.getsize(core_db_path))
                lang_b = int(os.path.getsize(lang_db_path)) if os.path.isfile(lang_db_path) else 0
                ex_tr, _ = _load_existing_lang_spec(lang_db_path)
                st_tr = int(ex_row[20] or 0)
                specs_summary.append({
                    "spec_id": sid,
                    "shortname": str(ex_row[1]),
                    "chapters_count": int(ex_row[18] or 0),
                    "slots_total": int(ex_row[19] or 0),
                    "slots_translatable": st_tr,
                    "slots_translated": len(ex_tr),
                    "coverage_pct": round((len(ex_tr) / st_tr * 100.0), 2) if st_tr else 0.0,
                    "slot_links_count": 0,
                    "html_bytes": int(ex_row[17] or 0),
                    "core_db_bytes": core_b,
                    "lang_db_bytes": lang_b,
                })
                self.logger.to_both(f"  [{sid:<18}] UNCHANGED (html_sha256 match) -> SKIP")
                continue

            sname_low = str(s_info.get("shortname") or sid).lower()
            sp_res = self._pack_single_spec(
                cat_conn=cat_conn,
                spec_id=sid,
                spec_info=s_info,
                bs_meta=bs_meta_map.get(sname_low) or {},
                lang=lang,
                latest_ru_map=latest_ru_map,
                key_to_term_id=key_to_term_id,
                ru_breakdown=ru_breakdown,
                rejected_warnings=rejected_warnings,
                built_at=built_at,
            )
            specs_summary.append(sp_res)
            self.logger.to_both(
                f"  [{sid:<18}] core={sp_res['core_db_bytes']/1024:>7.1f} KB | "
                f"lang={sp_res['lang_db_bytes']/1024:>6.1f} KB | "
                f"slots={sp_res['slots_total']:>5} | tr={sp_res['slots_translated']:>5}"
            )

        if existing_revisions:
            present_sids = {str(r[0]) for r in cat_conn.execute("SELECT spec_id FROM specs").fetchall()}
            valid_revs = [r for r in existing_revisions if str(r[0]) in present_sids]
            if valid_revs:
                cat_conn.executemany(
                    "INSERT OR IGNORE INTO spec_revisions "
                    "(spec_id, date_stamp, html_sha256, source_sha256, html_bytes, slots_total, built_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    valid_revs,
                )

        cat_conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", "2.1.0"),
                ("builder", f"{self.NAME}:{self.VERSION}"),
                ("built_at", built_at),
                ("specs_count", str(len(specs_summary))),
                ("glossary_terms", str(glossary_stats["total"])),
            ],
        )
        cat_conn.execute("INSERT INTO chapters_fts(chapters_fts) VALUES('rebuild')")
        ok_cat, fk_cat, catalog_bytes = _finalize_atomic_sqlite(cat_conn, cat_tmp, catalog_path)
        if not ok_cat:
            self._abort(f"Integrity/FK check failed for {catalog_path} (fk={fk_cat})")

        salt_inbox_bytes = self._ensure_salt_inbox(built_at)
        total_core_bytes = sum(s["core_db_bytes"] for s in specs_summary)
        total_lang_bytes = sum(s["lang_db_bytes"] for s in specs_summary)
        total_v2_bytes = (
            catalog_bytes + glossary_en_bytes + total_core_bytes + total_lang_bytes + lang_gloss_bytes + salt_inbox_bytes
        )
        legacy_db_bytes = (
            int(os.path.getsize(self.args.legacy_db))
            if self.args.legacy_db and os.path.isfile(self.args.legacy_db)
            else 0
        )

        md_text = _render_report_md(
            built_at=built_at,
            lang=lang,
            store_dir=_rel_posix(self.store_dir),
            catalog_bytes=catalog_bytes,
            glossary_en_bytes=glossary_en_bytes,
            glossary_lang_bytes=lang_gloss_bytes,
            salt_inbox_bytes=salt_inbox_bytes,
            total_v2_bytes=total_v2_bytes,
            legacy_db_bytes=legacy_db_bytes,
            glossary_stats=glossary_stats,
            specs_summary=specs_summary,
        )
        with open(self.md_report_path, "w", encoding="utf-8") as fh:
            fh.write(md_text)

        self.logger.to_both(
            f"[+] ИТОГО db_v2 ({len(specs_summary)} спек, {lang}): "
            f"{total_v2_bytes / (1024 * 1024):.2f} MB "
            f"(core={total_core_bytes / (1024 * 1024):.2f} MB, "
            f"glossary_en={glossary_en_bytes / (1024 * 1024):.2f} MB, "
            f"lang={total_lang_bytes / (1024 * 1024):.2f} MB, "
            f"catalog={catalog_bytes / (1024 * 1024):.2f} MB) | "
            f"время: {time.time() - t0:.2f}s"
        )
        if legacy_db_bytes > 0:
            self.logger.to_both(
                f"[+] Для сравнения старая db/specs.db: {legacy_db_bytes / (1024 * 1024):.2f} MB"
            )
        self.logger.to_both(f"[+] Полный отчёт: {self.md_report_path}")

        return {
            "built_at": built_at,
            "lang": lang,
            "store_dir": _rel_posix(self.store_dir),
            "md_report_file": _rel_posix(self.md_report_path),
            "catalog_bytes": catalog_bytes,
            "glossary_en_bytes": glossary_en_bytes,
            "core_dbs_bytes": total_core_bytes,
            "lang_dbs_bytes": total_lang_bytes,
            "lang_glossary_bytes": lang_gloss_bytes,
            "salt_inbox_bytes": salt_inbox_bytes,
            "total_v2_bytes": total_v2_bytes,
            "legacy_db_bytes": legacy_db_bytes,
            "glossary_stats": glossary_stats,
            "ru_migration_breakdown": ru_breakdown,
            "rejected_warnings": rejected_warnings,
            "rejected_warnings_count": len(rejected_warnings),
            "specs_summary": specs_summary,
            "specs_summary_count": len(specs_summary),
        }


if __name__ == "__main__":
    PackSpecsV2Automaton().run()
