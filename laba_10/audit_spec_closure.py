#!/usr/bin/env python3
"""
laba_10/audit_spec_closure.py — Доказательный аудит графа замыкания спецификаций.

Считает строго по webref/webref_curated.db (backrefs, spec_links, spec_refs, css_items)
и fetchers/browser_specs.json:
  - баланс связей (внутрь vs наружу) для 41 канонической спеки и её 17 CSS-спек;
  - для каждого внешнего кандидата: сколько хвостов он закрывает (in) vs сколько
    НОВЫХ наружных хвостов тащит за собой (out), чистая дельта границы графа;
  - пошаговую кривую замыкания k = 0..25 (две стратегии: max_in и net_balance);
  - пакетную проверку пропущенных CSS-спек (взаимное гашение внутренних рёбер пакета).
"""

import json
import os
import sqlite3
import sys
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
for _p in (_TOOLS_DIR, _SCRIPT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton  # noqa: E402
from io_kit import read_json  # noqa: E402


_DEFAULT_CURATED_DB = os.path.join(_ROOT_DIR, "webref", "webref_curated.db")
_DEFAULT_SOURCES = os.path.join(_ROOT_DIR, "fetchers", "sources.json")
_DEFAULT_BROWSER_SPECS = os.path.join(_ROOT_DIR, "fetchers", "browser_specs.json")
_DEFAULT_PROBE_SIZES = os.path.join(_ROOT_DIR, "fetchers", "out", "probe_spec_sizes_00.json")

_AUTHOR14_PACK = (
    "css-position-3",
    "css-tables-3",
    "css-backgrounds-3",
    "css-borders-4",
    "css-overflow-3",
    "css-text-4",
    "css-inline-3",
    "css-variables-2",
    "css-conditional-3",
    "mediaqueries-5",
    "css-display-4",
    "css-cascade-5",
    "css-sizing-4",
    "css-pseudo-4",
)

_EXPANSION_WAVES = (
    (
        "W1a_sync_and_c1_c3",
        "Волна 1А: Синхронизация уровней + C1-C3 (@supports, @media L4+L5, @layer, var(), sizing-4)",
        (
            "css-display-4",
            "css-cascade-5",
            "css-sizing-4",
            "css-variables-2",
            "css-conditional-3",
            "mediaqueries-4",
            "mediaqueries-5",
        ),
    ),
    (
        "W1b_c6_c8_box_inline_paint",
        "Волна 1Б: Ядро C6-C8 (текст L3+L4, инлайн, рамки, фоны, overflow, abspos, таблицы, псевдо)",
        (
            "css-backgrounds-3",
            "css-borders-4",
            "css-overflow-3",
            "css-inline-3",
            "css-text-3",
            "css-text-4",
            "css-position-3",
            "css-tables-3",
            "css-pseudo-4",
        ),
    ),
    (
        "W2_c9_flex_grid",
        "Волна 2: Современная раскладка C9 (Grid L2, Flexbox L2, Box Alignment Gaps)",
        (
            "css-grid-2",
            "css-flexbox-2",
            "css-gaps-1",
        ),
    ),
    (
        "W3_secondary_static_css",
        "Волна 3: Вторичные статические модули (UI L4, Lists L3, Logical L1, Color L5)",
        (
            "css-color-5",
            "css-ui-4",
            "css-lists-3",
            "css-logical-1",
        ),
    ),
)


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    uri = "file:" + os.path.abspath(db_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _is_css_shortname(sn: str, series_sn: str, is_css_wg: int) -> bool:
    if is_css_wg == 1:
        return True
    low = sn.lower()
    ser = series_sn.lower()
    return low.startswith("css") or ser.startswith("css")


def _load_browser_meta(
    browser_specs_path: str, probe_sizes_path: str
) -> Dict[str, Dict[str, Any]]:
    meta: Dict[str, Dict[str, Any]] = {}
    rows = read_json(browser_specs_path)
    if isinstance(rows, list):
        for r in rows:
            if not isinstance(r, dict):
                continue
            sn = str(r.get("shortname") or "").strip()
            if not sn:
                continue
            series = r.get("series") or {}
            tests = r.get("tests") or {}
            cats = r.get("categories") or []
            groups = r.get("groups") or []
            is_css_wg = 0
            for gr in groups:
                if isinstance(gr, dict) and "css" in str(gr.get("name") or "").lower():
                    is_css_wg = 1
                    break
            meta[sn] = {
                "standing": str(r.get("standing") or ""),
                "series_composition": str(r.get("seriesComposition") or ""),
                "series_shortname": str(series.get("shortname") or sn),
                "current_spec": str(series.get("currentSpecification") or sn),
                "is_browser": int("browser" in cats),
                "is_css_wg": is_css_wg,
                "wpt_paths": [str(p) for p in (tests.get("testPaths") or []) if str(p).strip()],
                "html_mb": 0.0,
            }
    if probe_sizes_path and os.path.isfile(probe_sizes_path):
        probe_doc = read_json(probe_sizes_path)
        for sp in (probe_doc.get("data") or {}).get("specs") or []:
            sn = str(sp.get("shortname") or "").strip()
            if sn in meta:
                hb = int(sp.get("html_bytes") or 0)
                meta[sn]["html_mb"] = round(hb / (1024.0 * 1024.0), 3)
    return meta


def _load_webref_graph(
    db_path: str, browser_meta: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    conn = _open_ro_sqlite(db_path)
    try:
        specs: Dict[str, Dict[str, Any]] = {}
        local_specs: Set[str] = set()
        local_series: Set[str] = set()
        for r in conn.execute(
            "SELECT shortname, spec_id, title, series_shortname, organization, "
            "standing, has_css, has_algorithms FROM specs"
        ):
            sn = str(r["shortname"])
            sid = str(r["spec_id"] or "")
            ser = str(r["series_shortname"] or sn)
            bmeta = browser_meta.get(sn, {})
            is_local = 1 if sid else 0
            if is_local:
                local_specs.add(sn)
                local_series.add(ser)
            specs[sn] = {
                "shortname": sn,
                "spec_id": sid,
                "title": str(r["title"] or ""),
                "series_shortname": ser,
                "organization": str(r["organization"] or ""),
                "standing": str(r["standing"] or bmeta.get("standing") or ""),
                "series_composition": str(bmeta.get("series_composition") or "full"),
                "current_spec": str(bmeta.get("current_spec") or sn),
                "is_browser": int(bmeta.get("is_browser", 0)),
                "is_css": 1 if _is_css_shortname(sn, ser, int(bmeta.get("is_css_wg", 0))) else 0,
                "is_local": is_local,
                "html_mb": float(bmeta.get("html_mb", 0.0)),
                "wpt_paths": list(bmeta.get("wpt_paths") or []),
            }

        br_edges: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        br_in: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for r in conn.execute(
            "SELECT source_shortname, target_shortname, COUNT(DISTINCT dfn_id) AS cnt "
            "FROM backrefs WHERE source_shortname != target_shortname "
            "GROUP BY source_shortname, target_shortname"
        ):
            src, dst, cnt = str(r["source_shortname"]), str(r["target_shortname"]), int(r["cnt"])
            if src in specs and dst in specs:
                br_edges[src][dst] = cnt
                br_in[dst][src] = cnt

        link_edges: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for r in conn.execute(
            "SELECT shortname, target_shortname, anchors_json FROM spec_links "
            "WHERE target_shortname != '' AND shortname != target_shortname"
        ):
            src, dst = str(r["shortname"]), str(r["target_shortname"])
            if src not in specs or dst not in specs:
                continue
            anchors_raw = str(r["anchors_json"] or "[]")
            anchors = json.loads(anchors_raw)
            w = max(1, len(anchors)) if isinstance(anchors, list) else 1
            link_edges[src][dst] += w

        ref_map: Dict[str, str] = {sn.lower(): sn for sn in specs}
        norm_edges: Dict[str, Set[str]] = defaultdict(set)
        for r in conn.execute(
            "SELECT shortname, ref_name FROM spec_refs WHERE ref_kind = 'normative'"
        ):
            src = str(r["shortname"])
            dst = ref_map.get(str(r["ref_name"] or "").lower(), "")
            if src in specs and dst and dst != src:
                norm_edges[src].add(dst)

        css_props_by_spec: Dict[str, Set[str]] = defaultdict(set)
        css_items_by_spec: Dict[str, int] = defaultdict(int)
        all_css_props: Set[str] = set()
        for r in conn.execute("SELECT shortname, item_kind, name FROM css_items"):
            sn = str(r["shortname"] or "")
            kind = str(r["item_kind"] or "")
            name = str(r["name"] or "").strip().lower()
            if sn:
                css_items_by_spec[sn] += 1
            if kind == "property" and name:
                all_css_props.add(name)
                if sn:
                    css_props_by_spec[sn].add(name)

        algos_by_spec: Dict[str, int] = defaultdict(int)
        for r in conn.execute("SELECT shortname, COUNT(*) AS cnt FROM algorithms GROUP BY shortname"):
            algos_by_spec[str(r["shortname"])] = int(r["cnt"])
    finally:
        conn.close()

    return {
        "specs": specs,
        "local_specs": local_specs,
        "local_series": local_series,
        "br_edges": br_edges,
        "br_in": br_in,
        "link_edges": link_edges,
        "norm_edges": norm_edges,
        "css_props_by_spec": css_props_by_spec,
        "css_items_by_spec": css_items_by_spec,
        "all_css_props": all_css_props,
        "algos_by_spec": algos_by_spec,
    }


def _eval_slice(
    label: str,
    subset: Set[str],
    g: Dict[str, Any],
    universe: Set[str] = frozenset(),
) -> Dict[str, Any]:
    eff_univ = universe if universe else subset
    br_self_in, br_cross_in, br_out = 0, 0, 0
    lnk_in, lnk_out = 0, 0
    nr_in, nr_out = 0, 0
    ext_targets_br: Set[str] = set()
    props: Set[str] = set()
    css_items = 0
    algos = 0
    html_mb = 0.0

    for src in subset:
        html_mb += g["specs"][src]["html_mb"]
        props.update(g["css_props_by_spec"].get(src, set()))
        css_items += g["css_items_by_spec"].get(src, 0)
        algos += g["algos_by_spec"].get(src, 0)
        for dst, w in g["br_edges"].get(src, {}).items():
            if dst in subset:
                br_self_in += w
            elif dst in eff_univ:
                br_cross_in += w
            else:
                br_out += w
                ext_targets_br.add(dst)
        for dst, w in g["link_edges"].get(src, {}).items():
            if dst in eff_univ:
                lnk_in += w
            else:
                lnk_out += w
        for dst in g["norm_edges"].get(src, set()):
            if dst in eff_univ:
                nr_in += 1
            else:
                nr_out += 1

    br_in = br_self_in + br_cross_in
    br_tot = br_in + br_out
    lnk_tot = lnk_in + lnk_out
    nr_tot = nr_in + nr_out
    all_props_n = max(1, len(g["all_css_props"]))
    return {
        "slice": label,
        "specs_count": len(subset),
        "html_mb": round(html_mb, 2),
        "algos_count": algos,
        "css_props_count": len(props),
        "css_props_pct": round(100.0 * len(props) / all_props_n, 2),
        "css_items_count": css_items,
        "backrefs_self_in": br_self_in,
        "backrefs_cross_corpus_in": br_cross_in,
        "backrefs_in": br_in,
        "backrefs_out": br_out,
        "self_closure_pct": round(100.0 * br_self_in / br_tot, 2) if br_tot else 0.0,
        "backrefs_closure_pct": round(100.0 * br_in / br_tot, 2) if br_tot else 0.0,
        "ext_target_specs_count": len(ext_targets_br),
        "links_in": lnk_in,
        "links_out": lnk_out,
        "links_closure_pct": round(100.0 * lnk_in / lnk_tot, 2) if lnk_tot else 0.0,
        "norm_refs_in": nr_in,
        "norm_refs_out": nr_out,
        "norm_refs_closure_pct": round(100.0 * nr_in / nr_tot, 2) if nr_tot else 0.0,
    }


def _compute_candidate_balance(
    sn: str,
    base_all: Set[str],
    base_css: Set[str],
    base_props: Set[str],
    g: Dict[str, Any],
) -> Dict[str, Any]:
    sp = g["specs"][sn]
    in_41_br = sum(w for src, w in g["br_in"].get(sn, {}).items() if src in base_all)
    in_css_br = sum(w for src, w in g["br_in"].get(sn, {}).items() if src in base_css)
    out_to_41_br = sum(w for dst, w in g["br_edges"].get(sn, {}).items() if dst in base_all)
    out_ext_br = sum(w for dst, w in g["br_edges"].get(sn, {}).items() if dst not in base_all)
    ext_targets = sorted(dst for dst in g["br_edges"].get(sn, {}) if dst not in base_all)

    in_41_nr = sum(1 for src in base_all if sn in g["norm_edges"].get(src, set()))
    in_css_nr = sum(1 for src in base_css if sn in g["norm_edges"].get(src, set()))
    out_ext_nr = sum(1 for dst in g["norm_edges"].get(sn, set()) if dst not in base_all)

    spec_props = g["css_props_by_spec"].get(sn, set())
    new_props = spec_props - base_props
    is_upgrade = 1 if sp["series_shortname"] in g["local_series"] else 0

    return {
        "shortname": sn,
        "series_shortname": sp["series_shortname"],
        "is_css": sp["is_css"],
        "is_browser": sp["is_browser"],
        "standing": sp["standing"],
        "series_composition": sp["series_composition"],
        "is_level_upgrade": is_upgrade,
        "html_mb": sp["html_mb"],
        "algos_count": g["algos_by_spec"].get(sn, 0),
        "new_css_props_count": len(new_props),
        "css_items_count": g["css_items_by_spec"].get(sn, 0),
        "in_from_css17_br": in_css_br,
        "in_from_41_br": in_41_br,
        "out_to_41_br": out_to_41_br,
        "out_to_outside_br": out_ext_br,
        "net_delta_41_br": in_41_br - out_ext_br,
        "in_from_css17_nr": in_css_nr,
        "in_from_41_nr": in_41_nr,
        "out_to_outside_nr": out_ext_nr,
        "net_delta_41_nr": in_41_nr - out_ext_nr,
        "outside_targets_count": len(ext_targets),
        "wpt_paths_count": len(sp["wpt_paths"]),
        "wpt_paths": ", ".join(sp["wpt_paths"]),
    }


def _simulate_greedy_curve(
    start_all: Set[str],
    start_css: Set[str],
    eligible_pool: List[str],
    g: Dict[str, Any],
    mode: str,
    max_steps: int,
) -> List[Dict[str, Any]]:
    cur_all = set(start_all)
    cur_css = set(start_css)
    cur_props: Set[str] = set()
    for s in cur_all:
        cur_props.update(g["css_props_by_spec"].get(s, set()))

    rem = [s for s in eligible_pool if s not in cur_all]
    s0_all = _eval_slice("step_0", cur_all, g)
    s0_css = _eval_slice("step_0_css", cur_css, g, cur_all)
    rows: List[Dict[str, Any]] = [
        {
            "step": 0,
            "added_spec": "(baseline_41)",
            "is_level_upgrade": 0,
            "in_closed_all_br": 0,
            "in_closed_css_br": 0,
            "new_out_ext_br": 0,
            "net_dangling_delta": 0,
            "all_dangling_br": s0_all["backrefs_out"],
            "all_closure_pct": s0_all["backrefs_closure_pct"],
            "css_dangling_br": s0_css["backrefs_out"],
            "css_closure_pct": s0_css["backrefs_closure_pct"],
            "css_self_closure_pct": s0_css["self_closure_pct"],
            "new_css_props": 0,
            "cum_css_props": s0_all["css_props_count"],
            "cum_css_props_pct": s0_all["css_props_pct"],
            "spec_html_mb": 0.0,
            "cum_html_mb": s0_all["html_mb"],
        }
    ]

    for step_idx in range(1, max_steps + 1):
        best_sn = ""
        best_key: Tuple[float, ...] = (-1e18,)
        best_stats: Tuple[int, int, int, int] = (0, 0, 0, 0)
        for sn in rem:
            in_all = sum(w for src, w in g["br_in"].get(sn, {}).items() if src in cur_all)
            in_css = sum(w for src, w in g["br_in"].get(sn, {}).items() if src in cur_css)
            out_ext = sum(w for dst, w in g["br_edges"].get(sn, {}).items() if dst not in cur_all)
            new_p = len(g["css_props_by_spec"].get(sn, set()) - cur_props)
            if in_css == 0 and new_p == 0:
                continue
            if mode == "css_pull":
                key = (float(in_css), float(in_all - out_ext), float(new_p), sn)
            else:
                net_val = float(in_all - out_ext)
                key = (net_val + 0.5 * float(in_css) + 1.5 * float(new_p), float(in_css), sn)
            if key > best_key:
                best_key = key
                best_sn = sn
                best_stats = (in_all, in_css, out_ext, new_p)
        if not best_sn:
            break
        in_all, in_css, out_ext, new_p = best_stats
        cur_all.add(best_sn)
        cur_css.add(best_sn)
        cur_props.update(g["css_props_by_spec"].get(best_sn, set()))
        rem.remove(best_sn)
        ev_all = _eval_slice(f"step_{step_idx}", cur_all, g)
        ev_css = _eval_slice(f"step_{step_idx}_css", cur_css, g, cur_all)
        sp = g["specs"][best_sn]
        rows.append(
            {
                "step": step_idx,
                "added_spec": best_sn,
                "is_level_upgrade": 1 if sp["series_shortname"] in g["local_series"] else 0,
                "in_closed_all_br": in_all,
                "in_closed_css_br": in_css,
                "new_out_ext_br": out_ext,
                "net_dangling_delta": out_ext - in_all,
                "all_dangling_br": ev_all["backrefs_out"],
                "all_closure_pct": ev_all["backrefs_closure_pct"],
                "css_dangling_br": ev_css["backrefs_out"],
                "css_closure_pct": ev_css["backrefs_closure_pct"],
                "css_self_closure_pct": ev_css["self_closure_pct"],
                "new_css_props": new_p,
                "cum_css_props": ev_all["css_props_count"],
                "cum_css_props_pct": ev_all["css_props_pct"],
                "spec_html_mb": sp["html_mb"],
                "cum_html_mb": ev_all["html_mb"],
            }
        )
    return rows


def _analyze_pack_closure(
    pack_specs: Iterable[str],
    base_all: Set[str],
    base_css: Set[str],
    g: Dict[str, Any],
) -> Dict[str, Any]:
    valid_pack = [s for s in pack_specs if s in g["specs"] and s not in base_all]
    pack_set = set(valid_pack)
    combined_all = base_all | pack_set
    combined_css = base_css | pack_set

    ev_before_all = _eval_slice("before_41", base_all, g)
    ev_after_all = _eval_slice("after_41_plus_pack", combined_all, g)
    ev_before_css = _eval_slice("before_css", base_css, g, base_all)
    ev_after_css = _eval_slice("after_css_plus_pack", combined_css, g, combined_all)

    pack_internal_br = 0
    pack_to_41_br = 0
    from_41_to_pack_br = 0
    from_css17_to_pack_br = 0
    pack_to_outside_br = 0
    outside_targets: Dict[str, int] = defaultdict(int)

    for src in pack_set:
        for dst, w in g["br_edges"].get(src, {}).items():
            if dst in pack_set:
                pack_internal_br += w
            elif dst in base_all:
                pack_to_41_br += w
            else:
                pack_to_outside_br += w
                outside_targets[dst] += w
    for src in base_all:
        for dst, w in g["br_edges"].get(src, {}).items():
            if dst in pack_set:
                from_41_to_pack_br += w
                if src in base_css:
                    from_css17_to_pack_br += w

    top_ext = [
        {"target_shortname": k, "backrefs_from_pack": v, "is_css": g["specs"][k]["is_css"]}
        for k, v in sorted(outside_targets.items(), key=lambda x: (-x[1], x[0]))[:20]
    ]
    return {
        "pack_specs": valid_pack,
        "pack_specs_count": len(valid_pack),
        "pack_html_mb": round(sum(g["specs"][s]["html_mb"] for s in valid_pack), 2),
        "from_41_to_pack_br": from_41_to_pack_br,
        "from_css17_to_pack_br": from_css17_to_pack_br,
        "pack_internal_mutual_br": pack_internal_br,
        "pack_back_to_41_br": pack_to_41_br,
        "pack_to_outside_br": pack_to_outside_br,
        "net_dangling_delta_all_br": ev_after_all["backrefs_out"] - ev_before_all["backrefs_out"],
        "before_41_closure_pct": ev_before_all["backrefs_closure_pct"],
        "after_41_closure_pct": ev_after_all["backrefs_closure_pct"],
        "before_css_closure_pct": ev_before_css["backrefs_closure_pct"],
        "after_css_closure_pct": ev_after_css["backrefs_closure_pct"],
        "before_css_self_closure_pct": ev_before_css["self_closure_pct"],
        "after_css_self_closure_pct": ev_after_css["self_closure_pct"],
        "before_css_dangling_br": ev_before_css["backrefs_out"],
        "after_css_dangling_br": ev_after_css["backrefs_out"],
        "css_props_before": ev_before_all["css_props_count"],
        "css_props_after": ev_after_all["css_props_count"],
        "css_props_pct_after": ev_after_all["css_props_pct"],
        "top_outside_targets": top_ext,
        "top_outside_targets_count": len(top_ext),
    }

def _audit_delta_specs(
    base_all: Set[str], pack_set: Set[str], g: Dict[str, Any]
) -> List[Dict[str, Any]]:
    by_series: Dict[str, List[str]] = defaultdict(list)
    for sn, sp in g["specs"].items():
        if sp["standing"] != "discontinued" and sp["series_composition"] != "fork":
            by_series[sp["series_shortname"]].append(sn)

    rows: List[Dict[str, Any]] = []
    for sn, sp in sorted(g["specs"].items()):
        if sp["is_css"] != 1 or sp["series_composition"] != "delta" or sn in base_all:
            continue
        in_41 = sum(w for src, w in g["br_in"].get(sn, {}).items() if src in base_all)
        props_delta = g["css_props_by_spec"].get(sn, set())
        if in_41 == 0 and not props_delta and sn not in pack_set:
            continue
        full_peers = sorted(
            p for p in by_series.get(sp["series_shortname"], [])
            if p != sn and g["specs"][p]["series_composition"] == "full"
        )
        base_in_41 = sorted(p for p in full_peers if p in base_all)
        refs_to_full = sum(g["br_edges"].get(sn, {}).get(p, 0) for p in full_peers)
        norm_to_full = sum(1 for p in full_peers if p in g["norm_edges"].get(sn, set()))
        full_only_props: Set[str] = set()
        for p in full_peers:
            full_only_props.update(g["css_props_by_spec"].get(p, set()))
        full_only_props -= props_delta
        rows.append(
            {
                "delta_shortname": sn,
                "series_shortname": sp["series_shortname"],
                "in_author14_pack": 1 if sn in pack_set else 0,
                "delta_html_mb": sp["html_mb"],
                "in_from_41_br": in_41,
                "delta_props_count": len(props_delta),
                "full_base_specs": ", ".join(full_peers) if full_peers else "(none)",
                "full_base_in_41": 1 if base_in_41 else 0,
                "refs_delta_to_full_br": refs_to_full,
                "norm_delta_to_full": norm_to_full,
                "props_only_in_full_base_count": len(full_only_props),
                "orphan_delta_without_base": 1 if (full_peers and not base_in_41) else 0,
            }
        )
    rows.sort(key=lambda r: (-r["in_author14_pack"], -r["orphan_delta_without_base"], -r["in_from_41_br"], r["delta_shortname"]))
    return rows


def _evaluate_waves_roadmap(
    base_all: Set[str], base_css: Set[str], g: Dict[str, Any]
) -> List[Dict[str, Any]]:
    cur_all = set(base_all)
    cur_css = set(base_css)
    ev0_all = _eval_slice("W0_baseline_41", cur_all, g)
    ev0_css = _eval_slice("W0_baseline_css", cur_css, g, cur_all)
    rows: List[Dict[str, Any]] = [
        {
            "wave_id": "W0_baseline_41",
            "wave_title": "Текущий локальный корпус (41 спека, из них 18 CSS)",
            "added_specs_count": 0,
            "added_specs": "(already_local)",
            "wave_html_mb": 0.0,
            "cum_specs_count": len(cur_all),
            "cum_html_mb": ev0_all["html_mb"],
            "wave_in_closed_br": 0,
            "wave_internal_mutual_br": 0,
            "wave_new_out_br": 0,
            "net_dangling_delta_br": 0,
            "all_dangling_br": ev0_all["backrefs_out"],
            "all_closure_pct": ev0_all["backrefs_closure_pct"],
            "css_dangling_br": ev0_css["backrefs_out"],
            "css_corpus_closure_pct": ev0_css["backrefs_closure_pct"],
            "css_self_closure_pct": ev0_css["self_closure_pct"],
            "cum_css_props": ev0_all["css_props_count"],
            "cum_css_props_pct": ev0_all["css_props_pct"],
        }
    ]
    prev_all_out = ev0_all["backrefs_out"]
    for wid, wtitle, wspecs in _EXPANSION_WAVES:
        valid = [s for s in wspecs if s in g["specs"] and s not in cur_all]
        wset = set(valid)
        in_closed = sum(
            w for src in cur_all for dst, w in g["br_edges"].get(src, {}).items() if dst in wset
        )
        mutual = sum(
            w for src in wset for dst, w in g["br_edges"].get(src, {}).items() if dst in wset
        )
        next_all = cur_all | wset
        next_css = cur_css | {s for s in wset if g["specs"][s]["is_css"] == 1}
        new_out = sum(
            w for src in wset for dst, w in g["br_edges"].get(src, {}).items() if dst not in next_all
        )
        ev_all = _eval_slice(wid, next_all, g)
        ev_css = _eval_slice(f"{wid}_css", next_css, g, next_all)
        w_mb = round(sum(g["specs"][s]["html_mb"] for s in valid), 2)
        rows.append(
            {
                "wave_id": wid,
                "wave_title": wtitle,
                "added_specs_count": len(valid),
                "added_specs": ", ".join(valid),
                "wave_html_mb": w_mb,
                "cum_specs_count": len(next_all),
                "cum_html_mb": ev_all["html_mb"],
                "wave_in_closed_br": in_closed,
                "wave_internal_mutual_br": mutual,
                "wave_new_out_br": new_out,
                "net_dangling_delta_br": ev_all["backrefs_out"] - prev_all_out,
                "all_dangling_br": ev_all["backrefs_out"],
                "all_closure_pct": ev_all["backrefs_closure_pct"],
                "css_dangling_br": ev_css["backrefs_out"],
                "css_corpus_closure_pct": ev_css["backrefs_closure_pct"],
                "css_self_closure_pct": ev_css["self_closure_pct"],
                "cum_css_props": ev_all["css_props_count"],
                "cum_css_props_pct": ev_all["css_props_pct"],
            }
        )
        cur_all = next_all
        cur_css = next_css
        prev_all_out = ev_all["backrefs_out"]
    return rows


class AuditSpecClosureAutomaton(BaseAutomaton):
    NAME = "audit_spec_closure"
    DESCRIPTION = (
        "Доказательный аудит графа замыкания спецификаций (внутрь vs наружу) "
        "для 41 канонической спеки, 17 CSS-спек и внешних кандидатов"
    )
    VERSION = "1.1.0"

    def setup_args(self) -> None:
        self.parser.add_argument("--curated-db", default=_DEFAULT_CURATED_DB, help="Путь к webref_curated.db")
        self.parser.add_argument("--sources", default=_DEFAULT_SOURCES, help="Путь к fetchers/sources.json")
        self.parser.add_argument("--browser-specs", default=_DEFAULT_BROWSER_SPECS, help="Путь к browser_specs.json")
        self.parser.add_argument("--probe-sizes", default=_DEFAULT_PROBE_SIZES, help="Путь к probe_spec_sizes_00.json")
        self.parser.add_argument("--max-steps", type=int, default=25, help="Длина пошаговой кривой замыкания")
        self.parser.add_argument(
            "--pack",
            default=",".join(_AUTHOR14_PACK),
            help="Список shortname пакета через запятую для пакетного аудита (по умолчанию пакет из 14 спек)",
        )

    def validate_inputs(self) -> None:
        self.curated_db = self.fail_fast_file(self.args.curated_db, "webref_curated.db")
        self.sources_file = self.fail_fast_file(self.args.sources, "fetchers/sources.json")
        self.browser_specs_file = self.fail_fast_file(self.args.browser_specs, "fetchers/browser_specs.json")
        self.probe_sizes_file = self.args.probe_sizes if os.path.isfile(self.args.probe_sizes) else ""

    def _build_markdown(self, res: Dict[str, Any]) -> None:
        md = self.create_markdown_report("Доказательный аудит графа замыкания спецификаций (laba_10)")
        md.h2("1. Базовые срезы (честная метрика: внутри среза vs в корпусе 41 vs реально снаружи)")
        md.table(
            res["baseline_slices"],
            [
                ("slice", "Срез", "l", None),
                ("specs_count", "Спек", "r", None),
                ("html_mb", "HTML MB", "r", ".2f"),
                ("css_props_count", "CSS props", "r", None),
                ("css_props_pct", "Props %", "r", ".1f"),
                ("backrefs_self_in", "BR в срезе", "r", None),
                ("backrefs_cross_corpus_in", "BR в ост.41", "r", None),
                ("backrefs_in", "BR в корпусе", "r", None),
                ("backrefs_out", "BR висячих", "r", None),
                ("self_closure_pct", "Self %", "r", ".2f"),
                ("backrefs_closure_pct", "В корпусе %", "r", ".2f"),
            ],
        )

        md.h2("2. Волновая дорожная карта добора (что, сколько и когда качать по слоям движка)")
        md.table(
            res["waves_roadmap"],
            [
                ("wave_id", "Волна", "l", None),
                ("added_specs_count", "+Спек", "r", None),
                ("wave_html_mb", "+MB", "r", ".2f"),
                ("cum_specs_count", "Σ Спек", "r", None),
                ("cum_html_mb", "Σ MB", "r", ".2f"),
                ("wave_in_closed_br", "In закрыто", "r", None),
                ("wave_internal_mutual_br", "Внутри волны", "r", None),
                ("wave_new_out_br", "+Out новых", "r", None),
                ("net_dangling_delta_br", "ΔВисячих", "r", None),
                ("all_dangling_br", "Висячих All", "r", None),
                ("css_corpus_closure_pct", "CSS в корп.%", "r", ".2f"),
                ("all_closure_pct", "All замк.%", "r", ".2f"),
                ("cum_css_props", "Σ Props", "r", None),
            ],
        )

        pk = res["author14_pack_audit"]
        md.h2("3. Аудит пакета --pack (по умолчанию: 14 спек из рекомендации, ISSUE-02)")
        md.kv(
            {
                "Пакет": ", ".join(pk["pack_specs"]),
                "Спек в пакете": pk["pack_specs_count"],
                "HTML размер пакета (MB)": pk["pack_html_mb"],
                "Закрыто хвостов из 41 (backrefs)": pk["from_41_to_pack_br"],
                "Закрыто хвостов из CSS-18 (backrefs)": pk["from_css17_to_pack_br"],
                "Взаимно погашено внутри пакета": pk["pack_internal_mutual_br"],
                "Обратных ссылок из пакета в 41": pk["pack_back_to_41_br"],
                "НОВЫХ наружных хвостов из пакета наружу": pk["pack_to_outside_br"],
                "Чистая дельта наружных хвостов 41 (отриц. = сжатие)": pk["net_dangling_delta_all_br"],
                "Замкнутость всех 41 -> 41+pack (%)": f"{pk['before_41_closure_pct']}% -> {pk['after_41_closure_pct']}%",
                "Замкнутость CSS в корпусе (%)": f"{pk['before_css_closure_pct']}% -> {pk['after_css_closure_pct']}%",
                "Само-замкнутость CSS без учёта HTML/DOM (%)": f"{pk['before_css_self_closure_pct']}% -> {pk['after_css_self_closure_pct']}%",
                "Покрытие CSS-свойств": f"{pk['css_props_before']} -> {pk['css_props_after']} ({pk['css_props_pct_after']}%)",
            }
        )
        md.h3("Главные наружные хвосты пакета --pack")
        md.table(
            pk["top_outside_targets"],
            [
                ("target_shortname", "Внешняя цель", "l", None),
                ("backrefs_from_pack", "Хвостов из пакета", "r", None),
                ("is_css", "CSS?", "r", None),
            ],
        )

        md.h2("4. Проверка целостности delta-спецификаций (зависимость от базового full-уровня)")
        md.table(
            res["delta_specs_audit"],
            [
                ("delta_shortname", "Delta-спека", "l", None),
                ("in_author14_pack", "В 14?", "r", None),
                ("delta_html_mb", "MB", "r", ".2f"),
                ("full_base_specs", "Базовый full-уровень", "l", None),
                ("full_base_in_41", "База в 41?", "r", None),
                ("refs_delta_to_full_br", "BR в базу", "r", None),
                ("norm_delta_to_full", "Norm в базу", "r", None),
                ("props_only_in_full_base_count", "Props только в базе", "r", None),
                ("orphan_delta_without_base", "Сирота?", "r", None),
            ],
        )

        md.h2("3. Индивидуальный баланс кандидатов: сколько внутрь vs сколько наружу (CSS-кандидаты)")
        md.table(
            res["css_candidates_balance"],
            [
                ("shortname", "Спека", "l", None),
                ("is_level_upgrade", "Upg?", "r", None),
                ("html_mb", "MB", "r", ".2f"),
                ("new_css_props_count", "+Props", "r", None),
                ("in_from_css17_br", "In(CSS17)", "r", None),
                ("in_from_41_br", "In(41)", "r", None),
                ("out_to_outside_br", "Out(ext)", "r", None),
                ("net_delta_41_br", "Net(In-Out)", "r", None),
                ("wpt_paths", "WPT пути", "l", None),
            ],
        )

        md.h2("4. Пошаговая кривая замыкания CSS-графа (стратегия: нетто-баланс In - Out + свойства)")
        md.table(
            res["closure_curve_net"],
            [
                ("step", "Шаг", "r", None),
                ("added_spec", "Добавлена спека", "l", None),
                ("in_closed_css_br", "In(CSS)", "r", None),
                ("in_closed_all_br", "In(All)", "r", None),
                ("new_out_ext_br", "+Out(ext)", "r", None),
                ("net_dangling_delta", "ΔХвостов", "r", None),
                ("all_dangling_br", "Хвостов All", "r", None),
                ("css_closure_pct", "CSS замк.%", "r", ".2f"),
                ("all_closure_pct", "All замк.%", "r", ".2f"),
                ("cum_css_props", "Props", "r", None),
                ("cum_html_mb", "Σ MB", "r", ".2f"),
            ],
        )

        md.h2("5. Пошаговая кривая замыкания CSS-графа (стратегия: макс. закрытие хвостов CSS)")
        md.table(
            res["closure_curve_pull"],
            [
                ("step", "Шаг", "r", None),
                ("added_spec", "Добавлена спека", "l", None),
                ("in_closed_css_br", "In(CSS)", "r", None),
                ("in_closed_all_br", "In(All)", "r", None),
                ("new_out_ext_br", "+Out(ext)", "r", None),
                ("net_dangling_delta", "ΔХвостов", "r", None),
                ("all_dangling_br", "Хвостов All", "r", None),
                ("css_closure_pct", "CSS замк.%", "r", ".2f"),
                ("all_closure_pct", "All замк.%", "r", ".2f"),
                ("cum_css_props", "Props", "r", None),
                ("cum_html_mb", "Σ MB", "r", ".2f"),
            ],
        )
        md.save()

    def process(self) -> Dict[str, Any]:
        self.logger.to_both("[*] Загрузка webref_curated.db и browser_specs.json...")
        browser_meta = _load_browser_meta(self.browser_specs_file, self.probe_sizes_file)
        g = _load_webref_graph(self.curated_db, browser_meta)

        base_all = set(g["local_specs"])
        base_css = {s for s in base_all if g["specs"][s]["is_css"] == 1}
        base_non_css = base_all - base_css
        base_props: Set[str] = set()
        for s in base_all:
            base_props.update(g["css_props_by_spec"].get(s, set()))

        baseline_slices = [
            _eval_slice("canon_41_all", base_all, g, base_all),
            _eval_slice("canon_41_css18", base_css, g, base_all),
            _eval_slice("canon_41_non_css23", base_non_css, g, base_all),
        ]

        all_candidates: List[Dict[str, Any]] = []
        css_candidates: List[Dict[str, Any]] = []
        eligible_css_pool: List[str] = []

        for sn, sp in g["specs"].items():
            if sn in base_all:
                continue
            if sp["series_composition"] == "fork" or sp["standing"] == "discontinued":
                continue
            row = _compute_candidate_balance(sn, base_all, base_css, base_props, g)
            if row["in_from_41_br"] > 0 or row["new_css_props_count"] > 0:
                all_candidates.append(row)
            if sp["is_css"] == 1 and (row["in_from_css17_br"] > 0 or row["new_css_props_count"] > 0 or row["in_from_41_br"] > 0):
                css_candidates.append(row)
                if sp["is_browser"] == 1 or row["in_from_css17_br"] > 0 or row["new_css_props_count"] > 0:
                    eligible_css_pool.append(sn)

        all_candidates.sort(key=lambda r: (-r["in_from_41_br"], -r["net_delta_41_br"], r["shortname"]))
        css_candidates.sort(key=lambda r: (-r["in_from_css17_br"], -r["new_css_props_count"], r["shortname"]))

        curve_pull = _simulate_greedy_curve(
            base_all, base_css, eligible_css_pool, g, "css_pull", self.args.max_steps
        )
        curve_net = _simulate_greedy_curve(
            base_all, base_css, eligible_css_pool, g, "net_balance", self.args.max_steps
        )
        pack_items = [x.strip() for x in str(self.args.pack or "").split(",") if x.strip()]
        pack_analysis = _analyze_pack_closure(pack_items, base_all, base_css, g)
        waves_roadmap = _evaluate_waves_roadmap(base_all, base_css, g)
        delta_specs_audit = _audit_delta_specs(base_all, set(pack_items), g)

        # Проверка хвостов 41 по целям (куда именно вылетают ссылки из 41 и из CSS-18)
        out_from_41: Dict[str, int] = defaultdict(int)
        out_from_css17: Dict[str, int] = defaultdict(int)
        for src in base_all:
            for dst, w in g["br_edges"].get(src, {}).items():
                if dst not in base_all:
                    out_from_41[dst] += w
                    if src in base_css:
                        out_from_css17[dst] += w
        top_dangling_targets = [
            {
                "target_shortname": dst,
                "is_css": g["specs"][dst]["is_css"],
                "from_41_br": cnt,
                "from_css17_br": out_from_css17.get(dst, 0),
                "target_own_out_br": sum(
                    w for t2, w in g["br_edges"].get(dst, {}).items() if t2 not in base_all
                ),
            }
            for dst, cnt in sorted(out_from_41.items(), key=lambda x: (-x[1], x[0]))[:60]
        ]

        result: Dict[str, Any] = {
            "status": "ok",
            "total_webref_specs": len(g["specs"]),
            "total_unique_css_props": len(g["all_css_props"]),
            "canon_41_count": len(base_all),
            "canon_css18_count": len(base_css),
            "baseline_slices": baseline_slices,
            "baseline_slices_count": len(baseline_slices),
            "waves_roadmap": waves_roadmap,
            "waves_roadmap_count": len(waves_roadmap),
            "author14_pack_audit": pack_analysis,
            "delta_specs_audit": delta_specs_audit,
            "delta_specs_audit_count": len(delta_specs_audit),
            "top_dangling_targets": top_dangling_targets,
            "top_dangling_targets_count": len(top_dangling_targets),
            "css_candidates_balance": css_candidates,
            "css_candidates_balance_count": len(css_candidates),
            "all_candidates_balance": all_candidates,
            "all_candidates_balance_count": len(all_candidates),
            "closure_curve_pull": curve_pull,
            "closure_curve_pull_count": len(curve_pull),
            "closure_curve_net": curve_net,
            "closure_curve_net_count": len(curve_net),
        }

        self._build_markdown(result)
        s_all = baseline_slices[0]
        s_css = baseline_slices[1]
        self.logger.to_both(
            f"[+] Canon 41: BR in={s_all['backrefs_in']} / out={s_all['backrefs_out']} "
            f"(closure={s_all['backrefs_closure_pct']}%), CSS props={s_all['css_props_count']}/{len(g['all_css_props'])}"
        )
        self.logger.to_both(
            f"[+] Canon CSS-18: self_in={s_css['backrefs_self_in']}, cross_41_in={s_css['backrefs_cross_corpus_in']}, "
            f"dangling_out={s_css['backrefs_out']} (self={s_css['self_closure_pct']}%, corpus={s_css['backrefs_closure_pct']}%)"
        )
        self.logger.to_both(
            f"[+] Pack ({pack_analysis['pack_specs_count']} specs, +{pack_analysis['pack_html_mb']} MB): "
            f"in_from_41={pack_analysis['from_41_to_pack_br']}, mutual={pack_analysis['pack_internal_mutual_br']}, "
            f"new_out={pack_analysis['pack_to_outside_br']}, net_delta={pack_analysis['net_dangling_delta_all_br']:+d}, "
            f"CSS corpus closure {pack_analysis['before_css_closure_pct']}% -> {pack_analysis['after_css_closure_pct']}% "
            f"(self {pack_analysis['before_css_self_closure_pct']}% -> {pack_analysis['after_css_self_closure_pct']}%)"
        )
        return result


if __name__ == "__main__":
    AuditSpecClosureAutomaton().run()
