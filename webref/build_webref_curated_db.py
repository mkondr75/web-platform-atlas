#!/usr/bin/env python3
"""
webref/build_webref_curated_db.py — Упаковка w3c/webref (ветка curated) в Read-Only SQLite БД
`webref/webref_curated.db` напрямую из `webref/curated/webref-curated.tar.gz` в RAM.

0 `import re`, 0 распаковки мусора на диск:
- WebIDL берётся строго из `ed/idlparsed/*.json` и `ed/idlnamesparsed/*.json`.
- Включает `ed/backrefs/*.json`, переработанные `ed/css/*.json`, `ed/events/*.json`, `ed/elements/*.json`.
"""

import datetime
import hashlib
import json
import os
import posixpath
import sqlite3
import sys
import tarfile
from typing import Any, Dict, List, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton  # noqa: E402
from io_kit import read_json  # noqa: E402


def _rel_posix(path: str) -> str:
    return os.path.relpath(os.path.abspath(path), _ROOT_DIR).replace("\\", "/")


def _compact_json(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"))


def _str_val(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        return ", ".join(str(x) for x in val if x is not None)
    return str(val)


def _bool_tri(val: Any) -> int:
    if val is True:
        return 1
    if val is False:
        return 0
    return -1


def _load_tar_ed_ram(tar_path: str) -> Tuple[Dict[str, bytes], str, int]:
    """Читает tar.gz, возвращает словарь {rel_path_under_ed: raw_bytes}, sha256 архива и размер."""
    hasher = hashlib.sha256()
    tar_size = 0
    with open(tar_path, "rb") as fh:
        while True:
            chunk = fh.read(262144)
            if not chunk:
                break
            tar_size += len(chunk)
            hasher.update(chunk)

    ed_files: Dict[str, bytes] = {}
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf:
            if not member.isfile():
                continue
            norm = posixpath.normpath(member.name).lstrip("/")
            parts = norm.split("/")
            if len(parts) < 3 or parts[1] != "ed":
                continue
            rel = "/".join(parts[2:])
            fobj = tf.extractfile(member)
            if fobj is not None:
                ed_files[rel] = fobj.read()
    return ed_files, hasher.hexdigest(), tar_size


def _parse_json_from_ram(ed_files: Dict[str, bytes], rel: str) -> Any:
    raw = ed_files.get(rel)
    if raw is None:
        return None
    return json.loads(raw.decode("utf-8"))


def _open_tmp_sqlite(tmp_path: str, schema_sql: str) -> sqlite3.Connection:
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    os.makedirs(os.path.dirname(os.path.abspath(tmp_path)), exist_ok=True)
    conn = sqlite3.connect(tmp_path)
    conn.execute("PRAGMA journal_mode = MEMORY")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(schema_sql)
    return conn


def _finalize_atomic_sqlite(conn: sqlite3.Connection, tmp_path: str, final_path: str) -> int:
    conn.execute("INSERT INTO dfns_fts(dfns_fts) VALUES('rebuild')")
    conn.commit()
    fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.execute("PRAGMA optimize")
    conn.execute("VACUUM")
    conn.close()
    if fk_errors:
        os.remove(tmp_path)
        raise RuntimeError(f"Foreign key violations in webref_curated.db: {len(fk_errors)} ({fk_errors[:5]})")
    os.replace(tmp_path, final_path)
    return 0


def _ingest_idlparsed_spec(
    conn: sqlite3.Connection,
    sn: str,
    doc: Dict[str, Any],
) -> None:
    parsed = doc.get("idlparsed") or {}
    rows: List[Tuple[Any, ...]] = []

    idl_names = parsed.get("idlNames") or {}
    if isinstance(idl_names, dict):
        for name, item in idl_names.items():
            if not isinstance(item, dict):
                continue
            inh = item.get("inheritance")
            inh_name = str(inh.get("name", "")) if isinstance(inh, dict) else _str_val(inh)
            rows.append((
                sn,
                str(item.get("name") or name),
                str(item.get("type") or "idl"),
                inh_name,
                str(item.get("href") or ""),
                0,
                str(item.get("fragment") or ""),
                _compact_json(item.get("members") or []),
                _compact_json(item.get("extAttrs") or []),
            ))

    idl_ext = parsed.get("idlExtendedNames") or {}
    if isinstance(idl_ext, dict):
        for name, ext_list in idl_ext.items():
            if not isinstance(ext_list, list):
                continue
            for item in ext_list:
                if not isinstance(item, dict):
                    continue
                kind_raw = str(item.get("type") or "extension")
                kind = f"partial {kind_raw}" if item.get("partial") else kind_raw
                inh = item.get("inheritance")
                inh_name = str(inh.get("name", "")) if isinstance(inh, dict) else _str_val(inh)
                rows.append((
                    sn,
                    str(item.get("name") or name),
                    kind,
                    inh_name,
                    str(item.get("href") or ""),
                    1,
                    str(item.get("fragment") or ""),
                    _compact_json(item.get("members") or []),
                    _compact_json(item.get("extAttrs") or []),
                ))

    if rows:
        conn.executemany(
            "INSERT INTO idl_decls (shortname, name, kind, inherits, href, is_extension, body_idl, "
            "members_json, ext_attrs_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _ingest_idlnamesparsed_dir(conn: sqlite3.Connection, ed_files: Dict[str, bytes]) -> None:
    rows: List[Tuple[Any, ...]] = []
    for rel in sorted(ed_files):
        if not rel.startswith("idlnamesparsed/") or not rel.endswith(".json"):
            continue
        doc = json.loads(ed_files[rel].decode("utf-8"))
        if not isinstance(doc, dict):
            continue
        name = str(doc.get("name") or "")
        if not name:
            continue
        defined = doc.get("defined") or {}
        def_spec = defined.get("spec") or {}
        inh = doc.get("inheritance")
        inh_name = str(inh.get("name") or "") if isinstance(inh, dict) else _str_val(inh)
        includes_raw = doc.get("includes") or []
        inc_names = [
            str(x.get("name") or "") if isinstance(x, dict) else str(x)
            for x in includes_raw
        ]
        extended_raw = doc.get("extended") or []
        ext_compact = [
            {
                "spec": (x.get("spec") or {}).get("title", ""),
                "url": (x.get("spec") or {}).get("url", ""),
                "fragment": str(x.get("fragment") or ""),
            }
            for x in extended_raw
            if isinstance(x, dict)
        ]
        rows.append((
            name,
            str(doc.get("type") or ""),
            str(def_spec.get("title") or ""),
            str(def_spec.get("url") or ""),
            str(defined.get("href") or ""),
            str(defined.get("fragment") or ""),
            inh_name,
            _compact_json(inc_names),
            len(ext_compact),
            _compact_json(ext_compact),
        ))

    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO idl_names "
            "(name, kind, defined_spec_title, defined_spec_url, defined_href, defined_fragment, "
            "inherits_name, includes_json, extended_count, extended_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _ingest_backrefs_spec(conn: sqlite3.Connection, sn: str, doc: Dict[str, Any]) -> None:
    rows: List[Tuple[Any, ...]] = []
    for br in doc.get("backrefs") or []:
        if not isinstance(br, dict):
            continue
        dfn_id = str(br.get("id") or "")
        dfn_href = str(br.get("href") or "")
        dfn_type = str(br.get("type") or "")
        dfn_for = _str_val(br.get("for"))
        ltext = _str_val(br.get("linkingText"))
        access = str(br.get("access") or "")
        for ref in br.get("referencedBy") or []:
            if not isinstance(ref, dict):
                continue
            rows.append((
                sn,
                dfn_id,
                dfn_href,
                dfn_type,
                dfn_for,
                ltext,
                access,
                str(ref.get("shortname") or ""),
                str(ref.get("title") or ""),
                str(ref.get("url") or ""),
            ))
    if rows:
        conn.executemany(
            "INSERT INTO backrefs "
            "(target_shortname, dfn_id, dfn_href, dfn_type, dfn_for, linking_text, access, "
            "source_shortname, source_title, source_url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

def _ingest_ids_and_links_spec(
    conn: sqlite3.Connection,
    ed_files: Dict[str, bytes],
    sp: Dict[str, Any],
    sn: str,
) -> None:
    ids_rel = sp.get("ids")
    if isinstance(ids_rel, str):
        doc = _parse_json_from_ram(ed_files, ids_rel)
        if isinstance(doc, dict):
            id_rows: List[Tuple[str, str, str]] = []
            for raw_url in doc.get("ids") or []:
                u = str(raw_url or "")
                if not u:
                    continue
                idx = u.find("#")
                frag = u[idx + 1:] if idx != -1 else ""
                id_rows.append((sn, u, frag))
            if id_rows:
                conn.executemany(
                    "INSERT INTO spec_ids (shortname, anchor_url, frag) VALUES (?, ?, ?)",
                    id_rows,
                )

    lnk_rel = sp.get("links")
    if isinstance(lnk_rel, str):
        doc = _parse_json_from_ram(ed_files, lnk_rel)
        if isinstance(doc, dict):
            links_obj = doc.get("links") or {}
            lnk_rows: List[Tuple[str, str, str, str, str]] = []
            for key_name, lkind in (("autolinks", "autolink"), ("rawlinks", "rawlink")):
                bucket = links_obj.get(key_name) or {}
                if not isinstance(bucket, dict):
                    continue
                for target_url, info in bucket.items():
                    if not isinstance(info, dict):
                        continue
                    lnk_rows.append((
                        sn,
                        lkind,
                        str(target_url),
                        str(info.get("specShortname") or ""),
                        _compact_json(info.get("anchors") or []),
                    ))
            if lnk_rows:
                conn.executemany(
                    "INSERT INTO spec_links (shortname, link_kind, target_url, target_shortname, anchors_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    lnk_rows,
                )


def _ingest_all_cddl_dir(conn: sqlite3.Connection, ed_files: Dict[str, bytes]) -> None:
    rows: List[Tuple[str, str, str]] = []
    for rel in sorted(ed_files):
        if not rel.startswith("cddl/") or not rel.endswith(".cddl"):
            continue
        fname = posixpath.basename(rel)
        sn = fname[:-5]
        body = ed_files[rel].decode("utf-8", errors="replace")
        rows.append((rel, sn, body))
    if rows:
        conn.executemany(
            "INSERT INTO cddl_specs (cddl_file, shortname, body_cddl) VALUES (?, ?, ?)",
            rows,
        )


def _ingest_spec_layers(conn: sqlite3.Connection, ed_files: Dict[str, bytes], sp: Dict[str, Any]) -> None:
    sn = str(sp.get("shortname") or "")

    h_rel = sp.get("headings")
    if isinstance(h_rel, str):
        doc = _parse_json_from_ram(ed_files, h_rel)
        if isinstance(doc, dict):
            rows = [
                (
                    sn,
                    str(h.get("id") or ""),
                    str(h.get("href") or ""),
                    str(h.get("title") or ""),
                    str(h.get("number") or ""),
                    int(h.get("level") or 0),
                    _compact_json(h.get("alternateIds") or []),
                )
                for h in (doc.get("headings") or [])
                if h.get("id")
            ]
            if rows:
                conn.executemany(
                    "INSERT INTO headings (shortname, heading_id, href, title, number, level, alternate_ids_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )

    d_rel = sp.get("dfns")
    if isinstance(d_rel, str):
        doc = _parse_json_from_ram(ed_files, d_rel)
        if isinstance(doc, dict):
            rows = [
                (
                    sn,
                    str(d.get("id") or ""),
                    str(d.get("href") or ""),
                    str(d.get("type") or "dfn"),
                    _str_val(d.get("for")),
                    _str_val(d.get("linkingText")),
                    str(d.get("access") or "private"),
                    1 if d.get("informative") else 0,
                    str(d.get("definedIn") or ""),
                    str((d.get("heading") or {}).get("id") or ""),
                    str((d.get("heading") or {}).get("title") or ""),
                    str((d.get("heading") or {}).get("number") or ""),
                    str(d.get("htmlProse") or ""),
                )
                for d in (doc.get("dfns") or [])
                if d.get("id")
            ]
            if rows:
                conn.executemany(
                    "INSERT INTO dfns (shortname, dfn_id, href, dfn_type, dfn_for, linking_text, "
                    "access, informative, defined_in, heading_id, heading_title, heading_number, html_prose) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )

    _ingest_ids_and_links_spec(conn, ed_files, sp, sn)

    ip_rel = sp.get("idlparsed")
    if isinstance(ip_rel, str):
        doc = _parse_json_from_ram(ed_files, ip_rel)
        if isinstance(doc, dict):
            _ingest_idlparsed_spec(conn, sn, doc)

    br_rel = sp.get("backrefs")
    if isinstance(br_rel, str):
        doc = _parse_json_from_ram(ed_files, br_rel)
        if isinstance(doc, dict):
            _ingest_backrefs_spec(conn, sn, doc)

    el_rel = sp.get("elements")
    if isinstance(el_rel, str):
        doc = _parse_json_from_ram(ed_files, el_rel)
        if isinstance(doc, dict):
            rows = [
                (
                    sn,
                    str(e.get("name") or ""),
                    str(e.get("interface") or ""),
                    str(e.get("href") or ""),
                    1 if e.get("obsolete") else 0,
                )
                for e in (doc.get("elements") or [])
                if e.get("name")
            ]
            if rows:
                conn.executemany(
                    "INSERT INTO elements (shortname, name, interface_name, href, obsolete) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )

    ev_rel = sp.get("events")
    if isinstance(ev_rel, str):
        doc = _parse_json_from_ram(ed_files, ev_rel)
        if isinstance(doc, dict):
            rows = [
                (
                    sn,
                    str(ev.get("type") or ""),
                    str(ev.get("interface") or ""),
                    str(ev.get("href") or ""),
                    _bool_tri(ev.get("bubbles")),
                    _bool_tri(ev.get("cancelable")),
                    _bool_tri(ev.get("composed")),
                    1 if ev.get("isExtension") else 0,
                    _compact_json(ev.get("targets") or []),
                    str((ev.get("src") or {}).get("format") or ""),
                    str((ev.get("src") or {}).get("href") or ""),
                )
                for ev in (doc.get("events") or [])
                if ev.get("type")
            ]
            if rows:
                conn.executemany(
                    "INSERT INTO events (shortname, event_type, interface_name, href, bubbles, cancelable, "
                    "composed, is_extension, targets_json, src_format, src_href) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )

    al_rel = sp.get("algorithms")
    if isinstance(al_rel, str):
        doc = _parse_json_from_ram(ed_files, al_rel)
        if isinstance(doc, dict):
            algo_rows: List[Tuple[Any, ...]] = []
            for a in doc.get("algorithms") or []:
                steps = a.get("steps") or []
                first_html = str(steps[0].get("html") or "") if (steps and isinstance(steps[0], dict)) else ""
                algo_rows.append((
                    sn,
                    str(a.get("name") or ""),
                    str(a.get("href") or ""),
                    str(a.get("rationale") or ""),
                    len(steps),
                    str(a.get("html") or ""),
                    first_html,
                    _compact_json(steps),
                ))
            if algo_rows:
                conn.executemany(
                    "INSERT INTO algorithms (shortname, name, href, rationale, steps_count, "
                    "intro_html, first_step_html, steps_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    algo_rows,
                )

    rf_rel = sp.get("refs")
    if isinstance(rf_rel, str):
        doc = _parse_json_from_ram(ed_files, rf_rel)
        if isinstance(doc, dict):
            ref_rows: List[Tuple[Any, ...]] = []
            for kind_key in ("normative", "informative"):
                for r in (doc.get("refs") or {}).get(kind_key) or []:
                    rname = str(r.get("name") or "")
                    if rname:
                        ref_rows.append((sn, rname, kind_key, str(r.get("url") or "")))
            if ref_rows:
                conn.executemany(
                    "INSERT INTO spec_refs (shortname, ref_name, ref_kind, ref_url) VALUES (?, ?, ?, ?)",
                    ref_rows,
                )


def _ingest_all_css_dir(
    conn: sqlite3.Connection,
    ed_files: Dict[str, bytes],
    css_rel_to_sn: Dict[str, str],
) -> None:
    rows: List[Tuple[Any, ...]] = []
    for rel in sorted(ed_files):
        if not rel.startswith("css/") or not rel.endswith(".json"):
            continue
        fname = posixpath.basename(rel)
        sn = css_rel_to_sn.get(rel, fname[:-5])
        doc = json.loads(ed_files[rel].decode("utf-8"))
        if not isinstance(doc, dict):
            continue
        for kind_key, item_kind in (
            ("properties", "property"),
            ("atrules", "atrule"),
            ("selectors", "selector"),
            ("values", "value"),
        ):
            for item in doc.get(kind_key) or []:
                name = str(item.get("name") or "")
                if not name:
                    continue
                rows.append((
                    rel,
                    sn,
                    item_kind,
                    "",
                    name,
                    str(item.get("href") or ""),
                    str(item.get("value") or item.get("syntax") or ""),
                    str(item.get("initial") or ""),
                    str(item.get("inherited") or ""),
                    _str_val(item.get("appliesTo")),
                    _str_val(item.get("computedValue")),
                    _str_val(item.get("animationType")),
                    str(item.get("prose") or ""),
                    _compact_json(item.get("longhands") or []),
                    _compact_json(item.get("resetLonghands") or []),
                    _compact_json(item.get("values") or []),
                ))
                if item_kind == "atrule":
                    for desc in item.get("descriptors") or []:
                        if not isinstance(desc, dict):
                            continue
                        dname = str(desc.get("name") or "")
                        if not dname:
                            continue
                        rows.append((
                            rel,
                            sn,
                            "descriptor",
                            str(desc.get("for") or name),
                            dname,
                            str(desc.get("href") or ""),
                            str(desc.get("value") or desc.get("syntax") or ""),
                            str(desc.get("initial") or ""),
                            "",
                            "",
                            _str_val(desc.get("computedValue")),
                            "",
                            str(desc.get("prose") or ""),
                            "[]",
                            "[]",
                            _compact_json(desc.get("values") or []),
                        ))
    if rows:
        conn.executemany(
            "INSERT INTO css_items (css_file, shortname, item_kind, parent_name, name, href, syntax, "
            "initial, inherited, applies_to, computed_value, animation_type, prose, longhands_json, "
            "reset_longhands_json, values_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


class BuildWebrefCuratedDbAutomaton(BaseAutomaton):
    NAME = "build_webref_curated_db"
    DESCRIPTION = "Упаковка w3c/webref (curated.tar.gz -> RAM) в Read-Only SQLite БД webref/webref_curated.db (0 regex)."
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--tar-path",
            default=os.path.join("fetchers", "external", "webref_curated", "webref-curated.tar.gz"),
            help="Путь к архиву webref-curated.tar.gz",
        )
        self.parser.add_argument(
            "--manifest",
            default=os.path.join("webref", "webref_manifest.json"),
            help="Путь к webref/webref_manifest.json (маппинг 20 локальных spec_id)",
        )
        self.parser.add_argument(
            "--schema",
            default=os.path.join("webref", "webref_curated.sql"),
            help="Путь к DDL-схеме webref/webref_curated.sql",
        )
        self.parser.add_argument(
            "--db-out",
            default=os.path.join("webref", "webref_curated.db"),
            help="Путь к выходной SQLite БД",
        )

    def validate_inputs(self) -> None:
        tar_cand = self.args.tar_path
        if not os.path.isfile(tar_cand):
            legacy_tar = os.path.join("webref", "curated", "webref-curated.tar.gz")
            if os.path.isfile(legacy_tar):
                tar_cand = legacy_tar
        self.tar_path = self.fail_fast_file(tar_cand, "curated.tar.gz")
        self.manifest_file = self.fail_fast_file(self.args.manifest, "webref_manifest.json")
        self.schema_file = self.fail_fast_file(self.args.schema, "webref_curated.sql")
        self.db_out = os.path.abspath(self.args.db_out)

    def process(self) -> Dict[str, Any]:
        built_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest = read_json(self.manifest_file)
        sn_to_spec_id = {
            str(info.get("shortname") or ""): spec_id
            for spec_id, info in (manifest.get("specs") or {}).items()
            if info.get("shortname")
        }
        sources_path = os.path.join(_ROOT_DIR, "fetchers", "sources.json")
        if os.path.isfile(sources_path):
            src_doc = read_json(sources_path)
            for item in (src_doc.get("sources") or []):
                if item.get("shortname") and item.get("id"):
                    sn_to_spec_id[str(item["shortname"])] = str(item["id"])

        self.logger.to_both(f"[*] Загружаю curated ed/ в RAM из {_rel_posix(self.tar_path)} ...")
        ed_files, tar_sha256, tar_size = _load_tar_ed_ram(self.tar_path)
        self.logger.to_both(f"[+] В RAM: {len(ed_files)} файлов из ed/ (tar: {tar_size:,} B)")

        idx_doc = _parse_json_from_ram(ed_files, "index.json")
        if not isinstance(idx_doc, dict):
            raise RuntimeError("index.json missing or invalid in curated.tar.gz")
        results = idx_doc.get("results") or []

        with open(self.schema_file, "r", encoding="utf-8") as sf:
            schema_sql = sf.read()

        tmp_db = self.db_out + ".tmp"
        conn = _open_tmp_sqlite(tmp_db, schema_sql)

        meta_rows = [
            ("schema_version", "3.0.0"),
            ("source_branch", "curated"),
            ("tar_file", _rel_posix(self.tar_path)),
            ("tar_sha256", tar_sha256),
            ("ed_crawl_date", str(idx_doc.get("date") or "")),
            ("crawler", str(idx_doc.get("crawler") or "")),
            ("built_at", built_at),
            ("specs_count", str(len(results))),
        ]
        conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)

        css_rel_to_sn: Dict[str, str] = {}
        spec_rows: List[Tuple[Any, ...]] = []
        for sp in results:
            sn = str(sp.get("shortname") or "")
            if not sn:
                continue
            css_rel = sp.get("css")
            if isinstance(css_rel, str):
                css_rel_to_sn.setdefault(css_rel, sn)
            spec_rows.append((
                sn,
                sn_to_spec_id.get(sn, ""),
                str(sp.get("title") or ""),
                str(sp.get("url") or ""),
                str((sp.get("nightly") or {}).get("url") or ""),
                str((sp.get("series") or {}).get("shortname") or ""),
                str(sp.get("organization") or ""),
                str(sp.get("standing") or ""),
                1 if sp.get("headings") else 0,
                1 if sp.get("ids") else 0,
                1 if sp.get("dfns") else 0,
                1 if sp.get("idl") else 0,
                1 if sp.get("idlparsed") else 0,
                1 if sp.get("css") else 0,
                1 if sp.get("elements") else 0,
                1 if sp.get("events") else 0,
                1 if sp.get("links") else 0,
                1 if sp.get("refs") else 0,
                1 if sp.get("backrefs") else 0,
                1 if sp.get("algorithms") else 0,
            ))

        conn.executemany(
            "INSERT INTO specs (shortname, spec_id, title, url, nightly_url, series_shortname, "
            "organization, standing, has_headings, has_ids, has_dfns, has_idl, has_idlparsed, "
            "has_css, has_elements, has_events, has_links, has_refs, has_backrefs, has_algorithms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            spec_rows,
        )

        self.logger.to_both(f"[*] Индексирую {len(spec_rows)} спек (idlparsed, backrefs, dfns, headings, events, elements, algos, refs) ...")
        for sp in results:
            if sp.get("shortname"):
                _ingest_spec_layers(conn, ed_files, sp)

        self.logger.to_both("[*] Индексирую idlnamesparsed/, css/ и cddl/ ...")
        _ingest_idlnamesparsed_dir(conn, ed_files)
        _ingest_all_css_dir(conn, ed_files, css_rel_to_sn)
        _ingest_all_cddl_dir(conn, ed_files)

        table_names = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%' AND name != 'meta' "
                "ORDER BY name"
            ).fetchall()
        ]
        table_counts = [
            {"table_name": tbl, "rows_count": int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])}
            for tbl in table_names
        ]
        mapped_local = int(conn.execute("SELECT COUNT(*) FROM specs WHERE spec_id != ''").fetchone()[0])

        fk_violations = _finalize_atomic_sqlite(conn, tmp_db, self.db_out)
        db_size = os.path.getsize(self.db_out)
        db_mb = round(db_size / (1024.0 * 1024.0), 2)

        md = self.create_markdown_report("Сборка `webref/webref_curated.db` (curated.tar.gz -> RAM, 0 regex)")
        md.h2("1. Сводка")
        md.kv([
            ("БД", f"`{_rel_posix(self.db_out)}` ({db_mb} MB)"),
            ("Источник", f"`{_rel_posix(self.tar_path)}` (sha256=`{tar_sha256[:16]}`)"),
            ("Дата краула curated", str(idx_doc.get("date") or "")),
            ("Привязано локальных спек", str(mapped_local)),
            ("FK violations", str(fk_violations)),
        ])
        md.h2("2. Состав таблиц")
        md.table(table_counts, [("table_name", "Таблица", "left", None), ("rows_count", "Строк", "right", None)])
        md_path = md.save()

        self.logger.to_both(
            f"[+] Собрано {_rel_posix(self.db_out)} ({db_mb} MB, fk={fk_violations}) | отчёт: {_rel_posix(md_path)}"
        )

        return {
            "status": "built",
            "built_at": built_at,
            "file": _rel_posix(self.db_out),
            "source_file": _rel_posix(self.tar_path),
            "report_file": _rel_posix(md_path),
            "tar_sha256": tar_sha256,
            "ed_crawl_date": str(idx_doc.get("date") or ""),
            "db_size_bytes": db_size,
            "db_size_mb": db_mb,
            "fk_violations": fk_violations,
            "mapped_local_specs_count": mapped_local,
            "table_counts": table_counts,
            "table_counts_count": len(table_counts),
        }


if __name__ == "__main__":
    BuildWebrefCuratedDbAutomaton().run()
