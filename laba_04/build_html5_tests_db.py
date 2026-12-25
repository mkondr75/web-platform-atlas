#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/build_html5_tests_db.py — Детерминированный сборщик Read-Only SQLite БД
официальных WPT/html5lib-tests (tokenizer/*.test, tree-construction/*.dat, encoding/*.dat)
прямо из zip-архива в RAM без распаковки на диск (0 regex).
"""

import hashlib
import json
import os
import sqlite3
import sys
import tarfile
import zipfile
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suites (
    suite         TEXT PRIMARY KEY,
    category      TEXT NOT NULL,
    source_member TEXT NOT NULL,
    cases_count   INTEGER NOT NULL,
    errors_count  INTEGER NOT NULL,
    sha256        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tokenizer_cases (
    case_id              TEXT PRIMARY KEY,
    suite                TEXT NOT NULL,
    case_idx             INTEGER NOT NULL,
    is_xml_violation     INTEGER NOT NULL DEFAULT 0,
    double_escaped       INTEGER NOT NULL DEFAULT 0,
    description          TEXT NOT NULL,
    input                TEXT NOT NULL,
    initial_states_json  TEXT NOT NULL,
    last_start_tag       TEXT NOT NULL,
    expected_tokens_json TEXT NOT NULL,
    expected_errors_json TEXT NOT NULL,
    FOREIGN KEY (suite) REFERENCES suites(suite) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tok_suite ON tokenizer_cases(suite, case_idx);
CREATE INDEX IF NOT EXISTS idx_tok_xml ON tokenizer_cases(is_xml_violation);

CREATE TABLE IF NOT EXISTS tree_cases (
    case_id                  TEXT PRIMARY KEY,
    suite                    TEXT NOT NULL,
    case_idx                 INTEGER NOT NULL,
    description              TEXT NOT NULL DEFAULT '',
    data_html                TEXT NOT NULL,
    document_fragment        TEXT NOT NULL,
    scripting_flag           TEXT NOT NULL,
    iframe_srcdoc            INTEGER NOT NULL DEFAULT 0,
    expected_tree_dump       TEXT NOT NULL,
    expected_errors_json     TEXT NOT NULL,
    expected_new_errors_json TEXT NOT NULL,
    FOREIGN KEY (suite) REFERENCES suites(suite) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tree_suite ON tree_cases(suite, case_idx);
CREATE INDEX IF NOT EXISTS idx_tree_script ON tree_cases(scripting_flag);
CREATE INDEX IF NOT EXISTS idx_tree_frag ON tree_cases(document_fragment);

CREATE TABLE IF NOT EXISTS encoding_cases (
    case_id           TEXT PRIMARY KEY,
    suite             TEXT NOT NULL,
    case_idx          INTEGER NOT NULL,
    data_hex          TEXT NOT NULL,
    data_latin1       TEXT NOT NULL,
    expected_encoding TEXT NOT NULL,
    FOREIGN KEY (suite) REFERENCES suites(suite) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_enc_suite ON encoding_cases(suite, case_idx);

CREATE TABLE IF NOT EXISTS anchor_test_map (
    suite            TEXT NOT NULL,
    spec_id          TEXT NOT NULL,
    anchor           TEXT NOT NULL,
    verified_in_spec INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (suite, spec_id, anchor),
    FOREIGN KEY (suite) REFERENCES suites(suite) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_anchor_map_anchor ON anchor_test_map(anchor);
"""

_TREE_SECTION_MAP: Dict[str, Tuple[str, bool]] = {
    "#errors": ("errors", False),
    "#new-errors": ("new_errors", False),
    "#document-fragment": ("document_fragment", False),
    "#script-on": ("script_on", True),
    "#script-off": ("script_off", True),
    "#iframe-srcdoc": ("iframe_srcdoc", True),
    "#document": ("document", False),
}

# Декларативная привязка категорий и конкретных сьютов html5lib-tests к каноническим #anchor whatwg-html
_CATEGORY_DEFAULT_ANCHORS: Dict[str, List[str]] = {
    "tokenizer": ["tokenization"],
    "tree": ["tree-construction"],
    "encoding": ["determining-the-character-encoding"],
}

_SUITE_SPECIFIC_ANCHORS: Dict[str, List[str]] = {
    "tokenizer/entities.test": ["character-reference-state", "named-character-reference-state"],
    "tokenizer/namedEntities.test": ["named-character-reference-state", "named-character-references"],
    "tokenizer/numericEntities.test": ["numeric-character-reference-state"],
    "tokenizer/contentModelFlags.test": ["rawtext-state", "rcdata-state", "script-data-state", "plaintext-state"],
    "tokenizer/unicodeChars.test": ["preprocessing-the-input-stream"],
    "tokenizer/unicodeCharsProblematic.test": ["preprocessing-the-input-stream"],
    "tokenizer/escapeFlag.test": ["script-data-escaped-state"],
    "tokenizer/domjs.test": ["tokenization"],
    "tokenizer/pendingSpecChanges.test": ["tokenization"],
    "tokenizer/xmlViolation.test": ["coercing-an-html-dom-into-an-infoset"],
    "tree-construction/adoption01.dat": ["adoption-agency-algorithm"],
    "tree-construction/adoption02.dat": ["adoption-agency-algorithm"],
    "tree-construction/comments01.dat": ["comment-start-state", "tree-construction"],
    "tree-construction/doctype01.dat": ["the-initial-insertion-mode"],
    "tree-construction/entities01.dat": ["character-reference-state"],
    "tree-construction/entities02.dat": ["character-reference-state"],
    "tree-construction/foreign-fragment.dat": ["parsing-main-inforeign", "html-fragment-parsing-algorithm"],
    "tree-construction/inbody01.dat": ["parsing-main-inbody"],
    "tree-construction/isindex.dat": ["parsing-main-inbody"],
    "tree-construction/main-element.dat": ["parsing-main-inbody"],
    "tree-construction/math.dat": ["parsing-main-inforeign"],
    "tree-construction/menuitem-element.dat": ["parsing-main-inbody"],
    "tree-construction/namespace-sensitivity.dat": ["parsing-main-inforeign"],
    "tree-construction/noscript01.dat": ["parsing-main-inheadnoscript"],
    "tree-construction/plain-text-unsafe.dat": ["parsing-main-inbody"],
    "tree-construction/quirks01.dat": ["the-initial-insertion-mode"],
    "tree-construction/ruby.dat": ["parsing-main-inbody"],
    "tree-construction/scriptdata01.dat": ["parsing-main-incdata"],
    "tree-construction/search-element.dat": ["parsing-main-inbody"],
    "tree-construction/svg.dat": ["parsing-main-inforeign"],
    "tree-construction/tables01.dat": ["parsing-main-intable"],
    "tree-construction/template.dat": ["parsing-main-intemplate"],
    "tree-construction/tricky01.dat": ["adoption-agency-algorithm", "parsing-main-intable"],
    "tree-construction/webkit01.dat": ["tree-construction"],
    "tree-construction/webkit02.dat": ["tree-construction"],
}


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"))


def _ensure_utf8_safe(text: str) -> Tuple[str, bool]:
    """Гарантирует валидность UTF-8 для SQLite TEXT; одиночные суррогаты экранирует в \\uXXXX."""
    try:
        text.encode("utf-8")
        return text, False
    except UnicodeEncodeError:
        out_chars: List[str] = []
        for ch in text:
            code = ord(ch)
            if 0xD800 <= code <= 0xDFFF:
                out_chars.append(f"\\u{code:04x}")
            else:
                out_chars.append(ch)
        return "".join(out_chars), True


def _strip_zip_root(member_name: str) -> str:
    parts = member_name.split("/")
    if len(parts) > 1 and parts[0]:
        return "/".join(parts[1:])
    return member_name


def _classify_member(rel_path: str) -> Optional[str]:
    if rel_path.startswith("tokenizer/") and rel_path.endswith(".test"):
        return "tokenizer"
    if rel_path.startswith("tree-construction/") and rel_path.endswith(".dat"):
        return "tree"
    if rel_path.startswith("encoding/") and rel_path.endswith(".dat"):
        return "encoding"
    return None


def _load_spec_anchors(spec_db_path: str) -> Set[str]:
    anchors: Set[str] = set()
    conn = sqlite3.connect(f"file:{spec_db_path}?mode=ro", uri=True)
    try:
        for (url,) in conn.execute("SELECT anchor_url FROM anchors"):
            if "#" in url:
                anchors.add(url.split("#", 1)[1])
            elif url:
                anchors.add(url)
        for (url,) in conn.execute("SELECT anchor_url FROM chapters"):
            if "#" in url:
                anchors.add(url.split("#", 1)[1])
            elif url:
                anchors.add(url)
    finally:
        conn.close()
    return anchors


def _parse_tokenizer_test(
    suite: str,
    raw_bytes: bytes,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    errors: List[str] = []
    cases: List[Dict[str, Any]] = []
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        errors.append(f"{suite}: JSON decode error: {exc}")
        return cases, errors

    if not isinstance(doc, dict):
        errors.append(f"{suite}: top-level JSON is not object")
        return cases, errors

    groups: List[Tuple[str, int]] = []
    if "tests" in doc and isinstance(doc["tests"], list):
        groups.append(("tests", 0))
    if "xmlViolationTests" in doc and isinstance(doc["xmlViolationTests"], list):
        groups.append(("xmlViolationTests", 1))
    if not groups:
        errors.append(f"{suite}: missing 'tests' or 'xmlViolationTests' key")
        return cases, errors

    case_idx = 0
    for key_name, is_xml in groups:
        for item in doc[key_name]:
            if not isinstance(item, dict):
                errors.append(f"{suite}[{case_idx}]: non-dict test case")
                continue
            raw_input = str(item.get("input", ""))
            safe_input, escaped_now = _ensure_utf8_safe(raw_input)
            dbl = 1 if (bool(item.get("doubleEscaped", False)) or escaped_now) else 0
            initial_states = item.get("initialStates")
            if not isinstance(initial_states, list) or not initial_states:
                initial_states = ["Data state"]
            last_start_tag = str(item.get("lastStartTag", ""))
            expected_tokens = item.get("output", [])
            expected_errors = item.get("errors", [])
            description = str(item.get("description", ""))
            cases.append({
                "case_id": f"{suite}#{case_idx:04d}",
                "suite": suite,
                "case_idx": case_idx,
                "is_xml_violation": is_xml,
                "double_escaped": dbl,
                "description": description,
                "input": safe_input,
                "initial_states_json": _compact_json(initial_states),
                "last_start_tag": last_start_tag,
                "expected_tokens_json": _compact_json(expected_tokens),
                "expected_errors_json": _compact_json(expected_errors),
            })
            case_idx += 1
    return cases, errors


def _finalize_tree_case(
    suite: str,
    case_idx: int,
    cur: Dict[str, Any],
) -> Dict[str, Any]:
    doc_lines: List[str] = list(cur["document"])
    if doc_lines and doc_lines[-1] == "":
        doc_lines.pop()

    if cur["script_on"] and not cur["script_off"]:
        scripting_flag = "on"
    elif cur["script_off"] and not cur["script_on"]:
        scripting_flag = "off"
    else:
        scripting_flag = "both"

    err_lines = [line for line in cur["errors"] if line != ""]
    new_err_lines = [line for line in cur["new_errors"] if line != ""]
    frag = "\n".join(cur["document_fragment"]).strip()
    desc = "\n".join(cur["description"]).strip()
    data_html, _ = _ensure_utf8_safe("\n".join(cur["data"]))
    tree_dump, _ = _ensure_utf8_safe("\n".join(doc_lines))

    return {
        "case_id": f"{suite}#{case_idx:04d}",
        "suite": suite,
        "case_idx": case_idx,
        "description": desc,
        "data_html": data_html,
        "document_fragment": frag,
        "scripting_flag": scripting_flag,
        "iframe_srcdoc": 1 if cur["iframe_srcdoc"] else 0,
        "expected_tree_dump": tree_dump,
        "expected_errors_json": _compact_json(err_lines),
        "expected_new_errors_json": _compact_json(new_err_lines),
    }


def _new_tree_accumulator(description_lines: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "description": list(description_lines) if description_lines else [],
        "data": [],
        "errors": [],
        "new_errors": [],
        "document_fragment": [],
        "script_on": False,
        "script_off": False,
        "iframe_srcdoc": False,
        "document": [],
    }


def _parse_tree_dat(
    suite: str,
    raw_bytes: bytes,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    errors: List[str] = []
    cases: List[Dict[str, Any]] = []
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{suite}: UTF-8 decode error: {exc}")
        return cases, errors

    lines = text.replace("\r\n", "\n").split("\n")
    cur: Optional[Dict[str, Any]] = None
    section: Optional[str] = None
    pending_desc: List[str] = []
    in_pending_desc = False
    case_idx = 0

    for line_no, line in enumerate(lines, start=1):
        if line == "#description":
            if cur is not None:
                cases.append(_finalize_tree_case(suite, case_idx, cur))
                case_idx += 1
                cur = None
            pending_desc = []
            in_pending_desc = True
            section = None
            continue

        if line == "#data":
            if cur is not None:
                cases.append(_finalize_tree_case(suite, case_idx, cur))
                case_idx += 1
            cur = _new_tree_accumulator(pending_desc)
            pending_desc = []
            in_pending_desc = False
            section = "data"
            continue

        if cur is None:
            if in_pending_desc:
                pending_desc.append(line)
            elif line.strip():
                errors.append(f"{suite}:{line_no}: unexpected content before #data: {line[:40]}")
            continue

        sec_spec = _TREE_SECTION_MAP.get(line)
        if sec_spec is not None:
            sec_key, is_flag = sec_spec
            section = sec_key
            if is_flag:
                cur[sec_key] = True
            continue

        bucket = cur.get(section) if section is not None else None
        if isinstance(bucket, list):
            bucket.append(line)
        elif line.strip():
            errors.append(f"{suite}:{line_no}: unexpected line in flag section '{section}': {line[:40]}")

    if cur is not None:
        cases.append(_finalize_tree_case(suite, case_idx, cur))

    return cases, errors


def _parse_encoding_dat(
    suite: str,
    raw_bytes: bytes,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    errors: List[str] = []
    cases: List[Dict[str, Any]] = []
    lines = raw_bytes.split(b"\n")
    cur_data: Optional[List[bytes]] = None
    cur_enc: List[bytes] = []
    section: Optional[str] = None
    case_idx = 0

    def _flush() -> None:
        nonlocal case_idx
        if cur_data is None:
            return
        enc_vals = [ln.strip().decode("ascii", errors="replace").lower() for ln in cur_enc if ln.strip()]
        if not enc_vals:
            errors.append(f"{suite}[{case_idx}]: missing #encoding value")
            return
        payload = b"\n".join(cur_data)
        cases.append({
            "case_id": f"{suite}#{case_idx:04d}",
            "suite": suite,
            "case_idx": case_idx,
            "data_hex": payload.hex(),
            "data_latin1": payload.decode("latin-1"),
            "expected_encoding": enc_vals[0],
        })
        case_idx += 1

    for line in lines:
        stripped = line.rstrip(b"\r")
        if stripped == b"#data":
            _flush()
            cur_data = []
            cur_enc = []
            section = "data"
            continue
        if cur_data is not None and stripped == b"#encoding":
            section = "encoding"
            continue
        if cur_data is None:
            continue
        if section == "data":
            cur_data.append(line)
        elif section == "encoding":
            cur_enc.append(stripped)

    _flush()
    return cases, errors


def _open_tmp_sqlite(tmp_path: str) -> sqlite3.Connection:
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    os.makedirs(os.path.dirname(os.path.abspath(tmp_path)), exist_ok=True)
    conn = sqlite3.connect(tmp_path)
    conn.execute("PRAGMA journal_mode = MEMORY")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    return conn


def _finalize_atomic_sqlite(conn: sqlite3.Connection, tmp_path: str, final_path: str) -> None:
    conn.commit()
    fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.execute("PRAGMA optimize")
    conn.execute("VACUUM")
    conn.close()
    if fk_errors:
        os.remove(tmp_path)
        raise RuntimeError(f"Foreign key violations in html5_oracle_tests.db: {len(fk_errors)} ({fk_errors[:5]})")
    os.replace(tmp_path, final_path)

def _collect_wpt_tree_sources(wpt_source: str) -> List[Tuple[str, str, str, bytes]]:
    items: List[Tuple[str, str, str, bytes]] = []
    target_path = wpt_source
    if target_path.lower().endswith(".json"):
        with open(target_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        tar_rel = str(meta.get("tar_file") or "").strip() if isinstance(meta, dict) else ""
        if not tar_rel:
            raise ValueError(f"В указателе WPT-снапшота {target_path} отсутствует поле 'tar_file'")
        target_path = tar_rel if os.path.isabs(tar_rel) else os.path.normpath(os.path.join(_ROOT_DIR, tar_rel))

    if os.path.isfile(target_path) and (target_path.lower().endswith(".tar.gz") or target_path.lower().endswith(".tgz")):
        marker = "html/syntax/parsing/resources/"
        with tarfile.open(target_path, "r:gz") as tf:
            members = [m for m in tf.getmembers() if m.isfile() and m.name.endswith(".dat")]
            members.sort(key=lambda m: m.name)
            for member in members:
                norm_name = member.name.replace("\\", "/").lstrip("./")
                pos = norm_name.find(marker)
                if pos == -1:
                    continue
                rel_sub = norm_name[pos + len(marker):]
                suite_key = f"tree-construction/{rel_sub}"
                src_member = f"{os.path.relpath(target_path, _ROOT_DIR).replace(chr(92), '/')}::{norm_name}"
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                items.append((suite_key, "tree", src_member, extracted.read()))
        return items

    for root, dirs, files in os.walk(target_path):
        dirs.sort()
        for fname in sorted(files):
            if not fname.endswith(".dat"):
                continue
            full_path = os.path.join(root, fname)
            rel_sub = os.path.relpath(full_path, target_path).replace("\\", "/")
            suite_key = f"tree-construction/{rel_sub}"
            src_member = os.path.relpath(full_path, _ROOT_DIR).replace("\\", "/")
            with open(full_path, "rb") as fh:
                raw_bytes = fh.read()
            items.append((suite_key, "tree", src_member, raw_bytes))
    return items


class BuildHtml5TestsDbAutomaton(BaseAutomaton):
    NAME = "build_html5_tests_db"
    DESCRIPTION = "Индексация официальных WPT html5lib-tests из zip-архива в Read-Only SQLite БД (0 regex)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--zip-file",
            default="fetchers/external/html5lib_tests/html5lib-tests.zip",
            help="Путь к zip-архиву html5lib-tests (tokenizer/*.test, encoding/*.dat)",
        )
        self.parser.add_argument(
            "--wpt-tree-dir",
            default="fetchers/external/wpt_snapshots/latest.json",
            help="Путь к WPT снапшоту (latest.json / .tar.gz) или папке WPT tree-construction (*.dat)",
        )
        self.parser.add_argument(
            "--html-spec-db",
            default="db_v2/store/specs/whatwg-html.db",
            help="Путь к db_v2/store/specs/whatwg-html.db для верификации #anchor",
        )
        self.parser.add_argument(
            "--out-db",
            default="",
            help="Путь к выходной SQLite БД (по умолчанию <out-dir>/html5_oracle_tests.db)",
        )

    def validate_inputs(self) -> None:
        zip_cand = self.args.zip_file
        if not os.path.isfile(zip_cand) and os.path.isfile("laba_04/inputs/html5lib-tests.zip"):
            zip_cand = "laba_04/inputs/html5lib-tests.zip"
        self.zip_file = self.fail_fast_file(zip_cand, "ZIP-архив html5lib-tests")
        if os.path.isdir(self.args.wpt_tree_dir):
            self.wpt_tree_dir = self.fail_fast_dir(self.args.wpt_tree_dir, "Директория WPT tree-construction (*.dat)")
        else:
            self.wpt_tree_dir = self.fail_fast_file(self.args.wpt_tree_dir, "WPT снапшот (latest.json или .tar.gz)")
        self.html_spec_db = self.fail_fast_file(self.args.html_spec_db, "БД whatwg-html.db")
        if self.args.out_db:
            self.out_db_path = os.path.abspath(self.args.out_db)
        else:
            self.out_db_path = os.path.abspath(os.path.join(self.out_dir, "html5_oracle_tests.db"))

    def process(self) -> Dict[str, Any]:
        self.logger.to_both(f"[*] ZIP-источник: {self.zip_file}")
        self.logger.to_both(f"[*] WPT tree-construction: {self.wpt_tree_dir}")
        self.logger.to_both(f"[*] Верификация якорей по: {self.html_spec_db}")

        spec_anchors = _load_spec_anchors(self.html_spec_db)
        self.logger.to_both(f"[*] Загружено якорей whatwg-html: {len(spec_anchors)}")

        tmp_db_path = self.out_db_path + ".tmp"
        conn = _open_tmp_sqlite(tmp_db_path)

        suites_rows: List[Dict[str, Any]] = []
        parse_errors: List[str] = []
        unhandled_test_warnings: List[str] = []
        zip_other_members_warnings: List[str] = []
        unverified_anchor_issues: List[Dict[str, str]] = []

        tok_total = 0
        tok_xml_total = 0
        tree_total = 0
        tree_frag_total = 0
        enc_total = 0
        anchor_links_total = 0
        anchor_verified_total = 0

        sources: List[Tuple[str, str, str, bytes]] = []
        with zipfile.ZipFile(self.zip_file, "r") as zf:
            members = sorted(zf.infolist(), key=lambda info: info.filename)
            for info in members:
                if info.is_dir():
                    continue
                rel_path = _strip_zip_root(info.filename)
                category = _classify_member(rel_path)
                if category is None:
                    if rel_path.endswith(".test") or rel_path.endswith(".dat"):
                        unhandled_test_warnings.append(rel_path)
                    else:
                        zip_other_members_warnings.append(rel_path)
                    continue
                sources.append((rel_path, category, info.filename, zf.read(info)))

        sources.extend(_collect_wpt_tree_sources(self.wpt_tree_dir))

        for rel_path, category, source_member, raw_bytes in sources:
            sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
            self.add_probe_volume(scope=category, volume_bytes=len(raw_bytes))

            suite_errors: List[str] = []
            cases_in_suite = 0

            if category == "tokenizer":
                cases, suite_errors = _parse_tokenizer_test(rel_path, raw_bytes)
                cases_in_suite = len(cases)
                conn.execute(
                    "INSERT INTO suites(suite, category, source_member, cases_count, errors_count, sha256) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (rel_path, category, source_member, cases_in_suite, len(suite_errors), sha256_hex),
                )
                conn.executemany(
                    "INSERT INTO tokenizer_cases("
                    "case_id, suite, case_idx, is_xml_violation, double_escaped, "
                    "description, input, initial_states_json, last_start_tag, "
                    "expected_tokens_json, expected_errors_json"
                    ") VALUES ("
                    ":case_id, :suite, :case_idx, :is_xml_violation, :double_escaped, "
                    ":description, :input, :initial_states_json, :last_start_tag, "
                    ":expected_tokens_json, :expected_errors_json)",
                    cases,
                )
                tok_total += cases_in_suite
                tok_xml_total += sum(c["is_xml_violation"] for c in cases)

            elif category == "tree":
                cases, suite_errors = _parse_tree_dat(rel_path, raw_bytes)
                cases_in_suite = len(cases)
                conn.execute(
                    "INSERT INTO suites(suite, category, source_member, cases_count, errors_count, sha256) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (rel_path, category, source_member, cases_in_suite, len(suite_errors), sha256_hex),
                )
                conn.executemany(
                    "INSERT INTO tree_cases("
                    "case_id, suite, case_idx, description, data_html, document_fragment, scripting_flag, "
                    "iframe_srcdoc, expected_tree_dump, expected_errors_json, expected_new_errors_json"
                    ") VALUES ("
                    ":case_id, :suite, :case_idx, :description, :data_html, :document_fragment, :scripting_flag, "
                    ":iframe_srcdoc, :expected_tree_dump, :expected_errors_json, :expected_new_errors_json)",
                    cases,
                )
                tree_total += cases_in_suite
                tree_frag_total += sum(1 for c in cases if c["document_fragment"])

            elif category == "encoding":
                cases, suite_errors = _parse_encoding_dat(rel_path, raw_bytes)
                cases_in_suite = len(cases)
                conn.execute(
                    "INSERT INTO suites(suite, category, source_member, cases_count, errors_count, sha256) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (rel_path, category, source_member, cases_in_suite, len(suite_errors), sha256_hex),
                )
                conn.executemany(
                    "INSERT INTO encoding_cases("
                    "case_id, suite, case_idx, data_hex, data_latin1, expected_encoding"
                    ") VALUES ("
                    ":case_id, :suite, :case_idx, :data_hex, :data_latin1, :expected_encoding)",
                    cases,
                )
                enc_total += cases_in_suite

            parse_errors.extend(suite_errors)

            anchors_for_suite = list(_CATEGORY_DEFAULT_ANCHORS.get(category, []))
            for extra_anchor in _SUITE_SPECIFIC_ANCHORS.get(rel_path, []):
                if extra_anchor not in anchors_for_suite:
                    anchors_for_suite.append(extra_anchor)

            for anchor in anchors_for_suite:
                verified = 1 if anchor in spec_anchors else 0
                conn.execute(
                    "INSERT INTO anchor_test_map(suite, spec_id, anchor, verified_in_spec) "
                    "VALUES (?, ?, ?, ?)",
                    (rel_path, "whatwg-html", anchor, verified),
                )
                anchor_links_total += 1
                if verified:
                    anchor_verified_total += 1
                else:
                    unverified_anchor_issues.append({"suite": rel_path, "anchor": anchor})

            suites_rows.append({
                "file": rel_path,
                "category": category,
                "cases_count": cases_in_suite,
                "errors_count": len(suite_errors),
                "bytes": len(raw_bytes),
            })

        meta_pairs = [
            ("schema_version", "1.0.0"),
            ("source_zip", os.path.relpath(self.zip_file, _ROOT_DIR).replace("\\", "/")),
            ("suites_count", str(len(suites_rows))),
            ("tokenizer_cases_count", str(tok_total)),
            ("tree_cases_count", str(tree_total)),
            ("encoding_cases_count", str(enc_total)),
            ("anchor_links_count", str(anchor_links_total)),
            ("anchor_verified_count", str(anchor_verified_total)),
        ]
        conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", meta_pairs)
        _finalize_atomic_sqlite(conn, tmp_db_path, self.out_db_path)

        db_size_bytes = os.path.getsize(self.out_db_path)
        rel_db = os.path.relpath(self.out_db_path, _ROOT_DIR).replace("\\", "/")

        self.logger.to_both(
            f"[OK] SQLite собран: {rel_db} ({db_size_bytes:,} B) | "
            f"suites={len(suites_rows)} | tok={tok_total} (xml={tok_xml_total}) | "
            f"tree={tree_total} (frag={tree_frag_total}) | enc={enc_total} | "
            f"anchors={anchor_verified_total}/{anchor_links_total} | "
            f"parse_errors={len(parse_errors)} | unhandled={len(unhandled_test_warnings)}"
        )

        return {
            "file": rel_db,
            "db_size_bytes": db_size_bytes,
            "suites_count": len(suites_rows),
            "tokenizer_cases_count": tok_total,
            "tokenizer_xml_violation_count": tok_xml_total,
            "tree_cases_count": tree_total,
            "tree_fragment_cases_count": tree_frag_total,
            "encoding_cases_count": enc_total,
            "total_cases": tok_total + tree_total + enc_total,
            "anchor_links_count": anchor_links_total,
            "anchor_verified_count": anchor_verified_total,
            "parse_errors": parse_errors,
            "parse_errors_count": len(parse_errors),
            "unhandled_test_warnings": unhandled_test_warnings,
            "unhandled_test_warnings_count": len(unhandled_test_warnings),
            "zip_other_members_warnings": zip_other_members_warnings,
            "zip_other_members_warnings_count": len(zip_other_members_warnings),
            "unverified_anchor_issues": unverified_anchor_issues,
            "unverified_anchor_issues_count": len(unverified_anchor_issues),
            "suites": suites_rows,
        }


if __name__ == "__main__":
    BuildHtml5TestsDbAutomaton().run()
