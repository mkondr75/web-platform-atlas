#!/usr/bin/env python3
"""
tools/spec_table_kit.py
-----------------------
Единый лёгкий stdlib-модуль детерминированной распаковки таблиц и слотов
из `db_v2/store/specs/<spec_id>.db` (0 regex, 0 внешних зависимостей).

Переиспользуется аудиторами (`laba_02/audit_events_vs_curated.py`, будущие
`css_items` / decision-matrix) и продакшн-шлюзом (`backend/ai_gateway.py`):
  - `strip_slot_markers(text)` — снятие внутренних тегов `<L_i>/<C_i>/<E_i>/<V_i/>`
  - `parse_table_bool(text)` — нормализация булевых ячеек (`Yes/No/True/False/✓/✗`)
  - `extract_pascal_identifiers(text)` — извлечение PascalCase-идентификаторов
  - `detect_grid_header(cells, col_aliases, required_roles)` — детектор шапки таблицы
  - `iter_grid_rows(...)` — `rowspan`-устойчивый итератор строк горизонтальной таблицы
  - `parse_kv_table(...)` — парсер вертикальной 2-колоночной паспорт-таблицы (`Key | Value`)
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

TABLE_BOOL_TRUE = frozenset({"yes", "true", "✓", "✔", "y"})
TABLE_BOOL_FALSE = frozenset({"no", "false", "✗", "✘", "n", "none"})

# Каноническая декларативная таксономия таблиц W3C/WHATWG/ECMA в spec_core.db.
# По мере прохождения слоёв новые парсеры подключаются в этот реестр без переизобретения с нуля.
TABLE_ARCHETYPE_REGISTRY: Dict[str, Dict[str, Any]] = {
    "kv_passport": {
        "axes": "row_keys_only",
        "header": "none",
        "decision_slot": "right_col",
        "status": "implemented",
        "parser": "parse_kv_table",
        "examples": ("w3c-uievents event-definition", "CSS table.propdef/descdef"),
    },
    "row_grid": {
        "axes": "col_headers_row_records",
        "header": "top_single_row",
        "decision_slot": "row_cells_by_col_role",
        "status": "implemented",
        "parser": "detect_grid_header+iter_grid_rows",
        "examples": ("whatwg-html events/elements indices", "xhr/fileapi/sw event tables"),
    },
    "cross_matrix": {
        "axes": "row_headers_and_col_headers",
        "header": "top_and_left",
        "decision_slot": "intersection_cell",
        "status": "planned",
        "parser": "",
        "examples": ("CORS/Fetch matrices", "ARIA role x state", "HTML content categories"),
    },
    "headerless_pairs": {
        "axes": "positional_cols",
        "header": "none",
        "decision_slot": "right_cols",
        "status": "planned",
        "parser": "",
        "examples": ("code -> meaning tables", "encoding/mapping tables"),
    },
    "multi_header_grouped": {
        "axes": "hierarchical_col_headers_or_tbody_groups",
        "header": "multi_row_colspan",
        "decision_slot": "grouped_row_cells",
        "status": "planned",
        "parser": "",
        "examples": ("complex HTML/CSS compatibility & state tables",),
    },
}

CELL_VALUE_KINDS: Dict[str, Dict[str, str]] = {
    "bool": {"status": "implemented", "parser": "parse_table_bool"},
    "text": {"status": "implemented", "parser": "strip_slot_markers"},
    "pascal_ids": {"status": "implemented", "parser": "extract_pascal_identifiers"},
    "enum_code": {"status": "planned", "parser": ""},
    "linked_terms": {"status": "planned", "parser": ""},
    "numeric_range": {"status": "planned", "parser": ""},
}

EVENT_TABLE_COL_ALIASES: Dict[str, str] = {
    "event": "event",
    "event name": "event",
    "event type": "event",
    "type": "event",
    "name": "event",
    "interface": "interface",
    "event interface": "interface",
    "dom interface": "interface",
    "target": "targets",
    "targets": "targets",
    "event target": "targets",
    "trusted target": "targets",
    "trusted targets": "targets",
    "trusted event target": "targets",
    "trusted event targets": "targets",
    "context (trusted targets)": "targets",
    "interesting targets": "targets",
    "bubbles": "bubbles",
    "bubbles?": "bubbles",
    "cancelable": "cancelable",
    "cancelable?": "cancelable",
    "composed": "composed",
    "composed?": "composed",
    "sync / async": "other",
    "sync/async": "other",
    "synchronous": "other",
    "default action": "other",
    "context info": "other",
    "context": "other",
    "dispatched when": "other",
    "fired when": "other",
    "description": "other",
    "condition": "other",
    "conditions": "other",
    "preconditions": "other",
    "times": "other",
    "notes": "other",
    "specification": "other",
    "defined in": "other",
    "relevant": "other",
    "event handler": "other",
    "event handler event type": "other",
}

EVENT_TABLE_REQUIRED_SIGNALS = frozenset({"interface", "targets", "bubbles", "cancelable", "composed"})


# Декларативные алиасы ключей вертикальных CSS-паспортов (table.propdef / table.descdef)
CSS_PASSPORT_KEY_ALIASES: Dict[str, str] = {
    "name": "name",
    "for": "for",
    "value": "syntax",
    "new values": "new_values",
    "initial": "initial",
    "applies to": "applies_to",
    "inherited": "inherited",
    "percentages": "percentages",
    "computed value": "computed_value",
    "canonical order": "canonical_order",
    "animation type": "animation_type",
    "animatable": "animation_type",
    "media": "media",
    "discrete": "animation_type",
    "logical property group": "logical_group",
}

CSS_PASSPORT_REQUIRED_SIGNALS = frozenset({
    "syntax",
    "new_values",
    "initial",
    "inherited",
    "applies_to",
    "computed_value",
    "for",
})

EVENT_META_STOPWORDS = frozenset({
    "a", "an", "the", "this", "that", "it", "e", "ev", "event", "type",
    "name", "eventtype", "eventname", "s", "x", "y", "t", "to", "at", "on",
    "in", "of", "for", "with", "from", "by", "as", "or", "and", "be", "is",
    "none", "yes", "no", "true", "false", "varies",
})

EVENT_TRUE_FLAG_PHRASES: Dict[str, Tuple[str, ...]] = {
    "bubbles": (
        "bubbles attribute initialized to true",
        "bubbles initialized to true",
        "bubbles is true",
        "bubbles set to true",
        "bubbles: true",
        "bubbles = true",
    ),
    "cancelable": (
        "cancelable attribute initialized to true",
        "cancelable initialized to true",
        "cancelable is true",
        "cancelable set to true",
        "cancelable: true",
        "cancelable = true",
    ),
    "composed": (
        "composed attribute initialized to true",
        "composed initialized to true",
        "composed is true",
        "composed set to true",
        "composed: true",
        "composed = true",
    ),
}

EVENT_FALSE_FLAG_PHRASES: Dict[str, Tuple[str, ...]] = {
    "bubbles": (
        "bubbles attribute initialized to false",
        "bubbles initialized to false",
        "bubbles is false",
        "bubbles set to false",
        "bubbles: false",
        "bubbles = false",
    ),
    "cancelable": (
        "cancelable attribute initialized to false",
        "cancelable initialized to false",
        "cancelable is false",
        "cancelable set to false",
        "cancelable: false",
        "cancelable = false",
    ),
    "composed": (
        "composed attribute initialized to false",
        "composed initialized to false",
        "composed is false",
        "composed set to false",
        "composed: false",
        "composed = false",
    ),
}


def strip_slot_markers(text: str) -> str:
    """Снимает внутренние теги слотов <L_i>, </L_i>, <C_i>, </C_i>, <E_i>, </E_i>, <V_i/> (0 regex)."""
    if "<" not in text:
        return " ".join(text.split())
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "<":
            close_pos = text.find(">", i + 1)
            if close_pos != -1 and close_pos - i <= 16:
                inner = text[i + 1:close_pos]
                if inner.startswith("/"):
                    inner = inner[1:]
                if inner.endswith("/"):
                    inner = inner[:-1]
                if len(inner) >= 3 and inner[0].isupper() and inner[1] == "_" and inner[2:].isdigit():
                    i = close_pos + 1
                    continue
        out.append(ch)
        i += 1
    return " ".join("".join(out).split())


def parse_table_bool(text: str) -> int:
    """Возвращает 1 (true/yes), 0 (false/no) или -1 (unspecified)."""
    low = text.strip().lower()
    if not low:
        return -1
    first = low.split()[0].strip(",.;:()")
    if first in TABLE_BOOL_TRUE:
        return 1
    if first in TABLE_BOOL_FALSE:
        return 0
    return -1


def extract_pascal_identifiers(text: str) -> List[str]:
    """Извлекает PascalCase-идентификаторы (интерфейсы/типы) из текста ячейки (0 regex)."""
    out: List[str] = []
    norm = text.replace(",", " ").replace("/", " ").replace("(", " ").replace(")", " ")
    for raw in norm.split():
        tok = raw.strip(".;:[]'\"`")
        if len(tok) >= 2 and ("A" <= tok[0] <= "Z") and tok.replace("_", "").isalnum():
            out.append(tok)
    return out


def is_event_interface_name(name: str) -> bool:
    if not name or (" " in name) or not ("A" <= name[0] <= "Z"):
        return False
    return name == "Event" or (len(name) > 5 and name.endswith("Event"))


def is_valid_event_token(token: str) -> bool:
    if not token or len(token) > 64:
        return False
    low = token.lower()
    if low in EVENT_META_STOPWORDS:
        return False
    if not ("a" <= token[0] <= "z") and not token.startswith("DOM"):
        return False
    has_alpha = False
    for ch in token:
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            has_alpha = True
        elif ("0" <= ch <= "9") or ch in ("-", "_", ":"):
            continue
        else:
            return False
    return has_alpha


def extract_event_flags_from_text(clean_low: str) -> Dict[str, int]:
    flags = {"bubbles": -1, "cancelable": -1, "composed": -1}
    for key in ("bubbles", "cancelable", "composed"):
        for phrase in EVENT_TRUE_FLAG_PHRASES[key]:
            if phrase in clean_low:
                flags[key] = 1
                break
        if flags[key] == -1:
            for phrase in EVENT_FALSE_FLAG_PHRASES[key]:
                if phrase in clean_low:
                    flags[key] = 0
                    break
    return flags


def detect_grid_header(
    cells: List[Dict[str, Any]],
    col_aliases: Dict[str, str],
    required_anchor_role: str,
    required_signal_roles: Set[str] | frozenset[str],
    max_cols: int = 9,
) -> Tuple[int, Dict[str, int]]:
    """Определяет число колонок (ncols) и карту ролей для горизонтальной таблицы."""
    if len(cells) < 4:
        return 0, {}
    col_map: Dict[str, int] = {}
    ncols = 0
    lim = min(max_cols, len(cells))
    for i in range(lim):
        txt = strip_slot_markers(cells[i]["orig"]).strip().lower()
        role = col_aliases.get(txt, "")
        if not role:
            break
        if role != "other" and role not in col_map:
            col_map[role] = i
        ncols = i + 1
    if ncols < 2 or required_anchor_role not in col_map:
        return 0, {}
    if not (set(col_map.keys()) & set(required_signal_roles)):
        return 0, {}
    return ncols, col_map


def iter_grid_rows(
    cells: List[Dict[str, Any]],
    ncols: int,
    col_map: Dict[str, int],
    anchor_role: str,
    anchor_validator: Optional[Callable[[str], str]] = None,
) -> Iterator[Tuple[str, Dict[str, Dict[str, Any]]]]:
    """
    Rowspan-устойчивый итератор строк горизонтальной таблицы.
    Возвращает пары (anchor_token, {role: cell_dict}).
    """
    body = cells[ncols:]
    anchor_col = col_map[anchor_role]
    pos = 0
    while pos + ncols <= len(body):
        row = body[pos:pos + ncols]
        anchor_raw = strip_slot_markers(row[anchor_col]["orig"]).strip()
        if anchor_validator is not None:
            anchor_val = anchor_validator(anchor_raw)
        else:
            anchor_val = anchor_raw
        if not anchor_val:
            pos += 1
            continue
        mapped = {role: row[cidx] for role, cidx in col_map.items()}
        yield anchor_val, mapped
        pos += ncols


def parse_kv_table(
    cells: List[Dict[str, Any]],
    key_aliases: Dict[str, str],
    required_anchor_role: str,
    required_signal_roles: Set[str] | frozenset[str],
    max_cells: int = 30,
) -> Dict[str, List[Dict[str, Any]]]:
    """Парсит вертикальную 2-колоночную паспорт-таблицу (Key | Value) в {role: [val_cells]}."""
    if len(cells) < 4 or len(cells) > max_cells:
        return {}
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    i = 0
    while i + 1 < len(cells):
        k_txt = strip_slot_markers(cells[i]["orig"]).strip().lower().rstrip(":")
        role = key_aliases.get(k_txt, "")
        if role:
            grouped.setdefault(role, []).append(cells[i + 1])
            i += 2
        else:
            i += 1
    roles = set(grouped.keys())
    if required_anchor_role not in roles or not (roles & set(required_signal_roles)):
        return {}
    return grouped


def _norm_ws(text: str) -> str:
    """Схлопывает последовательности пробельных символов в один пробел без regex."""
    return " ".join(text.split())


def parse_css_passport_table(cells: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Парсит вертикальную таблицу CSS-паспорта (table.propdef / table.descdef) поверх parse_kv_table."""
    grouped = parse_kv_table(
        cells,
        CSS_PASSPORT_KEY_ALIASES,
        "name",
        CSS_PASSPORT_REQUIRED_SIGNALS,
        max_cells=48,
    )
    if not grouped:
        return {}
    name_raw = _norm_ws(strip_slot_markers(grouped["name"][0]["orig"]))
    if name_raw.lower() in CSS_PASSPORT_KEY_ALIASES:
        return {}
    names = [part.strip(" ,;:`'\"") for part in name_raw.split(",") if part.strip(" ,;:`'\"")]
    if not names:
        return {}

    is_descriptor = "for" in grouped
    parents: List[str] = [""]
    if is_descriptor:
        for_raw = _norm_ws(strip_slot_markers(grouped["for"][0]["orig"]))
        parsed_parents = [p.strip(" ,;:`'\"") for p in for_raw.split(",") if p.strip(" ,;:`'\"")]
        parents = parsed_parents if parsed_parents else [""]

    fields: Dict[str, str] = {}
    for role in (
        "syntax",
        "new_values",
        "initial",
        "inherited",
        "applies_to",
        "computed_value",
        "animation_type",
        "percentages",
        "canonical_order",
        "media",
        "logical_group",
    ):
        val_cells = grouped.get(role)
        if val_cells:
            fields[role] = _norm_ws(strip_slot_markers(val_cells[0]["orig"]))

    is_partial = False
    if not fields.get("syntax") and fields.get("new_values"):
        fields["syntax"] = fields["new_values"]
        is_partial = True

    return {
        "item_kind": "descriptor" if is_descriptor else "property",
        "names": names,
        "parents": parents,
        "fields": fields,
        "is_partial": is_partial,
        "sample_slot_id": str(grouped["name"][0].get("slot_id") or ""),
    }


def single_event_token_validator(raw_text: str) -> str:
    """Валидатор ячейки имени события: ровно 1 валидный DOM-токен."""
    parts = raw_text.split()
    if len(parts) != 1:
        return ""
    cand = parts[0].strip(",.;:()\"'`")
    return cand if is_valid_event_token(cand) else ""
