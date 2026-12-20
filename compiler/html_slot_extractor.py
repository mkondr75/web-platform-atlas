#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
compiler/html_slot_extractor.py — Stage 6.2 детерминированный байтовый экстрактор
унифицированных переводческих слотов (Frame + raw_pos Slot + Inline Tokens + Semantic Units)
из скомпилированных HTML-спецификаций (html_from_wattsi + html_from_bikeshed).

Контракты:
  - Никакого regex в HTML-лексере; 100% байтовые координаты [byte_start, byte_end).
  - 0 пересечений слотов, 0 блочных тегов внутри слота.
  - Identity Splice SHA256 == SHA256 исходного HTML.
  - Поглавная калибровка (Recall + Precision + little-letters noteq) против spec_oracul.
"""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import hashlib
import html
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

_CURR_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_CURR_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton  # noqa: E402


# ---------------------------------------------------------------------------
# Канонические таблицы тегов корпуса (согласованы с corpus_tag_vocab.json)
# ---------------------------------------------------------------------------

RAW_TEXT_SKIP_TAGS: frozenset[str] = frozenset({"script", "style", "xmp"})
HARD_SKIP_CONTAINERS: frozenset[str] = frozenset({"head", "svg"})

VOID_HTML_TAGS: frozenset[str] = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

SVG_MATHML_TAGS: frozenset[str] = frozenset({
    "svg", "g", "defs", "symbol", "use", "marker", "pattern", "foreignobject",
    "path", "rect", "line", "circle", "polygon", "image", "text",
    "math", "mrow", "mi", "mo", "mn", "msup", "msub", "mfenced", "mtable", "mtr", "mtd",
})

SELF_CLOSING_FOREIGN_TAGS: frozenset[str] = VOID_HTML_TAGS | SVG_MATHML_TAGS

INLINE_VOID_TAGS: frozenset[str] = frozenset({"br", "wbr", "img", "input"})

INLINE_CONTAINER_TAGS: frozenset[str] = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "button", "cite", "code", "del", "dfn", "em",
    "emu-const", "emu-nt", "emu-t", "emu-val", "emu-xref",
    "emu-gann", "emu-geq", "emu-gmod", "emu-gprose", "emu-mods",
    "emu-not-ref", "emu-oneof", "emu-opt", "emu-params", "emu-constraints",
    "i", "ins", "kbd", "mark", "nobr", "object", "q", "rt", "ruby", "s", "samp",
    "small", "span", "strong", "sub", "sup", "time", "u", "var", "c-",
})

TRANSPARENT_CONTAINER_TAGS: frozenset[str] = frozenset({"a", "ins", "del", "object"})

MARKER_KIND_L: frozenset[str] = frozenset({"a", "dfn"})
MARKER_KIND_C: frozenset[str] = frozenset({"code", "var", "kbd", "samp", "c-"})

ROLE_MAP: Dict[str, str] = {
    "h1": "heading", "h2": "heading", "h3": "heading",
    "h4": "heading", "h5": "heading", "h6": "heading",
    "p": "paragraph",
    "li": "list_item",
    "dt": "def_term",
    "dd": "def_desc",
    "th": "table_cell", "td": "table_cell",
    "caption": "table_caption",
    "figcaption": "figcaption",
    "summary": "summary",
    "pre": "pre_block",
}

BLOCK_CLOSERS_OF_P: frozenset[str] = frozenset({
    "p", "div", "ol", "ul", "dl", "table", "pre", "blockquote",
    "hr", "h1", "h2", "h3", "h4", "h5", "h6", "figure", "details",
    "section", "article", "nav", "header",
})

CELL_TAGS: frozenset[str] = frozenset({"td", "th"})
ROW_SECTION_CLOSERS: frozenset[str] = frozenset({"thead", "tbody", "tfoot"})
VALID_MARKER_LETTERS: frozenset[str] = frozenset({"L", "C", "E", "V"})
WS_BYTES: frozenset[int] = frozenset({32, 9, 10, 13})


# ---------------------------------------------------------------------------
# Базовые утилиты и структуры данных
# ---------------------------------------------------------------------------

def _is_alpha(b: int) -> bool:
    return (65 <= b <= 90) or (97 <= b <= 122)


def _is_name_cont(b: int) -> bool:
    return _is_alpha(b) or (48 <= b <= 57) or b in (45, 95, 58)


def _is_name_delim(b: int) -> bool:
    return b in (32, 9, 10, 13, 62, 47)


def _is_attr_char(b: int) -> bool:
    return b not in (32, 9, 10, 13, 61, 62, 47, 34, 39)


def _has_non_ws_bytes(seg: bytes) -> bool:
    for b in seg:
        if b not in WS_BYTES:
            return True
    return False




def _collapse_ws_preserve_edges(text: str) -> str:
    """Сворачивает внутренние ASCII-пробелы в ' ', сохраняя крайний пробел у границ сегмента."""
    if not text:
        return ""
    lead = text[0] in (" ", "\t", "\r", "\n", "\f", "\v")
    trail = text[-1] in (" ", "\t", "\r", "\n", "\f", "\v")
    core = " ".join(text.split())
    if not core:
        return " "
    out = core
    if lead:
        out = " " + out
    if trail:
        out = out + " "
    return out


def _build_line_index(data: bytes) -> List[int]:
    """Строит массив байтовых смещений начала каждой строки (1-based indexing)."""
    starts = [0]
    pos = 0
    while True:
        nl = data.find(b"\n", pos)
        if nl == -1:
            break
        starts.append(nl + 1)
        pos = nl + 1
    return starts


def _byte_to_line(line_starts: List[int], byte_pos: int) -> int:
    return bisect_right(line_starts, byte_pos)


def _make_snippet(data: bytes, pos: int, radius: int = 80) -> str:
    frag = data[max(0, pos - 16):min(len(data), pos + radius)]
    return frag.replace(b"\n", b" ").replace(b"\r", b"").decode("utf-8", errors="replace")


def _load_vocab_sets(vocab_path: str) -> Tuple[Set[str], Set[str]]:
    """Загружает валидированные теги и void-теги из corpus_tag_vocab.json."""
    with open(vocab_path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    valid_tags: Set[str] = set(INLINE_CONTAINER_TAGS) | VOID_HTML_TAGS | RAW_TEXT_SKIP_TAGS | HARD_SKIP_CONTAINERS
    void_tags: Set[str] = set(VOID_HTML_TAGS)
    for _grp_name, grp_data in doc.get("groups", {}).items():
        for tag, info in grp_data.get("tags", {}).items():
            if not info.get("validated", False):
                continue
            valid_tags.add(tag)
            if info.get("role") == "void_no_close":
                void_tags.add(tag)
    return valid_tags, void_tags


def _find_header_end(data: bytes, start: int, limit: int = 262144) -> Tuple[int, bool]:
    """Находит '>' открывающего тега с учётом кавычек атрибутов."""
    n = len(data)
    end = min(n, start + limit)
    quote = 0
    prev_raw = 0
    last_non_ws = 0
    i = start
    while i < end:
        b = data[i]
        if quote:
            if b == quote:
                quote = 0
                prev_raw = b
                last_non_ws = b
            i += 1
            continue
        if b in (34, 39):
            quote = b
            prev_raw = b
            last_non_ws = b
            i += 1
            continue
        if b == 62:  # '>'
            has_slash = (last_non_ws == 47) and (prev_raw != 61)
            return i, has_slash
        if b not in WS_BYTES:
            prev_raw = last_non_ws
            last_non_ws = b
        i += 1
    return -1, False


def _extract_attrs_subset(header: bytes, wanted: frozenset[str]) -> Dict[str, str]:
    """Быстрый побайтовый извлекатель только интересующих атрибутов из заголовка тега."""
    out: Dict[str, str] = {}
    n = len(header)
    i = 0
    while i < n:
        while i < n and (header[i] in WS_BYTES or header[i] == 47):
            i += 1
        if i >= n:
            break
        if header[i] in (61, 34, 39):
            q = header[i]
            i += 1
            if q in (34, 39):
                end_q = header.find(bytes([q]), i)
                i = (end_q + 1) if end_q != -1 else n
            continue
        ns = i
        while i < n and _is_attr_char(header[i]):
            i += 1
        name = header[ns:i].decode("ascii", errors="replace").lower()
        if not name:
            i += 1
            continue
        while i < n and header[i] in WS_BYTES:
            i += 1
        if i >= n or header[i] != 61:
            if name in wanted:
                out[name] = ""
            continue
        i += 1
        while i < n and header[i] in WS_BYTES:
            i += 1
        if i >= n:
            break
        v0 = header[i]
        if v0 in (34, 39):
            end_q = header.find(bytes([v0]), i + 1)
            val_bytes = header[i + 1:end_q] if end_q != -1 else header[i + 1:]
            i = (end_q + 1) if end_q != -1 else n
        else:
            vs = i
            while i < n and header[i] not in WS_BYTES and header[i] != 62:
                i += 1
            val_bytes = header[vs:i]
        if name in wanted:
            out[name] = html.unescape(val_bytes.decode("utf-8", errors="replace"))
    return out


def _apply_implicit_close_on_open(stack: List[Any], new_tag: str) -> List[Any]:
    """Применяет правила HTML5 неявного закрытия при открытии new_tag."""
    closed: List[Any] = []
    if new_tag in BLOCK_CLOSERS_OF_P and stack and stack[-1].tag == "p":
        closed.append(stack.pop())
    if new_tag == "li" and stack and stack[-1].tag == "li":
        closed.append(stack.pop())
    elif new_tag in ("dt", "dd") and stack and stack[-1].tag in ("dt", "dd"):
        closed.append(stack.pop())
    elif new_tag in CELL_TAGS and stack and stack[-1].tag in CELL_TAGS:
        closed.append(stack.pop())
    elif new_tag == "tr":
        while stack and stack[-1].tag in CELL_TAGS:
            closed.append(stack.pop())
        if stack and stack[-1].tag == "tr":
            closed.append(stack.pop())
    elif new_tag in ROW_SECTION_CLOSERS:
        while stack and stack[-1].tag in ("td", "th", "tr"):
            closed.append(stack.pop())
        if stack and stack[-1].tag in ROW_SECTION_CLOSERS:
            closed.append(stack.pop())
    elif new_tag == "body" and stack and stack[-1].tag == "head":
        closed.append(stack.pop())
    elif new_tag != "col" and stack and stack[-1].tag == "colgroup":
        closed.append(stack.pop())
    return closed


# ---------------------------------------------------------------------------
# Инлайн AST, сборка Slot, маркерная и байтовая верификация
# ---------------------------------------------------------------------------

@dataclass
class _BlockFrame:
    tag: str
    byte_start: int
    skip_reason: str = ""
    tr_id: int = 0
    elem_id: str = ""
    sem_kind: str = ""
    sem_uid: int = 0
    sem_raw_class: str = ""
    unit_str_id: str = ""
    elem_id_claimed: bool = False

_NOTE_CLASSES = frozenset({"note", "example", "warning", "advisement", "xxx", "issue"})


def _load_entity_taxonomy(taxonomy_path: str = "") -> Dict[str, Any]:
    """Загружает декларативный словарь 12 канонических суперсущностей compiler/entity_taxonomy.json."""
    path = taxonomy_path or os.path.join(_CURR_DIR, "entity_taxonomy.json")
    if not os.path.isfile(path):
        return {"block_rules": [], "unit_id_prefixes": {}, "pre_child_code_rules": {}}
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    compiled_rules: List[Dict[str, Any]] = []
    for rule in raw.get("block_rules") or []:
        compiled_rules.append({
            "entity_type": str(rule["entity_type"]),
            "tags": frozenset(str(t).lower() for t in (rule.get("tags") or [])),
            "classes_any": frozenset(str(c).lower() for c in (rule.get("classes_any") or [])),
            "attrs_any": tuple(str(a).lower() for a in (rule.get("attrs_any") or [])),
            "match_tags_without_class": frozenset(str(t).lower() for t in (rule.get("match_tags_without_class") or [])),
        })
    pre_code_map: Dict[str, str] = {}
    for etype, cls_list in (raw.get("pre_child_code_rules") or {}).items():
        for c in cls_list:
            pre_code_map[str(c).lower()] = str(etype)
    comp_raw = raw.get("unit_composition_rules") or {}
    ol_raw = comp_raw.get("ol_promotion_rules") or {}
    alg_raw = comp_raw.get("algorithm_container_rule") or {}
    one_raw = comp_raw.get("one_line_algo_rule") or {}
    sdef_raw = comp_raw.get("spec_def_anchor_attach_rule") or {}
    comp_rules: Dict[str, Any] = {
        "informative_ancestors": frozenset(str(x) for x in (comp_raw.get("informative_ancestors") or [])),
        "demote_raw_classes": frozenset(str(x) for x in (alg_raw.get("demote_raw_classes_without_steps") or [])),
        "step_child_types": frozenset(str(x) for x in (alg_raw.get("step_child_types") or [])),
        "demote_under_informative": bool(alg_raw.get("demote_under_informative", True)),
        "demote_under_informative_types": frozenset(
            str(x) for x in (alg_raw.get("demote_under_informative_types") or ["algorithm"])
        ),
        "ol_exclude_informative": bool(ol_raw.get("exclude_under_informative", True)),
        "ol_min_step_matches": int(ol_raw.get("min_step_matches", 1)),
        "step_verbs": frozenset(str(x).lower() for x in (ol_raw.get("step_verbs") or [])),
        "step_inline_phrases": tuple(str(x).lower() for x in (ol_raw.get("step_inline_phrases") or [])),
        "step_anchor_prefixes": tuple(str(x).lower() for x in (ol_raw.get("step_anchor_prefixes") or [])),
        "intro_phrases": tuple(str(x).lower() for x in (ol_raw.get("intro_phrases") or [])),
        "one_line_enabled": bool(one_raw.get("enabled", False)),
        "one_line_slot_role": str(one_raw.get("slot_role", "paragraph")),
        "one_line_prefix": str(one_raw.get("prefix", "To ")),
        "one_line_require_dfn": bool(one_raw.get("require_dfn_after_prefix", True)),
        "one_line_require_attr": str(one_raw.get("require_dfn_attr") or "").lower(),
        "one_line_allowed_dfn_types": frozenset(str(x).lower() for x in (one_raw.get("allowed_dfn_types") or [])),
        "one_line_exclude_informative": bool(one_raw.get("exclude_under_informative", True)),
        "one_line_uid_prefix": str(one_raw.get("uid_prefix", "alg_1l")),
        "sdef_attach_enabled": bool(sdef_raw.get("enabled", False)),
        "sdef_raw_classes": frozenset(str(x) for x in (sdef_raw.get("raw_classes") or [])),
        "sdef_attach_idl": bool(sdef_raw.get("attach_idl_from_heading", False)),
        "sdef_prev_heading_roles": frozenset(str(x) for x in (sdef_raw.get("prev_heading_roles") or [])),
        "attach_def_term_to_algo": bool(sdef_raw.get("attach_def_term_to_algo", False)),
    }
    return {
        "block_rules": compiled_rules,
        "unit_id_prefixes": dict(raw.get("unit_id_prefixes") or {}),
        "pre_child_code_map": pre_code_map,
        "unit_composition_rules": comp_rules,
        "section_container_tags": frozenset(
            str(t).lower() for t in (raw.get("section_container_tags") or ["section"])
        ),
    }


def _detect_block_semantics(name: str, header_slice: bytes, taxonomy: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """Классифицирует открываемый HTML-контейнер строго по entity_taxonomy.json -> (entity_type, raw_class)."""
    rules = (taxonomy or {}).get("block_rules") or []
    if not rules:
        return "", ""
    attrs: Optional[Dict[str, str]] = None
    classes: Optional[Set[str]] = None
    header_low: Optional[bytes] = None
    for rule in rules:
        if name not in rule["tags"]:
            continue
        if rule["attrs_any"]:
            if header_low is None:
                header_low = header_slice.lower()
            for attr_name in rule["attrs_any"]:
                if attr_name.encode("ascii") in header_low:
                    return rule["entity_type"], attr_name
        if rule["classes_any"]:
            if attrs is None:
                attrs = _extract_attrs_subset(header_slice, frozenset({"class"}))
                classes = set(attrs.get("class", "").lower().split())
            matched = classes & rule["classes_any"]
            if matched:
                return rule["entity_type"], sorted(matched)[0]
        if name in rule["match_tags_without_class"]:
            return rule["entity_type"], name
    return "", ""

def _has_unit_ancestor(
    uid: str,
    units_by_id: Dict[str, Dict[str, Any]],
    target_types: frozenset,
    uid_renames: Optional[Dict[str, str]] = None,
) -> bool:
    """Проверяет, есть ли у юнита предок с entity_type из target_types (учитывая переименования uid_renames)."""
    cur = str((units_by_id.get(uid) or {}).get("parent_unit_id") or "")
    if uid_renames:
        cur = uid_renames.get(cur, cur)
    seen: Set[str] = set()
    while cur and cur in units_by_id and cur not in seen:
        seen.add(cur)
        if units_by_id[cur].get("entity_type") in target_types:
            return True
        cur = str(units_by_id[cur].get("parent_unit_id") or "")
        if uid_renames:
            cur = uid_renames.get(cur, cur)
    return False


def _is_algo_step_text(plain: str, comp_rules: Dict[str, Any]) -> bool:
    """Декларативная проверка шага алгоритма по таблицам из entity_taxonomy.json (0 regex)."""
    low = plain.strip().lower()
    if not low:
        return False
    for pref in comp_rules.get("step_anchor_prefixes") or ():
        if low.startswith(pref):
            return True
    verbs = comp_rules.get("step_verbs") or frozenset()
    if verbs:
        end_i = 0
        n = len(low)
        while end_i < n and (low[end_i].isalpha() or low[end_i] == "-"):
            end_i += 1
        if end_i > 0 and low[:end_i] in verbs:
            if end_i == n or low[end_i] in (" ", ":", ".", ","):
                return True
    for phrase in comp_rules.get("step_inline_phrases") or ():
        if phrase in low:
            return True
    return False


def _is_algo_intro_text(plain: str, comp_rules: Dict[str, Any]) -> bool:
    """Декларативная проверка intro-абзаца алгоритма (0 regex)."""
    low = plain.strip().lower()
    if not low or not low.endswith(":"):
        return False
    for phrase in comp_rules.get("intro_phrases") or ():
        if phrase in low:
            return True
    return False


def _slot_starts_with_to_dfn(slot: Dict[str, Any], comp_rules: Dict[str, Any], raw_bytes: bytes = b"") -> bool:
    """Проверяет паттерн Reffy L685-695: абзац 'To <dfn[data-export][data-dfn-type=dfn|abstract-op]>...' (0 regex)."""
    prefix = str(comp_rules.get("one_line_prefix") or "To ")
    orig = str(slot.get("orig") or "").lstrip()
    if not orig.startswith(prefix):
        return False
    if not comp_rules.get("one_line_require_dfn", True):
        return True
    rest = orig[len(prefix):]
    if not rest.startswith("<"):
        return False
    gt = rest.find(">")
    if gt < 4:
        return False
    core = rest[1:gt]
    if len(core) < 3 or core[1] != "_" or not core[2:].isdigit():
        return False
    mk_kind = core[0]
    mk_idx = int(core[2:])
    req_attr = str(comp_rules.get("one_line_require_attr") or "")
    allowed_types = comp_rules.get("one_line_allowed_dfn_types") or frozenset()
    for tok in slot.get("tokens") or []:
        if tok.get("kind") == mk_kind and int(tok.get("idx", -1)) == mk_idx:
            if str(tok.get("tag") or "").lower() != "dfn":
                return False
            if (req_attr or allowed_types) and raw_bytes:
                b0 = int(tok.get("byte_start", 0))
                olen = int(tok.get("open_bytes_len", 0))
                hdr = raw_bytes[b0:b0 + olen]
                if req_attr and req_attr.encode("ascii") not in hdr.lower():
                    return False
                if allowed_types:
                    attrs = _extract_attrs_subset(hdr, frozenset({"data-dfn-type"}))
                    dtype = attrs.get("data-dfn-type", "").strip().lower()
                    if dtype not in allowed_types:
                        return False
            return True
    return False


def _demote_invalid_algorithms(
    slots: List[Dict[str, Any]],
    units_by_id: Optional[Dict[str, Dict[str, Any]]],
    comp_rules: Dict[str, Any],
) -> None:
    """Демоутит data-algorithm / algorithm без шагов (<ol> или child switch/algorithm) и внутри informative."""
    if not units_by_id:
        return
    demote_classes = comp_rules.get("demote_raw_classes") or frozenset()
    step_child_types = comp_rules.get("step_child_types") or frozenset()
    inf_types = comp_rules.get("informative_ancestors") or frozenset()
    demote_inf = bool(comp_rules.get("demote_under_informative", True))
    demote_inf_targets = comp_rules.get("demote_under_informative_types") or frozenset({"algorithm"})

    children_types: Dict[str, Set[str]] = defaultdict(set)
    for u in units_by_id.values():
        puid = str(u.get("parent_unit_id") or "")
        if puid:
            children_types[puid].add(str(u.get("entity_type") or ""))

    slots_by_uid: Dict[str, List[int]] = defaultdict(list)
    for idx, sl in enumerate(slots):
        uid = str(sl.get("unit_id") or "")
        if uid:
            slots_by_uid[uid].append(idx)

    to_demote: List[str] = []
    for uid, u in units_by_id.items():
        et = str(u.get("entity_type") or "")
        if demote_inf and inf_types and et in demote_inf_targets and _has_unit_ancestor(uid, units_by_id, inf_types):
            to_demote.append(uid)
            continue
        if et != "algorithm":
            continue
        raw_cls = str(u.get("raw_class") or "")
        if raw_cls in demote_classes:
            has_steps = bool(children_types.get(uid, set()) & step_child_types)
            if not has_steps:
                to_demote.append(uid)

    for uid in to_demote:
        u = units_by_id.pop(uid)
        puid = str(u.get("parent_unit_id") or "")
        p_kind = str((units_by_id.get(puid) or {}).get("entity_type") or "prose") if puid in units_by_id else "prose"
        new_uid = puid if puid in units_by_id else ""
        for si in slots_by_uid.get(uid, ()):
            slots[si]["unit_kind"] = p_kind
            slots[si]["unit_id"] = new_uid
        for child_u in units_by_id.values():
            if child_u.get("parent_unit_id") == uid:
                child_u["parent_unit_id"] = new_uid


def _promote_ol_algorithms(
    slots: List[Dict[str, Any]],
    units_by_id: Optional[Dict[str, Dict[str, Any]]],
    comp_rules: Dict[str, Any],
) -> Dict[str, str]:
    """Промоутит <ol> в algorithm по табличным правилам step_verbs / step_inline_phrases / intro_phrases."""
    ol_groups: Dict[str, List[int]] = defaultdict(list)
    for idx, sl in enumerate(slots):
        if sl.get("unit_kind") == "ol_list" and sl.get("unit_id"):
            ol_groups[str(sl["unit_id"])].append(idx)

    inf_types = comp_rules.get("informative_ancestors") or frozenset()
    excl_inf = bool(comp_rules.get("ol_exclude_informative", True))
    min_steps = int(comp_rules.get("ol_min_step_matches", 1))
    uid_renames: Dict[str, str] = {}

    for ol_uid, indices in ol_groups.items():
        first_i = indices[0]
        in_inf = bool(
            excl_inf and inf_types and units_by_id
            and _has_unit_ancestor(ol_uid, units_by_id, inf_types, uid_renames=uid_renames)
        )
        step_matches = 0
        if not in_inf:
            for si in indices:
                plain = _strip_markers_to_plain(slots[si]["orig"], slots[si]["tokens"]).strip()
                if _is_algo_step_text(plain, comp_rules):
                    step_matches += 1

        prev_is_intro = False
        if (not in_inf) and first_i > 0:
            prev = slots[first_i - 1]
            if (
                prev.get("unit_kind") == "prose"
                and int(prev.get("list_depth", 0)) == 0
                and prev.get("chapter") == slots[first_i].get("chapter")
            ):
                prev_plain = _strip_markers_to_plain(prev["orig"], prev["tokens"]).strip()
                if _is_algo_intro_text(prev_plain, comp_rules) or (prev_plain.endswith(":") and step_matches >= 1):
                    prev_is_intro = True

        is_algo = (not in_inf) and (step_matches >= min_steps)
        suffix = ol_uid.split("_", 1)[1] if "_" in ol_uid else ol_uid
        new_uid = f"alg_ol_{suffix}" if is_algo else f"lst_{suffix}"
        new_kind = "algorithm" if is_algo else "list"
        if is_algo and prev_is_intro:
            slots[first_i - 1]["unit_kind"] = new_kind
            slots[first_i - 1]["unit_id"] = new_uid
        for si in indices:
            slots[si]["unit_kind"] = new_kind
            slots[si]["unit_id"] = new_uid

        uid_renames[ol_uid] = new_uid
        if units_by_id is not None and ol_uid in units_by_id:
            u = units_by_id.pop(ol_uid)
            u["unit_id"] = new_uid
            u["entity_type"] = new_kind
            if is_algo and prev_is_intro:
                u["slot_ord_start"] = min(u["slot_ord_start"], first_i) if u["slot_ord_start"] > 0 else first_i
                u["slots_count"] += 1
            units_by_id[new_uid] = u
    return uid_renames


def _extract_slot_anchor_frags(slot: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for a in slot.get("anchors") or []:
        frag = a.get("frag", "") if isinstance(a, dict) else str(a)
        if frag and frag not in out:
            out.append(frag)
    return out


def _attach_unit_frags(u: Dict[str, Any], frags: List[str]) -> None:
    if not frags:
        return
    if not u.get("anchor_frag"):
        u["anchor_frag"] = frags[0]
        rest = frags[1:]
    else:
        rest = [f for f in frags if f != u["anchor_frag"]]
    if rest:
        existing = list(u.get("extra_anchor_frags") or [])
        for f in rest:
            if f not in existing:
                existing.append(f)
        u["extra_anchor_frags"] = existing


def _attach_intros_and_spec_def_anchors(
    slots: List[Dict[str, Any]],
    units_by_id: Optional[Dict[str, Dict[str, Any]]],
    comp_rules: Dict[str, Any],
) -> None:
    """Приклеивает intro-слот к algorithm/switch и якоря heading/def_term к spec_def, idl, algorithm."""
    first_idx_by_uid: Dict[str, Tuple[int, str]] = {}
    for idx, sl in enumerate(slots):
        uk = str(sl.get("unit_kind") or "")
        uid = str(sl.get("unit_id") or "")
        if uk in ("algorithm", "switch") and uid and uid not in first_idx_by_uid:
            first_idx_by_uid[uid] = (idx, uk)

    for uid, (first_i, uk) in first_idx_by_uid.items():
        if first_i <= 0:
            continue
        if uk == "algorithm" and int(slots[first_i].get("list_depth", 0)) < 1:
            continue
        prev = slots[first_i - 1]
        if prev.get("chapter") != slots[first_i].get("chapter"):
            continue
        if prev.get("unit_kind") == "prose" and int(prev.get("list_depth", 0)) == 0:
            prev_plain = _strip_markers_to_plain(prev["orig"], prev["tokens"]).strip()
            if _is_algo_intro_text(prev_plain, comp_rules):
                prev["unit_kind"] = uk
                prev["unit_id"] = uid
                if units_by_id is not None and uid in units_by_id:
                    u = units_by_id[uid]
                    u["slot_ord_start"] = min(u["slot_ord_start"], first_i) if u["slot_ord_start"] > 0 else first_i
                    u["slots_count"] += 1
        if comp_rules.get("attach_def_term_to_algo", False) and units_by_id is not None and uid in units_by_id:
            inf_types = comp_rules.get("informative_ancestors") or frozenset({"note"})
            cur_ch = slots[first_i].get("chapter")
            p_idx = first_i - 1
            steps_back = 0
            while p_idx >= 0 and slots[p_idx].get("chapter") == cur_ch and steps_back < 3:
                psl = slots[p_idx]
                p_uk = str(psl.get("unit_kind") or "")
                p_role = str(psl.get("role") or "")
                if p_uk in inf_types:
                    p_idx -= 1
                    continue
                if p_role == "heading" or p_uk in ("heading", "algorithm", "switch"):
                    break
                steps_back += 1
                p_ancs = psl.get("anchors") or []
                has_non_link_anc = any(
                    (a.get("owner_kind", "") if isinstance(a, dict) else "") != "a"
                    for a in p_ancs
                )
                is_cand = (
                    p_role == "def_term"
                    or (p_role == "paragraph" and p_uk in ("prose", "list", "definition_list") and has_non_link_anc)
                )
                if is_cand:
                    frags = _extract_slot_anchor_frags(psl)
                    if frags:
                        _attach_unit_frags(units_by_id[uid], frags)
                        break
                p_idx -= 1

    if not units_by_id or not comp_rules.get("sdef_attach_enabled", False):
        return
    sdef_classes = comp_rules.get("sdef_raw_classes") or frozenset()
    attach_idl = bool(comp_rules.get("sdef_attach_idl", False))
    h_roles = comp_rules.get("sdef_prev_heading_roles") or frozenset()
    for u in units_by_id.values():
        et = str(u.get("entity_type") or "")
        is_target = (et == "spec_def" and str(u.get("raw_class") or "") in sdef_classes) or (attach_idl and et == "idl")
        if not is_target:
            continue
        cur_idx = int(u.get("slot_ord_start") or 0) - 1
        if not (0 <= cur_idx < len(slots)):
            continue
        cur_ch = slots[cur_idx].get("chapter")
        for back in (1, 2):
            prev_idx = cur_idx - back
            if prev_idx < 0 or slots[prev_idx].get("chapter") != cur_ch:
                break
            if str(slots[prev_idx].get("role") or "") in h_roles:
                frags = _extract_slot_anchor_frags(slots[prev_idx])
                if frags:
                    _attach_unit_frags(u, frags)
                    break


def _promote_one_line_algorithms(
    slots: List[Dict[str, Any]],
    units_by_id: Optional[Dict[str, Dict[str, Any]]],
    comp_rules: Dict[str, Any],
    raw_bytes: bytes = b"",
) -> None:
    """Промоутит 1-слотовые алгоритмы 'To <dfn>...' (Reffy L685-695) в algorithm."""
    if not comp_rules.get("one_line_enabled", False):
        return
    uid_pref = str(comp_rules.get("one_line_uid_prefix") or "alg_1l")
    target_role = str(comp_rules.get("one_line_slot_role") or "paragraph")
    seq = 0
    for idx, sl in enumerate(slots):
        if sl.get("unit_kind") != "prose" or int(sl.get("list_depth", 0)) != 0:
            continue
        if str(sl.get("role") or "") != target_role:
            continue
        if not _slot_starts_with_to_dfn(sl, comp_rules, raw_bytes=raw_bytes):
            continue
        seq += 1
        uid = f"{uid_pref}_{seq:05d}"
        sl["unit_kind"] = "algorithm"
        sl["unit_id"] = uid
        if units_by_id is not None:
            units_by_id[uid] = {
                "unit_id": uid,
                "parent_unit_id": "",
                "depth": 1,
                "chapter": str(sl.get("chapter") or ""),
                "entity_type": "algorithm",
                "raw_class": "one-line",
                "anchor_frag": "",
                "slot_ord_start": idx + 1,
                "slot_ord_end": idx + 1,
                "slots_count": 1,
            }


def _finalize_semantic_units(
    slots: List[Dict[str, Any]],
    units_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    taxonomy: Optional[Dict[str, Any]] = None,
    raw_bytes: bytes = b"",
) -> Dict[str, Any]:
    """
    Декларативный табличный пост-проход компоновки макросущностей (0 regex):
    управляется секцией unit_composition_rules из compiler/entity_taxonomy.json.
    """
    comp_rules = (taxonomy or {}).get("unit_composition_rules") or {}
    uid_renames = _promote_ol_algorithms(slots, units_by_id, comp_rules)
    if units_by_id is not None and uid_renames:
        for u in units_by_id.values():
            puid = u.get("parent_unit_id")
            if puid in uid_renames:
                u["parent_unit_id"] = uid_renames[puid]
    _demote_invalid_algorithms(slots, units_by_id, comp_rules)
    _attach_intros_and_spec_def_anchors(slots, units_by_id, comp_rules)
    _promote_one_line_algorithms(slots, units_by_id, comp_rules, raw_bytes=raw_bytes)

    kind_counts: Counter = Counter()
    algo_units: Set[str] = set()
    slot_anchors_total = 0
    for sl in slots:
        if not sl.get("unit_id"):
            sl["unit_id"] = f"prose_{sl.get('chapter') or '0000'}"
        uk = sl.get("unit_kind") or "prose"
        kind_counts[uk] += 1
        if uk == "algorithm":
            algo_units.add(sl["unit_id"])
        slot_anchors_total += len(sl.get("anchors") or [])

    units_out: List[Dict[str, Any]] = []
    if units_by_id is not None:
        for u in units_by_id.values():
            if u["slots_count"] <= 0 or u["slot_ord_start"] <= 0:
                continue
            puid = u["parent_unit_id"]
            if puid in uid_renames:
                u["parent_unit_id"] = uid_renames[puid]
            s_idx = u["slot_ord_start"] - 1
            if 0 <= s_idx < len(slots):
                u["chapter"] = str(slots[s_idx].get("chapter") or "")
            units_out.append(u)
        units_out.sort(key=lambda x: (x["slot_ord_start"], x["depth"], x["unit_id"]))

    return {
        "algorithm_units_count": len(algo_units),
        "units_count": len(units_out),
        "slot_anchors_count": slot_anchors_total,
        "unit_kind_breakdown": dict(kind_counts.most_common()),
        "units": units_out,
    }


@dataclass
class _InlineNode:
    kind: str  # "TEXT" | "TAG" | "VOID"
    byte_start: int
    byte_end: int = -1
    tag: str = ""
    open_len: int = 0
    close_len: int = 0
    attrs: Dict[str, str] = field(default_factory=dict)
    children: List["_InlineNode"] = field(default_factory=list)


def _node_has_visible_payload(node: _InlineNode, data: bytes) -> bool:
    if node.kind == "TEXT":
        return _has_non_ws_bytes(data[node.byte_start:node.byte_end])
    if node.kind == "VOID":
        return node.tag == "img"
    return any(_node_has_visible_payload(ch, data) for ch in node.children)


def _trim_edge_nodes(roots: List[_InlineNode], data: bytes) -> List[_InlineNode]:
    """Удаляет крайние пробельные TEXT и пустые декоративные ноды (e.g. a.self-link)."""
    left = 0
    right = len(roots)
    while left < right and not _node_has_visible_payload(roots[left], data):
        left += 1
    while right > left and not _node_has_visible_payload(roots[right - 1], data):
        right -= 1
    trimmed = roots[left:right]
    if not trimmed:
        return []

    first = trimmed[0]
    if first.kind == "TEXT":
        s = first.byte_start
        while s < first.byte_end and data[s] in WS_BYTES:
            s += 1
        first.byte_start = s

    last = trimmed[-1]
    if last.kind == "TEXT":
        e = last.byte_end
        while e > last.byte_start and data[e - 1] in WS_BYTES:
            e -= 1
        last.byte_end = e

    return [nd for nd in trimmed if not (nd.kind == "TEXT" and nd.byte_start >= nd.byte_end)]


def _tag_to_marker_kind(tag: str) -> str:
    if tag in MARKER_KIND_L:
        return "L"
    if tag in MARKER_KIND_C:
        return "C"
    return "E"


def _compute_jargon_key(tag: str, attrs: Dict[str, str]) -> str:
    if tag == "a":
        href = attrs.get("href", "").strip()
        if href:
            return f"href:{href}"
        xi = attrs.get("data-x-internal", "").strip()
        if xi:
            return f"x:{xi}"
        aid = attrs.get("id", "").strip()
        if aid:
            return f"a_id:{aid}"
        return "a_bare"
    if tag == "dfn":
        did = attrs.get("id", "").strip()
        if did:
            return f"dfn:{did}"
        dt = attrs.get("data-dfn-type", "").strip()
        df = attrs.get("data-dfn-for", "").strip()
        if dt or df:
            return f"dfn_meta:{dt}|{df}"
        return "dfn_bare"
    return ""


def _collect_contiguous_spans(nodes: List[_InlineNode], out: List[Tuple[int, int]]) -> None:
    """Собирает все элементарные байтовые интервалы инлайн-дерева в порядке обхода."""
    for nd in nodes:
        if nd.kind == "TEXT" or nd.kind == "VOID":
            if nd.byte_end > nd.byte_start:
                out.append((nd.byte_start, nd.byte_end))
        else:
            out.append((nd.byte_start, nd.byte_start + nd.open_len))
            _collect_contiguous_spans(nd.children, out)
            out.append((nd.byte_end - nd.close_len, nd.byte_end))


def _verify_contiguous_coverage(nodes: List[_InlineNode], slot_start: int, slot_end: int) -> bool:
    """Проверяет плотное покрытие [slot_start, slot_end) без зазоров и наложений."""
    spans: List[Tuple[int, int]] = []
    _collect_contiguous_spans(nodes, spans)
    if not spans or spans[0][0] != slot_start or spans[-1][1] != slot_end:
        return False
    for idx in range(len(spans) - 1):
        if spans[idx][1] != spans[idx + 1][0]:
            return False
    return True


def _verify_orig_markers(orig: str, tokens: List[Dict[str, Any]]) -> Tuple[bool, str]:
    """Детерминированный разбор маркеров в orig без regex: баланс LIFO и 100% покрытие tokens."""
    tok_map: Dict[Tuple[str, int], str] = {}
    for t in tokens:
        tok_map[(t["kind"], t["idx"])] = t["marker"]

    stack: List[Tuple[str, int]] = []
    seen_open: Counter = Counter()
    seen_close: Counter = Counter()
    seen_void: Counter = Counter()

    i = 0
    n = len(orig)
    while i < n:
        pos = orig.find("<", i)
        if pos == -1:
            break
        gt = orig.find(">", pos + 1)
        if gt == -1:
            break
        body = orig[pos + 1:gt]
        is_close = body.startswith("/")
        is_self = (not is_close) and body.endswith("/")
        core = body[1:] if is_close else (body[:-1] if is_self else body)

        if len(core) >= 3 and core[0] in VALID_MARKER_LETTERS and core[1] == "_" and core[2:].isdigit():
            kind = core[0]
            idx = int(core[2:])
            if (kind, idx) in tok_map:
                if is_self and kind == "V":
                    seen_void[(kind, idx)] += 1
                    i = gt + 1
                    continue
                if is_close and kind in ("L", "C", "E"):
                    if not stack or stack[-1] != (kind, idx):
                        return False, f"Unbalanced close marker </{kind}_{idx}>"
                    stack.pop()
                    seen_close[(kind, idx)] += 1
                    i = gt + 1
                    continue
                if (not is_close) and (not is_self) and kind in ("L", "C", "E"):
                    stack.append((kind, idx))
                    seen_open[(kind, idx)] += 1
                    i = gt + 1
                    continue
        i = pos + 1

    if stack:
        return False, f"Unclosed markers left on stack: {stack}"
    for t in tokens:
        key = (t["kind"], t["idx"])
        if t["kind"] == "V":
            if seen_void[key] != 1:
                return False, f"Void marker count mismatch for {t['marker']}: {seen_void[key]}"
        else:
            if seen_open[key] != 1 or seen_close[key] != 1:
                return False, f"Paired marker mismatch for {t['marker']}: open={seen_open[key]} close={seen_close[key]}"
    return True, ""


def _strip_markers_to_plain(orig: str, tokens: List[Dict[str, Any]]) -> str:
    """Снимает из orig известные маркеры <X_k>, </X_k>, <V_k/> для сверки текста с Оракулом."""
    known = {(t["kind"], t["idx"]): t["tag"] for t in tokens}
    parts: List[str] = []
    i = 0
    n = len(orig)
    while i < n:
        pos = orig.find("<", i)
        if pos == -1:
            parts.append(orig[i:])
            break
        parts.append(orig[i:pos])
        gt = orig.find(">", pos + 1)
        if gt == -1:
            parts.append(orig[pos:])
            break
        body = orig[pos + 1:gt]
        is_close = body.startswith("/")
        is_self = (not is_close) and body.endswith("/")
        core = body[1:] if is_close else (body[:-1] if is_self else body)
        if len(core) >= 3 and core[0] in VALID_MARKER_LETTERS and core[1] == "_" and core[2:].isdigit():
            key = (core[0], int(core[2:]))
            if key in known and ((is_self and core[0] == "V") or ((not is_self) and core[0] != "V")):
                if is_self and known[key] in ("br", "wbr"):
                    parts.append("\n")
                i = gt + 1
                continue
        parts.append("<")
        i = pos + 1
    return "".join(parts)


def _emit_slot_payload(
    roots: List[_InlineNode],
    data: bytes,
    in_pre: bool,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Строит (orig, tokens) из проверенного инлайн-дерева."""
    orig_parts: List[str] = []
    tokens: List[Dict[str, Any]] = []

    def _walk(nodes: List[_InlineNode], parent_tok: Optional[Dict[str, Any]]) -> None:
        in_wrap = parent_tok is not None
        for nd in nodes:
            if nd.kind == "TEXT":
                raw_txt = html.unescape(data[nd.byte_start:nd.byte_end].decode("utf-8", errors="replace"))
                orig_parts.append(raw_txt if in_pre else _collapse_ws_preserve_edges(raw_txt))
            elif nd.kind == "VOID":
                tidx = len(tokens)
                marker = f"V_{tidx}"
                tokens.append({
                    "idx": tidx,
                    "marker": marker,
                    "kind": "V",
                    "tag": nd.tag,
                    "byte_start": nd.byte_start,
                    "byte_end": nd.byte_end,
                    "open_bytes_len": nd.open_len,
                    "close_bytes_len": 0,
                    "has_transparent_c": False,
                    "jargon_key": "",
                })
                orig_parts.append(f"<{marker}/>")
            else:
                if nd.tag == "c-" and (in_wrap or in_pre):
                    if parent_tok is not None:
                        parent_tok["has_transparent_c"] = True
                    _walk(nd.children, parent_tok)
                    continue
                kind = _tag_to_marker_kind(nd.tag)
                tidx = len(tokens)
                marker = f"{kind}_{tidx}"
                tok_rec: Dict[str, Any] = {
                    "idx": tidx,
                    "marker": marker,
                    "kind": kind,
                    "tag": nd.tag,
                    "byte_start": nd.byte_start,
                    "byte_end": nd.byte_end,
                    "open_bytes_len": nd.open_len,
                    "close_bytes_len": nd.close_len,
                    "has_transparent_c": False,
                    "jargon_key": _compute_jargon_key(nd.tag, nd.attrs),
                }
                tokens.append(tok_rec)
                orig_parts.append(f"<{marker}>")
                _walk(nd.children, tok_rec)
                orig_parts.append(f"</{marker}>")

    _walk(roots, None)
    raw_orig = "".join(orig_parts)
    if not in_pre:
        raw_orig = raw_orig.strip(" \t\r\n")
    return raw_orig, tokens


# ---------------------------------------------------------------------------
# Потоковый байтовый парсер HTML -> Slots
# ---------------------------------------------------------------------------

class HtmlSlotParser:
    """Байтовый стек-FSM для извлечения непересекающихся слотов из compiled HTML."""

    def __init__(
        self,
        spec_id: str,
        data: bytes,
        valid_tags: Set[str],
        void_tags: Set[str],
        taxonomy: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.spec_id = spec_id
        self.data = data
        self.n = len(data)
        self.valid_tags = valid_tags
        self.all_void_tags = void_tags | VOID_HTML_TAGS
        self.taxonomy = taxonomy if taxonomy is not None else _load_entity_taxonomy()
        self.section_container_tags: Set[str] = set(
            self.taxonomy.get("section_container_tags") or ("section",)
        )
        self.line_starts = _build_line_index(data)

        self.block_stack: List[_BlockFrame] = []
        self.inline_stack: List[_InlineNode] = []
        self.run_roots: List[_InlineNode] = []
        self.text_cursor: int = 0
        self.tr_counter: int = 0
        self.sem_counter: int = 0
        self.units_by_id: Dict[str, Dict[str, Any]] = {}

        self.slots: List[Dict[str, Any]] = []
        self.slot_tr_ids: List[int] = []
        self.slot_heading_ids: List[str] = []
        self.diagnostics: Counter = Counter()
        self.unknown_tags: Counter = Counter()
        self.orphan_closes: Counter = Counter()
        self.anomaly_samples: List[str] = []

    def _current_tr_id(self) -> int:
        for fr in reversed(self.block_stack):
            if fr.tr_id > 0:
                return fr.tr_id
            if fr.tag == "table":
                return 0
        return 0

    def _current_heading_id(self) -> str:
        for fr in reversed(self.block_stack):
            if (ROLE_MAP.get(fr.tag) == "heading" or fr.tag in self.section_container_tags) and fr.elem_id:
                return fr.elem_id
        return ""

    def _current_tr_id(self) -> int:
        for fr in reversed(self.block_stack):
            if fr.tr_id > 0:
                return fr.tr_id
            if fr.tag == "table":
                return 0
        return 0

    def _in_skip(self) -> bool:
        return bool(self.block_stack and self.block_stack[-1].skip_reason)

    def _current_skip_reason(self) -> str:
        return self.block_stack[-1].skip_reason if self.block_stack else ""

    def _current_role(self) -> str:
        for fr in self.block_stack:
            if fr.tag == "pre":
                return "pre_block"
        for fr in reversed(self.block_stack):
            if fr.tag in ROLE_MAP:
                return ROLE_MAP[fr.tag]
        return "prose_block"

    def _record_anomaly(self, code: str, pos: int, detail: str) -> None:
        self.diagnostics[code] += 1
        if len(self.anomaly_samples) < 30:
            ln = _byte_to_line(self.line_starts, pos)
            self.anomaly_samples.append(f"{code} {self.spec_id}:{ln} | {detail} | {_make_snippet(self.data, pos)}")

    def _append_inline_node(self, node: _InlineNode) -> None:
        if self.inline_stack:
            self.inline_stack[-1].children.append(node)
        else:
            self.run_roots.append(node)

    def _append_text(self, seg_end: int) -> None:
        if self._in_skip() or not self.block_stack:
            if seg_end > self.text_cursor and _has_non_ws_bytes(self.data[self.text_cursor:seg_end]):
                if not self.block_stack:
                    self._record_anomaly("ROOT_TEXT_OUTSIDE_BODY", self.text_cursor, f"bytes={seg_end - self.text_cursor}")
            self.text_cursor = seg_end
            return
        if seg_end > self.text_cursor:
            self._append_inline_node(_InlineNode(kind="TEXT", byte_start=self.text_cursor, byte_end=seg_end))
        self.text_cursor = seg_end

    def _unwind_unclosed_inlines(self, stop_idx: int) -> None:
        """Превращает незакрытые inline-теги выше stop_idx в одиночные <V_k/> с сохранением детей."""
        while len(self.inline_stack) > stop_idx:
            unclosed = self.inline_stack.pop()
            self._record_anomaly("UNCLOSED_INLINE", unclosed.byte_start, f"<{unclosed.tag}>")
            parent_list = self.inline_stack[-1].children if self.inline_stack else self.run_roots
            # unclosed стоит последним в parent_list; заменяем его на VOID(open_tag) + children
            void_open = _InlineNode(
                kind="VOID",
                tag=unclosed.tag,
                byte_start=unclosed.byte_start,
                byte_end=unclosed.byte_start + unclosed.open_len,
                open_len=unclosed.open_len,
                close_len=0,
                attrs=unclosed.attrs,
            )
            idx_in_parent = len(parent_list) - 1
            if idx_in_parent >= 0 and parent_list[idx_in_parent] is unclosed:
                parent_list.pop()
            parent_list.append(void_open)
            parent_list.extend(unclosed.children)

    def _register_unit(self, sem_kind: str, raw_cls: str, elem_id: str) -> Tuple[int, str]:
        """Создаёт узел дерева units с точным parent_unit_id и depth по текущему block_stack."""
        self.sem_counter += 1
        sem_uid = self.sem_counter
        prefixes = self.taxonomy.get("unit_id_prefixes") or {}
        pref = prefixes.get(sem_kind, sem_kind[:4] or "unit")
        uid = f"{pref}_{sem_uid:05d}"
        parent_uid = ""
        parent_depth = 0
        for fr in reversed(self.block_stack):
            if fr.unit_str_id and fr.unit_str_id in self.units_by_id:
                parent_uid = fr.unit_str_id
                parent_depth = int(self.units_by_id[parent_uid]["depth"])
                break
        self.units_by_id[uid] = {
            "unit_id": uid,
            "parent_unit_id": parent_uid,
            "depth": parent_depth + 1 if parent_uid else 1,
            "chapter": "",
            "entity_type": sem_kind,
            "raw_class": raw_cls,
            "anchor_frag": elem_id,
            "slot_ord_start": 0,
            "slot_ord_end": 0,
            "slots_count": 0,
        }
        return sem_uid, uid

    def _resolve_slot_unit(self, role: str, slot_idx: int) -> Tuple[str, str, int]:
        """Определяет (unit_kind, unit_id, list_depth) по ближайшему листовому узлу дерева в block_stack."""
        list_depth = sum(1 for fr in self.block_stack if fr.tag in ("ol", "ul"))
        if role == "heading":
            return "heading", f"hdr_{slot_idx:05d}", list_depth
        if role == "pre_block":
            for fr in reversed(self.block_stack):
                if fr.tag == "pre" and fr.sem_kind and fr.unit_str_id:
                    return fr.sem_kind, fr.unit_str_id, list_depth
            return "pre", f"pre_{slot_idx:05d}", list_depth

        for fr in reversed(self.block_stack):
            if fr.sem_kind and fr.unit_str_id:
                out_kind = "ol_list" if fr.sem_kind == "ol" else ("list" if fr.sem_kind == "ul" else fr.sem_kind)
                return out_kind, fr.unit_str_id, list_depth
        return "prose", "", list_depth

    def _emit_slot_from_roots(self, roots: List[_InlineNode]) -> None:
        trimmed = _trim_edge_nodes(roots, self.data)
        if not trimmed:
            return

        slot_start = trimmed[0].byte_start
        slot_end = trimmed[-1].byte_end
        if slot_end <= slot_start:
            return

        if not _verify_contiguous_coverage(trimmed, slot_start, slot_end):
            self._record_anomaly("COVERAGE_GAP_IN_SLOT", slot_start, f"[{slot_start}:{slot_end}]")

        role = self._current_role()
        in_pre = (role == "pre_block")
        orig, tokens = _emit_slot_payload(trimmed, self.data, in_pre)
        if not orig or (not _has_non_ws_bytes(orig.encode("utf-8"))):
            return

        ok_m, m_err = _verify_orig_markers(orig, tokens)
        if not ok_m:
            self._record_anomaly("MARKER_BALANCE_ERROR", slot_start, m_err)

        slot_idx = len(self.slots) + 1
        line_s = _byte_to_line(self.line_starts, slot_start)
        line_e = _byte_to_line(self.line_starts, max(slot_start, slot_end - 1))
        unit_kind, unit_id, list_depth = self._resolve_slot_unit(role, slot_idx)

        # Обновляем диапазоны slot_ord_start/end всех активных юнитов-предков в дереве units
        for fr in self.block_stack:
            if fr.unit_str_id and fr.unit_str_id in self.units_by_id:
                u = self.units_by_id[fr.unit_str_id]
                if u["slot_ord_start"] == 0:
                    u["slot_ord_start"] = slot_idx
                u["slot_ord_end"] = slot_idx
                u["slots_count"] += 1

        # Собираем снайперские якоря слота (инлайн <dfn/a/span id=...> из дерева trimmed + ещё не занятые block elem_id)
        slot_anchors: List[Dict[str, str]] = []
        seen_frags: Set[str] = set()
        walk_stack: List[_InlineNode] = list(reversed(trimmed))
        while walk_stack:
            nd = walk_stack.pop()
            if nd.kind == "TAG":
                t_id = str(nd.attrs.get("id") or "").strip()
                if t_id and t_id not in seen_frags:
                    seen_frags.add(t_id)
                    slot_anchors.append({"frag": t_id, "owner_kind": nd.tag})
                if nd.children:
                    walk_stack.extend(reversed(nd.children))
        for fr in reversed(self.block_stack):
            if fr.elem_id and not fr.elem_id_claimed:
                fr.elem_id_claimed = True
                if fr.elem_id not in seen_frags:
                    seen_frags.add(fr.elem_id)
                    if ROLE_MAP.get(fr.tag) == "heading":
                        okind = "heading"
                    elif fr.tag in self.section_container_tags:
                        okind = "section"
                    elif fr.tag == "pre" and fr.sem_kind:
                        okind = f"pre.{fr.sem_kind}"
                    else:
                        okind = fr.tag
                    slot_anchors.append({"frag": fr.elem_id, "owner_kind": okind})

        slot_obj: Dict[str, Any] = {
            "id": f"s_{slot_idx:06d}",
            "chapter": "",
            "role": role,
            "unit_kind": unit_kind,
            "unit_id": unit_id,
            "list_depth": list_depth,
            "translatable": not in_pre,
            "line_start": line_s,
            "line_end": line_e,
            "byte_start": slot_start,
            "byte_end": slot_end,
            "orig": orig,
            "tokens_count": len(tokens),
            "tokens": tokens,
        }
        if slot_anchors:
            slot_obj["anchors"] = slot_anchors
        self.slots.append(slot_obj)
        self.slot_tr_ids.append(self._current_tr_id())
        self.slot_heading_ids.append(self._current_heading_id() if role == "heading" else "")

    def _promote_transparent_inlines_before_block(self) -> None:
        """Повышает HTML5 transparent-контейнеры (ins/del/a/object) в block_stack при встрече блока."""
        while self.inline_stack and self.inline_stack[0].tag in TRANSPARENT_CONTAINER_TAGS:
            trans_node = self.inline_stack.pop(0)
            if len(self.run_roots) > 1 and self.run_roots[-1] is trans_node:
                self._emit_slot_from_roots(self.run_roots[:-1])
            self.run_roots = list(trans_node.children)
            _apply_implicit_close_on_open(self.block_stack, trans_node.tag)
            self.block_stack.append(_BlockFrame(
                tag=trans_node.tag,
                byte_start=trans_node.byte_start,
                skip_reason=self._current_skip_reason(),
            ))

    def _flush_run(self, boundary_pos: int) -> None:
        if self.inline_stack:
            self._unwind_unclosed_inlines(0)
        if not self.run_roots:
            return
        roots = self.run_roots
        self.run_roots = []
        self._emit_slot_from_roots(roots)

    def _detect_block_skip_and_id(self, name: str, header_slice: bytes) -> Tuple[str, str]:
        """Определяет флаг пропуска паблишерского обвеса и id любого не-скипаемого контейнера."""
        if name in HARD_SKIP_CONTAINERS:
            return name, ""
        if name in ("nav", "ol", "ul"):
            attrs = _extract_attrs_subset(header_slice, frozenset({"id", "class"}))
            if attrs.get("id", "") == "toc" or "toc" in attrs.get("class", "").split():
                return f"{name}.toc" if name != "nav" else "nav#toc", ""
            return "", attrs.get("id", "").strip()
        if name == "details":
            attrs = _extract_attrs_subset(header_slice, frozenset({"id", "class"}))
            if "wpt-tests-block" in attrs.get("class", "").split():
                return "details.wpt-tests-block", ""
            return "", attrs.get("id", "").strip()
        if name == "div":
            attrs = _extract_attrs_subset(header_slice, frozenset({"id", "class"}))
            classes = attrs.get("class", "").split()
            if "mdn-anno" in classes:
                return "div.mdn-anno", ""
            if "dfn-panel" in classes:
                return "div.dfn-panel", ""
            if "toc" in classes:
                return "div.toc", ""
            return "", attrs.get("id", "").strip()
        if name == "aside":
            attrs = _extract_attrs_subset(header_slice, frozenset({"id", "class"}))
            if "mdn" in attrs.get("class", "").split():
                return "aside.mdn", ""
            return "", attrs.get("id", "").strip()
        if b"id" in header_slice.lower():
            attrs = _extract_attrs_subset(header_slice, frozenset({"id"}))
            return "", attrs.get("id", "").strip()
        return "", ""

    def _handle_open_tag(self, name: str, pos: int, tag_end: int, has_slash: bool) -> int:
        if name in RAW_TEXT_SKIP_TAGS:
            self._append_text(pos)
            self._promote_transparent_inlines_before_block()
            self._flush_run(pos)
            close_pat = f"</{name}".encode("ascii")
            end_raw = self.data.lower().find(close_pat, tag_end)
            if end_raw != -1:
                gt_close = self.data.find(b">", end_raw + len(close_pat))
                nxt = (gt_close + 1) if gt_close != -1 else self.n
            else:
                self._record_anomaly("UNCLOSED_RAW_TAG", pos, f"<{name}>")
                nxt = self.n
            self.text_cursor = nxt
            return nxt

        self._append_text(pos)

        if self._in_skip():
            is_void = (name in self.all_void_tags) or (has_slash and name in SELF_CLOSING_FOREIGN_TAGS)
            if not is_void:
                _apply_implicit_close_on_open(self.block_stack, name)
                self.block_stack.append(_BlockFrame(tag=name, byte_start=pos, skip_reason=self._current_skip_reason()))
            self.text_cursor = tag_end
            return tag_end

        if name in INLINE_VOID_TAGS:
            self._append_inline_node(_InlineNode(
                kind="VOID",
                tag=name,
                byte_start=pos,
                byte_end=tag_end,
                open_len=tag_end - pos,
                close_len=0,
            ))
            self.text_cursor = tag_end
            return tag_end

        if name in INLINE_CONTAINER_TAGS:
            attrs: Dict[str, str] = {}
            header_in = self.data[pos + 1 + len(name):tag_end - 1]
            if name in ("a", "dfn"):
                wanted = frozenset({"href", "id", "data-x-internal", "data-dfn-type", "data-dfn-for"})
                attrs = _extract_attrs_subset(header_in, wanted)
            elif name == "span" and b"id" in header_in.lower():
                attrs = _extract_attrs_subset(header_in, frozenset({"id"}))
            elif name == "code" and b"class" in header_in.lower():
                # Wattsi: <pre><code class="idl|html|js"> -> классифицируем родительский <pre> без текстовых эвристик
                pre_map = self.taxonomy.get("pre_child_code_map") or {}
                if pre_map and any(fr.tag == "pre" for fr in self.block_stack):
                    c_attrs = _extract_attrs_subset(header_in, frozenset({"class"}))
                    for c_tok in c_attrs.get("class", "").lower().split():
                        mapped = pre_map.get(c_tok)
                        if mapped:
                            for fr in reversed(self.block_stack):
                                if fr.tag == "pre":
                                    if not fr.sem_kind:
                                        fr.sem_kind = mapped
                                        fr.sem_raw_class = f"code.{c_tok}"
                                        fr.sem_uid, fr.unit_str_id = self._register_unit(mapped, fr.sem_raw_class, fr.elem_id)
                                    break
                            break
            node = _InlineNode(
                kind="TAG",
                tag=name,
                byte_start=pos,
                open_len=tag_end - pos,
                attrs=attrs,
            )
            self._append_inline_node(node)
            self.inline_stack.append(node)
            self.text_cursor = tag_end
            return tag_end

        self._promote_transparent_inlines_before_block()
        self._flush_run(pos)
        _apply_implicit_close_on_open(self.block_stack, name)
        is_void = (name in self.all_void_tags) or (has_slash and name in SELF_CLOSING_FOREIGN_TAGS)
        if not is_void:
            header_slice = self.data[pos + 1 + len(name):tag_end - 1]
            skip_r, elem_id = self._detect_block_skip_and_id(name, header_slice)
            tr_id = 0
            sem_kind = ""
            sem_uid = 0
            sem_raw_class = ""
            unit_str_id = ""
            if not skip_r:
                if name == "tr":
                    self.tr_counter += 1
                    tr_id = self.tr_counter
                sem_kind, sem_raw_class = _detect_block_semantics(name, header_slice, self.taxonomy)
                if sem_kind:
                    sem_uid, unit_str_id = self._register_unit(sem_kind, sem_raw_class, elem_id)
            self.block_stack.append(
                _BlockFrame(
                    tag=name,
                    byte_start=pos,
                    skip_reason=skip_r,
                    tr_id=tr_id,
                    elem_id=elem_id,
                    sem_kind=sem_kind,
                    sem_uid=sem_uid,
                    sem_raw_class=sem_raw_class,
                    unit_str_id=unit_str_id,
                )
            )
        self.text_cursor = tag_end
        return tag_end

    def _handle_close_tag(self, name: str, pos: int, tag_end: int) -> int:
        self._append_text(pos)

        if (not self._in_skip()) and self.inline_stack:
            idx = len(self.inline_stack) - 1
            while idx >= 0 and self.inline_stack[idx].tag != name:
                idx -= 1
            if idx >= 0:
                if idx < len(self.inline_stack) - 1:
                    self._unwind_unclosed_inlines(idx + 1)
                nd = self.inline_stack.pop()
                nd.byte_end = tag_end
                nd.close_len = tag_end - pos
                self.text_cursor = tag_end
                return tag_end

        # Ищем в block_stack
        b_idx = len(self.block_stack) - 1
        while b_idx >= 0 and self.block_stack[b_idx].tag != name:
            b_idx -= 1

        if b_idx >= 0:
            if not self._in_skip():
                self._promote_transparent_inlines_before_block()
                self._flush_run(pos)
            del self.block_stack[b_idx:]
        else:
            self.orphan_closes[name] += 1
            self._record_anomaly("ORPHAN_CLOSE", pos, f"</{name}>")

        self.text_cursor = tag_end
        return tag_end

    def _parse_bang_or_pi(self, pos: int, b1: int) -> int:
        if b1 == 33:
            if self.data[pos + 2:pos + 4] == b"--":
                end_c = self.data.find(b"-->", pos + 4)
                nxt = (end_c + 3) if end_c != -1 else self.n
                self._append_text(pos)
                if (not self._in_skip()) and self.block_stack and (self.inline_stack or self.run_roots):
                    self._append_inline_node(_InlineNode(
                        kind="VOID", tag="!--", byte_start=pos, byte_end=nxt, open_len=nxt - pos, close_len=0
                    ))
                self.text_cursor = nxt
                return nxt
            end_b = self.data.find(b">", pos + 2)
            if end_b != -1:
                self._append_text(pos)
                self.text_cursor = end_b + 1
                return end_b + 1
            return pos + 1
        end_p = self.data.find(b">", pos + 2)
        if end_p != -1:
            self._append_text(pos)
            self.text_cursor = end_p + 1
            return end_p + 1
        return pos + 1

    def _parse_close_at(self, pos: int) -> int:
        j = pos + 2
        if j < self.n and _is_alpha(self.data[j]):
            k = j + 1
            while k < self.n and _is_name_cont(self.data[k]):
                k += 1
            m = k
            while m < self.n and self.data[m] in WS_BYTES:
                m += 1
            if m < self.n and self.data[m] == 62:
                name = self.data[j:k].decode("ascii", errors="replace").lower()
                if name in self.valid_tags:
                    return self._handle_close_tag(name, pos, m + 1)
                self.unknown_tags[name] += 1
        return pos + 2

    def _parse_open_at(self, pos: int) -> int:
        k = pos + 2
        while k < self.n and _is_name_cont(self.data[k]):
            k += 1
        if k < self.n and _is_name_delim(self.data[k]):
            name = self.data[pos + 1:k].decode("ascii", errors="replace").lower()
            if name in self.valid_tags:
                gt_pos, has_slash = _find_header_end(self.data, k, 262144)
                if gt_pos != -1:
                    return self._handle_open_tag(name, pos, gt_pos + 1, has_slash)
            else:
                self.unknown_tags[name] += 1
        return pos + 1

    def parse(self) -> None:
        i = 0
        while i < self.n:
            pos = self.data.find(b"<", i)
            if pos == -1 or pos + 1 >= self.n:
                self._append_text(self.n)
                break
            b1 = self.data[pos + 1]
            if b1 in (33, 63):
                i = self._parse_bang_or_pi(pos, b1)
            elif b1 == 47:
                i = self._parse_close_at(pos)
            elif _is_alpha(b1):
                i = self._parse_open_at(pos)
            else:
                i = pos + 1
        self._flush_run(self.n)


# ---------------------------------------------------------------------------
# Интеграционная верификация: Identity Splice + Главы + Сверка с Оракулом
# ---------------------------------------------------------------------------

def _slice_has_block_tag(seg: bytes, block_tags: Set[str]) -> bool:
    """Независимый второй контур: проверяет отсутствие блочных HTML-тегов в байтах слота."""
    i = 0
    m = len(seg)
    while i < m:
        p = seg.find(b"<", i)
        if p == -1 or p + 1 >= m:
            break
        b1 = seg[p + 1]
        if b1 == 33 and seg[p + 2:p + 4] == b"--":
            end_c = seg.find(b"-->", p + 4)
            i = (end_c + 3) if end_c != -1 else m
            continue
        is_close = (b1 == 47)
        j = p + 2 if is_close else p + 1
        if j < m and _is_alpha(seg[j]):
            k = j + 1
            while k < m and _is_name_cont(seg[k]):
                k += 1
            if k < m and (seg[k] in WS_BYTES or seg[k] in (62, 47)):
                tname = seg[j:k].decode("ascii", errors="replace").lower()
                if tname in block_tags and tname not in INLINE_VOID_TAGS:
                    return True
                if not is_close:
                    gt, _ = _find_header_end(seg, k, 262144)
                    if gt != -1:
                        i = gt + 1
                        continue
        i = p + 1
    return False


def _verify_identity_splice(
    data: bytes,
    orig_sha256: str,
    slots: List[Dict[str, Any]],
    block_tags: Set[str],
    valid_tags: Set[str],
) -> Dict[str, Any]:
    """Проверяет непересечение слотов, отсутствие блок-тегов внутри слотов и Identity Splice SHA256."""
    overlaps = 0
    block_inside = 0
    cursor = 0
    chunks: List[bytes] = []

    for sl in slots:
        bs = sl["byte_start"]
        be = sl["byte_end"]
        if bs < cursor or be <= bs or be > len(data):
            overlaps += 1
            continue
        if _slice_has_block_tag(data[bs:be], block_tags):
            block_inside += 1
        for tok in sl["tokens"]:
            if tok["tag"] in block_tags and tok["tag"] not in INLINE_VOID_TAGS:
                block_inside += 1
        chunks.append(data[cursor:bs])
        chunks.append(data[bs:be])
        cursor = be

    chunks.append(data[cursor:])
    rebuilt = b"".join(chunks)
    rebuilt_sha = hashlib.sha256(rebuilt).hexdigest()
    return {
        "sha256_match": (rebuilt_sha == orig_sha256) and (len(rebuilt) == len(data)),
        "rebuilt_sha256": rebuilt_sha,
        "overlap_errors": overlaps,
        "block_inside_slot_errors": block_inside,
    }


def _resolve_oracle_index_path(spec_id: str, manifest_info: Dict[str, Any], oracle_root: str) -> str:
    cand_manifest = manifest_info.get("paths", {}).get("oracle_index", "")
    if cand_manifest:
        abs_m = cand_manifest if os.path.isabs(cand_manifest) else os.path.join(_ROOT_DIR, cand_manifest)
        if os.path.isfile(abs_m):
            return abs_m
    cand_local = os.path.join(oracle_root, spec_id, "chapters", "master_index.json")
    if os.path.isfile(cand_local):
        return cand_local
    cand_legacy = os.path.join(oracle_root, spec_id, "oracles", "all", "chapters", "master_index.json")
    return cand_legacy


def _alnum_key(text: str) -> str:
    """Оставляет только слова из букв и цифр (a-z0-9) для устойчивого сопоставления заголовков."""
    norm = _normalize_typography(html.unescape(text)).lower()
    words: List[str] = []
    cur: List[str] = []
    for ch in norm:
        if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            cur.append(ch)
        elif cur:
            words.append("".join(cur))
            cur = []
    if cur:
        words.append("".join(cur))
    return " ".join(words)


def _strip_leading_secno_key(text: str) -> str:
    """Снимает ведущий номер секции (e.g. '1.10.3 ') перед _alnum_key."""
    s = html.unescape(text).lstrip(" \t\r\n")
    sp = 0
    while sp < len(s) and s[sp] not in (" ", "\t", "\r", "\n"):
        sp += 1
    first = s[:sp]
    if first and any("0" <= c <= "9" for c in first) and all(("0" <= c <= "9") or c == "." for c in first):
        return _alnum_key(s[sp:])
    return _alnum_key(s)


def _compute_lis_indices(values: List[int]) -> List[int]:
    """Возвращает индексы элементов строго возрастающей подпоследовательности (LIS) за O(N log N)."""
    if not values:
        return []
    tails: List[int] = []
    tail_idx: List[int] = []
    prev = [-1] * len(values)
    for i, val in enumerate(values):
        pos = bisect_left(tails, val)
        if pos == len(tails):
            tails.append(val)
            tail_idx.append(i)
        else:
            tails[pos] = val
            tail_idx[pos] = i
        if pos > 0:
            prev[i] = tail_idx[pos - 1]
    res: List[int] = []
    cur = tail_idx[-1]
    while cur != -1:
        res.append(cur)
        cur = prev[cur]
    res.reverse()
    return res


def _collect_heading_slots(slots: List[Dict[str, Any]], slot_heading_ids: List[str], min_ls: int) -> Tuple[List[Tuple[int, int, str, str, str]], List[int]]:
    h_slots: List[Tuple[int, int, str, str, str]] = []
    h_lines: List[int] = []
    for s_idx, sl in enumerate(slots):
        if sl["role"] != "heading" or sl["line_start"] < max(1, min_ls - 2):
            continue
        plain = _strip_markers_to_plain(sl["orig"], sl["tokens"])
        hid = slot_heading_ids[s_idx] if s_idx < len(slot_heading_ids) else ""
        h_slots.append((s_idx, sl["line_start"], hid, _strip_leading_secno_key(plain), _alnum_key(plain)))
        h_lines.append(sl["line_start"])
    return h_slots, h_lines


def _relocate_chapters_by_headings(
    slots: List[Dict[str, Any]],
    ch_entries: List[Tuple[int, int, str, Dict[str, Any]]],
    slot_heading_ids: List[str],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Монотонное выравнивание глав при дублях/перекрытиях html_line_start в master_index.json."""
    min_ls = min((ls for ls, _le, _cn, _m in ch_entries if ls > 0), default=1)
    h_slots, h_lines = _collect_heading_slots(slots, slot_heading_ids, min_ls)

    ls_freq = Counter(ls for ls, _le, _cn, _m in ch_entries if ls > 0)
    cand_k = [k for k, (ls, _le, _cn, _m) in enumerate(ch_entries) if ls > 0 and ls_freq[ls] == 1]
    lis_rel = _compute_lis_indices([ch_entries[k][0] for k in cand_k])
    lis_k = [cand_k[r] for r in lis_rel]

    ch_keys = [_alnum_key(str(m.get("title") or cn)) for _ls, _le, cn, m in ch_entries]
    ch_sem_ids = [str(m.get("semantic_id") or "") for _ls, _le, _cn, m in ch_entries]

    anchors: List[Tuple[int, int]] = []
    last_p = -1
    for k in lis_k:
        ls = ch_entries[k][0]
        sem_id = ch_sem_ids[k]
        ckey = ch_keys[k]
        p_start = max(last_p + 1, bisect_left(h_lines, ls - 3))
        for p in range(p_start, len(h_slots)):
            if h_slots[p][1] > ls + 3:
                break
            _si, _ln, hid, k_strip, k_raw = h_slots[p]
            if (sem_id and hid == sem_id) or (ckey and (k_strip == ckey or k_raw == ckey)):
                anchors.append((k, p))
                last_p = p
                break

    ch_to_p: List[Optional[int]] = [None] * len(ch_entries)
    for k, p in anchors:
        ch_to_p[k] = p

    seg_bounds: List[Tuple[int, int, int, int]] = []
    prev_k, prev_p = -1, -1
    for ak, ap in anchors:
        seg_bounds.append((prev_k, prev_p, ak, ap))
        prev_k, prev_p = ak, ap
    seg_bounds.append((prev_k, prev_p, len(ch_entries), len(h_slots)))

    for k_left, p_left, k_right, p_right in seg_bounds:
        cursor = p_left + 1
        for k in range(k_left + 1, k_right):
            ckey = ch_keys[k]
            sem_id = ch_sem_ids[k]
            matched_p = -1
            if ckey:
                for p in range(cursor, p_right):
                    if h_slots[p][3] == ckey or h_slots[p][4] == ckey:
                        matched_p = p
                        break
            if matched_p == -1 and sem_id:
                for p in range(cursor, p_right):
                    if h_slots[p][2] == sem_id:
                        matched_p = p
                        break
            if matched_p != -1:
                ch_to_p[k] = matched_p
                cursor = matched_p + 1

    located = [(k, ch_to_p[k]) for k in range(len(ch_entries)) if ch_to_p[k] is not None]
    unlocated = [ch_entries[k][2] for k in range(len(ch_entries)) if ch_to_p[k] is None]
    anchor_set = {k for k, _ in anchors}
    relocated_cnt = sum(1 for k, _ in located if k not in anchor_set)

    ch_counts: Counter = Counter()
    ch_max_line: Dict[str, int] = {}
    if located:
        first_slot = h_slots[located[0][1]][0]  # type: ignore[index]
        for idx in range(0, first_slot):
            slots[idx]["chapter"] = "0000_preamble"
            ch_counts["0000_preamble"] += 1
        for m in range(len(located)):
            k = located[m][0]
            p = located[m][1]
            s_beg = h_slots[p][0]  # type: ignore[index]
            s_end = h_slots[located[m + 1][1]][0] if (m + 1 < len(located)) else len(slots)  # type: ignore[index]
            ch_num = ch_entries[k][2]
            ora_le = ch_entries[k][1]
            is_last = (m == len(located) - 1)
            use_post_cut = is_last and (s_beg < len(slots)) and (ora_le >= slots[s_beg]["line_start"])
            for idx in range(s_beg, s_end):
                if use_post_cut and slots[idx]["line_start"] > ora_le + 2:
                    slots[idx]["chapter"] = "9999_post"
                    ch_counts["9999_post"] += 1
                else:
                    slots[idx]["chapter"] = ch_num
                    ch_counts[ch_num] += 1
                    ch_max_line[ch_num] = max(ch_max_line.get(ch_num, 0), slots[idx]["line_end"])
    else:
        for sl in slots:
            sl["chapter"] = "0000_unmapped"
            ch_counts["0000_unmapped"] += 1

    chapters_out: Dict[str, Dict[str, Any]] = {}
    if ch_counts.get("0000_preamble", 0) > 0:
        chapters_out["0000_preamble"] = {
            "chapter": "0000_preamble",
            "semantic_id": "preamble",
            "title": "Document Preamble",
            "line_start": 1,
            "line_end": max(1, min_ls - 1),
            "slots_count": ch_counts["0000_preamble"],
        }
    for idx_k, (ls, _le, ch_num, meta) in enumerate(ch_entries):
        p_opt = ch_to_p[idx_k]
        real_ls = h_slots[p_opt][1] if p_opt is not None else max(1, ls)
        real_le = max(real_ls, ch_max_line.get(ch_num, real_ls))
        chapters_out[ch_num] = {
            "chapter": ch_num,
            "semantic_id": str(meta.get("semantic_id") or f"ch_{ch_num}"),
            "title": str(meta.get("title") or ch_num),
            "line_start": real_ls,
            "line_end": real_le,
            "slots_count": ch_counts[ch_num],
        }
    if ch_counts.get("9999_post", 0) > 0:
        chapters_out["9999_post"] = {
            "chapter": "9999_post",
            "semantic_id": "post",
            "title": "Post Chapters",
            "line_start": max(1, ch_entries[-1][1] + 1 if ch_entries else 1),
            "line_end": max(1, ch_entries[-1][1] + 1 if ch_entries else 1),
            "slots_count": ch_counts["9999_post"],
        }
    return chapters_out, {
        "mode": "monotonic_heading_align",
        "anchors_confirmed": len(anchors),
        "relocated_chapters": relocated_cnt,
        "unlocated_chapters": unlocated,
        "chapter_overlaps_after": 0,
    }


def _assign_chapters_to_slots(
    slots: List[Dict[str, Any]],
    chapters_raw: Dict[str, Any],
    slot_heading_ids: Optional[List[str]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Привязывает слоты к главам по html_line_start..html_line_end или монотонным выравниванием при битых границах."""
    ch_entries: List[Tuple[int, int, str, Dict[str, Any]]] = []
    for ch_num, meta in sorted(
        chapters_raw.items(),
        key=lambda kv: (int(kv[1].get("section_idx", 0) or 0), kv[0]),
    ):
        ls = int(meta.get("html_line_start", 0) or 0)
        le = int(meta.get("html_line_end", 0) or 0)
        if ls > 0 and le >= ls:
            ch_entries.append((ls, le, ch_num, meta))

    raw_overlaps = 0
    for idx in range(len(ch_entries) - 1):
        if ch_entries[idx][1] >= ch_entries[idx + 1][0] or ch_entries[idx + 1][0] <= ch_entries[idx][0]:
            raw_overlaps += 1

    if raw_overlaps > 0 and ch_entries:
        chapters_out, align_diag = _relocate_chapters_by_headings(
            slots, ch_entries, slot_heading_ids or []
        )
        align_diag["raw_oracle_overlaps"] = raw_overlaps
        return chapters_out, align_diag

    parsed_ch = sorted(ch_entries, key=lambda x: (x[0], x[2]))
    starts = [c[0] for c in parsed_ch]
    ch_counts: Counter = Counter()
    first_ls = parsed_ch[0][0] if parsed_ch else 10**9
    last_le = parsed_ch[-1][1] if parsed_ch else 0

    for sl in slots:
        ln = sl["line_start"]
        if not parsed_ch:
            ch_key = "0000_unmapped"
        elif ln < first_ls:
            ch_key = "0000_preamble"
        elif ln > last_le:
            ch_key = "9999_post"
        else:
            pos = bisect_right(starts, ln) - 1
            if pos >= 0:
                ls, le, ch_num, _ = parsed_ch[pos]
                ch_key = ch_num if (ls <= ln <= le) else f"gap_after_{ch_num}"
            else:
                ch_key = "0000_preamble"
        sl["chapter"] = ch_key
        ch_counts[ch_key] += 1

    chapters_out: Dict[str, Dict[str, Any]] = {}
    if ch_counts.get("0000_preamble", 0) > 0:
        chapters_out["0000_preamble"] = {
            "chapter": "0000_preamble",
            "semantic_id": "preamble",
            "title": "Document Preamble",
            "line_start": 1,
            "line_end": max(1, first_ls - 1),
            "slots_count": ch_counts["0000_preamble"],
        }
    for ls, le, ch_num, meta in parsed_ch:
        chapters_out[ch_num] = {
            "chapter": ch_num,
            "semantic_id": str(meta.get("semantic_id") or f"ch_{ch_num}"),
            "title": str(meta.get("title") or ch_num),
            "line_start": ls,
            "line_end": le,
            "slots_count": ch_counts[ch_num],
        }
    for k, cnt in sorted(ch_counts.items()):
        if k not in chapters_out:
            chapters_out[k] = {
                "chapter": k,
                "semantic_id": k,
                "title": k,
                "line_start": 1,
                "line_end": 1,
                "slots_count": cnt,
            }
    return chapters_out, {
        "mode": "oracle_line_intervals",
        "anchors_confirmed": len(parsed_ch),
        "relocated_chapters": 0,
        "unlocated_chapters": [],
        "raw_oracle_overlaps": 0,
        "chapter_overlaps_after": 0,
    }


def _normalize_typography(s: str) -> str:
    return (
        s.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2014", "--")
        .replace("\u2013", "-")
        .replace("\u00a0", " ")
    )


def _tokenize_words(s: str) -> List[str]:
    norm = _normalize_typography(html.unescape(s)).lower()
    tokens: List[str] = []
    cur: List[str] = []
    for ch in norm:
        if "a" <= ch <= "z":
            cur.append(ch)
        elif cur:
            tokens.append("".join(cur))
            cur = []
    if cur:
        tokens.append("".join(cur))
    return tokens


def _to_little_letters_lines(text: str) -> List[str]:
    out: List[str] = []
    for raw_ln in text.splitlines():
        w = _tokenize_words(raw_ln)
        if w:
            out.append(" ".join(w))
    return out


def _filter_counter_lines(lines: List[str], rem_counts: Counter) -> List[str]:
    out: List[str] = []
    for ln in lines:
        if rem_counts[ln] > 0:
            out.append(ln)
            rem_counts[ln] -= 1
    return out


def _group_chapter_slots_for_oracle(
    ch_slots: List[Tuple[int, Dict[str, Any]]],
) -> str:
    """Склеивает ячейки одной табличной строки (tr_id > 0) в одну строку для честного noteq с Оракулом."""
    lines_buf: List[str] = []
    cur_tr = 0
    cur_row_parts: List[str] = []
    for tr_id, sl in ch_slots:
        txt = _strip_markers_to_plain(sl["orig"], sl["tokens"])
        if tr_id > 0 and tr_id == cur_tr:
            cur_row_parts.append(txt)
        else:
            if cur_row_parts:
                lines_buf.append(" ".join(cur_row_parts))
                cur_row_parts = []
            if tr_id > 0:
                cur_tr = tr_id
                cur_row_parts.append(txt)
            else:
                cur_tr = 0
                lines_buf.append(txt)
    if cur_row_parts:
        lines_buf.append(" ".join(cur_row_parts))
    return "\n".join(lines_buf)


def _compare_with_oracle(
    spec_id: str,
    slots: List[Dict[str, Any]],
    chapters_raw: Dict[str, Any],
    oracle_chapters_dir: str,
    noteq_dir: str,
    slot_tr_ids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Сравнивает plain-текст слотов по главам с эталонными txt файлами Оракула."""
    slots_by_ch: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for idx, sl in enumerate(slots):
        tr_id = slot_tr_ids[idx] if slot_tr_ids and idx < len(slot_tr_ids) else 0
        slots_by_ch.setdefault(sl["chapter"], []).append((tr_id, sl))

    ora_total_words = 0
    slot_total_words = 0
    matched_words = 0
    zero_noteq_chapters = 0
    chapter_rows: List[Dict[str, Any]] = []
    slot_noteq_blocks: List[str] = []
    ora_noteq_blocks: List[str] = []
    agg_extra_words: Counter = Counter()
    agg_missing_words: Counter = Counter()

    for ch_num, ch_meta in sorted(chapters_raw.items()):
        sem_id = ch_meta.get("semantic_id", ch_num)
        txt_fname = ch_meta.get("file_name", f"{ch_num}_{sem_id}.txt")
        txt_path = os.path.join(oracle_chapters_dir, txt_fname)
        if not os.path.isfile(txt_path):
            continue

        with open(txt_path, "r", encoding="utf-8", errors="replace") as ft:
            oracle_txt = ft.read()

        ch_slots = slots_by_ch.get(ch_num, [])
        slot_txt = _group_chapter_slots_for_oracle(ch_slots)

        ora_ll = _to_little_letters_lines(oracle_txt)
        sl_ll = _to_little_letters_lines(slot_txt)
        ora_lc = Counter(ora_ll)
        sl_lc = Counter(sl_ll)
        common_lc = ora_lc & sl_lc

        rem_ora = _filter_counter_lines(ora_ll, ora_lc - common_lc)
        rem_sl = _filter_counter_lines(sl_ll, sl_lc - common_lc)

        if not rem_ora and not rem_sl:
            zero_noteq_chapters += 1
        else:
            hdr = f"\n--- CHAPTER: {ch_num} ({sem_id}) ---"
            if rem_sl:
                slot_noteq_blocks.append(hdr)
                slot_noteq_blocks.extend(rem_sl)
            if rem_ora:
                ora_noteq_blocks.append(hdr)
                ora_noteq_blocks.extend(rem_ora)

        o_words = _tokenize_words(oracle_txt)
        s_words = _tokenize_words(slot_txt)
        oc = Counter(o_words)
        sc = Counter(s_words)
        common_w = sum((oc & sc).values())

        ora_total_words += len(o_words)
        slot_total_words += len(s_words)
        matched_words += common_w
        agg_missing_words.update(oc - sc)
        agg_extra_words.update(sc - oc)

        rec_pct = round(100.0 * common_w / max(1, len(o_words)), 2)
        prec_pct = round(100.0 * common_w / max(1, len(s_words)), 2)
        chapter_rows.append({
            "chapter": ch_num,
            "semantic_id": sem_id,
            "slots_count": len(ch_slots),
            "oracle_words": len(o_words),
            "slot_words": len(s_words),
            "recall_pct": rec_pct,
            "precision_pct": prec_pct,
            "noteq_slot_lines": len(rem_sl),
            "noteq_ora_lines": len(rem_ora),
        })

    if noteq_dir:
        os.makedirs(noteq_dir, exist_ok=True)
        with open(os.path.join(noteq_dir, f"{spec_id}_slot_noteq.txt"), "w", encoding="utf-8") as fs:
            fs.write("\n".join(slot_noteq_blocks) + ("\n" if slot_noteq_blocks else ""))
        with open(os.path.join(noteq_dir, f"{spec_id}_oracul_noteq.txt"), "w", encoding="utf-8") as fo:
            fo.write("\n".join(ora_noteq_blocks) + ("\n" if ora_noteq_blocks else ""))

    return {
        "chapters_compared": len(chapter_rows),
        "zero_noteq_chapters": zero_noteq_chapters,
        "oracle_words": ora_total_words,
        "slot_words": slot_total_words,
        "matched_words": matched_words,
        "oracle_word_recall_pct": round(100.0 * matched_words / max(1, ora_total_words), 2),
        "oracle_word_precision_pct": round(100.0 * matched_words / max(1, slot_total_words), 2),
        "chapter_rows": chapter_rows,
        "top_missing_words": agg_missing_words.most_common(40),
        "top_extra_words": agg_extra_words.most_common(40),
    }


def _render_markdown_report(spec_reports: List[Dict[str, Any]], detail_sections: List[str]) -> str:
    lines: List[str] = [
        "# Отчёт Stage 6.2: Извлечение унифицированных HTML-слотов (`html_slot_extractor`)",
        "",
        "## 1. Сводная таблица по спецификациям",
        "",
        "| Spec ID | Compiler | Слотов (всего) | Переводимых | Pre-блоков | Токенов | SHA256 Splice | Глав 0-noteq | Word Recall % | Word Precision % | Аномалий |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: |",
    ]
    for r in spec_reports:
        st = r["stats"]
        ora = r["oracle"]
        anom_total = r["anomalies_total"]
        lines.append(
            f"| `{r['spec_id']}` | {r['compiler']} | {r['slots_count']:,} | {st['translatable_slots']:,} | "
            f"{st['pre_block_slots']:,} | {st['tokens_extracted']:,} | "
            f"{'MATCH' if st['identity_splice_sha256_match'] else 'FAIL'} | "
            f"{ora['zero_noteq_chapters']}/{ora['chapters_compared']} | "
            f"{ora['oracle_word_recall_pct']:.2f}% | {ora['oracle_word_precision_pct']:.2f}% | {anom_total} |"
        )
    lines.append("")
    lines.extend(detail_sections)
    return "\n".join(lines) + "\n"


def _build_spec_detail_md(
    spec_id: str,
    slots: List[Dict[str, Any]],
    parser: HtmlSlotParser,
    splice_res: Dict[str, Any],
    ora_res: Dict[str, Any],
    align_diag: Dict[str, Any],
) -> List[str]:
    """Формирует полные не-урезанные диагностические таблицы для .md отчёта."""
    non_ch_counts = Counter(
        sl["chapter"] for sl in slots
        if sl["chapter"].startswith("0000_") or sl["chapter"].startswith("9999_") or sl["chapter"].startswith("gap_")
    )
    role_counts = Counter(sl["role"] for sl in slots)
    unlocated = align_diag.get("unlocated_chapters", [])
    lines: List[str] = [
        f"## 2.{spec_id}: Детальная диагностика `{spec_id}`",
        "",
        f"- **SHA256 Splice:** `{'MATCH' if splice_res['sha256_match'] else 'FAIL'}` "
        f"(overlap_errors={splice_res['overlap_errors']}, block_inside={splice_res['block_inside_slot_errors']})",
        f"- **Parser Diagnostics:** {dict(parser.diagnostics) if parser.diagnostics else '{}'} | "
        f"orphan_closes={dict(parser.orphan_closes) if parser.orphan_closes else '{}'} | "
        f"unknown_tags={dict(parser.unknown_tags) if parser.unknown_tags else '{}'}",
        f"- **Chapter Alignment:** mode=`{align_diag.get('mode')}` | anchors={align_diag.get('anchors_confirmed')} | "
        f"relocated={align_diag.get('relocated_chapters')} | unlocated={len(unlocated)} | "
        f"raw_oracle_overlaps={align_diag.get('raw_oracle_overlaps')} | overlaps_after={align_diag.get('chapter_overlaps_after')}",
        f"- **Роли слотов:** {dict(role_counts)}",
        f"- **Внеглавные слоты (preamble/gap/post):** {dict(non_ch_counts) if non_ch_counts else '{}'}",
    ]
    if unlocated:
        lines.append(f"- **Unlocated chapters:** {unlocated}")
    if ora_res["top_missing_words"]:
        lines.append(f"- **Missing words vs Oracle (top-40):** {ora_res['top_missing_words']}")
    if ora_res["top_extra_words"]:
        lines.append(f"- **Extra words vs Oracle (top-40):** {ora_res['top_extra_words']}")
    if parser.anomaly_samples:
        lines.append("- **Образцы аномалий парсера:**")
        for sm in parser.anomaly_samples:
            lines.append(f"  - `{sm}`")

    diff_rows = [row for row in ora_res["chapter_rows"] if row["noteq_slot_lines"] > 0 or row["noteq_ora_lines"] > 0]
    lines.append("")
    if diff_rows:
        lines.extend([
            f"### Главы с расхождениями vs Oracle ({len(diff_rows)} из {ora_res['chapters_compared']})",
            "",
            "| Chapter | Semantic ID | Slots | Ora Words | Slot Words | Recall % | Precision % | +Slot noteq | -Ora noteq |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for row in diff_rows:
            lines.append(
                f"| `{row['chapter']}` | `{row['semantic_id']}` | {row['slots_count']} | "
                f"{row['oracle_words']} | {row['slot_words']} | {row['recall_pct']:.2f}% | "
                f"{row['precision_pct']:.2f}% | {row['noteq_slot_lines']} | {row['noteq_ora_lines']} |"
            )
    else:
        lines.append(f"Все {ora_res['chapters_compared']} глав(ы) сошлись 100% (`0 noteq`).")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# Автомат конвейера BaseAutomaton
# ---------------------------------------------------------------------------

class HtmlSlotExtractorAutomaton(BaseAutomaton):
    NAME = "html_slot_extractor"
    DESCRIPTION = "Извлечение атомарных raw_pos-слотов из compiled HTML и калибровка по spec_oracul"
    VERSION = "1.1.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "-m", "--manifest",
            default=os.path.join(_ROOT_DIR, "fetchers", "downloads", "master_downloads.json"),
            help="Путь к локальному master_downloads.json (по умолчанию fetchers/downloads/master_downloads.json)",
        )
        self.parser.add_argument(
            "-v", "--vocab",
            default=os.path.join(_CURR_DIR, "corpus_tag_vocab.json"),
            help="Путь к словарю compiler/corpus_tag_vocab.json",
        )
        self.parser.add_argument(
            "-s", "--specs",
            default="",
            help="Фильтр спецификаций через запятую (html, dom, grid, flex, display, box, values, cascade, syntax, uievents)",
        )
        self.parser.add_argument(
            "--oracle-root",
            default=os.path.join(_ROOT_DIR, "fetchers", "oracles"),
            help="Корневая папка локальных браузерных Оракулов (по умолчанию fetchers/oracles)",
        )
        self.parser.add_argument(
            "--slots-dir",
            default=os.path.join(_CURR_DIR, "html_slots"),
            help="Папка для сохранения <spec_id>_slots.json",
        )
        self.parser.add_argument(
            "--noteq-dir",
            default=os.path.join(_CURR_DIR, "html_noteq_out"),
            help="Папка для парных диффов <spec_id>_slot_noteq.txt / <spec_id>_oracul_noteq.txt",
        )

    def validate_inputs(self) -> None:
        self.manifest_path = self.fail_fast_file(self.args.manifest, "Манифест master_downloads.json")
        self.vocab_path = self.fail_fast_file(self.args.vocab, "Словарь corpus_tag_vocab.json")
        self.slots_dir = self.fail_fast_dir(self.args.slots_dir, "Папка html_slots", create_if_missing=True)
        self.md_path = self.register_custom_artifact("md", ".md")

    def _select_target_specs(self, manifest: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
        raw_filter = [t.strip().lower() for t in self.args.specs.replace(";", ",").split(",") if t.strip()]
        selected: List[Tuple[str, Dict[str, Any]]] = []
        for spec_id, info in manifest.get("specs", {}).items():
            if raw_filter:
                sid_l = spec_id.lower()
                short_l = str(info.get("shortname", "")).strip().lower()
                if not any(f in sid_l or f in short_l for f in raw_filter):
                    continue
            selected.append((spec_id, info))
        if not selected:
            self._abort(f"По фильтру --specs='{self.args.specs}' не найдено ни одной спецификации.")
        return selected

    def _process_single_spec(
        self,
        spec_id: str,
        info: Dict[str, Any],
        valid_tags: Set[str],
        void_tags: Set[str],
        block_tags: Set[str],
        taxonomy: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], List[str]]:
        html_rel = info.get("paths", {}).get("html_file", "")
        html_abs = html_rel if os.path.isabs(html_rel) else os.path.join(_ROOT_DIR, html_rel)
        if not html_rel or not os.path.isfile(html_abs):
            self._abort(f"Отсутствует HTML-файл спецификации '{spec_id}': {html_abs}")

        oracle_idx_path = _resolve_oracle_index_path(spec_id, info, self.args.oracle_root)
        if not os.path.isfile(oracle_idx_path):
            self._abort(f"Отсутствует master_index.json Оракула для '{spec_id}': {oracle_idx_path}")

        with open(html_abs, "rb") as fb:
            raw_bytes = fb.read()
        orig_sha = hashlib.sha256(raw_bytes).hexdigest()

        with open(oracle_idx_path, "r", encoding="utf-8") as fo:
            oracle_idx = json.load(fo)

        parser = HtmlSlotParser(spec_id, raw_bytes, valid_tags, void_tags, taxonomy=taxonomy)
        parser.parse()

        chapters_raw = oracle_idx.get("chapters_by_number", {})
        chapters_out, align_diag = _assign_chapters_to_slots(
            parser.slots, chapters_raw, slot_heading_ids=parser.slot_heading_ids
        )
        sem_stats = _finalize_semantic_units(
            parser.slots, units_by_id=parser.units_by_id, taxonomy=taxonomy, raw_bytes=raw_bytes
        )
        splice_res = _verify_identity_splice(raw_bytes, orig_sha, parser.slots, block_tags, valid_tags)
        ora_res = _compare_with_oracle(
            spec_id,
            parser.slots,
            chapters_raw,
            os.path.dirname(oracle_idx_path),
            self.args.noteq_dir,
            slot_tr_ids=parser.slot_tr_ids,
        )

        trans_cnt = sum(1 for sl in parser.slots if sl["translatable"])
        pre_cnt = len(parser.slots) - trans_cnt
        tokens_cnt = sum(sl["tokens_count"] for sl in parser.slots)

        stats_obj = {
            "translatable_slots": trans_cnt,
            "pre_block_slots": pre_cnt,
            "tokens_extracted": tokens_cnt,
            "algorithm_units_count": sem_stats["algorithm_units_count"],
            "units_count": sem_stats["units_count"],
            "slot_anchors_count": sem_stats["slot_anchors_count"],
            "unit_kind_breakdown": sem_stats["unit_kind_breakdown"],
            "identity_splice_sha256_match": splice_res["sha256_match"],
            "overlap_errors": splice_res["overlap_errors"],
            "block_inside_slot_errors": splice_res["block_inside_slot_errors"],
            "relocated_chapters": align_diag.get("relocated_chapters", 0),
            "unlocated_chapters_count": len(align_diag.get("unlocated_chapters", [])),
            "oracle_word_recall_pct": ora_res["oracle_word_recall_pct"],
            "oracle_word_precision_pct": ora_res["oracle_word_precision_pct"],
            "zero_noteq_chapters": ora_res["zero_noteq_chapters"],
            "chapters_compared": ora_res["chapters_compared"],
        }

        out_doc = {
            "metadata": {
                "format_version": "1.2.0",
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
                "schema_name": "html_slots_v1",
                "spec_id": spec_id,
                "compiler": str(info.get("compiler", "")),
                "source_file": html_abs,
                "source_sha256": orig_sha,
                "source_size_bytes": len(raw_bytes),
                "oracle_index": oracle_idx_path,
                "visitor_contract": {
                    "version": "1.2",
                    "root_container": "slots",
                    "item_id_key": "id",
                    "token_container_key": "tokens",
                    "source_text_key": "orig",
                },
            },
            "stats": stats_obj,
            "chapters_count": len(chapters_out),
            "chapters": chapters_out,
            "units_count": len(sem_stats["units"]),
            "units": sem_stats["units"],
            "slots_count": len(parser.slots),
            "slots": parser.slots,
        }
        out_slot_path = os.path.join(self.slots_dir, f"{spec_id}_slots.json")
        with open(out_slot_path, "w", encoding="utf-8") as fout:
            json.dump(out_doc, fout, ensure_ascii=False)

        anom_total = (
            splice_res["overlap_errors"]
            + splice_res["block_inside_slot_errors"]
            + sum(parser.diagnostics.values())
            + sum(parser.orphan_closes.values())
            + sum(parser.unknown_tags.values())
            + (0 if splice_res["sha256_match"] else 1)
        )
        summary_rec = {
            "spec_id": spec_id,
            "compiler": str(info.get("compiler", "")),
            "output_file": out_slot_path,
            "slots_count": len(parser.slots),
            "anomalies_total": anom_total,
            "stats": stats_obj,
            "oracle": {
                "chapters_compared": ora_res["chapters_compared"],
                "zero_noteq_chapters": ora_res["zero_noteq_chapters"],
                "oracle_words": ora_res["oracle_words"],
                "slot_words": ora_res["slot_words"],
                "oracle_word_recall_pct": ora_res["oracle_word_recall_pct"],
                "oracle_word_precision_pct": ora_res["oracle_word_precision_pct"],
            },
        }
        detail_lines = _build_spec_detail_md(spec_id, parser.slots, parser, splice_res, ora_res, align_diag)
        return summary_rec, detail_lines

    def process(self) -> Dict[str, Any]:
        valid_tags, void_tags = _load_vocab_sets(self.vocab_path)
        block_tags = valid_tags - INLINE_CONTAINER_TAGS - INLINE_VOID_TAGS - RAW_TEXT_SKIP_TAGS
        taxonomy = _load_entity_taxonomy()

        with open(self.manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        targets = self._select_target_specs(manifest)
        self.logger.to_both(f"[*] Выбрано спецификаций: {len(targets)} | Вывод слотов: {self.slots_dir}")

        spec_reports: List[Dict[str, Any]] = []
        detail_sections: List[str] = []

        for idx, (spec_id, info) in enumerate(targets, start=1):
            t0 = time.time()
            rec, det_lines = self._process_single_spec(spec_id, info, valid_tags, void_tags, block_tags, taxonomy=taxonomy)
            dt = time.time() - t0
            spec_reports.append(rec)
            detail_sections.extend(det_lines)

            st = rec["stats"]
            reloc_info = ""
            if st["relocated_chapters"] or st["unlocated_chapters_count"]:
                reloc_info = f", ch_reloc={st['relocated_chapters']}/unloc={st['unlocated_chapters_count']}"
            self.logger.to_both(
                f"  [{idx}/{len(targets)}] {spec_id}: slots={rec['slots_count']:,} "
                f"(trans={st['translatable_slots']:,}, pre={st['pre_block_slots']:,}), "
                f"tokens={st['tokens_extracted']:,}, sha256={'MATCH' if st['identity_splice_sha256_match'] else 'FAIL'}, "
                f"ora_recall={st['oracle_word_recall_pct']:.2f}%, ora_prec={st['oracle_word_precision_pct']:.2f}%, "
                f"anom={rec['anomalies_total']}{reloc_info} ({dt:.2f}s)"
            )
            self.logger.to_file("\n".join(det_lines))

        md_text = _render_markdown_report(spec_reports, detail_sections)
        with open(self.md_path, "w", encoding="utf-8") as fmd:
            fmd.write(md_text)

        all_sha_ok = all(r["stats"]["identity_splice_sha256_match"] for r in spec_reports)
        total_anoms = sum(r["anomalies_total"] for r in spec_reports)
        total_unloc = sum(r["stats"]["unlocated_chapters_count"] for r in spec_reports)
        low_ora = any(
            r["oracle"]["oracle_word_recall_pct"] < 98.0 or r["oracle"]["oracle_word_precision_pct"] < 95.0
            for r in spec_reports
        )
        total_slots = sum(r["slots_count"] for r in spec_reports)
        total_ora_w = sum(r["oracle"]["oracle_words"] for r in spec_reports)
        total_sl_w = sum(r["oracle"]["slot_words"] for r in spec_reports)
        verdict = (
            "CLEAN_EXTRACTION"
            if (all_sha_ok and total_anoms == 0 and total_unloc == 0 and not low_ora)
            else "EXTRACTED_WITH_DIAGNOSTICS"
        )

        self.logger.to_both("-" * 85)
        self.logger.to_both(
            f"[*] Итого: specs={len(spec_reports)}, slots={total_slots:,}, sha256_all={all_sha_ok}, "
            f"anomalies={total_anoms}, unlocated_chapters={total_unloc}, verdict={verdict}"
        )
        self.logger.to_both(f"[*] Полный отчёт (MD): {self.md_path}")
        self.logger.to_both(f"[*] Папка noteq-диффов: {self.args.noteq_dir}")

        return {
            "verdict": verdict,
            "all_sha256_match": all_sha_ok,
            "anomalies_total": total_anoms,
            "unlocated_chapters_total": total_unloc,
            "total_slots": total_slots,
            "oracle_words_corpus": total_ora_w,
            "slot_words_corpus": total_sl_w,
            "specs_count": len(spec_reports),
            "specs": spec_reports,
        }


if __name__ == "__main__":
    HtmlSlotExtractorAutomaton().run()
