#!/usr/bin/env python3
"""
Детерминированный аудит слоя backrefs (обратных ссылок на <dfn> между спеками)
в локальном корпусе db_v2/store/ против оракула webref/webref_curated.db (0 regex).

Проверяет матрицу 41 x 41 локальных спецификаций:
- Oracle: webref_curated.db:backrefs (target_shortname, dfn_id, source_shortname)
- Local:  обратный индекс по db_v2/store/specs/<spec_id>.db:slot_links (is_dfn=0) + glossary_en.db
"""

import collections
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

from base_automaton import BaseAutomaton  # noqa: E402

_INDEX_TAILS = ("/index.html", "/overview.html", "/index.htm")


def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(os.path.abspath(db_path).replace("\\", "/")) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _norm_url_base(raw_url: str) -> str:
    """Нормализует базовую часть URL (без #fragment, query, хвостового / и index.html)."""
    s = (raw_url or "").strip()
    if not s:
        return ""
    parts = urllib.parse.urlsplit(s)
    scheme = (parts.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    netloc = (parts.netloc or "").lower()
    path = parts.path or ""
    low_path = path.lower()
    for tail in _INDEX_TAILS:
        if low_path.endswith(tail):
            path = path[: len(path) - len(tail)]
            low_path = path.lower()
            break
    if netloc == "html.spec.whatwg.org" and (low_path == "/multipage" or low_path.startswith("/multipage/")):
        path = ""
    elif netloc in ("tc39.es", "tc39.github.io") and (low_path == "/ecma262" or low_path.startswith("/ecma262/")):
        netloc = "tc39.es"
        path = "/ecma262"
    elif netloc == "svgwg.org" and low_path.startswith("/svg2-draft/") and low_path.endswith(".html"):
        path = "/svg2-draft"
    path = path.rstrip("/")
    return f"{scheme}://{netloc}{path}" if netloc else path


def _split_url_pair(raw_url: str) -> Tuple[str, str]:
    """Разбирает URL на (norm_base, canonical_frag) по контракту glossary_en (unquote + lower)."""
    s = (raw_url or "").strip()
    if not s:
        return "", ""
    if "#" in s:
        base_part, frag = s.split("#", 1)
    else:
        base_part, frag = s, ""
    return _norm_url_base(base_part), urllib.parse.unquote(frag.strip()).strip().lower()


def _load_curated_backrefs(
    curated_db: str,
    spec_filter: Optional[Set[str]],
) -> Dict[str, Any]:
    """Загружает реестр локальных спек, oracle backrefs (41x41) и dfns из webref_curated.db."""
    conn = _open_ro_sqlite(curated_db)
    try:
        mapped_specs: List[Dict[str, Any]] = []
        sn_to_spec_id: Dict[str, str] = {}
        spec_id_to_sn: Dict[str, str] = {}
        sn_has_backrefs: Dict[str, int] = {}
        base_to_sn: Dict[str, str] = {}

        for r in conn.execute(
            "SELECT shortname, spec_id, url, nightly_url, has_backrefs FROM specs"
        ):
            sn = str(r["shortname"] or "")
            sid = str(r["spec_id"] or "")
            has_br = int(r["has_backrefs"] or 0)
            sn_has_backrefs[sn] = has_br
            for raw_u in (r["url"], r["nightly_url"]):
                nb = _norm_url_base(str(raw_u or ""))
                if nb:
                    base_to_sn.setdefault(nb, sn)
            if sid:
                if spec_filter and (sid not in spec_filter and sn not in spec_filter):
                    continue
                mapped_specs.append({
                    "shortname": sn,
                    "spec_id": sid,
                    "has_backrefs": has_br,
                })
                sn_to_spec_id[sn] = sid
                spec_id_to_sn[sid] = sn

        mapped_specs.sort(key=lambda x: x["spec_id"])
        local_sns = set(sn_to_spec_id.keys())

        oracle_total_all = 0
        oracle_target_local_all = 0
        oracle_self_backrefs = 0
        oracle_dup_rows = 0
        oracle_edges: Dict[Tuple[str, str, str], Dict[str, str]] = {}
        oracle_edges_lower: Dict[Tuple[str, str, str], str] = {}

        for r in conn.execute(
            "SELECT target_shortname, dfn_id, dfn_type, dfn_for, linking_text, access, "
            "source_shortname FROM backrefs"
        ):
            oracle_total_all += 1
            t_sn = str(r["target_shortname"] or "")
            s_sn = str(r["source_shortname"] or "")
            dfn_id = str(r["dfn_id"] or "")
            if t_sn in local_sns:
                oracle_target_local_all += 1
            if t_sn not in local_sns or s_sn not in local_sns:
                continue
            if t_sn == s_sn:
                oracle_self_backrefs += 1
            canon_id = urllib.parse.unquote(dfn_id).strip().lower()
            key = (t_sn, canon_id, s_sn)
            if key in oracle_edges:
                oracle_dup_rows += 1
                continue
            oracle_edges[key] = {
                "raw_dfn_id": dfn_id,
                "dfn_type": str(r["dfn_type"] or ""),
                "dfn_for": str(r["dfn_for"] or ""),
                "linking_text": str(r["linking_text"] or ""),
                "access": str(r["access"] or ""),
            }
            oracle_edges_lower[(t_sn, canon_id, s_sn)] = canon_id

        oracle_dfns: Dict[Tuple[str, str], str] = {}
        for r in conn.execute("SELECT shortname, dfn_id, access FROM dfns"):
            sn = str(r["shortname"] or "")
            if sn not in local_sns:
                continue
            c_id = urllib.parse.unquote(str(r["dfn_id"] or "")).strip().lower()
            oracle_dfns[(sn, c_id)] = str(r["access"] or "")

        return {
            "mapped_specs": mapped_specs,
            "sn_to_spec_id": sn_to_spec_id,
            "spec_id_to_sn": spec_id_to_sn,
            "sn_has_backrefs": sn_has_backrefs,
            "base_to_sn": base_to_sn,
            "local_sns": local_sns,
            "oracle_total_all": oracle_total_all,
            "oracle_target_local_all": oracle_target_local_all,
            "oracle_self_backrefs": oracle_self_backrefs,
            "oracle_dup_rows": oracle_dup_rows,
            "oracle_edges": oracle_edges,
            "oracle_edges_lower": oracle_edges_lower,
            "oracle_dfns": oracle_dfns,
        }
    finally:
        conn.close()


def _load_glossary_targets(
    glossary_db: str,
    spec_id_to_sn: Dict[str, str],
    base_to_sn: Dict[str, str],
) -> Dict[str, Any]:
    """Загружает glossary_en.db и маппит term_id -> (target_shortname, frag, has_dfn)."""
    conn = _open_ro_sqlite(glossary_db)
    try:
        term_map: Dict[int, Dict[str, Any]] = {}
        local_dfns_set: Set[Tuple[str, str]] = set()
        local_dfns_lower: Dict[Tuple[str, str], str] = {}

        rows = conn.execute(
            "SELECT term_id, canonical_key, canonical_term, has_dfn, defining_spec, "
            "dfn_type, dfn_for FROM glossary_en"
        )
        for r in rows:
            tid = int(r["term_id"])
            ck = str(r["canonical_key"] or "")
            norm_base, frag = _split_url_pair(ck)
            def_spec = str(r["defining_spec"] or "")
            has_dfn = int(r["has_dfn"] or 0)

            target_sn = spec_id_to_sn.get(def_spec, "") if def_spec else ""
            if not target_sn and norm_base:
                target_sn = base_to_sn.get(norm_base, "")

            term_map[tid] = {
                "target_sn": target_sn,
                "frag": frag,
                "has_dfn": has_dfn,
                "defining_spec": def_spec,
                "canonical_key": ck,
                "canonical_term": str(r["canonical_term"] or ""),
                "dfn_type": str(r["dfn_type"] or ""),
                "dfn_for": str(r["dfn_for"] or ""),
            }
            if has_dfn and target_sn and frag:
                local_dfns_set.add((target_sn, frag))
                local_dfns_lower.setdefault((target_sn, frag.lower()), frag)

        return {
            "term_map": term_map,
            "local_dfns_set": local_dfns_set,
            "local_dfns_lower": local_dfns_lower,
        }
    finally:
        conn.close()


def _collect_local_backrefs(
    store_dir: str,
    mapped_specs: List[Dict[str, Any]],
    term_map: Dict[int, Dict[str, Any]],
    local_sns: Set[str],
) -> Dict[str, Any]:
    """Собирает обратный индекс ссылок slot_links (is_dfn=0) по всем локальным спекам."""
    local_dfn_edges: Dict[Tuple[str, str, str], int] = {}
    local_all_edges: Dict[Tuple[str, str, str], int] = {}
    local_dfn_edges_lower: Dict[Tuple[str, str, str], str] = {}
    local_all_edges_lower: Dict[Tuple[str, str, str], str] = {}
    local_edge_meta: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    specs_scanned = 0
    total_cross_spec_hits = 0

    for sp in mapped_specs:
        src_sn = sp["shortname"]
        src_sid = sp["spec_id"]
        spec_db = os.path.join(store_dir, "specs", f"{src_sid}.db")
        if not os.path.isfile(spec_db):
            continue
        specs_scanned += 1
        conn = _open_ro_sqlite(spec_db)
        try:
            rows = conn.execute(
                "SELECT term_id, COUNT(*) AS cnt "
                "FROM slot_links WHERE is_dfn = 0 AND term_id != 0 GROUP BY term_id"
            )
            for r in rows:
                info = term_map.get(int(r["term_id"]))
                if not info:
                    continue
                t_sn = info["target_sn"]
                frag = info["frag"]
                if not t_sn or not frag or t_sn not in local_sns or t_sn == src_sn:
                    continue
                cnt = int(r["cnt"])
                total_cross_spec_hits += cnt
                key = (t_sn, frag, src_sn)
                local_all_edges[key] = local_all_edges.get(key, 0) + cnt
                local_all_edges_lower.setdefault((t_sn, frag.lower(), src_sn), frag)
                if info["has_dfn"]:
                    local_dfn_edges[key] = local_dfn_edges.get(key, 0) + cnt
                    local_dfn_edges_lower.setdefault((t_sn, frag.lower(), src_sn), frag)
                    local_edge_meta.setdefault(key, {
                        "canonical_term": info["canonical_term"],
                        "dfn_type": info["dfn_type"],
                        "dfn_for": info["dfn_for"],
                        "canonical_key": info["canonical_key"],
                    })
        finally:
            conn.close()

    return {
        "specs_scanned": specs_scanned,
        "total_cross_spec_hits": total_cross_spec_hits,
        "local_dfn_edges": local_dfn_edges,
        "local_all_edges": local_all_edges,
        "local_dfn_edges_lower": local_dfn_edges_lower,
        "local_all_edges_lower": local_all_edges_lower,
        "local_edge_meta": local_edge_meta,
    }


def _classify_fn_edge(
    key: Tuple[str, str, str],
    local_data: Dict[str, Any],
    glossary_data: Dict[str, Any],
) -> Tuple[str, str]:
    """Классифицирует причину FN (есть в oracle backrefs, нет в local_dfn_edges)."""
    t_sn, dfn_id, s_sn = key
    low_key = (t_sn, dfn_id.lower(), s_sn)
    if key in local_data["local_all_edges"]:
        return "non_dfn_link_in_store", dfn_id
    if low_key in local_data["local_dfn_edges_lower"]:
        return "case_only_dfn", local_data["local_dfn_edges_lower"][low_key]
    if low_key in local_data["local_all_edges_lower"]:
        return "case_only_non_dfn", local_data["local_all_edges_lower"][low_key]
    if (t_sn, dfn_id) in glossary_data["local_dfns_set"]:
        return "missing_link_dfn_exists", ""
    if (t_sn, dfn_id.lower()) in glossary_data["local_dfns_lower"]:
        return "missing_link_dfn_case_only", glossary_data["local_dfns_lower"][(t_sn, dfn_id.lower())]
    return "missing_link_and_dfn", ""


def _classify_fp_edge(
    key: Tuple[str, str, str],
    curated_data: Dict[str, Any],
) -> str:
    """Классифицирует причину FP (есть в local_dfn_edges, нет в oracle backrefs)."""
    t_sn, frag, s_sn = key
    if (t_sn, frag.lower(), s_sn) in curated_data["oracle_edges_lower"]:
        return "case_only_in_oracle"
    if curated_data["sn_has_backrefs"].get(t_sn, 0) == 0:
        return "oracle_target_no_backrefs"
    oracle_access = curated_data["oracle_dfns"].get((t_sn, frag))
    if oracle_access is None:
        return "not_in_oracle_dfns"
    if oracle_access == "private":
        return "private_dfn_in_oracle"
    return "public_dfn_not_backrefed_in_oracle"


def _pct(num: int, den: int) -> float:
    return round((100.0 * num / den), 2) if den > 0 else 100.0


def _compare_backrefs(
    curated_data: Dict[str, Any],
    glossary_data: Dict[str, Any],
    local_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Сравнивает oracle_edges и local_dfn_edges, формирует таблицы и полные списки FN/FP."""
    oracle_edges: Dict[Tuple[str, str, str], Dict[str, str]] = curated_data["oracle_edges"]
    local_dfn_edges: Dict[Tuple[str, str, str], int] = local_data["local_dfn_edges"]
    sn_to_sid: Dict[str, str] = curated_data["sn_to_spec_id"]

    oracle_keys = set(oracle_edges.keys())
    local_keys = set(local_dfn_edges.keys())
    matched_keys = oracle_keys & local_keys
    fn_keys = sorted(oracle_keys - local_keys)
    fp_keys = sorted(local_keys - oracle_keys)

    fn_by_reason: collections.Counter = collections.Counter()
    fp_by_reason: collections.Counter = collections.Counter()
    fn_records: List[Dict[str, Any]] = []
    fp_records: List[Dict[str, Any]] = []

    target_stats: Dict[str, Dict[str, int]] = {}
    source_stats: Dict[str, Dict[str, int]] = {}
    for sp in curated_data["mapped_specs"]:
        sn = sp["shortname"]
        target_stats[sn] = {
            "oracle_edges": 0, "local_dfn_edges": 0, "matched_exact": 0,
            "fn_count": 0, "fp_count": 0,
            "fn_non_dfn_link": 0, "fn_case_only": 0,
            "fn_missing_link": 0, "fn_missing_both": 0,
        }
        source_stats[sn] = {
            "oracle_edges": 0, "local_dfn_edges": 0, "matched_exact": 0,
            "fn_count": 0, "fp_count": 0,
        }

    for t_sn, _frag, s_sn in oracle_keys:
        target_stats[t_sn]["oracle_edges"] += 1
        source_stats[s_sn]["oracle_edges"] += 1
    for t_sn, _frag, s_sn in local_keys:
        target_stats[t_sn]["local_dfn_edges"] += 1
        source_stats[s_sn]["local_dfn_edges"] += 1
    for t_sn, _frag, s_sn in matched_keys:
        target_stats[t_sn]["matched_exact"] += 1
        source_stats[s_sn]["matched_exact"] += 1

    for key in fn_keys:
        t_sn, dfn_id, s_sn = key
        reason, local_frag = _classify_fn_edge(key, local_data, glossary_data)
        fn_by_reason[reason] += 1
        target_stats[t_sn]["fn_count"] += 1
        source_stats[s_sn]["fn_count"] += 1
        if reason == "non_dfn_link_in_store":
            target_stats[t_sn]["fn_non_dfn_link"] += 1
        elif reason in ("case_only_dfn", "case_only_non_dfn"):
            target_stats[t_sn]["fn_case_only"] += 1
        elif reason in ("missing_link_dfn_exists", "missing_link_dfn_case_only"):
            target_stats[t_sn]["fn_missing_link"] += 1
        else:
            target_stats[t_sn]["fn_missing_both"] += 1

        meta = oracle_edges[key]
        fn_records.append({
            "target_shortname": t_sn,
            "target_spec_id": sn_to_sid.get(t_sn, ""),
            "dfn_id": dfn_id,
            "source_shortname": s_sn,
            "source_spec_id": sn_to_sid.get(s_sn, ""),
            "reason": reason,
            "local_frag": local_frag,
            "dfn_type": meta["dfn_type"],
            "dfn_for": meta["dfn_for"],
            "linking_text": meta["linking_text"],
            "access": meta["access"],
            "cluster_pattern": f"{reason}|{t_sn}<-{s_sn}",
            "weight": 1,
        })

    for key in fp_keys:
        t_sn, frag, s_sn = key
        reason = _classify_fp_edge(key, curated_data)
        fp_by_reason[reason] += 1
        target_stats[t_sn]["fp_count"] += 1
        source_stats[s_sn]["fp_count"] += 1
        meta = local_data["local_edge_meta"].get(key, {})
        fp_records.append({
            "target_shortname": t_sn,
            "target_spec_id": sn_to_sid.get(t_sn, ""),
            "dfn_id": frag,
            "source_shortname": s_sn,
            "source_spec_id": sn_to_sid.get(s_sn, ""),
            "reason": reason,
            "link_hits": local_dfn_edges[key],
            "dfn_type": meta.get("dfn_type", ""),
            "canonical_term": meta.get("canonical_term", ""),
            "cluster_pattern": f"{reason}|{t_sn}<-{s_sn}",
            "weight": 1,
        })

    per_target_spec: List[Dict[str, Any]] = []
    per_source_spec: List[Dict[str, Any]] = []
    for sp in curated_data["mapped_specs"]:
        sn = sp["shortname"]
        sid = sp["spec_id"]
        ts = target_stats[sn]
        per_target_spec.append({
            "target_shortname": sn,
            "target_spec_id": sid,
            "has_backrefs_in_oracle": sp["has_backrefs"],
            **ts,
            "recall_pct": _pct(ts["matched_exact"], ts["oracle_edges"]),
            "precision_pct": _pct(ts["matched_exact"], ts["local_dfn_edges"]),
        })
        ss = source_stats[sn]
        per_source_spec.append({
            "source_shortname": sn,
            "source_spec_id": sid,
            **ss,
            "recall_pct": _pct(ss["matched_exact"], ss["oracle_edges"]),
            "precision_pct": _pct(ss["matched_exact"], ss["local_dfn_edges"]),
        })

    oracle_n = len(oracle_keys)
    local_n = len(local_keys)
    matched_n = len(matched_keys)
    fn_n = len(fn_keys)
    fp_n = len(fp_keys)

    return {
        "oracle_edges_count": oracle_n,
        "local_dfn_edges_count": local_n,
        "local_all_edges_count": len(local_data["local_all_edges"]),
        "matched_exact_count": matched_n,
        "fn_count": fn_n,
        "fp_count": fp_n,
        "recall_pct": _pct(matched_n, oracle_n),
        "precision_pct": _pct(matched_n, local_n),
        "fn_by_reason": dict(sorted(fn_by_reason.items(), key=lambda x: (-x[1], x[0]))),
        "fp_by_reason": dict(sorted(fp_by_reason.items(), key=lambda x: (-x[1], x[0]))),
        "per_target_spec": per_target_spec,
        "per_source_spec": per_source_spec,
        "fn_records": fn_records,
        "fp_records": fp_records,
    }


class AuditBackrefsVsCuratedAutomaton(BaseAutomaton):
    NAME = "audit_backrefs_vs_curated"
    DESCRIPTION = (
        "Детерминированный аудит слоя backrefs (41x41 локальных спек) "
        "в db_v2/store/ против webref/webref_curated.db (0 regex)."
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
        raw_specs = (self.args.specs or "").strip()
        self.spec_filter: Optional[Set[str]] = (
            {s.strip() for s in raw_specs.split(",") if s.strip()} if raw_specs else None
        )

    def _render_report_md(
        self,
        summary: Dict[str, Any],
        comp: Dict[str, Any],
        fn_clusters: Dict[str, Any],
        fp_clusters: Dict[str, Any],
    ) -> str:
        md = self.create_markdown_report("Аудит слоя backrefs: db_v2/store vs webref_curated.db")
        md.h2("1. Глобальная сводка (матрица локальных спек)")
        md.kv([
            ("Локальных спек в матрице", f"{summary['mapped_specs_count']} (просканировано БД: {summary['specs_scanned']})"),
            ("Oracle backrefs (всего в БД / target=local / матрица local×local)",
             f"{summary['oracle_total_all']} / {summary['oracle_target_local_all']} / {comp['oracle_edges_count']}"),
            ("Local backrefs (has_dfn=1 / все ссылки slot_links)",
             f"{comp['local_dfn_edges_count']} / {comp['local_all_edges_count']}"),
            ("Matched (exact)", f"{comp['matched_exact_count']} ({comp['recall_pct']}%)"),
            ("FN (есть в oracle, нет в local_dfn)", f"{comp['fn_count']}"),
            ("FP (есть в local_dfn, нет в oracle)", f"{comp['fp_count']} (Precision: {comp['precision_pct']}%)"),
        ])

        md.h2("2. Разбор FN по причинам")
        fn_rows = [{"reason": k, "count": v} for k, v in comp["fn_by_reason"].items()]
        md.table(fn_rows, [("reason", "Причина FN", "l"), ("count", "Кол-во", "r")])

        md.h2("3. Разбор FP по причинам")
        fp_rows = [{"reason": k, "count": v} for k, v in comp["fp_by_reason"].items()]
        md.table(fp_rows, [("reason", "Причина FP", "l"), ("count", "Кол-во", "r")])

        md.h2("4. Матрица по целевым спекам (target_shortname)")
        md.table(
            comp["per_target_spec"],
            [
                ("target_spec_id", "Target spec_id", "l"),
                ("oracle_edges", "Oracle", "r"),
                ("local_dfn_edges", "Local", "r"),
                ("matched_exact", "Match", "r"),
                ("fn_count", "FN", "r"),
                ("fp_count", "FP", "r"),
                ("recall_pct", "Recall %", "r", "{:.2f}"),
                ("fn_non_dfn_link", "FN:non_dfn", "r"),
                ("fn_case_only", "FN:case", "r"),
                ("fn_missing_link", "FN:no_link", "r"),
                ("fn_missing_both", "FN:both", "r"),
            ],
        )

        md.h2("5. Кластеры FN (target <- source)")
        md.note(self.format_residual_clusters_markdown(
            fn_clusters, title="TOP_FN_CLUSTERS", weight_label="Рёбер", weight_unit="", group_label="Target"
        ))

        md.h2("6. Кластеры FP (target <- source)")
        md.note(self.format_residual_clusters_markdown(
            fp_clusters, title="TOP_FP_CLUSTERS", weight_label="Рёбер", weight_unit="", group_label="Target"
        ))
        return md.save()

    def process(self) -> Dict[str, Any]:
        self.logger.to_both(f"[*] Загрузка оракула backrefs: {_rel_posix(self.curated_db)}")
        curated_data = _load_curated_backrefs(self.curated_db, self.spec_filter)
        self.logger.to_both(
            f"[*] Локальных спек: {len(curated_data['mapped_specs'])}, "
            f"oracle backrefs (local×local): {len(curated_data['oracle_edges'])}"
        )

        glossary_data = _load_glossary_targets(
            self.glossary_db,
            curated_data["spec_id_to_sn"],
            curated_data["base_to_sn"],
        )
        local_data = _collect_local_backrefs(
            self.store_dir,
            curated_data["mapped_specs"],
            glossary_data["term_map"],
            curated_data["local_sns"],
        )
        comp = _compare_backrefs(curated_data, glossary_data, local_data)

        fn_clusters = self.summarize_residual_clusters(
            comp["fn_records"],
            pattern_key="cluster_pattern",
            weight_key="weight",
            group_key="target_shortname",
            top_k=30,
            example_key="dfn_id",
        )
        fp_clusters = self.summarize_residual_clusters(
            comp["fp_records"],
            pattern_key="cluster_pattern",
            weight_key="weight",
            group_key="target_shortname",
            top_k=30,
            example_key="dfn_id",
        )

        summary = {
            "mapped_specs_count": len(curated_data["mapped_specs"]),
            "specs_scanned": local_data["specs_scanned"],
            "oracle_total_all": curated_data["oracle_total_all"],
            "oracle_target_local_all": curated_data["oracle_target_local_all"],
            "oracle_self_backrefs": curated_data["oracle_self_backrefs"],
            "oracle_dup_rows": curated_data["oracle_dup_rows"],
            "total_cross_spec_hits": local_data["total_cross_spec_hits"],
        }
        md_path = self._render_report_md(summary, comp, fn_clusters, fp_clusters)

        self.logger.to_both(
            f"[+] Итог backrefs: matched={comp['matched_exact_count']}/{comp['oracle_edges_count']} "
            f"({comp['recall_pct']}%), FN={comp['fn_count']}, FP={comp['fp_count']} "
            f"(Precision={comp['precision_pct']}%)"
        )
        self.logger.to_both(f"[+] Отчёт MD: {_rel_posix(md_path)}")

        status = "success" if comp["fn_count"] == 0 else "needs_review"
        return {
            "status": status,
            "curated_db": _rel_posix(self.curated_db),
            "store_dir": _rel_posix(self.store_dir),
            "report_md": _rel_posix(md_path),
            **summary,
            "oracle_edges_count": comp["oracle_edges_count"],
            "local_dfn_edges_count": comp["local_dfn_edges_count"],
            "local_all_edges_count": comp["local_all_edges_count"],
            "matched_exact_count": comp["matched_exact_count"],
            "fn_count": comp["fn_count"],
            "fp_count": comp["fp_count"],
            "recall_pct": comp["recall_pct"],
            "precision_pct": comp["precision_pct"],
            "fn_by_reason": comp["fn_by_reason"],
            "fp_by_reason": comp["fp_by_reason"],
            "per_target_spec": comp["per_target_spec"],
            "per_source_spec": comp["per_source_spec"],
            "fn_clusters": fn_clusters,
            "fp_clusters": fp_clusters,
            "fn_records": comp["fn_records"],
            "fp_records": comp["fp_records"],
        }


if __name__ == "__main__":
    AuditBackrefsVsCuratedAutomaton().run()
