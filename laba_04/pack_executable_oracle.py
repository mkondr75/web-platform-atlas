#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/pack_executable_oracle.py — Шаг 4.4: Упаковка «Слоя 3 (Executable Oracle)».
Привязывает проверенные модули, функции и декларативные таблицы HTML5-DOM парсера
(L1 + L2 + L3) к их каноническим #anchor в db_v2/store/specs/ (whatwg-html.db, whatwg-infra.db)
вместе с фактическими метриками WPT PASS и CEF/Chrome Oracle PASS (0 regex).
"""

import hashlib
import os
import sqlite3
import sys
from typing import Any, Dict, List, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from io_kit import atomic_write_json, discover_latest_artifact, read_json


ORACLE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oracle_bindings (
    binding_id       TEXT PRIMARY KEY,
    layer            TEXT NOT NULL,
    spec_id          TEXT NOT NULL,
    anchor           TEXT NOT NULL,
    verified_in_spec INTEGER NOT NULL DEFAULT 0,
    impl_file        TEXT NOT NULL,
    impl_symbol      TEXT NOT NULL,
    impl_sha256      TEXT NOT NULL,
    wpt_gate_name    TEXT NOT NULL,
    wpt_passed       INTEGER NOT NULL,
    wpt_total        INTEGER NOT NULL,
    wpt_pass_pct     REAL NOT NULL,
    cef_passed       INTEGER NOT NULL DEFAULT 0,
    cef_total        INTEGER NOT NULL DEFAULT 0,
    cef_pass_pct     REAL NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_oracle_spec_anchor ON oracle_bindings(spec_id, anchor);
CREATE INDEX IF NOT EXISTS idx_oracle_layer ON oracle_bindings(layer);
"""


# Декларативная карта привязки проверенных модулей и таблиц к каноническим #anchor спеки
EXECUTABLE_BINDINGS: List[Dict[str, str]] = [
    {
        "binding_id": "L1_ascii_whitespace",
        "layer": "L1_input_entities",
        "spec_id": "whatwg-infra",
        "anchor": "ascii-whitespace",
        "impl_file": "laba_04/html5_parser/input_stream.py",
        "impl_symbol": "is_ascii_whitespace",
        "gate": "l1",
    },
    {
        "binding_id": "L1_input_preprocessing",
        "layer": "L1_input_entities",
        "spec_id": "whatwg-html",
        "anchor": "preprocessing-the-input-stream",
        "impl_file": "laba_04/html5_parser/input_stream.py",
        "impl_symbol": "preprocess_input_stream",
        "gate": "l1",
    },
    {
        "binding_id": "L1_named_character_references_table",
        "layer": "L1_input_entities",
        "spec_id": "whatwg-html",
        "anchor": "named-character-references",
        "impl_file": "laba_04/out/html5_spec_tables.json",
        "impl_symbol": "named_character_references",
        "gate": "l1",
    },
    {
        "binding_id": "L1_character_reference_state",
        "layer": "L1_input_entities",
        "spec_id": "whatwg-html",
        "anchor": "character-reference-state",
        "impl_file": "laba_04/html5_parser/entities.py",
        "impl_symbol": "consume_character_reference",
        "gate": "l1",
    },
    {
        "binding_id": "L1_numeric_character_reference_end",
        "layer": "L1_input_entities",
        "spec_id": "whatwg-html",
        "anchor": "numeric-character-reference-end-state",
        "impl_file": "laba_04/html5_parser/entities.py",
        "impl_symbol": "_finalize_numeric_codepoint",
        "gate": "l1",
    },
    {
        "binding_id": "L2_tokenization",
        "layer": "L2_tokenizer",
        "spec_id": "whatwg-html",
        "anchor": "tokenization",
        "impl_file": "laba_04/html5_parser/tokenizer.py",
        "impl_symbol": "Html5Tokenizer",
        "gate": "l2",
    },
    {
        "binding_id": "L2_doctype_and_comments",
        "layer": "L2_tokenizer",
        "spec_id": "whatwg-html",
        "anchor": "markup-declaration-open-state",
        "impl_file": "laba_04/html5_parser/tokenizer_doctype.py",
        "impl_symbol": "DOCTYPE_COMMENT_STATES",
        "gate": "l2",
    },
    {
        "binding_id": "L2_processing_instructions",
        "layer": "L2_tokenizer",
        "spec_id": "whatwg-html",
        "anchor": "processing-instruction-open-state",
        "impl_file": "laba_04/html5_parser/tokenizer_doctype.py",
        "impl_symbol": "state_pi_open",
        "gate": "l2",
    },
    {
        "binding_id": "L3_dom_model",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "tree-construction",
        "impl_file": "laba_04/html5_parser/dom.py",
        "impl_symbol": "serialize_html5lib_tree",
        "gate": "l3",
    },
    {
        "binding_id": "L3_special_elements",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "special",
        "impl_file": "laba_04/html5_parser/tree_core.py",
        "impl_symbol": "SpecElementSets.is_special",
        "gate": "l3",
    },
    {
        "binding_id": "L3_formatting_elements",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "formatting",
        "impl_file": "laba_04/html5_parser/tree_core.py",
        "impl_symbol": "SpecElementSets.is_formatting",
        "gate": "l3",
    },
    {
        "binding_id": "L3_adoption_agency",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "adoption-agency-algorithm",
        "impl_file": "laba_04/html5_parser/tree_core.py",
        "impl_symbol": "TreeBuilderCore.adoption_agency",
        "gate": "l3",
    },
    {
        "binding_id": "L3_head_and_doc_modes",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "parsing-main-inhead",
        "impl_file": "laba_04/html5_parser/tree_modes_head.py",
        "impl_symbol": "HEAD_AND_DOC_MODES",
        "gate": "l3",
    },
    {
        "binding_id": "L3_in_body_mode",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "parsing-main-inbody",
        "impl_file": "laba_04/html5_parser/tree_modes_body.py",
        "impl_symbol": "mode_in_body",
        "gate": "l3",
    },
    {
        "binding_id": "L3_table_and_template_modes",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "parsing-main-intable",
        "impl_file": "laba_04/html5_parser/tree_modes_table.py",
        "impl_symbol": "TABLE_AND_TEMPLATE_MODES",
        "gate": "l3",
    },
    {
        "binding_id": "L3_foreign_and_fragment",
        "layer": "L3_tree_dom",
        "spec_id": "whatwg-html",
        "anchor": "parsing-main-inforeign",
        "impl_file": "laba_04/html5_parser/tree_foreign.py",
        "impl_symbol": "Html5Parser",
        "gate": "l3",
    },
]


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


def _file_sha256(rel_path: str) -> str:
    full = os.path.join(_ROOT_DIR, rel_path)
    with open(full, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


class PackExecutableOracleAutomaton(BaseAutomaton):
    NAME = "pack_executable_oracle"
    DESCRIPTION = "Упаковка Слоя 3 (Executable Oracle) HTML5-DOM с привязкой к #anchor и доказательствами WPT + CEF (0 regex)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--html-spec-db",
            default="db_v2/store/specs/whatwg-html.db",
            help="Путь к db_v2/store/specs/whatwg-html.db",
        )
        self.parser.add_argument(
            "--infra-spec-db",
            default="db_v2/store/specs/whatwg-infra.db",
            help="Путь к db_v2/store/specs/whatwg-infra.db",
        )
        self.parser.add_argument(
            "--artifacts-dir",
            default="laba_04/out",
            help="Папка с последними SSOT JSON отчётами гейтов (run_l1_gate, run_l2_gate, run_l3_gate, cef_dom_oracle)",
        )

    def validate_inputs(self) -> None:
        self.html_spec_db = self.fail_fast_file(self.args.html_spec_db, "БД whatwg-html.db")
        self.infra_spec_db = self.fail_fast_file(self.args.infra_spec_db, "БД whatwg-infra.db")
        self.artifacts_dir = self.fail_fast_dir(self.args.artifacts_dir, "Папка артефактов laba_04/out")

        self.l1_json = discover_latest_artifact(self.artifacts_dir, "run_l1_gate", ".json")
        self.l2_json = discover_latest_artifact(self.artifacts_dir, "run_l2_gate", ".json")
        self.l3_json = discover_latest_artifact(self.artifacts_dir, "run_l3_gate", ".json")
        self.cef_json = discover_latest_artifact(self.artifacts_dir, "cef_dom_oracle", ".json")
        for label, p in (
            ("run_l1_gate", self.l1_json),
            ("run_l2_gate", self.l2_json),
            ("run_l3_gate", self.l3_json),
            ("cef_dom_oracle", self.cef_json),
        ):
            if not p:
                raise RuntimeError(f"Не найден SSOT JSON артефакт для {label} в {self.artifacts_dir}")

    def process(self) -> Dict[str, Any]:
        l1_doc = read_json(self.l1_json)["data"]
        l2_doc = read_json(self.l2_json)["data"]
        l3_doc = read_json(self.l3_json)["data"]
        cef_doc = read_json(self.cef_json)["data"]

        spec_anchors: Dict[str, Set[str]] = {
            "whatwg-html": _load_spec_anchors(self.html_spec_db),
            "whatwg-infra": _load_spec_anchors(self.infra_spec_db),
        }

        gate_metrics: Dict[str, Tuple[str, int, int, float]] = {
            "l1": ("run_l1_gate", int(l1_doc["tokens_passed"]), int(l1_doc["tested_cases"]), float(l1_doc["tokens_pass_rate_pct"])),
            "l2": ("run_l2_gate", int(l2_doc["tokens_passed"]), int(l2_doc["runs_count"]), float(l2_doc["tokens_pass_rate_pct"])),
            "l3": ("run_l3_gate", int(l3_doc["passed_count"]), int(l3_doc["cases_count"]), float(l3_doc["pass_rate_pct"])),
        }
        cef_passed = int(cef_doc["matched_count"])
        cef_total = int(cef_doc["cases_count"])
        cef_pct = float(cef_doc["match_rate_pct"])

        bindings_out: List[Dict[str, Any]] = []
        unverified_issues: List[Dict[str, str]] = []
        verified_count = 0

        for item in EXECUTABLE_BINDINGS:
            spec_id = item["spec_id"]
            anchor = item["anchor"]
            verified = 1 if anchor in spec_anchors.get(spec_id, set()) else 0
            if verified:
                verified_count += 1
            else:
                unverified_issues.append({"spec_id": spec_id, "anchor": anchor, "binding_id": item["binding_id"]})

            gate_name, wpt_p, wpt_t, wpt_pct = gate_metrics[item["gate"]]
            use_cef = item["gate"] == "l3"
            bindings_out.append({
                "binding_id": item["binding_id"],
                "layer": item["layer"],
                "spec_id": spec_id,
                "anchor": anchor,
                "verified_in_spec": verified,
                "impl_file": item["impl_file"],
                "impl_symbol": item["impl_symbol"],
                "impl_sha256": _file_sha256(item["impl_file"]),
                "wpt_gate_name": gate_name,
                "wpt_passed": wpt_p,
                "wpt_total": wpt_t,
                "wpt_pass_pct": wpt_pct,
                "cef_passed": cef_passed if use_cef else 0,
                "cef_total": cef_total if use_cef else 0,
                "cef_pass_pct": cef_pct if use_cef else 0.0,
            })

        out_db_path = os.path.abspath(os.path.join(self.out_dir, "html5_executable_oracle.db"))
        tmp_db_path = out_db_path + ".tmp"
        if os.path.exists(tmp_db_path):
            os.remove(tmp_db_path)
        conn = sqlite3.connect(tmp_db_path)
        conn.executescript(ORACLE_SCHEMA_SQL)
        conn.executemany(
            "INSERT INTO oracle_bindings("
            "binding_id, layer, spec_id, anchor, verified_in_spec, impl_file, impl_symbol, "
            "impl_sha256, wpt_gate_name, wpt_passed, wpt_total, wpt_pass_pct, "
            "cef_passed, cef_total, cef_pass_pct"
            ") VALUES ("
            ":binding_id, :layer, :spec_id, :anchor, :verified_in_spec, :impl_file, :impl_symbol, "
            ":impl_sha256, :wpt_gate_name, :wpt_passed, :wpt_total, :wpt_pass_pct, "
            ":cef_passed, :cef_total, :cef_pass_pct)",
            bindings_out,
        )
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", "1.0.0"),
                ("bindings_count", str(len(bindings_out))),
                ("verified_anchors_count", str(verified_count)),
                ("l1_wpt_pass", f"{l1_doc['tokens_passed']}/{l1_doc['tested_cases']} ({l1_doc['tokens_pass_rate_pct']}%)"),
                ("l2_wpt_pass", f"{l2_doc['tokens_passed']}/{l2_doc['runs_count']} ({l2_doc['tokens_pass_rate_pct']}%)"),
                ("l3_wpt_pass", f"{l3_doc['passed_count']}/{l3_doc['cases_count']} ({l3_doc['pass_rate_pct']}%)"),
                ("cef_oracle_pass", f"{cef_passed}/{cef_total} ({cef_pct}%)"),
            ],
        )
        conn.commit()
        conn.execute("VACUUM")
        conn.close()
        os.replace(tmp_db_path, out_db_path)

        out_json_path = os.path.abspath(os.path.join(self.out_dir, "html5_executable_oracle.json"))
        atomic_write_json(
            out_json_path,
            {
                "schema_version": "1.0.0",
                "evidence_sources": {
                    "l1": os.path.relpath(self.l1_json, _ROOT_DIR).replace("\\", "/"),
                    "l2": os.path.relpath(self.l2_json, _ROOT_DIR).replace("\\", "/"),
                    "l3": os.path.relpath(self.l3_json, _ROOT_DIR).replace("\\", "/"),
                    "cef": os.path.relpath(self.cef_json, _ROOT_DIR).replace("\\", "/"),
                },
                "bindings": bindings_out,
            },
            indent=2,
        )

        rel_db = os.path.relpath(out_db_path, _ROOT_DIR).replace("\\", "/")
        self.logger.to_both(
            f"[OK] Executable Oracle упакован: {rel_db} | bindings={len(bindings_out)} "
            f"(verified={verified_count}/{len(bindings_out)}) | "
            f"L1={l1_doc['tokens_pass_rate_pct']}% | L2={l2_doc['tokens_pass_rate_pct']}% | "
            f"L3={l3_doc['pass_rate_pct']}% | CEF={cef_pct}%"
        )

        return {
            "file": rel_db,
            "bindings_count": len(bindings_out),
            "verified_anchors_count": verified_count,
            "unverified_anchor_issues": unverified_issues,
            "unverified_anchor_issues_count": len(unverified_issues),
            "l1_wpt_pass_pct": float(l1_doc["tokens_pass_rate_pct"]),
            "l2_wpt_tokens_pass_pct": float(l2_doc["tokens_pass_rate_pct"]),
            "l2_wpt_errors_pass_pct": float(l2_doc["errors_pass_rate_pct"]),
            "l3_wpt_pass_pct": float(l3_doc["pass_rate_pct"]),
            "cef_oracle_pass_pct": cef_pct,
            "bindings": bindings_out,
        }


if __name__ == "__main__":
    PackExecutableOracleAutomaton().run()
