#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/run_l1_gate.py — WPT-гейт Слоя L1 (Input Stream Preprocessing + Character References)
против tokenizer/namedEntities.test, tokenizer/numericEntities.test и tokenizer/entities.test
из laba_04/out/html5_oracle_tests.db (0 regex).
"""

import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
_PARSER_DIR = os.path.join(_SCRIPT_DIR, "html5_parser")
for _p in (_TOOLS_DIR, _PARSER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton
from entities import EntityTables, consume_character_reference
from input_stream import InputStream, decode_double_escaped, preprocess_input_stream


L1_SUITES = (
    "tokenizer/namedEntities.test",
    "tokenizer/numericEntities.test",
    "tokenizer/entities.test",
)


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


def _run_l1_data_state(raw_input: str, tables: EntityTables) -> Tuple[List[Any], List[str]]:
    """Запускает чистый L1 (Input Stream Preprocessing + Data state character references)."""
    err_codes: List[str] = []

    def _on_pre_err(code: str, _line: int, _col: int) -> None:
        err_codes.append(code)

    def _on_tok_err(code: str) -> None:
        err_codes.append(code)

    clean = preprocess_input_stream(raw_input, _on_pre_err)
    stream = InputStream(clean)
    chars: List[str] = []

    while not stream.eof():
        ch = stream.consume()
        if ch is None:
            break
        if ch == "&":
            chars.append(consume_character_reference(stream, tables, in_attribute=False, emit_error=_on_tok_err))
        elif ch == "\u0000":
            err_codes.append("unexpected-null-character")
            chars.append(ch)
        else:
            chars.append(ch)

    joined = "".join(chars)
    tokens: List[Any] = [["Character", joined]] if joined else []
    return tokens, err_codes


class RunL1GateAutomaton(BaseAutomaton):
    NAME = "run_l1_gate"
    DESCRIPTION = "WPT-гейт Слоя L1 (Input + Named/Numeric Entities) на 4 626 кейсах html5lib-tests (0 regex)"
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

    def validate_inputs(self) -> None:
        self.tests_db = self.fail_fast_file(self.args.tests_db, "БД html5_oracle_tests.db")
        self.tables_json = self.fail_fast_file(self.args.tables_json, "Таблицы html5_spec_tables.json")

    def process(self) -> Dict[str, Any]:
        tables = EntityTables(self.tables_json)
        self.logger.to_both(
            f"[*] Загружены таблицы L1: named={tables.named_count}, win1252={len(tables.win1252_replacements)}"
        )

        conn = sqlite3.connect(f"file:{self.tests_db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            placeholders = ",".join("?" for _ in L1_SUITES)
            rows = conn.execute(
                f"SELECT case_id, suite, case_idx, double_escaped, description, input, "
                f"initial_states_json, expected_tokens_json, expected_errors_json "
                f"FROM tokenizer_cases WHERE suite IN ({placeholders}) ORDER BY suite, case_idx",
                L1_SUITES,
            ).fetchall()
        finally:
            conn.close()

        suite_stats: Dict[str, Dict[str, int]] = {}
        token_failures: List[Dict[str, Any]] = []
        error_code_mismatches: List[Dict[str, Any]] = []
        deferred_to_l2: List[str] = []

        tested_count = 0
        tokens_passed = 0
        errors_passed = 0

        for row in rows:
            suite = row["suite"]
            sstat = suite_stats.setdefault(
                suite,
                {"total": 0, "tested": 0, "deferred_l2": 0, "tokens_pass": 0, "errors_pass": 0},
            )
            sstat["total"] += 1

            dbl = bool(row["double_escaped"])
            raw_input = decode_double_escaped(row["input"]) if dbl else row["input"]
            initial_states = json.loads(row["initial_states_json"])

            if "<" in raw_input or initial_states != ["Data state"]:
                sstat["deferred_l2"] += 1
                deferred_to_l2.append(row["case_id"])
                continue

            tested_count += 1
            sstat["tested"] += 1

            exp_tokens = _decode_expected_tokens(json.loads(row["expected_tokens_json"]), dbl)
            exp_err_objs = json.loads(row["expected_errors_json"])
            exp_err_codes = [str(e.get("code", "")) for e in exp_err_objs if isinstance(e, dict)]

            act_tokens, act_err_codes = _run_l1_data_state(raw_input, tables)

            if act_tokens == exp_tokens:
                tokens_passed += 1
                sstat["tokens_pass"] += 1
            else:
                token_failures.append({
                    "case_id": row["case_id"],
                    "suite": suite,
                    "description": row["description"],
                    "input_repr": repr(raw_input[:80]),
                    "expected_repr": repr(exp_tokens)[:120],
                    "actual_repr": repr(act_tokens)[:120],
                })

            if act_err_codes == exp_err_codes:
                errors_passed += 1
                sstat["errors_pass"] += 1
            else:
                error_code_mismatches.append({
                    "case_id": row["case_id"],
                    "suite": suite,
                    "input_repr": repr(raw_input[:80]),
                    "expected_errors": exp_err_codes,
                    "actual_errors": act_err_codes,
                })

        tok_rate = round(100.0 * tokens_passed / tested_count, 2) if tested_count else 0.0
        err_rate = round(100.0 * errors_passed / tested_count, 2) if tested_count else 0.0

        suite_rows = [
            {
                "file": k,
                "total_cases": v["total"],
                "tested_cases": v["tested"],
                "deferred_l2_cases": v["deferred_l2"],
                "tokens_passed": v["tokens_pass"],
                "tokens_pass_pct": round(100.0 * v["tokens_pass"] / v["tested"], 2) if v["tested"] else 0.0,
                "errors_passed": v["errors_pass"],
                "errors_pass_pct": round(100.0 * v["errors_pass"] / v["tested"], 2) if v["tested"] else 0.0,
            }
            for k, v in sorted(suite_stats.items())
        ]

        self.logger.to_both(
            f"[OK] WPT-гейт Слоя L1: tokens={tokens_passed}/{tested_count} ({tok_rate}%) | "
            f"errors={errors_passed}/{tested_count} ({err_rate}%) | "
            f"deferred_to_l2={len(deferred_to_l2)} | "
            f"token_failures={len(token_failures)} | error_mismatches={len(error_code_mismatches)}"
        )

        return {
            "total_cases": len(rows),
            "tested_cases": tested_count,
            "deferred_to_l2_count": len(deferred_to_l2),
            "tokens_passed": tokens_passed,
            "tokens_pass_rate_pct": tok_rate,
            "errors_passed": errors_passed,
            "errors_pass_rate_pct": err_rate,
            "token_failures_issues": token_failures,
            "token_failures_issues_count": len(token_failures),
            "error_code_mismatches_issues": error_code_mismatches,
            "error_code_mismatches_issues_count": len(error_code_mismatches),
            "suites": suite_rows,
            "suites_count": len(suite_rows),
        }


if __name__ == "__main__":
    RunL1GateAutomaton().run()
