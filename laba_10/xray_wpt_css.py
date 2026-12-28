#!/usr/bin/env python3
"""
laba_10/xray_wpt_css.py — Доказательный рентген всего WPT css/ и сравнение «12 апостолов vs Аналитика».

Читает напрямую из wpt-full-*.zip + MANIFEST-*.json.gz в памяти (0 распаковки на диск, 0 regex):
  1. Индексирует все ~40k тестов css/ (все типы, включая testharness) в laba_10/out/wpt_css_xray.sqlite.
  2. Строит доказательную воронку 40k -> исполнимые -> домены (L1..L6) с честной ценой в минутах Chrome
     по реальному AVG(elapsed_ms) из laba_09/oracle_db/chrome_oracle.sqlite.
  3. Показывает прямые дыры и шум «12 апостолов» по свойствам (67 core / 843 all), @-правилам,
     CSS-функциям и <link rel="help">-спекам.
  4. Строит компактные признаковые профили (Stratified Set Cover cap=5 / cap=15) и сравнивает
     их с P0 (40k) и P1 (12 апостолов) по покрытию и стоимости прогона.
"""

import gzip
import json
import os
import posixpath
import sqlite3
import sys
import time
import zipfile
from collections import Counter, defaultdict
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import urlparse

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
for _p in (_TOOLS_DIR, _SCRIPT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton  # noqa: E402
from io_kit import read_json  # noqa: E402
from css_feature_scanner import scan_wpt_html_bytes  # noqa: E402


_DEFAULT_LATEST_PTR = os.path.join(_ROOT_DIR, "fetchers", "external", "wpt_snapshots", "latest.json")
_DEFAULT_CURATED_DB = os.path.join(_ROOT_DIR, "webref", "webref_curated.db")
_DEFAULT_PROP_TABLES = os.path.join(_ROOT_DIR, "laba_09", "out", "css_property_tables.json")
_DEFAULT_ORACLE_DB = os.path.join(_ROOT_DIR, "laba_09", "oracle_db", "chrome_oracle.sqlite")

_CANON_12_SUITES = frozenset({
    "css/CSS2", "css/selectors", "css/css-syntax", "css/css-values",
    "css/css-cascade", "css/css-box", "css/css-display", "css/css-sizing",
    "css/css-color", "css/css-position", "css/css-tables", "css/css-backgrounds",
})
_CANON_12_TYPES = frozenset({"reftest", "visual", "manual", "crashtest"})
_ALL_CSS_TYPES = ("reftest", "testharness", "visual", "manual", "crashtest", "print-reftest")
_WPTSERVE_EXTS = (".py", ".asis", ".headers", ".sub.html", ".sub.htm", ".sub.xhtml", ".sub.xht", ".sub.svg")

_CORE_67_PROPS = frozenset({
    "display", "position", "float", "clear", "box-sizing", "visibility", "opacity", "overflow",
    "overflow-x", "overflow-y", "z-index", "width", "height", "min-width", "min-height",
    "max-width", "max-height", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "padding-top", "padding-right", "padding-bottom", "padding-left",
    "border-top-width", "border-right-width", "border-bottom-width", "border-left-width",
    "border-top-style", "border-right-style", "border-bottom-style", "border-left-style",
    "border-top-color", "border-right-color", "border-bottom-color", "border-left-color",
    "top", "right", "bottom", "left", "color", "background-color", "background-image",
    "font-size", "font-weight", "font-style", "font-family", "line-height",
    "text-align", "text-indent", "vertical-align", "white-space", "direction",
    "letter-spacing", "word-spacing", "list-style-type", "border-collapse", "border-spacing",
    "table-layout", "caption-side", "empty-cells", "aspect-ratio", "margin-trim",
    "content", "transform",
})

_WAVE_SUITES_DECLARATIVE = {
    "W1a_c1_c6_c8_active": frozenset({
        "css/CSS2", "css/css-syntax", "css/selectors", "css/css-cascade", "css/css-values",
        "css/css-variables", "css/css-conditional", "css/mediaqueries", "css/css-box",
        "css/css-display", "css/css-sizing", "css/css-color", "css/css-backgrounds",
        "css/css-borders", "css/css-overflow", "css/css-fonts", "css/css-text",
        "css/css-inline", "css/css-namespaces",
    }),
    "W1b_c7_pos_tables_pseudo": frozenset({
        "css/css-position", "css/css-tables", "css/css-pseudo",
        "css/css-lists", "css/css-content", "css/css-align",
    }),
    "W2_c9_flex_grid": frozenset({
        "css/css-flexbox", "css/css-grid", "css/css-gaps",
    }),
    "W3_secondary_static_css": frozenset({
        "css/css-images", "css/css-ui", "css/css-logical", "css/css-text-decor",
        "css/css-viewport", "css/css-contain", "css/cssom", "css/cssom-view",
        "css/css-style-attr", "css/css-nesting", "css/css-env",
    }),
    "W4b_typography_vmode_ruby": frozenset({
        "css/css-writing-modes", "css/css-ruby", "css/WOFF2",
        "css/css-font-loading", "css/css-counter-styles",
    }),
    "W4c_visual_fx_motion": frozenset({
        "css/css-transforms", "css/css-animations", "css/css-transitions", "css/filter-effects",
        "css/css-masking", "css/compositing", "css/css-view-transitions", "css/motion",
        "css/css-scroll-snap", "css/css-scroll-anchoring", "css/css-overscroll-behavior",
        "css/css-shapes", "css/css-will-change", "css/css-easing",
    }),
    "W4d_paged_multicol_anchor_houdini": frozenset({
        "css/css-break", "css/css-multicol", "css/css-page", "css/css-regions",
        "css/css-anchor-position", "css/css-shadow-parts", "css/css-scoping",
        "css/css-typed-om", "css/css-properties-values-api", "css/css-paint-api",
        "css/css-layout-api", "css/css-mixins",
    }),
}

_SUITE_TO_BASE_WAVE = {
    s: wave_name
    for wave_name, suites in _WAVE_SUITES_DECLARATIVE.items()
    for s in suites
}

_XRAY_SCHEMA_SQL = """
CREATE TABLE tests (
    case_id TEXT PRIMARY KEY,
    rel_file TEXT NOT NULL,
    suite TEXT NOT NULL,
    subdir TEXT NOT NULL,
    test_type TEXT NOT NULL,
    in_canon_12 INTEGER NOT NULL,
    is_wptserve INTEGER NOT NULL,
    in_zip INTEGER NOT NULL,
    refs_count INTEGER NOT NULL,
    refs_missing INTEGER NOT NULL,
    byte_size INTEGER NOT NULL,
    has_doctype INTEGER NOT NULL,
    has_fuzzy INTEGER NOT NULL,
    has_script INTEGER NOT NULL,
    uses_testharness_js INTEGER NOT NULL,
    uses_testdriver_js INTEGER NOT NULL,
    js_api_bucket TEXT NOT NULL,
    has_iframe INTEGER NOT NULL,
    has_svg INTEGER NOT NULL,
    has_canvas INTEGER NOT NULL,
    has_img INTEGER NOT NULL,
    has_external_css INTEGER NOT NULL,
    missing_local_refs INTEGER NOT NULL,
    uses_ahem INTEGER NOT NULL,
    has_font_face INTEGER NOT NULL,
    has_custom_prop INTEGER NOT NULL,
    stop_features_mask INTEGER NOT NULL,
    engine_wave TEXT NOT NULL,
    layer_bucket TEXT NOT NULL,
    props_count INTEGER NOT NULL,
    core67_only INTEGER NOT NULL,
    help_specs_json TEXT NOT NULL,
    help_in_41_state TEXT NOT NULL,
    props_json TEXT NOT NULL,
    at_rules_json TEXT NOT NULL,
    funcs_json TEXT NOT NULL
);
CREATE INDEX idx_xray_suite_type ON tests(suite, test_type);
CREATE INDEX idx_xray_layer ON tests(layer_bucket);
CREATE INDEX idx_xray_wave ON tests(engine_wave, layer_bucket);
CREATE INDEX idx_xray_canon ON tests(in_canon_12);
"""


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    uri = "file:" + os.path.abspath(db_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _suite_and_subdir(rel_file: str) -> Tuple[str, str]:
    parts = rel_file.split("/")
    suite = "/".join(parts[:2]) if len(parts) >= 2 else parts[0]
    subdir = "/".join(parts[:3]) if len(parts) >= 3 else suite
    return suite, subdir


def _is_wptserve_file(rel_file: str) -> bool:
    low = rel_file.lower()
    return any(low.endswith(ext) for ext in _WPTSERVE_EXTS)


def _norm_url_base(raw_url: str) -> str:
    s = raw_url.strip()
    if not s:
        return ""
    p = urlparse(s)
    if not p.netloc:
        return ""
    path = p.path or "/"
    for suffix in ("/index.html", "/Overview.html", "/index.htm"):
        if path.endswith(suffix):
            path = path[: -len(suffix)] + "/"
    if not path.endswith("/"):
        path = path + "/"
    return f"{p.netloc.lower()}{path.lower()}"


def _load_spec_url_index(curated_db: str) -> Tuple[Dict[str, str], Set[str], Dict[str, str]]:
    conn = _open_ro_sqlite(curated_db)
    url_to_sn: Dict[str, str] = {}
    local_specs: Set[str] = set()
    prop_owner: Dict[str, str] = {}
    try:
        for r in conn.execute("SELECT shortname, spec_id, url, nightly_url FROM specs"):
            sn = str(r["shortname"])
            if str(r["spec_id"] or ""):
                local_specs.add(sn)
            for u in (str(r["url"] or ""), str(r["nightly_url"] or "")):
                nb = _norm_url_base(u)
                if nb:
                    url_to_sn[nb] = sn
        for r in conn.execute("SELECT shortname, name FROM css_items WHERE item_kind = 'property'"):
            p = str(r["name"] or "").strip().lower()
            if p and p not in prop_owner:
                prop_owner[p] = str(r["shortname"] or "")
    finally:
        conn.close()
    return url_to_sn, local_specs, prop_owner


def _map_help_url_to_spec(raw_url: str, url_to_sn: Dict[str, str]) -> str:
    s = raw_url.strip()
    if not s:
        return ""
    p = urlparse(s)
    if not p.netloc:
        return ""
    host = p.netloc.lower()
    path = (p.path or "/").lower()
    nb = _norm_url_base(s)
    if nb in url_to_sn:
        return url_to_sn[nb]
    parts = [seg for seg in path.split("/") if seg]
    if host in ("www.w3.org", "w3.org") and len(parts) >= 2 and parts[0] == "tr":
        cand = f"www.w3.org/tr/{parts[1]}/"
        if cand in url_to_sn:
            return url_to_sn[cand]
        if parts[1] in ("css2", "css21", "css22"):
            return "CSS2"
        return parts[1]
    if host in ("drafts.csswg.org", "drafts.fxtf.org", "drafts.css-houdini.org") and parts:
        cand = f"{host}/{parts[0]}/"
        if cand in url_to_sn:
            return url_to_sn[cand]
        if parts[0] in ("css2", "css21", "css22"):
            return "CSS2"
        return parts[0]
    if host in ("html.spec.whatwg.org",):
        return "html"
    if host in ("dom.spec.whatwg.org",):
        return "dom"
    return ""


def _walk_manifest_css(manifest_gz: str) -> List[Dict[str, Any]]:
    with gzip.open(manifest_gz, "rt", encoding="utf-8") as f:
        doc = json.load(f)
    items_root = doc.get("items") or {}
    out: List[Dict[str, Any]] = []

    def _walk(node: Any, prefix: str, test_type: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                nxt = f"{prefix}/{k}" if prefix else k
                _walk(v, nxt, test_type)
            return
        if not isinstance(node, list) or not prefix.startswith("css/"):
            return
        for v_idx, variant in enumerate(node[1:]):
            if not isinstance(variant, list):
                continue
            test_url = str(variant[0]) if (variant and variant[0]) else prefix
            rel = test_url.lstrip("/")
            for sep in ("#", "?"):
                idx = rel.find(sep)
                if idx >= 0:
                    rel = rel[:idx]
            rel = rel or prefix
            refs: List[str] = []
            if test_type in ("reftest", "print-reftest") and len(variant) >= 2 and isinstance(variant[1], list):
                for item in variant[1]:
                    if isinstance(item, list) and item:
                        rurl = str(item[0]).lstrip("/")
                        for sep in ("#", "?"):
                            idx = rurl.find(sep)
                            if idx >= 0:
                                rurl = rurl[:idx]
                        if rurl:
                            refs.append(rurl)
            clean_url = test_url.lstrip("/")
            cid = f"{test_type}:{clean_url}" if (v_idx > 0 or "?" in clean_url or "#" in clean_url) else f"{test_type}:{rel}"
            suite, subdir = _suite_and_subdir(rel)
            out.append({
                "case_id": cid,
                "rel_file": rel,
                "suite": suite,
                "subdir": subdir,
                "test_type": test_type,
                "refs": refs,
            })

    for ttype in _ALL_CSS_TYPES:
        css_sub = (items_root.get(ttype) or {}).get("css")
        if css_sub is not None:
            _walk(css_sub, "css", ttype)
    return out


def _detect_zip_root_prefix(zf: zipfile.ZipFile) -> str:
    first_seg = ""
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/").lstrip("/")
        if "/" not in name:
            return ""
        seg = name.split("/", 1)[0]
        if not first_seg:
            first_seg = seg
        elif seg != first_seg:
            return ""
    return (first_seg + "/") if first_seg else ""


def _read_oracle_timing(oracle_db: str) -> Dict[str, Any]:
    if not oracle_db or not os.path.isfile(oracle_db):
        return {
            "rows_measured": 0,
            "test_rows_measured": 0,
            "ref_rows_measured": 0,
            "non_ok_rows_measured": 0,
            "testharness_rows_measured": 0,
            "avg_ms_ok_only": 220.0,
            "avg_ms_all_statuses": 220.0,
            "ref_renders_per_test": 1.25,
            "workers_ref": 8,
            "est_min_per_1k_reftest_8w": 0.66,
            "testharness_cost_status": "unmeasured_no_oracle_db",
        }
    conn = _open_ro_sqlite(oracle_db)
    try:
        r = conn.execute(
            "SELECT "
            "COUNT(*) AS n_all, "
            "SUM(CASE WHEN split = 'ref' THEN 1 ELSE 0 END) AS n_ref, "
            "SUM(CASE WHEN split != 'ref' THEN 1 ELSE 0 END) AS n_test, "
            "SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS n_non_ok, "
            "SUM(CASE WHEN test_type = 'testharness' THEN 1 ELSE 0 END) AS n_th, "
            "AVG(CASE WHEN status = 'ok' AND elapsed_ms > 0 THEN elapsed_ms END) AS avg_ok, "
            "AVG(CASE WHEN elapsed_ms > 0 THEN elapsed_ms END) AS avg_all "
            "FROM snapshots"
        ).fetchone()
        n_all = int(r["n_all"] or 0)
        n_ref = int(r["n_ref"] or 0)
        n_test = int(r["n_test"] or 0)
        n_non_ok = int(r["n_non_ok"] or 0)
        n_th = int(r["n_th"] or 0)
        avg_ok = float(r["avg_ok"] or 220.0)
        avg_all = float(r["avg_all"] or avg_ok)
    finally:
        conn.close()
    ref_mult = n_all / max(1, n_test) if n_test > 0 else 1.25
    # На 1 тест-кейс reftest приходится ref_mult рендеров (сам тест + амортизированный *-ref.html)
    eff_case_ms = (avg_all * ref_mult * 1.15) / 8.0
    return {
        "rows_measured": n_all,
        "test_rows_measured": n_test,
        "ref_rows_measured": n_ref,
        "non_ok_rows_measured": n_non_ok,
        "testharness_rows_measured": n_th,
        "avg_ms_ok_only": round(avg_ok, 1),
        "avg_ms_all_statuses": round(avg_all, 1),
        "ref_renders_per_test": round(ref_mult, 3),
        "workers_ref": 8,
        "est_min_per_1k_reftest_8w": round((1000.0 * eff_case_ms) / 60000.0, 2),
        "testharness_cost_status": "measured" if n_th > 0 else "unmeasured_zero_rows_in_oracle",
    }


def _compute_stop_mask(flags: Dict[str, int]) -> int:
    bits = (
        ("uses_flex", 1),
        ("uses_grid", 2),
        ("uses_transforms", 4),
        ("uses_animations", 8),
        ("uses_filters_masks", 16),
        ("uses_multicol_break", 32),
        ("uses_writing_mode_vertical", 64),
        ("uses_anchor_pos", 128),
        ("uses_view_transitions", 256),
        ("uses_paged_media", 512),
        ("uses_ruby", 1024),
        ("uses_container_queries", 2048),
    )
    mask = 0
    for k, bit in bits:
        if flags.get(k, 0):
            mask |= bit
    return mask


def _classify_wave_and_exec(
    rec: Dict[str, Any], scan: Dict[str, Any], stop_mask: int, refs_missing: int
) -> Tuple[str, str]:
    base_wave = _SUITE_TO_BASE_WAVE.get(rec["suite"], "W4e_other_unmapped_suites")
    if stop_mask & 2048:
        wave = "W4a_container_queries"
    elif stop_mask & (4 | 8 | 16 | 256):
        wave = "W4c_visual_fx_motion"
    elif stop_mask & (32 | 128 | 512):
        wave = "W4d_paged_multicol_anchor_houdini"
    elif stop_mask & (64 | 1024):
        wave = "W4b_typography_vmode_ruby"
    elif stop_mask & (1 | 2):
        wave = "W2_c9_flex_grid"
    else:
        wave = base_wave

    tt = rec["test_type"]
    if rec["is_wptserve"] or scan["has_wptserve_tpl"]:
        return wave, "X1_wptserve_dynamic"
    if scan["uses_testdriver_js"]:
        return wave, "X2_testdriver_webdriver"
    if tt == "print-reftest":
        return wave, "X3_print_reftest"
    if tt == "manual":
        return wave, "X4_manual_interactive"
    if not rec["in_zip"] or refs_missing > 0 or scan["missing_local_refs_count"] > 0:
        return wave, "X5_broken_asset_or_ref"
    if tt == "testharness":
        if scan["js_api_bucket"] == "css_static_api_pure":
            return wave, "TH1_pure_css_api"
        if scan["js_api_bucket"] == "css_api_with_dom_mutation":
            return wave, "TH2_dom_mutation_css_api"
        return wave, "J2_testharness_js_heavy"
    if scan["has_script"]:
        return wave, "J1_reftest_or_visual_with_js"
    return wave, "V1_static_reftest_or_visual"


def _compute_profile_metrics(
    name: str,
    rows: List[Dict[str, Any]],
    timing: Dict[str, Any],
) -> Dict[str, Any]:
    props_all: Set[str] = set()
    props_c67: Set[str] = set()
    at_rules: Set[str] = set()
    funcs: Set[str] = set()
    help_specs: Set[str] = set()
    suites: Set[str] = set()
    css2_cnt = 0
    th_cnt = 0
    static_vis_cnt = 0
    in_c12_cnt = 0
    new_vis_delta_cnt = 0
    for r in rows:
        suites.add(r["suite"])
        if r["suite"] == "css/CSS2":
            css2_cnt += 1
        if r["in_canon_12"] == 1:
            in_c12_cnt += 1
        if r["test_type"] == "testharness":
            th_cnt += 1
        elif r["layer_bucket"] == "V1_static_reftest_or_visual":
            static_vis_cnt += 1
            if r["in_canon_12"] == 0:
                new_vis_delta_cnt += 1
        props_all.update(r["props"])
        for p in r["props"]:
            if p in _CORE_67_PROPS:
                props_c67.add(p)
        at_rules.update(r["at_rules"])
        funcs.update(r["funcs"])
        help_specs.update(r["help_specs"])

    n = len(rows)
    non_th_cnt = n - th_cnt
    rate = timing["est_min_per_1k_reftest_8w"]
    return {
        "profile": name,
        "tests_count": n,
        "static_visual_count": static_vis_cnt,
        "testharness_count": th_cnt,
        "already_in_canon12_count": in_c12_cnt,
        "new_visual_to_capture_count": new_vis_delta_cnt,
        "est_reftest_min_8w": round((non_th_cnt / 1000.0) * rate, 2),
        "est_delta_capture_min_8w": round((new_vis_delta_cnt / 1000.0) * rate, 2),
        "th_time_status": "no_th" if th_cnt == 0 else f"plus_{th_cnt}_th_unmeasured",
        "suites_count": len(suites),
        "css2_share_pct": round(100.0 * css2_cnt / max(1, n), 1),
        "core67_props_covered": len(props_c67),
        "all843_props_covered": len(props_all),
        "atrules_covered": len(at_rules),
        "funcs_covered": len(funcs),
        "help_specs_covered": len(help_specs),
    }


def _extract_test_atoms(r: Dict[str, Any]) -> Tuple[str, ...]:
    atoms: List[str] = []
    for p in r["props"]:
        atoms.append(f"p:{p}")
    for ar in r["at_rules"]:
        atoms.append(f"a:{ar}")
    for fn in r["funcs"]:
        atoms.append(f"f:{fn}")
    for sp in r["help_specs"]:
        atoms.append(f"s:{sp}")
    if not atoms:
        atoms.append(f"u:{r['suite']}")
    return tuple(sorted(set(atoms)))


def _run_cap_cover_pass(
    target_cap: int,
    atoms_by_idx: List[Tuple[str, ...]],
    tie_keys: List[Tuple[int, int, int, int, str]],
    atom_to_tests: Dict[str, List[int]],
    chosen: List[bool],
    atom_counts: Counter,
    selected_indices: List[int],
) -> None:
    n = len(atoms_by_idx)
    gains = [
        0 if chosen[i] else sum(1 for a in atoms_by_idx[i] if atom_counts[a] < target_cap)
        for i in range(n)
    ]
    active = [i for i in range(n) if not chosen[i] and gains[i] > 0]
    while active:
        best_i = min(
            active,
            key=lambda i: (-gains[i], len(atoms_by_idx[i]) - gains[i], tie_keys[i]),
        )
        if gains[best_i] <= 0:
            break
        chosen[best_i] = True
        selected_indices.append(best_i)
        for a in atoms_by_idx[best_i]:
            prev_c = atom_counts[a]
            atom_counts[a] = prev_c + 1
            if prev_c == target_cap - 1:
                for j in atom_to_tests[a]:
                    gains[j] -= 1
        active = [i for i in active if not chosen[i] and gains[i] > 0]


def _build_true_set_cover(
    pool: List[Dict[str, Any]], cap_per_atom: int
) -> List[Dict[str, Any]]:
    """Двухфазный жадный Set Cover без удвоения th/vis: (1) точный минимум cap=1, (2) долив до cap_per_atom."""
    if not pool:
        return []
    n = len(pool)
    atoms_by_idx = [_extract_test_atoms(r) for r in pool]
    tie_keys = [
        (
            0 if pool[i]["layer_bucket"] == "V1_static_reftest_or_visual" else 1,
            0 if pool[i]["in_canon_12"] == 1 else 1,
            len(atoms_by_idx[i]),
            pool[i]["byte_size"],
            pool[i]["case_id"],
        )
        for i in range(n)
    ]
    atom_to_tests: Dict[str, List[int]] = defaultdict(list)
    for i, ats in enumerate(atoms_by_idx):
        for a in ats:
            atom_to_tests[a].append(i)

    chosen = [False] * n
    selected_indices: List[int] = []
    atom_counts: Counter = Counter()
    _run_cap_cover_pass(1, atoms_by_idx, tie_keys, atom_to_tests, chosen, atom_counts, selected_indices)
    if cap_per_atom > 1:
        _run_cap_cover_pass(
            cap_per_atom, atoms_by_idx, tie_keys, atom_to_tests, chosen, atom_counts, selected_indices
        )
    return [pool[i] for i in selected_indices]


def _audit_canon12_relocations(
    canon_rows: List[Dict[str, Any]], w1_clean_rows: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    w1_props = {p for r in w1_clean_rows for p in r["props"]}
    w1_atrules = {a for r in w1_clean_rows for a in r["at_rules"]}
    c12_prop_cnt: Counter = Counter()
    c12_prop_waves: Dict[str, Counter] = defaultdict(Counter)
    c12_ar_cnt: Counter = Counter()
    c12_ar_waves: Dict[str, Counter] = defaultdict(Counter)

    for r in canon_rows:
        tag = f"{r['engine_wave']}:{r['layer_bucket']}"
        for p in r["props"]:
            c12_prop_cnt[p] += 1
            c12_prop_waves[p][tag] += 1
        for a in r["at_rules"]:
            c12_ar_cnt[a] += 1
            c12_ar_waves[a][tag] += 1

    issues: List[Dict[str, Any]] = []
    for p, cnt in sorted(c12_prop_cnt.items()):
        if p not in w1_props:
            dom = c12_prop_waves[p].most_common(1)[0][0]
            issues.append({
                "token_kind": "property",
                "token": p,
                "in_core67": 1 if p in _CORE_67_PROPS else 0,
                "canon12_tests": cnt,
                "relocated_to_wave_bucket": dom,
            })
    for a, cnt in sorted(c12_ar_cnt.items()):
        if a not in w1_atrules:
            dom = c12_ar_waves[a].most_common(1)[0][0]
            issues.append({
                "token_kind": "at_rule",
                "token": a,
                "in_core67": 0,
                "canon12_tests": cnt,
                "relocated_to_wave_bucket": dom,
            })
    issues.sort(key=lambda x: (-x["in_core67"], -x["canon12_tests"], x["token_kind"], x["token"]))
    return issues


def _summarize_property_gaps(gaps: List[Dict[str, Any]]) -> Dict[str, Any]:
    counts = sorted(r["w1_clean_tests"] for r in gaps)
    n = len(counts)
    med = 0.0 if n == 0 else (
        float(counts[n // 2]) if n % 2 == 1 else round((counts[n // 2 - 1] + counts[n // 2]) / 2.0, 1)
    )
    return {
        "gaps_total": n,
        "ge_50_clean_tests": sum(1 for c in counts if c >= 50),
        "from_10_to_49_clean_tests": sum(1 for c in counts if 10 <= c <= 49),
        "from_3_to_9_clean_tests": sum(1 for c in counts if 3 <= c <= 9),
        "median_clean_tests": med,
        "csswg_owned_gaps": sum(1 for r in gaps if r["is_non_csswg"] == 0),
        "non_csswg_or_compat_gaps": sum(1 for r in gaps if r["is_non_csswg"] == 1),
    }

def _build_wave_and_suite_tables(
    rows: List[Dict[str, Any]], timing: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    total_n = max(1, len(rows))
    rate = timing["est_min_per_1k_reftest_8w"]

    wave_map: Dict[str, Counter] = defaultdict(Counter)
    layer_totals: Counter = Counter()
    layer_canon: Counter = Counter()
    suite_map: Dict[str, Counter] = defaultdict(Counter)

    for r in rows:
        w = r["engine_wave"]
        lb = r["layer_bucket"]
        c12 = r["in_canon_12"]
        layer_totals[lb] += 1
        if c12:
            layer_canon[lb] += 1

        wc = wave_map[w]
        wc["total"] += 1
        if c12:
            wc["c12"] += 1
        if lb == "V1_static_reftest_or_visual":
            wc["v1"] += 1
            if not c12:
                wc["v1_new"] += 1
        elif lb in ("TH1_pure_css_api", "TH2_dom_mutation_css_api"):
            wc["th_css"] += 1
        elif lb.startswith("X"):
            wc["excl"] += 1
        else:
            wc["js_other"] += 1

        sc = suite_map[r["suite"]]
        sc["total"] += 1
        if lb == "V1_static_reftest_or_visual" and w in ("W1a_c1_c6_c8_active", "W1b_c7_pos_tables_pseudo"):
            sc["w1_vis"] += 1
        elif lb in ("TH1_pure_css_api", "TH2_dom_mutation_css_api") and w in ("W1a_c1_c6_c8_active", "W1b_c7_pos_tables_pseudo"):
            sc["w1_th"] += 1
        elif w == "W2_c9_flex_grid" and not lb.startswith("X"):
            sc["w2_fg"] += 1
        elif lb.startswith("X"):
            sc["x"] += 1
        else:
            sc["other"] += 1

    funnel_by_wave = [
        {
            "engine_wave": w,
            "total_count": c["total"],
            "share_pct": round(100.0 * c["total"] / total_n, 2),
            "static_visual_count": c["v1"],
            "new_visual_outside_canon12": c["v1_new"],
            "pure_or_dom_th_count": c["th_css"],
            "js_heavy_or_script_vis_count": c["js_other"],
            "excluded_x_count": c["excl"],
            "in_canon12_count": c["c12"],
            "est_delta_visual_min_8w": round((c["v1_new"] / 1000.0) * rate, 2),
        }
        for w, c in sorted(wave_map.items(), key=lambda x: x[0])
    ]
    funnel_by_layer = [
        {
            "layer_bucket": lb,
            "total_count": cnt,
            "share_pct": round(100.0 * cnt / total_n, 2),
            "in_canon12_count": layer_canon.get(lb, 0),
            "outside_canon12_count": cnt - layer_canon.get(lb, 0),
        }
        for lb, cnt in sorted(layer_totals.items(), key=lambda x: (-x[1], x[0]))
    ]
    suite_breakdown = [
        {
            "suite": s,
            "base_wave": _SUITE_TO_BASE_WAVE.get(s, "W4e_other_unmapped_suites"),
            "in_canon12": 1 if s in _CANON_12_SUITES else 0,
            "total_tests": c["total"],
            "w1_static_visual": c["w1_vis"],
            "w1_th_css": c["w1_th"],
            "w2_flex_grid": c["w2_fg"],
            "w3_w4_or_js_other": c["other"],
            "excluded_x": c["x"],
        }
        for s, c in sorted(suite_map.items(), key=lambda x: (-(x[1]["w1_vis"] + x[1]["w1_th"]), -x[1]["total"], x[0]))
    ]
    return funnel_by_wave, funnel_by_layer, suite_breakdown

def _build_coverage_gap_tables(
    rows: List[Dict[str, Any]],
    known_props: Set[str],
    prop_owner: Dict[str, str],
    local_specs: Set[str],
    w1_waves: Tuple[str, ...],
    clean_buckets: Tuple[str, ...],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    prop_canon: Counter = Counter()
    prop_w1_vis: Counter = Counter()
    prop_w1_clean: Counter = Counter()
    prop_all: Counter = Counter()
    prop_out_suites: Dict[str, Counter] = defaultdict(Counter)
    ar_c12, ar_w1, ar_all = Counter(), Counter(), Counter()
    fn_c12, fn_w1, fn_all = Counter(), Counter(), Counter()
    hs_all, hs_c12, hs_w1 = Counter(), Counter(), Counter()

    for r in rows:
        c12 = r["in_canon_12"]
        in_w1 = r["engine_wave"] in w1_waves
        is_vis = in_w1 and r["layer_bucket"] == "V1_static_reftest_or_visual"
        is_cln = in_w1 and r["layer_bucket"] in clean_buckets
        for p in r["props"]:
            prop_all[p] += 1
            if c12:
                prop_canon[p] += 1
            if is_vis:
                prop_w1_vis[p] += 1
            if is_cln:
                prop_w1_clean[p] += 1
                if not c12:
                    prop_out_suites[p][r["suite"]] += 1
        for a in r["at_rules"]:
            ar_all[a] += 1
            if c12:
                ar_c12[a] += 1
            if is_cln:
                ar_w1[a] += 1
        for fn in r["funcs"]:
            fn_all[fn] += 1
            if c12:
                fn_c12[fn] += 1
            if is_cln:
                fn_w1[fn] += 1
        for sp in r["help_specs"]:
            hs_all[sp] += 1
            if c12:
                hs_c12[sp] += 1
            if is_cln:
                hs_w1[sp] += 1

    non_csswg_owners = frozenset({"compat", "SVG2", "svg-strokes", "filter-effects-1", ""})
    property_gaps: List[Dict[str, Any]] = []
    for p in sorted(known_props):
        c12_n = prop_canon.get(p, 0)
        w1c_n = prop_w1_clean.get(p, 0)
        if w1c_n >= 3 and c12_n < 5:
            own = prop_owner.get(p, "")
            top_s = prop_out_suites[p].most_common(1)[0][0] if prop_out_suites[p] else ""
            property_gaps.append({
                "property": p,
                "in_core67": 1 if p in _CORE_67_PROPS else 0,
                "owner_spec": own,
                "is_non_csswg": 1 if own in non_csswg_owners else 0,
                "spec_in_41": 1 if own in local_specs else 0,
                "canon12_tests": c12_n,
                "w1_visual_tests": prop_w1_vis.get(p, 0),
                "w1_clean_tests": w1c_n,
                "full_all_tests": prop_all.get(p, 0),
                "top_outside_suite": top_s,
            })
    property_gaps.sort(
        key=lambda r: (-r["in_core67"], r["is_non_csswg"], r["canon12_tests"], -r["w1_clean_tests"], r["property"])
    )
    property_gaps_summary = _summarize_property_gaps(property_gaps)

    atrule_func_rows = [
        {"kind": "at_rule", "token": tok, "canon12_tests": ar_c12.get(tok, 0), "w1_clean_tests": ar_w1.get(tok, 0), "full_all_tests": cnt}
        for tok, cnt in ar_all.most_common(30)
    ] + [
        {"kind": "function", "token": tok, "canon12_tests": fn_c12.get(tok, 0), "w1_clean_tests": fn_w1.get(tok, 0), "full_all_tests": cnt}
        for tok, cnt in fn_all.most_common(30)
    ]
    help_spec_coverage = [
        {"spec_shortname": sp, "spec_in_41": 1 if sp in local_specs else 0, "canon12_tests": hs_c12.get(sp, 0), "w1_clean_tests": hs_w1.get(sp, 0), "full_all_tests": cnt}
        for sp, cnt in hs_all.most_common(80)
    ]
    return property_gaps, property_gaps_summary, atrule_func_rows, help_spec_coverage


class XrayWptCssAutomaton(BaseAutomaton):
    NAME = "xray_wpt_css"
    DESCRIPTION = (
        "Полный признаковый рентген WPT css/ (~40k тестов) из wpt-full.zip + MANIFEST: "
        "воронка, экономика Chrome, дыры/шум 12 апостолов и компактный Set Cover"
    )
    VERSION = "1.1.0"

    def setup_args(self) -> None:
        self.parser.add_argument("--latest", default=_DEFAULT_LATEST_PTR, help="Путь к wpt_snapshots/latest.json")
        self.parser.add_argument("--curated-db", default=_DEFAULT_CURATED_DB, help="Путь к webref_curated.db")
        self.parser.add_argument("--prop-tables", default=_DEFAULT_PROP_TABLES, help="Путь к css_property_tables.json")
        self.parser.add_argument("--oracle-db", default=_DEFAULT_ORACLE_DB, help="Путь к chrome_oracle.sqlite")

    def validate_inputs(self) -> None:
        self.latest_file = self.fail_fast_file(self.args.latest, "wpt_snapshots/latest.json")
        self.curated_db = self.fail_fast_file(self.args.curated_db, "webref_curated.db")
        self.prop_tables_file = self.fail_fast_file(self.args.prop_tables, "css_property_tables.json")
        self.latest_doc = read_json(self.latest_file)
        arc_rel = str(self.latest_doc.get("archive_file") or "")
        man_rel = str(self.latest_doc.get("wpt_manifest_gz") or "")
        self.archive_zip = self.fail_fast_file(os.path.join(_ROOT_DIR, arc_rel), "wpt-full.zip")
        self.manifest_gz = self.fail_fast_file(os.path.join(_ROOT_DIR, man_rel), "MANIFEST-*.json.gz")
        self.oracle_db = self.args.oracle_db if os.path.isfile(self.args.oracle_db) else ""
        self.xray_db_path = self.register_custom_artifact("xray_sqlite", ".sqlite")

    def _scan_all_tests(
        self,
        cases: List[Dict[str, Any]],
        known_props: Set[str],
        url_to_sn: Dict[str, str],
        local_specs: Set[str],
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        file_cache: Dict[str, Dict[str, Any]] = {}

        with zipfile.ZipFile(self.archive_zip, "r") as zf:
            prefix = _detect_zip_root_prefix(zf)
            plen = len(prefix)
            zip_files_set: Set[str] = set()
            zip_name_map: Dict[str, str] = {}
            for info in zf.infolist():
                if info.is_dir():
                    continue
                raw_name = info.filename.replace("\\", "/")
                rel = raw_name[plen:] if (plen and raw_name.startswith(prefix)) else raw_name
                rel = rel.lstrip("/")
                zip_files_set.add(rel)
                zip_name_map[rel] = info.filename

            if not any(p.startswith("css/") for p in zip_files_set):
                raise RuntimeError(
                    f"В архиве {self.archive_zip} не найдены файлы под css/ (root_prefix={prefix!r}, total={len(zip_files_set)})"
                )
            self.logger.to_both(
                f"  [*] Zip индекс: {len(zip_files_set)} файлов (root_prefix={prefix!r})"
            )

            total = len(cases)
            t0 = time.time()
            for idx, rec in enumerate(cases, 1):
                if idx % 10000 == 0:
                    self.logger.to_both(f"  [*] Просканировано {idx}/{total} тестов ({time.time() - t0:.1f}s)...")
                rel = rec["rel_file"]
                in_zip = 1 if rel in zip_files_set else 0
                is_wpts = 1 if _is_wptserve_file(rel) else 0
                rec["in_zip"] = in_zip
                rec["is_wptserve"] = is_wpts
                refs_missing = sum(1 for rf in rec["refs"] if rf not in zip_files_set)

                scan = file_cache.get(rel)
                if scan is None:
                    if in_zip:
                        raw_bytes = zf.read(zip_name_map[rel])
                        scan = scan_wpt_html_bytes(rel, raw_bytes, known_props, zip_files_set)
                    else:
                        scan = scan_wpt_html_bytes(rel, b"", known_props, zip_files_set)
                    file_cache[rel] = scan

                help_specs = sorted({
                    sn for u in scan["help_urls"]
                    for sn in (_map_help_url_to_spec(u, url_to_sn),)
                    if sn
                })
                if not help_specs:
                    help_state = "none"
                elif all(s in local_specs for s in help_specs):
                    help_state = "all_in_41"
                elif any(s in local_specs for s in help_specs):
                    help_state = "partial_in_41"
                else:
                    help_state = "outside_41"

                stop_mask = _compute_stop_mask(scan["flags"])
                wave, layer = _classify_wave_and_exec(rec, scan, stop_mask, refs_missing)
                in_canon = 1 if (rec["suite"] in _CANON_12_SUITES and rec["test_type"] in _CANON_12_TYPES and not is_wpts) else 0
                core67_only = 1 if (scan["props"] and all(p in _CORE_67_PROPS for p in scan["props"])) else 0

                results.append({
                    "case_id": rec["case_id"],
                    "rel_file": rel,
                    "suite": rec["suite"],
                    "subdir": rec["subdir"],
                    "test_type": rec["test_type"],
                    "in_canon_12": in_canon,
                    "is_wptserve": 1 if (is_wpts or scan["has_wptserve_tpl"]) else 0,
                    "in_zip": in_zip,
                    "refs_count": len(rec["refs"]),
                    "refs_missing": refs_missing,
                    "byte_size": scan["byte_size"],
                    "has_doctype": scan["has_doctype"],
                    "has_fuzzy": scan["has_fuzzy"],
                    "has_script": scan["has_script"],
                    "uses_testharness_js": scan["uses_testharness_js"],
                    "uses_testdriver_js": scan["uses_testdriver_js"],
                    "js_api_bucket": scan["js_api_bucket"],
                    "has_iframe": scan["has_iframe"],
                    "has_svg": scan["has_svg"],
                    "has_canvas": scan["has_canvas"],
                    "has_img": scan["has_img"],
                    "has_external_css": scan["has_external_css"],
                    "missing_local_refs": scan["missing_local_refs_count"],
                    "uses_ahem": scan["flags"]["uses_ahem"],
                    "has_font_face": scan["flags"]["has_font_face"],
                    "has_custom_prop": scan["flags"]["has_custom_prop"],
                    "stop_features_mask": stop_mask,
                    "engine_wave": wave,
                    "layer_bucket": layer,
                    "props_count": len(scan["props"]),
                    "core67_only": core67_only,
                    "help_specs": help_specs,
                    "help_in_41_state": help_state,
                    "props": scan["props"],
                    "at_rules": scan["at_rules"],
                    "funcs": scan["funcs"],
                })
        return results

    def _write_xray_sqlite(self, rows: List[Dict[str, Any]]) -> None:
        if os.path.exists(self.xray_db_path):
            os.remove(self.xray_db_path)
        conn = sqlite3.connect(self.xray_db_path)
        try:
            conn.execute("PRAGMA journal_mode = MEMORY")
            conn.execute("PRAGMA synchronous = OFF")
            conn.executescript(_XRAY_SCHEMA_SQL)
            conn.executemany(
                "INSERT INTO tests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        r["case_id"], r["rel_file"], r["suite"], r["subdir"], r["test_type"],
                        r["in_canon_12"], r["is_wptserve"], r["in_zip"], r["refs_count"], r["refs_missing"],
                        r["byte_size"], r["has_doctype"], r["has_fuzzy"], r["has_script"],
                        r["uses_testharness_js"], r["uses_testdriver_js"], r["js_api_bucket"],
                        r["has_iframe"], r["has_svg"], r["has_canvas"], r["has_img"],
                        r["has_external_css"], r["missing_local_refs"], r["uses_ahem"], r["has_font_face"],
                        r["has_custom_prop"], r["stop_features_mask"], r["engine_wave"], r["layer_bucket"],
                        r["props_count"], r["core67_only"],
                        json.dumps(r["help_specs"], ensure_ascii=False),
                        r["help_in_41_state"],
                        json.dumps(r["props"], ensure_ascii=False),
                        json.dumps(r["at_rules"], ensure_ascii=False),
                        json.dumps(r["funcs"], ensure_ascii=False),
                    )
                    for r in rows
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def _build_markdown(self, res: Dict[str, Any]) -> None:
        md = self.create_markdown_report("Доказательный рентген WPT css/ по волнам движка и честной модели Chrome (laba_10 v1.1)")
        tm = res["oracle_cost_model"]
        md.h2("1. Честная модель стоимости Chrome Oracle (с учётом не-ok статусов и *-ref.html)")
        md.kv({
            "Всего строк в snapshots (тесты + ref)": tm["rows_measured"],
            "Строк тест-кейсов (split != ref)": tm["test_rows_measured"],
            "Строк эталонов *-ref.html (split = ref)": tm["ref_rows_measured"],
            "Строк со статусом != ok (таймауты/404/ошибки)": tm["non_ok_rows_measured"],
            "Рендеров Chrome на 1 тест-кейс (с учётом общих ref)": tm["ref_renders_per_test"],
            "Среднее время 1 рендера (только ok, мс)": tm["avg_ms_ok_only"],
            "Среднее время 1 рендера (ВСЕ статусы, мс)": tm["avg_ms_all_statuses"],
            "Модель времени на 1 000 reftest-кейсов (8 воркеров, мин)": tm["est_min_per_1k_reftest_8w"],
            "Строк testharness в chrome_oracle.sqlite": f"{tm['testharness_rows_measured']} ({tm['testharness_cost_status']})",
            "Всего тестов в css/": res["total_css_tests"],
            "Тестов в «12 папках»": res["canon12_tests_count"],
        })

        md.h2("2. Разложение всего css/ (41 163) по явно заданным волнам движка (W1a..W4e)")
        md.table(
            res["funnel_by_wave"],
            [
                ("engine_wave", "Волна движка", "l", None),
                ("total_count", "Всего", "r", None),
                ("share_pct", "%", "r", ".1f"),
                ("static_visual_count", "V1 static", "r", None),
                ("in_canon12_count", "Уже в 12", "r", None),
                ("new_visual_outside_canon12", "+Новых V1", "r", None),
                ("est_delta_visual_min_8w", "Досъём мин", "r", ".2f"),
                ("pure_or_dom_th_count", "TH1/TH2 CSS", "r", None),
                ("js_heavy_or_script_vis_count", "JS heavy", "r", None),
                ("excluded_x_count", "Отсев X1-X5", "r", None),
            ],
        )

        md.h2("3. Сравнение профилей отбора (Reftest-готовые сегодня vs Смешанные с testharness)")
        md.table(
            res["profiles_comparison"],
            [
                ("profile", "Профиль отбора", "l", None),
                ("tests_count", "Всего", "r", None),
                ("static_visual_count", "V1 vis", "r", None),
                ("testharness_count", "TH", "r", None),
                ("new_visual_to_capture_count", "+Досъём V1", "r", None),
                ("est_reftest_min_8w", "Vis мин", "r", ".2f"),
                ("est_delta_capture_min_8w", "Дельта мин", "r", ".2f"),
                ("css2_share_pct", "CSS2 %", "r", ".1f"),
                ("core67_props_covered", "Core67", "r", None),
                ("all843_props_covered", "All843", "r", None),
                ("atrules_covered", "@-rules", "r", None),
                ("help_specs_covered", "Specs", "r", None),
            ],
        )

        md.h2("4. Аудит миграции с «12 папок»: какие токены из 12 папок уходят из чистого W1 и куда (ISSUE-05)")
        md.table(
            res["canon12_relocated_issues"],
            [
                ("token_kind", "Тип", "l", None),
                ("token", "Токен", "l", None),
                ("in_core67", "Core67?", "r", None),
                ("canon12_tests", "Тестов в 12", "r", None),
                ("relocated_to_wave_bucket", "Куда переехал (волна:бакет)", "l", None),
            ],
        )

        gs = res["property_gaps_summary"]
        md.h2("5. Распределение дыр «12 папок» по свойствам чистого ядра W1 (ISSUE-07)")
        md.kv({
            "Всего свойств с <5 тестами в 12 папках и >=3 в чистом W1": gs["gaps_total"],
            "С >= 50 чистыми тестами W1": gs["ge_50_clean_tests"],
            "С 10..49 чистыми тестами W1": gs["from_10_to_49_clean_tests"],
            "С 3..9 чистыми тестами W1": gs["from_3_to_9_clean_tests"],
            "Медиана чистых тестов W1": gs["median_clean_tests"],
            "Свойств стандартов CSSWG": gs["csswg_owned_gaps"],
            "Свойств compat / SVG2 / без CSSWG-спеки": gs["non_csswg_or_compat_gaps"],
        })
        md.table(
            res["property_gaps"][:50],
            [
                ("property", "Свойство", "l", None),
                ("in_core67", "Core67?", "r", None),
                ("owner_spec", "Спека", "l", None),
                ("is_non_csswg", "Не-CSSWG?", "r", None),
                ("canon12_tests", "В 12 папках", "r", None),
                ("w1_visual_tests", "W1 V1 static", "r", None),
                ("w1_clean_tests", "W1 V1+TH", "r", None),
                ("top_outside_suite", "Где лежат (вне 12)", "l", None),
            ],
        )

        md.h2("6. Покрытие сьютов css/ (топ-40 по числу чистых тестов W1)")
        md.table(
            res["suite_breakdown"][:40],
            [
                ("suite", "Сьют", "l", None),
                ("base_wave", "Базовая волна", "l", None),
                ("in_canon12", "В 12?", "r", None),
                ("total_tests", "Всего", "r", None),
                ("w1_static_visual", "W1 V1", "r", None),
                ("w1_th_css", "W1 TH", "r", None),
                ("w2_flex_grid", "W2 FG", "r", None),
                ("w3_w4_or_js_other", "W3/W4/JS", "r", None),
                ("excluded_x", "X1-X5", "r", None),
            ],
        )
        md.save()

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        self.logger.to_both("[*] Загрузка словаря свойств, webref_curated.db и MANIFEST...")
        prop_doc = read_json(self.prop_tables_file)
        known_props = {str(k).lower() for k in (prop_doc.get("properties") or {}).keys()}
        url_to_sn, local_specs, prop_owner = _load_spec_url_index(self.curated_db)
        timing = _read_oracle_timing(self.oracle_db)

        cases = _walk_manifest_css(self.manifest_gz)
        self.logger.to_both(f"[*] В MANIFEST найдено {len(cases)} тестов в css/ — начинаем рентген из wpt-full.zip...")
        rows = self._scan_all_tests(cases, known_props, url_to_sn, local_specs)
        self._write_xray_sqlite(rows)

        total_n = len(rows)
        w1_waves = ("W1a_c1_c6_c8_active", "W1b_c7_pos_tables_pseudo")
        clean_buckets = ("V1_static_reftest_or_visual", "TH1_pure_css_api", "TH2_dom_mutation_css_api")

        canon_rows = [r for r in rows if r["in_canon_12"] == 1]
        canon_clean_w1_vis = [
            r for r in canon_rows if r["engine_wave"] in w1_waves and r["layer_bucket"] == "V1_static_reftest_or_visual"
        ]
        w1a_vis = [
            r for r in rows if r["engine_wave"] == "W1a_c1_c6_c8_active" and r["layer_bucket"] == "V1_static_reftest_or_visual"
        ]
        w1_vis = [
            r for r in rows if r["engine_wave"] in w1_waves and r["layer_bucket"] == "V1_static_reftest_or_visual"
        ]
        w1_vis_plus_th1 = [
            r for r in rows if r["engine_wave"] in w1_waves and r["layer_bucket"] in ("V1_static_reftest_or_visual", "TH1_pure_css_api")
        ]
        w1_all_clean = [
            r for r in rows if r["engine_wave"] in w1_waves and r["layer_bucket"] in clean_buckets
        ]
        w2_fg_vis = [
            r for r in rows if r["engine_wave"] == "W2_c9_flex_grid" and r["layer_bucket"] == "V1_static_reftest_or_visual"
        ]

        funnel_by_wave, funnel_by_layer, suite_breakdown = _build_wave_and_suite_tables(rows, timing)

        smoke_vis_cap1 = _build_true_set_cover(w1_vis, cap_per_atom=1)
        smoke_vis_cap3 = _build_true_set_cover(w1_vis, cap_per_atom=3)
        smoke_w1_th_cap3 = _build_true_set_cover(w1_vis_plus_th1, cap_per_atom=3)

        profiles_comparison = [
            _compute_profile_metrics("P0_full_css_all", rows, timing),
            _compute_profile_metrics("P1_canon_12_folders", canon_rows, timing),
            _compute_profile_metrics("P1_clean_w1_visual_inside_12", canon_clean_w1_vis, timing),
            _compute_profile_metrics("P2a_wave1a_c1_c6_c8_visual_only", w1a_vis, timing),
            _compute_profile_metrics("P2b_wave1_full_c1_c8_visual_only", w1_vis, timing),
            _compute_profile_metrics("P2c_wave1_full_visual_plus_pure_th", w1_vis_plus_th1, timing),
            _compute_profile_metrics("P3a_smoke_w1_visual_cap1_min", smoke_vis_cap1, timing),
            _compute_profile_metrics("P3b_smoke_w1_visual_cap3_daily", smoke_vis_cap3, timing),
            _compute_profile_metrics("P4_smoke_w1_visual_plus_th_cap3", smoke_w1_th_cap3, timing),
            _compute_profile_metrics("P5_wave2_flex_grid_visual_only", w2_fg_vis, timing),
        ]

        canon12_relocated_issues = _audit_canon12_relocations(canon_rows, w1_all_clean)
        property_gaps, property_gaps_summary, atrule_func_rows, help_spec_coverage = _build_coverage_gap_tables(
            rows, known_props, prop_owner, local_specs, w1_waves, clean_buckets
        )

        result: Dict[str, Any] = {
            "status": "ok",
            "elapsed_seconds": round(time.time() - t0, 2),
            "xray_sqlite_file": os.path.relpath(self.xray_db_path, _ROOT_DIR).replace("\\", "/"),
            "total_css_tests": total_n,
            "canon12_tests_count": len(canon_rows),
            "oracle_cost_model": timing,
            "funnel_by_wave": funnel_by_wave,
            "funnel_by_wave_count": len(funnel_by_wave),
            "funnel_by_layer": funnel_by_layer,
            "funnel_by_layer_count": len(funnel_by_layer),
            "profiles_comparison": profiles_comparison,
            "profiles_comparison_count": len(profiles_comparison),
            "canon12_relocated_issues": canon12_relocated_issues,
            "canon12_relocated_issues_count": len(canon12_relocated_issues),
            "property_gaps_summary": property_gaps_summary,
            "property_gaps": property_gaps,
            "property_gaps_count": len(property_gaps),
            "atrule_and_func_coverage": atrule_func_rows,
            "atrule_and_func_coverage_count": len(atrule_func_rows),
            "suite_breakdown": suite_breakdown,
            "suite_breakdown_count": len(suite_breakdown),
            "help_spec_coverage": help_spec_coverage,
            "help_spec_coverage_count": len(help_spec_coverage),
        }

        self._build_markdown(result)
        p1 = profiles_comparison[1]
        p2b = profiles_comparison[4]
        p3a = profiles_comparison[6]
        p3b = profiles_comparison[7]
        self.logger.to_both(
            f"[+] Рентген завершён за {result['elapsed_seconds']}s: {total_n} тестов css/ -> {result['xray_sqlite_file']}"
        )
        self.logger.to_both(
            f"[+] P1 (12 папок): {p1['tests_count']} тестов (чистых W1 V1 внутри них: {profiles_comparison[2]['tests_count']}), "
            f"Vis={p1['est_reftest_min_8w']} мин, All843={p1['all843_props_covered']}, CSS2={p1['css2_share_pct']}%"
        )
        self.logger.to_both(
            f"[+] P2b (Строгий W1 C1-C8 V1 без TH): {p2b['tests_count']} тестов "
            f"(досъём дельты +{p2b['new_visual_to_capture_count']} за ~{p2b['est_delta_capture_min_8w']} мин), All843={p2b['all843_props_covered']}"
        )
        self.logger.to_both(
            f"[+] Smoke W1 V1 (0 testharness): cap=1 -> {p3a['tests_count']} тестов (~{p3a['est_reftest_min_8w']} мин, дельта ~{p3a['est_delta_capture_min_8w']} мин) | "
            f"cap=3 -> {p3b['tests_count']} тестов (~{p3b['est_reftest_min_8w']} мин, дельта ~{p3b['est_delta_capture_min_8w']} мин)"
        )
        return result


if __name__ == "__main__":
    XrayWptCssAutomaton().run()
