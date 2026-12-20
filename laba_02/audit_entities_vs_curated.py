#!/usr/bin/env python3
"""
Сводный аудит-автомат (BaseAutomaton): локальные БД db_v2/store (N спек, включая 700+) vs Оракул webref/webref_curated.db.
Проверяет 5 слоёв без regex:
  1. dfns (webref_curated.dfns vs glossary_en)
  2. idl (webref_curated.idl_decls vs units[entity_type='idl'] + токен-проверка is_extension)
  3. algorithms (webref_curated.algorithms vs корневые units[algorithm|switch])
  4. spec_def (webref_curated.dfns[property|descriptor] + active elements vs units[entity_type='spec_def'])
  5. headings (webref_curated.headings vs якоря слотов/юнитов-заголовков)
"""
from __future__ import annotations

import collections
import datetime
import html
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

from base_automaton import BaseAutomaton  # noqa: E402


def _rel_posix(path: str) -> str:
    return os.path.relpath(os.path.abspath(path), _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(path: str) -> sqlite3.Connection:
    uri = "file:" + os.path.abspath(path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _frag_from_url(url: str) -> str:
    s = (url or "").strip()
    idx = s.find("#")
    frag = s[idx + 1:].strip() if idx != -1 else s
    return urllib.parse.unquote(frag)


def _uid_prefix(uid: str) -> str:
    idx = uid.find("_")
    return uid[:idx] if idx > 0 else uid


def _has_ancestor_in(uid: str, units_all: Dict[str, Dict[str, Any]], types: Set[str]) -> bool:
    cur = str(units_all[uid].get("parent_unit_id") or "")
    seen: Set[str] = set()
    while cur and cur in units_all and cur not in seen:
        seen.add(cur)
        if units_all[cur]["entity_type"] in types:
            return True
        cur = str(units_all[cur].get("parent_unit_id") or "")
    return False

def _idl_ident_tokens(text: str) -> List[str]:
    """Извлекает последовательность идентификаторных токенов из IDL-текста, пропуская теги <...> без regex."""
    tokens: List[str] = []
    buf: List[str] = []
    in_tag = False
    for ch in text:
        if in_tag:
            if ch == ">":
                in_tag = False
            continue
        if ch == "<":
            if buf:
                tokens.append("".join(buf))
                buf.clear()
            in_tag = True
            continue
        if ch.isalnum() or ch in ("_", "-"):
            buf.append(ch)
        else:
            if buf:
                tokens.append("".join(buf))
                buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tokens


def _has_token_seq(haystack: List[str], needle: List[str]) -> bool:
    """Точная проверка подряд идущей подпоследовательности токенов needle в haystack."""
    n = len(needle)
    if n == 0 or n > len(haystack):
        return False
    first = needle[0]
    limit = len(haystack) - n + 1
    for i in range(limit):
        if haystack[i] == first and haystack[i : i + n] == needle:
            return True
    return False

def _alnum_words(text: str, max_words: int = 20) -> Tuple[str, ...]:
    """Разбивает текст на lowercase-слова (isalnum) без regex."""
    words: List[str] = []
    buf: List[str] = []
    for ch in text:
        if ch.isalnum():
            buf.append(ch.lower())
        elif buf:
            words.append("".join(buf))
            buf.clear()
            if len(words) >= max_words:
                return tuple(words)
    if buf and len(words) < max_words:
        words.append("".join(buf))
    return tuple(words)


def _words_from_html(raw_html: str, max_words: int = 20) -> Tuple[str, ...]:
    """Удаляет HTML-теги <...>, декодирует HTML-сущности и возвращает кортеж lowercase-слов."""
    if not raw_html:
        return ()
    out: List[str] = []
    in_tag = False
    for ch in raw_html:
        if in_tag:
            if ch == ">":
                in_tag = False
            continue
        if ch == "<":
            out.append(" ")
            in_tag = True
            continue
        out.append(ch)
    return _alnum_words(html.unescape("".join(out)), max_words)


def _words_from_slot_orig(orig: str, max_words: int = 20) -> Tuple[str, ...]:
    """Удаляет слотовые маркеры <L_0>/</L_0>/<C_1>/<E_2> (сохраняя <position> и т.п.) и возвращает слова."""
    if not orig:
        return ()
    out: List[str] = []
    n = len(orig)
    i = 0
    while i < n:
        if orig[i] == "<":
            j = i + 1
            if j < n and orig[j] == "/":
                j += 1
            if j + 1 < n and orig[j].isupper() and orig[j + 1] == "_":
                k = orig.find(">", j + 2)
                if k != -1 and orig[j + 2 : k].isdigit():
                    i = k + 1
                    continue
        out.append(orig[i])
        i += 1
    return _alnum_words("".join(out), max_words)


def _words_prefix_match(a: Tuple[str, ...], b: Tuple[str, ...]) -> bool:
    """Точное 1-в-1 совпадение слов (или точный префикс длиной >= 4 слов, если один из текстов включает подшаги)."""
    if not a or not b:
        return False
    if a == b:
        return True
    m = min(len(a), len(b))
    return m >= 4 and a[:m] == b[:m]


def _load_glossary_map(glossary_db: str) -> Dict[str, Tuple[Dict[int, str], Set[str]]]:
    """Загружает dfn-якоря glossary_en.db один раз для всех спек (масштабируется на 700+ спек)."""
    gconn = _open_ro_sqlite(glossary_db)
    by_spec: Dict[str, Tuple[Dict[int, str], Set[str]]] = {}
    try:
        for r in gconn.execute(
            "SELECT defining_spec, term_id, canonical_key FROM glossary_en WHERE has_dfn = 1"
        ):
            sp = str(r["defining_spec"] or "")
            if not sp:
                continue
            frag = _frag_from_url(str(r["canonical_key"] or ""))
            if not frag:
                continue
            entry = by_spec.get(sp)
            if entry is None:
                entry = ({}, set())
                by_spec[sp] = entry
            entry[0][int(r["term_id"])] = frag
            entry[1].add(frag)
    finally:
        gconn.close()
    return by_spec


def _load_spec_ctx(spec_db: str, glossary_entry: Tuple[Dict[int, str], Set[str]]) -> Dict[str, Any]:
    """Загружает структурные таблицы spec_core.db + использует предзагруженные dfn-якоря glossary_en.db."""
    tid_to_frag, glossary_frags = glossary_entry

    conn = _open_ro_sqlite(spec_db)
    try:
        anchors: Dict[int, str] = {
            int(r["anchor_id"]): _frag_from_url(str(r["anchor_url"] or ""))
            for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors")
        }
        units_all: Dict[str, Dict[str, Any]] = {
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
        slot_ord_by_id: Dict[str, int] = {}
        slots_by_uid: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        heading_slot_ids: Set[str] = set()
        for r in conn.execute("SELECT slot_id, slot_ord, chapter, role, unit_kind, unit_id, line_start, line_end, orig FROM slots ORDER BY slot_ord"):
            s_ord = int(r["slot_ord"])
            sid = str(r["slot_id"])
            uid_s = str(r["unit_id"] or "")
            role_s = str(r["role"] or "")
            ukind_s = str(r["unit_kind"] or "")
            slot_ord_by_id[sid] = s_ord
            if role_s == "heading" or ukind_s == "heading":
                heading_slot_ids.add(sid)
            rec = {
                "slot_id": sid,
                "slot_ord": s_ord,
                "chapter": str(r["chapter"]),
                "role": role_s,
                "unit_kind": ukind_s,
                "unit_id": uid_s,
                "line_start": int(r["line_start"] or 0),
                "line_end": int(r["line_end"] or 0),
                "orig": str(r["orig"] or ""),
            }
            slot_by_ord[s_ord] = rec
            if uid_s:
                slots_by_uid[uid_s].append(rec)

        dfn_frags_by_slot: Dict[str, Set[str]] = collections.defaultdict(set)
        for r in conn.execute("SELECT slot_id, term_id FROM slot_links WHERE is_dfn = 1 AND term_id != 0"):
            frag = tid_to_frag.get(int(r["term_id"]), "")
            if frag:
                dfn_frags_by_slot[str(r["slot_id"])].add(frag)

        frag_locations: Dict[str, Set[str]] = collections.defaultdict(set)
        frag_slot_ids: Dict[str, List[str]] = collections.defaultdict(list)
        slot_anchors_by_slot: Dict[str, Set[str]] = collections.defaultdict(set)
        unit_anchors_by_uid: Dict[str, Set[str]] = collections.defaultdict(set)
        all_anchor_frags: Set[str] = set()
        heading_anchor_frags: Set[str] = set()
        for r in conn.execute("SELECT anchor_id, slot_id, unit_id, owner_kind FROM slot_anchors"):
            frag = anchors.get(int(r["anchor_id"]), "")
            if not frag:
                continue
            all_anchor_frags.add(frag)
            sid = str(r["slot_id"])
            uid = str(r["unit_id"] or "")
            okind = str(r["owner_kind"] or "")
            if okind == "heading" or (sid in heading_slot_ids and okind == "section"):
                heading_anchor_frags.add(frag)
            slot_anchors_by_slot[sid].add(frag)
            if sid not in frag_slot_ids[frag]:
                frag_slot_ids[frag].append(sid)
            if uid and uid in units_all:
                unit_anchors_by_uid[uid].add(frag)
                frag_locations[frag].add(str(units_all[uid]["entity_type"]))
            else:
                frag_locations[frag].add(okind or "prose")
    finally:
        conn.close()

    return {
        "glossary_frags": glossary_frags,
        "anchors": anchors,
        "units_all": units_all,
        "slot_by_ord": slot_by_ord,
        "slot_ord_by_id": slot_ord_by_id,
        "slots_by_uid": slots_by_uid,
        "dfn_frags_by_slot": dfn_frags_by_slot,
        "slot_anchors_by_slot": slot_anchors_by_slot,
        "unit_anchors_by_uid": unit_anchors_by_uid,
        "all_anchor_frags": all_anchor_frags,
        "heading_anchor_frags": heading_anchor_frags,
        "frag_locations": frag_locations,
        "frag_slot_ids": frag_slot_ids,
    }


def _unit_own_frags(u: Dict[str, Any], ctx: Dict[str, Any]) -> Set[str]:
    """Все структурные якоря внутри самого юнита (unit.anchor_id + unit_anchors + slot_anchors + dfn слотов)."""
    uid = str(u["unit_id"])
    frags: Set[str] = set(ctx["unit_anchors_by_uid"].get(uid, ()))
    aid = u.get("anchor_id")
    if aid is not None:
        f = ctx["anchors"].get(int(aid), "")
        if f:
            frags.add(f)
    u_slots = ctx["slots_by_uid"].get(uid) or []
    if not u_slots:
        s_start = int(u["slot_ord_start"])
        s_end = int(u["slot_ord_end"])
        slot_by_ord = ctx["slot_by_ord"]
        u_slots = [slot_by_ord[o] for o in range(s_start - 1, s_end) if o in slot_by_ord]
    sa_by_slot = ctx["slot_anchors_by_slot"]
    dfn_by_slot = ctx["dfn_frags_by_slot"]
    for sl in u_slots:
        sid = sl["slot_id"]
        frags.update(sa_by_slot.get(sid, ()))
        frags.update(dfn_by_slot.get(sid, ()))
    return frags


def _prev_slot_frags(u: Dict[str, Any], ctx: Dict[str, Any]) -> Set[str]:
    """Якоря в непосредственно предшествующем слоте (first_slot.slot_ord - 1) в той же главе."""
    uid = str(u["unit_id"])
    u_slots = ctx["slots_by_uid"].get(uid) or []
    first_ord = u_slots[0]["slot_ord"] if u_slots else (int(u["slot_ord_start"]) - 1)
    prev_sl = ctx["slot_by_ord"].get(first_ord - 1)
    if not prev_sl or prev_sl["chapter"] != u["chapter"]:
        return set()
    sid = prev_sl["slot_id"]
    frags = set(ctx["slot_anchors_by_slot"].get(sid, ()))
    frags.update(ctx["dfn_frags_by_slot"].get(sid, ()))
    return frags


def _where_frag_landed(frag: str, ctx: Dict[str, Any]) -> str:
    locs = ctx["frag_locations"].get(frag)
    if not locs:
        return "NOT_IN_SPEC_CORE"
    return "+".join(sorted(locs))

def _fmt_slot_brief(sl: Dict[str, Any]) -> str:
    txt = sl["orig"].replace("\n", " ").strip()
    if len(txt) > 90:
        txt = txt[:90] + "..."
    return f"{sl['slot_id']} L{sl['line_start']} [{sl['role']}|{sl['unit_kind']}|{sl['unit_id']}] {txt}"


def _slot_window_list(ctx: Dict[str, Any], s_ord: int, back: int, fwd: int) -> List[str]:
    slot_by_ord = ctx["slot_by_ord"]
    out: List[str] = []
    for o in range(s_ord - back, s_ord + fwd + 1):
        sl = slot_by_ord.get(o)
        if sl:
            mark = ">> " if o == s_ord else "   "
            out.append(mark + _fmt_slot_brief(sl))
    return out


def _make_fp_unit_rec(spec_id: str, layer: str, uid: str, u: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    u_slots = ctx["slots_by_uid"].get(uid) or []
    sl = u_slots[0] if u_slots else ctx["slot_by_ord"].get(int(u["slot_ord_start"]) - 1)
    prev_sl = ctx["slot_by_ord"].get(sl["slot_ord"] - 1) if sl else None
    aid = u.get("anchor_id")
    afrag = ctx["anchors"].get(int(aid), "") if aid is not None else ""
    return {
        "spec_id": spec_id,
        "layer": layer,
        "unit_id": uid,
        "raw_class": str(u.get("raw_class") or ""),
        "anchor_frag": afrag,
        "chapter": str(u.get("chapter") or ""),
        "slots_count": int(u.get("slots_count") or 0),
        "line_start": sl["line_start"] if sl else 0,
        "line_end": sl["line_end"] if sl else 0,
        "prev_slot": _fmt_slot_brief(prev_sl) if prev_sl else "",
        "first_slot": _fmt_slot_brief(sl) if sl else "",
    }


def _audit_dfns(
    wr_conn: sqlite3.Connection,
    shortname: str,
    spec_id: str,
    ctx: Dict[str, Any],
    fn_samples: List[Dict[str, Any]],
    dfns_real_mismatch: List[Dict[str, Any]],
) -> Dict[str, Any]:
    wr_frags: Set[str] = {
        urllib.parse.unquote(str(r["dfn_id"]).strip())
        for r in wr_conn.execute("SELECT DISTINCT dfn_id FROM dfns WHERE shortname = ? AND dfn_id != ''", (shortname,))
    }
    wr_lower = {f.lower() for f in wr_frags}
    ours = ctx["glossary_frags"]
    ours_lower = {f.lower() for f in ours}
    matched = wr_frags & ours
    fn_set = wr_frags - ours
    fp_set = ours - wr_frags
    fn_case_only = sum(1 for f in fn_set if f.lower() in ours_lower)
    fn_in_anchors = sum(1 for f in fn_set if f in ctx["all_anchor_frags"])

    for f in sorted(fn_set):
        fn_samples.append({
            "spec_id": spec_id,
            "layer": "dfns",
            "frag": f,
            "where_in_spec_core": _where_frag_landed(f, ctx),
        })
        if f.lower() not in ours_lower:
            dfns_real_mismatch.append({
                "spec_id": spec_id,
                "kind": "FN",
                "frag": f,
                "where_in_spec_core": _where_frag_landed(f, ctx),
            })
    for f in sorted(fp_set):
        if f.lower() not in wr_lower:
            dfns_real_mismatch.append({
                "spec_id": spec_id,
                "kind": "FP",
                "frag": f,
                "where_in_spec_core": _where_frag_landed(f, ctx),
            })

    return {
        "spec_id": spec_id,
        "shortname": shortname,
        "layer": "dfns",
        "oracle_n": len(wr_frags),
        "ours_m": len(ours),
        "matched": len(matched),
        "fn_count": len(fn_set),
        "fp_count": len(fp_set),
        "note": f"case_only={fn_case_only},fn_in_slot_anchors={fn_in_anchors}",
    }


def _audit_idl(
    wr_conn: sqlite3.Connection,
    shortname: str,
    spec_id: str,
    ctx: Dict[str, Any],
    fn_samples: List[Dict[str, Any]],
    fp_clusters: Dict[Tuple[str, str, str, str], int],
    fp_units_detail: List[Dict[str, Any]],
) -> Dict[str, Any]:
    rows = list(
        wr_conn.execute(
            "SELECT name, kind, inherits, href, is_extension, body_idl FROM idl_decls WHERE shortname = ?",
            (shortname,),
        )
    )
    wr_frags: Set[str] = set()
    wr_ext_sigs: List[List[str]] = []
    ext_seen: Set[Tuple[str, ...]] = set()
    ext_rows = 0
    for r in rows:
        f = _frag_from_url(str(r["href"] or ""))
        if f:
            wr_frags.add(f)
        if int(r["is_extension"] or 0) == 1:
            ext_rows += 1
            nm = str(r["name"] or "").strip()
            kind = str(r["kind"] or "").strip()
            body = str(r["body_idl"] or "").strip()
            if kind == "includes" and body:
                hdr = body
                for sep in ("{", ";"):
                    p = hdr.find(sep)
                    if p != -1:
                        hdr = hdr[:p]
                sig = _idl_ident_tokens(hdr)
            else:
                sig = _idl_ident_tokens(f"{kind} {nm}")
            if len(sig) >= 2:
                sig_t = tuple(sig)
                if sig_t not in ext_seen:
                    ext_seen.add(sig_t)
                    wr_ext_sigs.append(sig)

    idl_units = {uid: u for uid, u in ctx["units_all"].items() if u["entity_type"] == "idl"}
    unit_frags: Dict[str, Set[str]] = {uid: _unit_own_frags(u, ctx) for uid, u in idl_units.items()}
    all_idl_frags: Set[str] = set()
    for fs in unit_frags.values():
        all_idl_frags.update(fs)

    fn_frags = wr_frags - all_idl_frags
    for f in sorted(fn_frags):
        fn_samples.append({
            "spec_id": spec_id,
            "layer": "idl",
            "frag": f,
            "where_in_spec_core": _where_frag_landed(f, ctx),
        })

    fp_units = 0
    ext_matched_units = 0
    slots_by_uid = ctx["slots_by_uid"]
    for uid, u in idl_units.items():
        if unit_frags[uid] & wr_frags:
            continue
        u_slots = slots_by_uid.get(uid) or []
        orig_txt = "\n".join(sl["orig"] for sl in u_slots)
        u_tokens = _idl_ident_tokens(orig_txt)
        if any(_has_token_seq(u_tokens, sig) for sig in wr_ext_sigs):
            ext_matched_units += 1
            continue
        fp_units += 1
        key = ("idl", str(u.get("raw_class") or ""), _uid_prefix(uid), "1slot" if int(u["slots_count"]) <= 1 else "multi")
        fp_clusters[key] += 1
        fp_units_detail.append(_make_fp_unit_rec(spec_id, "idl", uid, u, ctx))

    return {
        "spec_id": spec_id,
        "shortname": shortname,
        "layer": "idl",
        "oracle_n": len(wr_frags),
        "ours_m": len(idl_units),
        "matched": len(wr_frags) - len(fn_frags),
        "fn_count": len(fn_frags),
        "fp_count": fp_units,
        "note": f"idl_decls_rows={len(rows)},ext_rows={ext_rows},ext_matched={ext_matched_units}",
    }

def _match_unanchored_algos(
    unanc_rows: List[sqlite3.Row],
    candidate_uids: List[str],
    root_algos: Dict[str, Dict[str, Any]],
    ctx: Dict[str, Any],
) -> Tuple[int, List[sqlite3.Row], List[str]]:
    """1-в-1 матчинг безъякорных алгоритмов Оракула по intro_html / first_step_html без regex."""
    slots_by_uid = ctx["slots_by_uid"]
    slot_by_ord = ctx["slot_by_ord"]
    unit_sigs: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]]] = {}
    for uid in candidate_uids:
        u = root_algos[uid]
        s_start = int(u["slot_ord_start"])
        s_end = int(u["slot_ord_end"])
        span_slots = [
            slot_by_ord[o]
            for o in range(s_start - 1, min(s_end, s_start + 3))
            if o in slot_by_ord
        ] if s_start >= 1 else (slots_by_uid.get(uid) or [])
        s0 = _words_from_slot_orig(span_slots[0]["orig"]) if len(span_slots) >= 1 else ()
        s1 = _words_from_slot_orig(span_slots[1]["orig"]) if len(span_slots) >= 2 else ()
        first_ord = span_slots[0]["slot_ord"] if span_slots else (s_start - 1)
        prev_sl = slot_by_ord.get(first_ord - 1)
        prev_w = (
            _words_from_slot_orig(prev_sl["orig"])
            if (prev_sl and prev_sl["chapter"] == u["chapter"])
            else ()
        )
        unit_sigs[uid] = (s0, s1, prev_w)

    oracle_sigs: List[Tuple[Tuple[str, ...], Tuple[str, ...]]] = [
        (
            _words_from_html(str(r["intro_html"] or "")),
            _words_from_html(str(r["first_step_html"] or "")),
        )
        for r in unanc_rows
    ]

    used_uids: Set[str] = set()
    matched_idx: Set[int] = set()

    # Проход 1: точное совпадение первого шага (first_step_html <-> s0 или s1)
    for idx, (intro_w, step0_w) in enumerate(oracle_sigs):
        if not step0_w:
            continue
        best_uid = ""
        for uid in candidate_uids:
            if uid in used_uids:
                continue
            s0, s1, prev_w = unit_sigs[uid]
            if _words_prefix_match(step0_w, s0) or _words_prefix_match(step0_w, s1):
                if intro_w and (_words_prefix_match(intro_w, s0) or _words_prefix_match(intro_w, prev_w)):
                    best_uid = uid
                    break
                if not best_uid:
                    best_uid = uid
        if best_uid:
            used_uids.add(best_uid)
            matched_idx.add(idx)

    # Проход 2: совпадение вводного абзаца (intro_html <-> s0 или prev_slot)
    for idx, (intro_w, _) in enumerate(oracle_sigs):
        if idx in matched_idx or not intro_w:
            continue
        for uid in candidate_uids:
            if uid in used_uids:
                continue
            s0, _, prev_w = unit_sigs[uid]
            if _words_prefix_match(intro_w, s0) or _words_prefix_match(intro_w, prev_w):
                used_uids.add(uid)
                matched_idx.add(idx)
                break

    fn_unanc_rows = [r for idx, r in enumerate(unanc_rows) if idx not in matched_idx]
    rem_uids = [uid for uid in candidate_uids if uid not in used_uids]
    return len(matched_idx), fn_unanc_rows, rem_uids


def _audit_algorithms(
    wr_conn: sqlite3.Connection,
    shortname: str,
    spec_id: str,
    ctx: Dict[str, Any],
    fn_samples: List[Dict[str, Any]],
    fp_clusters: Dict[Tuple[str, str, str, str], int],
    algo_fn_context: List[Dict[str, Any]],
    algo_unmatched_detail: List[Dict[str, Any]],
) -> Dict[str, Any]:
    wr_rows = list(
        wr_conn.execute(
            "SELECT name, href, rationale, intro_html, first_step_html FROM algorithms WHERE shortname = ?",
            (shortname,),
        )
    )
    wr_total = len(wr_rows)
    wr_switch = sum(1 for r in wr_rows if str(r["rationale"] or "") == ".switch")
    unanc_rows = [r for r in wr_rows if not _frag_from_url(str(r["href"] or ""))]
    wr_unanchored = len(unanc_rows)
    wr_anchored_frags: Set[str] = {
        _frag_from_url(str(r["href"] or ""))
        for r in wr_rows
        if str(r["href"] or "").strip()
    }
    wr_anchored_frags.discard("")

    units_all = ctx["units_all"]
    algo_types = {"algorithm", "switch"}
    root_algos = {
        uid: u for uid, u in units_all.items()
        if u["entity_type"] in algo_types and not _has_ancestor_in(uid, units_all, algo_types)
    }

    own_frags_map: Dict[str, Set[str]] = {}
    prev_frags_map: Dict[str, Set[str]] = {}
    frag_in_unit: Set[str] = set()
    frag_in_prev: Set[str] = set()
    for uid, u in root_algos.items():
        of = _unit_own_frags(u, ctx)
        pf = _prev_slot_frags(u, ctx)
        own_frags_map[uid] = of
        prev_frags_map[uid] = pf
        frag_in_unit.update(of)
        frag_in_prev.update(pf)

    matched_in_unit = wr_anchored_frags & frag_in_unit
    matched_prev_only = (wr_anchored_frags - matched_in_unit) & frag_in_prev
    fn_frags = wr_anchored_frags - matched_in_unit - matched_prev_only

    for f in sorted(fn_frags):
        fn_samples.append({
            "spec_id": spec_id,
            "layer": "algorithms",
            "frag": f,
            "where_in_spec_core": _where_frag_landed(f, ctx),
        })
        sids = ctx["frag_slot_ids"].get(f) or []
        s_ord = ctx["slot_ord_by_id"].get(sids[0], 0) if sids else 0
        algo_fn_context.append({
            "spec_id": spec_id,
            "frag": f,
            "where_in_spec_core": _where_frag_landed(f, ctx),
            "slot_id": sids[0] if sids else "",
            "window": _slot_window_list(ctx, s_ord, 2, 4) if s_ord > 0 else [],
        })

    # 1-в-1 матчинг безъякорных алгоритмов Оракула против не-сматченных по якорю корневых юнитов
    candidate_uids = [
        uid for uid in root_algos
        if not ((own_frags_map[uid] | prev_frags_map[uid]) & wr_anchored_frags)
    ]
    matched_unanc, fn_unanc_rows, fp_uids = _match_unanchored_algos(
        unanc_rows, candidate_uids, root_algos, ctx
    )
    for r in fn_unanc_rows:
        sig_w = _words_from_html(str(r["first_step_html"] or r["intro_html"] or ""), 8)
        fn_samples.append({
            "spec_id": spec_id,
            "layer": "algorithms",
            "frag": "UNANCHORED:" + " ".join(sig_w),
            "where_in_spec_core": "UNANCHORED_NOT_MATCHED",
        })
    for uid in fp_uids:
        u = root_algos[uid]
        key = (
            "algorithms",
            str(u.get("raw_class") or ""),
            _uid_prefix(uid),
            "1slot" if int(u["slots_count"]) <= 1 else "multi",
        )
        fp_clusters[key] += 1
        algo_unmatched_detail.append(_make_fp_unit_rec(spec_id, "algorithms", uid, u, ctx))

    return {
        "spec_id": spec_id,
        "shortname": shortname,
        "layer": "algorithms",
        "oracle_n": wr_total,
        "ours_m": len(root_algos),
        "matched": len(matched_in_unit) + len(matched_prev_only) + matched_unanc,
        "fn_count": len(fn_frags) + len(fn_unanc_rows),
        "fp_count": len(fp_uids),
        "note": (
            f"anc={len(wr_anchored_frags)},in_u={len(matched_in_unit)},prev={len(matched_prev_only)},"
            f"unanc={wr_unanchored},unanc_ok={matched_unanc},fn_anc={len(fn_frags)},"
            f"fn_unanc={len(fn_unanc_rows)},fp_u={len(fp_uids)},wr_sw={wr_switch}"
        ),
    }


def _audit_spec_def(
    wr_conn: sqlite3.Connection,
    shortname: str,
    spec_id: str,
    ctx: Dict[str, Any],
    fn_samples: List[Dict[str, Any]],
    fp_clusters: Dict[Tuple[str, str, str, str], int],
    fp_units_detail: List[Dict[str, Any]],
) -> Dict[str, Any]:
    wr_frags: Set[str] = set()
    for r in wr_conn.execute(
        "SELECT dfn_id FROM dfns WHERE shortname = ? AND dfn_type IN ('property', 'descriptor') AND dfn_id != ''",
        (shortname,),
    ):
        f = urllib.parse.unquote(str(r["dfn_id"]).strip())
        if f:
            wr_frags.add(f)
    obsolete_el = 0
    for r in wr_conn.execute(
        "SELECT href, obsolete FROM elements WHERE shortname = ? AND href != ''",
        (shortname,),
    ):
        if int(r["obsolete"] or 0) != 0:
            obsolete_el += 1
            continue
        f = _frag_from_url(str(r["href"] or ""))
        if f:
            wr_frags.add(f)

    sdef_units = {uid: u for uid, u in ctx["units_all"].items() if u["entity_type"] == "spec_def"}
    unit_frags: Dict[str, Set[str]] = {uid: _unit_own_frags(u, ctx) for uid, u in sdef_units.items()}
    all_sdef_frags: Set[str] = set()
    for fs in unit_frags.values():
        all_sdef_frags.update(fs)

    fn_frags = wr_frags - all_sdef_frags
    for f in sorted(fn_frags):
        fn_samples.append({
            "spec_id": spec_id,
            "layer": "spec_def",
            "frag": f,
            "where_in_spec_core": _where_frag_landed(f, ctx),
        })

    fp_units = 0
    for uid, u in sdef_units.items():
        if not (unit_frags[uid] & wr_frags):
            fp_units += 1
            key = ("spec_def", str(u.get("raw_class") or ""), _uid_prefix(uid), "1slot" if int(u["slots_count"]) <= 1 else "multi")
            fp_clusters[key] += 1
            fp_units_detail.append(_make_fp_unit_rec(spec_id, "spec_def", uid, u, ctx))

    return {
        "spec_id": spec_id,
        "shortname": shortname,
        "layer": "spec_def",
        "oracle_n": len(wr_frags),
        "ours_m": len(sdef_units),
        "matched": len(wr_frags) - len(fn_frags),
        "fn_count": len(fn_frags),
        "fp_count": fp_units,
        "note": f"dfns(prop|desc)+active_el(obs={obsolete_el})",
    }


def _audit_headings(
    wr_conn: sqlite3.Connection,
    shortname: str,
    spec_id: str,
    ctx: Dict[str, Any],
    fn_samples: List[Dict[str, Any]],
) -> Dict[str, Any]:
    wr_hids: Set[str] = set()
    wr_alt_ids: Set[str] = set()
    for r in wr_conn.execute(
        "SELECT heading_id, alternate_ids_json FROM headings WHERE shortname = ? AND heading_id != ''",
        (shortname,),
    ):
        hid = urllib.parse.unquote(str(r["heading_id"]).strip())
        if hid:
            wr_hids.add(hid)
        alt_raw = str(r["alternate_ids_json"] or "").strip()
        if alt_raw and alt_raw != "[]":
            for a in json.loads(alt_raw):
                af = urllib.parse.unquote(str(a or "").strip())
                if af:
                    wr_alt_ids.add(af)

    ours_all_hdr = ctx["heading_anchor_frags"]
    matched = wr_hids & ours_all_hdr
    fn_set = wr_hids - ours_all_hdr
    extra = ours_all_hdr - wr_hids
    extra_alt = extra & wr_alt_ids
    extra_dfn = (extra - extra_alt) & ctx["glossary_frags"]
    fp_set = extra - extra_alt - extra_dfn
    ours_main = len(matched) + len(fp_set)
    toc_fn = sum(1 for f in fn_set if f == "toc")
    fn_in_other = sum(1 for f in fn_set if f in ctx["all_anchor_frags"])
    for f in sorted(fn_set):
        fn_samples.append({
            "spec_id": spec_id,
            "layer": "headings",
            "frag": f,
            "where_in_spec_core": _where_frag_landed(f, ctx),
        })
    return {
        "spec_id": spec_id,
        "shortname": shortname,
        "layer": "headings",
        "oracle_n": len(wr_hids),
        "ours_m": ours_main,
        "matched": len(matched),
        "fn_count": len(fn_set),
        "fp_count": len(fp_set),
        "note": f"toc_fn={toc_fn},alt_ids={len(extra_alt)},dfn_in_hdr={len(extra_dfn)},fn_in_other={fn_in_other}",
    }


class AuditEntitiesVsCuratedAutomaton(BaseAutomaton):
    NAME = "audit_entities_vs_curated"
    DESCRIPTION = "Сводный аудит 20 продовых БД db_v2/store против Оракула webref/webref_curated.db (0 FN / 0 FP, без эвристик)."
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
            "--only-existing",
            action="store_true",
            help="Проверять только присутствующие в store-dir/specs/*.db спеки (без падения на отсутствующих).",
        )
        self.parser.add_argument(
            "--spec-ids",
            default="",
            help="Опциональный список spec_id через запятую для точечного аудита.",
        )

    def validate_inputs(self) -> None:
        self.curated_db = self.fail_fast_file(self.args.curated_db, "webref_curated.db")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.glossary_db = self.fail_fast_file(os.path.join(self.store_dir, "glossary_en.db"), "glossary_en.db")
        self.specs_dir = self.fail_fast_dir(os.path.join(self.store_dir, "specs"), "db_v2/store/specs")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        self.logger.to_both(f"[*] Сводный аудит БД: {_rel_posix(self.store_dir)} vs {_rel_posix(self.curated_db)}")

        glossary_map = _load_glossary_map(self.glossary_db)
        local_dbs: Set[str] = {
            fn[:-3]
            for fn in os.listdir(self.specs_dir)
            if fn.endswith(".db") and os.path.isfile(os.path.join(self.specs_dir, fn))
        }
        filter_ids: Set[str] = {
            s.strip() for s in str(getattr(self.args, "spec_ids", "") or "").split(",") if s.strip()
        }
        only_existing = bool(getattr(self.args, "only_existing", False))

        wr_conn = _open_ro_sqlite(self.curated_db)
        matrix_rows: List[Dict[str, Any]] = []
        fn_missed_samples: List[Dict[str, Any]] = []
        fp_dom_counts: Dict[Tuple[str, str, str, str], int] = collections.defaultdict(int)
        fp_units_detail: List[Dict[str, Any]] = []
        algo_fn_context: List[Dict[str, Any]] = []
        algo_unmatched_detail: List[Dict[str, Any]] = []
        dfns_real_mismatch: List[Dict[str, Any]] = []
        missed_local_dbs: List[str] = []
        specs_checked = 0
        oracle_mapped_specs = 0

        try:
            mapped_specs = list(
                wr_conn.execute(
                    "SELECT shortname, spec_id FROM specs WHERE spec_id != '' ORDER BY spec_id"
                )
            )
            oracle_mapped_specs = len(mapped_specs)
            mapped_spec_ids = {str(r["spec_id"]) for r in mapped_specs}
            orphan_local_dbs = sorted(local_dbs - mapped_spec_ids) if not filter_ids else []

            for row in mapped_specs:
                shortname = str(row["shortname"])
                spec_id = str(row["spec_id"])
                if filter_ids and spec_id not in filter_ids:
                    continue
                spec_db = os.path.join(self.specs_dir, f"{spec_id}.db")
                if not os.path.isfile(spec_db):
                    if only_existing:
                        missed_local_dbs.append(spec_id)
                        continue
                    raise FileNotFoundError(f"Отсутствует локальная БД спеки: {spec_db}")
                specs_checked += 1
                g_entry = glossary_map.get(spec_id, ({}, set()))
                ctx = _load_spec_ctx(spec_db, g_entry)
                matrix_rows.append(_audit_dfns(wr_conn, shortname, spec_id, ctx, fn_missed_samples, dfns_real_mismatch))
                matrix_rows.append(_audit_idl(wr_conn, shortname, spec_id, ctx, fn_missed_samples, fp_dom_counts, fp_units_detail))
                matrix_rows.append(_audit_algorithms(wr_conn, shortname, spec_id, ctx, fn_missed_samples, fp_dom_counts, algo_fn_context, algo_unmatched_detail))
                matrix_rows.append(_audit_spec_def(wr_conn, shortname, spec_id, ctx, fn_missed_samples, fp_dom_counts, fp_units_detail))
                matrix_rows.append(_audit_headings(wr_conn, shortname, spec_id, ctx, fn_missed_samples))
        finally:
            wr_conn.close()

        # Агрегация по 5 слоям
        by_layer: Dict[str, Dict[str, int]] = collections.defaultdict(
            lambda: {"oracle_n": 0, "ours_m": 0, "matched": 0, "fn_count": 0, "fp_count": 0}
        )
        for r in matrix_rows:
            agg = by_layer[r["layer"]]
            agg["oracle_n"] += int(r["oracle_n"])
            agg["ours_m"] += int(r["ours_m"])
            agg["matched"] += int(r["matched"])
            agg["fn_count"] += int(r["fn_count"])
            agg["fp_count"] += int(r["fp_count"])

        layer_summary = [
            {
                "layer": layer,
                "oracle_n": vals["oracle_n"],
                "ours_m": vals["ours_m"],
                "matched": vals["matched"],
                "fn_count": vals["fn_count"],
                "fp_count": vals["fp_count"],
            }
            for layer, vals in sorted(by_layer.items())
        ]

        fp_dom_clusters = [
            {
                "layer": k[0],
                "raw_class": k[1],
                "uid_prefix": k[2],
                "slot_shape": k[3],
                "units_count": cnt,
            }
            for k, cnt in sorted(fp_dom_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        elapsed = round(time.time() - t0, 2)
        generated_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        md = self.create_markdown_report(
            f"Сводный аудит {specs_checked} спек: `{_rel_posix(self.store_dir)}` vs Оракул `webref_curated.db`"
        )
        md.kv([
            ("Дата", f"`{generated_at}` ({elapsed}s)"),
            ("Замаплено в Оракуле", str(oracle_mapped_specs)),
            ("Спек проверено", str(specs_checked)),
            ("Отсутствует локальных БД (missed)", str(len(missed_local_dbs))),
            ("Незамапленных локальных БД (orphan)", str(len(orphan_local_dbs))),
            ("Оракул", f"`{_rel_posix(self.curated_db)}`"),
        ])
        md.h2(f"1. Сводка по 5 слоям Оракула (сумма по {specs_checked} спекам)")
        md.table(
            layer_summary,
            [
                ("layer", "Слой", "left", None),
                ("oracle_n", "Oracle N", "right", None),
                ("ours_m", "Ours M", "right", None),
                ("matched", "Matched", "right", None),
                ("fn_count", "FN (пропуск)", "right", None),
                ("fp_count", "FP (перебор)", "right", None),
            ],
        )
        md.h2("2. DOM-происхождение лишних юнитов (FP / unmatched)")
        md.table(
            fp_dom_clusters,
            [
                ("layer", "Слой", "left", None),
                ("raw_class", "raw_class", "left", None),
                ("uid_prefix", "uid_prefix", "left", None),
                ("slot_shape", "slots", "left", None),
                ("units_count", "Юнитов", "right", None),
            ],
        )
        md.h2(f"3. Полная матрица ({specs_checked} спек x 5 слоёв)")
        md.table(
            matrix_rows,
            [
                ("spec_id", "spec_id", "left", None),
                ("layer", "layer", "left", None),
                ("oracle_n", "Oracle N", "right", None),
                ("ours_m", "Ours M", "right", None),
                ("matched", "Matched", "right", None),
                ("fn_count", "FN", "right", None),
                ("fp_count", "FP", "right", None),
                ("note", "Детали", "left", None),
            ],
        )
        md_path = md.save()

        total_fn = sum(r["fn_count"] for r in layer_summary)
        total_fp = sum(r["fp_count"] for r in layer_summary)
        audit_status = "ok" if (total_fn == 0 and total_fp == 0 and not missed_local_dbs) else "issues_found"
        tag = "[OK]" if audit_status == "ok" else "[WARN]"
        self.logger.to_both(
            f"{tag} Аудит {specs_checked}/{oracle_mapped_specs} спек завершён за {elapsed}s | "
            f"total_fn={total_fn}, total_fp={total_fp}, missed_dbs={len(missed_local_dbs)}, "
            f"orphan_dbs={len(orphan_local_dbs)} | отчёт: {_rel_posix(md_path)}"
        )

        return {
            "status": audit_status,
            "generated_at": generated_at,
            "file": _rel_posix(md_path),
            "source_file": _rel_posix(self.curated_db),
            "oracle_mapped_specs": oracle_mapped_specs,
            "specs_checked": specs_checked,
            "missed_local_dbs": missed_local_dbs,
            "missed_local_dbs_count": len(missed_local_dbs),
            "orphan_local_dbs": orphan_local_dbs,
            "orphan_local_dbs_count": len(orphan_local_dbs),
            "total_fn": total_fn,
            "total_fp": total_fp,
            "layer_summary": layer_summary,
            "layer_summary_count": len(layer_summary),
            "fp_dom_clusters": fp_dom_clusters,
            "fp_dom_clusters_count": len(fp_dom_clusters),
            "matrix_rows": matrix_rows,
            "matrix_rows_count": len(matrix_rows),
            "fn_missed_samples": fn_missed_samples,
            "fn_missed_samples_count": len(fn_missed_samples),
            "fp_units_detail": fp_units_detail,
            "fp_units_detail_count": len(fp_units_detail),
            "algo_fn_context": algo_fn_context,
            "algo_fn_context_count": len(algo_fn_context),
            "algo_unmatched_detail": algo_unmatched_detail,
            "algo_unmatched_detail_count": len(algo_unmatched_detail),
            "dfns_real_mismatch": dfns_real_mismatch,
            "dfns_real_mismatch_count": len(dfns_real_mismatch),
        }


if __name__ == "__main__":
    AuditEntitiesVsCuratedAutomaton().run()
