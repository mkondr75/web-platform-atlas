import collections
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
from spec_table_kit import (
    EVENT_TABLE_COL_ALIASES,
    EVENT_TABLE_REQUIRED_SIGNALS,
    detect_grid_header,
    parse_css_passport_table,
    parse_kv_table,
    parse_table_bool,
    strip_slot_markers,
)

EMPTY_OR_DASH_TOKENS: frozenset[str] = frozenset({
    "",
    "-",
    "—",
    "–",
    "n/a",
    "none",
    "null",
    "empty",
})

SIZE_BUCKETS: Tuple[Tuple[str, int, int], ...] = (
    ("0_cells", 0, 0),
    ("1_to_10", 1, 10),
    ("11_to_40", 11, 40),
    ("41_to_100", 41, 100),
    ("101_to_500", 101, 500),
    ("501_plus", 501, 10**9),
)


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _pct(num: int, den: int) -> float:
    return round((100.0 * num / den), 2) if den > 0 else 0.0


def _size_bucket(cells_count: int) -> str:
    for label, lo, hi in SIZE_BUCKETS:
        if lo <= cells_count <= hi:
            return label
    return "501_plus"


def _is_numeric_or_codepoint(text: str) -> bool:
    """Проверяет, является ли ячейка числом, диапазоном, hex-кодом или Unicode U+XXXX без regex."""
    t = text.strip()
    if not t or len(t) > 40:
        return False
    low = t.lower()
    if low.startswith(("0x", "u+")):
        return True
    digits = sum(1 for ch in t if ch.isdigit())
    if digits == 0:
        return False
    allowed = set("0123456789abcdefABCDEFxXuU+-.,..%/% ()[]–—")
    return all(ch in allowed for ch in t) and (digits * 2 >= len(t.replace(" ", "")))


def _classify_cell_kind(orig: str, clean: str) -> str:
    """Классифицирует значение ячейки по CELL_VALUE_KINDS без regex."""
    low = clean.lower()
    if low in EMPTY_OR_DASH_TOKENS:
        return "empty_or_dash"
    if parse_table_bool(clean) in (0, 1):
        return "bool_flag"
    if _is_numeric_or_codepoint(clean):
        return "numeric_range"
    if "<L_" in orig:
        return "linked_terms"
    if "<C_" in orig and len(clean) <= 60:
        return "enum_code"
    if len(clean) > 60:
        return "prose"
    return "short_text"


def _looks_like_generic_kv(cells: List[Dict[str, Any]]) -> bool:
    """Проверяет, похожа ли таблица на 2-колоночный вертикальный KV-паспорт (без regex)."""
    n = len(cells)
    if n < 4 or n > 40 or (n % 2) != 0:
        return False
    colon_keys = 0
    short_keys = 0
    pairs = n // 2
    for i in range(0, n, 2):
        k_txt = strip_slot_markers(cells[i]["orig"]).strip()
        if not k_txt or len(k_txt) > 40:
            return False
        short_keys += 1
        if k_txt.endswith(":"):
            colon_keys += 1
    return (colon_keys * 2 >= pairs) and (short_keys == pairs)


def _looks_like_matrix_table(
    raw_class: str,
    cell_kinds: Dict[str, int],
    cells_count: int,
) -> bool:
    """Эвристический маркер 2D-матрицы решений (много bool_flag / empty_or_dash или класс matrix)."""
    rc_low = raw_class.lower()
    if "matrix" in rc_low:
        return True
    if cells_count < 12:
        return False
    bool_and_dash = cell_kinds.get("bool_flag", 0) + cell_kinds.get("empty_or_dash", 0)
    return (bool_and_dash * 100 >= cells_count * 45) and (cell_kinds.get("bool_flag", 0) >= 4)


def _classify_table_unit(
    entity_type: str,
    raw_class: str,
    unit_slots: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Классифицирует табличный/spec_def юнит по архетипу и статистике ячеек."""
    role_counts: Dict[str, int] = collections.Counter(s["role"] for s in unit_slots)
    cells = [s for s in unit_slots if s["role"] == "table_cell"]
    cells_count = len(cells)
    roles_sig = ",".join(f"{k}:{v}" for k, v in sorted(role_counts.items()))

    if cells_count == 0:
        archetype = "spec_def_non_table" if entity_type == "spec_def" else "empty_table"
        return {
            "archetype": archetype,
            "cells_count": 0,
            "roles_signature": roles_sig or "(none)",
            "cell_kinds": {},
            "dominant_cell_kind": "none",
            "first_cells_preview": "-",
        }

    cell_kinds: Dict[str, int] = collections.Counter()
    preview_parts: List[str] = []
    for idx, c in enumerate(cells):
        clean = strip_slot_markers(c["orig"]).strip()
        ck = _classify_cell_kind(c["orig"], clean)
        cell_kinds[ck] += 1
        if idx < 6:
            preview_parts.append(clean[:36])

    dominant_kind = max(cell_kinds.items(), key=lambda kv: (kv[1], kv[0]))[0]

    archetype = "row_grid:unclassified"
    if parse_css_passport_table(cells):
        archetype = "kv_passport:css"
    elif parse_kv_table(cells, EVENT_TABLE_COL_ALIASES, "event", EVENT_TABLE_REQUIRED_SIGNALS):
        archetype = "kv_passport:event"
    elif detect_grid_header(cells, EVENT_TABLE_COL_ALIASES, "event", EVENT_TABLE_REQUIRED_SIGNALS)[0] > 0:
        archetype = "row_grid:event"
    elif _looks_like_generic_kv(cells):
        archetype = "kv_passport:generic"
    elif _looks_like_matrix_table(raw_class, cell_kinds, cells_count):
        archetype = "cross_matrix:candidate"
    elif cells_count <= 40 and (cells_count % 2) == 0 and cell_kinds.get("enum_code", 0) + cell_kinds.get("numeric_range", 0) >= cells_count // 3:
        archetype = "headerless_pairs:candidate"
    elif "data" in raw_class.lower() or "complex" in raw_class.lower() or "index" in raw_class.lower():
        archetype = "row_grid:classed_data"

    return {
        "archetype": archetype,
        "cells_count": cells_count,
        "roles_signature": roles_sig,
        "cell_kinds": dict(cell_kinds),
        "dominant_cell_kind": dominant_kind,
        "first_cells_preview": " | ".join(preview_parts),
    }


class AuditTablesCorpusAutomaton(BaseAutomaton):
    NAME = "audit_tables_corpus"
    DESCRIPTION = (
        "Корпусный разведчик всех табличных и spec_def юнитов (entity_type IN ('table', 'spec_def')) "
        "по всем 41 спекам db_v2/store/ для проектирования tools/spec_table_kit.py."
    )
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--store-dir",
            default=os.path.join(_ROOT_DIR, "db_v2", "store"),
            help="Путь к db_v2/store",
        )
        self.parser.add_argument(
            "--specs",
            default="",
            help="Опциональный фильтр спек через запятую (spec_id)",
        )

    def validate_inputs(self) -> None:
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.specs_dir = self.fail_fast_dir(
            os.path.join(self.store_dir, "specs"),
            "db_v2/store/specs",
        )

    def _render_report_md(self, payload: Dict[str, Any]) -> None:
        md = self.create_markdown_report("Tables & SpecDef Corpus Audit (db_v2/store)")
        md.h2("1. Сводные метрики корпуса")
        md.kv({
            "Просканировано спек": payload["specs_scanned_count"],
            "Всего юнитов (table + spec_def)": payload["total_units"],
            "Из них entity_type='table'": payload["table_units_count"],
            "Из них entity_type='spec_def'": payload["spec_def_units_count"],
            "Юнитов с table_cell > 0": payload["units_with_cells_count"],
            "Всего слотов table_cell": payload["total_table_cells"],
        })

        md.h2("2. Распределение по архетипам")
        md.table(
            payload["archetypes_summary"],
            [
                ("archetype", "Archetype", "left", None),
                ("units_count", "Units", "right", None),
                ("share_pct", "Share %", "right", None),
                ("cells_sum", "Cells", "right", None),
            ],
        )

        md.h2("3. Распределение по CELL_VALUE_KINDS (все table_cell)")
        md.table(
            payload["cell_kinds_summary"],
            [
                ("cell_kind", "Cell Value Kind", "left", None),
                ("cells_count", "Cells", "right", None),
                ("share_pct", "Share %", "right", None),
            ],
        )

        md.h2("4. Распределение по размерам (число table_cell)")
        md.table(
            payload["size_buckets_summary"],
            [
                ("bucket", "Size Bucket", "left", None),
                ("units_count", "Units", "right", None),
            ],
        )

        md.h2("5. Топ raw_class у таблиц и spec_def")
        md.table(
            payload["raw_class_summary"][:25],
            [
                ("raw_class", "raw_class", "left", None),
                ("units_count", "Units", "right", None),
            ],
        )

        md.h2("6. Роли слотов внутри table / spec_def")
        md.table(
            payload["slot_roles_summary"],
            [
                ("role", "Slot Role", "left", None),
                ("slots_count", "Slots", "right", None),
            ],
        )

        md.h2("7. Разбивка по спекам (где есть таблицы/spec_def)")
        md.table(
            [r for r in payload["specs_summary"] if r["total_units"] > 0],
            [
                ("spec_id", "Spec ID", "left", None),
                ("table_units", "Tables", "right", None),
                ("spec_def_units", "SpecDef", "right", None),
                ("cells_sum", "Cells", "right", None),
                ("kv_passports", "KV Passports", "right", None),
                ("matrix_candidates", "Matrix Cand", "right", None),
                ("unclassified_grids", "Unclass Grid", "right", None),
            ],
        )
        md.save()

    def process(self) -> Dict[str, Any]:
        spec_filter: Optional[Set[str]] = None
        if self.args.specs.strip():
            spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()}

        db_files = sorted(
            f for f in os.listdir(self.specs_dir) if f.endswith(".db")
        )
        self.logger.to_both(f"[*] Сканирование таблиц в {len(db_files)} спеках ({self.specs_dir})")

        archetype_units: Dict[str, int] = collections.Counter()
        archetype_cells: Dict[str, int] = collections.Counter()
        cell_kinds_global: Dict[str, int] = collections.Counter()
        size_buckets_global: Dict[str, int] = collections.Counter()
        raw_class_global: Dict[str, int] = collections.Counter()
        slot_roles_global: Dict[str, int] = collections.Counter()

        specs_summary: List[Dict[str, Any]] = []
        tables_catalog: List[Dict[str, Any]] = []

        specs_scanned_count = 0
        table_units_count = 0
        spec_def_units_count = 0
        units_with_cells_count = 0
        total_table_cells = 0

        for fname in db_files:
            sid = fname[:-3]
            if spec_filter and sid not in spec_filter:
                continue
            specs_scanned_count += 1
            db_path = os.path.join(self.specs_dir, fname)

            conn = _open_ro_sqlite(db_path)
            try:
                u_rows = conn.execute(
                    "SELECT unit_id, chapter, entity_type, raw_class, slots_count "
                    "FROM units WHERE entity_type IN ('table', 'spec_def') ORDER BY chapter, slot_ord_start"
                ).fetchall()

                sp_tables = 0
                sp_sdefs = 0
                sp_cells = 0
                sp_kv = 0
                sp_matrix = 0
                sp_unclass = 0

                if u_rows:
                    uid_set = {str(r["unit_id"]) for r in u_rows}
                    slots_by_uid: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
                    for s in conn.execute(
                        "SELECT slot_id, unit_id, role, orig FROM slots WHERE unit_id != '' ORDER BY slot_ord"
                    ):
                        uid = str(s["unit_id"] or "")
                        if uid in uid_set:
                            role = str(s["role"] or "")
                            slot_roles_global[role or "(empty)"] += 1
                            slots_by_uid[uid].append({
                                "slot_id": str(s["slot_id"] or ""),
                                "role": role,
                                "orig": str(s["orig"] or ""),
                            })

                    for ur in u_rows:
                        uid = str(ur["unit_id"])
                        ch = str(ur["chapter"] or "")
                        etype = str(ur["entity_type"] or "")
                        rcls = str(ur["raw_class"] or "") or "(none)"
                        raw_class_global[rcls] += 1
                        if etype == "table":
                            table_units_count += 1
                            sp_tables += 1
                        else:
                            spec_def_units_count += 1
                            sp_sdefs += 1

                        info = _classify_table_unit(etype, rcls, slots_by_uid.get(uid, []))
                        arch = info["archetype"]
                        ccnt = info["cells_count"]

                        archetype_units[arch] += 1
                        archetype_cells[arch] += ccnt
                        size_buckets_global[_size_bucket(ccnt)] += 1
                        if ccnt > 0:
                            units_with_cells_count += 1
                            total_table_cells += ccnt
                            sp_cells += ccnt
                            for ck, cv in info["cell_kinds"].items():
                                cell_kinds_global[ck] += cv

                        if arch.startswith("kv_passport:"):
                            sp_kv += 1
                        elif arch == "cross_matrix:candidate":
                            sp_matrix += 1
                        elif arch == "row_grid:unclassified":
                            sp_unclass += 1

                        tables_catalog.append({
                            "spec_id": sid,
                            "chapter": ch,
                            "unit_id": uid,
                            "entity_type": etype,
                            "raw_class": rcls,
                            "cells_count": ccnt,
                            "roles_signature": info["roles_signature"],
                            "archetype": arch,
                            "dominant_cell_kind": info["dominant_cell_kind"],
                            "first_cells_preview": info["first_cells_preview"],
                        })

                specs_summary.append({
                    "spec_id": sid,
                    "total_units": sp_tables + sp_sdefs,
                    "table_units": sp_tables,
                    "spec_def_units": sp_sdefs,
                    "cells_sum": sp_cells,
                    "kv_passports": sp_kv,
                    "matrix_candidates": sp_matrix,
                    "unclassified_grids": sp_unclass,
                })
            finally:
                conn.close()

        total_units_count = table_units_count + spec_def_units_count

        archetypes_summary = [
            {
                "archetype": k,
                "units_count": v,
                "share_pct": _pct(v, total_units_count),
                "cells_sum": archetype_cells[k],
            }
            for k, v in sorted(archetype_units.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        cell_kinds_summary = [
            {
                "cell_kind": k,
                "cells_count": v,
                "share_pct": _pct(v, total_table_cells),
            }
            for k, v in sorted(cell_kinds_global.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        size_buckets_summary = [
            {"bucket": label, "units_count": size_buckets_global.get(label, 0)}
            for label, _, _ in SIZE_BUCKETS
        ]
        raw_class_summary = [
            {"raw_class": k, "units_count": v}
            for k, v in sorted(raw_class_global.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        slot_roles_summary = [
            {"role": k, "slots_count": v}
            for k, v in sorted(slot_roles_global.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        payload: Dict[str, Any] = {
            "specs_scanned_count": specs_scanned_count,
            "total_units": total_units_count,
            "table_units_count": table_units_count,
            "spec_def_units_count": spec_def_units_count,
            "units_with_cells_count": units_with_cells_count,
            "total_table_cells": total_table_cells,
            "archetypes_summary": archetypes_summary,
            "archetypes_summary_count": len(archetypes_summary),
            "cell_kinds_summary": cell_kinds_summary,
            "cell_kinds_summary_count": len(cell_kinds_summary),
            "size_buckets_summary": size_buckets_summary,
            "size_buckets_summary_count": len(size_buckets_summary),
            "raw_class_summary": raw_class_summary,
            "raw_class_summary_count": len(raw_class_summary),
            "slot_roles_summary": slot_roles_summary,
            "slot_roles_summary_count": len(slot_roles_summary),
            "specs_summary": specs_summary,
            "specs_summary_count": len(specs_summary),
            "tables_catalog_count": len(tables_catalog),
            "tables_catalog": tables_catalog,
        }

        self._render_report_md(payload)
        self.logger.to_both(
            f"[+] Tables Corpus: specs={specs_scanned_count} | units={total_units_count} "
            f"(table={table_units_count}, spec_def={spec_def_units_count}) | "
            f"with_cells={units_with_cells_count} | total_cells={total_table_cells}"
        )
        return payload


if __name__ == "__main__":
    AuditTablesCorpusAutomaton().run()
