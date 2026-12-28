import collections
import json
import os
import sqlite3
import sys
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from spec_table_kit import (
    EVENT_TABLE_COL_ALIASES,
    EVENT_TABLE_REQUIRED_SIGNALS,
    detect_grid_header,
    extract_event_flags_from_text,
    extract_pascal_identifiers,
    is_event_interface_name,
    is_valid_event_token,
    iter_grid_rows,
    parse_kv_table,
    parse_table_bool,
    single_event_token_validator,
    strip_slot_markers,
)





_EVENT_TABLE_REQUIRED_SIGNALS = frozenset({"interface", "targets", "bubbles", "cancelable", "composed"})

_TABLE_BOOL_TRUE = frozenset({"yes", "true", "✓", "✔", "y"})
_TABLE_BOOL_FALSE = frozenset({"no", "false", "✗", "✘", "n", "none"})




def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(os.path.abspath(db_path).replace("\\", "/")) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _frag_from_url(url: str) -> str:
    if "#" not in url:
        return ""
    return urllib.parse.unquote(url.split("#", 1)[1].strip())


def _pct(num: int, den: int) -> float:
    return round(100.0 * num / den, 2) if den > 0 else 100.0






def _extract_token_after_named(text: str, pos: int) -> str:
    """Извлекает имя события сразу после 'named ' из очищенного текста слота."""
    n = len(text)
    i = pos
    while i < n and text[i] in (" ", "\t", "\n", "\r", '"', "'", "`"):
        i += 1
    if i >= n:
        return ""
    j = i
    while j < n and text[j] not in (" ", "\t", "\n", "\r", ",", ".", ";", ")", "]", '"', "'", "`"):
        j += 1
    cand = text[i:j].strip()
    return cand if is_valid_event_token(cand) else ""


def _extract_event_names_from_slot_orig(orig: str) -> List[str]:
    """Ищет имена событий в конструкциях 'fire ... event named <name>' по очищенному тексту (0 regex)."""
    clean = strip_slot_markers(orig)
    low = clean.lower()
    if "event named " not in low:
        return []
    found: List[str] = []
    seen: Set[str] = set()
    search_pos = 0
    needle = "event named "
    while True:
        idx = low.find(needle, search_pos)
        if idx == -1:
            break
        search_pos = idx + len(needle)
        window_start = max(0, idx - 48)
        prefix = low[window_start:idx]
        if ("fire" not in prefix) and ("dispatch" not in prefix) and ("task" not in prefix):
            continue
        ev_name = _extract_token_after_named(clean, idx + len(needle))
        if ev_name:
            key = ev_name.lower()
            if key not in seen:
                seen.add(key)
                found.append(ev_name)
    return found






def _split_dfn_for(dfn_for: str) -> List[str]:
    if not dfn_for:
        return []
    out: List[str] = []
    for part in dfn_for.split(","):
        cleaned = part.strip()
        if cleaned:
            out.append(cleaned)
    return out


def _load_curated_events(
    curated_db: str,
    spec_filter: Optional[Set[str]],
) -> Dict[str, Any]:
    """Загружает локальные спеки и oracle events из webref_curated.db."""
    conn = _open_ro_sqlite(curated_db)
    try:
        mapped_specs: List[Dict[str, Any]] = []
        sn_to_spec_id: Dict[str, str] = {}
        for r in conn.execute("SELECT shortname, spec_id, has_events FROM specs"):
            sn = str(r["shortname"] or "")
            sid = str(r["spec_id"] or "")
            if not sid:
                continue
            if spec_filter and (sid not in spec_filter and sn not in spec_filter):
                continue
            mapped_specs.append({
                "shortname": sn,
                "spec_id": sid,
                "has_events": int(r["has_events"] or 0),
            })
            sn_to_spec_id[sn] = sid
        mapped_specs.sort(key=lambda x: x["spec_id"])
        local_sns = set(sn_to_spec_id.keys())

        oracle_total_all = 0
        oracle_local_rows = 0
        src_format_counter: Dict[str, int] = collections.Counter()
        all_oracle_event_types_global: Set[str] = set()
        oracle_by_sn: Dict[str, Dict[str, Dict[str, Any]]] = {sn: {} for sn in local_sns}

        query = (
            "SELECT shortname, event_type, interface_name, href, bubbles, "
            "cancelable, composed, is_extension, targets_json, src_format, src_href "
            "FROM events"
        )
        for r in conn.execute(query):
            oracle_total_all += 1
            sn = str(r["shortname"] or "")
            ev_type = str(r["event_type"] or "").strip()
            if ev_type:
                all_oracle_event_types_global.add(ev_type.lower())
            if sn not in local_sns:
                continue
            oracle_local_rows += 1
            src_fmt = str(r["src_format"] or "").strip() or "(empty)"
            src_format_counter[src_fmt] += 1

            ev_key = ev_type.lower()
            bucket = oracle_by_sn[sn].get(ev_key)
            if bucket is None:
                bucket = {
                    "event_type": ev_type,
                    "rows_count": 0,
                    "interfaces": set(),
                    "hrefs": set(),
                    "frags": set(),
                    "targets": set(),
                    "bubbles_vals": set(),
                    "cancelable_vals": set(),
                    "composed_vals": set(),
                    "src_formats": set(),
                    "is_extension_all": True,
                }
                oracle_by_sn[sn][ev_key] = bucket

            bucket["rows_count"] += 1
            iface = str(r["interface_name"] or "").strip()
            if iface:
                bucket["interfaces"].add(iface)
            href = str(r["href"] or "").strip()
            if href:
                bucket["hrefs"].add(href)
                frag = _frag_from_url(href)
                if frag:
                    bucket["frags"].add(frag.lower())
            targets_raw = str(r["targets_json"] or "[]")
            targets_list = json.loads(targets_raw) if targets_raw.startswith("[") else []
            for t in targets_list:
                ts = str(t or "").strip()
                if ts:
                    bucket["targets"].add(ts)
            for col, dst in (
                ("bubbles", "bubbles_vals"),
                ("cancelable", "cancelable_vals"),
                ("composed", "composed_vals"),
            ):
                val = int(r[col])
                if val in (0, 1):
                    bucket[dst].add(val)
            bucket["src_formats"].add(src_fmt)
            if int(r["is_extension"] or 0) == 0:
                bucket["is_extension_all"] = False

        oracle_by_src_format = [
            {"src_format": k, "rows_count": v}
            for k, v in sorted(src_format_counter.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        return {
            "mapped_specs": mapped_specs,
            "sn_to_spec_id": sn_to_spec_id,
            "oracle_total_all": oracle_total_all,
            "oracle_local_rows": oracle_local_rows,
            "oracle_by_src_format": oracle_by_src_format,
            "oracle_by_sn": oracle_by_sn,
            "all_oracle_event_types_global": all_oracle_event_types_global,
        }
    finally:
        conn.close()


def _load_glossary_for_events(
    glossary_db: str,
) -> Tuple[Dict[int, Dict[str, str]], Dict[str, List[Dict[str, Any]]], Dict[str, Dict[str, Set[str]]]]:
    """Читает glossary_en.db -> (term_by_id, event_dfns_by_spec, all_dfns_by_spec_term)."""
    term_by_id: Dict[int, Dict[str, str]] = {}
    event_dfns_by_spec: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    all_dfns_by_spec_term: Dict[str, Dict[str, Set[str]]] = collections.defaultdict(
        lambda: collections.defaultdict(set)
    )
    conn = _open_ro_sqlite(glossary_db)
    try:
        rows = conn.execute(
            """
            SELECT term_id, canonical_key, canonical_term, defining_spec,
                   dfn_type, dfn_for, dfn_slot_id, dfn_chapter
            FROM glossary_en
            """
        )
        for r in rows:
            tid = int(r["term_id"])
            ckey = str(r["canonical_key"] or "")
            cterm = str(r["canonical_term"] or "").strip()
            dspec = str(r["defining_spec"] or "").strip()
            dtype = str(r["dfn_type"] or "").strip().lower()
            dfor = str(r["dfn_for"] or "").strip()
            term_by_id[tid] = {
                "canonical_key": ckey,
                "canonical_term": cterm,
                "defining_spec": dspec,
                "dfn_type": dtype,
                "dfn_for": dfor,
            }
            if dspec and cterm:
                all_dfns_by_spec_term[dspec][cterm.lower()].add(dtype or "dfn")
                if dtype == "event":
                    event_dfns_by_spec[dspec].append({
                        "term_id": tid,
                        "event_type": cterm,
                        "frag": _frag_from_url(ckey),
                        "dfn_for": dfor,
                        "dfn_slot_id": str(r["dfn_slot_id"] or ""),
                        "dfn_chapter": str(r["dfn_chapter"] or ""),
                    })
    finally:
        conn.close()
    return term_by_id, event_dfns_by_spec, all_dfns_by_spec_term


def _collect_slot_interfaces_and_targets(
    slot_ids: List[str],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
) -> Tuple[Set[str], Set[str]]:
    interfaces: Set[str] = set()
    targets: Set[str] = set()
    for sid in slot_ids:
        for tid, _is_dfn in links_by_slot.get(sid, []):
            t = term_by_id.get(tid)
            if not t:
                continue
            dtype = t["dfn_type"]
            cname = t["canonical_term"].strip()
            if not cname:
                continue
            if is_event_interface_name(cname):
                interfaces.add(cname)
            elif dtype in ("interface", "mixin"):
                targets.add(cname)
    return interfaces, targets


def _gather_context_slot_ids(
    slot_rec: Dict[str, Any],
    slots_by_uid: Dict[str, List[Dict[str, Any]]],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
) -> List[str]:
    """Для ячейки таблицы собирает соседние ячейки строки до следующего dfn_type='event'."""
    sid = slot_rec["slot_id"]
    if slot_rec["role"] != "table_cell" or not slot_rec["unit_id"]:
        return [sid]
    unit_slots = slots_by_uid.get(slot_rec["unit_id"], [])
    idx = -1
    for i, s in enumerate(unit_slots):
        if s["slot_id"] == sid:
            idx = i
            break
    if idx == -1:
        return [sid]
    ctx = [sid]
    for nxt in unit_slots[idx + 1:idx + 6]:
        if nxt["role"] != "table_cell":
            break
        has_new_event_dfn = False
        for tid, is_dfn in links_by_slot.get(nxt["slot_id"], []):
            if is_dfn == 1:
                t = term_by_id.get(tid)
                if t and t["dfn_type"] == "event":
                    has_new_event_dfn = True
                    break
        if has_new_event_dfn:
            break
        ctx.append(nxt["slot_id"])
    return ctx







def _apply_event_role_cell(
    entry: Dict[str, Any],
    role: str,
    cell: Dict[str, Any],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
) -> None:
    txt = strip_slot_markers(cell["orig"])
    if role == "interface":
        ifaces, _ = _collect_slot_interfaces_and_targets([cell["slot_id"]], links_by_slot, term_by_id)
        entry["interfaces"].update(ifaces)
        for tok in extract_pascal_identifiers(txt):
            if is_event_interface_name(tok):
                entry["interfaces"].add(tok)
    elif role == "targets":
        _, tgts = _collect_slot_interfaces_and_targets([cell["slot_id"]], links_by_slot, term_by_id)
        entry["targets"].update(tgts)
        for tok in extract_pascal_identifiers(txt):
            if not is_event_interface_name(tok):
                entry["targets"].add(tok)
    elif role in ("bubbles", "cancelable", "composed"):
        fval = parse_table_bool(txt)
        if fval in (0, 1):
            entry[f"{role}_vals"].add(fval)


def _extract_vertical_event_table(
    cells: List[Dict[str, Any]],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
    ensure_entry_fn: Any,
) -> bool:
    """Парсит вертикальную паспорт-таблицу события через spec_table_kit.parse_kv_table."""
    grouped = parse_kv_table(cells, EVENT_TABLE_COL_ALIASES, "event", EVENT_TABLE_REQUIRED_SIGNALS)
    if not grouped:
        return False
    ev_cell = grouped["event"][0]
    ev_raw = strip_slot_markers(ev_cell["orig"]).strip()
    if not ev_raw:
        return False
    ev_cand = ev_raw.split()[0].strip(",.;:()\"'`")
    if not is_valid_event_token(ev_cand):
        return False
    entry = ensure_entry_fn(ev_cand, "summary_table")
    if not entry["sample_slot_id"]:
        entry["sample_slot_id"] = ev_cell["slot_id"]
    for role, val_cells in grouped.items():
        if role == "event":
            continue
        for vc in val_cells:
            _apply_event_role_cell(entry, role, vc, links_by_slot, term_by_id)
    return True


def _extract_events_from_tables(
    table_unit_ids: List[str],
    slots_by_uid: Dict[str, List[Dict[str, Any]]],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
    ensure_entry_fn: Any,
) -> int:
    """Извлекает события из горизонтальных и вертикальных сводных таблиц через spec_table_kit."""
    tables_matched = 0
    for uid in table_unit_ids:
        cells = [s for s in slots_by_uid.get(uid, []) if s["role"] == "table_cell"]
        if not cells:
            continue
        if _extract_vertical_event_table(cells, links_by_slot, term_by_id, ensure_entry_fn):
            tables_matched += 1
            continue
        ncols, col_map = detect_grid_header(cells, EVENT_TABLE_COL_ALIASES, "event", EVENT_TABLE_REQUIRED_SIGNALS)
        if ncols == 0:
            continue
        tables_matched += 1
        for ev_cand, row_map in iter_grid_rows(cells, ncols, col_map, "event", single_event_token_validator):
            entry = ensure_entry_fn(ev_cand, "summary_table")
            if not entry["sample_slot_id"]:
                entry["sample_slot_id"] = row_map["event"]["slot_id"]
            for role, cell in row_map.items():
                if role != "event":
                    _apply_event_role_cell(entry, role, cell, links_by_slot, term_by_id)
    return tables_matched


def _extract_events_from_dfns(
    spec_event_dfns: List[Dict[str, Any]],
    slot_by_id: Dict[str, Dict[str, Any]],
    slots_by_uid: Dict[str, List[Dict[str, Any]]],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
    ensure_entry_fn: Any,
) -> None:
    """Канал 1: dfn_type='event' из glossary_en с привязкой к слоту spec_core.db."""
    for d in spec_event_dfns:
        ev_name = d["event_type"]
        if not ev_name:
            continue
        entry = ensure_entry_fn(ev_name, "dfn_event")
        if d["frag"]:
            entry["frags"].add(d["frag"].lower())
        for tgt in _split_dfn_for(d["dfn_for"]):
            entry["targets"].add(tgt)
        raw_sid = d["dfn_slot_id"]
        sid = raw_sid.split(":", 1)[-1] if ":" in raw_sid else raw_sid
        if sid and not entry["sample_slot_id"]:
            entry["sample_slot_id"] = sid
        srec = slot_by_id.get(sid)
        if srec is None:
            continue
        ctx_ids = _gather_context_slot_ids(srec, slots_by_uid, links_by_slot, term_by_id)
        ifaces, tgts = _collect_slot_interfaces_and_targets(ctx_ids, links_by_slot, term_by_id)
        entry["interfaces"].update(ifaces)
        entry["targets"].update(tgts)
        ctx_clean = " ".join(strip_slot_markers(slot_by_id[c]["orig"]) for c in ctx_ids)
        for tok in extract_pascal_identifiers(ctx_clean):
            if is_event_interface_name(tok):
                entry["interfaces"].add(tok)
        flags = extract_event_flags_from_text(ctx_clean.lower())
        for k in ("bubbles", "cancelable", "composed"):
            if flags[k] in (0, 1):
                entry[f"{k}_vals"].add(flags[k])


def _extract_events_from_fire_prose(
    all_slots: List[Dict[str, Any]],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
    ensure_entry_fn: Any,
) -> None:
    """Канал 3: 'fire ... event named <name>' в нормативных слотах спеки (исключая example/note)."""
    for srec in all_slots:
        if srec["unit_kind"] in ("example", "note"):
            continue
        ev_names = _extract_event_names_from_slot_orig(srec["orig"])
        if not ev_names:
            continue
        ifaces, tgts = _collect_slot_interfaces_and_targets([srec["slot_id"]], links_by_slot, term_by_id)
        clean = strip_slot_markers(srec["orig"])
        for tok in extract_pascal_identifiers(clean):
            if is_event_interface_name(tok):
                ifaces.add(tok)
        flags = extract_event_flags_from_text(clean.lower())
        for ev_name in ev_names:
            entry = ensure_entry_fn(ev_name, "fire_event_prose")
            if not entry["sample_slot_id"]:
                entry["sample_slot_id"] = srec["slot_id"]
            entry["interfaces"].update(ifaces)
            entry["targets"].update(tgts)
            for k in ("bubbles", "cancelable", "composed"):
                if flags[k] in (0, 1):
                    entry[f"{k}_vals"].add(flags[k])


def _extract_local_events(
    spec_db: str,
    spec_event_dfns: List[Dict[str, Any]],
    term_by_id: Dict[int, Dict[str, str]],
) -> Dict[str, Dict[str, Any]]:
    """Извлекает события строго из spec_core.db + glossary_en (dfn_event + summary_table + fire_prose)."""
    conn = _open_ro_sqlite(spec_db)
    try:
        slot_by_id: Dict[str, Dict[str, Any]] = {}
        slots_by_uid: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        all_slots: List[Dict[str, Any]] = []
        for r in conn.execute("SELECT slot_id, slot_ord, chapter, role, unit_kind, unit_id, orig FROM slots ORDER BY slot_ord"):
            rec = {
                "slot_id": str(r["slot_id"]),
                "slot_ord": int(r["slot_ord"]),
                "chapter": str(r["chapter"]),
                "role": str(r["role"] or ""),
                "unit_kind": str(r["unit_kind"] or ""),
                "unit_id": str(r["unit_id"] or ""),
                "orig": str(r["orig"] or ""),
            }
            slot_by_id[rec["slot_id"]] = rec
            all_slots.append(rec)
            if rec["unit_id"]:
                slots_by_uid[rec["unit_id"]].append(rec)

        table_unit_ids: List[str] = [
            str(r["unit_id"])
            for r in conn.execute("SELECT unit_id FROM units WHERE entity_type IN ('table', 'spec_def')")
        ]
        links_by_slot: Dict[str, List[Tuple[int, int]]] = collections.defaultdict(list)
        for r in conn.execute("SELECT slot_id, term_id, is_dfn FROM slot_links WHERE term_id != 0"):
            links_by_slot[str(r["slot_id"])].append((int(r["term_id"]), int(r["is_dfn"] or 0)))
    finally:
        conn.close()

    local_map: Dict[str, Dict[str, Any]] = {}

    def _ensure_entry(ev_name: str, source: str) -> Dict[str, Any]:
        key = ev_name.lower()
        entry = local_map.get(key)
        if entry is None:
            entry = {
                "event_type": ev_name,
                "sources": set(),
                "interfaces": set(),
                "targets": set(),
                "frags": set(),
                "bubbles_vals": set(),
                "cancelable_vals": set(),
                "composed_vals": set(),
                "sample_slot_id": "",
            }
            local_map[key] = entry
        entry["sources"].add(source)
        return entry

    _extract_events_from_dfns(spec_event_dfns, slot_by_id, slots_by_uid, links_by_slot, term_by_id, _ensure_entry)
    _extract_events_from_tables(table_unit_ids, slots_by_uid, links_by_slot, term_by_id, _ensure_entry)
    _extract_events_from_fire_prose(all_slots, links_by_slot, term_by_id, _ensure_entry)
    return local_map


def _classify_fn_reason(
    ev_key: str,
    ora: Dict[str, Any],
    spec_all_dfns: Dict[str, Set[str]],
) -> str:
    src_tag = "+".join(sorted(ora["src_formats"]))
    if ev_key in spec_all_dfns:
        other_types = "+".join(sorted(spec_all_dfns[ev_key]))
        return f"dfn_other_type:{other_types}|src:{src_tag}"
    return f"no_event_dfn_or_fire|src:{src_tag}"


def _classify_fp_reason(
    ev_key: str,
    loc: Dict[str, Any],
    all_oracle_global: Set[str],
) -> str:
    src_tag = "+".join(sorted(loc["sources"]))
    in_other = "known_other_spec" if ev_key in all_oracle_global else "not_in_oracle_anywhere"
    return f"{src_tag}|{in_other}"


class AuditEventsVsCuratedAutomaton(BaseAutomaton):
    NAME = "audit_events_vs_curated"
    DESCRIPTION = (
        "Детерминированный аудит слоя events (event_type, interface, targets, "
        "bubbles/cancelable/composed) в db_v2/store/ против webref_curated.db:events."
    )
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--curated-db",
            default=os.path.join(_ROOT_DIR, "webref", "webref_curated.db"),
            help="Путь к webref/webref_curated.db",
        )
        self.parser.add_argument(
            "--store-dir",
            default=os.path.join(_ROOT_DIR, "db_v2", "store"),
            help="Путь к db_v2/store",
        )
        self.parser.add_argument(
            "--specs",
            default="",
            help="Опциональный фильтр спек через запятую (spec_id или shortname)",
        )

    def validate_inputs(self) -> None:
        self.curated_db = self.fail_fast_file(self.args.curated_db, "Oracle webref_curated.db")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "Хранилище db_v2/store")
        self.glossary_db = self.fail_fast_file(
            os.path.join(self.store_dir, "glossary_en.db"),
            "Глоссарий glossary_en.db",
        )
        self.specs_dir = self.fail_fast_dir(os.path.join(self.store_dir, "specs"), "Папка db_v2/store/specs")
        self.spec_filter: Optional[Set[str]] = None
        if self.args.specs.strip():
            self.spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()}

    def _render_report_md(
        self,
        summary: Dict[str, Any],
        oracle_by_src_format: List[Dict[str, Any]],
        per_spec: List[Dict[str, Any]],
        fn_clusters: Dict[str, Any],
        fp_clusters: Dict[str, Any],
    ) -> str:
        md = self.create_markdown_report("Аудит слоя events: db_v2/store vs webref_curated.db")
        md.h2("1. Глобальная сводка")
        md.kv([
            ("Локальных спек (всего / с событиями в оракуле)", f"{summary['mapped_specs_count']} / {summary['specs_with_oracle_events']}"),
            ("Oracle events (всего в БД / строк на локальных спеках / уникальных ключей)", f"{summary['oracle_total_all']} / {summary['oracle_local_rows']} / {summary['oracle_unique_keys_count']}"),
            ("Local events извлечено (всего / из dfn_event / только fire_prose)", f"{summary['local_events_count']} / {summary['local_from_dfn_count']} / {summary['local_prose_only_count']}"),
            ("Matched по event_type (Recall / Precision)", f"{summary['matched_type_count']} / {summary['oracle_unique_keys_count']} ({summary['type_recall_pct']}%) | Precision {summary['type_precision_pct']}%"),
            ("FN / FP", f"{summary['fn_count']} / {summary['fp_count']}"),
            ("Interface match (exact / +default Event)", f"{summary['iface_matched_count']} / {summary['iface_comparable_count']} ({summary['iface_accuracy_pct']}%) | +default Event: {summary['iface_with_default_matched_count']} ({summary['iface_with_default_accuracy_pct']}%)"),
            ("Targets overlap (any match)", f"{summary['target_matched_count']} / {summary['target_comparable_count']} ({summary['target_accuracy_pct']}%)"),
            ("Flags match (bubbles / cancelable / composed)", f"{summary['bubbles_matched_count']}/{summary['bubbles_comparable_count']} ({summary['bubbles_accuracy_pct']}%) | {summary['cancelable_matched_count']}/{summary['cancelable_comparable_count']} ({summary['cancelable_accuracy_pct']}%) | {summary['composed_matched_count']}/{summary['composed_comparable_count']} ({summary['composed_accuracy_pct']}%)"),
        ])

        md.h2("2. Разведка оракула: распределение по src_format (на локальных спеках)")
        md.table(
            oracle_by_src_format,
            [
                ("src_format", "src_format", "l"),
                ("rows_count", "Строк", "r"),
            ],
        )

        md.h2("3. Матрица по спецификациям (где есть oracle или local events)")
        active_specs = [r for r in per_spec if r["oracle_keys"] > 0 or r["local_events"] > 0]
        md.table(
            active_specs,
            [
                ("spec_id", "spec_id", "l"),
                ("oracle_rows", "OraRows", "r"),
                ("oracle_keys", "OraKeys", "r"),
                ("local_events", "Local", "r"),
                ("matched_type", "Match", "r"),
                ("fn_count", "FN", "r"),
                ("fp_count", "FP", "r"),
                ("recall_pct", "Recall %", "r", "{:.2f}"),
                ("iface_matched", "IfaceOK", "r"),
            ],
        )

        md.h2("4. Кластеры FN")
        md.note(self.format_residual_clusters_markdown(
            fn_clusters, title="TOP_FN_CLUSTERS", weight_label="Событий", weight_unit="", group_label="Спек"
        ))

        md.h2("5. Кластеры FP")
        md.note(self.format_residual_clusters_markdown(
            fp_clusters, title="TOP_FP_CLUSTERS", weight_label="Событий", weight_unit="", group_label="Спек"
        ))
        return md.save()

    def process(self) -> Dict[str, Any]:
        self.logger.to_both(f"[*] Загрузка оракула events: {_rel_posix(self.curated_db)}")
        ora_data = _load_curated_events(self.curated_db, self.spec_filter)
        mapped_specs = ora_data["mapped_specs"]
        oracle_by_sn = ora_data["oracle_by_sn"]
        all_oracle_global = ora_data["all_oracle_event_types_global"]

        self.logger.to_both(f"[*] Загрузка glossary_en.db: {_rel_posix(self.glossary_db)}")
        term_by_id, event_dfns_by_spec, all_dfns_by_spec_term = _load_glossary_for_events(self.glossary_db)

        per_spec: List[Dict[str, Any]] = []
        fn_items: List[Dict[str, Any]] = []
        fp_items: List[Dict[str, Any]] = []
        iface_mismatches: List[Dict[str, Any]] = []

        totals = {
            "specs_with_oracle_events": 0,
            "oracle_unique_keys_count": 0,
            "local_events_count": 0,
            "local_from_dfn_count": 0,
            "local_prose_only_count": 0,
            "matched_type_count": 0,
            "fn_count": 0,
            "fp_count": 0,
            "iface_comparable_count": 0,
            "iface_matched_count": 0,
            "iface_with_default_matched_count": 0,
            "target_comparable_count": 0,
            "target_matched_count": 0,
            "bubbles_comparable_count": 0,
            "bubbles_matched_count": 0,
            "cancelable_comparable_count": 0,
            "cancelable_matched_count": 0,
            "composed_comparable_count": 0,
            "composed_matched_count": 0,
        }

        for sp in mapped_specs:
            sn = sp["shortname"]
            sid = sp["spec_id"]
            spec_db = os.path.join(self.specs_dir, f"{sid}.db")
            if not os.path.isfile(spec_db):
                raise FileNotFoundError(f"Отсутствует БД спеки: {spec_db}")

            ora_map = oracle_by_sn.get(sn, {})
            loc_map = _extract_local_events(spec_db, event_dfns_by_spec.get(sid, []), term_by_id)

            ora_rows_sp = sum(v["rows_count"] for v in ora_map.values())
            if ora_map:
                totals["specs_with_oracle_events"] += 1

            loc_dfn_sp = sum(1 for v in loc_map.values() if "dfn_event" in v["sources"])
            loc_prose_only_sp = len(loc_map) - loc_dfn_sp
            totals["oracle_unique_keys_count"] += len(ora_map)
            totals["local_events_count"] += len(loc_map)
            totals["local_from_dfn_count"] += loc_dfn_sp
            totals["local_prose_only_count"] += loc_prose_only_sp

            matched_sp = 0
            fn_sp = 0
            fp_sp = 0
            iface_ok_sp = 0

            for ev_key, ora in sorted(ora_map.items()):
                loc = loc_map.get(ev_key)
                if loc is None:
                    fn_sp += 1
                    reason = _classify_fn_reason(ev_key, ora, all_dfns_by_spec_term.get(sid, {}))
                    fn_items.append({
                        "spec_id": sid,
                        "shortname": sn,
                        "event_type": ora["event_type"],
                        "oracle_interfaces": sorted(ora["interfaces"]),
                        "oracle_targets": sorted(ora["targets"]),
                        "src_formats": sorted(ora["src_formats"]),
                        "href_sample": sorted(ora["hrefs"])[0] if ora["hrefs"] else "",
                        "reason": reason,
                        "weight": 1,
                    })
                    continue

                matched_sp += 1
                if ora["interfaces"]:
                    totals["iface_comparable_count"] += 1
                    ora_if_low = {x.lower() for x in ora["interfaces"]}
                    loc_if_low = {x.lower() for x in loc["interfaces"]}
                    if ora_if_low & loc_if_low:
                        totals["iface_matched_count"] += 1
                        totals["iface_with_default_matched_count"] += 1
                        iface_ok_sp += 1
                    else:
                        if (not loc_if_low) and ("event" in ora_if_low):
                            totals["iface_with_default_matched_count"] += 1
                        iface_mismatches.append({
                            "spec_id": sid,
                            "event_type": ora["event_type"],
                            "oracle_interfaces": sorted(ora["interfaces"]),
                            "local_interfaces": sorted(loc["interfaces"]),
                            "local_sources": sorted(loc["sources"]),
                            "sample_slot_id": loc["sample_slot_id"],
                        })

                if ora["targets"]:
                    totals["target_comparable_count"] += 1
                    ora_t_low = {x.lower() for x in ora["targets"]}
                    loc_t_low = {x.lower() for x in loc["targets"]}
                    if ora_t_low & loc_t_low:
                        totals["target_matched_count"] += 1

                for fk in ("bubbles", "cancelable", "composed"):
                    if ora[f"{fk}_vals"]:
                        totals[f"{fk}_comparable_count"] += 1
                        if ora[f"{fk}_vals"] & loc[f"{fk}_vals"]:
                            totals[f"{fk}_matched_count"] += 1

            for ev_key, loc in sorted(loc_map.items()):
                if ev_key in ora_map:
                    continue
                fp_sp += 1
                reason = _classify_fp_reason(ev_key, loc, all_oracle_global)
                if_str = ",".join(sorted(loc["interfaces"])) or "-"
                tg_str = ",".join(sorted(loc["targets"])) or "-"
                fp_items.append({
                    "spec_id": sid,
                    "shortname": sn,
                    "event_type": loc["event_type"],
                    "local_sources": sorted(loc["sources"]),
                    "context_summary": f"ifaces={if_str}; targets={tg_str}",
                    "sample_slot_id": loc["sample_slot_id"],
                    "reason": reason,
                    "weight": 1,
                })

            totals["matched_type_count"] += matched_sp
            totals["fn_count"] += fn_sp
            totals["fp_count"] += fp_sp

            per_spec.append({
                "spec_id": sid,
                "shortname": sn,
                "oracle_rows": ora_rows_sp,
                "oracle_keys": len(ora_map),
                "local_events": len(loc_map),
                "local_dfn": loc_dfn_sp,
                "local_prose_only": loc_prose_only_sp,
                "matched_type": matched_sp,
                "fn_count": fn_sp,
                "fp_count": fp_sp,
                "iface_matched": iface_ok_sp,
                "recall_pct": _pct(matched_sp, len(ora_map)),
            })

        summary: Dict[str, Any] = {
            "mapped_specs_count": len(mapped_specs),
            "oracle_total_all": ora_data["oracle_total_all"],
            "oracle_local_rows": ora_data["oracle_local_rows"],
            **totals,
            "type_recall_pct": _pct(totals["matched_type_count"], totals["oracle_unique_keys_count"]),
            "type_precision_pct": _pct(totals["matched_type_count"], totals["local_events_count"]),
            "iface_accuracy_pct": _pct(totals["iface_matched_count"], totals["iface_comparable_count"]),
            "iface_with_default_accuracy_pct": _pct(
                totals["iface_with_default_matched_count"], totals["iface_comparable_count"]
            ),
            "target_accuracy_pct": _pct(totals["target_matched_count"], totals["target_comparable_count"]),
            "bubbles_accuracy_pct": _pct(totals["bubbles_matched_count"], totals["bubbles_comparable_count"]),
            "cancelable_accuracy_pct": _pct(totals["cancelable_matched_count"], totals["cancelable_comparable_count"]),
            "composed_accuracy_pct": _pct(totals["composed_matched_count"], totals["composed_comparable_count"]),
        }

        fn_clusters = self.summarize_residual_clusters(
            fn_items, pattern_key="reason", weight_key="weight", group_key="spec_id", top_k=25, example_key="event_type"
        )
        fp_clusters = self.summarize_residual_clusters(
            fp_items, pattern_key="reason", weight_key="weight", group_key="spec_id", top_k=25, example_key="event_type"
        )
        md_path = self._render_report_md(
            summary, ora_data["oracle_by_src_format"], per_spec, fn_clusters, fp_clusters
        )

        self.logger.to_both(
            f"[+] Events audit: matched={summary['matched_type_count']}/{summary['oracle_unique_keys_count']} "
            f"({summary['type_recall_pct']}% recall, {summary['type_precision_pct']}% prec) | "
            f"FN={summary['fn_count']} FP={summary['fp_count']} | "
            f"iface={summary['iface_accuracy_pct']}% (+default {summary['iface_with_default_accuracy_pct']}%)"
        )
        self.logger.to_both(f"[+] Отчёт MD: {_rel_posix(md_path)}")

        return {
            **summary,
            "oracle_by_src_format": ora_data["oracle_by_src_format"],
            "per_spec": per_spec,
            "fn_items": fn_items,
            "fp_items": fp_items,
            "iface_mismatches": iface_mismatches,
            "iface_mismatches_count": len(iface_mismatches),
            "fn_clusters": fn_clusters,
            "fp_clusters": fp_clusters,
            "report_md": _rel_posix(md_path),
        }


if __name__ == "__main__":
    AuditEventsVsCuratedAutomaton().run()
