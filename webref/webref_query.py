#!/usr/bin/env python3
"""
webref/webref_query.py — Read-only SQL query engine поверх webref/webref_graph.db
со сквозным мостом в db_v2/store/specs/<spec_id>.db (откат на chapter, slot_id,
unit_id, html_line_start/end и bs_line_start/end).

Используется:
  1. Напрямую из MCP-слоя (тул `atlas_webref_query`).
  2. Как быстрый CLI для локальной проверки:
     python webref/webref_query.py --mode dfn -q "StructuredSerialize"
     python webref/webref_query.py --mode idl -q "Element"
     python webref/webref_query.py --mode css -q "grid-template-columns"
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from typing import Any, Dict, List, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
DEFAULT_CURATED_DB = os.path.join(_SCRIPT_DIR, "webref_curated.db")
DEFAULT_WEBREF_DB = os.path.join(_SCRIPT_DIR, "webref_graph.db")
DEFAULT_STORE_V2 = os.path.join(_ROOT_DIR, "db_v2", "store")

VALID_MODES = ("dfn", "idl", "idl_name", "css", "events", "elements", "refs", "backrefs", "headings")


def _open_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _make_fts_query(raw: str) -> str:
    """Экранирует произвольный запрос для безопасного FTS5 MATCH (с поддержкой дефисов и ::)."""
    tokens = [t for t in re.split(r"\s+", (raw or "").strip()) if t]
    if not tokens:
        return ""
    escaped = ['"' + t.replace('"', '""') + '"' for t in tokens]
    return " ".join(escaped)


def _lookup_local_anchor_loc(
    store_dir: str,
    spec_id: str,
    frag: str,
    conn_cache: Dict[str, Optional[sqlite3.Connection]],
) -> Optional[Dict[str, Any]]:
    """
    Ищет привязку якоря #frag в db_v2/store/specs/<spec_id>.db:
    возвращает chapter, slot_id, unit_id, html_line_start/end, bs_line_start/end.
    """
    if not spec_id or not frag:
        return None
    if spec_id not in conn_cache:
        spec_db = os.path.join(store_dir, "specs", f"{spec_id}.db")
        conn_cache[spec_id] = _open_ro(spec_db) if os.path.isfile(spec_db) else None
    sconn = conn_cache[spec_id]
    if sconn is None:
        return None

    # 1. Точный поиск через anchors -> slot_anchors -> slots -> chapters
    row = sconn.execute(
        """
        SELECT sa.slot_id, sa.unit_id, s.chapter, s.line_start AS slot_line_start,
               s.line_end AS slot_line_end,
               c.section_number, c.title AS chapter_title,
               c.html_line_start, c.html_line_end, c.bs_line_start, c.bs_line_end
        FROM anchors a
        JOIN slot_anchors sa ON sa.anchor_id = a.anchor_id
        JOIN slots s ON s.slot_id = sa.slot_id
        JOIN chapters c ON c.chapter = s.chapter
        WHERE a.anchor_url = ? OR a.anchor_url LIKE ?
        LIMIT 1
        """,
        (f"#{frag}", f"%#{frag}"),
    ).fetchone()
    if row is not None:
        return {
            "spec_id": spec_id,
            "match_layer": "slot_anchors",
            "chapter": str(row["chapter"]),
            "section_number": str(row["section_number"]),
            "chapter_title": str(row["chapter_title"]),
            "slot_id": str(row["slot_id"]),
            "unit_id": str(row["unit_id"]),
            "slot_line_start": int(row["slot_line_start"]),
            "slot_line_end": int(row["slot_line_end"]),
            "html_line_start": int(row["html_line_start"]),
            "html_line_end": int(row["html_line_end"]),
            "bs_line_start": int(row["bs_line_start"]),
            "bs_line_end": int(row["bs_line_end"]),
        }

    # 2. Fallback: поиск по chapters.semantic_id / anchor_url
    crow = sconn.execute(
        """
        SELECT chapter, section_number, title AS chapter_title,
               html_line_start, html_line_end, bs_line_start, bs_line_end
        FROM chapters
        WHERE semantic_id = ? OR anchor_url = ? OR anchor_url LIKE ?
        LIMIT 1
        """,
        (frag, f"#{frag}", f"%#{frag}"),
    ).fetchone()
    if crow is not None:
        return {
            "spec_id": spec_id,
            "match_layer": "chapters",
            "chapter": str(crow["chapter"]),
            "section_number": str(crow["section_number"]),
            "chapter_title": str(crow["chapter_title"]),
            "slot_id": "",
            "unit_id": "",
            "slot_line_start": 0,
            "slot_line_end": 0,
            "html_line_start": int(crow["html_line_start"]),
            "html_line_end": int(crow["html_line_end"]),
            "bs_line_start": int(crow["bs_line_start"]),
            "bs_line_end": int(crow["bs_line_end"]),
        }
    return None


def _fmt_local_loc(loc: Optional[Dict[str, Any]]) -> str:
    if not loc:
        return "-"
    parts = [f"`{loc['spec_id']}:{loc['chapter']}`"]
    if loc["slot_id"]:
        parts.append(f"slot=`{loc['slot_id']}` (L{loc['slot_line_start']}-{loc['slot_line_end']})")
    if loc["unit_id"]:
        parts.append(f"unit=`{loc['unit_id']}`")
    if loc["bs_line_start"] or loc["bs_line_end"]:
        parts.append(f"bs:L{loc['bs_line_start']}-{loc['bs_line_end']}")
    elif loc["html_line_start"] or loc["html_line_end"]:
        parts.append(f"html:L{loc['html_line_start']}-{loc['html_line_end']}")
    return " ".join(parts)


def _query_dfn(
    conn: sqlite3.Connection,
    store_dir: str,
    q: str,
    spec: str,
    dfn_type: str,
    dfn_for: str,
    limit: int,
) -> Dict[str, Any]:
    conds: List[str] = []
    params: List[Any] = []
    use_fts = False

    q_clean = (q or "").strip()
    if q_clean:
        fts_q = _make_fts_query(q_clean)
        if fts_q:
            use_fts = True
            params.append(fts_q)

    if spec:
        conds.append("(s.shortname = ? OR s.spec_id = ?)")
        params.extend([spec, spec])
    if dfn_type:
        conds.append("d.dfn_type = ?")
        params.append(dfn_type)
    if dfn_for:
        conds.append("LOWER(d.dfn_for) LIKE LOWER(?)")
        params.append(f"%{dfn_for}%")

    where_sql = (" AND " + " AND ".join(conds)) if conds else ""
    if use_fts:
        sql = f"""
            SELECT d.shortname, s.spec_id, d.dfn_id, d.href, d.dfn_type, d.dfn_for,
                   d.linking_text, d.access, d.informative, d.defined_in, d.heading_id
            FROM dfns_fts f
            JOIN dfns d ON d.dfn_rowid = f.rowid
            JOIN specs s ON s.shortname = d.shortname
            WHERE dfns_fts MATCH ? {where_sql}
            ORDER BY
                (CASE WHEN LOWER(d.dfn_id) = LOWER(?) THEN 0
                      WHEN LOWER(d.linking_text) = LOWER(?) THEN 1
                      WHEN s.spec_id != '' THEN 2 ELSE 3 END),
                bm25(dfns_fts)
            LIMIT ?
        """
        params.extend([q_clean, q_clean, limit])
    else:
        sql = f"""
            SELECT d.shortname, s.spec_id, d.dfn_id, d.href, d.dfn_type, d.dfn_for,
                   d.linking_text, d.access, d.informative, d.defined_in, d.heading_id
            FROM dfns d
            JOIN specs s ON s.shortname = d.shortname
            WHERE 1=1 {where_sql}
            ORDER BY (CASE WHEN s.spec_id != '' THEN 0 ELSE 1 END), d.shortname, d.dfn_id
            LIMIT ?
        """
        params.append(limit)

    rows = conn.execute(sql, params).fetchall()
    conn_cache: Dict[str, Optional[sqlite3.Connection]] = {}
    items: List[Dict[str, Any]] = []
    try:
        for r in rows:
            sid = str(r["spec_id"] or "")
            did = str(r["dfn_id"] or "")
            loc = _lookup_local_anchor_loc(store_dir, sid, did, conn_cache) if sid else None
            items.append({
                "shortname": str(r["shortname"]),
                "spec_id": sid,
                "dfn_id": did,
                "dfn_type": str(r["dfn_type"]),
                "dfn_for": str(r["dfn_for"]),
                "linking_text": str(r["linking_text"]),
                "access": str(r["access"]),
                "informative": int(r["informative"]),
                "href": str(r["href"]),
                "local_anchor": loc,
            })
    finally:
        for c in conn_cache.values():
            if c is not None:
                c.close()

    return {"mode": "dfn", "query": q_clean, "count": len(items), "items": items}


def _query_idl(conn: sqlite3.Connection, q: str, spec: str, limit: int) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    conds: List[str] = []
    params: List[Any] = []
    if q_clean:
        conds.append("(LOWER(i.name) = LOWER(?) OR LOWER(i.inherits) = LOWER(?) OR LOWER(i.name) LIKE LOWER(?))")
        params.extend([q_clean, q_clean, f"%{q_clean}%"])
    if spec:
        conds.append("(s.shortname = ? OR s.spec_id = ?)")
        params.extend([spec, spec])

    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = f"""
        SELECT i.shortname, s.spec_id, i.name, i.kind, i.inherits, i.body_idl
        FROM idl_decls i
        JOIN specs s ON s.shortname = i.shortname
        {where_sql}
        ORDER BY
            (CASE WHEN LOWER(i.name) = LOWER(?) THEN 0 ELSE 1 END),
            (CASE WHEN i.kind = 'interface' THEN 0
                  WHEN i.kind = 'partial interface' THEN 1
                  WHEN i.kind = 'includes' THEN 2 ELSE 3 END),
            i.shortname
        LIMIT ?
    """
    params.extend([q_clean, limit])
    rows = conn.execute(sql, params).fetchall()
    items = [
        {
            "shortname": str(r["shortname"]),
            "spec_id": str(r["spec_id"] or ""),
            "name": str(r["name"]),
            "kind": str(r["kind"]),
            "inherits": str(r["inherits"]),
            "body_idl": str(r["body_idl"]),
        }
        for r in rows
    ]
    return {"mode": "idl", "query": q_clean, "count": len(items), "items": items}

def _query_idl_name(conn: sqlite3.Connection, q: str, limit: int) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    conds: List[str] = []
    params: List[Any] = []
    if q_clean:
        conds.append("(LOWER(name) = LOWER(?) OR LOWER(inherits_name) = LOWER(?) OR LOWER(name) LIKE LOWER(?))")
        params.extend([q_clean, q_clean, f"%{q_clean}%"])
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = f"""
        SELECT name, kind, defined_spec_title, defined_spec_url, defined_href, defined_fragment,
               inherits_name, includes_json, extended_count, extended_json
        FROM idl_names
        {where_sql}
        ORDER BY (CASE WHEN LOWER(name) = LOWER(?) THEN 0 ELSE 1 END), extended_count DESC, name
        LIMIT ?
    """
    params.extend([q_clean, limit])
    rows = conn.execute(sql, params).fetchall()
    items = [
        {
            "name": str(r["name"]),
            "kind": str(r["kind"]),
            "defined_spec_title": str(r["defined_spec_title"]),
            "defined_spec_url": str(r["defined_spec_url"]),
            "defined_href": str(r["defined_href"]),
            "defined_fragment": str(r["defined_fragment"]),
            "inherits_name": str(r["inherits_name"]),
            "includes": json.loads(str(r["includes_json"] or "[]")),
            "extended_count": int(r["extended_count"]),
            "extended": json.loads(str(r["extended_json"] or "[]")),
        }
        for r in rows
    ]
    return {"mode": "idl_name", "query": q_clean, "count": len(items), "items": items}


def _query_backrefs(conn: sqlite3.Connection, q: str, spec: str, limit: int) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    conds: List[str] = []
    params: List[Any] = []
    if q_clean:
        conds.append("(LOWER(b.dfn_id) = LOWER(?) OR LOWER(b.linking_text) LIKE LOWER(?) OR LOWER(b.source_shortname) = LOWER(?))")
        params.extend([q_clean, f"%{q_clean}%", q_clean])
    if spec:
        conds.append("(b.target_shortname = ? OR s.spec_id = ?)")
        params.extend([spec, spec])
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = f"""
        SELECT b.target_shortname, s.spec_id, b.dfn_id, b.dfn_type, b.dfn_for, b.linking_text,
               b.source_shortname, b.source_title, b.source_url
        FROM backrefs b
        JOIN specs s ON s.shortname = b.target_shortname
        {where_sql}
        ORDER BY b.target_shortname, b.dfn_id, b.source_shortname
        LIMIT ?
    """
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    items = [
        {
            "target_shortname": str(r["target_shortname"]),
            "spec_id": str(r["spec_id"] or ""),
            "dfn_id": str(r["dfn_id"]),
            "dfn_type": str(r["dfn_type"]),
            "dfn_for": str(r["dfn_for"]),
            "linking_text": str(r["linking_text"]),
            "source_shortname": str(r["source_shortname"]),
            "source_title": str(r["source_title"]),
            "source_url": str(r["source_url"]),
        }
        for r in rows
    ]
    return {"mode": "backrefs", "query": q_clean, "count": len(items), "items": items}


def _query_css(conn: sqlite3.Connection, q: str, spec: str, limit: int) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    conds: List[str] = []
    params: List[Any] = []
    if q_clean:
        conds.append("(LOWER(c.name) = LOWER(?) OR LOWER(c.name) LIKE LOWER(?))")
        params.extend([q_clean, f"%{q_clean}%"])
    if spec:
        conds.append("(c.shortname = ? OR c.css_file LIKE ?)")
        params.extend([spec, f"%{spec}%"])
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = f"""
        SELECT c.css_file, c.shortname, c.item_kind, c.name, c.href,
               c.syntax, c.initial, c.inherited, c.applies_to, c.computed_value, c.animation_type
        FROM css_items c
        {where_sql}
        ORDER BY (CASE WHEN LOWER(c.name) = LOWER(?) THEN 0 ELSE 1 END), c.item_kind, c.name
        LIMIT ?
    """
    params.extend([q_clean, limit])
    rows = conn.execute(sql, params).fetchall()
    items = [dict(r) for r in rows]
    return {"mode": "css", "query": q_clean, "count": len(items), "items": items}


def _query_events(conn: sqlite3.Connection, q: str, spec: str, limit: int) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    conds: List[str] = []
    params: List[Any] = []
    if q_clean:
        conds.append("(LOWER(e.event_type) LIKE LOWER(?) OR LOWER(e.interface_name) LIKE LOWER(?) OR LOWER(e.targets_json) LIKE LOWER(?))")
        params.extend([f"%{q_clean}%", f"%{q_clean}%", f"%{q_clean}%"])
    if spec:
        conds.append("(s.shortname = ? OR s.spec_id = ?)")
        params.extend([spec, spec])
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = f"""
        SELECT e.shortname, s.spec_id, e.event_type, e.interface_name, e.href,
               e.bubbles, e.cancelable, e.targets_json
        FROM events e
        JOIN specs s ON s.shortname = e.shortname
        {where_sql}
        ORDER BY (CASE WHEN LOWER(e.event_type) = LOWER(?) THEN 0 ELSE 1 END), e.event_type
        LIMIT ?
    """
    params.extend([q_clean, limit])
    rows = conn.execute(sql, params).fetchall()
    items = [dict(r) for r in rows]
    return {"mode": "events", "query": q_clean, "count": len(items), "items": items}


def _query_elements(conn: sqlite3.Connection, q: str, spec: str, limit: int) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    conds: List[str] = []
    params: List[Any] = []
    if q_clean:
        conds.append("(LOWER(e.name) = LOWER(?) OR LOWER(e.name) LIKE LOWER(?) OR LOWER(e.interface_name) LIKE LOWER(?))")
        params.extend([q_clean, f"%{q_clean}%", f"%{q_clean}%"])
    if spec:
        conds.append("(s.shortname = ? OR s.spec_id = ?)")
        params.extend([spec, spec])
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = f"""
        SELECT e.shortname, s.spec_id, e.name, e.interface_name, e.href, e.obsolete
        FROM elements e
        JOIN specs s ON s.shortname = e.shortname
        {where_sql}
        ORDER BY (CASE WHEN LOWER(e.name) = LOWER(?) THEN 0 ELSE 1 END), e.name
        LIMIT ?
    """
    params.extend([q_clean, limit])
    rows = conn.execute(sql, params).fetchall()
    items = [dict(r) for r in rows]
    return {"mode": "elements", "query": q_clean, "count": len(items), "items": items}


def _query_refs(conn: sqlite3.Connection, q: str, limit: int) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    # Разрешаем spec_id -> shortname если передали наш spec_id
    srow = conn.execute(
        "SELECT shortname, spec_id, title FROM specs WHERE shortname = ? OR spec_id = ? LIMIT 1",
        (q_clean, q_clean),
    ).fetchone()
    target_sn = str(srow["shortname"]) if srow else q_clean

    outgoing = [
        dict(r)
        for r in conn.execute(
            """
            SELECT ref_name, ref_kind, ref_url
            FROM spec_refs
            WHERE shortname = ?
            ORDER BY ref_kind DESC, ref_name
            LIMIT ?
            """,
            (target_sn, limit),
        ).fetchall()
    ]
    incoming = [
        dict(r)
        for r in conn.execute(
            """
            SELECT r.shortname AS citing_shortname, s.spec_id AS citing_spec_id, r.ref_kind
            FROM spec_refs r
            JOIN specs s ON s.shortname = r.shortname
            WHERE LOWER(r.ref_name) = LOWER(?)
            ORDER BY (CASE WHEN s.spec_id != '' THEN 0 ELSE 1 END), r.ref_kind DESC, r.shortname
            LIMIT ?
            """,
            (target_sn, limit),
        ).fetchall()
    ]
    return {
        "mode": "refs",
        "query": q_clean,
        "shortname": target_sn,
        "outgoing_count": len(outgoing),
        "incoming_count": len(incoming),
        "outgoing": outgoing,
        "incoming": incoming,
    }


def _query_headings(
    conn: sqlite3.Connection,
    store_dir: str,
    q: str,
    spec: str,
    limit: int,
) -> Dict[str, Any]:
    q_clean = (q or "").strip()
    conds: List[str] = []
    params: List[Any] = []
    if q_clean:
        conds.append("(LOWER(h.heading_id) = LOWER(?) OR LOWER(h.title) LIKE LOWER(?) OR LOWER(h.alternate_ids_json) LIKE LOWER(?))")
        params.extend([q_clean, f"%{q_clean}%", f"%{q_clean}%"])
    if spec:
        conds.append("(s.shortname = ? OR s.spec_id = ?)")
        params.extend([spec, spec])
    where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
    sql = f"""
        SELECT h.shortname, s.spec_id, h.heading_id, h.title, h.number, h.level, h.href, h.alternate_ids_json
        FROM headings h
        JOIN specs s ON s.shortname = h.shortname
        {where_sql}
        ORDER BY (CASE WHEN LOWER(h.heading_id) = LOWER(?) THEN 0 ELSE 1 END),
                 (CASE WHEN s.spec_id != '' THEN 0 ELSE 1 END),
                 h.shortname, h.id
        LIMIT ?
    """
    params.extend([q_clean, limit])
    rows = conn.execute(sql, params).fetchall()
    conn_cache: Dict[str, Optional[sqlite3.Connection]] = {}
    items: List[Dict[str, Any]] = []
    try:
        for r in rows:
            sid = str(r["spec_id"] or "")
            hid = str(r["heading_id"] or "")
            loc = _lookup_local_anchor_loc(store_dir, sid, hid, conn_cache) if sid else None
            items.append({
                "shortname": str(r["shortname"]),
                "spec_id": sid,
                "heading_id": hid,
                "number": str(r["number"]),
                "level": int(r["level"]),
                "title": str(r["title"]),
                "href": str(r["href"]),
                "alternate_ids_json": str(r["alternate_ids_json"]),
                "local_anchor": loc,
            })
    finally:
        for c in conn_cache.values():
            if c is not None:
                c.close()

    return {"mode": "headings", "query": q_clean, "count": len(items), "items": items}


def _render_markdown(res: Dict[str, Any]) -> str:
    mode = res["mode"]
    lines: List[str] = [f"# WebRef Graph Query (`mode={mode}`, `q={res.get('query', '')}`)"]

    if mode == "dfn":
        lines.append(f"Matched: **{res['count']}**")
        lines.append("")
        lines.append("| Spec (`shortname`) | `dfn_id` | Type | `for` | Linking Text | Local Atlas (`html`/`bs` lines) |")
        lines.append("|---|---|---|---|---|---|")
        for it in res["items"]:
            sp = f"`{it['shortname']}`" + (f" (`{it['spec_id']}`)" if it["spec_id"] else "")
            lt = it["linking_text"].replace("|", "\\|")
            lines.append(
                f"| {sp} | `#{it['dfn_id']}` | `{it['dfn_type']}` | `{it['dfn_for']}` | {lt} | {_fmt_local_loc(it['local_anchor'])} |"
            )
        return "\n".join(lines) + "\n"

    if mode == "idl":
        lines.append(f"Matched declarations: **{res['count']}**")
        for it in res["items"]:
            sp = f"`{it['shortname']}`" + (f" / `{it['spec_id']}`" if it["spec_id"] else "")
            inh = f" : `{it['inherits']}`" if it["inherits"] else ""
            lines.append("")
            lines.append(f"### `{it['kind']} {it['name']}`{inh} — {sp}")
            lines.append("```webidl")
            lines.append(it["body_idl"])
            lines.append("```")
        return "\n".join(lines) + "\n"

    if mode == "css":
        lines.append(f"Matched CSS items: **{res['count']}**")
        lines.append("")
        lines.append("| Spec | Kind | Name | Syntax | Initial | Inherited | Applies To |")
        lines.append("|---|---|---|---|---|---|---|")
        for it in res["items"]:
            syn = str(it["syntax"]).replace("|", "\\|")
            ini = str(it["initial"]).replace("|", "\\|")
            app = str(it["applies_to"]).replace("|", "\\|")
            lines.append(
                f"| `{it['shortname']}` | `{it['item_kind']}` | `{it['name']}` | `{syn}` | `{ini}` | `{it['inherited']}` | {app} |"
            )
        return "\n".join(lines) + "\n"

    if mode == "events":
        lines.append(f"Matched events: **{res['count']}**")
        lines.append("")
        lines.append("| Spec | Event | Interface | Bubbles | Cancelable | Targets |")
        lines.append("|---|---|---|---|---|---|")
        for it in res["items"]:
            lines.append(
                f"| `{it['shortname']}` | `{it['event_type']}` | `{it['interface_name']}` | `{it['bubbles']}` | `{it['cancelable']}` | `{it['targets_json']}` |"
            )
        return "\n".join(lines) + "\n"

    if mode == "elements":
        lines.append(f"Matched elements: **{res['count']}**")
        lines.append("")
        lines.append("| Spec | Element | Interface | Obsolete | URL |")
        lines.append("|---|---|---|---:|---|")
        for it in res["items"]:
            lines.append(
                f"| `{it['shortname']}` | `<{it['name']}>` | `{it['interface_name']}` | {it['obsolete']} | {it['href']} |"
            )
        return "\n".join(lines) + "\n"

    if mode == "refs":
        lines.append(f"Spec: `{res['shortname']}` | Outgoing: **{res['outgoing_count']}** | Incoming: **{res['incoming_count']}**")
        lines.append("")
        lines.append("## Outgoing References")
        lines.append("| Ref Name | Kind | URL |")
        lines.append("|---|---|---|")
        for it in res["outgoing"]:
            lines.append(f"| `{it['ref_name']}` | `{it['ref_kind']}` | {it['ref_url']} |")
        lines.append("")
        lines.append("## Incoming Citations")
        lines.append("| Citing Spec | Local `spec_id` | Kind |")
        lines.append("|---|---|---|")
        for it in res["incoming"]:
            sid = f"`{it['citing_spec_id']}`" if it["citing_spec_id"] else "-"
            lines.append(f"| `{it['citing_shortname']}` | {sid} | `{it['ref_kind']}` |")
        return "\n".join(lines) + "\n"

    if mode == "headings":
        lines.append(f"Matched headings: **{res['count']}**")
        lines.append("")
        lines.append("| Spec | # | Heading | `id` | Local Atlas (`html`/`bs` lines) |")
        lines.append("|---|---|---|---|---|")
        for it in res["items"]:
            sp = f"`{it['shortname']}`" + (f" (`{it['spec_id']}`)" if it["spec_id"] else "")
            lines.append(
                f"| {sp} | `{it['number']}` | {it['title']} | `#{it['heading_id']}` | {_fmt_local_loc(it['local_anchor'])} |"
            )
        return "\n".join(lines) + "\n"

    if mode == "idl_name":
        lines.append(f"Matched IDL names: **{res['count']}**")
        for it in res["items"]:
            inh = f" : `{it['inherits_name']}`" if it["inherits_name"] else ""
            inc = ", ".join(f"`{x}`" for x in it["includes"]) if it["includes"] else "-"
            lines.append("")
            lines.append(f"### `{it['kind']} {it['name']}`{inh} — {it['defined_spec_title']} (mixins: {inc}, extended: {it['extended_count']})")
            lines.append("```webidl")
            lines.append(it["defined_fragment"])
            lines.append("```")
        return "\n".join(lines) + "\n"

    if mode == "backrefs":
        lines.append(f"Matched backrefs: **{res['count']}**")
        lines.append("")
        lines.append("| Target Spec | `dfn_id` | Type | Linking Text | Referenced By |")
        lines.append("|---|---|---|---|---|")
        for it in res["items"]:
            lt = it["linking_text"].replace("|", "\\|")
            lines.append(
                f"| `{it['target_shortname']}` | `#{it['dfn_id']}` | `{it['dfn_type']}` | {lt} | `{it['source_shortname']}` ({it['source_title']}) |"
            )
        return "\n".join(lines) + "\n"

    return json.dumps(res, ensure_ascii=False, indent=2)


def run_webref_query(
    mode: str = "dfn",
    q: str = "",
    spec: str = "",
    dfn_type: str = "",
    dfn_for: str = "",
    limit: int = 15,
    fmt: str = "md",
    webref_db: str = "",
    store_v2: str = DEFAULT_STORE_V2,
    source: str = "curated",
) -> str:
    """Точка входа для MCP `atlas_webref_query` и CLI (source='curated' | 'raw')."""
    mode = (mode or "dfn").strip().lower()
    src = (source or "curated").strip().lower()
    if mode not in VALID_MODES:
        raise ValueError(f"Unsupported mode '{mode}'. Allowed: {', '.join(VALID_MODES)}")
    if not webref_db:
        webref_db = DEFAULT_CURATED_DB if src == "curated" else DEFAULT_WEBREF_DB
    if not os.path.isfile(webref_db):
        hint = "python webref/build_webref_curated_db.py -o webref/out" if src == "curated" else "python webref/build_webref_graph.py -o webref/out"
        raise FileNotFoundError(f"WebRef DB ({src}) not found: {webref_db} (run: {hint})")

    limit = max(1, min(int(limit or 15), 100))
    conn = _open_ro(webref_db)
    try:
        if mode == "dfn":
            res = _query_dfn(conn, store_v2, q, spec, dfn_type, dfn_for, limit)
        elif mode == "idl":
            res = _query_idl(conn, q, spec, limit)
        elif mode == "idl_name":
            res = _query_idl_name(conn, q, limit)
        elif mode == "css":
            res = _query_css(conn, q, spec, limit)
        elif mode == "events":
            res = _query_events(conn, q, spec, limit)
        elif mode == "elements":
            res = _query_elements(conn, q, spec, limit)
        elif mode == "refs":
            res = _query_refs(conn, q, limit)
        elif mode == "backrefs":
            res = _query_backrefs(conn, q, spec, limit)
        else:
            res = _query_headings(conn, store_v2, q, spec, limit)
        res["source"] = src
    finally:
        conn.close()

    if fmt == "json":
        return json.dumps(res, ensure_ascii=False, indent=2)
    return _render_markdown(res)


def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="Read-only SQL query bridge for webref/webref_graph.db + db_v2/store/")
    parser.add_argument("--mode", choices=VALID_MODES, default="dfn")
    parser.add_argument("-q", "--query", default="")
    parser.add_argument("--spec", default="")
    parser.add_argument("--dfn-type", default="")
    parser.add_argument("--dfn-for", default="")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--format", choices=("md", "json"), default="md")
    args = parser.parse_args()
    out = run_webref_query(
        mode=args.mode,
        q=args.query,
        spec=args.spec,
        dfn_type=args.dfn_type,
        dfn_for=args.dfn_for,
        limit=args.limit,
        fmt=args.format,
    )
    sys.stdout.write(out)


if __name__ == "__main__":
    _cli_main()
