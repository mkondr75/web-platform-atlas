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
from spec_table_kit import strip_slot_markers

NORMATIVE_ENTITY_TYPES: frozenset[str] = frozenset({
    "idl",
    "algorithm",
    "spec_def",
    "grammar",
    "table",
    "switch",
    "definition_list",
})

INFORMATIVE_ENTITY_TYPES: frozenset[str] = frozenset({
    "example",
    "code_sample",
    "note",
    "domintro",
})

RFC2119_SINGLE_WORDS: frozenset[str] = frozenset({
    "must",
    "shall",
    "should",
    "required",
    "recommended",
    "optional",
})

EDITORIAL_CHAPTER_TOKENS: Tuple[str, ...] = (
    "abstract",
    "status of this document",
    "table of contents",
    "changes",
    "acknowledg",
    "references",
    "index",
    "history",
    "copyright",
    "security considerations",
    "privacy considerations",
    "introduction",
    "overview",
)

BUCKETS_ORDER: Tuple[str, ...] = (
    "normative_unit",
    "informative_unit",
    "graph_linked_prose",
    "pure_unlinked_prose",
    "heading_chrome",
)


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _pct(num: int, den: int) -> float:
    return round((100.0 * num / den), 2) if den > 0 else 0.0


def _has_rfc2119_keyword(clean_text: str) -> bool:
    """Проверяет наличие нормативных ключевых слов RFC 2119 точным разбором токенов без regex."""
    for raw_tok in clean_text.split():
        tok = raw_tok.strip(".,;:!?()[]\"'`«»—–-").lower()
        if tok in RFC2119_SINGLE_WORDS:
            return True
    return False


def _is_editorial_chapter(chapter_title: str) -> bool:
    low = (chapter_title or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in EDITORIAL_CHAPTER_TOKENS)


def _audit_oracles_dir(oracles_dir: str, active_spec_ids: Set[str]) -> Dict[str, Any]:
    """Считает объём файлов в fetchers/oracles/ по расширениям и принадлежности к 41 активной спеке."""
    if not os.path.isdir(oracles_dir):
        return {"exists": False, "by_ext": [], "active_specs_bytes": 0, "other_files_bytes": 0, "total_bytes": 0}
    ext_bytes: Dict[str, int] = collections.Counter()
    ext_files: Dict[str, int] = collections.Counter()
    active_bytes = 0
    other_bytes = 0
    total_bytes = 0
    for root, _dirs, files in os.walk(oracles_dir):
        rel_root = os.path.relpath(root, oracles_dir)
        top_part = "" if rel_root == "." else rel_root.split(os.sep)[0]
        for fn in files:
            fpath = os.path.join(root, fn)
            sz = os.path.getsize(fpath)
            total_bytes += sz
            ext = os.path.splitext(fn)[1].lower() or "(noext)"
            ext_bytes[ext] += sz
            ext_files[ext] += 1
            stem = os.path.splitext(fn)[0]
            if (top_part and top_part in active_spec_ids) or (stem in active_spec_ids):
                active_bytes += sz
            else:
                other_bytes += sz
    by_ext = [
        {"ext": k, "files_count": ext_files[k], "bytes": v}
        for k, v in sorted(ext_bytes.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "exists": True,
        "by_ext": by_ext,
        "active_specs_bytes": active_bytes,
        "other_files_bytes": other_bytes,
        "total_bytes": total_bytes,
    }


def _analyze_spec_coverage(
    spec_db_path: str,
    spec_id: str,
) -> Dict[str, Any]:
    """Считает покрытие слотов и байтов графом/структурой и выделяет остаток прозы."""
    conn = _open_ro_sqlite(spec_db_path)
    try:
        ch_titles: Dict[str, str] = {}
        oracle_chars_sum = 0
        for r in conn.execute("SELECT chapter, title, oracle_chars FROM chapters"):
            ch_titles[str(r["chapter"])] = str(r["title"] or "")
            oracle_chars_sum += int(r["oracle_chars"] or 0)
        unit_types: Dict[str, str] = {
            str(r["unit_id"]): str(r["entity_type"] or "")
            for r in conn.execute("SELECT unit_id, entity_type FROM units")
        }

        # Рёбра на слот: (total_links, resolved_links, dfn_links)
        links_by_slot: Dict[str, Tuple[int, int, int]] = {}
        for r in conn.execute(
            "SELECT slot_id, COUNT(*) AS tot, "
            "SUM(CASE WHEN term_id != 0 THEN 1 ELSE 0 END) AS res, "
            "SUM(CASE WHEN is_dfn = 1 THEN 1 ELSE 0 END) AS dfns "
            "FROM slot_links GROUP BY slot_id"
        ):
            links_by_slot[str(r["slot_id"])] = (
                int(r["tot"] or 0),
                int(r["res"] or 0),
                int(r["dfns"] or 0),
            )

        anchored_slots: Set[str] = {
            str(r["slot_id"])
            for r in conn.execute("SELECT DISTINCT slot_id FROM slot_anchors")
        }

        bucket_slots: Dict[str, int] = collections.Counter()
        bucket_bytes: Dict[str, int] = collections.Counter()
        unit_kind_slots: Dict[str, int] = collections.Counter()
        unit_kind_bytes: Dict[str, int] = collections.Counter()
        linked_sub_slots: Dict[str, int] = collections.Counter()
        linked_sub_bytes: Dict[str, int] = collections.Counter()
        unlinked_sub_slots: Dict[str, int] = collections.Counter()
        unlinked_sub_bytes: Dict[str, int] = collections.Counter()
        unlinked_roles: Dict[str, int] = collections.Counter()

        linked_prose_links_sum = 0
        linked_prose_resolved_sum = 0
        rfc2119_samples: List[Dict[str, Any]] = []

        for s in conn.execute(
            "SELECT slot_id, chapter, role, unit_id, orig FROM slots ORDER BY slot_ord"
        ):
            sid = str(s["slot_id"])
            ch = str(s["chapter"] or "")
            role = str(s["role"] or "")
            uid = str(s["unit_id"] or "")
            orig = str(s["orig"] or "")
            clean = strip_slot_markers(orig)
            nbytes = len(clean.encode("utf-8"))

            if role == "heading":
                bucket_slots["heading_chrome"] += 1
                bucket_bytes["heading_chrome"] += nbytes
                continue

            etype = unit_types.get(uid, "") if uid else ""
            if etype in NORMATIVE_ENTITY_TYPES:
                bucket_slots["normative_unit"] += 1
                bucket_bytes["normative_unit"] += nbytes
                unit_kind_slots[etype] += 1
                unit_kind_bytes[etype] += nbytes
                continue

            if etype in INFORMATIVE_ENTITY_TYPES:
                bucket_slots["informative_unit"] += 1
                bucket_bytes["informative_unit"] += nbytes
                unit_kind_slots[etype] += 1
                unit_kind_bytes[etype] += nbytes
                continue

            tot_l, res_l, dfn_l = links_by_slot.get(sid, (0, 0, 0))
            has_anchor = sid in anchored_slots

            if dfn_l > 0 or res_l > 0 or tot_l > 0 or has_anchor:
                bucket_slots["graph_linked_prose"] += 1
                bucket_bytes["graph_linked_prose"] += nbytes
                linked_prose_links_sum += tot_l
                linked_prose_resolved_sum += res_l
                if dfn_l > 0:
                    sub = "prose_with_dfn"
                elif res_l > 0:
                    sub = "prose_with_resolved_links"
                else:
                    sub = "prose_anchor_or_unresolved_only"
                linked_sub_slots[sub] += 1
                linked_sub_bytes[sub] += nbytes
            else:
                bucket_slots["pure_unlinked_prose"] += 1
                bucket_bytes["pure_unlinked_prose"] += nbytes
                unlinked_roles[role or "(empty)"] += 1
                ch_title = ch_titles.get(ch, "")
                is_rfc = _has_rfc2119_keyword(clean)
                is_ed = _is_editorial_chapter(ch_title)
                if is_ed:
                    usub = "editorial_or_changelog"
                elif is_rfc:
                    usub = "normative_rfc2119_prose"
                    if len(rfc2119_samples) < 3 and len(clean) >= 40:
                        rfc2119_samples.append({
                            "spec_id": spec_id,
                            "chapter": ch,
                            "chapter_title": ch_title[:80],
                            "slot_id": sid,
                            "role": role,
                            "text_preview": clean[:180],
                        })
                else:
                    usub = "descriptive_working_prose"
                unlinked_sub_slots[usub] += 1
                unlinked_sub_bytes[usub] += nbytes

        return {
            "oracle_chars_sum": oracle_chars_sum,
            "bucket_slots": bucket_slots,
            "bucket_bytes": bucket_bytes,
            "unit_kind_slots": unit_kind_slots,
            "unit_kind_bytes": unit_kind_bytes,
            "linked_sub_slots": linked_sub_slots,
            "linked_sub_bytes": linked_sub_bytes,
            "unlinked_sub_slots": unlinked_sub_slots,
            "unlinked_sub_bytes": unlinked_sub_bytes,
            "unlinked_roles": unlinked_roles,
            "linked_prose_links_sum": linked_prose_links_sum,
            "linked_prose_resolved_sum": linked_prose_resolved_sum,
            "rfc2119_samples": rfc2119_samples,
        }
    finally:
        conn.close()


class AuditGraphCoverageResidualAutomaton(BaseAutomaton):
    NAME = "audit_graph_coverage_residual"
    DESCRIPTION = (
        "Рентген покрытия всех слотов и байтов db_v2/store/ графом и суперсущностями "
        "(без всасывания главами/заголовками) + классификация несвязанного остатка прозы."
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
        md = self.create_markdown_report("Graph Coverage vs Residual Prose Audit (db_v2/store)")
        md.h2("1. Сводные метрики корпуса (без всасывания главами)")
        md.kv({
            "Просканировано спек": payload["specs_scanned_count"],
            "Всего слотов (включая заголовки)": payload["all_slots"],
            "Содержательных слотов (без heading_chrome)": payload["content_slots"],
            "Содержательных байт (чистый текст, без heading_chrome)": payload["content_bytes"],
            "Покрыто графом/структурой (слоты / байты)": (
                f"{payload['graph_covered_slots_pct']}% / {payload['graph_covered_bytes_pct']}%"
            ),
            "Чистый несвязанный остаток (слоты / байты)": (
                f"{payload['pure_unlinked_slots_pct']}% / {payload['pure_unlinked_bytes_pct']}%"
            ),
            "Среднее число ссылок в graph_linked_prose": payload["avg_links_per_linked_prose_slot"],
        })

        md.h2("2. Распределение по 5 корзинам (от всех слотов / байтов)")
        md.table(
            payload["buckets_summary"],
            [
                ("bucket", "Bucket", "left", None),
                ("slots", "Slots", "right", None),
                ("slots_pct_content", "% Content Slots", "right", None),
                ("bytes", "Bytes", "right", None),
                ("bytes_pct_content", "% Content Bytes", "right", None),
            ],
        )

        md.h2("3. Детализация частично затронутой прозы (graph_linked_prose)")
        md.table(
            payload["linked_prose_breakdown"],
            [
                ("sub_kind", "Sub-kind", "left", None),
                ("slots", "Slots", "right", None),
                ("slots_pct", "% Linked Prose", "right", None),
                ("bytes", "Bytes", "right", None),
                ("bytes_pct", "% Linked Bytes", "right", None),
            ],
        )

        md.h2("4. Детализация чистого остатка (pure_unlinked_prose)")
        md.table(
            payload["unlinked_prose_breakdown"],
            [
                ("sub_kind", "Residual Kind", "left", None),
                ("slots", "Slots", "right", None),
                ("slots_pct_residual", "% Residual", "right", None),
                ("slots_pct_content", "% Content Corpus", "right", None),
                ("bytes", "Bytes", "right", None),
                ("bytes_pct_content", "% Content Bytes", "right", None),
            ],
        )

        md.h2("5. Покрытие по спекам (отсортировано по доле pure_unlinked_bytes)")
        md.table(
            payload["specs_summary"],
            [
                ("spec_id", "Spec ID", "left", None),
                ("content_slots", "Content Slots", "right", None),
                ("normative_unit_pct", "NormUnit %", "right", None),
                ("informative_unit_pct", "InfoUnit %", "right", None),
                ("linked_prose_pct", "LinkedProse %", "right", None),
                ("pure_unlinked_pct", "Unlinked %", "right", None),
                ("unlinked_rfc2119_slots", "Unlinked RFC2119", "right", None),
            ],
        )
        md.save()

    def process(self) -> Dict[str, Any]:
        spec_filter: Optional[Set[str]] = None
        if self.args.specs.strip():
            spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()}

        db_files = sorted(f for f in os.listdir(self.specs_dir) if f.endswith(".db"))
        self.logger.to_both(f"[*] Рентген покрытия графом по {len(db_files)} спекам")

        g_bucket_slots: Dict[str, int] = collections.Counter()
        g_bucket_bytes: Dict[str, int] = collections.Counter()
        g_unit_slots: Dict[str, int] = collections.Counter()
        g_unit_bytes: Dict[str, int] = collections.Counter()
        g_linked_sub_slots: Dict[str, int] = collections.Counter()
        g_linked_sub_bytes: Dict[str, int] = collections.Counter()
        g_unlinked_sub_slots: Dict[str, int] = collections.Counter()
        g_unlinked_sub_bytes: Dict[str, int] = collections.Counter()
        g_unlinked_roles: Dict[str, int] = collections.Counter()

        g_linked_links_sum = 0
        g_linked_resolved_sum = 0
        g_oracle_chars_sum = 0
        active_spec_ids: Set[str] = set()
        rfc2119_samples: List[Dict[str, Any]] = []
        specs_summary: List[Dict[str, Any]] = []
        specs_scanned_count = 0

        for fname in db_files:
            sid = fname[:-3]
            if spec_filter and sid not in spec_filter:
                continue
            specs_scanned_count += 1
            active_spec_ids.add(sid)
            res = _analyze_spec_coverage(os.path.join(self.specs_dir, fname), sid)
            g_oracle_chars_sum += res["oracle_chars_sum"]

            for k, v in res["bucket_slots"].items():
                g_bucket_slots[k] += v
            for k, v in res["bucket_bytes"].items():
                g_bucket_bytes[k] += v
            for k, v in res["unit_kind_slots"].items():
                g_unit_slots[k] += v
            for k, v in res["unit_kind_bytes"].items():
                g_unit_bytes[k] += v
            for k, v in res["linked_sub_slots"].items():
                g_linked_sub_slots[k] += v
            for k, v in res["linked_sub_bytes"].items():
                g_linked_sub_bytes[k] += v
            for k, v in res["unlinked_sub_slots"].items():
                g_unlinked_sub_slots[k] += v
            for k, v in res["unlinked_sub_bytes"].items():
                g_unlinked_sub_bytes[k] += v
            for k, v in res["unlinked_roles"].items():
                g_unlinked_roles[k] += v

            g_linked_links_sum += res["linked_prose_links_sum"]
            g_linked_resolved_sum += res["linked_prose_resolved_sum"]
            rfc2119_samples.extend(res["rfc2119_samples"])

            bs = res["bucket_slots"]
            bb = res["bucket_bytes"]
            sp_content_slots = (
                bs["normative_unit"]
                + bs["informative_unit"]
                + bs["graph_linked_prose"]
                + bs["pure_unlinked_prose"]
            )
            sp_content_bytes = (
                bb["normative_unit"]
                + bb["informative_unit"]
                + bb["graph_linked_prose"]
                + bb["pure_unlinked_prose"]
            )
            specs_summary.append({
                "spec_id": sid,
                "oracle_chars": res["oracle_chars_sum"],
                "content_slots": sp_content_slots,
                "content_bytes": sp_content_bytes,
                "heading_slots": bs["heading_chrome"],
                "normative_unit_slots": bs["normative_unit"],
                "informative_unit_slots": bs["informative_unit"],
                "linked_prose_slots": bs["graph_linked_prose"],
                "pure_unlinked_slots": bs["pure_unlinked_prose"],
                "normative_unit_pct": _pct(bs["normative_unit"], sp_content_slots),
                "informative_unit_pct": _pct(bs["informative_unit"], sp_content_slots),
                "linked_prose_pct": _pct(bs["graph_linked_prose"], sp_content_slots),
                "pure_unlinked_pct": _pct(bs["pure_unlinked_prose"], sp_content_slots),
                "pure_unlinked_bytes_pct": _pct(bb["pure_unlinked_prose"], sp_content_bytes),
                "unlinked_rfc2119_slots": res["unlinked_sub_slots"].get("normative_rfc2119_prose", 0),
            })

        specs_summary.sort(key=lambda r: (-r["pure_unlinked_bytes_pct"], r["spec_id"]))

        all_slots = sum(g_bucket_slots.values())
        content_slots = all_slots - g_bucket_slots["heading_chrome"]
        all_bytes = sum(g_bucket_bytes.values())
        content_bytes = all_bytes - g_bucket_bytes["heading_chrome"]

        covered_slots = (
            g_bucket_slots["normative_unit"]
            + g_bucket_slots["informative_unit"]
            + g_bucket_slots["graph_linked_prose"]
        )
        covered_bytes = (
            g_bucket_bytes["normative_unit"]
            + g_bucket_bytes["informative_unit"]
            + g_bucket_bytes["graph_linked_prose"]
        )

        buckets_summary = [
            {
                "bucket": b,
                "slots": g_bucket_slots[b],
                "slots_pct_all": _pct(g_bucket_slots[b], all_slots),
                "slots_pct_content": _pct(g_bucket_slots[b], content_slots) if b != "heading_chrome" else 0.0,
                "bytes": g_bucket_bytes[b],
                "bytes_pct_content": _pct(g_bucket_bytes[b], content_bytes) if b != "heading_chrome" else 0.0,
            }
            for b in BUCKETS_ORDER
        ]

        lp_slots = g_bucket_slots["graph_linked_prose"]
        lp_bytes = g_bucket_bytes["graph_linked_prose"]
        linked_prose_breakdown = [
            {
                "sub_kind": k,
                "slots": v,
                "slots_pct": _pct(v, lp_slots),
                "bytes": g_linked_sub_bytes[k],
                "bytes_pct": _pct(g_linked_sub_bytes[k], lp_bytes),
            }
            for k, v in sorted(g_linked_sub_slots.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        up_slots = g_bucket_slots["pure_unlinked_prose"]
        unlinked_prose_breakdown = [
            {
                "sub_kind": k,
                "slots": v,
                "slots_pct_residual": _pct(v, up_slots),
                "slots_pct_content": _pct(v, content_slots),
                "bytes": g_unlinked_sub_bytes[k],
                "bytes_pct_content": _pct(g_unlinked_sub_bytes[k], content_bytes),
            }
            for k, v in sorted(g_unlinked_sub_slots.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        unit_kinds_breakdown = [
            {
                "entity_type": k,
                "slots": v,
                "bytes": g_unit_bytes[k],
            }
            for k, v in sorted(g_unit_slots.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        unlinked_roles_summary = [
            {"role": k, "slots": v}
            for k, v in sorted(g_unlinked_roles.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        avg_links_per_lp = round(g_linked_links_sum / lp_slots, 2) if lp_slots > 0 else 0.0
        oracles_audit = _audit_oracles_dir(
            os.path.join(_ROOT_DIR, "fetchers", "oracles"),
            active_spec_ids,
        )

        payload: Dict[str, Any] = {
            "specs_scanned_count": specs_scanned_count,
            "all_slots": all_slots,
            "content_slots": content_slots,
            "all_bytes": all_bytes,
            "content_bytes": content_bytes,
            "chapters_oracle_chars": g_oracle_chars_sum,
            "oracles_dir_total_bytes": oracles_audit["total_bytes"],
            "oracles_dir_active_specs_bytes": oracles_audit["active_specs_bytes"],
            "oracles_dir_other_bytes": oracles_audit["other_files_bytes"],
            "oracles_dir_by_ext": oracles_audit["by_ext"],
            "oracles_dir_by_ext_count": len(oracles_audit["by_ext"]),
            "graph_covered_slots_pct": _pct(covered_slots, content_slots),
            "graph_covered_bytes_pct": _pct(covered_bytes, content_bytes),
            "pure_unlinked_slots_pct": _pct(up_slots, content_slots),
            "pure_unlinked_bytes_pct": _pct(g_bucket_bytes["pure_unlinked_prose"], content_bytes),
            "avg_links_per_linked_prose_slot": avg_links_per_lp,
            "linked_prose_resolved_links_pct": _pct(g_linked_resolved_sum, g_linked_links_sum),
            "buckets_summary": buckets_summary,
            "buckets_summary_count": len(buckets_summary),
            "linked_prose_breakdown": linked_prose_breakdown,
            "linked_prose_breakdown_count": len(linked_prose_breakdown),
            "unlinked_prose_breakdown": unlinked_prose_breakdown,
            "unlinked_prose_breakdown_count": len(unlinked_prose_breakdown),
            "unit_kinds_breakdown": unit_kinds_breakdown,
            "unit_kinds_breakdown_count": len(unit_kinds_breakdown),
            "unlinked_roles_summary": unlinked_roles_summary,
            "unlinked_roles_summary_count": len(unlinked_roles_summary),
            "specs_summary": specs_summary,
            "specs_summary_count": len(specs_summary),
            "rfc2119_samples": rfc2119_samples,
            "rfc2119_samples_count": len(rfc2119_samples),
        }

        self._render_report_md(payload)
        self.logger.to_both(
            f"[+] Graph Coverage (non-heading): covered={payload['graph_covered_slots_pct']}% slots / "
            f"{payload['graph_covered_bytes_pct']}% bytes | "
            f"pure_unlinked={payload['pure_unlinked_slots_pct']}% slots / "
            f"{payload['pure_unlinked_bytes_pct']}% bytes | "
            f"unlinked_rfc2119={g_unlinked_sub_slots.get('normative_rfc2119_prose', 0)} slots"
        )
        return payload


if __name__ == "__main__":
    AuditGraphCoverageResidualAutomaton().run()
