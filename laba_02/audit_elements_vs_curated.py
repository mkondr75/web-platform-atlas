#!/usr/bin/env python3
"""
laba_02/audit_elements_vs_curated.py
------------------------------------
Детерминированный BaseAutomaton-аудитор слоя `elements` (webref_curated.db:elements
против локального хранилища db_v2/store/).

Извлекает паспорт каждого элемента (name, href/frag, interface_name, obsolete)
СТРОГО из наших таблиц db_v2/store/ (glossary_en.db + specs/<spec_id>.db:
units(spec_def/idl), slot_anchors, slot_links, slots) без regex и без списывания
у оракула, затем сверяет все 4 измерения с webref_curated.db:elements.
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

from base_automaton import BaseAutomaton


def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(path: str) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(os.path.abspath(path).replace("\\", "/"), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _frag_from_url(url: str) -> str:
    s = (url or "").strip()
    if "#" not in s:
        return ""
    return urllib.parse.unquote(s.split("#", 1)[1].strip())


def _load_glossary_maps(glossary_db: str) -> Tuple[Dict[int, Dict[str, str]], Dict[str, List[Dict[str, Any]]]]:
    """Читает glossary_en.db -> (term_by_id, elements_by_spec)."""
    term_by_id: Dict[int, Dict[str, str]] = {}
    elements_by_spec: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    conn = _open_ro_sqlite(glossary_db)
    try:
        rows = conn.execute(
            """
            SELECT term_id, canonical_key, canonical_term, defining_spec,
                   dfn_type, dfn_for, dfn_slot_id, dfn_chapter
            FROM glossary_en
            """
        )
        for r in rows:
            tid = int(r["term_id"])
            ckey = str(r["canonical_key"] or "")
            cterm = str(r["canonical_term"] or "").strip()
            dspec = str(r["defining_spec"] or "").strip()
            dtype = str(r["dfn_type"] or "").strip().lower()
            dfor = str(r["dfn_for"] or "").strip()
            term_by_id[tid] = {
                "canonical_key": ckey,
                "canonical_term": cterm,
                "defining_spec": dspec,
                "dfn_type": dtype,
                "dfn_for": dfor,
            }
            if dspec and dtype == "element":
                frag = _frag_from_url(ckey)
                if frag:
                    elements_by_spec[dspec].append({
                        "term_id": tid,
                        "frag": frag,
                        "frag_low": frag.lower(),
                        "name": cterm,
                        "dfn_slot_id": str(r["dfn_slot_id"] or ""),
                        "dfn_chapter": str(r["dfn_chapter"] or ""),
                    })
    finally:
        conn.close()
    return term_by_id, elements_by_spec


def _extract_interface_from_sdef(
    sdef_uid: str,
    child_idl_uids: List[str],
    slots_by_uid: Dict[str, List[Dict[str, Any]]],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
) -> Tuple[str, str]:
    """Извлекает DOM-интерфейс элемента из его spec_def (dl.element) через дочерний IDL или слоты 'DOM interface'."""
    for idl_uid in child_idl_uids:
        for sl in slots_by_uid.get(idl_uid, ()):
            for tid, is_dfn in links_by_slot.get(sl["slot_id"], ()):
                if is_dfn != 1:
                    continue
                tinfo = term_by_id.get(tid)
                if tinfo and tinfo["dfn_type"] == "interface" and tinfo["canonical_term"]:
                    return tinfo["canonical_term"], "sdef_child_idl_dfn"

    sdef_slots = slots_by_uid.get(sdef_uid, ())
    in_dom_iface = False
    for sl in sdef_slots:
        role = sl["role"]
        orig_low = sl["orig"].strip().lower()
        if role == "def_term":
            in_dom_iface = "dom interface" in orig_low
            continue
        if not in_dom_iface:
            continue
        for tid, _is_dfn in links_by_slot.get(sl["slot_id"], ()):
            tinfo = term_by_id.get(tid)
            if tinfo and tinfo["dfn_type"] == "interface" and tinfo["canonical_term"]:
                return tinfo["canonical_term"], "sdef_dom_iface_link"
    return "", ""


def _extract_interface_from_refs(
    term_id: int,
    ref_slot_ids: List[str],
    slot_by_id: Dict[str, Dict[str, Any]],
    links_by_slot: Dict[str, List[Tuple[int, int]]],
    term_by_id: Dict[int, Dict[str, str]],
) -> Tuple[str, str]:
    """Для obsolete/без-spec_def элементов ищет интерфейс по входящим ссылкам (в том же слоте, приоритет HTML*Element)."""
    counts: collections.Counter = collections.Counter()
    for sid in ref_slot_ids:
        sl = slot_by_id.get(sid)
        if not sl:
            continue
        for tid, _is_dfn in links_by_slot.get(sid, ()):
            if tid == term_id:
                continue
            tinfo = term_by_id.get(tid)
            if tinfo and tinfo["dfn_type"] == "interface" and tinfo["canonical_term"]:
                counts[tinfo["canonical_term"]] += 1
    if not counts:
        return "", ""
    specific = [c for c in counts if c != "HTMLElement" and c.endswith("Element")]
    pool = specific if specific else list(counts.keys())
    chosen = max(pool, key=lambda c: (counts[c], c))
    return chosen, "ref_slot_iface_link"


def _extract_local_elements(
    spec_db: str,
    spec_elements: List[Dict[str, Any]],
    term_by_id: Dict[int, Dict[str, str]],
) -> Dict[str, Dict[str, Any]]:
    """Строит карту frag_low -> паспорт элемента строго из spec_core.db + glossary_en."""
    conn = _open_ro_sqlite(spec_db)
    try:
        anchors: Dict[int, str] = {
            int(r["anchor_id"]): _frag_from_url(str(r["anchor_url"] or ""))
            for r in conn.execute("SELECT anchor_id, anchor_url FROM anchors")
        }
        units_all: Dict[str, Dict[str, Any]] = {
            str(r["unit_id"]): dict(r)
            for r in conn.execute(
                "SELECT unit_id, parent_unit_id, entity_type, raw_class, chapter, anchor_id FROM units"
            )
        }
        child_idl_by_parent: Dict[str, List[str]] = collections.defaultdict(list)
        sdef_by_frag_low: Dict[str, str] = {}
        for uid, u in units_all.items():
            puid = str(u["parent_unit_id"] or "")
            etype = str(u["entity_type"])
            if puid and etype == "idl":
                child_idl_by_parent[puid].append(uid)
            if etype == "spec_def" and str(u["raw_class"]) == "element":
                aid = int(u["anchor_id"] or 0)
                if aid:
                    frag = anchors.get(aid, "")
                    if frag:
                        sdef_by_frag_low.setdefault(frag.lower(), uid)

        for r in conn.execute("SELECT anchor_id, unit_id FROM slot_anchors WHERE unit_id != ''"):
            uid = str(r["unit_id"])
            u = units_all.get(uid)
            if not u or str(u["entity_type"]) != "spec_def" or str(u["raw_class"]) != "element":
                continue
            frag = anchors.get(int(r["anchor_id"]), "")
            if frag:
                sdef_by_frag_low.setdefault(frag.lower(), uid)

        slot_by_id: Dict[str, Dict[str, Any]] = {}
        slots_by_uid: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
        for r in conn.execute("SELECT slot_id, slot_ord, chapter, role, unit_id, orig FROM slots ORDER BY slot_ord"):
            sid = str(r["slot_id"])
            uid = str(r["unit_id"] or "")
            rec = {
                "slot_id": sid,
                "slot_ord": int(r["slot_ord"]),
                "chapter": str(r["chapter"]),
                "role": str(r["role"] or ""),
                "unit_id": uid,
                "orig": str(r["orig"] or ""),
            }
            slot_by_id[sid] = rec
            if uid:
                slots_by_uid[uid].append(rec)

        links_by_slot: Dict[str, List[Tuple[int, int]]] = collections.defaultdict(list)
        ref_slots_by_tid: Dict[int, List[str]] = collections.defaultdict(list)
        for r in conn.execute("SELECT slot_id, term_id, is_dfn FROM slot_links WHERE term_id != 0"):
            sid = str(r["slot_id"])
            tid = int(r["term_id"])
            is_dfn = int(r["is_dfn"] or 0)
            links_by_slot[sid].append((tid, is_dfn))
            if is_dfn == 0:
                ref_slots_by_tid[tid].append(sid)
    finally:
        conn.close()

    result: Dict[str, Dict[str, Any]] = {}
    for el in spec_elements:
        f_low = el["frag_low"]
        sdef_uid = sdef_by_frag_low.get(f_low, "")
        obsolete = 0 if sdef_uid else 1
        iface_name = ""
        iface_source = ""
        if sdef_uid:
            iface_name, iface_source = _extract_interface_from_sdef(
                sdef_uid,
                child_idl_by_parent.get(sdef_uid, []),
                slots_by_uid,
                links_by_slot,
                term_by_id,
            )
        if not iface_name:
            iface_name, iface_source = _extract_interface_from_refs(
                el["term_id"],
                ref_slots_by_tid.get(el["term_id"], []),
                slot_by_id,
                links_by_slot,
                term_by_id,
            )
        result[f_low] = {
            "frag": el["frag"],
            "name": el["name"],
            "obsolete": obsolete,
            "sdef_unit_id": sdef_uid,
            "interface_name": iface_name,
            "interface_source": iface_source,
            "chapter": el["dfn_chapter"],
            "slot_id": el["dfn_slot_id"],
        }
    return result


class AuditElementsVsCuratedAutomaton(BaseAutomaton):
    NAME = "audit_elements_vs_curated"
    DESCRIPTION = "Детерминированный аудит слоя elements (name, href, interface_name, obsolete) в db_v2/store/ против webref_curated.db"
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
            "--spec-ids",
            default="",
            help="Опциональный фильтр spec_id через запятую",
        )

    def validate_inputs(self) -> None:
        self.curated_db = self.fail_fast_file(self.args.curated_db, "webref_curated.db")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.glossary_db = self.fail_fast_file(os.path.join(self.store_dir, "glossary_en.db"), "glossary_en.db")
        self.specs_dir = self.fail_fast_dir(os.path.join(self.store_dir, "specs"), "db_v2/store/specs")

    def process(self) -> Dict[str, Any]:
        self.logger.to_both(f"[*] Аудит слоя elements: {self.store_dir} vs {self.curated_db}")
        term_by_id, elements_by_spec = _load_glossary_maps(self.glossary_db)

        spec_filter: Set[str] = {s.strip() for s in str(self.args.spec_ids or "").split(",") if s.strip()}
        wr_conn = _open_ro_sqlite(self.curated_db)
        try:
            mapped_specs = [
                (str(r["shortname"]), str(r["spec_id"]))
                for r in wr_conn.execute(
                    "SELECT shortname, spec_id FROM specs WHERE spec_id != '' ORDER BY spec_id"
                )
            ]
            oracle_by_short: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
            for r in wr_conn.execute(
                "SELECT shortname, name, interface_name, href, obsolete FROM elements ORDER BY shortname, name"
            ):
                oracle_by_short[str(r["shortname"])].append({
                    "name": str(r["name"] or "").strip(),
                    "interface_name": str(r["interface_name"] or "").strip(),
                    "href": str(r["href"] or "").strip(),
                    "frag": _frag_from_url(str(r["href"] or "")),
                    "obsolete": int(r["obsolete"] or 0),
                })
        finally:
            wr_conn.close()

        spec_matrix: List[Dict[str, Any]] = []
        element_rows: List[Dict[str, Any]] = []
        fn_missed_elements: List[Dict[str, Any]] = []
        fp_extra_elements: List[Dict[str, Any]] = []
        obsolete_mismatches: List[Dict[str, Any]] = []
        interface_mismatches: List[Dict[str, Any]] = []

        oracle_total = 0
        ours_total = 0
        matched_total = 0
        obsolete_matched_total = 0
        iface_checked_total = 0
        iface_matched_total = 0

        for shortname, spec_id in mapped_specs:
            if spec_filter and spec_id not in spec_filter:
                continue
            spec_db = os.path.join(self.specs_dir, f"{spec_id}.db")
            if not os.path.isfile(spec_db):
                continue

            wr_elems = oracle_by_short.get(shortname, [])
            ours_raw = elements_by_spec.get(spec_id, [])
            if not wr_elems and not ours_raw:
                continue

            ours_map = _extract_local_elements(spec_db, ours_raw, term_by_id)
            wr_by_frag_low: Dict[str, Dict[str, Any]] = {}
            for we in wr_elems:
                fl = we["frag"].lower()
                if fl:
                    wr_by_frag_low[fl] = we

            sp_matched = 0
            sp_fn = 0
            sp_fp = 0
            sp_obs_ok = 0
            sp_iface_checked = 0
            sp_iface_ok = 0

            for fl, we in sorted(wr_by_frag_low.items()):
                oracle_total += 1
                oe = ours_map.get(fl)
                if oe is None:
                    sp_fn += 1
                    fn_missed_elements.append({
                        "spec_id": spec_id,
                        "shortname": shortname,
                        "name": we["name"],
                        "frag": we["frag"],
                        "oracle_interface": we["interface_name"],
                        "oracle_obsolete": we["obsolete"],
                    })
                    continue

                sp_matched += 1
                matched_total += 1
                obs_ok = int(oe["obsolete"]) == int(we["obsolete"])
                if obs_ok:
                    sp_obs_ok += 1
                    obsolete_matched_total += 1
                else:
                    obsolete_mismatches.append({
                        "spec_id": spec_id,
                        "name": we["name"],
                        "frag": we["frag"],
                        "oracle_obsolete": we["obsolete"],
                        "ours_obsolete": oe["obsolete"],
                        "sdef_unit_id": oe["sdef_unit_id"],
                    })

                iface_ok = True
                if we["interface_name"]:
                    sp_iface_checked += 1
                    iface_checked_total += 1
                    iface_ok = oe["interface_name"] == we["interface_name"]
                    if iface_ok:
                        sp_iface_ok += 1
                        iface_matched_total += 1
                    else:
                        interface_mismatches.append({
                            "spec_id": spec_id,
                            "name": we["name"],
                            "frag": we["frag"],
                            "oracle_obsolete": we["obsolete"],
                            "oracle_interface": we["interface_name"],
                            "ours_interface": oe["interface_name"],
                            "ours_source": oe["interface_source"],
                            "sdef_unit_id": oe["sdef_unit_id"],
                            "chapter": oe["chapter"],
                        })

                element_rows.append({
                    "spec_id": spec_id,
                    "name": we["name"],
                    "frag": we["frag"],
                    "oracle_obsolete": we["obsolete"],
                    "ours_obsolete": oe["obsolete"],
                    "oracle_interface": we["interface_name"],
                    "ours_interface": oe["interface_name"],
                    "ours_source": oe["interface_source"],
                    "sdef_unit_id": oe["sdef_unit_id"],
                    "status": "ok" if (obs_ok and iface_ok) else "mismatch",
                })

            for fl, oe in sorted(ours_map.items()):
                ours_total += 1
                if fl not in wr_by_frag_low:
                    sp_fp += 1
                    fp_extra_elements.append({
                        "spec_id": spec_id,
                        "name": oe["name"],
                        "frag": oe["frag"],
                        "ours_obsolete": oe["obsolete"],
                        "ours_interface": oe["interface_name"],
                        "sdef_unit_id": oe["sdef_unit_id"],
                        "chapter": oe["chapter"],
                    })

            spec_matrix.append({
                "spec_id": spec_id,
                "shortname": shortname,
                "oracle_n": len(wr_by_frag_low),
                "ours_m": len(ours_map),
                "matched": sp_matched,
                "fn_count": sp_fn,
                "fp_count": sp_fp,
                "obsolete_matched": sp_obs_ok,
                "iface_checked": sp_iface_checked,
                "iface_matched": sp_iface_ok,
            })

        md = self.create_markdown_report("Audit: elements (db_v2/store vs webref_curated.db)")
        md.kv([
            ("Oracle elements", str(oracle_total)),
            ("Ours elements", str(ours_total)),
            ("Matched elements", f"{matched_total} / {oracle_total}"),
            ("FN missed", str(len(fn_missed_elements))),
            ("FP extra", str(len(fp_extra_elements))),
            ("Obsolete matched", f"{obsolete_matched_total} / {matched_total}"),
            ("Interface matched", f"{iface_matched_total} / {iface_checked_total}"),
        ])
        md.h2("Per-Spec Matrix")
        md.table(
            spec_matrix,
            [
                ("spec_id", "Spec", "left", None),
                ("oracle_n", "Oracle", "right", None),
                ("ours_m", "Ours", "right", None),
                ("matched", "Matched", "right", None),
                ("fn_count", "FN", "right", None),
                ("fp_count", "FP", "right", None),
                ("obsolete_matched", "Obs OK", "right", None),
                ("iface_matched", "Iface OK", "right", None),
                ("iface_checked", "Iface N", "right", None),
            ],
        )
        if interface_mismatches:
            md.h2(f"Interface Mismatches ({len(interface_mismatches)})")
            md.table(
                interface_mismatches,
                [
                    ("spec_id", "Spec", "left", None),
                    ("name", "Element", "left", None),
                    ("oracle_obsolete", "Obs", "right", None),
                    ("oracle_interface", "Oracle Iface", "left", None),
                    ("ours_interface", "Ours Iface", "left", None),
                    ("ours_source", "Source", "left", None),
                    ("chapter", "Ch", "left", None),
                ],
            )
        md_path = md.save()

        self.logger.to_both(
            f"[+] elements: matched={matched_total}/{oracle_total} (FN={len(fn_missed_elements)}, FP={len(fp_extra_elements)}) | "
            f"obsolete={obsolete_matched_total}/{matched_total} | "
            f"interface={iface_matched_total}/{iface_checked_total}"
        )
        self.logger.to_both(f"[+] Отчёт: {_rel_posix(md_path)}")

        return {
            "status": "ok",
            "file": _rel_posix(md_path),
            "source_file": _rel_posix(self.curated_db),
            "oracle_elements_total": oracle_total,
            "ours_elements_total": ours_total,
            "matched_elements_total": matched_total,
            "obsolete_matched_total": obsolete_matched_total,
            "iface_checked_total": iface_checked_total,
            "iface_matched_total": iface_matched_total,
            "spec_matrix_count": len(spec_matrix),
            "spec_matrix": spec_matrix,
            "element_rows_count": len(element_rows),
            "element_rows": element_rows,
            "fn_missed_elements_count": len(fn_missed_elements),
            "fn_missed_elements": fn_missed_elements,
            "fp_extra_elements_count": len(fp_extra_elements),
            "fp_extra_elements": fp_extra_elements,
            "obsolete_mismatches_count": len(obsolete_mismatches),
            "obsolete_mismatches": obsolete_mismatches,
            "interface_mismatches_count": len(interface_mismatches),
            "interface_mismatches": interface_mismatches,
        }


if __name__ == "__main__":
    AuditElementsVsCuratedAutomaton().run()
