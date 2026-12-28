#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/run_l2_gate.py — Полный WPT-гейт Слоя L2 (Table-Driven HTML5 Tokenizer)
на всех стандартных сьютах tokenizer/*.test из laba_04/out/html5_oracle_tests.db (0 regex).
"""

import json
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
from entities import EntityTables
from input_stream import decode_double_escaped
from tokenizer import ALL_TOKENIZER_STATES, Html5Tokenizer


def _decode_expected_tokens(tokens: Any, double_escaped: bool) -> Any:
    if not double_escaped:
        return tokens
    if isinstance(tokens, str):
        return decode_double_escaped(tokens)
    if isinstance(tokens, list):
        return [_decode_expected_tokens(x, True) for x in tokens]
    if isinstance(tokens, dict):
        return {
            decode_double_escaped(str(k)): _decode_expected_tokens(v, True)
            for k, v in tokens.items()
        }
    return tokens


def _merge_adjacent_characters(tokens: List[Any]) -> List[Any]:
    out: List[Any] = []
    for tok in tokens:
        if (
            isinstance(tok, list)
            and len(tok) == 2
            and tok[0] == "Character"
            and out
            and isinstance(out[-1], list)
            and len(out[-1]) == 2
            and out[-1][0] == "Character"
        ):
            out[-1][1] += tok[1]
        else:
            out.append(list(tok) if isinstance(tok, list) else tok)
    return out


class RunL2GateAutomaton(BaseAutomaton):
    NAME = "run_l2_gate"
    DESCRIPTION = "Полный WPT-гейт Слоя L2 (Table-Driven HTML5 Tokenizer) на всех tokenizer/*.test (0 regex)"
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

    def validate_inputs(self) -> None:
        self.tests_db = self.fail_fast_file(self.args.tests_db, "БД html5_oracle_tests.db")
        self.tables_json = self.fail_fast_file(self.args.tables_json, "Таблицы html5_spec_tables.json")

    def process(self) -> Dict[str, Any]:
        tables = EntityTables(self.tables_json)
        tokenizer = Html5Tokenizer(tables)
        self.logger.to_both(
            f"[*] Токенизатор L2 готов: states={len(ALL_TOKENIZER_STATES)} | "
            f"named_entities={tables.named_count} | win1252={len(tables.win1252_replacements)}"
        )

        conn = sqlite3.connect(f"file:{self.tests_db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            sql = (
                "SELECT case_id, suite, case_idx, double_escaped, description, input, "
                "initial_states_json, last_start_tag, expected_tokens_json, expected_errors_json "
                "FROM tokenizer_cases WHERE is_xml_violation = 0 "
            )
            params: List[Any] = []
            if self.args.suite:
                sql += "AND suite = ? "
                params.append(self.args.suite)
            sql += "ORDER BY suite, case_idx"
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

        suite_stats: Dict[str, Dict[str, int]] = {}
        token_failures: List[Dict[str, Any]] = []
        error_mismatches: List[Dict[str, Any]] = []

        total_runs = 0
        tokens_passed = 0
        errors_passed = 0

        for row in rows:
            suite = row["suite"]
            sstat = suite_stats.setdefault(
                suite,
                {"cases": 0, "runs": 0, "tokens_pass": 0, "errors_pass": 0},
            )
            sstat["cases"] += 1

            dbl = bool(row["double_escaped"])
            raw_input = decode_double_escaped(row["input"]) if dbl else row["input"]
            initial_states = json.loads(row["initial_states_json"])
            last_start_tag = row["last_start_tag"] or ""
            exp_tokens = _merge_adjacent_characters(
                _decode_expected_tokens(json.loads(row["expected_tokens_json"]), dbl)
            )
            exp_err_objs = json.loads(row["expected_errors_json"])
            exp_err_codes = [str(e.get("code", "")) for e in exp_err_objs if isinstance(e, dict)]

            for init_state in initial_states:
                total_runs += 1
                sstat["runs"] += 1

                act_tokens, act_err_codes = tokenizer.tokenize(
                    raw_input,
                    initial_state=init_state,
                    last_start_tag=last_start_tag,
                )

                if act_tokens == exp_tokens:
                    tokens_passed += 1
                    sstat["tokens_pass"] += 1
                else:
                    token_failures.append({
                        "case_id": row["case_id"],
                        "suite": suite,
                        "initial_state": init_state,
                        "last_start_tag": last_start_tag,
                        "description": row["description"],
                        "input_repr": repr(raw_input[:80]),
                        "expected_repr": repr(exp_tokens)[:140],
                        "actual_repr": repr(act_tokens)[:140],
                    })

                if act_err_codes == exp_err_codes:
                    errors_passed += 1
                    sstat["errors_pass"] += 1
                else:
                    error_mismatches.append({
                        "case_id": row["case_id"],
                        "suite": suite,
                        "initial_state": init_state,
                        "description": row["description"],
                        "input_repr": repr(raw_input[:80]),
                        "expected_errors": exp_err_codes,
                        "actual_errors": act_err_codes,
                    })

        tok_rate = round(100.0 * tokens_passed / total_runs, 2) if total_runs else 0.0
        err_rate = round(100.0 * errors_passed / total_runs, 2) if total_runs else 0.0

        suite_rows = [
            {
                "file": k,
                "cases_count": v["cases"],
                "runs_count": v["runs"],
                "tokens_passed": v["tokens_pass"],
                "tokens_pass_pct": round(100.0 * v["tokens_pass"] / v["runs"], 2) if v["runs"] else 0.0,
                "errors_passed": v["errors_pass"],
                "errors_pass_pct": round(100.0 * v["errors_pass"] / v["runs"], 2) if v["runs"] else 0.0,
            }
            for k, v in sorted(suite_stats.items())
        ]

        self.logger.to_both(
            f"[OK] WPT-гейт Слоя L2: tokens={tokens_passed}/{total_runs} ({tok_rate}%) | "
            f"errors={errors_passed}/{total_runs} ({err_rate}%) | "
            f"token_failures={len(token_failures)} | error_mismatches={len(error_mismatches)}"
        )

        return {
            "states_implemented_count": len(ALL_TOKENIZER_STATES),
            "cases_count": len(rows),
            "runs_count": total_runs,
            "tokens_passed": tokens_passed,
            "tokens_pass_rate_pct": tok_rate,
            "errors_passed": errors_passed,
            "errors_pass_rate_pct": err_rate,
            "token_failures_issues": token_failures,
            "token_failures_issues_count": len(token_failures),
            "error_mismatches_issues": error_mismatches,
            "error_mismatches_issues_count": len(error_mismatches),
            "suites": suite_rows,
            "suites_count": len(suite_rows),
        }


if __name__ == "__main__":
    RunL2GateAutomaton().run()
