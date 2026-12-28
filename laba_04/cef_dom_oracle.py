#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
laba_04/cef_dom_oracle.py — Живой браузерный DOM-оракул (Chrome/CEF по CDP 127.0.0.1:9222).
Умеет автоматически поднимать изолированный headless Chrome из Python (Windows/MSYS2 UCRT64)
и корректно завершать его в finally, либо подключаться к уже запущенному браузеру.
Калибрует живой Blink DOM против всех tree_cases из laba_04/out/html5_oracle_tests.db (0 regex).
"""

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
_FETCHERS_DIR = os.path.join(_ROOT_DIR, "fetchers")
for _p in (_TOOLS_DIR, _FETCHERS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton
from cef_batch_crawler import cdp_get_page_id, cdp_send_command


DEFAULT_CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

JS_SERIALIZE_BATCH_FN = r"""
(function(cases) {
  const NS_HTML = "http://www.w3.org/1999/xhtml";
  const NS_SVG = "http://www.w3.org/2000/svg";
  const NS_MATH = "http://www.w3.org/1998/Math/MathML";
  const NS_XLINK = "http://www.w3.org/1999/xlink";
  const NS_XML = "http://www.w3.org/XML/1998/namespace";
  const NS_XMLNS = "http://www.w3.org/2000/xmlns/";

  function indent(depth) {
    return "| " + "  ".repeat(depth);
  }

  function formatAttrKey(attr) {
    if (attr.namespaceURI === NS_XLINK) return "xlink " + attr.localName;
    if (attr.namespaceURI === NS_XML) return "xml " + attr.localName;
    if (attr.namespaceURI === NS_XMLNS) {
      return attr.localName === "xmlns" ? "xmlns" : ("xmlns " + attr.localName);
    }
    return attr.name;
  }

  function formatElemName(el) {
    if (el.namespaceURI === NS_SVG) return "svg " + el.localName;
    if (el.namespaceURI === NS_MATH) return "math " + el.localName;
    return el.localName;
  }

  function serializeChildren(nodeList, depth, out) {
    let i = 0;
    while (i < nodeList.length) {
      const node = nodeList[i];
      if (node.nodeType === 3) {
        let text = node.data;
        while (i + 1 < nodeList.length && nodeList[i + 1].nodeType === 3) {
          i += 1;
          text += nodeList[i].data;
        }
        out.push(indent(depth) + '"' + text + '"');
      } else if (node.nodeType === 7) {
        out.push(indent(depth) + "<?" + node.target + " " + node.data + "?>");
      } else if (node.nodeType === 8) {
        out.push(indent(depth) + "<!-- " + node.data + " -->");
      } else if (node.nodeType === 10) {
        let dt = "<!DOCTYPE " + (node.name || "");
        if (node.publicId || node.systemId) {
          dt += ' "' + (node.publicId || "") + '" "' + (node.systemId || "") + '"';
        }
        dt += ">";
        out.push(indent(depth) + dt);
      } else if (node.nodeType === 1) {
        out.push(indent(depth) + "<" + formatElemName(node) + ">");
        const attrs = [];
        for (let a = 0; a < node.attributes.length; a++) {
          const attr = node.attributes[a];
          attrs.push([formatAttrKey(attr), attr.value]);
        }
        attrs.sort((x, y) => (x[0] < y[0] ? -1 : (x[0] > y[0] ? 1 : 0)));
        for (let a = 0; a < attrs.length; a++) {
          out.push(indent(depth + 1) + attrs[a][0] + '="' + attrs[a][1] + '"');
        }
        if (node.namespaceURI === NS_HTML && node.localName === "template") {
          out.push(indent(depth + 1) + "content");
          serializeChildren(node.content.childNodes, depth + 2, out);
        } else {
          serializeChildren(node.childNodes, depth + 1, out);
        }
      }
      i += 1;
    }
  }

  const parser = new DOMParser();
  const baseDoc = document.implementation.createHTMLDocument("");
  const results = [];

  for (let idx = 0; idx < cases.length; idx++) {
    const item = cases[idx];
    const out = [];
    let errMsg = "";
    try {
      if (item.document_fragment) {
        const parts = item.document_fragment.split(" ");
        let ctx;
        if (parts.length === 2 && parts[0] === "svg") {
          ctx = baseDoc.createElementNS(NS_SVG, parts[1]);
        } else if (parts.length === 2 && parts[0] === "math") {
          ctx = baseDoc.createElementNS(NS_MATH, parts[1]);
        } else {
          ctx = baseDoc.createElement(parts[0]);
        }
        ctx.innerHTML = item.data_html;
        if (ctx.namespaceURI === NS_HTML && ctx.localName === "template") {
          serializeChildren(ctx.content.childNodes, 0, out);
        } else {
          serializeChildren(ctx.childNodes, 0, out);
        }
      } else if (item.scripting_flag === "on") {
        const ifr = document.createElement("iframe");
        (document.body || document.documentElement).appendChild(ifr);
        try {
          const idoc = ifr.contentDocument;
          idoc.open();
          idoc.write(item.data_html);
          idoc.close();
          serializeChildren(idoc.childNodes, 0, out);
        } finally {
          ifr.remove();
        }
      } else {
        const doc = parser.parseFromString(item.data_html, "text/html");
        serializeChildren(doc.childNodes, 0, out);
      }
    } catch (e) {
      errMsg = String(e);
    }
    results.push({
      case_id: item.case_id,
      dump: out.join("\n"),
      error: errMsg
    });
  }
  return JSON.stringify(results);
})
"""


def _probe_cdp_version(
    host: str,
    port: int,
    probe_errors: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    url = f"http://{host}:{port}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        if probe_errors is not None:
            probe_errors.append(str(exc))
        return None


def _resolve_chrome_binary(explicit_path: str) -> Optional[str]:
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path
    for candidate in DEFAULT_CHROME_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    return None


def _launch_headless_chrome(
    chrome_bin: str,
    host: str,
    port: int,
    profile_dir: str,
    wait_sec: float = 15.0,
) -> Tuple[subprocess.Popen, Dict[str, Any]]:
    os.makedirs(profile_dir, exist_ok=True)
    cmd = [
        chrome_bin,
        "--headless=new",
        f"--remote-debugging-address={host}",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "about:blank",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + wait_sec
    probe_errors: List[str] = []
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Headless Chrome exited early with code {proc.returncode}")
        ver = _probe_cdp_version(host, port, probe_errors)
        if ver is not None:
            return proc, ver
        time.sleep(0.25)
    proc.terminate()
    last_err = probe_errors[-1] if probe_errors else "unknown"
    raise RuntimeError(f"Headless Chrome did not open CDP port {host}:{port} within {wait_sec}s ({last_err})")


def _stop_chrome_process(proc: Optional[subprocess.Popen], log_fn: Any) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired as exc:
        log_fn(f"[WARN] Headless Chrome terminate timeout, forcing kill: {exc}")
        proc.kill()
        proc.wait(timeout=3.0)


def _load_tree_cases(
    db_path: str,
    suite_filter: str,
    limit: int,
) -> List[Dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sql = (
            "SELECT case_id, suite, case_idx, data_html, document_fragment, "
            "scripting_flag, iframe_srcdoc, expected_tree_dump "
            "FROM tree_cases "
        )
        params: List[Any] = []
        if suite_filter:
            sql += "WHERE suite = ? "
            params.append(suite_filter)
        sql += "ORDER BY suite, case_idx"
        if limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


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


class CefDomOracleAutomaton(BaseAutomaton):
    NAME = "cef_dom_oracle"
    DESCRIPTION = "Калибровка живого Blink/Chrome DOM-оракула по CDP против WPT tree_cases (0 regex)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--tests-db",
            default="laba_04/out/html5_oracle_tests.db",
            help="Путь к SQLite БД WPT/html5lib-tests",
        )
        self.parser.add_argument("--host", default="127.0.0.1", help="CDP хост")
        self.parser.add_argument("--port", type=int, default=9222, help="CDP порт")
        self.parser.add_argument(
            "--chrome-bin",
            default="",
            help="Путь к chrome.exe / msedge.exe (автопоиск по умолчанию)",
        )
        self.parser.add_argument(
            "--no-auto-launch",
            action="store_true",
            help="Не запускать headless Chrome автоматически, требовать уже открытый CDP порт",
        )
        self.parser.add_argument(
            "--batch-size",
            type=int,
            default=100,
            help="Размер батча кейсов на один CDP Runtime.evaluate",
        )
        self.parser.add_argument("--suite", default="", help="Фильтр по конкретному сьюту")
        self.parser.add_argument("--limit", type=int, default=0, help="Лимит кейсов (0 = все)")

    def validate_inputs(self) -> None:
        self.tests_db = self.fail_fast_file(self.args.tests_db, "БД html5_oracle_tests.db")
        self.profile_dir = os.path.abspath(os.path.join(self.out_dir, ".chrome_oracle_profile"))

    def process(self) -> Dict[str, Any]:
        cases = _load_tree_cases(self.tests_db, self.args.suite, self.args.limit)
        self.logger.to_both(f"[*] Загружено tree_cases из БД: {len(cases)}")

        chrome_proc: Optional[subprocess.Popen] = None
        launched_by_us = False
        probe_errors: List[str] = []
        cdp_ver = _probe_cdp_version(self.args.host, self.args.port, probe_errors)

        if cdp_ver is None:
            if self.args.no_auto_launch:
                probe_err = probe_errors[-1] if probe_errors else "unknown"
                raise RuntimeError(
                    f"CDP {self.args.host}:{self.args.port} недоступен ({probe_err}) и задан --no-auto-launch"
                )
            chrome_bin = _resolve_chrome_binary(self.args.chrome_bin)
            if not chrome_bin:
                raise RuntimeError("Не найден chrome.exe / msedge.exe; укажите --chrome-bin")
            self.logger.to_both(f"[*] Автозапуск headless Chrome: {chrome_bin} (port={self.args.port})")
            chrome_proc, cdp_ver = _launch_headless_chrome(
                chrome_bin, self.args.host, self.args.port, self.profile_dir
            )
            launched_by_us = True
        else:
            self.logger.to_both(f"[*] Подключение к уже открытому CDP {self.args.host}:{self.args.port}")

        browser_label = str(cdp_ver.get("Browser", "unknown"))
        self.logger.to_both(f"[*] Браузер-оракул: {browser_label}")

        mismatches: List[Dict[str, Any]] = []
        eval_errors: List[Dict[str, Any]] = []
        bucket_stats: Dict[str, Dict[str, int]] = {}
        suite_stats: Dict[str, Dict[str, int]] = {}

        matched_total = 0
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

                batch_out = json.loads(res["result"]["value"])
                for case, got in zip(batch, batch_out):
                    suite = case["suite"]
                    is_frag = bool(case["document_fragment"])
                    bucket = ("fragment" if is_frag else "document") + "_" + case["scripting_flag"]
                    bstat = bucket_stats.setdefault(bucket, {"total": 0, "matched": 0, "mismatched": 0})
                    sstat = suite_stats.setdefault(suite, {"total": 0, "matched": 0, "mismatched": 0})
                    bstat["total"] += 1
                    sstat["total"] += 1

                    if got.get("error"):
                        eval_errors.append({"case_id": case["case_id"], "error": got["error"]})
                        bstat["mismatched"] += 1
                        sstat["mismatched"] += 1
                        continue

                    if got["dump"] == case["expected_tree_dump"]:
                        matched_total += 1
                        bstat["matched"] += 1
                        sstat["matched"] += 1
                    else:
                        bstat["mismatched"] += 1
                        sstat["mismatched"] += 1
                        mismatches.append({
                            "case_id": case["case_id"],
                            "suite": suite,
                            "bucket": bucket,
                            "document_fragment": case["document_fragment"],
                            "scripting_flag": case["scripting_flag"],
                            "data_html_sample": case["data_html"][:120],
                            "first_diff": _first_diff_line(case["expected_tree_dump"], got["dump"]),
                        })
        finally:
            if launched_by_us:
                _stop_chrome_process(chrome_proc, self.logger.to_both)
                self.logger.to_both("[*] Headless Chrome остановлен.")

        total_cases = len(cases)
        match_rate_pct = round(100.0 * matched_total / total_cases, 2) if total_cases else 0.0

        dom_off_total = sum(
            v["total"] for k, v in bucket_stats.items() if k in ("document_off", "document_both")
        )
        dom_off_matched = sum(
            v["matched"] for k, v in bucket_stats.items() if k in ("document_off", "document_both")
        )
        dom_off_rate = round(100.0 * dom_off_matched / dom_off_total, 2) if dom_off_total else 0.0

        bucket_rows = [
            {
                "bucket": k,
                "cases_count": v["total"],
                "matched_count": v["matched"],
                "mismatched_count": v["mismatched"],
                "match_rate_pct": round(100.0 * v["matched"] / v["total"], 2) if v["total"] else 0.0,
            }
            for k, v in sorted(bucket_stats.items())
        ]
        suite_rows = [
            {
                "file": k,
                "cases_count": v["total"],
                "matched_count": v["matched"],
                "mismatched_count": v["mismatched"],
                "match_rate_pct": round(100.0 * v["matched"] / v["total"], 2) if v["total"] else 0.0,
            }
            for k, v in sorted(suite_stats.items())
        ]

        md = self.create_markdown_report("Калибровка живого Chrome/CEF DOM-оракула против WPT tree_cases")
        md.kv([
            ("Браузер", browser_label),
            ("Автозапуск headless", str(launched_by_us)),
            ("Всего кейсов", f"{matched_total} / {total_cases} ({match_rate_pct}%)"),
            ("Document (scripting=off|both)", f"{dom_off_matched} / {dom_off_total} ({dom_off_rate}%)"),
        ])
        md.h2("Сводка по категориям (buckets)")
        md.table(
            bucket_rows,
            [
                ("bucket", "Категория", "l", None),
                ("cases_count", "Всего", "r", None),
                ("matched_count", "Совпало", "r", None),
                ("mismatched_count", "Расхождений", "r", None),
                ("match_rate_pct", "Совпадение %", "r", lambda x: f"{x:.2f}%"),
            ],
        )
        md.h2("Сьюты с расхождениями")
        mismatched_suites = [r for r in suite_rows if r["mismatched_count"] > 0]
        if mismatched_suites:
            md.table(
                mismatched_suites,
                [
                    ("file", "Сьют", "l", None),
                    ("cases_count", "Всего", "r", None),
                    ("matched_count", "Совпало", "r", None),
                    ("mismatched_count", "Расхождений", "r", None),
                    ("match_rate_pct", "%", "r", lambda x: f"{x:.2f}%"),
                ],
            )
        else:
            md.bullet_list(["0 расхождений по всем сьютам!"])
        md.save()

        self.logger.to_both(
            f"[OK] Калибровка Chrome/CEF DOM-оракула: {matched_total}/{total_cases} ({match_rate_pct}%) | "
            f"doc(off|both)={dom_off_matched}/{dom_off_total} ({dom_off_rate}%) | "
            f"mismatches={len(mismatches)} | eval_errors={len(eval_errors)}"
        )

        return {
            "browser": browser_label,
            "launched_by_us": launched_by_us,
            "cases_count": total_cases,
            "matched_count": matched_total,
            "match_rate_pct": match_rate_pct,
            "doc_script_off_or_both_count": dom_off_total,
            "doc_script_off_or_both_matched": dom_off_matched,
            "doc_script_off_or_both_rate_pct": dom_off_rate,
            "mismatches_issues": mismatches,
            "mismatches_issues_count": len(mismatches),
            "eval_errors": eval_errors,
            "eval_errors_count": len(eval_errors),
            "buckets": bucket_rows,
            "buckets_count": len(bucket_rows),
            "suites": suite_rows,
            "suites_count": len(suite_rows),
        }


if __name__ == "__main__":
    CefDomOracleAutomaton().run()
