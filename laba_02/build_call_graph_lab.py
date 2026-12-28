#!/usr/bin/env python3
"""
laba_02/build_call_graph_lab.py — Пилот Call Graph алгоритмов (BaseAutomaton, Read-Only).

Строит направленный граф вызовов алгоритмов поверх существующих таблиц db_v2/store/:
  - specs/<spec_id>.db: units (entity_type='algorithm'), slots, slot_links, slot_anchors, anchors, chapters
  - glossary_en.db: term_id -> defining_spec, canonical_term, dfn_type, dfn_slot_id, canonical_key
  - webref/webref_graph.db: таблица algorithms (Оракул для сверки покрытия)
"""

import collections
import datetime
import os
import re
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton  # noqa: E402

_MARKER_RE = re.compile(r"⟦[^⟧]*⟧")
_WS_RE = re.compile(r"\s+")


def _rel_posix(path: str) -> str:
    return os.path.relpath(os.path.abspath(path), _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    uri = f"file:{os.path.abspath(db_path).replace(os.sep, '/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _clean_preview(text: str, max_len: int = 120) -> str:
    cleaned = _WS_RE.sub(" ", _MARKER_RE.sub("", text or "")).strip()
    return cleaned[:max_len]


def _pct(num: int, den: int) -> float:
    return round((100.0 * num) / den, 2) if den > 0 else 0.0


def _load_glossary_map(glossary_db: str) -> Dict[int, Dict[str, Any]]:
    """Загружает glossary_en.db в словарь term_id -> метаданные термина."""
    conn = _open_ro_sqlite(glossary_db)
    try:
        rows = conn.execute(
            """
            SELECT term_id, canonical_key, canonical_term, has_dfn, defining_spec,
                   dfn_type, dfn_for, dfn_slot_id, dfn_chapter
            FROM glossary_en
            """
        )
        return {
            int(r["term_id"]): {
                "canonical_key": str(r["canonical_key"] or ""),
                "canonical_term": str(r["canonical_term"] or ""),
                "has_dfn": int(r["has_dfn"] or 0),
                "defining_spec": str(r["defining_spec"] or ""),
                "dfn_type": str(r["dfn_type"] or ""),
                "dfn_for": str(r["dfn_for"] or ""),
                "dfn_slot_id": str(r["dfn_slot_id"] or ""),
                "dfn_chapter": str(r["dfn_chapter"] or ""),
            }
            for r in rows
        }
    finally:
        conn.close()


def _load_webref_algos(webref_db: str, spec_id: str) -> Dict[str, Any]:
    """Читает эталонные алгоритмы из webref/webref_graph.db для сверки покрытия."""
    conn = _open_ro_sqlite(webref_db)
    try:
        row = conn.execute("SELECT shortname FROM specs WHERE spec_id = ?", (spec_id,)).fetchone()
        if not row:
            return {"shortname": "", "total": 0, "href_frags": set()}
        sn = str(row["shortname"])
        algos = conn.execute("SELECT name, href, steps_count FROM algorithms WHERE shortname = ?", (sn,)).fetchall()
        frags: Set[str] = set()
        for a in algos:
            href = str(a["href"] or "")
            if "#" in href:
                frags.add(href.split("#", 1)[1].strip().lower())
        return {"shortname": sn, "total": len(algos), "href_frags": frags}
    finally:
        conn.close()


def _load_spec_core(spec_db: str) -> Dict[str, Any]:
    """Загружает units, slots (индекс ord/id/chapter/orig), chapters, anchors и slot_links из spec_core DB."""
    conn = _open_ro_sqlite(spec_db)
    try:
        chapters = {
            str(r["chapter"]): {
                "title": str(r["title"] or ""),
                "section_number": str(r["section_number"] or ""),
                "semantic_id": str(r["semantic_id"] or ""),
            }
            for r in conn.execute("SELECT chapter, title, section_number, semantic_id FROM chapters")
        }
        anchors = {int(r["anchor_id"]): str(r["anchor_url"] or "") for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors")}

        units_all: Dict[str, Dict[str, Any]] = {}
        for r in conn.execute(
            """
            SELECT unit_id, parent_unit_id, depth, chapter, entity_type, raw_class,
                   anchor_id, slot_ord_start, slot_ord_end, slots_count
            FROM units
            """
        ):
            units_all[str(r["unit_id"])] = dict(r)

        slot_by_id: Dict[str, Dict[str, Any]] = {}
        slot_by_ord: Dict[int, Dict[str, Any]] = {}
        for r in conn.execute("SELECT slot_id, slot_ord, chapter, role, unit_id, orig FROM slots"):
            rec = {
                "slot_id": str(r["slot_id"]),
                "slot_ord": int(r["slot_ord"]),
                "chapter": str(r["chapter"]),
                "role": str(r["role"] or ""),
                "unit_id": str(r["unit_id"] or ""),
                "orig": str(r["orig"] or ""),
            }
            slot_by_id[rec["slot_id"]] = rec
            slot_by_ord[rec["slot_ord"]] = rec

        dfn_links_by_slot: Dict[str, List[int]] = collections.defaultdict(list)
        ref_links_by_slot: Dict[str, List[int]] = collections.defaultdict(list)
        for r in conn.execute("SELECT slot_id, is_dfn, term_id FROM slot_links WHERE term_id != 0"):
            sid = str(r["slot_id"])
            tid = int(r["term_id"])
            if int(r["is_dfn"] or 0) == 1:
                dfn_links_by_slot[sid].append(tid)
            else:
                ref_links_by_slot[sid].append(tid)
    finally:
        conn.close()

    return {
        "chapters": chapters,
        "anchors": anchors,
        "units_all": units_all,
        "slot_by_id": slot_by_id,
        "slot_by_ord": slot_by_ord,
        "dfn_links_by_slot": dfn_links_by_slot,
        "ref_links_by_slot": ref_links_by_slot,
    }


def _find_root_algorithms(units_all: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Выделяет корневые algorithm-юниты (схлопывая вложенные под-алгоритмы в корень)."""
    algo_units = {uid: u for uid, u in units_all.items() if u["entity_type"] == "algorithm"}
    root_algos: Dict[str, Dict[str, Any]] = {}
    nested_count = 0

    for uid, u in algo_units.items():
        pid = str(u.get("parent_unit_id") or "")
        if pid and pid in algo_units:
            nested_count += 1
            continue
        root_algos[uid] = u
    return root_algos, nested_count


def _bind_algorithms_to_dfns(
    root_algos: Dict[str, Dict[str, Any]],
    core: Dict[str, Any],
    glossary: Dict[int, Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[int, str], Dict[str, int]]:
    """Привязывает каждый корневой алгоритм к определяющему <dfn> (inside_algo / intro_prev_1 / intro_prev_2 / unit_anchor / unbound)."""
    slot_by_ord = core["slot_by_ord"]
    dfn_links_by_slot = core["dfn_links_by_slot"]
    anchors = core["anchors"]
    chapters = core["chapters"]

    algo_meta: Dict[str, Dict[str, Any]] = {}
    term_to_algo: Dict[int, str] = {}
    bind_counts: Dict[str, int] = collections.Counter()

    # Индекс frag -> term_id для привязки по unit.anchor_id
    frag_to_tid: Dict[str, int] = {}
    for tid, g in glossary.items():
        if g["has_dfn"] == 1 and "#" in g["canonical_key"]:
            frag_to_tid.setdefault(g["canonical_key"].split("#", 1)[1].lower(), tid)

    for uid, u in sorted(root_algos.items(), key=lambda kv: int(kv[1]["slot_ord_start"])):
        s_start = int(u["slot_ord_start"])
        s_end = int(u["slot_ord_end"])
        ch = str(u["chapter"])
        bound_tids: List[int] = []
        bind_mode = "unbound"

        # 1) <dfn> внутри первых 2 слотов самого algorithm-юнита
        for ord_i in range(s_start, min(s_end + 1, s_start + 2)):
            sl = slot_by_ord.get(ord_i)
            if sl and dfn_links_by_slot.get(sl["slot_id"]):
                bound_tids.extend(dfn_links_by_slot[sl["slot_id"]])
        if bound_tids:
            bind_mode = "inside_algo"

        # 2) <dfn> в предшествующем слоте (slot_ord_start - 1) той же главы — классика Wattsi
        if not bound_tids:
            prev1 = slot_by_ord.get(s_start - 1)
            if prev1 and prev1["chapter"] == ch and dfn_links_by_slot.get(prev1["slot_id"]):
                bound_tids.extend(dfn_links_by_slot[prev1["slot_id"]])
                bind_mode = "intro_prev_1"

        # 3) <dfn> в слоте (slot_ord_start - 2) той же главы (если между интро и <ol> вставлена заметка)
        if not bound_tids:
            prev2 = slot_by_ord.get(s_start - 2)
            if prev2 and prev2["chapter"] == ch and dfn_links_by_slot.get(prev2["slot_id"]):
                bound_tids.extend(dfn_links_by_slot[prev2["slot_id"]])
                bind_mode = "intro_prev_2"

        # 4) Прямой anchor_id на самом algorithm-юните
        anchor_url = anchors.get(int(u.get("anchor_id") or 0), "")
        if not bound_tids and anchor_url:
            frag = anchor_url.split("#", 1)[1].lower() if "#" in anchor_url else anchor_url.lstrip("#").lower()
            tid = frag_to_tid.get(frag)
            if tid:
                bound_tids.append(tid)
                bind_mode = "unit_anchor"

        unique_tids = list(dict.fromkeys(bound_tids))
        for tid in unique_tids:
            term_to_algo.setdefault(tid, uid)

        primary_name = ""
        primary_frag = ""
        if unique_tids:
            g0 = glossary.get(unique_tids[0]) or {}
            primary_name = g0.get("canonical_term") or ""
            ck = g0.get("canonical_key") or ""
            primary_frag = ck.split("#", 1)[1].lower() if "#" in ck else ""
        if not primary_name:
            prev1 = slot_by_ord.get(s_start - 1)
            primary_name = _clean_preview(prev1["orig"] if prev1 else "", 90) or f"[{uid}]"

        bind_counts[bind_mode] += 1
        ch_info = chapters.get(ch) or {}
        algo_meta[uid] = {
            "unit_id": uid,
            "chapter": ch,
            "chapter_title": ch_info.get("title") or "",
            "section_number": ch_info.get("section_number") or "",
            "bind_mode": bind_mode,
            "name": primary_name,
            "primary_frag": primary_frag,
            "bound_terms_count": len(unique_tids),
            "slot_ord_start": s_start,
            "slot_ord_end": s_end,
            "slots_count": max(1, s_end - s_start + 1),
        }

    return algo_meta, term_to_algo, dict(bind_counts)


def _compute_scc_cycles(nodes: List[str], adj: Dict[str, Set[str]]) -> List[List[str]]:
    """Итеративный алгоритм Тарьяна для поиска всех сильно связных компонент размера >= 2 (взаимная рекурсия)."""
    index_counter = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    on_stack: Set[str] = set()
    stack: List[str] = []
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
            v, nbrs, ni = call_stack[-1]
            if ni < len(nbrs):
                call_stack[-1] = (v, nbrs, ni + 1)
                w = nbrs[ni]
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
                        cycles.append(sorted(comp))

    cycles.sort(key=lambda c: (-len(c), c[0]))
    return cycles


def _transitive_closure_bfs(start_uid: str, adj: Dict[str, Set[str]]) -> Tuple[Set[str], int]:
    """BFS от start_uid по направленному графу вызовов -> (множество достижимых алгоритмов, макс. глубина)."""
    visited: Set[str] = {start_uid}
    q: collections.deque[Tuple[str, int]] = collections.deque([(start_uid, 0)])
    max_depth = 0
    while q:
        cur, d = q.popleft()
        if d > max_depth:
            max_depth = d
        for nxt in adj.get(cur, set()):
            if nxt not in visited:
                visited.add(nxt)
                q.append((nxt, d + 1))
    visited.discard(start_uid)
    return visited, max_depth


class BuildCallGraphLabAutomaton(BaseAutomaton):
    NAME = "build_call_graph_lab"
    DESCRIPTION = "Пилот Call Graph алгоритмов (Ход 1) поверх db_v2/store/specs/<spec_id>.db + glossary_en.db."
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument("--spec", default="whatwg-html", help="spec_id в db_v2/store/specs/ (по умолчанию whatwg-html)")
        self.parser.add_argument("--store-v2", default=os.path.join("db_v2", "store"), help="Путь к db_v2/store")
        self.parser.add_argument("--webref-db", default=os.path.join("webref", "webref_graph.db"), help="Путь к webref/webref_graph.db")

    def validate_inputs(self) -> None:
        self.spec_id = (self.args.spec or "whatwg-html").strip()
        self.store_v2 = self.fail_fast_dir(self.args.store_v2, "db_v2 store")
        self.spec_db = self.fail_fast_file(os.path.join(self.store_v2, "specs", f"{self.spec_id}.db"), f"Spec Core DB ({self.spec_id})")
        self.glossary_db = self.fail_fast_file(os.path.join(self.store_v2, "glossary_en.db"), "Glossary EN DB")
        self.webref_db = self.fail_fast_file(self.args.webref_db, "WebRef Graph DB")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        self.logger.to_both(f"[*] Загрузка glossary_en.db и {self.spec_id}.db ...")
        glossary = _load_glossary_map(self.glossary_db)
        core = _load_spec_core(self.spec_db)
        wr_oracle = _load_webref_algos(self.webref_db, self.spec_id)

        root_algos, nested_algo_units = _find_root_algorithms(core["units_all"])
        algo_meta, term_to_algo, bind_counts = _bind_algorithms_to_dfns(root_algos, core, glossary)

        # Строим направленные рёбра вызовов из всех слотов каждого корневого алгоритма
        adj: Dict[str, Set[str]] = collections.defaultdict(set)
        in_adj: Dict[str, Set[str]] = collections.defaultdict(set)
        edge_weights: Dict[Tuple[str, str], int] = collections.Counter()
        link_classes: Dict[str, int] = collections.Counter()
        local_non_algo_by_type: Dict[str, int] = collections.Counter()
        cross_spec_targets: Dict[str, int] = collections.Counter()
        cross_spec_terms: Dict[Tuple[str, str], int] = collections.Counter()
        self_recursive_algos: Set[str] = set()

        slot_by_ord = core["slot_by_ord"]
        ref_links_by_slot = core["ref_links_by_slot"]
        total_algo_slots = 0

        for uid, meta in algo_meta.items():
            for ord_i in range(meta["slot_ord_start"], meta["slot_ord_end"] + 1):
                sl = slot_by_ord.get(ord_i)
                if not sl:
                    continue
                total_algo_slots += 1
                for tid in ref_links_by_slot.get(sl["slot_id"], ()):
                    target_uid = term_to_algo.get(tid)
                    if target_uid is not None:
                        if target_uid == uid:
                            link_classes["self_recursion"] += 1
                            self_recursive_algos.add(uid)
                        else:
                            link_classes["internal_algo_call"] += 1
                            adj[uid].add(target_uid)
                            in_adj[target_uid].add(uid)
                            edge_weights[(uid, target_uid)] += 1
                        continue

                    g = glossary.get(tid)
                    if not g or g["has_dfn"] == 0:
                        link_classes["external_unindexed_call"] += 1
                    elif g["defining_spec"] == self.spec_id:
                        link_classes["local_non_algo_dfn"] += 1
                        local_non_algo_by_type[g["dfn_type"] or "dfn"] += 1
                    else:
                        link_classes["cross_spec_local_dfn"] += 1
                        cross_spec_targets[g["defining_spec"]] += 1
                        cross_spec_terms[(g["defining_spec"], g["canonical_term"])] += 1

        # Топология графа
        all_uids = list(algo_meta.keys())
        scc_cycles = _compute_scc_cycles(all_uids, adj)

        top_called = sorted(
            [
                {
                    "unit_id": uid,
                    "name": algo_meta[uid]["name"],
                    "chapter": algo_meta[uid]["chapter"],
                    "section": algo_meta[uid]["section_number"],
                    "in_degree": len(in_adj.get(uid, set())),
                    "out_degree": len(adj.get(uid, set())),
                    "slots": algo_meta[uid]["slots_count"],
                    "bind_mode": algo_meta[uid]["bind_mode"],
                }
                for uid in all_uids
                if len(in_adj.get(uid, set())) > 0
            ],
            key=lambda r: (-r["in_degree"], -r["out_degree"], r["unit_id"]),
        )[:30]

        top_callers = sorted(
            [
                {
                    "unit_id": uid,
                    "name": algo_meta[uid]["name"],
                    "chapter": algo_meta[uid]["chapter"],
                    "section": algo_meta[uid]["section_number"],
                    "out_degree": len(adj.get(uid, set())),
                    "in_degree": len(in_adj.get(uid, set())),
                    "slots": algo_meta[uid]["slots_count"],
                    "bind_mode": algo_meta[uid]["bind_mode"],
                }
                for uid in all_uids
                if len(adj.get(uid, set())) > 0
            ],
            key=lambda r: (-r["out_degree"], -r["slots"], r["unit_id"]),
        )[:30]

        # Демо транзитивного замыкания на 10 крупнейших «точках входа» (out_degree >= 5)
        closure_demos: List[Dict[str, Any]] = []
        for row in top_callers[:10]:
            uid = row["unit_id"]
            reach, max_d = _transitive_closure_bfs(uid, adj)
            reach_slots = algo_meta[uid]["slots_count"] + sum(algo_meta[x]["slots_count"] for x in reach)
            closure_demos.append({
                "unit_id": uid,
                "name": row["name"],
                "section": row["section"],
                "direct_calls": row["out_degree"],
                "transitive_algos": len(reach),
                "max_call_depth": max_d,
                "total_closure_slots": reach_slots,
            })

        # Сверка с WebRef Oracle
        our_bound_frags = {m["primary_frag"] for m in algo_meta.values() if m["primary_frag"]}
        wr_frags = wr_oracle["href_frags"]
        wr_matched = len(our_bound_frags & wr_frags)

        # Диагностика unbound-алгоритмов
        unbound_samples = [
            {
                "unit_id": m["unit_id"],
                "chapter": m["chapter"],
                "section": m["section_number"],
                "slots": m["slots_count"],
                "prev_slot_preview": m["name"],
            }
            for m in algo_meta.values()
            if m["bind_mode"] == "unbound"
        ][:30]

        cross_spec_summary = [
            {"target_spec": sp, "calls_count": cnt}
            for sp, cnt in sorted(cross_spec_targets.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        top_cross_terms = [
            {"target_spec": sp, "term": term, "calls_count": cnt}
            for (sp, term), cnt in sorted(cross_spec_terms.items(), key=lambda kv: (-kv[1], kv[0]))[:25]
        ]
        scc_summary = [
            {
                "cycle_size": len(comp),
                "members_preview": " <-> ".join(algo_meta[u]["name"][:35] for u in comp[:6]),
            }
            for comp in scc_cycles[:20]
        ]

        total_outgoing = sum(link_classes.values())
        bound_total = len(algo_meta) - int(bind_counts.get("unbound", 0))
        elapsed = round(time.time() - t0, 2)
        generated_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        md = self.create_markdown_report(f"Call Graph алгоритмов (Лаба) — `{self.spec_id}`")
        md.kv([
            ("Дата расчёта", f"`{generated_at}` ({elapsed}s)"),
            ("Спека", f"`{self.spec_id}` (корневых алгоритмов: **{len(algo_meta)}**, вложенных под-юнитов: **{nested_algo_units}**, слотов: **{total_algo_slots}**)"),
            ("Привязка алгоритмов к `<dfn>`", f"привязано **{bound_total}** ({_pct(bound_total, len(algo_meta))}%) | `inside_algo={bind_counts.get('inside_algo', 0)}`, `intro_prev_1={bind_counts.get('intro_prev_1', 0)}`, `intro_prev_2={bind_counts.get('intro_prev_2', 0)}`, `unit_anchor={bind_counts.get('unit_anchor', 0)}`, `unbound={bind_counts.get('unbound', 0)}`"),
            ("Сверка с WebRef `algorithms`", f"WebRef: **{wr_oracle['total']}** (уникальных якорей: {len(wr_frags)}), совпало по якорю: **{wr_matched}**"),
            ("Рёбра Call Graph (`A -> B`)", f"уникальных рёбер: **{len(edge_weights)}** ({link_classes.get('internal_algo_call', 0)} вызовов), self-рекурсия: **{len(self_recursive_algos)}** алгоритмов, циклов взаимной рекурсии (SCC>=2): **{len(scc_cycles)}**"),
            ("Исходящие ссылки внутри алгоритмов", f"всего **{total_outgoing}**: `internal_algo={link_classes.get('internal_algo_call', 0)}`, `self_rec={link_classes.get('self_recursion', 0)}`, `cross_spec_local={link_classes.get('cross_spec_local_dfn', 0)}`, `local_non_algo={link_classes.get('local_non_algo_dfn', 0)}`, `external={link_classes.get('external_unindexed_call', 0)}`"),
        ])

        md.h2("1. Топ-30 самых вызываемых алгоритмов («Stdlib» спецификации)")
        md.table(
            top_called,
            [
                ("unit_id", "Unit", "left", None),
                ("name", "Алгоритм (<dfn>)", "left", None),
                ("section", "Раздел", "left", None),
                ("in_degree", "Вызывают (in)", "right", None),
                ("out_degree", "Вызывает (out)", "right", None),
                ("slots", "Слотов", "right", None),
                ("bind_mode", "Bind", "left", None),
            ],
        )

        md.h2("2. Топ-10 транзитивных замыканий (сколько алгоритмов нужно для реализации точки входа)")
        md.table(
            closure_demos,
            [
                ("unit_id", "Unit", "left", None),
                ("name", "Точка входа", "left", None),
                ("section", "Раздел", "left", None),
                ("direct_calls", "Прямых", "right", None),
                ("transitive_algos", "Транзитивно алг.", "right", None),
                ("max_call_depth", "Макс. глубина", "right", None),
                ("total_closure_slots", "Всего слотов", "right", None),
            ],
        )

        md.h2("3. Межспековые вызовы из алгоритмов в другие наши 19 спек")
        md.table(cross_spec_summary, [("target_spec", "Целевая спека", "left", None), ("calls_count", "Вызовов", "right", None)])

        md.h2("4. Топ-25 межспековых терминов, вызываемых из алгоритмов")
        md.table(top_cross_terms, [("target_spec", "Спека", "left", None), ("term", "Термин", "left", None), ("calls_count", "Вызовов", "right", None)])

        md.h2(f"5. Циклы взаимной рекурсии (SCC >= 2, всего {len(scc_cycles)})")
        md.table(scc_summary, [("cycle_size", "Размер", "right", None), ("members_preview", "Участники", "left", None)])

        md.h2(f"6. Примеры непривязанных алгоритмов (`unbound`, первые 30 из {bind_counts.get('unbound', 0)})")
        md.table(
            unbound_samples,
            [
                ("unit_id", "Unit", "left", None),
                ("section", "Раздел", "left", None),
                ("slots", "Слотов", "right", None),
                ("prev_slot_preview", "Предыдущий слот", "left", None),
            ],
        )

        md_path = md.save()
        self.logger.to_both(
            f"[OK] Call Graph ({self.spec_id}) за {elapsed}s: root_algos={len(algo_meta)} "
            f"(bound={bound_total}/{_pct(bound_total, len(algo_meta))}%), edges={len(edge_weights)}, "
            f"scc_cycles={len(scc_cycles)}, cross_spec_calls={link_classes.get('cross_spec_local_dfn', 0)}"
        )
        self.logger.to_both(f"[*] Отчёт MD: {_rel_posix(md_path)}")

        return {
            "status": "ok",
            "generated_at": generated_at,
            "file": _rel_posix(md_path),
            "source_file": _rel_posix(self.spec_db),
            "spec_id": self.spec_id,
            "root_algos_count": len(algo_meta),
            "nested_algo_units_count": nested_algo_units,
            "total_algo_slots": total_algo_slots,
            "bound_algos_count": bound_total,
            "bound_algos_pct": _pct(bound_total, len(algo_meta)),
            "bind_counts": bind_counts,
            "webref_algos_total": wr_oracle["total"],
            "webref_frags_matched": wr_matched,
            "unique_edges_count": len(edge_weights),
            "self_recursive_algos_count": len(self_recursive_algos),
            "scc_cycles_count": len(scc_cycles),
            "total_outgoing_links": total_outgoing,
            "link_classes": dict(link_classes),
            "local_non_algo_by_type": dict(local_non_algo_by_type),
            "top_called": top_called,
            "top_called_count": len(top_called),
            "top_callers": top_callers,
            "top_callers_count": len(top_callers),
            "closure_demos": closure_demos,
            "closure_demos_count": len(closure_demos),
            "cross_spec_summary": cross_spec_summary,
            "cross_spec_summary_count": len(cross_spec_summary),
            "top_cross_terms": top_cross_terms,
            "top_cross_terms_count": len(top_cross_terms),
            "scc_summary": scc_summary,
            "scc_summary_count": len(scc_summary),
            "unbound_samples": unbound_samples,
            "unbound_samples_count": len(unbound_samples),
        }


if __name__ == "__main__":
    BuildCallGraphLabAutomaton().run()
