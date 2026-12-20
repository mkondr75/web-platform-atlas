#!/usr/bin/env python3
"""
laba_02/audit_algos_vs_webref.py — Строгий 1-в-1 аудит алгоритмов против WebRef Oracle (BaseAutomaton, Read-Only).

Принципы:
  - 0 regex-эвристик и 0 нечёткого сопоставления: только точные структурные ключи БД (`anchor_url`, `dfn` fragment).
  - Строгая 1-в-1 одноразовость потребления: каждый элемент WebRef и каждый наш юнит потребляются не более 1 раза.
  - Любые коллизии (>1 наш юнит на якорь или >1 запись WebRef на один href) фиксируются в отдельных корзинах явно.
"""

import collections
import datetime
import html.parser
import os
import sqlite3
import sys
import time
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import unquote

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton  # noqa: E402
from io_kit import read_json  # noqa: E402


def _rel_posix(path: str) -> str:
    return os.path.relpath(os.path.abspath(path), _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    uri = f"file:{os.path.abspath(db_path).replace(os.sep, '/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _frag_from_url(url: str) -> str:
    s = (url or "").strip()
    raw = s.split("#", 1)[1] if "#" in s else s.lstrip("#")
    return unquote(raw).strip().lower()


def _pct(num: int, den: int) -> float:
    return round((100.0 * num) / den, 2) if den > 0 else 0.0

class _VerbatimTextExtractor(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_to_exact_text(raw_html: str) -> str:
    """Извлекает точный текст без тегов через stdlib HTMLParser и нормализует пробелы (0 regex)."""
    if not raw_html:
        return ""
    p = _VerbatimTextExtractor()
    p.feed(raw_html)
    p.close()
    return " ".join("".join(p.parts).split())


def _extract_wr_probe_text(item: Dict[str, Any]) -> Tuple[str, str]:
    """Возвращает (probe_text, source_kind) для безъякорного алгоритма WebRef."""
    h = _html_to_exact_text(str(item.get("html") or ""))
    if h:
        return h, "intro_html"
    steps = item.get("steps") or []
    if steps and isinstance(steps[0], dict):
        s0 = steps[0]
        sh = _html_to_exact_text(str(s0.get("html") or ""))
        if sh:
            return sh, "step0_html"
        sub = s0.get("steps") or []
        if sub and isinstance(sub[0], dict):
            ch = _html_to_exact_text(str(sub[0].get("html") or sub[0].get("case") or ""))
            if ch:
                return ch, "substep0_html"
    return "", "empty"


def _load_spec_structures(spec_db: str, glossary_db: str, spec_id: str) -> Dict[str, Any]:
    """Загружает все структурные таблицы spec_core.db + dfn-якоря из glossary_en.db."""
    gconn = _open_ro_sqlite(glossary_db)
    try:
        tid_to_frag: Dict[int, str] = {}
        tid_to_term: Dict[int, str] = {}
        for r in gconn.execute(
            "SELECT term_id, canonical_key, canonical_term FROM glossary_en WHERE has_dfn = 1 AND defining_spec = ?",
            (spec_id,),
        ):
            tid = int(r["term_id"])
            frag = _frag_from_url(str(r["canonical_key"] or ""))
            if frag:
                tid_to_frag[tid] = frag
            tid_to_term[tid] = str(r["canonical_term"] or "")
    finally:
        gconn.close()

    conn = _open_ro_sqlite(spec_db)
    try:
        anchors = {int(r["anchor_id"]): _frag_from_url(str(r["anchor_url"] or "")) for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors")}
        units_all: Dict[str, Dict[str, Any]] = {}
        for r in conn.execute(
            """
            SELECT unit_id, parent_unit_id, depth, chapter, entity_type, raw_class,
                   anchor_id, slot_ord_start, slot_ord_end, slots_count
            FROM units
            """
        ):
            units_all[str(r["unit_id"])] = dict(r)

        slot_by_ord: Dict[int, Dict[str, Any]] = {}
        slot_by_id: Dict[str, Dict[str, Any]] = {}
        for r in conn.execute("SELECT slot_id, slot_ord, chapter, role, unit_id, orig FROM slots"):
            rec = {
                "slot_id": str(r["slot_id"]),
                "slot_ord": int(r["slot_ord"]),
                "chapter": str(r["chapter"]),
                "role": str(r["role"] or ""),
                "unit_id": str(r["unit_id"] or ""),
                "orig": str(r["orig"] or ""),
            }
            slot_by_ord[rec["slot_ord"]] = rec
            slot_by_id[rec["slot_id"]] = rec

        dfn_by_slot: Dict[str, List[int]] = collections.defaultdict(list)
        ref_by_slot: Dict[str, List[int]] = collections.defaultdict(list)
        for r in conn.execute("SELECT slot_id, is_dfn, term_id FROM slot_links WHERE term_id != 0"):
            sid = str(r["slot_id"])
            tid = int(r["term_id"])
            if int(r["is_dfn"] or 0) == 1:
                dfn_by_slot[sid].append(tid)
            else:
                ref_by_slot[sid].append(tid)

        # Все якоря spec_core (для диагностики missed)
        frag_to_slot_anchors: Dict[str, List[Tuple[str, str, str]]] = collections.defaultdict(list)
        for r in conn.execute("SELECT anchor_id, slot_id, unit_id, owner_kind FROM slot_anchors"):
            frag = anchors.get(int(r["anchor_id"]), "")
            if frag:
                frag_to_slot_anchors[frag].append((str(r["slot_id"]), str(r["unit_id"] or ""), str(r["owner_kind"] or "")))

        slot_anchors_by_slot: Dict[str, List[str]] = collections.defaultdict(list)
        for frag, items in frag_to_slot_anchors.items():
            for sid, _uid, _ok in items:
                slot_anchors_by_slot[sid].append(frag)
    finally:
        conn.close()

    return {
        "tid_to_frag": tid_to_frag,
        "tid_to_term": tid_to_term,
        "anchors": anchors,
        "units_all": units_all,
        "slot_by_ord": slot_by_ord,
        "slot_by_id": slot_by_id,
        "dfn_by_slot": dfn_by_slot,
        "ref_by_slot": ref_by_slot,
        "frag_to_slot_anchors": frag_to_slot_anchors,
        "slot_anchors_by_slot": slot_anchors_by_slot,
    }


def _collect_unit_structural_frags(
    uid: str,
    u: Dict[str, Any],
    data: Dict[str, Any],
) -> Tuple[Set[str], bool]:
    """Собирает точный набор структурных якорей юнита (без regex) и флаг наличия <dfn>."""
    frags: Set[str] = set()
    has_dfn = False
    anchors = data["anchors"]
    slot_by_ord = data["slot_by_ord"]
    dfn_by_slot = data["dfn_by_slot"]
    tid_to_frag = data["tid_to_frag"]
    slot_anchors_by_slot = data["slot_anchors_by_slot"]

    a_frag = anchors.get(int(u.get("anchor_id") or 0), "")
    if a_frag:
        frags.add(a_frag)

    # В db_v2/store/specs/*.db: units.slot_ord_start/end 1-based (html_slot_extractor.py:L496),
    # а slots.slot_ord 0-based (pack_specs_v2.py:L852) -> сдвиг -1 для точного соответствия!
    s_start = int(u["slot_ord_start"]) - 1
    s_end = int(u["slot_ord_end"]) - 1
    ch = str(u["chapter"])

    # 1) Первые 2 слота самого юнита (якоря + <dfn>)
    for ord_i in range(s_start, min(s_end + 1, s_start + 2)):
        sl = slot_by_ord.get(ord_i)
        if not sl:
            continue
        for f in slot_anchors_by_slot.get(sl["slot_id"], ()):
            frags.add(f)
        for tid in dfn_by_slot.get(sl["slot_id"], ()):
            has_dfn = True
            f = tid_to_frag.get(tid, "")
            if f:
                frags.add(f)

    units_all = data["units_all"]
    # 2) Непосредственно предшествующий слот той же главы — ТОЛЬКО если у юнита нет собственного <dfn>
    #    и prev1 НЕ принадлежит другому algorithm-юниту (запрет кражи чужого <dfn>!).
    if not has_dfn:
        prev1 = slot_by_ord.get(s_start - 1)
        prev1_u = units_all.get(prev1["unit_id"]) if prev1 else None
        prev1_is_algo = bool(prev1_u and prev1_u["entity_type"] == "algorithm")
        if prev1 and prev1["chapter"] == ch and not prev1_is_algo:
            for tid in dfn_by_slot.get(prev1["slot_id"], ()):
                has_dfn = True
                f = tid_to_frag.get(tid, "")
                if f:
                    frags.add(f)
            for f in slot_anchors_by_slot.get(prev1["slot_id"], ()):
                frags.add(f)

    # 3) Слот -2 той же главы — ТОЛЬКО если всё ещё нет <dfn> и prev2 не принадлежит другому algorithm-юниту
    if not has_dfn:
        prev2 = slot_by_ord.get(s_start - 2)
        prev2_u = units_all.get(prev2["unit_id"]) if prev2 else None
        prev2_is_algo = bool(prev2_u and prev2_u["entity_type"] == "algorithm")
        if prev2 and prev2["chapter"] == ch and not prev2_is_algo and dfn_by_slot.get(prev2["slot_id"]):
            for tid in dfn_by_slot[prev2["slot_id"]]:
                has_dfn = True
                f = tid_to_frag.get(tid, "")
                if f:
                    frags.add(f)

    return frags, has_dfn

def _merge_adjacent_intro_algos(
    root_algos: Dict[str, Dict[str, Any]],
    data: Dict[str, Any],
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Склеивает [1-слотовый интро-алгоритм (role != 'li')] + [непосредственно следующий <ol>-алгоритм (role == 'li')]."""
    slot_by_ord = data["slot_by_ord"]
    dfn_by_slot = data["dfn_by_slot"]

    ordered = sorted(root_algos.values(), key=lambda u: int(u["slot_ord_start"]))
    merged_out: Dict[str, Dict[str, Any]] = {}
    merged_pairs: List[Dict[str, Any]] = []
    blocked_conflicts: List[Dict[str, Any]] = []

    i = 0
    while i < len(ordered):
        cur = ordered[i]
        if i + 1 < len(ordered):
            nxt = ordered[i + 1]
            c_start = int(cur["slot_ord_start"])
            c_end = int(cur["slot_ord_end"])
            n_start = int(nxt["slot_ord_start"])
            same_scope = (
                c_start == c_end
                and n_start == c_start + 1
                and cur["chapter"] == nxt["chapter"]
                and str(cur.get("parent_unit_id") or "") == str(nxt.get("parent_unit_id") or "")
            )
            if same_scope:
                sl_cur = slot_by_ord.get(c_start)
                sl_nxt = slot_by_ord.get(n_start)
                if sl_cur and sl_nxt and sl_cur["role"] != "li" and sl_nxt["role"] == "li":
                    dfns_cur = set(dfn_by_slot.get(sl_cur["slot_id"], ()))
                    dfns_nxt = set(dfn_by_slot.get(sl_nxt["slot_id"], ()))
                    if dfns_cur and dfns_nxt and dfns_cur.isdisjoint(dfns_nxt):
                        blocked_conflicts.append({
                            "intro_unit": str(cur["unit_id"]),
                            "body_unit": str(nxt["unit_id"]),
                            "chapter": str(cur["chapter"]),
                            "reason": "disjoint_dfns_in_intro_and_body",
                        })
                    else:
                        combined = dict(nxt)
                        combined["slot_ord_start"] = c_start
                        combined["slots_count"] = int(nxt["slot_ord_end"]) - c_start + 1
                        if not combined.get("anchor_id") and cur.get("anchor_id"):
                            combined["anchor_id"] = cur["anchor_id"]
                        merged_out[str(combined["unit_id"])] = combined
                        merged_pairs.append({
                            "intro_unit": str(cur["unit_id"]),
                            "body_unit": str(nxt["unit_id"]),
                            "chapter": str(cur["chapter"]),
                            "intro_role": sl_cur["role"],
                            "body_role": sl_nxt["role"],
                            "combined_slots": combined["slots_count"],
                        })
                        i += 2
                        continue
        merged_out[str(cur["unit_id"])] = cur
        i += 1

    return merged_out, merged_pairs, blocked_conflicts


def _diagnose_missed_webref_frag(frag: str, data: Dict[str, Any]) -> str:
    """Определяет, где физически в spec_core.db находится пропущенный якорь WebRef."""
    hits = data["frag_to_slot_anchors"].get(frag)
    if not hits:
        return "anchor_not_in_spec_core"
    units_all = data["units_all"]
    etypes: Set[str] = set()
    for _sid, uid, okind in hits:
        if uid and uid in units_all:
            etypes.add(f"unit:{units_all[uid]['entity_type']}")
        elif okind:
            etypes.add(f"slot:{okind}")
        else:
            etypes.add("slot:plain")
    return ",".join(sorted(etypes))

def _classify_our_extra_unit(
    uid: str,
    u: Dict[str, Any],
    units_all: Dict[str, Dict[str, Any]],
    algo_has_dfn: Dict[str, bool],
    slot_by_ord: Dict[int, Dict[str, Any]],
    ref_by_slot: Dict[str, List[int]],
) -> Tuple[str, str]:
    """Классифицирует не-сматченный с anchored WebRef наш algorithm-юнит (без regex)."""
    pid = str(u.get("parent_unit_id") or "")
    s_start = int(u["slot_ord_start"]) - 1
    s_end = int(u["slot_ord_end"]) - 1
    s_cnt = max(1, s_end - s_start + 1)
    has_dfn = algo_has_dfn.get(uid, False)

    if pid and pid in units_all:
        return "nested_under_non_algo_unit", str(units_all[pid]["entity_type"])
    if has_dfn and s_cnt == 1:
        return "extra_1slot_with_dfn", ""
    if has_dfn and s_cnt >= 2:
        return "extra_multislot_with_dfn", ""
    prev1 = slot_by_ord.get(s_start - 1)
    has_prev_ref = bool(prev1 and prev1["chapter"] == u["chapter"] and ref_by_slot.get(prev1["slot_id"]))
    return ("extra_unbound_with_prev_ref" if has_prev_ref else "extra_unbound_plain"), ""


def _record_extra_sample(
    bucket: str,
    uid: str,
    u: Dict[str, Any],
    slot_by_ord: Dict[int, Dict[str, Any]],
    extra_by_origin: Dict[Tuple[str, str, str], int],
    extra_samples: Dict[str, List[Dict[str, Any]]],
    max_per_bucket: int = 15,
) -> None:
    """Фиксирует происхождение (raw_class, uid_prefix) и первые max_per_bucket реальных сэмплов корзины."""
    raw_cls = str(u.get("raw_class") or "none")
    prefix = "alg_ol" if uid.startswith("alg_ol_") else "alg"
    extra_by_origin[(bucket, raw_cls, prefix)] += 1
    if len(extra_samples[bucket]) >= max_per_bucket:
        return
    s0 = slot_by_ord.get(int(u["slot_ord_start"]) - 1) or {}
    s_cnt = max(1, int(u["slot_ord_end"]) - int(u["slot_ord_start"]) + 1)
    extra_samples[bucket].append({
        "unit_id": uid,
        "raw_class": raw_cls,
        "slots": s_cnt,
        "role": str(s0.get("role") or ""),
        "chapter": str(u["chapter"]),
        "preview": str(s0.get("orig") or "")[:150],
    })

def _match_unanchored_webref_exact(
    unanchored_items: List[Tuple[int, Dict[str, Any]]],
    root_algos: Dict[str, Dict[str, Any]],
    switch_units_all: Dict[str, Dict[str, Any]],
    consumed_algo_uids: Set[str],
    consumed_switch_uids: Set[str],
    data: Dict[str, Any],
) -> Tuple[Dict[str, int], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Точный посимвольный (буква-в-букву, 0 regex, 1-в-1 одноразовый) матчинг безъякорных записей WebRef."""
    slot_by_ord = data["slot_by_ord"]
    units_all = data["units_all"]

    text_to_algos: Dict[str, Set[str]] = collections.defaultdict(set)
    text_to_switches: Dict[str, Set[str]] = collections.defaultdict(set)
    text_to_any_slot: Dict[str, List[str]] = collections.defaultdict(list)

    slot_exact_cache: Dict[int, str] = {}
    for ord_i, sl in slot_by_ord.items():
        et = _html_to_exact_text(sl["orig"])
        slot_exact_cache[ord_i] = et
        if et:
            uid_s = sl["unit_id"]
            etype = str(units_all[uid_s]["entity_type"]) if uid_s in units_all else (uid_s.split("_", 1)[0] if uid_s else "prose")
            text_to_any_slot[et].append(etype)

    def _index_unit_texts(umap: Dict[str, Dict[str, Any]], consumed: Set[str], out_map: Dict[str, Set[str]]) -> None:
        for uid, u in umap.items():
            if uid in consumed:
                continue
            s_start = int(u["slot_ord_start"]) - 1
            s_end = int(u["slot_ord_end"]) - 1
            ch = str(u["chapter"])
            for oi in (s_start, s_start + 1):
                if oi <= s_end and oi in slot_exact_cache and slot_exact_cache[oi]:
                    out_map[slot_exact_cache[oi]].add(uid)
            prev1 = slot_by_ord.get(s_start - 1)
            prev1_u = units_all.get(prev1["unit_id"]) if prev1 else None
            if prev1 and prev1["chapter"] == ch and not (prev1_u and prev1_u["entity_type"] == "algorithm"):
                pt = slot_exact_cache.get(s_start - 1, "")
                if pt:
                    out_map[pt].add(uid)

    _index_unit_texts(root_algos, consumed_algo_uids, text_to_algos)
    _index_unit_texts(switch_units_all, consumed_switch_uids, text_to_switches)

    buckets: Dict[str, int] = collections.Counter()
    ambig_rows: List[Dict[str, Any]] = []
    missed_rows: List[Dict[str, Any]] = []

    for wr_idx, item in unanchored_items:
        rat = str(item.get("rationale") or "").strip()
        probe, src_kind = _extract_wr_probe_text(item)
        if not probe:
            buckets["unanchored_empty_probe"] += 1
            missed_rows.append({"wr_idx": wr_idx, "rationale": rat, "src_kind": src_kind, "where": "empty_probe", "preview": ""})
            continue

        c_algos = sorted(u for u in text_to_algos.get(probe, ()) if u not in consumed_algo_uids)
        c_sw = sorted(u for u in text_to_switches.get(probe, ()) if u not in consumed_switch_uids)

        if len(c_algos) == 1:
            consumed_algo_uids.add(c_algos[0])
            buckets["unanchored_exact_1to1_algo"] += 1
        elif len(c_algos) > 1:
            buckets["unanchored_ambiguous_algo"] += 1
            ambig_rows.append({"wr_idx": wr_idx, "rationale": rat, "src_kind": src_kind, "candidates": len(c_algos), "units": ", ".join(c_algos[:5]), "preview": probe[:120]})
        elif len(c_sw) == 1:
            consumed_switch_uids.add(c_sw[0])
            buckets["unanchored_exact_1to1_switch"] += 1
        elif len(c_sw) > 1:
            buckets["unanchored_ambiguous_switch"] += 1
            ambig_rows.append({"wr_idx": wr_idx, "rationale": rat, "src_kind": src_kind, "candidates": len(c_sw), "units": ", ".join(c_sw[:5]), "preview": probe[:120]})
        else:
            any_hits = text_to_any_slot.get(probe)
            if any_hits:
                buckets["unanchored_exact_other_unit"] += 1
                where = ",".join(sorted(set(any_hits)))
            else:
                buckets["unanchored_text_not_found"] += 1
                where = "not_in_slots_exact"
            missed_rows.append({"wr_idx": wr_idx, "rationale": rat, "src_kind": src_kind, "where": where, "preview": probe[:140]})

    return dict(buckets), ambig_rows, missed_rows


class AuditAlgosVsWebrefAutomaton(BaseAutomaton):
    NAME = "audit_algos_vs_webref"
    DESCRIPTION = "Строгий 1-в-1 аудит алгоритмов (без regex, одноразовое потребление, явные коллизии) против WebRef."
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument("--spec", default="whatwg-html", help="spec_id в db_v2/store/specs/")
        self.parser.add_argument("--webref-algo-json", default=os.path.join("webref", "repo", "ed", "algorithms", "html.json"), help="Путь к webref/repo/ed/algorithms/<sn>.json")
        self.parser.add_argument("--store-v2", default=os.path.join("db_v2", "store"), help="Путь к db_v2/store")
        self.parser.add_argument("--no-merge-intro-pairs", action="store_true", help="Отключить склейку [1-слотовый интро] + [<ol>] (режим baseline)")

    def validate_inputs(self) -> None:
        self.spec_id = (self.args.spec or "whatwg-html").strip()
        self.store_v2 = self.fail_fast_dir(self.args.store_v2, "db_v2 store")
        self.spec_db = self.fail_fast_file(os.path.join(self.store_v2, "specs", f"{self.spec_id}.db"), f"Spec Core DB ({self.spec_id})")
        self.glossary_db = self.fail_fast_file(os.path.join(self.store_v2, "glossary_en.db"), "Glossary EN DB")
        self.wr_json = self.fail_fast_file(self.args.webref_algo_json, "WebRef Algorithms JSON")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        self.logger.to_both(f"[*] Загрузка {self.spec_id}.db, glossary_en.db и {_rel_posix(self.wr_json)} ...")
        data = _load_spec_structures(self.spec_db, self.glossary_db, self.spec_id)
        wr_doc = read_json(self.wr_json)
        wr_algos: List[Dict[str, Any]] = wr_doc.get("algorithms") or []

        units_all = data["units_all"]
        algo_units_all = {uid: u for uid, u in units_all.items() if u["entity_type"] == "algorithm"}
        switch_units_all = {uid: u for uid, u in units_all.items() if u["entity_type"] == "switch"}

        # Корневые algorithm-юниты (parent НЕ является algorithm)
        raw_root_algos = {uid: u for uid, u in algo_units_all.items() if str(u.get("parent_unit_id") or "") not in algo_units_all}
        if self.args.no_merge_intro_pairs:
            root_algos = raw_root_algos
            merged_intro_pairs: List[Dict[str, Any]] = []
            blocked_merge_conflicts: List[Dict[str, Any]] = []
        else:
            root_algos, merged_intro_pairs, blocked_merge_conflicts = _merge_adjacent_intro_algos(raw_root_algos, data)

        # Строим обратные индексы frag -> список наших root_algos и switch_units (строго без потери множественности!)
        frag_to_algos: Dict[str, List[str]] = collections.defaultdict(list)
        frag_to_switches: Dict[str, List[str]] = collections.defaultdict(list)
        algo_has_dfn: Dict[str, bool] = {}

        for uid, u in root_algos.items():
            frags, has_dfn = _collect_unit_structural_frags(uid, u, data)
            algo_has_dfn[uid] = has_dfn
            for f in frags:
                frag_to_algos[f].append(uid)

        for uid, u in switch_units_all.items():
            frags, _ = _collect_unit_structural_frags(uid, u, data)
            for f in frags:
                frag_to_switches[f].append(uid)

        # Подсчёт дубликатов href внутри самого WebRef
        wr_frag_counts: Dict[str, int] = collections.Counter()
        for item in wr_algos:
            href = str(item.get("href") or "").strip()
            if href:
                f = _frag_from_url(href)
                if f:
                    wr_frag_counts[f] += 1

        # Строгое 1-в-1 потребление записей WebRef
        wr_buckets: Dict[str, int] = collections.Counter()
        wr_unanchored_by_rat: Dict[str, int] = collections.Counter()
        unanchored_items: List[Tuple[int, Dict[str, Any]]] = []
        consumed_algo_uids: Set[str] = set()
        consumed_switch_uids: Set[str] = set()
        ambiguous_rows: List[Dict[str, Any]] = []
        dup_wr_rows: List[Dict[str, Any]] = []
        missed_rows: List[Dict[str, Any]] = []
        missed_where_counts: Dict[str, int] = collections.Counter()

        for idx, item in enumerate(wr_algos):
            href = str(item.get("href") or "").strip()
            name = str(item.get("name") or "").strip()
            rat = str(item.get("rationale") or "").strip()

            if not href:
                wr_unanchored_by_rat[rat or "empty"] += 1
                unanchored_items.append((idx, item))
                continue

            frag = _frag_from_url(href)
            if wr_frag_counts[frag] > 1:
                wr_buckets["webref_duplicate_href"] += 1
                dup_wr_rows.append({"wr_idx": idx, "frag": frag, "name": name, "rationale": rat, "dup_count": wr_frag_counts[frag]})
                continue

            cand_algos = [u for u in frag_to_algos.get(frag, ()) if u not in consumed_algo_uids]
            cand_switches = [u for u in frag_to_switches.get(frag, ()) if u not in consumed_switch_uids]

            if len(cand_algos) == 1:
                consumed_algo_uids.add(cand_algos[0])
                wr_buckets["matched_unique_1to1_algo"] += 1
            elif len(cand_algos) > 1:
                wr_buckets["ambiguous_multi_algo"] += 1
                det_parts = []
                for cu in cand_algos[:4]:
                    cu_u = root_algos[cu]
                    cs0 = data["slot_by_ord"].get(int(cu_u["slot_ord_start"])) or {}
                    det_parts.append(
                        f"{cu}[{cu_u['slot_ord_start']}..{cu_u['slot_ord_end']},role={cs0.get('role','')},cls={cu_u.get('raw_class','')},p={cu_u.get('parent_unit_id','')}]"
                    )
                ambiguous_rows.append({
                    "wr_idx": idx,
                    "frag": frag,
                    "name": name,
                    "rationale": rat,
                    "candidates_count": len(cand_algos),
                    "candidate_units": ", ".join(cand_algos[:6]),
                    "candidate_details": " | ".join(det_parts),
                })
            elif len(cand_switches) == 1:
                consumed_switch_uids.add(cand_switches[0])
                wr_buckets["matched_unique_1to1_switch"] += 1
            elif len(cand_switches) > 1:
                wr_buckets["ambiguous_multi_switch"] += 1
                ambiguous_rows.append({
                    "wr_idx": idx,
                    "frag": frag,
                    "name": name,
                    "rationale": rat,
                    "candidates_count": len(cand_switches),
                    "candidate_units": ", ".join(cand_switches[:6]),
                })
            else:
                wr_buckets["webref_missed"] += 1
                where = _diagnose_missed_webref_frag(frag, data)
                missed_where_counts[where] += 1
                missed_rows.append({
                    "wr_idx": idx,
                    "frag": frag,
                    "name": name,
                    "rationale": rat,
                    "where_in_spec_core": where,
                })

        # Вторым проходом: строгий посимвольный 1-в-1 матчинг безъякорных записей WebRef
        unanc_buckets, unanc_ambig_rows, unanc_missed_rows = _match_unanchored_webref_exact(
            unanchored_items, root_algos, switch_units_all, consumed_algo_uids, consumed_switch_uids, data
        )
        for bk, bv in unanc_buckets.items():
            wr_buckets[bk] += bv

        # Строгое 100%-разбиение всех наших root_algos (без regex!) + происхождение и сэмплы
        our_buckets: Dict[str, int] = collections.Counter()
        our_parent_types_unbound: Dict[str, int] = collections.Counter()
        extra_by_origin: Dict[Tuple[str, str, str], int] = collections.Counter()
        extra_samples: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        slot_by_ord = data["slot_by_ord"]
        ref_by_slot = data["ref_by_slot"]

        for uid, u in root_algos.items():
            if uid in consumed_algo_uids:
                our_buckets["matched_webref_1to1"] += 1
                continue
            ebucket, p_etype = _classify_our_extra_unit(uid, u, units_all, algo_has_dfn, slot_by_ord, ref_by_slot)
            our_buckets[ebucket] += 1
            if p_etype:
                our_parent_types_unbound[p_etype] += 1
            _record_extra_sample(ebucket, uid, u, slot_by_ord, extra_by_origin, extra_samples)

        wr_sum = sum(wr_buckets.values())
        our_sum = sum(our_buckets.values())
        wr_anchored_total = len(wr_algos) - len(unanchored_items)
        wr_1to1_total = int(wr_buckets.get("matched_unique_1to1_algo", 0)) + int(wr_buckets.get("matched_unique_1to1_switch", 0))
        wr_unanc_1to1 = int(wr_buckets.get("unanchored_exact_1to1_algo", 0)) + int(wr_buckets.get("unanchored_exact_1to1_switch", 0))
        elapsed = round(time.time() - t0, 2)
        generated_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        wr_table = [{"bucket": k, "count": v, "pct_of_all": _pct(v, len(wr_algos))} for k, v in sorted(wr_buckets.items(), key=lambda kv: (-kv[1], kv[0]))]
        our_table = [{"bucket": k, "count": v, "pct_of_all": _pct(v, len(root_algos))} for k, v in sorted(our_buckets.items(), key=lambda kv: (-kv[1], kv[0]))]
        missed_where_table = [{"where_in_spec_core": k, "count": v} for k, v in sorted(missed_where_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        parent_types_table = [{"parent_entity_type": k, "count": v} for k, v in sorted(our_parent_types_unbound.items(), key=lambda kv: (-kv[1], kv[0]))]
        extra_origin_table = [
            {"bucket": b, "raw_class": rc, "uid_prefix": pr, "count": cnt}
            for (b, rc, pr), cnt in sorted(extra_by_origin.items(), key=lambda kv: (kv[0][0], -kv[1]))
        ]
        extra_samples_flat = [
            {"bucket": b, **row}
            for b in ("extra_1slot_with_dfn", "extra_multislot_with_dfn", "extra_unbound_with_prev_ref", "extra_unbound_plain", "nested_under_non_algo_unit")
            for row in extra_samples.get(b, [])
        ]

        md = self.create_markdown_report(f"Строгий 1-в-1 аудит алгоритмов: `{self.spec_id}` vs WebRef")
        md.kv([
            ("Дата", f"`{generated_at}` ({elapsed}s)"),
            ("WebRef всего", f"**{len(wr_algos)}** (с якорем: **{wr_anchored_total}**, без якоря `href=null`: **{wr_buckets.get('webref_unanchored', 0)}**)"),
            ("Инвариант WebRef", f"`{wr_sum} == {len(wr_algos)}` (`{'OK' if wr_sum == len(wr_algos) else 'MISMATCH'}`)"),
            ("Строгий 1-в-1 матч по anchored WebRef", f"**{wr_1to1_total} / {wr_anchored_total}** (**{_pct(wr_1to1_total, wr_anchored_total)}%**): `algo={wr_buckets.get('matched_unique_1to1_algo', 0)}`, `switch={wr_buckets.get('matched_unique_1to1_switch', 0)}`"),
            ("Коллизии (не замазаны!)", f"`ambiguous_multi_algo={wr_buckets.get('ambiguous_multi_algo', 0)}`, `ambiguous_multi_switch={wr_buckets.get('ambiguous_multi_switch', 0)}`, `webref_duplicate_href={wr_buckets.get('webref_duplicate_href', 0)}`"),
            ("Чистые промахи (`webref_missed`)", f"**{wr_buckets.get('webref_missed', 0)}**"),
            ("Склейка интро-пар (`[p] + [ol]`)", f"склеено **{len(merged_intro_pairs)}** пар (`raw={len(raw_root_algos)} -> {len(root_algos)}`), заблокировано предохранителем (`disjoint_dfn`): **{len(blocked_merge_conflicts)}**"),
            ("Наши корневые `algorithm`-юниты", f"**{len(root_algos)}** (инвариант `{our_sum} == {len(root_algos)}` -> `{'OK' if our_sum == len(root_algos) else 'MISMATCH'}`)"),
        ])

        md.h2("1. 100%-разбиение всех записей WebRef (`1 429`)")
        md.table(wr_table, [("bucket", "Корзина WebRef", "left", None), ("count", "Шт.", "right", None), ("pct_of_all", "%", "right", None)])

        md.h2("2. 100%-разбиение всех наших корневых `algorithm`-юнитов")
        md.table(our_table, [("bucket", "Корзина наших algorithm", "left", None), ("count", "Шт.", "right", None), ("pct_of_all", "%", "right", None)])

        md.h2("3. Где физически сидят `webref_missed` якоря в `spec_core.db`")
        md.table(missed_where_table, [("where_in_spec_core", "Реальное место якоря в БД", "left", None), ("count", "Шт.", "right", None)])

        md.h2("4. В какие не-algorithm юниты вложены наши `nested_under_non_algo_unit`")
        md.table(parent_types_table, [("parent_entity_type", "Тип родительского юнита", "left", None), ("count", "Шт.", "right", None)])

        md.h2(f"5. Коллизии `ambiguous_multi_*` (всего {len(ambiguous_rows)})")
        md.table(ambiguous_rows[:40], [("frag", "Якорь", "left", None), ("name", "WebRef Name", "left", None), ("candidates_count", "Кандидатов", "right", None), ("candidate_units", "Юниты", "left", None)])

        md.h2(f"6. Примеры `webref_missed` (первые 40 из {len(missed_rows)})")
        md.table(missed_rows[:40], [("frag", "Якорь", "left", None), ("name", "WebRef Name", "left", None), ("rationale", "Rationale", "left", None), ("where_in_spec_core", "Где у нас", "left", None)])

        md.h2("7. Откуда взялись лишние `algorithm`-юниты (`raw_class` × `uid_prefix`)")
        md.table(extra_origin_table, [("bucket", "Корзина", "left", None), ("raw_class", "raw_class", "left", None), ("uid_prefix", "Prefix", "left", None), ("count", "Шт.", "right", None)])

        md.h2("8. Реальные сэмплы лишних `algorithm`-юнитов (по 15 на корзину)")
        md.table(extra_samples_flat, [("bucket", "Корзина", "left", None), ("unit_id", "Unit", "left", None), ("raw_class", "raw_class", "left", None), ("slots", "Slots", "right", None), ("role", "Role", "left", None), ("preview", "Текст 1-го слота", "left", None)])

        md_path = md.save()
        self.logger.to_both(
            f"[OK] Аудит 1-в-1 ({self.spec_id}) за {elapsed}s: wr_anchored={wr_anchored_total}, "
            f"1to1={wr_1to1_total} ({_pct(wr_1to1_total, wr_anchored_total)}%), "
            f"ambiguous={len(ambiguous_rows)}, wr_dup={len(dup_wr_rows)}, missed={len(missed_rows)}"
        )
        self.logger.to_both(f"[*] Отчёт MD: {_rel_posix(md_path)}")

        return {
            "status": "ok",
            "generated_at": generated_at,
            "file": _rel_posix(md_path),
            "source_file": _rel_posix(self.wr_json),
            "spec_id": self.spec_id,
            "webref_total": len(wr_algos),
            "webref_anchored_total": wr_anchored_total,
            "webref_1to1_total": wr_1to1_total,
            "webref_1to1_pct_of_anchored": _pct(wr_1to1_total, wr_anchored_total),
            "webref_partition_ok": wr_sum == len(wr_algos),
            "our_root_algos_raw_total": len(raw_root_algos),
            "our_root_algos_total": len(root_algos),
            "merged_intro_pairs_count": len(merged_intro_pairs),
            "blocked_merge_conflicts_count": len(blocked_merge_conflicts),
            "merged_intro_pairs": merged_intro_pairs,
            "blocked_merge_conflicts": blocked_merge_conflicts,
            "our_partition_ok": our_sum == len(root_algos),
            "wr_table": wr_table,
            "wr_table_count": len(wr_table),
            "our_table": our_table,
            "our_table_count": len(our_table),
            "missed_where_table": missed_where_table,
            "missed_where_table_count": len(missed_where_table),
            "parent_types_table": parent_types_table,
            "parent_types_table_count": len(parent_types_table),
            "extra_origin_table": extra_origin_table,
            "extra_origin_table_count": len(extra_origin_table),
            "extra_samples_flat": extra_samples_flat,
            "extra_samples_flat_count": len(extra_samples_flat),
            "wr_unanchored_by_rationale": dict(wr_unanchored_by_rat),
            "ambiguous_rows": ambiguous_rows,
            "ambiguous_rows_count": len(ambiguous_rows),
            "dup_wr_rows": dup_wr_rows,
            "dup_wr_rows_count": len(dup_wr_rows),
            "unanc_ambig_rows": unanc_ambig_rows,
            "unanc_ambig_rows_count": len(unanc_ambig_rows),
            "unanc_missed_rows": unanc_missed_rows,
            "unanc_missed_rows_count": len(unanc_missed_rows),
            "wr_unanchored_total": len(unanchored_items),
            "wr_unanchored_1to1_total": wr_unanc_1to1,
            "missed_rows": missed_rows,
            "missed_rows_count": len(missed_rows),
        }


if __name__ == "__main__":
    AuditAlgosVsWebrefAutomaton().run()
