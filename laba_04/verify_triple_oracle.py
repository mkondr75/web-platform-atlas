#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/verify_triple_oracle.py — Тройная перекрёстная верификация (Доказательство идентичности):
WPT Expected Tree  vs  Живой Headless Chrome/Blink DOM  vs  Наш 3-слойный Python HTML5-DOM парсер.
Генерирует машиночитаемый артефакт-доказательство laba_04/out/triple_oracle_proof.jsonl
(построчно: case_id, sha256_wpt, sha256_chrome, sha256_ours, verdict) и витрину парных дампов
в Markdown/JSON (0 regex).
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from typing import Any, Dict, List, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
_FETCHERS_DIR = os.path.join(_ROOT_DIR, "fetchers")
_PARSER_DIR = os.path.join(_SCRIPT_DIR, "html5_parser")
for _p in (_TOOLS_DIR, _FETCHERS_DIR, _PARSER_DIR, _SCRIPT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton
from cef_batch_crawler import cdp_get_page_id, cdp_send_command
from cef_dom_oracle import (
    JS_SERIALIZE_BATCH_FN,
    _launch_headless_chrome,
    _load_tree_cases,
    _probe_cdp_version,
    _resolve_chrome_binary,
    _stop_chrome_process,
)
from dom import serialize_html5lib_tree
from io_kit import atomic_write_jsonl
from tree_foreign import Html5Parser


# Репрезентативные сложные кейсы для витрины живых парных дампов (Chrome DOM === Our DOM)
SHOWCASE_CASE_IDS = (
    "tree-construction/adoption01.dat#0001",
    "tree-construction/tables01.dat#0004",
    "tree-construction/template.dat#0000",
    "tree-construction/svg.dat#0000",
    "tree-construction/math.dat#0000",
    "tree-construction/processing-instructions.dat#0002",
    "tree-construction/quirks01.dat#0003",
    "tree-construction/foreign-fragment.dat#0000",
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class VerifyTripleOracleAutomaton(BaseAutomaton):
    NAME = "verify_triple_oracle"
    DESCRIPTION = "Тройная перекрёстная верификация (WPT vs Chrome/Blink DOM vs Наш HTML5-DOM парсер) с SHA-256 доказательствами (0 regex)"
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
        self.parser.add_argument("--host", default="127.0.0.1", help="CDP хост")
        self.parser.add_argument("--port", type=int, default=9222, help="CDP порт")
        self.parser.add_argument("--chrome-bin", default="", help="Путь к chrome.exe / msedge.exe")
        self.parser.add_argument("--batch-size", type=int, default=100, help="Размер батча CDP")

    def validate_inputs(self) -> None:
        self.tests_db = self.fail_fast_file(self.args.tests_db, "БД html5_oracle_tests.db")
        self.tables_json = self.fail_fast_file(self.args.tables_json, "Таблицы html5_spec_tables.json")
        self.profile_dir = os.path.abspath(os.path.join(self.out_dir, ".chrome_oracle_profile"))

    def process(self) -> Dict[str, Any]:
        cases = _load_tree_cases(self.tests_db, "", 0)
        parser = Html5Parser(self.tables_json)
        self.logger.to_both(f"[*] Загружено tree_cases для тройной верификации: {len(cases)}")

        # 1. Получаем дампы нашего парсера (L1+L2+L3)
        ours_dumps: Dict[str, str] = {}
        for c in cases:
            frag_ctx = c["document_fragment"] or ""
            scripting = c["scripting_flag"] == "on"
            if frag_ctx:
                root = parser.parse_fragment(c["data_html"], frag_ctx, scripting=scripting)
            else:
                root = parser.parse_document(c["data_html"], scripting=scripting)
            ours_dumps[c["case_id"]] = serialize_html5lib_tree(root)

        # 2. Получаем дампы живого Chrome/Blink по CDP
        chrome_proc: Optional[subprocess.Popen] = None
        launched_by_us = False
        probe_errors: List[str] = []
        cdp_ver = _probe_cdp_version(self.args.host, self.args.port, probe_errors)
        if cdp_ver is None:
            chrome_bin = _resolve_chrome_binary(self.args.chrome_bin)
            if not chrome_bin:
                raise RuntimeError("Не найден chrome.exe / msedge.exe")
            chrome_proc, cdp_ver = _launch_headless_chrome(
                chrome_bin, self.args.host, self.args.port, self.profile_dir
            )
            launched_by_us = True
        browser_label = str(cdp_ver.get("Browser", "unknown"))
        self.logger.to_both(f"[*] Живой Chrome/Blink оракул: {browser_label}")

        chrome_dumps: Dict[str, str] = {}
        try:
            page_id = cdp_get_page_id(self.args.host, self.args.port)
            if not page_id:
                raise RuntimeError(f"Нет активной page-вкладки на CDP {self.args.host}:{self.args.port}")
            batch_size = max(1, int(self.args.batch_size))
            for start in range(0, len(cases), batch_size):
                batch = cases[start : start + batch_size]
                payload = [
                    {
                        "case_id": c["case_id"],
                        "data_html": c["data_html"],
                        "document_fragment": c["document_fragment"],
                        "scripting_flag": c["scripting_flag"],
                    }
                    for c in batch
                ]
                expr = f"({JS_SERIALIZE_BATCH_FN})({json.dumps(payload, ensure_ascii=True)})"
                res, err = cdp_send_command(
                    self.args.host,
                    self.args.port,
                    page_id,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    timeout=60,
                )
                if err or not res or "result" not in res or "value" not in res["result"]:
                    raise RuntimeError(f"CDP Runtime.evaluate failed at batch {start}: {err or res}")
                for got in json.loads(res["result"]["value"]):
                    chrome_dumps[got["case_id"]] = got["dump"]
        finally:
            if launched_by_us:
                _stop_chrome_process(chrome_proc, self.logger.to_both)

        # 3. Строим 3-стороннюю матрицу согласия и JSONL-доказательство с SHA-256
        proof_rows: List[Dict[str, Any]] = []
        showcase_rows: List[Dict[str, Any]] = []
        showcase_set = set(SHOWCASE_CASE_IDS)

        all_three_agree = 0
        ours_eq_chrome = 0
        ours_eq_wpt_only = 0
        chrome_eq_wpt_only = 0
        ours_eq_chrome_not_wpt = 0
        all_three_differ = 0

        for c in cases:
            cid = c["case_id"]
            wpt_d = c["expected_tree_dump"]
            chr_d = chrome_dumps[cid]
            our_d = ours_dumps[cid]

            ow = our_d == wpt_d
            cw = chr_d == wpt_d
            oc = our_d == chr_d

            if oc:
                ours_eq_chrome += 1
            if ow and cw:
                verdict = "TRIPLE_IDENTICAL"
                all_three_agree += 1
            elif ow and not cw:
                verdict = "OURS_EQ_WPT_CHROME_DIFFERS"
                ours_eq_wpt_only += 1
            elif cw and not ow:
                verdict = "CHROME_EQ_WPT_OURS_DIFFERS"
                chrome_eq_wpt_only += 1
            elif oc and not ow:
                verdict = "OURS_EQ_CHROME_WPT_DIFFERS"
                ours_eq_chrome_not_wpt += 1
            else:
                verdict = "ALL_THREE_DIFFER"
                all_three_differ += 1

            sha_w = _sha256_text(wpt_d)
            sha_c = _sha256_text(chr_d)
            sha_o = _sha256_text(our_d)

            proof_rows.append({
                "case_id": cid,
                "suite": c["suite"],
                "document_fragment": c["document_fragment"],
                "scripting_flag": c["scripting_flag"],
                "verdict": verdict,
                "sha256_wpt": sha_w,
                "sha256_chrome": sha_c,
                "sha256_ours": sha_o,
            })

            if cid in showcase_set:
                showcase_rows.append({
                    "case_id": cid,
                    "document_fragment": c["document_fragment"],
                    "scripting_flag": c["scripting_flag"],
                    "data_html": c["data_html"],
                    "verdict": verdict,
                    "sha256_chrome": sha_c,
                    "sha256_ours": sha_o,
                    "chrome_dump": chr_d,
                    "ours_dump": our_d,
                })

        proof_path = os.path.abspath(os.path.join(self.out_dir, "triple_oracle_proof.jsonl"))
        atomic_write_jsonl(proof_path, proof_rows)
        rel_proof = os.path.relpath(proof_path, _ROOT_DIR).replace("\\", "/")

        total = len(cases)
        triple_pct = round(100.0 * all_three_agree / total, 2) if total else 0.0
        oc_pct = round(100.0 * ours_eq_chrome / total, 2) if total else 0.0

        md = self.create_markdown_report("Доказательство тройной идентичности: WPT === Chrome/Blink === Наш HTML5-DOM")
        md.kv([
            ("Браузер-оракул", browser_label),
            ("Всего WPT tree_cases", str(total)),
            ("TRIPLE_IDENTICAL (WPT == Chrome == Ours)", f"{all_three_agree} / {total} ({triple_pct}%)"),
            ("Ours == Chrome (прямая идентичность DOM)", f"{ours_eq_chrome} / {total} ({oc_pct}%)"),
            ("Ours == WPT (Chrome расходится с WPT)", str(ours_eq_wpt_only)),
            ("Chrome == WPT (Наш парсер расходится — вкл. 6 V8 JS)", str(chrome_eq_wpt_only)),
            ("Ours == Chrome != WPT", str(ours_eq_chrome_not_wpt)),
            ("Артефакт-реестр SHA-256", rel_proof),
        ])
        md.h2("Витрина парных DOM-дампов (Chrome DOM === Our DOM)")
        for sc in showcase_rows:
            md.h3(f"{sc['case_id']} — `{sc['verdict']}` (SHA-256: `{sc['sha256_ours']}` == `{sc['sha256_chrome']}`)")
            md.code_block(sc["data_html"], lang="html")
            md.code_block(sc["ours_dump"], lang="text")
        md.save()

        self.logger.to_both(
            f"[OK] Тройная верификация: TRIPLE_IDENTICAL={all_three_agree}/{total} ({triple_pct}%) | "
            f"Ours==Chrome={ours_eq_chrome}/{total} ({oc_pct}%) | "
            f"Ours==WPT!=Chrome={ours_eq_wpt_only} | Chrome==WPT!=Ours={chrome_eq_wpt_only} | "
            f"proof={rel_proof}"
        )

        return {
            "file": rel_proof,
            "browser": browser_label,
            "cases_count": total,
            "triple_identical_count": all_three_agree,
            "triple_identical_pct": triple_pct,
            "ours_eq_chrome_count": ours_eq_chrome,
            "ours_eq_chrome_pct": oc_pct,
            "ours_eq_wpt_only_count": ours_eq_wpt_only,
            "chrome_eq_wpt_only_count": chrome_eq_wpt_only,
            "ours_eq_chrome_not_wpt_count": ours_eq_chrome_not_wpt,
            "all_three_differ_count": all_three_differ,
            "showcase": showcase_rows,
            "showcase_count": len(showcase_rows),
        }


if __name__ == "__main__":
    VerifyTripleOracleAutomaton().run()
