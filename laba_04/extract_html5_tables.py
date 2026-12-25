#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/extract_html5_tables.py — Детерминированный экстрактор декларативных таблиц
HTML5-парсера (WHATWG HTML §13.2 + WHATWG Infra) напрямую из db_v2/store/specs/
(whatwg-html.db, whatwg-infra.db) без ручной перепечатки и без regex.
Сохраняет SSOT JSON-пакет laba_04/out/html5_spec_tables.json.
"""

import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from io_kit import atomic_write_json
from spec_table_kit import strip_slot_markers


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _extract_anchor_frag(url: str) -> str:
    if "#" in url:
        return url.split("#", 1)[1]
    return url


def _extract_u_plus_codepoints(text: str) -> List[int]:
    """Извлекает все U+XXXX / U+XXXXX / 0xXX кодовые точки из строки (0 regex)."""
    out: List[int] = []
    n = len(text)
    i = 0
    while i < n - 2:
        if (text[i] == "U" and text[i + 1] == "+") or (text[i] == "0" and text[i + 1] in ("x", "X")):
            j = i + 2
            while j < n and text[j] in _HEX_CHARS:
                j += 1
            hex_str = text[i + 2 : j]
            if 2 <= len(hex_str) <= 6:
                out.append(int(hex_str, 16))
            i = j
        else:
            i += 1
    return out


def _strip_section_prefix(title: str) -> str:
    """Убирает ведущий номер секции вроде '13.2.5.1 ' из заголовка."""
    parts = title.strip().split(" ", 1)
    if len(parts) == 2 and parts[0] and parts[0][0].isdigit():
        return parts[1].strip()
    return title.strip()


def _extract_token_texts(tokens_json: str) -> List[Tuple[str, str, str]]:
    """Возвращает [(tag, text, href)] из tokens_json слота."""
    out: List[Tuple[str, str, str]] = []
    if not tokens_json or tokens_json == "[]":
        return out
    items = json.loads(tokens_json)
    for tok in items:
        if not isinstance(tok, dict):
            continue
        tag = str(tok.get("tag", ""))
        txt = str(tok.get("text", "") or tok.get("inner", "")).strip()
        href = str(tok.get("href", "") or tok.get("url", ""))
        if not href and isinstance(tok.get("attrs"), dict):
            href = str(tok["attrs"].get("href", ""))
        if txt or href:
            out.append((tag, txt, href))
    return out


def _extract_marked_code_terms(orig: str) -> List[Tuple[int, str]]:
    """Извлекает (pos, text) всех <C_i>...</C_i> и <L_i>...</L_i> из slots.orig (0 regex)."""
    out: List[Tuple[int, str]] = []
    n = len(orig)
    i = 0
    while i < n:
        pos = orig.find("<", i)
        if pos < 0:
            break
        end_open = orig.find(">", pos + 1)
        if end_open < 0:
            break
        tag = orig[pos + 1 : end_open]
        if len(tag) >= 3 and tag[0] in ("C", "L") and tag[1] == "_" and tag[2:].isdigit():
            close_tag = f"</{tag}>"
            end_close = orig.find(close_tag, end_open + 1)
            if end_close > end_open:
                inner = strip_slot_markers(orig[end_open + 1 : end_close]).strip()
                if inner:
                    out.append((pos, inner))
                i = end_close + len(close_tag)
                continue
        i = end_open + 1
    return out


def _get_anchor_slot(conn: sqlite3.Connection, anchor: str) -> Optional[sqlite3.Row]:
    row = conn.execute(
        "SELECT s.slot_id, s.slot_ord, s.chapter, s.role, s.unit_id, s.orig, s.tokens_json "
        "FROM anchors a "
        "JOIN slot_anchors sa ON sa.anchor_id = a.anchor_id "
        "JOIN slots s ON s.slot_id = sa.slot_id "
        "WHERE a.anchor_url = ? OR a.anchor_url LIKE ? "
        "ORDER BY s.slot_ord LIMIT 1",
        (f"#{anchor}", f"%#{anchor}"),
    ).fetchone()
    return row


def _extract_ascii_whitespace(infra_conn: sqlite3.Connection) -> Dict[str, Any]:
    slot = _get_anchor_slot(infra_conn, "ascii-whitespace")
    if slot is None:
        return {"anchor": "ascii-whitespace", "codepoints": [], "chars": [], "source_slot_id": ""}
    clean = strip_slot_markers(slot["orig"])
    cps = _extract_u_plus_codepoints(clean)
    return {
        "spec_id": "whatwg-infra",
        "anchor": "ascii-whitespace",
        "source_slot_id": slot["slot_id"],
        "codepoints": cps,
        "hex": [f"U+{cp:04X}" for cp in cps],
        "chars": [chr(cp) for cp in cps],
    }


def _is_entity_name_token(token: str) -> bool:
    if not token or " " in token or len(token) < 2:
        return False
    body = token[1:] if token.startswith("&") else token
    if body.endswith(";"):
        body = body[:-1]
    if not body or not body[0].isalpha():
        return False
    return all(ch.isalnum() for ch in body)


def _extract_named_character_references(html_conn: sqlite3.Connection) -> Dict[str, Any]:
    ch = html_conn.execute(
        "SELECT chapter FROM chapters WHERE anchor_url LIKE '%#named-character-references' LIMIT 1"
    ).fetchone()
    if ch is None:
        return {}
    rows = html_conn.execute(
        "SELECT slot_ord, role, orig FROM slots WHERE chapter = ? ORDER BY slot_ord",
        (ch["chapter"],),
    ).fetchall()

    entities: Dict[str, Dict[str, Any]] = {}
    pending_name: Optional[str] = None
    for row in rows:
        clean = strip_slot_markers(row["orig"]).strip()
        if not clean:
            continue
        if "U+" in clean:
            parts = clean.split()
            if parts and _is_entity_name_token(parts[0]):
                pending_name = parts[0] if parts[0].startswith("&") else ("&" + parts[0])
            if pending_name is not None:
                cps = _extract_u_plus_codepoints(clean)
                if cps:
                    entities[pending_name] = {
                        "codepoints": cps,
                        "characters": "".join(chr(cp) for cp in cps),
                    }
                    pending_name = None
            continue
        if _is_entity_name_token(clean):
            pending_name = clean if clean.startswith("&") else ("&" + clean)
    return entities


def _extract_dd_elements_after_anchor(
    html_conn: sqlite3.Connection,
    anchor: str,
) -> Dict[str, Any]:
    """Извлекает элементы (HTML / MathML / SVG) из слотов определения по #anchor."""
    slot = _get_anchor_slot(html_conn, anchor)
    if slot is None:
        return {"anchor": anchor, "html": [], "mathml": [], "svg": [], "source_slot_id": ""}

    next_slot = html_conn.execute(
        "SELECT slot_id, slot_ord, role, orig FROM slots "
        "WHERE chapter = ? AND slot_ord > ? ORDER BY slot_ord LIMIT 1",
        (slot["chapter"], slot["slot_ord"]),
    ).fetchone()

    orig_raw = slot["orig"]
    target_slot = slot
    if len(strip_slot_markers(orig_raw)) < 30 and next_slot is not None:
        target_slot = next_slot
        orig_raw = target_slot["orig"]

    clean_text = strip_slot_markers(orig_raw)
    marked_terms = _extract_marked_code_terms(orig_raw)

    html_elems: List[str] = []
    mathml_elems: List[str] = []
    svg_elems: List[str] = []

    math_pos = orig_raw.find("MathML")
    svg_pos = orig_raw.find("SVG")

    for pos, term in marked_terms:
        if not term or term in ("HTML", "MathML", "SVG"):
            continue
        if term.startswith("MathML "):
            name = term[7:].strip()
            if name and " " not in name and name not in mathml_elems:
                mathml_elems.append(name)
            continue
        if term.startswith("SVG "):
            name = term[4:].strip()
            if name and " " not in name and name not in svg_elems:
                svg_elems.append(name)
            continue
        if " " in term:
            continue
        if svg_pos >= 0 and pos > svg_pos and (math_pos < 0 or svg_pos > math_pos or pos > svg_pos):
            bucket = svg_elems
        elif math_pos >= 0 and pos > math_pos:
            bucket = mathml_elems
        else:
            bucket = html_elems
        if term not in bucket:
            bucket.append(term)

    return {
        "anchor": anchor,
        "source_slot_id": target_slot["slot_id"],
        "source_preview": clean_text[:200],
        "html": html_elems,
        "mathml": mathml_elems,
        "svg": svg_elems,
    }


def _extract_elements_2_categories(html_conn: sqlite3.Connection) -> Dict[str, Any]:
    """Извлекает void / template / rawtext / escapable_rawtext из #elements-2."""
    anchors = {
        "void": "void-elements",
        "template": "the-template-element-2",
        "rawtext": "raw-text-elements",
        "escapable_rawtext": "escapable-raw-text-elements",
    }
    out: Dict[str, Any] = {}
    for key, anchor in anchors.items():
        slot = _get_anchor_slot(html_conn, anchor)
        if slot is None:
            out[key] = {"anchor": anchor, "elements": [], "source_slot_id": ""}
            continue
        next_slot = html_conn.execute(
            "SELECT slot_id, orig FROM slots "
            "WHERE chapter = ? AND slot_ord > ? ORDER BY slot_ord LIMIT 1",
            (slot["chapter"], slot["slot_ord"]),
        ).fetchone()
        target = next_slot if next_slot is not None else slot
        elems: List[str] = []
        for _pos, term in _extract_marked_code_terms(target["orig"]):
            if term and " " not in term and term.islower() and term not in elems:
                elems.append(term)
        out[key] = {
            "anchor": anchor,
            "source_slot_id": target["slot_id"],
            "elements": elems,
        }
    return out


def _extract_tokenizer_states(html_conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    parent = html_conn.execute(
        "SELECT chapter_ord, level FROM chapters WHERE anchor_url LIKE '%#tokenization' LIMIT 1"
    ).fetchone()
    if parent is None:
        return []

    subchapters = html_conn.execute(
        "SELECT chapter, chapter_ord, section_number, anchor_url, title, level, slots_total "
        "FROM chapters WHERE chapter_ord > ? ORDER BY chapter_ord",
        (parent["chapter_ord"],),
    ).fetchall()

    states: List[Dict[str, Any]] = []
    for ch in subchapters:
        if ch["level"] <= parent["level"]:
            break
        clean_title = _strip_section_prefix(ch["title"])
        anchor = _extract_anchor_frag(ch["anchor_url"])
        if not anchor.endswith("-state"):
            continue
        # Собираем исходящие переходы на другие *-state якоря из tokens_json этой главы
        slots = html_conn.execute(
            "SELECT tokens_json FROM slots WHERE chapter = ? ORDER BY slot_ord",
            (ch["chapter"],),
        ).fetchall()
        transitions: List[str] = []
        for s in slots:
            for _tag, _txt, href in _extract_token_texts(s["tokens_json"]):
                frag = _extract_anchor_frag(href)
                if frag.endswith("-state") and frag != anchor and frag not in transitions:
                    transitions.append(frag)
        states.append({
            "state_name": clean_title,
            "anchor": anchor,
            "section_number": ch["section_number"],
            "chapter": ch["chapter"],
            "slots_count": ch["slots_total"],
            "transitions": transitions,
        })
    return states


def _extract_insertion_modes(html_conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    parent = html_conn.execute(
        "SELECT chapter_ord, level FROM chapters WHERE anchor_url LIKE '%#parsing-main-inhtml' LIMIT 1"
    ).fetchone()
    if parent is None:
        return []

    subchapters = html_conn.execute(
        "SELECT chapter, chapter_ord, section_number, anchor_url, title, level, slots_total "
        "FROM chapters WHERE chapter_ord > ? ORDER BY chapter_ord",
        (parent["chapter_ord"],),
    ).fetchall()

    modes: List[Dict[str, Any]] = []
    for ch in subchapters:
        if ch["level"] <= parent["level"]:
            break
        clean_title = _strip_section_prefix(ch["title"])
        anchor = _extract_anchor_frag(ch["anchor_url"])
        modes.append({
            "mode_title": clean_title,
            "anchor": anchor,
            "section_number": ch["section_number"],
            "chapter": ch["chapter"],
            "slots_count": ch["slots_total"],
        })

    # Добавляем foreign content (#parsing-main-inforeign) отдельно, т.к. это соседняя секция 13.2.6.5
    foreign = html_conn.execute(
        "SELECT chapter, section_number, anchor_url, title, slots_total "
        "FROM chapters WHERE anchor_url LIKE '%#parsing-main-inforeign' LIMIT 1"
    ).fetchone()
    if foreign is not None:
        modes.append({
            "mode_title": _strip_section_prefix(foreign["title"]),
            "anchor": _extract_anchor_frag(foreign["anchor_url"]),
            "section_number": foreign["section_number"],
            "chapter": foreign["chapter"],
            "slots_count": foreign["slots_total"],
        })
    return modes


def _extract_numeric_ref_replacements(html_conn: sqlite3.Connection) -> Dict[str, int]:
    ch = html_conn.execute(
        "SELECT chapter FROM chapters WHERE anchor_url LIKE '%#numeric-character-reference-end-state' LIMIT 1"
    ).fetchone()
    if ch is None:
        return {}
    rows = html_conn.execute(
        "SELECT slot_ord, orig FROM slots WHERE chapter = ? ORDER BY slot_ord",
        (ch["chapter"],),
    ).fetchall()

    replacements: Dict[str, int] = {}
    pending_key: Optional[int] = None
    for row in rows:
        clean = strip_slot_markers(row["orig"]).strip()
        if not clean:
            continue
        cps = _extract_u_plus_codepoints(clean)
        if len(cps) == 1 and (clean.startswith("0x") or clean.startswith("0X")):
            val = cps[0]
            if pending_key is None and 0x80 <= val <= 0x9F:
                pending_key = val
            elif pending_key is not None and val > 0x9F:
                replacements[f"0x{pending_key:02X}"] = val
                pending_key = None
    return replacements

def _extract_case_adjustment_table(html_conn: sqlite3.Connection, chapter_anchor: str) -> Dict[str, str]:
    """Извлекает 2-колоночную таблицу (lowercase -> camelCase) из главы спеки (0 regex)."""
    ch = html_conn.execute(
        "SELECT chapter FROM chapters WHERE anchor_url LIKE ? LIMIT 1",
        (f"%#{chapter_anchor}",),
    ).fetchone()
    if ch is None:
        return {}
    rows = html_conn.execute(
        "SELECT orig FROM slots WHERE chapter = ? ORDER BY slot_ord",
        (ch["chapter"],),
    ).fetchall()

    mapping: Dict[str, str] = {}
    prev_word: Optional[str] = None
    for row in rows:
        clean = strip_slot_markers(row["orig"]).strip()
        if not clean or " " in clean:
            prev_word = None
            continue
        if prev_word is not None and prev_word == clean.lower() and prev_word != clean:
            mapping[prev_word] = clean
            prev_word = None
            continue
        if clean.islower() and clean.replace("-", "").isalnum():
            prev_word = clean
        else:
            prev_word = None
    return mapping


class ExtractHtml5TablesAutomaton(BaseAutomaton):
    NAME = "extract_html5_tables"
    DESCRIPTION = "Извлечение декларативных таблиц HTML5 §13.2 из whatwg-html.db и whatwg-infra.db (0 regex)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--html-spec-db",
            default="db_v2/store/specs/whatwg-html.db",
            help="Путь к db_v2/store/specs/whatwg-html.db",
        )
        self.parser.add_argument(
            "--infra-spec-db",
            default="db_v2/store/specs/whatwg-infra.db",
            help="Путь к db_v2/store/specs/whatwg-infra.db",
        )
        self.parser.add_argument(
            "--out-tables",
            default="",
            help="Путь к выходному JSON-пакету (по умолчанию <out-dir>/html5_spec_tables.json)",
        )

    def validate_inputs(self) -> None:
        self.html_spec_db = self.fail_fast_file(self.args.html_spec_db, "БД whatwg-html.db")
        self.infra_spec_db = self.fail_fast_file(self.args.infra_spec_db, "БД whatwg-infra.db")
        if self.args.out_tables:
            self.out_tables_path = os.path.abspath(self.args.out_tables)
        else:
            self.out_tables_path = os.path.abspath(os.path.join(self.out_dir, "html5_spec_tables.json"))

    def process(self) -> Dict[str, Any]:
        self.logger.to_both(f"[*] Чтение спеки: {self.html_spec_db}")
        self.logger.to_both(f"[*] Чтение infra: {self.infra_spec_db}")

        html_conn = sqlite3.connect(f"file:{self.html_spec_db}?mode=ro", uri=True)
        html_conn.row_factory = sqlite3.Row
        infra_conn = sqlite3.connect(f"file:{self.infra_spec_db}?mode=ro", uri=True)
        infra_conn.row_factory = sqlite3.Row
        try:
            ascii_ws = _extract_ascii_whitespace(infra_conn)
            named_refs = _extract_named_character_references(html_conn)
            numeric_repl = _extract_numeric_ref_replacements(html_conn)
            special_cat = _extract_dd_elements_after_anchor(html_conn, "special")
            formatting_cat = _extract_dd_elements_after_anchor(html_conn, "formatting")
            elem2_cats = _extract_elements_2_categories(html_conn)
            tok_states = _extract_tokenizer_states(html_conn)
            ins_modes = _extract_insertion_modes(html_conn)
            svg_tags_map = _extract_case_adjustment_table(html_conn, "parsing-main-inforeign")
            svg_attrs_map = _extract_case_adjustment_table(html_conn, "creating-and-inserting-nodes")
        finally:
            html_conn.close()
            infra_conn.close()

        bundle = {
            "schema_version": "1.0.0",
            "sources": {
                "whatwg_html_db": os.path.relpath(self.html_spec_db, _ROOT_DIR).replace("\\", "/"),
                "whatwg_infra_db": os.path.relpath(self.infra_spec_db, _ROOT_DIR).replace("\\", "/"),
            },
            "ascii_whitespace": ascii_ws,
            "numeric_character_reference_replacements": numeric_repl,
            "named_character_references": named_refs,
            "element_categories": {
                "special": special_cat,
                "formatting": formatting_cat,
                "elements_2": elem2_cats,
            },
            "foreign_adjustments": {
                "svg_tags": svg_tags_map,
                "svg_attrs": svg_attrs_map,
                "mathml_attrs": {"definitionurl": "definitionURL"},
            },
            "tokenizer_states": tok_states,
            "insertion_modes": ins_modes,
        }
        atomic_write_json(self.out_tables_path, bundle, indent=2)
        rel_out = os.path.relpath(self.out_tables_path, _ROOT_DIR).replace("\\", "/")
        out_bytes = os.path.getsize(self.out_tables_path)

        self.logger.to_both(
            f"[OK] Таблицы спеки извлечены: {rel_out} ({out_bytes:,} B) | "
            f"ascii_ws={len(ascii_ws['codepoints'])} | named_refs={len(named_refs)} | "
            f"win1252_repl={len(numeric_repl)} | special(html/math/svg)="
            f"{len(special_cat['html'])}/{len(special_cat['mathml'])}/{len(special_cat['svg'])} | "
            f"formatting={len(formatting_cat['html'])} | "
            f"tok_states={len(tok_states)} | insertion_modes={len(ins_modes)}"
        )

        return {
            "file": rel_out,
            "bytes": out_bytes,
            "ascii_whitespace_count": len(ascii_ws["codepoints"]),
            "named_character_references_count": len(named_refs),
            "numeric_replacements_count": len(numeric_repl),
            "special_html_count": len(special_cat["html"]),
            "special_mathml_count": len(special_cat["mathml"]),
            "special_svg_count": len(special_cat["svg"]),
            "formatting_count": len(formatting_cat["html"]),
            "void_elements_count": len(elem2_cats["void"]["elements"]),
            "rawtext_elements_count": len(elem2_cats["rawtext"]["elements"]),
            "escapable_rawtext_elements_count": len(elem2_cats["escapable_rawtext"]["elements"]),
            "tokenizer_states_count": len(tok_states),
            "insertion_modes_count": len(ins_modes),
            "svg_tags_adjustments_count": len(svg_tags_map),
            "svg_attrs_adjustments_count": len(svg_attrs_map),
            "tokenizer_states_summary": [
                {
                    "anchor": s["anchor"],
                    "state_name": s["state_name"],
                    "section_number": s["section_number"],
                    "transitions_count": len(s["transitions"]),
                }
                for s in tok_states
            ],
            "insertion_modes_summary": [
                {
                    "anchor": m["anchor"],
                    "mode_title": m["mode_title"],
                    "section_number": m["section_number"],
                    "slots_count": m["slots_count"],
                }
                for m in ins_modes
            ],
        }


if __name__ == "__main__":
    ExtractHtml5TablesAutomaton().run()
