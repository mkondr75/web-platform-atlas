#!/usr/bin/env python3
"""
laba_02/classify_algos_lab.py — Проверка разделения algorithm-юнитов на executable vs declarative по правилам w3c/reffy.

Строго read-only, строго в laba_02/. Использует:
  - db_v2/store/specs/<spec_id>.db (с лабораторной поправкой -1 для 1-based units.slot_ord_start/end)
  - db_v2/store/glossary_en.db
  - webref/repo/ed/algorithms/<sn>.json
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

# Дословный список из w3c/reffy src/browserlib/extract-algorithms.mjs (L123-278)
_REFFY_STEP_OPS = frozenset({
    "abort", "acknowledge", "activate", "add", "adopt", "advance", "append", "apply", "ask", "assert",
    "assign", "attach", "attempt", "batch", "block", "branch", "call", "check", "cancel", "cause",
    "change", "choose", "clamp", "clean", "clear", "close", "collect", "complete", "compute", "consume",
    "continue", "convert", "copy", "create", "deactivate", "decrease", "decrement", "decrypt", "define",
    "delete", "dequeue", "destroy", "determine", "discard", "dismiss", "dispatch", "display", "down-mix",
    "do", "dump", "emit", "empty", "end", "enqueue", "ensure", "error", "establish", "execute", "extend",
    "extract", "fail", "fetch", "finalize", "find", "finish", "fire", "gather", "generate", "give",
    "handle", "hand-off", "increase", "increment", "initialize", "insert", "interpret", "invoke", "issue",
    "jump", "let", "load", "make", "mark", "match", "move", "multiply", "navigate", "paint", "parse",
    "perform", "place", "pop", "populate", "prepare", "prepend", "process", "prompt", "push", "query",
    "queue", "recalculate", "rectify", "reference", "register", "reinitialize", "reject", "release",
    "remove", "replace", "reset", "resolve", "restore", "render", "remap", "report", "return", "run",
    "score", "scroll", "send", "serialize", "set", "shuffle", "skip", "sort", "split", "spin", "start",
    "stop", "store", "strip", "suspend", "switch", "take", "terminate", "throw", "trap", "try",
    "undisplay", "unset", "up-mix", "update", "upgrade", "use", "validate", "verify", "visit", "wait",
    "for", "if", "while",
})

# Дословные inline-маркеры из w3c/reffy (L285-307)
_REFFY_INLINE_OPS = (
    "abort all these steps",
    "abort these steps",
    "fire a simple event",
    "fire an event",
    "in parallel",
    "reject",
    "resolve",
    "run the following steps",
    "run these steps",
    "terminate these steps",
    "queue a task",
    "queue an element task",
    "queue a global task",
)

_INFORMATIVE_TYPES = frozenset({"example", "note", "domintro"})


class _TextExtractor(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _exact_text(raw: str) -> str:
    if not raw:
        return ""
    p = _TextExtractor()
    p.feed(raw)
    p.close()
    return " ".join("".join(p.parts).split())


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


def _step_matches_reffy(plain_text: str) -> bool:
    """Проверяет, соответствует ли шаг правилам reffy findRationale (L600-629), без regex."""
    low = plain_text.strip().lower()
    if not low:
        return False
    if low.startswith("⌛") or low.startswith("otherwise,") or low.startswith("otherwise "):
        return True
    # Первое слово до пробела, ':' или '.'
    first_tok = low.split(" ", 1)[0].rstrip(":.")
    if first_tok in _REFFY_STEP_OPS:
        return True
    for phrase in _REFFY_INLINE_OPS:
        if phrase in low:
            return True
    return False


def _has_informative_ancestor(uid: str, units_all: Dict[str, Dict[str, Any]]) -> bool:
    cur = str(units_all[uid].get("parent_unit_id") or "")
    seen: Set[str] = set()
    while cur and cur in units_all and cur not in seen:
        seen.add(cur)
        if units_all[cur]["entity_type"] in _INFORMATIVE_TYPES:
            return True
        cur = str(units_all[cur].get("parent_unit_id") or "")
    return False

def _has_ancestor_of_types(uid: str, units_all: Dict[str, Dict[str, Any]], target_types: Set[str]) -> bool:
    cur = str(units_all[uid].get("parent_unit_id") or "")
    seen: Set[str] = set()
    while cur and cur in units_all and cur not in seen:
        seen.add(cur)
        if units_all[cur]["entity_type"] in target_types:
            return True
        cur = str(units_all[cur].get("parent_unit_id") or "")
    return False


def _load_db_context(spec_db: str, glossary_db: str, spec_id: str) -> Dict[str, Any]:
    gconn = _open_ro_sqlite(glossary_db)
    try:
        tid_to_frag: Dict[int, str] = {}
        for r in gconn.execute(
            "SELECT term_id, canonical_key FROM glossary_en WHERE has_dfn = 1 AND defining_spec = ?",
            (spec_id,),
        ):
            f = _frag_from_url(str(r["canonical_key"] or ""))
            if f:
                tid_to_frag[int(r["term_id"])] = f
    finally:
        gconn.close()

    conn = _open_ro_sqlite(spec_db)
    try:
        anchors = {int(r["anchor_id"]): _frag_from_url(str(r["anchor_url"] or "")) for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors")}
        units_all = {
            str(r["unit_id"]): dict(r)
            for r in conn.execute(
                "SELECT unit_id, parent_unit_id, depth, chapter, entity_type, raw_class, anchor_id, slot_ord_start, slot_ord_end, slots_count FROM units"
            )
        }
        slot_by_ord: Dict[int, Dict[str, Any]] = {}
        for r in conn.execute("SELECT slot_id, slot_ord, chapter, role, list_depth, unit_id, orig FROM slots"):
            slot_by_ord[int(r["slot_ord"])] = {
                "slot_id": str(r["slot_id"]),
                "slot_ord": int(r["slot_ord"]),
                "chapter": str(r["chapter"]),
                "role": str(r["role"] or ""),
                "list_depth": int(r["list_depth"] or 0),
                "unit_id": str(r["unit_id"] or ""),
                "plain": _exact_text(str(r["orig"] or "")),
            }
        dfn_by_slot: Dict[str, List[int]] = collections.defaultdict(list)
        for r in conn.execute("SELECT slot_id, term_id FROM slot_links WHERE is_dfn = 1 AND term_id != 0"):
            dfn_by_slot[str(r["slot_id"])].append(int(r["term_id"]))
        slot_anchors_by_slot: Dict[str, List[str]] = collections.defaultdict(list)
        for r in conn.execute("SELECT anchor_id, slot_id FROM slot_anchors"):
            f = anchors.get(int(r["anchor_id"]), "")
            if f:
                slot_anchors_by_slot[str(r["slot_id"])].append(f)
    finally:
        conn.close()

    return {
        "tid_to_frag": tid_to_frag,
        "anchors": anchors,
        "units_all": units_all,
        "slot_by_ord": slot_by_ord,
        "dfn_by_slot": dfn_by_slot,
        "slot_anchors_by_slot": slot_anchors_by_slot,
    }


def _match_webref_anchored(
    wr_algos: List[Dict[str, Any]],
    root_algos: Dict[str, Dict[str, Any]],
    ctx: Dict[str, Any],
) -> Set[str]:
    """Строгий 1-в-1 матч anchored WebRef -> множество consumed root_algo unit_id."""
    anchors = ctx["anchors"]
    slot_by_ord = ctx["slot_by_ord"]
    dfn_by_slot = ctx["dfn_by_slot"]
    tid_to_frag = ctx["tid_to_frag"]
    slot_anchors_by_slot = ctx["slot_anchors_by_slot"]
    units_all = ctx["units_all"]

    frag_to_algos: Dict[str, List[str]] = collections.defaultdict(list)
    for uid, u in root_algos.items():
        frags: Set[str] = set()
        has_dfn = False
        af = anchors.get(int(u.get("anchor_id") or 0), "")
        if af:
            frags.add(af)
        s_start = int(u["slot_ord_start"]) - 1
        s_end = int(u["slot_ord_end"]) - 1
        ch = str(u["chapter"])
        for oi in range(s_start, min(s_end + 1, s_start + 2)):
            sl = slot_by_ord.get(oi)
            if not sl:
                continue
            for f in slot_anchors_by_slot.get(sl["slot_id"], ()):
                frags.add(f)
            for tid in dfn_by_slot.get(sl["slot_id"], ()):
                has_dfn = True
                if tid in tid_to_frag:
                    frags.add(tid_to_frag[tid])
        if not has_dfn:
            prev1 = slot_by_ord.get(s_start - 1)
            p1u = units_all.get(prev1["unit_id"]) if prev1 else None
            if prev1 and prev1["chapter"] == ch and not (p1u and p1u["entity_type"] == "algorithm"):
                for tid in dfn_by_slot.get(prev1["slot_id"], ()):
                    if tid in tid_to_frag:
                        frags.add(tid_to_frag[tid])
                for f in slot_anchors_by_slot.get(prev1["slot_id"], ()):
                    frags.add(f)
        for f in frags:
            frag_to_algos[f].append(uid)

    matched_uids: Set[str] = set()
    for item in wr_algos:
        href = str(item.get("href") or "").strip()
        if not href:
            continue
        f = _frag_from_url(href)
        cands = [u for u in frag_to_algos.get(f, ()) if u not in matched_uids]
        if len(cands) == 1:
            matched_uids.add(cands[0])
    return matched_uids


def _classify_unit_by_reffy_rules(
    uid: str,
    u: Dict[str, Any],
    ctx: Dict[str, Any],
) -> Tuple[str, str]:
    """Классифицирует корневой algorithm-юнит в 1 из 5 взаимоисключающих классов."""
    if _has_informative_ancestor(uid, ctx["units_all"]):
        return "informative_excluded", ""

    s_start = int(u["slot_ord_start"]) - 1
    s_end = int(u["slot_ord_end"]) - 1
    slot_by_ord = ctx["slot_by_ord"]
    dfn_by_slot = ctx["dfn_by_slot"]

    has_list_items = False
    has_reffy_op = False
    first_plain = ""
    has_dfn_first = False

    for oi in range(s_start, s_end + 1):
        sl = slot_by_ord.get(oi)
        if not sl:
            continue
        if oi == s_start:
            first_plain = sl["plain"]
            has_dfn_first = bool(dfn_by_slot.get(sl["slot_id"]))
        if sl["list_depth"] >= 1 or sl["role"] == "list_item":
            has_list_items = True
            if not has_reffy_op and _step_matches_reffy(sl["plain"]):
                has_reffy_op = True

    if has_list_items:
        return ("executable_multistep" if has_reffy_op else "declarative_multistep_list"), first_plain

    if has_dfn_first and first_plain.startswith("To "):
        return "executable_oneline_to_dfn", first_plain

    return "declarative_var_def", first_plain


class ClassifyAlgosLabAutomaton(BaseAutomaton):
    NAME = "classify_algos_lab"
    DESCRIPTION = "Лабораторная классификация algorithm-юнитов на executable vs declarative по правилам w3c/reffy."
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument("--spec", default="whatwg-html", help="spec_id")
        self.parser.add_argument("--webref-algo-json", default=os.path.join("webref", "repo", "ed", "algorithms", "html.json"), help="WebRef algorithms JSON")
        self.parser.add_argument("--store-v2", default=os.path.join("db_v2", "store"), help="Путь к db_v2/store")

    def validate_inputs(self) -> None:
        self.spec_id = (self.args.spec or "whatwg-html").strip()
        self.store_v2 = self.fail_fast_dir(self.args.store_v2, "db_v2 store")
        self.spec_db = self.fail_fast_file(os.path.join(self.store_v2, "specs", f"{self.spec_id}.db"), f"Spec Core DB ({self.spec_id})")
        self.glossary_db = self.fail_fast_file(os.path.join(self.store_v2, "glossary_en.db"), "Glossary EN DB")
        self.wr_json = self.fail_fast_file(self.args.webref_algo_json, "WebRef Algorithms JSON")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        self.logger.to_both(f"[*] Классификация algorithm-юнитов {self.spec_id} по правилам w3c/reffy ...")
        ctx = _load_db_context(self.spec_db, self.glossary_db, self.spec_id)
        wr_algos: List[Dict[str, Any]] = (read_json(self.wr_json)).get("algorithms") or []

        units_all = ctx["units_all"]
        algo_units_all = {uid: u for uid, u in units_all.items() if u["entity_type"] == "algorithm"}
        # Полный обход предков (как reffy L673 algo2.root.contains(algo1.root)):
        # отсекаем алгоритмы, вложенные в другой algorithm или switch даже через промежуточный ul/dl/table!
        root_algos = {
            uid: u for uid, u in algo_units_all.items()
            if not _has_ancestor_of_types(uid, units_all, {"algorithm", "switch"})
        }

        wr_matched_uids = _match_webref_anchored(wr_algos, root_algos, ctx)
        wr_switch_count = sum(1 for a in wr_algos if str(a.get("rationale") or "") == ".switch")

        class_stats: Dict[str, Dict[str, int]] = collections.defaultdict(
            lambda: {"total": 0, "in_wr_anchored": 0, "not_in_wr_anchored": 0}
        )
        samples_by_class: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)

        for uid, u in sorted(root_algos.items(), key=lambda kv: int(kv[1]["slot_ord_start"])):
            cls_name, preview = _classify_unit_by_reffy_rules(uid, u, ctx)
            st = class_stats[cls_name]
            st["total"] += 1
            in_wr = uid in wr_matched_uids
            if in_wr:
                st["in_wr_anchored"] += 1
            else:
                st["not_in_wr_anchored"] += 1
            if len(samples_by_class[cls_name]) < 12:
                samples_by_class[cls_name].append({
                    "class": cls_name,
                    "unit_id": uid,
                    "in_wr": 1 if in_wr else 0,
                    "slots": max(1, int(u["slot_ord_end"]) - int(u["slot_ord_start"]) + 1),
                    "preview": preview[:140],
                })

        class_order = sorted(class_stats.keys(), key=lambda c: -class_stats[c]["total"])
        matrix_rows = [
            {
                "class": c,
                "total": class_stats[c]["total"],
                "pct_of_ours": _pct(class_stats[c]["total"], len(root_algos)),
                "in_wr_anchored": class_stats[c]["in_wr_anchored"],
                "not_in_wr_anchored": class_stats[c]["not_in_wr_anchored"],
            }
            for c in class_order
        ]
        samples_flat = [row for c in class_order for row in samples_by_class.get(c, [])]

        total_check = sum(r["total"] for r in matrix_rows)
        wr_check = sum(r["in_wr_anchored"] for r in matrix_rows)
        exec_multistep = class_stats["executable_multistep"]["total"]
        exec_oneline = class_stats["executable_oneline_to_dfn"]["total"]
        decl_total = class_stats["declarative_multistep_list"]["total"] + class_stats["declarative_var_def"]["total"]
        elapsed = round(time.time() - t0, 2)
        generated_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        md = self.create_markdown_report(f"Классификация `algorithm`-юнитов по правилам `w3c/reffy` — `{self.spec_id}`")
        md.kv([
            ("Дата", f"`{generated_at}` ({elapsed}s)"),
            ("WebRef эталон", f"всего **{len(wr_algos)}** (`non-.switch`: **{len(wr_algos) - wr_switch_count}**, `.switch`: **{wr_switch_count}**; anchored 1-в-1 в наших `algorithm`: **{len(wr_matched_uids)}**)"),
            ("Наши корневые `algorithm`", f"**{len(root_algos)}** (инвариант `{total_check} == {len(root_algos)}` -> `{'OK' if total_check == len(root_algos) else 'MISMATCH'}`)"),
            ("`executable_multistep` (прямой аналог WebRef non-.switch)", f"**{exec_multistep}** (vs WebRef non-.switch **{len(wr_algos) - wr_switch_count}**)"),
            ("`executable_oneline_to_dfn` (однострочные `To <dfn>...`)", f"**{exec_oneline}**"),
            ("`declarative_*` (не-исполняемые `<div data-algorithm>`)", f"**{decl_total}** (`var_def={class_stats['declarative_var_def']['total']}`, `multistep_list={class_stats['declarative_multistep_list']['total']}`)"),
            ("`informative_excluded` (внутри `example`/`note`/`domintro`)", f"**{class_stats['informative_excluded']['total']}**"),
        ])

        md.h2("1. Матрица классификации `класс × WebRef anchored`")
        md.table(
            matrix_rows,
            [
                ("class", "Класс", "left", None),
                ("total", "Всего", "right", None),
                ("pct_of_ours", "% от 2813", "right", None),
                ("in_wr_anchored", "В WebRef (anchored)", "right", None),
                ("not_in_wr_anchored", "Вне WebRef anchored", "right", None),
            ],
        )

        md.h2("2. Примеры по каждому классу (по 12 шт.)")
        md.table(
            samples_flat,
            [
                ("class", "Класс", "left", None),
                ("unit_id", "Unit", "left", None),
                ("in_wr", "WR", "right", None),
                ("slots", "Slots", "right", None),
                ("preview", "1-й слот", "left", None),
            ],
        )

        md_path = md.save()
        self.logger.to_both(
            f"[OK] Классификация ({self.spec_id}) за {elapsed}s: exec_multistep={exec_multistep} (WR non-switch={len(wr_algos) - wr_switch_count}), "
            f"exec_oneline={exec_oneline}, declarative={decl_total}, informative={class_stats['informative_excluded']['total']}"
        )
        self.logger.to_both(f"[*] Отчёт MD: {_rel_posix(md_path)}")

        return {
            "status": "ok",
            "generated_at": generated_at,
            "file": _rel_posix(md_path),
            "source_file": _rel_posix(self.spec_db),
            "spec_id": self.spec_id,
            "webref_total": len(wr_algos),
            "webref_non_switch_total": len(wr_algos) - wr_switch_count,
            "webref_switch_total": wr_switch_count,
            "webref_anchored_matched_total": len(wr_matched_uids),
            "our_root_algos_total": len(root_algos),
            "total_check_ok": total_check == len(root_algos),
            "wr_check_ok": wr_check == len(wr_matched_uids),
            "exec_multistep_count": exec_multistep,
            "exec_oneline_count": exec_oneline,
            "declarative_total": decl_total,
            "informative_excluded_count": class_stats["informative_excluded"]["total"],
            "matrix_rows": matrix_rows,
            "matrix_rows_count": len(matrix_rows),
            "samples_flat": samples_flat,
            "samples_flat_count": len(samples_flat),
        }


if __name__ == "__main__":
    ClassifyAlgosLabAutomaton().run()
