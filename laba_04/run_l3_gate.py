#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/run_l3_gate.py — Полный WPT-гейт Слоя L3 (Minimal DOM + Tree Construction)
против всех 1 973 tree_cases из laba_04/out/html5_oracle_tests.db (0 regex).
"""

import os
import sqlite3
import sys
from typing import Any, Dict, List

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
_PARSER_DIR = os.path.join(_SCRIPT_DIR, "html5_parser")
for _p in (_TOOLS_DIR, _PARSER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton
from dom import serialize_html5lib_tree
from tree_foreign import Html5Parser


def _first_diff_line(expected: str, actual: str) -> str:
    exp_lines = expected.split("\n")
    act_lines = actual.split("\n")
    max_len = max(len(exp_lines), len(act_lines))
    for i in range(max_len):
        e = exp_lines[i] if i < len(exp_lines) else "<EOF>"
        a = act_lines[i] if i < len(act_lines) else "<EOF>"
        if e != a:
            return f"L{i + 1}: exp={e[:80]!r} vs act={a[:80]!r}"
    return ""


class RunL3GateAutomaton(BaseAutomaton):
    NAME = "run_l3_gate"
    DESCRIPTION = "Полный WPT-гейт Слоя L3 (HTML5 Tree Construction + DOM) на всех 1 973 tree_cases (0 regex)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--tests-db",
            default="laba_04/out/html5_oracle_tests.db",
            help="Путь к SQLite БД WPT/html5lib-tests",
        )
        self.parser.add_argument(
            "--tables-json",
            default="laba_04/out/html5_spec_tables.json",
            help="Путь к SSOT JSON-таблицам html5_spec_tables.json",
        )
        self.parser.add_argument("--suite", default="", help="Фильтр по конкретному сьюту")
        self.parser.add_argument("--limit", type=int, default=0, help="Лимит кейсов (0 = все)")

    def validate_inputs(self) -> None:
        self.tests_db = self.fail_fast_file(self.args.tests_db, "БД html5_oracle_tests.db")
        self.tables_json = self.fail_fast_file(self.args.tables_json, "Таблицы html5_spec_tables.json")

    def process(self) -> Dict[str, Any]:
        parser = Html5Parser(self.tables_json)
        self.logger.to_both(
            f"[*] Парсер L1+L2+L3 готов: named_entities={parser.entity_tables.named_count} | "
            f"special_html={len(parser.elem_sets.special_html)} | "
            f"modes={len(parser.mode_dispatch)}"
        )

        conn = sqlite3.connect(f"file:{self.tests_db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            sql = (
                "SELECT case_id, suite, case_idx, data_html, document_fragment, "
                "scripting_flag, expected_tree_dump "
                "FROM tree_cases "
            )
            params: List[Any] = []
            if self.args.suite:
                sql += "WHERE suite = ? "
                params.append(self.args.suite)
            sql += "ORDER BY suite, case_idx"
            if self.args.limit > 0:
                sql += " LIMIT ?"
                params.append(self.args.limit)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

        suite_stats: Dict[str, Dict[str, int]] = {}
        bucket_stats: Dict[str, Dict[str, int]] = {}
        mismatches: List[Dict[str, Any]] = []

        passed_total = 0
        for row in rows:
            suite = row["suite"]
            frag_ctx = row["document_fragment"] or ""
            script_flag = row["scripting_flag"]
            scripting = script_flag == "on"
            bucket = ("fragment" if frag_ctx else "document") + "_" + script_flag

            sstat = suite_stats.setdefault(suite, {"total": 0, "passed": 0, "failed": 0})
            bstat = bucket_stats.setdefault(bucket, {"total": 0, "passed": 0, "failed": 0})
            sstat["total"] += 1
            bstat["total"] += 1

            if frag_ctx:
                root = parser.parse_fragment(row["data_html"], frag_ctx, scripting=scripting)
            else:
                root = parser.parse_document(row["data_html"], scripting=scripting)

            actual_dump = serialize_html5lib_tree(root)
            if actual_dump == row["expected_tree_dump"]:
                passed_total += 1
                sstat["passed"] += 1
                bstat["passed"] += 1
            else:
                sstat["failed"] += 1
                bstat["failed"] += 1
                mismatches.append({
                    "case_id": row["case_id"],
                    "suite": suite,
                    "bucket": bucket,
                    "document_fragment": frag_ctx,
                    "scripting_flag": script_flag,
                    "data_html_sample": row["data_html"][:120],
                    "first_diff": _first_diff_line(row["expected_tree_dump"], actual_dump),
                })

        total_cases = len(rows)
        pass_rate = round(100.0 * passed_total / total_cases, 2) if total_cases else 0.0

        bucket_rows = [
            {
                "bucket": k,
                "cases_count": v["total"],
                "passed_count": v["passed"],
                "failed_count": v["failed"],
                "pass_rate_pct": round(100.0 * v["passed"] / v["total"], 2) if v["total"] else 0.0,
            }
            for k, v in sorted(bucket_stats.items())
        ]
        suite_rows = [
            {
                "file": k,
                "cases_count": v["total"],
                "passed_count": v["passed"],
                "failed_count": v["failed"],
                "pass_rate_pct": round(100.0 * v["passed"] / v["total"], 2) if v["total"] else 0.0,
            }
            for k, v in sorted(suite_stats.items())
        ]

        self.logger.to_both(
            f"[OK] WPT-гейт Слоя L3 (L1+L2+L3): {passed_total}/{total_cases} ({pass_rate}%) | "
            f"mismatches={len(mismatches)} | suites={len(suite_rows)}"
        )

        return {
            "cases_count": total_cases,
            "passed_count": passed_total,
            "pass_rate_pct": pass_rate,
            "mismatches_issues": mismatches,
            "mismatches_issues_count": len(mismatches),
            "buckets": bucket_rows,
            "buckets_count": len(bucket_rows),
            "suites": suite_rows,
            "suites_count": len(suite_rows),
        }


if __name__ == "__main__":
    RunL3GateAutomaton().run()
