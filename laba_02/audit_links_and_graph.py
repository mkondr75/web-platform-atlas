#!/usr/bin/env python3
"""Read-only аудит 6-го слоя (slot_links vs webref_curated.spec_links),
мульти-спековый call-graph алгоритмов по всем локальным спекам db_v2/store
и прогноз «Download Next Specs» по оборванным рёбрам графа (0 regex).
"""

import collections
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.parse
from typing import Any, Dict, List, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton

_INDEX_TAILS = ("/index.html", "/overview.html", "/index.htm", "/overview.htm")


def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(path: str) -> sqlite3.Connection:
    uri = "file:" + path.replace("\\", "/") + "?mode=ro"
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
    """Разбивает URL на (norm_base, lower_frag)."""
    s = (raw_url or "").strip()
    if not s:
        return "", ""
    idx = s.find("#")
    if idx == -1:
        return _norm_url_base(s), ""
    return _norm_url_base(s[:idx]), s[idx + 1 :].strip().lower()


def _load_glossary(glossary_db: str) -> Dict[int, Dict[str, Any]]:
    """Загружает glossary_en.db в словарь term_id -> метаданные."""
    conn = _open_ro_sqlite(glossary_db)
    try:
        out: Dict[int, Dict[str, Any]] = {}
        rows = conn.execute(
            """
            SELECT term_id, canonical_key, canonical_term, has_dfn, defining_spec,
                   dfn_type, dfn_for
            FROM glossary_en
            """
        )
        for r in rows:
            ck = str(r["canonical_key"] or "")
            base, frag = _split_url_pair(ck)
            out[int(r["term_id"])] = {
                "canonical_key": ck,
                "norm_base": base,
                "frag": frag,
                "canonical_term": str(r["canonical_term"] or ""),
                "has_dfn": int(r["has_dfn"] or 0),
                "defining_spec": str(r["defining_spec"] or ""),
                "dfn_type": str(r["dfn_type"] or ""),
                "dfn_for": str(r["dfn_for"] or ""),
            }
        return out
    finally:
        conn.close()


def _load_webref_index(curated_db: str) -> Dict[str, Any]:
    """Загружает метаданные спек, URL-маппер, алгоритмы и backrefs из webref_curated.db."""
    conn = _open_ro_sqlite(curated_db)
    try:
        specs_meta: Dict[str, Dict[str, Any]] = {}
        mapped_local: List[Tuple[str, str]] = []
        base_to_sn: Dict[str, str] = {}
        local_shortnames: Set[str] = set()

        for r in conn.execute(
            "SELECT shortname, spec_id, title, url, nightly_url, series_shortname, standing FROM specs ORDER BY shortname"
        ):
            sn = str(r["shortname"])
            sid = str(r["spec_id"] or "")
            u_main = str(r["url"] or "")
            u_night = str(r["nightly_url"] or "")
            specs_meta[sn] = {
                "shortname": sn,
                "spec_id": sid,
                "title": str(r["title"] or ""),
                "url": u_main,
                "nightly_url": u_night,
                "series_shortname": str(r["series_shortname"] or ""),
                "standing": str(r["standing"] or ""),
            }
            if sid:
                mapped_local.append((sn, sid))
                local_shortnames.add(sn)
            for raw_u in (u_night, u_main):
                nb = _norm_url_base(raw_u)
                if nb:
                    base_to_sn.setdefault(nb, sn)

        # Дополняем URL-маппер из spec_links.target_url -> target_shortname
        for r in conn.execute(
            "SELECT DISTINCT target_url, target_shortname FROM spec_links WHERE target_shortname != ''"
        ):
            nb = _norm_url_base(str(r["target_url"] or ""))
            tsn = str(r["target_shortname"] or "")
            if nb and tsn:
                base_to_sn.setdefault(nb, tsn)

        # Индекс фрагментов алгоритмов WebRef: shortname -> set(lower_frag)
        wr_algo_frags: Dict[str, Set[str]] = collections.defaultdict(set)
        wr_algo_counts: Dict[str, int] = collections.Counter()
        for r in conn.execute("SELECT shortname, href FROM algorithms"):
            sn = str(r["shortname"])
            wr_algo_counts[sn] += 1
            _, frag = _split_url_pair(str(r["href"] or ""))
            if frag:
                wr_algo_frags[sn].add(frag)

        wr_dfn_counts: Dict[str, int] = {
            str(r["shortname"]): int(r["cnt"])
            for r in conn.execute("SELECT shortname, COUNT(*) AS cnt FROM dfns GROUP BY shortname")
        }

        # Backrefs из наших локальных спек на внешние спеки
        backrefs_from_local: Dict[str, int] = collections.Counter()
        for r in conn.execute("SELECT target_shortname, source_shortname FROM backrefs"):
            src = str(r["source_shortname"] or "")
            tgt = str(r["target_shortname"] or "")
            if src in local_shortnames and tgt not in local_shortnames:
                backrefs_from_local[tgt] += 1

        return {
            "specs_meta": specs_meta,
            "mapped_local": sorted(mapped_local, key=lambda kv: kv[1]),
            "local_shortnames": local_shortnames,
            "base_to_sn": base_to_sn,
            "wr_algo_frags": wr_algo_frags,
            "wr_algo_counts": wr_algo_counts,
            "wr_dfn_counts": wr_dfn_counts,
            "backrefs_from_local": backrefs_from_local,
        }
    finally:
        conn.close()


def _load_oracle_spec_links(
    curated_conn: sqlite3.Connection,
    shortname: str,
) -> Tuple[Set[Tuple[str, str]], Set[Tuple[str, str]]]:
    """Возвращает (autolink_pairs, rawlink_pairs) как множества (norm_base, frag) для одной спеки."""
    autolinks: Set[Tuple[str, str]] = set()
    rawlinks: Set[Tuple[str, str]] = set()
    rows = curated_conn.execute(
        "SELECT link_kind, target_url, anchors_json FROM spec_links WHERE shortname = ?",
        (shortname,),
    )
    for r in rows:
        lkind = str(r["link_kind"] or "")
        base = _norm_url_base(str(r["target_url"] or ""))
        if not base:
            continue
        anchors_raw = json.loads(str(r["anchors_json"] or "[]"))
        bucket = autolinks if lkind == "autolink" else rawlinks
        if isinstance(anchors_raw, list) and anchors_raw:
            for a in anchors_raw:
                frag = str(a or "").strip().lower()
                if frag:
                    bucket.add((base, frag))
        else:
            bucket.add((base, ""))
    return autolinks, rawlinks


def _load_local_spec_data(spec_db: str) -> Dict[str, Any]:
    """Читает chapters, anchors, units, slots, slot_anchors и slot_links из локальной spec_core DB."""
    conn = _open_ro_sqlite(spec_db)
    try:
        chapters = {
            str(r["chapter"]): {
                "title": str(r["title"] or ""),
                "section_number": str(r["section_number"] or ""),
            }
            for r in conn.execute("SELECT chapter, title, section_number FROM chapters")
        }
        anchors = {
            int(r["anchor_id"]): str(r["anchor_url"] or "")
            for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors")
        }
        units_all = {
            str(r["unit_id"]): dict(r)
            for r in conn.execute(
                """
                SELECT unit_id, parent_unit_id, depth, chapter, entity_type, raw_class,
                       anchor_id, slot_ord_start, slot_ord_end, slots_count
                FROM units
                """
            )
        }
        slot_by_ord: Dict[int, Dict[str, Any]] = {}
        slots_by_uid: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        for r in conn.execute("SELECT slot_id, slot_ord, chapter, role, unit_id, orig FROM slots ORDER BY slot_ord"):
            rec = {
                "slot_id": str(r["slot_id"]),
                "slot_ord": int(r["slot_ord"]),
                "chapter": str(r["chapter"]),
                "role": str(r["role"] or ""),
                "unit_id": str(r["unit_id"] or ""),
                "orig": str(r["orig"] or ""),
            }
            slot_by_ord[rec["slot_ord"]] = rec
            if rec["unit_id"]:
                slots_by_uid[rec["unit_id"]].append(rec)

        unit_anchor_frags: Dict[str, List[str]] = collections.defaultdict(list)
        for r in conn.execute("SELECT anchor_id, unit_id FROM slot_anchors WHERE unit_id != ''"):
            uid = str(r["unit_id"])
            _, frag = _split_url_pair(anchors.get(int(r["anchor_id"]), ""))
            if frag:
                unit_anchor_frags[uid].append(frag)

        dfn_links_by_slot: Dict[str, List[int]] = collections.defaultdict(list)
        ref_links_by_slot: Dict[str, List[int]] = collections.defaultdict(list)
        all_ref_tids: List[int] = []
        for r in conn.execute("SELECT slot_id, is_dfn, term_id FROM slot_links WHERE term_id != 0"):
            sid = str(r["slot_id"])
            tid = int(r["term_id"])
            if int(r["is_dfn"] or 0) == 1:
                dfn_links_by_slot[sid].append(tid)
            else:
                ref_links_by_slot[sid].append(tid)
                all_ref_tids.append(tid)

        return {
            "chapters": chapters,
            "anchors": anchors,
            "units_all": units_all,
            "slot_by_ord": slot_by_ord,
            "slots_by_uid": slots_by_uid,
            "unit_anchor_frags": unit_anchor_frags,
            "dfn_links_by_slot": dfn_links_by_slot,
            "ref_links_by_slot": ref_links_by_slot,
            "all_ref_tids": all_ref_tids,
        }
    finally:
        conn.close()


def _find_root_algorithms(units_all: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Возвращает корневые algorithm-юниты (без предка algorithm) и число вложенных."""
    roots: Dict[str, Dict[str, Any]] = {}
    nested = 0
    for uid, u in units_all.items():
        if u["entity_type"] != "algorithm":
            continue
        p = str(u.get("parent_unit_id") or "")
        is_nested = False
        while p:
            pu = units_all.get(p)
            if not pu:
                break
            if pu["entity_type"] == "algorithm":
                is_nested = True
                break
            p = str(pu.get("parent_unit_id") or "")
        if is_nested:
            nested += 1
        else:
            roots[uid] = u
    return roots, nested


def _bind_spec_algorithms(
    spec_id: str,
    root_algos: Dict[str, Dict[str, Any]],
    spec_data: Dict[str, Any],
    spec_frag_to_tid: Dict[str, int],
    glossary: Dict[int, Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[int, str], Dict[str, int]]:
    """Привязывает корневые алгоритмы одной спеки к term_id.
    Порядок: unit_anchor -> inside_algo -> intro_prev_1 -> intro_prev_2 -> unbound.
    """
    anchors = spec_data["anchors"]
    slot_by_ord = spec_data["slot_by_ord"]
    dfn_by_slot = spec_data["dfn_links_by_slot"]
    unit_anchor_frags = spec_data["unit_anchor_frags"]
    chapters = spec_data["chapters"]

    algo_meta: Dict[str, Dict[str, Any]] = {}
    term_to_node: Dict[int, str] = {}
    bind_counts: Dict[str, int] = collections.Counter()

    for uid, u in sorted(root_algos.items(), key=lambda kv: int(kv[1]["slot_ord_start"])):
        node_id = f"{spec_id}::{uid}"
        s_start = int(u["slot_ord_start"])
        s_end = int(u["slot_ord_end"])
        ch = str(u["chapter"])
        bound_tids: List[int] = []
        bind_mode = "unbound"

        # 1) Прямой якорь на самом algorithm-юните (units.anchor_id или slot_anchors)
        cand_frags: List[str] = []
        a_url = anchors.get(int(u.get("anchor_id") or 0), "")
        _, main_frag = _split_url_pair(a_url)
        if main_frag:
            cand_frags.append(main_frag)
        for uf in unit_anchor_frags.get(uid, ()):
            if uf not in cand_frags:
                cand_frags.append(uf)
        for fr in cand_frags:
            tid = spec_frag_to_tid.get(fr)
            if tid:
                bound_tids.append(tid)
        if bound_tids:
            bind_mode = "unit_anchor"

        # 2) <dfn> внутри первых 2 слотов юнита
        if not bound_tids:
            for ord_i in range(s_start, min(s_end + 1, s_start + 2)):
                sl = slot_by_ord.get(ord_i)
                if sl and dfn_by_slot.get(sl["slot_id"]):
                    bound_tids.extend(dfn_by_slot[sl["slot_id"]])
            if bound_tids:
                bind_mode = "inside_algo"

        # 3) <dfn> в предшествующем слоте (slot_ord_start - 1)
        if not bound_tids:
            prev1 = slot_by_ord.get(s_start - 1)
            if prev1 and prev1["chapter"] == ch and dfn_by_slot.get(prev1["slot_id"]):
                bound_tids.extend(dfn_by_slot[prev1["slot_id"]])
                bind_mode = "intro_prev_1"

        # 4) <dfn> в слоте (slot_ord_start - 2)
        if not bound_tids:
            prev2 = slot_by_ord.get(s_start - 2)
            if prev2 and prev2["chapter"] == ch and dfn_by_slot.get(prev2["slot_id"]):
                bound_tids.extend(dfn_by_slot[prev2["slot_id"]])
                bind_mode = "intro_prev_2"

        unique_tids = list(dict.fromkeys(bound_tids))
        for tid in unique_tids:
            term_to_node.setdefault(tid, node_id)

        primary_name = ""
        primary_frag = ""
        if unique_tids:
            g0 = glossary.get(unique_tids[0]) or {}
            primary_name = g0.get("canonical_term") or ""
            primary_frag = g0.get("frag") or ""
        if not primary_frag and cand_frags:
            primary_frag = cand_frags[0]
        if not primary_name:
            prev1 = slot_by_ord.get(s_start - 1)
            raw_prev = (prev1["orig"] if prev1 else "").strip()
            primary_name = " ".join(raw_prev.split())[:80] or f"[{uid}]"

        bind_counts[bind_mode] += 1
        ch_info = chapters.get(ch) or {}
        algo_meta[node_id] = {
            "node_id": node_id,
            "spec_id": spec_id,
            "unit_id": uid,
            "chapter": ch,
            "section": ch_info.get("section_number") or "",
            "bind_mode": bind_mode,
            "name": primary_name,
            "primary_frag": primary_frag,
            "slot_ord_start": s_start,
            "slot_ord_end": s_end,
            "slots_count": max(1, s_end - s_start + 1),
        }

    return algo_meta, term_to_node, dict(bind_counts)


def _compute_scc_cycles(nodes: List[str], adj: Dict[str, Set[str]]) -> List[List[str]]:
    """Итеративный алгоритм Тарьяна для поиска нетривиальных циклов (SCC размером >= 2)."""
    index_counter = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()
    cycles: List[List[str]] = []

    for start in nodes:
        if start in indices:
            continue
        call_stack: List[Tuple[str, List[str], int]] = [(start, sorted(adj.get(start, set())), 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, nbrs, idx = call_stack[-1]
            if idx < len(nbrs):
                call_stack[-1] = (v, nbrs, idx + 1)
                w = nbrs[idx]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, sorted(adj.get(w, set())), 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: List[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) >= 2:
                        cycles.append(comp)

    cycles.sort(key=lambda c: (-len(c), c[0]))
    return cycles


def _audit_spec_links_row(
    curated_conn: sqlite3.Connection,
    shortname: str,
    spec_id: str,
    spec_self_bases: Set[str],
    all_ref_tids: List[int],
    glossary: Dict[int, Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Сверяет исходящие внешние ссылки одной спеки с webref_curated.spec_links."""
    oracle_auto_raw, oracle_raw_raw = _load_oracle_spec_links(curated_conn, shortname)
    oracle_auto = {p for p in oracle_auto_raw if p[0] not in spec_self_bases}
    oracle_raw = {p for p in oracle_raw_raw if p[0] not in spec_self_bases}
    oracle_all = oracle_auto | oracle_raw

    ours_ext_pairs: Set[Tuple[str, str]] = set()
    ours_self_pairs: Set[Tuple[str, str]] = set()
    for tid in all_ref_tids:
        g = glossary.get(tid)
        if not g or not g["norm_base"]:
            continue
        pair = (g["norm_base"], g["frag"])
        if g["norm_base"] in spec_self_bases:
            ours_self_pairs.add(pair)
        else:
            ours_ext_pairs.add(pair)

    matched_auto = len(oracle_auto & ours_ext_pairs)
    matched_all = len(oracle_all & ours_ext_pairs)
    fn_auto_set = oracle_auto - ours_ext_pairs
    fp_ext_set = ours_ext_pairs - oracle_all

    fn_samples = [
        {"spec_id": spec_id, "shortname": shortname, "target_base": b, "frag": f}
        for b, f in sorted(fn_auto_set)[:10]
    ]
    row = {
        "spec_id": spec_id,
        "shortname": shortname,
        "oracle_autolinks": len(oracle_auto),
        "oracle_rawlinks": len(oracle_raw),
        "oracle_all_ext": len(oracle_all),
        "ours_ext_unique": len(ours_ext_pairs),
        "ours_self_unique": len(ours_self_pairs),
        "matched_autolinks": matched_auto,
        "matched_all_ext": matched_all,
        "fn_autolinks": len(fn_auto_set),
        "fp_ext_links": len(fp_ext_set),
        "autolink_recall_pct": round((matched_auto * 100.0 / len(oracle_auto)), 2) if oracle_auto else 100.0,
    }
    return row, fn_samples


def _match_dangling_to_shortname(
    norm_base: str,
    base_to_sn: Dict[str, str],
) -> str:
    """Точный и префиксный (по сегменту /) матчинг norm_base -> webref shortname без regex."""
    if not norm_base:
        return ""
    hit = base_to_sn.get(norm_base)
    if hit:
        return hit
    # Отсекаем хвостовые сегменты пути (например, multipage HTML или подстраницы CSS/W3C)
    cur = norm_base
    while True:
        slash = cur.rfind("/")
        if slash <= len("https://"):
            break
        cur = cur[:slash]
        hit = base_to_sn.get(cur)
        if hit:
            return hit
    return ""


class AuditLinksAndGraphAutomaton(BaseAutomaton):
    NAME = "audit_links_and_graph"
    DESCRIPTION = (
        "Read-only аудит 6-го слоя (slot_links vs webref_curated.spec_links), "
        "мульти-спековый call-graph алгоритмов и прогноз Download Next Specs."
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

    def validate_inputs(self) -> None:
        self.curated_db = self.fail_fast_file(self.args.curated_db, "webref_curated.db")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.glossary_db = self.fail_fast_file(
            os.path.join(self.store_dir, "glossary_en.db"), "glossary_en.db"
        )
        self.specs_dir = self.fail_fast_dir(os.path.join(self.store_dir, "specs"), "db_v2/store/specs")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        self.logger.to_both(
            f"[*] Аудит линков + мульти-спековый call-graph: {_rel_posix(self.store_dir)} vs {_rel_posix(self.curated_db)}"
        )

        glossary = _load_glossary(self.glossary_db)
        wr = _load_webref_index(self.curated_db)
        base_to_sn: Dict[str, str] = wr["base_to_sn"]
        local_shortnames: Set[str] = wr["local_shortnames"]
        specs_meta: Dict[str, Dict[str, Any]] = wr["specs_meta"]

        # Индекс defining_spec -> {frag -> term_id} для быстрой привязки алгоритмов
        frag_by_spec: Dict[str, Dict[str, int]] = collections.defaultdict(dict)
        for tid, g in glossary.items():
            if g["has_dfn"] == 1 and g["defining_spec"] and g["frag"]:
                frag_by_spec[g["defining_spec"]].setdefault(g["frag"], tid)

        # Проход 1: загружаем все 20 спек, сверяем spec_links и привязываем корневые алгоритмы
        all_algo_meta: Dict[str, Dict[str, Any]] = {}
        global_term_to_node: Dict[int, str] = {}
        spec_data_cache: Dict[str, Dict[str, Any]] = {}
        links_matrix: List[Dict[str, Any]] = []
        fn_autolink_samples: List[Dict[str, Any]] = []
        algo_spec_summary: List[Dict[str, Any]] = []
        total_nested_algos = 0

        # Агрегаторы для общих висячих ссылок (из всех слотов всех 20 спек)
        dangling_total_usages: Dict[str, int] = collections.Counter()
        dangling_total_terms: Dict[str, Set[int]] = collections.defaultdict(set)
        dangling_citers: Dict[str, Set[str]] = collections.defaultdict(set)
        unmatched_dangling_bases: Dict[str, int] = collections.Counter()

        curated_conn = _open_ro_sqlite(self.curated_db)
        try:
            for shortname, spec_id in wr["mapped_local"]:
                spec_db = os.path.join(self.specs_dir, f"{spec_id}.db")
                if not os.path.isfile(spec_db):
                    continue
                sdata = _load_local_spec_data(spec_db)
                spec_data_cache[spec_id] = sdata

                # Базы URL самой спеки (для отделения self-links от external links)
                sm = specs_meta.get(shortname) or {}
                self_bases = {b for b in (_norm_url_base(sm.get("url", "")), _norm_url_base(sm.get("nightly_url", ""))) if b}

                row, fn_s = _audit_spec_links_row(
                    curated_conn, shortname, spec_id, self_bases, sdata["all_ref_tids"], glossary
                )
                links_matrix.append(row)
                fn_autolink_samples.extend(fn_s)

                # Общие висячие ссылки из всех слотов этой спеки
                for tid in sdata["all_ref_tids"]:
                    g = glossary.get(tid)
                    if not g or g["has_dfn"] == 1:
                        continue
                    nb = g["norm_base"]
                    if nb in self_bases:
                        continue
                    tsn = _match_dangling_to_shortname(nb, base_to_sn)
                    if tsn and tsn not in local_shortnames:
                        dangling_total_usages[tsn] += 1
                        dangling_total_terms[tsn].add(tid)
                        dangling_citers[tsn].add(spec_id)
                    elif not tsn and nb:
                        unmatched_dangling_bases[nb] += 1

                # Привязка корневых алгоритмов
                roots, nested_cnt = _find_root_algorithms(sdata["units_all"])
                total_nested_algos += nested_cnt
                ameta, t2n, bcounts = _bind_spec_algorithms(
                    spec_id, roots, sdata, frag_by_spec.get(spec_id, {}), glossary
                )
                all_algo_meta.update(ameta)
                for tid, nid in t2n.items():
                    global_term_to_node.setdefault(tid, nid)

                bound_n = len(ameta) - int(bcounts.get("unbound", 0))
                our_frags = {m["primary_frag"] for m in ameta.values() if m["primary_frag"]}
                wr_frags = wr["wr_algo_frags"].get(shortname, set())
                algo_spec_summary.append({
                    "spec_id": spec_id,
                    "shortname": shortname,
                    "oracle_algos": wr["wr_algo_counts"].get(shortname, 0),
                    "ours_root_algos": len(ameta),
                    "nested_algos": nested_cnt,
                    "bound_algos": bound_n,
                    "unbound_algos": int(bcounts.get("unbound", 0)),
                    "bound_pct": round((bound_n * 100.0 / len(ameta)), 2) if ameta else 100.0,
                    "bind_unit_anchor": int(bcounts.get("unit_anchor", 0)),
                    "bind_inside": int(bcounts.get("inside_algo", 0)),
                    "bind_prev1": int(bcounts.get("intro_prev_1", 0)),
                    "bind_prev2": int(bcounts.get("intro_prev_2", 0)),
                    "wr_frags_matched": len(our_frags & wr_frags),
                })
        finally:
            curated_conn.close()

        # Проход 2: строим единый мульти-спековый call-graph и собираем algo_dangling фронтир
        adj: Dict[str, Set[str]] = collections.defaultdict(set)
        in_adj: Dict[str, Set[str]] = collections.defaultdict(set)
        link_classes: Dict[str, int] = collections.Counter()
        cross_spec_algo_matrix: Dict[Tuple[str, str], int] = collections.Counter()
        self_recursive_nodes: Set[str] = set()
        total_algo_slots = 0

        algo_dangling_usages: Dict[str, int] = collections.Counter()
        algo_dangling_terms: Dict[str, Set[int]] = collections.defaultdict(set)
        algo_dangling_oracle_algo_hits: Dict[str, Set[str]] = collections.defaultdict(set)
        algo_dangling_citers: Dict[str, Set[str]] = collections.defaultdict(set)

        for nid, meta in all_algo_meta.items():
            sid = meta["spec_id"]
            sdata = spec_data_cache[sid]
            slot_by_ord = sdata["slot_by_ord"]
            ref_by_slot = sdata["ref_links_by_slot"]

            for ord_i in range(meta["slot_ord_start"], meta["slot_ord_end"] + 1):
                sl = slot_by_ord.get(ord_i)
                if not sl:
                    continue
                total_algo_slots += 1
                for tid in ref_by_slot.get(sl["slot_id"], ()):
                    target_nid = global_term_to_node.get(tid)
                    if target_nid is not None:
                        if target_nid == nid:
                            link_classes["self_recursion"] += 1
                            self_recursive_nodes.add(nid)
                        else:
                            target_sid = all_algo_meta[target_nid]["spec_id"]
                            if target_sid == sid:
                                link_classes["internal_algo_call"] += 1
                            else:
                                link_classes["cross_spec_algo_call"] += 1
                                cross_spec_algo_matrix[(sid, target_sid)] += 1
                            adj[nid].add(target_nid)
                            in_adj[target_nid].add(nid)
                        continue

                    g = glossary.get(tid)
                    if not g or g["has_dfn"] == 0:
                        link_classes["dangling_external"] += 1
                        if g and g["norm_base"]:
                            tsn = _match_dangling_to_shortname(g["norm_base"], base_to_sn)
                            if tsn and tsn not in local_shortnames:
                                algo_dangling_usages[tsn] += 1
                                algo_dangling_terms[tsn].add(tid)
                                algo_dangling_citers[tsn].add(sid)
                                if g["frag"] and g["frag"] in wr["wr_algo_frags"].get(tsn, set()):
                                    algo_dangling_oracle_algo_hits[tsn].add(g["frag"])
                    elif g["defining_spec"] == sid:
                        link_classes["local_non_algo_dfn"] += 1
                    else:
                        link_classes["cross_spec_non_algo_dfn"] += 1

        # Топология графа
        all_nids = list(all_algo_meta.keys())
        scc_cycles = _compute_scc_cycles(all_nids, adj)
        unique_edges_internal = sum(
            1 for u, nbrs in adj.items() for v in nbrs if all_algo_meta[u]["spec_id"] == all_algo_meta[v]["spec_id"]
        )
        unique_edges_cross = sum(
            1 for u, nbrs in adj.items() for v in nbrs if all_algo_meta[u]["spec_id"] != all_algo_meta[v]["spec_id"]
        )

        top_called = sorted(
            [
                {
                    "node_id": nid,
                    "spec_id": all_algo_meta[nid]["spec_id"],
                    "name": all_algo_meta[nid]["name"],
                    "section": all_algo_meta[nid]["section"],
                    "in_degree": len(in_adj.get(nid, set())),
                    "cross_spec_in": sum(
                        1 for src in in_adj.get(nid, set()) if all_algo_meta[src]["spec_id"] != all_algo_meta[nid]["spec_id"]
                    ),
                    "out_degree": len(adj.get(nid, set())),
                    "bind_mode": all_algo_meta[nid]["bind_mode"],
                }
                for nid in all_nids
                if in_adj.get(nid)
            ],
            key=lambda r: (-r["in_degree"], -r["cross_spec_in"], r["node_id"]),
        )[:40]

        cross_spec_edges_summary = [
            {"source_spec": k[0], "target_spec": k[1], "calls_count": cnt}
            for k, cnt in sorted(cross_spec_algo_matrix.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        # Прогноз Download Next Specs (фронтир графа)
        candidate_sns = set(dangling_total_usages.keys()) | set(algo_dangling_usages.keys())
        next_specs_frontier: List[Dict[str, Any]] = []
        for tsn in candidate_sns:
            sm = specs_meta.get(tsn) or {}
            citers_all = sorted(dangling_citers.get(tsn, set()) | algo_dangling_citers.get(tsn, set()))
            next_specs_frontier.append({
                "shortname": tsn,
                "title": sm.get("title", ""),
                "standing": sm.get("standing", ""),
                "algo_dangling_usages": int(algo_dangling_usages.get(tsn, 0)),
                "algo_dangling_terms": len(algo_dangling_terms.get(tsn, set())),
                "algo_hits_oracle_algos": len(algo_dangling_oracle_algo_hits.get(tsn, set())),
                "total_dangling_usages": int(dangling_total_usages.get(tsn, 0)),
                "total_dangling_terms": len(dangling_total_terms.get(tsn, set())),
                "webref_backrefs_from_local": int(wr["backrefs_from_local"].get(tsn, 0)),
                "citing_local_specs_count": len(citers_all),
                "citing_local_specs": ", ".join(citers_all),
                "oracle_algos": int(wr["wr_algo_counts"].get(tsn, 0)),
                "oracle_dfns": int(wr["wr_dfn_counts"].get(tsn, 0)),
            })
        next_specs_frontier.sort(
            key=lambda r: (-r["algo_dangling_usages"], -r["algo_hits_oracle_algos"], -r["total_dangling_usages"], r["shortname"])
        )

        unmatched_bases_list = [
            {"norm_base": b, "usages": cnt}
            for b, cnt in sorted(unmatched_dangling_bases.items(), key=lambda kv: (-kv[1], kv[0]))[:50]
        ]

        # Итоги по 6-му слою (spec_links)
        sum_ora_auto = sum(r["oracle_autolinks"] for r in links_matrix)
        sum_ora_raw = sum(r["oracle_rawlinks"] for r in links_matrix)
        sum_ora_all = sum(r["oracle_all_ext"] for r in links_matrix)
        sum_ours_ext = sum(r["ours_ext_unique"] for r in links_matrix)
        sum_matched_auto = sum(r["matched_autolinks"] for r in links_matrix)
        sum_matched_all = sum(r["matched_all_ext"] for r in links_matrix)
        sum_fn_auto = sum(r["fn_autolinks"] for r in links_matrix)
        sum_fp_ext = sum(r["fp_ext_links"] for r in links_matrix)
        total_bound = sum(r["bound_algos"] for r in algo_spec_summary)
        total_unbound = sum(r["unbound_algos"] for r in algo_spec_summary)
        total_outgoing = sum(link_classes.values())

        elapsed = round(time.time() - t0, 2)
        generated_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Markdown-отчёт
        md = self.create_markdown_report(
            f"Аудит линков (6-й слой), мульти-спековый call-graph ({len(links_matrix)} спек) и фронтир Download Next Specs"
        )
        md.kv([
            ("Дата", f"`{generated_at}` ({elapsed}s)"),
            ("Корпус", f"`{_rel_posix(self.store_dir)}` ({len(links_matrix)} спек)"),
            ("Оракул", f"`{_rel_posix(self.curated_db)}`"),
            ("Внешние autolinks (Oracle / Matched / FN)", f"{sum_ora_auto} / {sum_matched_auto} / {sum_fn_auto} ({round(sum_matched_auto * 100.0 / sum_ora_auto, 2) if sum_ora_auto else 100.0}%)"),
            ("Корневые алгоритмы (Total / Bound / Unbound)", f"{len(all_algo_meta)} / {total_bound} / {total_unbound} ({round(total_bound * 100.0 / len(all_algo_meta), 2) if all_algo_meta else 100.0}%)"),
            ("Уникальные рёбра call-graph (Internal / Cross-spec)", f"{unique_edges_internal} / {unique_edges_cross} (всего {unique_edges_internal + unique_edges_cross})"),
            ("SCC-циклы / Саморекурсии", f"{len(scc_cycles)} / {len(self_recursive_nodes)}"),
            ("Кандидаты Download Next Specs", str(len(next_specs_frontier))),
        ])

        md.h2("1. 6-й слой: сверка внешних ссылок (`slot_links` vs `webref_curated.spec_links`)")
        md.table(
            links_matrix,
            [
                ("spec_id", "Spec", "left", None),
                ("oracle_autolinks", "Ora Auto", "right", None),
                ("oracle_rawlinks", "Ora Raw", "right", None),
                ("ours_ext_unique", "Ours Ext", "right", None),
                ("matched_autolinks", "Match Auto", "right", None),
                ("fn_autolinks", "FN Auto", "right", None),
                ("fp_ext_links", "FP Ext", "right", None),
                ("autolink_recall_pct", "Auto Recall %", "right", None),
            ],
        )

        md.h2("2. Алгоритмы и привязка к `<dfn>` по 20 спекам (после фикса 5 слоёв)")
        md.table(
            algo_spec_summary,
            [
                ("spec_id", "Spec", "left", None),
                ("oracle_algos", "Oracle", "right", None),
                ("ours_root_algos", "Ours Root", "right", None),
                ("bound_algos", "Bound", "right", None),
                ("unbound_algos", "Unbound", "right", None),
                ("bound_pct", "Bound %", "right", None),
                ("bind_unit_anchor", "Anchor", "right", None),
                ("bind_inside", "Inside", "right", None),
                ("bind_prev1", "Prev1", "right", None),
                ("wr_frags_matched", "WR Match", "right", None),
            ],
        )

        md.h2("3. Классификация исходящих ссылок из алгоритмов (единый граф 20 спек)")
        link_classes_rows = [
            {"link_class": k, "count": v, "pct": round(v * 100.0 / total_outgoing, 2) if total_outgoing else 0.0}
            for k, v in sorted(link_classes.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        md.table(
            link_classes_rows,
            [
                ("link_class", "Класс ссылки", "left", None),
                ("count", "Вызовов", "right", None),
                ("pct", "Доля %", "right", None),
            ],
        )

        md.h2("4. Топ-30 фронтира Download Next Specs (по оборванным вызовам из алгоритмов)")
        md.table(
            next_specs_frontier[:30],
            [
                ("shortname", "Target Spec", "left", None),
                ("algo_dangling_usages", "Algo Calls", "right", None),
                ("algo_hits_oracle_algos", "Hits Ora Algos", "right", None),
                ("total_dangling_usages", "All Dangling", "right", None),
                ("webref_backrefs_from_local", "WR Backrefs", "right", None),
                ("citing_local_specs_count", "Citers", "right", None),
                ("oracle_algos", "Spec Algos", "right", None),
                ("oracle_dfns", "Spec Dfns", "right", None),
            ],
        )

        md.h2("5. Кросс-спековые рёбра алгоритмов внутри наших 20 спек (Топ-25 пар)")
        md.table(
            cross_spec_edges_summary[:25],
            [
                ("source_spec", "Source Spec", "left", None),
                ("target_spec", "Target Spec", "left", None),
                ("calls_count", "Algo Calls", "right", None),
            ],
        )

        md.h2("6. Топ-25 самых вызываемых алгоритмов (хабы единого графа)")
        md.table(
            top_called[:25],
            [
                ("spec_id", "Spec", "left", None),
                ("name", "Algorithm", "left", None),
                ("in_degree", "In-Deg", "right", None),
                ("cross_spec_in", "Cross-In", "right", None),
                ("out_degree", "Out-Deg", "right", None),
            ],
        )

        md_path = md.save()
        self.logger.to_both(
            f"[+] Готово за {elapsed}s: autolink recall={round(sum_matched_auto * 100.0 / sum_ora_auto, 2) if sum_ora_auto else 100.0}% "
            f"({sum_matched_auto}/{sum_ora_auto}), algos={len(all_algo_meta)} (bound={total_bound}, unbound={total_unbound}), "
            f"edges={unique_edges_internal} internal + {unique_edges_cross} cross-spec, frontier={len(next_specs_frontier)} specs"
        )
        self.logger.to_both(f"[+] Отчёт: {_rel_posix(md_path)}")

        return {
            "status": "ok",
            "generated_at": generated_at,
            "file": _rel_posix(md_path),
            "source_file": _rel_posix(self.store_dir),
            "specs_checked": len(links_matrix),
            "oracle_autolinks_total": sum_ora_auto,
            "oracle_rawlinks_total": sum_ora_raw,
            "oracle_all_ext_total": sum_ora_all,
            "ours_ext_unique_total": sum_ours_ext,
            "matched_autolinks_total": sum_matched_auto,
            "matched_all_ext_total": sum_matched_all,
            "fn_autolinks_total": sum_fn_auto,
            "fp_ext_links_total": sum_fp_ext,
            "root_algos_total": len(all_algo_meta),
            "nested_algos_total": total_nested_algos,
            "bound_algos_total": total_bound,
            "unbound_algos_total": total_unbound,
            "total_algo_slots": total_algo_slots,
            "total_outgoing_algo_links": total_outgoing,
            "unique_edges_internal": unique_edges_internal,
            "unique_edges_cross_spec": unique_edges_cross,
            "self_recursive_algos_count": len(self_recursive_nodes),
            "scc_cycles_count": len(scc_cycles),
            "link_classes": dict(link_classes),
            "links_matrix_count": len(links_matrix),
            "links_matrix": links_matrix,
            "algo_spec_summary_count": len(algo_spec_summary),
            "algo_spec_summary": algo_spec_summary,
            "cross_spec_edges_summary_count": len(cross_spec_edges_summary),
            "cross_spec_edges_summary": cross_spec_edges_summary,
            "top_called_count": len(top_called),
            "top_called": top_called,
            "next_specs_frontier_count": len(next_specs_frontier),
            "next_specs_frontier": next_specs_frontier,
            "fn_autolink_samples_count": len(fn_autolink_samples),
            "fn_autolink_samples": fn_autolink_samples,
            "unmatched_dangling_bases_count": len(unmatched_bases_list),
            "unmatched_dangling_bases": unmatched_bases_list,
        }


if __name__ == "__main__":
    AuditLinksAndGraphAutomaton().run()
