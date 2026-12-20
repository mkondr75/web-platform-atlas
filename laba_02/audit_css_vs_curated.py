import collections
import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from spec_table_kit import parse_css_passport_table

CSS_DFN_TYPE_TO_KIND: Dict[str, str] = {
    "property": "property",
    "descriptor": "descriptor",
    "at-rule": "atrule",
    "selector": "selector",
    "type": "value",
    "function": "value",
    "value": "value",
}

CSS_ITEM_KINDS: Tuple[str, ...] = ("property", "atrule", "descriptor", "selector", "value")

PASSPORT_COMPARE_FIELDS: Tuple[str, ...] = (
    "syntax",
    "initial",
    "inherited",
    "applies_to",
    "computed_value",
    "animation_type",
)


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _norm_ws(text: str) -> str:
    return " ".join((text or "").split())


def _norm_token(text: str) -> str:
    return _norm_ws(text).lower()


def _pct(num: int, den: int) -> float:
    return round((100.0 * num / den), 2) if den > 0 else 0.0


def _split_dfn_for(dfn_for: str) -> List[str]:
    raw = _norm_ws(dfn_for)
    if not raw:
        return [""]
    parts = [p.strip(" ,;:`'\"") for p in raw.split(",") if p.strip(" ,;:`'\"")]
    return parts if parts else [""]


def _spec_family_prefix(shortname: str) -> str:
    """Возвращает базовое имя семейства спеки без финального -<digit> (например css-display-3 -> css-display)."""
    parts = shortname.rsplit("-", 1)
    if len(parts) == 2 and parts[1].isdigit():
        return parts[0]
    return shortname


def _load_curated_css(
    curated_db: str,
    spec_filter: Optional[Set[str]],
) -> Dict[str, Any]:
    """Загружает маппинг локальных 41 спеки и все строки css_items из webref_curated.db."""
    conn = _open_ro_sqlite(curated_db)
    try:
        mapped_specs: List[Dict[str, Any]] = []
        sn_to_spec_id: Dict[str, str] = {}
        for r in conn.execute("SELECT shortname, spec_id FROM specs"):
            sn = str(r["shortname"] or "")
            sid = str(r["spec_id"] or "")
            if not sid:
                continue
            if spec_filter and (sid not in spec_filter and sn not in spec_filter):
                continue
            mapped_specs.append({"shortname": sn, "spec_id": sid})
            sn_to_spec_id[sn] = sid
        mapped_specs.sort(key=lambda x: x["spec_id"])
        local_sns = set(sn_to_spec_id.keys())

        oracle_total_all = 0
        oracle_local_rows = 0
        oracle_all_sn_counts: Dict[str, int] = collections.Counter()
        all_oracle_global_keys: Set[Tuple[str, str]] = set()
        oracle_by_sn: Dict[str, Dict[Tuple[str, str, str], Dict[str, Any]]] = {
            sn: {} for sn in local_sns
        }

        query = (
            "SELECT shortname, item_kind, parent_name, name, href, "
            "syntax, initial, inherited, applies_to, computed_value, animation_type, "
            "longhands_json, values_json "
            "FROM css_items"
        )
        for r in conn.execute(query):
            oracle_total_all += 1
            sn = str(r["shortname"] or "")
            oracle_all_sn_counts[sn] += 1
            kind = str(r["item_kind"] or "").strip().lower()
            name = _norm_ws(str(r["name"] or ""))
            if name:
                all_oracle_global_keys.add((kind, name.lower()))
            if sn not in local_sns:
                continue
            oracle_local_rows += 1
            parent = _norm_ws(str(r["parent_name"] or ""))
            key = (kind, parent.lower(), name.lower())
            bucket = oracle_by_sn[sn].get(key)
            if bucket is None:
                bucket = {
                    "item_kind": kind,
                    "parent_name": parent,
                    "name": name,
                    "rows_count": 0,
                    "href": str(r["href"] or ""),
                    "syntax": _norm_ws(str(r["syntax"] or "")),
                    "initial": _norm_ws(str(r["initial"] or "")),
                    "inherited": _norm_ws(str(r["inherited"] or "")),
                    "applies_to": _norm_ws(str(r["applies_to"] or "")),
                    "computed_value": _norm_ws(str(r["computed_value"] or "")),
                    "animation_type": _norm_ws(str(r["animation_type"] or "")),
                    "values_count": len(json.loads(str(r["values_json"] or "[]"))),
                }
                oracle_by_sn[sn][key] = bucket
            else:
                for field in PASSPORT_COMPARE_FIELDS:
                    if not bucket[field]:
                        bucket[field] = _norm_ws(str(r[field] or ""))
            bucket["rows_count"] += 1

        family_to_oracle_sns: Dict[str, List[str]] = collections.defaultdict(list)
        for sn in sorted(oracle_all_sn_counts.keys()):
            family_to_oracle_sns[_spec_family_prefix(sn)].append(sn)

        version_drift_candidates: List[Dict[str, Any]] = []
        for sp in mapped_specs:
            sn = sp["shortname"]
            if oracle_by_sn[sn]:
                continue
            fam = _spec_family_prefix(sn)
            siblings = [
                f"{other}({oracle_all_sn_counts[other]})"
                for other in family_to_oracle_sns.get(fam, [])
                if other != sn
            ]
            if siblings:
                version_drift_candidates.append({
                    "spec_id": sp["spec_id"],
                    "shortname": sn,
                    "family": fam,
                    "oracle_siblings": ", ".join(siblings),
                })

        return {
            "mapped_specs": mapped_specs,
            "sn_to_spec_id": sn_to_spec_id,
            "oracle_total_all": oracle_total_all,
            "oracle_local_rows": oracle_local_rows,
            "oracle_by_sn": oracle_by_sn,
            "all_oracle_global_keys": all_oracle_global_keys,
            "version_drift_candidates": version_drift_candidates,
        }
    finally:
        conn.close()


def _load_glossary_css_dfns(
    glossary_db: str,
) -> Tuple[Dict[str, List[Dict[str, str]]], Dict[str, Dict[str, int]]]:
    """Загружает CSS-определения и распределение dfn_type по спекам из glossary_en.db."""
    css_dfns_by_spec: Dict[str, List[Dict[str, str]]] = collections.defaultdict(list)
    dfn_types_by_spec: Dict[str, Dict[str, int]] = collections.defaultdict(collections.Counter)
    conn = _open_ro_sqlite(glossary_db)
    try:
        rows = conn.execute(
            "SELECT defining_spec, canonical_term, dfn_type, dfn_for, canonical_key "
            "FROM glossary_en"
        )
        for r in rows:
            dspec = str(r["defining_spec"] or "").strip()
            if not dspec:
                continue
            dtype = str(r["dfn_type"] or "").strip().lower()
            dfn_types_by_spec[dspec][dtype or "(empty)"] += 1
            if dtype in CSS_DFN_TYPE_TO_KIND:
                css_dfns_by_spec[dspec].append({
                    "term": _norm_ws(str(r["canonical_term"] or "")),
                    "dfn_type": dtype,
                    "dfn_for": _norm_ws(str(r["dfn_for"] or "")),
                    "href": str(r["canonical_key"] or "").strip(),
                })
    finally:
        conn.close()
    return css_dfns_by_spec, dfn_types_by_spec


def _merge_local_item(
    local_items: Dict[Tuple[str, str, str], Dict[str, Any]],
    kind: str,
    parent_name: str,
    name: str,
    source: str,
    fields: Optional[Dict[str, str]] = None,
    sample_slot_id: str = "",
) -> None:
    key = (kind, parent_name.lower(), name.lower())
    entry = local_items.get(key)
    if entry is None:
        entry = {
            "item_kind": kind,
            "parent_name": parent_name,
            "name": name,
            "sources": set(),
            "sample_slot_id": sample_slot_id,
            "syntax": "",
            "initial": "",
            "inherited": "",
            "applies_to": "",
            "computed_value": "",
            "animation_type": "",
        }
        local_items[key] = entry
    entry["sources"].add(source)
    if sample_slot_id and not entry["sample_slot_id"]:
        entry["sample_slot_id"] = sample_slot_id
    if fields:
        for f in PASSPORT_COMPARE_FIELDS:
            val = fields.get(f, "")
            if val and not entry[f]:
                entry[f] = val


def _extract_local_css_for_spec(
    spec_db_path: str,
    spec_dfns: List[Dict[str, str]],
) -> Dict[str, Any]:
    """Извлекает CSS-сущности из spec_core.db (spec_def/table паспорта) и glossary_en.db (dfn)."""
    local_items: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    scoped_value_names: Set[str] = set()
    passport_tables_matched = 0
    spec_def_units_total = 0

    conn = _open_ro_sqlite(spec_db_path)
    try:
        unit_rows = conn.execute(
            "SELECT unit_id, entity_type FROM units WHERE entity_type IN ('spec_def', 'table')"
        ).fetchall()
        target_uids = [str(r["unit_id"]) for r in unit_rows]
        spec_def_units_total = sum(1 for r in unit_rows if r["entity_type"] == "spec_def")

        if target_uids:
            slots_by_uid: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
            slot_rows = conn.execute(
                "SELECT slot_id, unit_id, role, orig FROM slots "
                "WHERE role = 'table_cell' AND unit_id != '' ORDER BY slot_ord"
            )
            uid_set = set(target_uids)
            for s in slot_rows:
                uid = str(s["unit_id"] or "")
                if uid in uid_set:
                    slots_by_uid[uid].append({
                        "slot_id": str(s["slot_id"] or ""),
                        "role": str(s["role"] or ""),
                        "orig": str(s["orig"] or ""),
                    })

            for uid in target_uids:
                cells = slots_by_uid.get(uid)
                if not cells:
                    continue
                parsed = parse_css_passport_table(cells)
                if not parsed:
                    continue
                passport_tables_matched += 1
                kind = parsed["item_kind"]
                fields = parsed["fields"]
                slot_id = parsed["sample_slot_id"]
                for parent in parsed["parents"]:
                    for nm in parsed["names"]:
                        _merge_local_item(
                            local_items,
                            kind=kind,
                            parent_name=parent,
                            name=nm,
                            source="spec_def_passport",
                            fields=fields,
                            sample_slot_id=slot_id,
                        )
    finally:
        conn.close()

    for dfn in spec_dfns:
        term = dfn["term"]
        if not term:
            continue
        dtype = dfn["dfn_type"]
        kind = CSS_DFN_TYPE_TO_KIND[dtype]
        dfn_for = dfn["dfn_for"]
        if dtype == "value" and dfn_for:
            scoped_value_names.add(term.lower())
            continue
        if dtype in ("function", "selector") and "(" in term and term.endswith(")"):
            term = term[: term.find("(")].strip() + "()"
        if dtype == "at-rule" and dfn_for.startswith("@"):
            kind = "descriptor"
        if kind == "descriptor":
            for parent in _split_dfn_for(dfn_for):
                _merge_local_item(
                    local_items,
                    kind=kind,
                    parent_name=parent,
                    name=term,
                    source=f"dfn:{dtype}",
                )
        else:
            _merge_local_item(
                local_items,
                kind=kind,
                parent_name="",
                name=term,
                source=f"dfn:{dtype}",
            )

    return {
        "local_items": local_items,
        "scoped_value_names": scoped_value_names,
        "passport_tables_matched": passport_tables_matched,
        "spec_def_units_total": spec_def_units_total,
    }


def _field_values_match(oracle_val: str, local_val: str) -> bool:
    o_norm = _norm_token(oracle_val)
    l_norm = _norm_token(local_val)
    if not o_norm or not l_norm:
        return False
    if o_norm == l_norm:
        return True
    # Убираем декоративные markdown-звёздочки (*|*), иногда остающиеся при рендере слотов
    l_clean = _norm_token(local_val.replace("*|*", "|"))
    return o_norm == l_clean


def _classify_fn(
    key: Tuple[str, str, str],
    local_items: Dict[Tuple[str, str, str], Dict[str, Any]],
    scoped_value_names: Set[str],
) -> str:
    kind, _parent, name = key
    for lkind, _lparent, lname in local_items.keys():
        if lname == name and lkind == kind:
            return "parent_mismatch_only"
    for lkind, _lparent, lname in local_items.keys():
        if lname == name and lkind != kind:
            return f"kind_mismatch:{lkind}"
    if kind == "value" and name in scoped_value_names:
        return "scoped_value_in_glossary"
    return "missing_in_local_passport_and_dfn"


def _classify_fp(
    key: Tuple[str, str, str],
    entry: Dict[str, Any],
    oracle_items: Dict[Tuple[str, str, str], Dict[str, Any]],
    all_oracle_global_keys: Set[Tuple[str, str]],
) -> str:
    kind, _parent, name = key
    for okind, _oparent, oname in oracle_items.keys():
        if oname == name and okind == kind:
            return "parent_mismatch_only"
    for okind, _oparent, oname in oracle_items.keys():
        if oname == name and okind != kind:
            return f"kind_mismatch:{okind}"
    if (kind, name) in all_oracle_global_keys:
        return "defined_in_other_curated_spec"
    if "spec_def_passport" in entry["sources"]:
        return "passport_not_in_oracle"
    return "dfn_not_in_oracle"


class AuditCssVsCuratedAutomaton(BaseAutomaton):
    NAME = "audit_css_vs_curated"
    DESCRIPTION = (
        "Аудит извлечения CSS-сущностей (property/atrule/descriptor/selector/value + паспорта) "
        "строго из db_v2/store/ поверх tools/spec_table_kit.py против webref_curated.db:css_items."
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
        self.curated_db = self.fail_fast_file(self.args.curated_db, "webref_curated.db")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.glossary_db = self.fail_fast_file(
            os.path.join(self.store_dir, "glossary_en.db"),
            "glossary_en.db",
        )
        self.specs_dir = self.fail_fast_dir(
            os.path.join(self.store_dir, "specs"),
            "db_v2/store/specs",
        )

    def _render_report_md(self, payload: Dict[str, Any]) -> None:
        md = self.create_markdown_report("CSS Items Audit vs webref_curated.db")
        md.h2("1. Сводные метрики")
        md.kv({
            "Локальных спек (mapped)": payload["mapped_specs_count"],
            "Спек с oracle css_items": payload["specs_with_oracle_css_count"],
            "Oracle css_items всего (776 спек)": payload["oracle_total_all"],
            "Oracle css_items в локальных спеках (строк / уник. ключей)": (
                f"{payload['oracle_local_rows']} / {payload['oracle_unique_keys_count']}"
            ),
            "Локально извлечено (уник. ключей в спеках с oracle)": payload["local_items_in_oracle_specs_count"],
            "Matched / FN / FP": (
                f"{payload['matched_count']} / {payload['fn_records_count']} / {payload['fp_records_count']}"
            ),
            "Recall / Precision": f"{payload['recall_pct']}% / {payload['precision_pct']}%",
        })

        md.h2("2. Разбивка по item_kind")
        md.table(
            payload["by_kind_summary"],
            [
                ("item_kind", "Kind", "left", None),
                ("oracle_count", "Oracle", "right", None),
                ("local_count", "Local", "right", None),
                ("matched_count", "Matched", "right", None),
                ("fn_count", "FN", "right", None),
                ("fp_count", "FP", "right", None),
                ("recall_pct", "Recall %", "right", None),
                ("precision_pct", "Prec %", "right", None),
            ],
        )

        md.h2("3. Точность паспортных полей (по совпавшим property/descriptor)")
        md.table(
            payload["passport_fields_summary"],
            [
                ("field", "Field", "left", None),
                ("oracle_nonempty_count", "Oracle non-empty", "right", None),
                ("local_nonempty_count", "Local non-empty", "right", None),
                ("exact_match_count", "Exact Match", "right", None),
                ("match_pct", "Match %", "right", None),
            ],
        )

        md.h2("4. Разбивка по спекам (с oracle css_items)")
        md.table(
            [r for r in payload["specs_summary"] if r["oracle_count"] > 0],
            [
                ("spec_id", "Spec ID", "left", None),
                ("shortname", "Shortname", "left", None),
                ("passport_tables_matched", "Passports", "right", None),
                ("oracle_count", "Oracle", "right", None),
                ("local_count", "Local", "right", None),
                ("matched_count", "Matched", "right", None),
                ("fn_count", "FN", "right", None),
                ("fp_count", "FP", "right", None),
                ("recall_pct", "Recall %", "right", None),
                ("precision_pct", "Prec %", "right", None),
            ],
        )

        if payload["version_drift_candidates"]:
            md.h2("5. Локальные спеки без css_items в curated (есть соседний уровень в curated)")
            md.table(
                payload["version_drift_candidates"],
                [
                    ("spec_id", "Local Spec ID", "left", None),
                    ("shortname", "Local Shortname", "left", None),
                    ("oracle_siblings", "Curated Siblings (rows)", "left", None),
                ],
            )

        md.h2("6. Классификация FN и FP")
        md.table(
            payload["fn_reasons_summary"],
            [
                ("reason", "FN Reason", "left", None),
                ("items_count", "Count", "right", None),
            ],
        )
        md.table(
            payload["fp_reasons_summary"],
            [
                ("reason", "FP Reason", "left", None),
                ("items_count", "Count", "right", None),
            ],
        )
        md.save()

    def process(self) -> Dict[str, Any]:
        spec_filter: Optional[Set[str]] = None
        if self.args.specs.strip():
            spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()}

        self.logger.to_both(f"[*] Загрузка oracle css_items из {self.curated_db}")
        oracle_data = _load_curated_css(self.curated_db, spec_filter)
        mapped_specs = oracle_data["mapped_specs"]
        oracle_by_sn = oracle_data["oracle_by_sn"]
        all_oracle_global_keys = oracle_data["all_oracle_global_keys"]

        self.logger.to_both(f"[*] Загрузка glossary_en.db ({len(mapped_specs)} спек)")
        css_dfns_by_spec, dfn_types_by_spec = _load_glossary_css_dfns(self.glossary_db)

        by_kind_acc: Dict[str, Dict[str, int]] = {
            k: {"oracle": 0, "local": 0, "matched": 0, "fn": 0, "fp": 0}
            for k in CSS_ITEM_KINDS
        }
        field_acc: Dict[str, Dict[str, int]] = {
            f: {"oracle_nonempty": 0, "local_nonempty": 0, "exact_match": 0}
            for f in PASSPORT_COMPARE_FIELDS
        }

        specs_summary: List[Dict[str, Any]] = []
        fn_records: List[Dict[str, Any]] = []
        fp_records: List[Dict[str, Any]] = []
        passport_mismatches: List[Dict[str, Any]] = []
        fn_reason_counter: Dict[str, int] = collections.Counter()
        fp_reason_counter: Dict[str, int] = collections.Counter()
        css_spec_dfn_types: List[Dict[str, Any]] = []

        specs_with_oracle_css_count = 0
        oracle_unique_keys_count = 0
        local_items_in_oracle_specs_count = 0
        matched_count = 0

        for sp in mapped_specs:
            sid = sp["spec_id"]
            sn = sp["shortname"]
            spec_db_path = os.path.join(self.specs_dir, f"{sid}.db")
            if not os.path.isfile(spec_db_path):
                continue

            oracle_items = oracle_by_sn.get(sn, {})
            extracted = _extract_local_css_for_spec(spec_db_path, css_dfns_by_spec.get(sid, []))
            local_items = extracted["local_items"]
            scoped_vals = extracted["scoped_value_names"]

            if oracle_items or extracted["passport_tables_matched"] > 0:
                for dt, cnt in sorted(dfn_types_by_spec.get(sid, {}).items()):
                    css_spec_dfn_types.append({
                        "spec_id": sid,
                        "dfn_type": dt,
                        "terms_count": cnt,
                    })

            o_count = len(oracle_items)
            l_count = len(local_items)
            sp_matched = 0
            sp_fn = 0
            sp_fp = 0

            if o_count > 0:
                specs_with_oracle_css_count += 1
                oracle_unique_keys_count += o_count
                local_items_in_oracle_specs_count += l_count

                for key, o_item in sorted(oracle_items.items()):
                    kind = o_item["item_kind"]
                    if kind in by_kind_acc:
                        by_kind_acc[kind]["oracle"] += 1
                    l_item = local_items.get(key)
                    if l_item is not None:
                        sp_matched += 1
                        matched_count += 1
                        if kind in by_kind_acc:
                            by_kind_acc[kind]["matched"] += 1
                        if kind in ("property", "descriptor"):
                            for f in PASSPORT_COMPARE_FIELDS:
                                o_val = o_item.get(f, "")
                                if o_val:
                                    field_acc[f]["oracle_nonempty"] += 1
                                    l_val = l_item.get(f, "")
                                    if l_val:
                                        field_acc[f]["local_nonempty"] += 1
                                        if _field_values_match(o_val, l_val):
                                            field_acc[f]["exact_match"] += 1
                                        else:
                                            passport_mismatches.append({
                                                "spec_id": sid,
                                                "item_kind": kind,
                                                "name": o_item["name"],
                                                "field": f,
                                                "oracle_val": o_val,
                                                "local_val": l_val,
                                            })
                                    else:
                                        passport_mismatches.append({
                                            "spec_id": sid,
                                            "item_kind": kind,
                                            "name": o_item["name"],
                                            "field": f,
                                            "oracle_val": o_val,
                                            "local_val": "",
                                        })
                    else:
                        sp_fn += 1
                        if kind in by_kind_acc:
                            by_kind_acc[kind]["fn"] += 1
                        reason = _classify_fn(key, local_items, scoped_vals)
                        fn_reason_counter[reason] += 1
                        fn_records.append({
                            "spec_id": sid,
                            "shortname": sn,
                            "item_kind": kind,
                            "parent_name": o_item["parent_name"] or "-",
                            "name": o_item["name"],
                            "reason": reason,
                        })

                for key, l_item in sorted(local_items.items()):
                    kind = l_item["item_kind"]
                    if kind in by_kind_acc:
                        by_kind_acc[kind]["local"] += 1
                    if key not in oracle_items:
                        sp_fp += 1
                        if kind in by_kind_acc:
                            by_kind_acc[kind]["fp"] += 1
                        reason = _classify_fp(key, l_item, oracle_items, all_oracle_global_keys)
                        fp_reason_counter[reason] += 1
                        fp_records.append({
                            "spec_id": sid,
                            "shortname": sn,
                            "item_kind": kind,
                            "parent_name": l_item["parent_name"] or "-",
                            "name": l_item["name"],
                            "sources": ",".join(sorted(l_item["sources"])),
                            "reason": reason,
                        })

            specs_summary.append({
                "spec_id": sid,
                "shortname": sn,
                "spec_def_units_total": extracted["spec_def_units_total"],
                "passport_tables_matched": extracted["passport_tables_matched"],
                "oracle_count": o_count,
                "local_count": l_count,
                "matched_count": sp_matched,
                "fn_count": sp_fn,
                "fp_count": sp_fp,
                "recall_pct": _pct(sp_matched, o_count),
                "precision_pct": _pct(sp_matched, l_count) if o_count > 0 else 0.0,
            })

        by_kind_summary = [
            {
                "item_kind": k,
                "oracle_count": acc["oracle"],
                "local_count": acc["local"],
                "matched_count": acc["matched"],
                "fn_count": acc["fn"],
                "fp_count": acc["fp"],
                "recall_pct": _pct(acc["matched"], acc["oracle"]),
                "precision_pct": _pct(acc["matched"], acc["local"]),
            }
            for k, acc in by_kind_acc.items()
        ]

        passport_fields_summary = [
            {
                "field": f,
                "oracle_nonempty_count": acc["oracle_nonempty"],
                "local_nonempty_count": acc["local_nonempty"],
                "exact_match_count": acc["exact_match"],
                "match_pct": _pct(acc["exact_match"], acc["oracle_nonempty"]),
            }
            for f, acc in field_acc.items()
        ]

        fn_reasons_summary = [
            {"reason": k, "items_count": v}
            for k, v in sorted(fn_reason_counter.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        fp_reasons_summary = [
            {"reason": k, "items_count": v}
            for k, v in sorted(fp_reason_counter.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        other_spec_fp_count = fp_reason_counter.get("defined_in_other_curated_spec", 0)
        real_fp_count = len(fp_records) - other_spec_fp_count
        real_precision_pct = _pct(matched_count, matched_count + real_fp_count)

        payload: Dict[str, Any] = {
            "mapped_specs_count": len(mapped_specs),
            "specs_with_oracle_css_count": specs_with_oracle_css_count,
            "oracle_total_all": oracle_data["oracle_total_all"],
            "oracle_local_rows": oracle_data["oracle_local_rows"],
            "oracle_unique_keys_count": oracle_unique_keys_count,
            "local_items_in_oracle_specs_count": local_items_in_oracle_specs_count,
            "matched_count": matched_count,
            "recall_pct": _pct(matched_count, oracle_unique_keys_count),
            "precision_pct": _pct(matched_count, local_items_in_oracle_specs_count),
            "other_spec_fp_count": other_spec_fp_count,
            "real_fp_count": real_fp_count,
            "real_precision_pct": real_precision_pct,
            "by_kind_summary": by_kind_summary,
            "passport_fields_summary": passport_fields_summary,
            "passport_mismatch_issues_count": len(passport_mismatches),
            "passport_mismatch_issues": passport_mismatches,
            "specs_summary": specs_summary,
            "version_drift_candidates": oracle_data["version_drift_candidates"],
            "version_drift_candidates_count": len(oracle_data["version_drift_candidates"]),
            "fn_reasons_summary": fn_reasons_summary,
            "fp_reasons_summary": fp_reasons_summary,
            "fn_records_count": len(fn_records),
            "fn_records": fn_records,
            "fp_records_count": len(fp_records),
            "fp_records": fp_records,
            "css_spec_dfn_types": css_spec_dfn_types,
            "css_spec_dfn_types_count": len(css_spec_dfn_types),
        }

        self._render_report_md(payload)
        self.logger.to_both(
            f"[+] CSS Audit: specs_with_oracle={specs_with_oracle_css_count}/{len(mapped_specs)} | "
            f"oracle_keys={oracle_unique_keys_count} | matched={matched_count} | "
            f"recall={payload['recall_pct']}% | real_prec={real_precision_pct}% (raw={payload['precision_pct']}%) | "
            f"FN={len(fn_records)} | real_FP={real_fp_count} (other_spec={other_spec_fp_count})"
        )
        return payload


if __name__ == "__main__":
    AuditCssVsCuratedAutomaton().run()
