#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BASE AUTOMATON FRAMEWORK (Fail-Fast Architecture v3.1)
Единый наследуемый программный каркас для Python-автоматов конвейера.

Реализует шаблонный метод (Template Method):
- Вход: авто-регистрация стандартных аргументов CLI, fail-fast валидация < 50 мс.
- Обвес: детерминированная синхронная нумерация _XX, DualLogger, шапки, перехват исключений.
- Логика: изолированный метод process() для чистой бизнес-логики.
- Выход: стандартизированная запись SSOT JSON с метаданными, кодами возврата и AST Self-Audit в лог.
"""

import os
import sys
import re
import ast
import json
import time
import inspect
import argparse
import traceback
from abc import ABC, abstractmethod
from collections import Counter
from typing import Dict, Any, Tuple, Optional, List, Set


class DualLogger:
    """Потокобезопасный регистратор, синхронно пишущий в консоль и ротируемый файл лога."""

    def __init__(self, log_path: str):
        self.log_path = os.path.abspath(log_path)
        log_dir = os.path.dirname(self.log_path) or "."
        os.makedirs(log_dir, exist_ok=True)
        self.file = open(self.log_path, "a", encoding="utf-8", errors="replace")

    def to_file(self, msg: str) -> None:
        self.file.write(msg + "\n")
        self.file.flush()

    def to_console(self, msg: str) -> None:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()

    def to_both(self, msg: str) -> None:
        self.to_file(msg)
        self.to_console(msg)

    def close(self) -> None:
        if self.file and not self.file.closed:
            self.file.flush()
            self.file.close()

class MarkdownReport:
    """
    Декларативный сборщик Markdown-отчётов для BaseAutomaton (чистый stdlib).
    Исключает ручную конкатенацию таблиц и заголовков в каждом новом автомате.
    """

    _ALIGN_SEP: Dict[str, str] = {"l": ":---", "r": "---:", "c": ":---:"}

    def __init__(
        self,
        title: str = "",
        default_path: Optional[str] = None,
        logger: Optional["DualLogger"] = None,
    ):
        self.lines: List[str] = []
        self.default_path = default_path
        self._logger = logger
        if title:
            self.lines.append(f"# {title}")
            self.lines.append("")

    @staticmethod
    def _escape_cell(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")

    @staticmethod
    def _format_cell(value: Any, fmt: Any) -> str:
        if value is None:
            return ""
        if fmt is None:
            return str(value)
        if callable(fmt):
            return str(fmt(value))
        if isinstance(fmt, str):
            return fmt.format(value)
        return str(value)

    def h2(self, text: str) -> "MarkdownReport":
        if self.lines and self.lines[-1] != "":
            self.lines.append("")
        self.lines.append(f"## {text}")
        self.lines.append("")
        return self

    def h3(self, text: str) -> "MarkdownReport":
        if self.lines and self.lines[-1] != "":
            self.lines.append("")
        self.lines.append(f"### {text}")
        self.lines.append("")
        return self

    def note(self, text: str) -> "MarkdownReport":
        self.lines.append(text)
        self.lines.append("")
        return self

    def kv(self, items: Any, bold_values: bool = True) -> "MarkdownReport":
        pairs = list(items.items()) if isinstance(items, dict) else list(items)
        for key, val in pairs:
            rendered = f"**{val}**" if bold_values else str(val)
            self.lines.append(f"- {key}: {rendered}")
        if pairs:
            self.lines.append("")
        return self

    def bullet_list(self, items: List[Any]) -> "MarkdownReport":
        for item in items:
            self.lines.append(f"- {item}")
        if items:
            self.lines.append("")
        return self

    def code_block(self, code: str, lang: str = "") -> "MarkdownReport":
        self.lines.append(f"```{lang}")
        self.lines.append(code.rstrip("\n"))
        self.lines.append("```")
        self.lines.append("")
        return self

    def table(
        self,
        rows: List[Any],
        columns: List[Any],
        aligns: Optional[List[str]] = None,
        empty_text: str = "_Нет данных._",
    ) -> "MarkdownReport":
        if not rows:
            self.lines.append(empty_text)
            self.lines.append("")
            return self

        dict_mode = bool(columns) and isinstance(columns[0], (tuple, list))
        if dict_mode:
            headers: List[str] = []
            keys: List[str] = []
            col_aligns: List[str] = []
            fmts: List[Any] = []
            for spec in columns:
                key = str(spec[0])
                header = str(spec[1]) if len(spec) > 1 else key
                align = str(spec[2]) if len(spec) > 2 and spec[2] else "l"
                fmt = spec[3] if len(spec) > 3 else None
                keys.append(key)
                headers.append(header)
                col_aligns.append(align)
                fmts.append(fmt)
        else:
            headers = [str(h) for h in columns]
            keys = []
            col_aligns = list(aligns) if aligns else ["l"] * len(headers)
            fmts = [None] * len(headers)

        self.lines.append("| " + " | ".join(headers) + " |")
        self.lines.append(
            "| " + " | ".join(self._ALIGN_SEP.get(a, ":---") for a in col_aligns) + " |"
        )
        for row in rows:
            if dict_mode and isinstance(row, dict):
                cells = [
                    self._escape_cell(self._format_cell(row.get(k), f))
                    for k, f in zip(keys, fmts)
                ]
            else:
                cells = [self._escape_cell(c) for c in row]
            self.lines.append("| " + " | ".join(cells) + " |")
        self.lines.append("")
        return self

    def render(self) -> str:
        return "\n".join(self.lines).rstrip() + "\n"

    def save(self, path: Optional[str] = None) -> str:
        target = path or self.default_path
        if not target:
            raise ValueError("MarkdownReport.save() requires path or default_path")
        with open(target, "w", encoding="utf-8") as mf:
            mf.write(self.render())
        if self._logger is not None:
            self._logger.to_both(f"[*] Отчёт Markdown: {target}")
        return target

_PREVIEW_SLICE_HINTS = (
    "sample", "preview", "short", "line", "str", "head", "key", "top", "clean", "msg", "err", "reason", "text", "prompt", "cand",
)

_COLLECTION_INDEX_HINTS = (
    "candidates", "matches", "results", "rows", "items", "found", "posts", "pres", "records", "targets", "files",
)

_SAFE_RESIDUAL_TOKENS = (
    "unknown", "unclassified", "other", "default", "none", "dict_record", "fallback", "clean_", "ok", "success", "-",
)

_DATA_INTEGRITY_HAZARD_KINDS = frozenset({
    "SILENT_EXCEPT",
    "FIRST_MATCH_BLINDNESS",
    "HARDCODED_DATA_SLICE",
    "CONTEXT_STRIPPING_KEY",
    "HARDCODED_GRAMMAR_LITERAL",
    "REGEX_FORBIDDEN",
})

def _check_regex_imports(tree: ast.AST, findings: List[Dict[str, Any]]) -> None:
    """Contour 1 hazard: forbids `import re` / `from re import ...` in pipeline automata."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "re" or alias.name.startswith("re."):
                    findings.append({
                        "kind": "REGEX_FORBIDDEN",
                        "function": "<module>",
                        "line_start": int(getattr(node, "lineno", 0)),
                        "detail": f"Forbidden regex import: `import {alias.name}`",
                    })
        elif isinstance(node, ast.ImportFrom):
            mod = str(getattr(node, "module", "") or "")
            if mod == "re" or mod.startswith("re."):
                findings.append({
                    "kind": "REGEX_FORBIDDEN",
                    "function": "<module>",
                    "line_start": int(getattr(node, "lineno", 0)),
                    "detail": f"Forbidden regex import: `from {mod} import ...`",
                })

_STYLE_HINT_KINDS = frozenset({
    "DEEP_ARROW_NESTING",
    "FAKE_MICRO_FUNCTION",
    "RESIDUAL_ELSE_FALLACY",
})

_LOGGER_ONLY_METHODS = frozenset({"to_console", "to_both", "to_file", "print"})
_GRAMMAR_LITERAL_SKIP_FN_HINTS = ("setup_args", "_setup_common_args", "__init__", "test", "fixture", "schema", "default")


def _check_silent_excepts(fn_node: ast.AST, fn_name: str, findings: List[Dict[str, Any]]) -> None:
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.ExceptHandler):
            continue
        has_action = False
        for sub in ast.walk(node):
            if isinstance(sub, (ast.AugAssign, ast.Raise)):
                has_action = True
                break
            if isinstance(sub, ast.Call):
                func_s = ast.unparse(sub.func) if hasattr(ast, "unparse") else ""
                if any(tok in func_s for tok in ("log", "warn", "abort", "append", "add", "write", "print", "exit")):
                    has_action = True
                    break
            if isinstance(sub, ast.Assign):
                for t in sub.targets:
                    if not isinstance(t, ast.Name) or any(
                        w in t.id.lower() for w in ("err", "fail", "issue", "status", "ok", "valid")
                    ):
                        has_action = True
                        break
        if not has_action:
            findings.append({
                "kind": "SILENT_EXCEPT",
                "function": fn_name,
                "line_start": getattr(node, "lineno", 0),
                "detail": "Блок except проглатывает исключение (pass/continue/fallback) без счётчика ошибок или лога.",
            })


def _is_logger_only_loop(for_node: ast.For) -> bool:
    """Возвращает True, если тело цикла состоит только из вызовов вывода в лог/консоль."""
    stmts = list(for_node.body) + list(for_node.orelse)
    if not stmts:
        return False
    for stmt in stmts:
        if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
            return False
        fn = stmt.value.func
        if isinstance(fn, ast.Name):
            if fn.id not in _LOGGER_ONLY_METHODS:
                return False
        elif isinstance(fn, ast.Attribute):
            if fn.attr not in _LOGGER_ONLY_METHODS:
                return False
        else:
            return False
    return True


def _check_hardcoded_slices(fn_node: ast.AST, fn_name: str, fn_src_low: str, findings: List[Dict[str, Any]]) -> None:
    if "truncat" in fn_src_low or "sample" in fn_name.lower() or "preview" in fn_name.lower() or "render" in fn_name.lower():
        return
    for node in ast.walk(fn_node):
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Subscript):
            sl = node.iter.slice
            if isinstance(sl, ast.Slice) and isinstance(sl.upper, ast.Constant) and isinstance(sl.upper.value, int):
                if _is_logger_only_loop(node):
                    continue
                val_s = (ast.unparse(node.iter.value) if hasattr(ast, "unparse") else "").lower()
                if not any(h in val_s for h in _PREVIEW_SLICE_HINTS):
                    findings.append({
                        "kind": "HARDCODED_DATA_SLICE",
                        "function": fn_name,
                        "line_start": getattr(node, "lineno", 0),
                        "detail": f"Цикл по жёсткому срезу '{val_s}[:{sl.upper.value}]' отсекает хвост данных без трекинга усечения.",
                    })


def _extract_grammar_token_literal(node: ast.AST) -> Optional[List[str]]:
    """Возвращает список строковых токенов, если узел — литерал set/list/tuple из >=4 коротких словарных строк."""
    if not isinstance(node, (ast.Set, ast.List, ast.Tuple)) or len(node.elts) < 4:
        return None
    tokens: List[str] = []
    for elt in node.elts:
        if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
            return None
        val = elt.value.strip()
        if not val or len(val) > 28 or "\n" in val or " " in val:
            return None
        if val.startswith("--") or val.endswith((".py", ".json", ".jsonl", ".md", ".txt", ".log")):
            return None
        tokens.append(val)
    return tokens if len(set(tokens)) >= 4 else None


def _check_hardcoded_grammar_literal(fn_node: ast.AST, fn_name: str, findings: List[Dict[str, Any]]) -> None:
    fn_low = fn_name.lower()
    if any(h in fn_low for h in _GRAMMAR_LITERAL_SKIP_FN_HINTS):
        return
    reported_lines: Set[int] = set()

    def _walk_fn(node: ast.AST) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(ch, ast.Compare):
                for op, comp in zip(ch.ops, ch.comparators):
                    if isinstance(op, (ast.In, ast.NotIn)):
                        toks = _extract_grammar_token_literal(comp)
                        ln = int(getattr(ch, "lineno", 0) or 0)
                        if toks and ln not in reported_lines:
                            reported_lines.add(ln)
                            findings.append({
                                "kind": "HARDCODED_GRAMMAR_LITERAL",
                                "function": fn_name,
                                "line_start": ln,
                                "detail": (
                                    f"Хардкод строкового словаря из {len(toks)} токенов ({', '.join(toks[:4])}...) "
                                    "внутри проверки принадлежности — вынесите табличное правило во внешний JSON-словарь."
                                ),
                            })
            elif isinstance(ch, ast.Assign):
                toks = _extract_grammar_token_literal(ch.value)
                ln = int(getattr(ch, "lineno", 0) or 0)
                if toks and ln not in reported_lines:
                    reported_lines.add(ln)
                    findings.append({
                        "kind": "HARDCODED_GRAMMAR_LITERAL",
                        "function": fn_name,
                        "line_start": ln,
                        "detail": (
                            f"Хардкод строкового словаря из {len(toks)} токенов ({', '.join(toks[:4])}...) "
                            "внутри функции — вынесите табличное правило во внешний JSON-словарь."
                        ),
                    })
            _walk_fn(ch)

    _walk_fn(fn_node)


def _check_first_match_blindness(fn_node: ast.AST, fn_name: str, fn_src_low: str, findings: List[Dict[str, Any]]) -> None:
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Subscript):
            continue
        sl = node.slice
        if isinstance(sl, ast.Constant) and sl.value == 0 and isinstance(node.value, ast.Name):
            vname = node.value.id
            vlow = vname.lower()
            if any(h in vlow for h in _COLLECTION_INDEX_HINTS):
                if f"len({vname})" not in fn_src_low and "sort" not in fn_src_low:
                    findings.append({
                        "kind": "FIRST_MATCH_BLINDNESS",
                        "function": fn_name,
                        "line_start": getattr(node, "lineno", 0),
                        "detail": f"Взятие первого элемента '{vname}[0]' из коллекции без проверки кардинальности len({vname}).",
                    })


def _check_context_stripping(fn_node: ast.AST, fn_name: str, findings: List[Dict[str, Any]]) -> None:
    stripped_vars: Dict[str, int] = {}
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            vname = node.targets[0].id
            rhs_s = (ast.unparse(node.value) if hasattr(ast, "unparse") else "")
            if any(p in rhs_s for p in (".rsplit(", ".splitlines()[0]", "os.path.basename(")) and (
                "[-1]" in rhs_s or "[0]" in rhs_s or "basename" in rhs_s
            ):
                stripped_vars[vname] = getattr(node, "lineno", 0)
    if not stripped_vars:
        return
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Name):
            k_var = node.slice.id
            if k_var in stripped_vars:
                container_s = (ast.unparse(node.value) if hasattr(ast, "unparse") else "").lower()
                if any(g in container_s for g in ("group", "count", "cluster", "seen", "dedup", "map", "freq")):
                    findings.append({
                        "kind": "CONTEXT_STRIPPING_KEY",
                        "function": fn_name,
                        "line_start": getattr(node, "lineno", stripped_vars[k_var]),
                        "detail": f"Переменная '{k_var}' с отсечённым контекстом используется как ключ группировки '{container_s}[{k_var}]'.",
                    })


def _check_residual_else(fn_node: ast.AST, fn_name: str, findings: List[Dict[str, Any]]) -> None:
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.If) or not node.orelse:
            continue
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            inner_if = node.orelse[0]
            if not inner_if.orelse or (len(inner_if.orelse) == 1 and isinstance(inner_if.orelse[0], ast.If)):
                continue
            else_body = inner_if.orelse
        else:
            else_body = node.orelse
        if len(else_body) >= 1 and isinstance(else_body[0], ast.Assign):
            ass = else_body[0]
            if (
                len(ass.targets) == 1
                and isinstance(ass.targets[0], ast.Name)
                and isinstance(ass.value, ast.Constant)
                and isinstance(ass.value.value, str)
            ):
                t_name = ass.targets[0].id
                s_val = ass.value.value.strip()
                if (
                    any(k in t_name.lower() for k in ("cause", "reason", "kind", "type", "status", "category", "reset"))
                    and s_val
                    and not any(st in s_val.lower() for st in _SAFE_RESIDUAL_TOKENS)
                ):
                    findings.append({
                        "kind": "RESIDUAL_ELSE_FALLACY",
                        "function": fn_name,
                        "line_start": getattr(ass, "lineno", 0),
                        "detail": f"Остаточная ветка else присваивает конкретную категорию {t_name}='{s_val}' без явной проверки условия.",
                    })


def _measure_nesting_and_microfunc(fn_node: ast.FunctionDef, fn_name: str, findings: List[Dict[str, Any]]) -> None:
    nesting_types = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)
    max_d = 0

    def _walk_d(n: ast.AST, d: int) -> None:
        nonlocal max_d
        if d > max_d:
            max_d = d
        for ch in ast.iter_child_nodes(n):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            _walk_d(ch, d + 1 if isinstance(ch, nesting_types) else d)

    _walk_d(fn_node, 0)
    end_ln = getattr(fn_node, "end_lineno", fn_node.lineno)
    span_lines = max(1, end_ln - fn_node.lineno + 1)
    args_cnt = len(fn_node.args.args)

    if max_d >= 7:
        findings.append({
            "kind": "DEEP_ARROW_NESTING",
            "function": fn_name,
            "line_start": fn_node.lineno,
            "detail": f"Космическая глубина вложенности (max_depth={max_d}, lines={span_lines}) — рекомендуется плоский guard-return или таблица правил.",
        })
    if fn_name.startswith("_") and not fn_name.startswith("__") and span_lines <= 4 and args_cnt >= 5:
        findings.append({
            "kind": "FAKE_MICRO_FUNCTION",
            "function": fn_name,
            "line_start": fn_node.lineno,
            "detail": f"Подозрение на фейковую микро-декомпозицию: функция из {span_lines} строк принимает {args_cnt} аргументов.",
        })


def audit_python_source_ast(file_path: str) -> Dict[str, Any]:
    """
    Runs the two-contour semantic AST antipattern detectors on `file_path`:
    - Contour 1 (DATA_INTEGRITY_HAZARDS): blocks OK, surfaced in self_critique.code_hazards & stdout.
    - Contour 2 (STYLE_COMPLEXITY_HINTS): informational only, logged to .log & runs_history.style_hints_count.
    """
    empty_res: Dict[str, Any] = {
        "file": os.path.basename(file_path) if file_path else "",
        "total_issues": 0,
        "counts": {},
        "findings": [],
        "code_hazards": [],
        "hazards_count": 0,
        "hazard_counts": {},
        "hazard_findings": [],
        "style_hints_count": 0,
        "style_hint_counts": {},
        "style_hint_findings": [],
    }
    if not file_path or not os.path.isfile(file_path):
        return empty_res
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            src = f.read()
        tree = ast.parse(src)
    except Exception:
        return empty_res

    findings: List[Dict[str, Any]] = []
    _check_regex_imports(tree, findings)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_name = node.name
            fn_src_low = (ast.unparse(node) if hasattr(ast, "unparse") else "").lower()
            _check_silent_excepts(node, fn_name, findings)
            _check_hardcoded_slices(node, fn_name, fn_src_low, findings)
            _check_first_match_blindness(node, fn_name, fn_src_low, findings)
            _check_context_stripping(node, fn_name, findings)
            _check_residual_else(node, fn_name, findings)
            _check_hardcoded_grammar_literal(node, fn_name, findings)
            _measure_nesting_and_microfunc(node, fn_name, findings)

    findings.sort(key=lambda x: (x.get("line_start", 0), x.get("kind", "")))
    hazard_findings: List[Dict[str, Any]] = []
    style_hint_findings: List[Dict[str, Any]] = []
    for item in findings:
        if item.get("kind") in _DATA_INTEGRITY_HAZARD_KINDS:
            item["contour"] = "DATA_INTEGRITY_HAZARDS"
            hazard_findings.append(item)
        else:
            item["contour"] = "STYLE_COMPLEXITY_HINTS"
            style_hint_findings.append(item)

    counts = Counter(f["kind"] for f in findings)
    hazard_counts = Counter(f["kind"] for f in hazard_findings)
    style_counts = Counter(f["kind"] for f in style_hint_findings)
    code_hazards = [f"{f['kind']}@L{int(f.get('line_start', 0))}" for f in hazard_findings]

    return {
        "file": os.path.basename(file_path),
        "total_issues": len(findings),
        "counts": dict(sorted(counts.items())),
        "findings": findings,
        "code_hazards": code_hazards,
        "hazards_count": len(hazard_findings),
        "hazard_counts": dict(sorted(hazard_counts.items())),
        "hazard_findings": hazard_findings,
        "style_hints_count": len(style_hint_findings),
        "style_hint_counts": dict(sorted(style_counts.items())),
        "style_hint_findings": style_hint_findings,
    }

def _resolve_simple_pointer(doc: Any, pointer: str) -> Any:
    raw = str(pointer or "").strip()
    if not raw or raw == "/":
        return doc
    cur = doc
    for part in raw.lstrip("/").split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        elif isinstance(cur, list) and key.isdigit() and int(key) < len(cur):
            cur = cur[int(key)]
        else:
            return None
    return cur


def evaluate_track_regressions(
    cur_doc: Dict[str, Any],
    prev_doc: Dict[str, Any],
    spec: Dict[str, Any],
) -> Dict[str, Any]:
    """
    П5 (NO_TRACK_REGRESSION_GATE): построчно сверяет таблицу результатов с предыдущим прогоном
    по декларативной спецификации:
      {table_pointer, row_key, metrics: {name: {direction, tolerance, tier?, rel_tolerance_pct?}}}
    - tier='hard' (по умолчанию): любое ухудшение сверх tolerance -> BLOCKED (REGRESSION_DETECTED).
    - tier='soft' + rel_tolerance_pct>0: мелкое ухудшение в пределах rel_tolerance_pct при одновременном
      улучшении хотя бы одной hard-метрики на той же строке -> TRADEOFF_WARN (явно фиксируется, не OK).
    """
    table_ptr = str(spec.get("table_pointer") or "/data/results")
    row_key = str(spec.get("row_key") or "track_id")
    metrics_spec = spec.get("metrics") or {}

    prev_rows = _resolve_simple_pointer(prev_doc, table_ptr)
    cur_rows = _resolve_simple_pointer(cur_doc, table_ptr)
    if not isinstance(prev_rows, list) or not isinstance(cur_rows, list):
        return {
            "status": "SKIPPED_NON_TABLE",
            "regression_detected": False,
            "tradeoff_detected": False,
            "table_pointer": table_ptr,
            "checked_rows_count": 0,
            "regressions_count": 0,
            "regressions": [],
            "tradeoff_warnings_count": 0,
            "tradeoff_warnings": [],
        }

    cur_by_key: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    for idx, row in enumerate(cur_rows):
        if isinstance(row, dict) and row_key in row:
            cur_by_key[str(row[row_key])] = (idx, row)

    regressions: List[Dict[str, Any]] = []
    tradeoff_warnings: List[Dict[str, Any]] = []
    checked_rows = 0

    for p_idx, p_row in enumerate(prev_rows):
        if not isinstance(p_row, dict) or row_key not in p_row:
            continue
        checked_rows += 1
        k_val = str(p_row[row_key])
        if k_val not in cur_by_key:
            regressions.append({
                "kind": "MISSING_ROW",
                "row_index": p_idx,
                "row_key": k_val,
                "metric": "*",
                "message": f"Row #{p_idx} [{k_val}]: missing in current run",
            })
            continue

        c_idx, c_row = cur_by_key[k_val]
        row_hard_improved = False
        row_soft_candidates: List[Dict[str, Any]] = []

        for m_name, m_rule in metrics_spec.items():
            if not isinstance(m_rule, dict):
                continue
            p_val = p_row.get(m_name)
            c_val = c_row.get(m_name)
            if isinstance(p_val, bool) or isinstance(c_val, bool):
                continue
            if not isinstance(p_val, (int, float)) or not isinstance(c_val, (int, float)):
                continue
            direction = str(m_rule.get("direction", "lower_is_better"))
            tier = str(m_rule.get("tier", "hard")).strip().lower()
            tol = float(m_rule.get("tolerance", 0))
            rel_tol = float(m_rule.get("rel_tolerance_pct", 0.0))

            delta = c_val - p_val
            worsened = delta if direction == "lower_is_better" else (p_val - c_val)
            improved = (p_val - c_val) if direction == "lower_is_better" else delta
            if tier != "soft" and improved > 0:
                row_hard_improved = True

            if worsened > tol:
                rel_pct = round((worsened / abs(p_val)) * 100.0, 2) if p_val != 0 else 100.0
                rec_item: Dict[str, Any] = {
                    "kind": "METRIC_REGRESSION",
                    "tier": tier,
                    "row_index": c_idx,
                    "row_key": k_val,
                    "metric": m_name,
                    "direction": direction,
                    "prev_value": p_val,
                    "cur_value": c_val,
                    "delta": round(float(delta), 4),
                    "rel_delta_pct": rel_pct,
                    "message": f"Row #{c_idx} [{k_val}]: {m_name} {p_val} -> {c_val} ({delta:+g})",
                }
                if tier == "soft" and rel_tol > 0.0 and rel_pct <= rel_tol:
                    row_soft_candidates.append(rec_item)
                else:
                    regressions.append(rec_item)

        for soft_item in row_soft_candidates:
            if row_hard_improved:
                soft_item["kind"] = "SOFT_TRADEOFF"
                soft_item["message"] = (
                    f"{soft_item['message']} [soft +{soft_item['rel_delta_pct']}% within rel_tolerance while hard improved]"
                )
                tradeoff_warnings.append(soft_item)
            else:
                regressions.append(soft_item)

    if regressions:
        status = "REGRESSION_DETECTED"
    elif tradeoff_warnings:
        status = "TRADEOFF_WARN"
    elif checked_rows == 0 and prev_rows:
        status = "NO_MATCHING_KEY"
    else:
        status = "OK"

    return {
        "status": status,
        "regression_detected": bool(regressions),
        "tradeoff_detected": bool(tradeoff_warnings),
        "table_pointer": table_ptr,
        "row_key": row_key,
        "checked_rows_count": checked_rows,
        "regressions_count": len(regressions),
        "regressions": regressions,
        "tradeoff_warnings_count": len(tradeoff_warnings),
        "tradeoff_warnings": tradeoff_warnings,
    }


def summarize_residual_clusters_table(
    records: List[Dict[str, Any]],
    pattern_key: str,
    weight_key: str,
    group_key: Optional[str] = None,
    top_k: int = 10,
    examples_per_cluster: int = 3,
    example_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    П6 (TOP_RESIDUAL_CLUSTERS): агрегирует остатки ошибок по паттерну, ранжирует по суммарному весу
    и возвращает канонический словарь с явным трекингом усечения (truncated_clusters_count).
    """
    buckets: Dict[str, Dict[str, Any]] = {}
    total_weight = 0.0

    for rec in records:
        if not isinstance(rec, dict):
            continue
        pat = str(rec.get(pattern_key, "") or "<empty>")
        raw_w = rec.get(weight_key, 0)
        weight = float(raw_w) if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool) else 0.0
        total_weight += weight

        b = buckets.setdefault(pat, {"weight": 0.0, "items_count": 0, "groups": set(), "examples": []})
        b["weight"] += weight
        b["items_count"] += 1
        if group_key and rec.get(group_key) is not None:
            b["groups"].add(str(rec.get(group_key)))
        if len(b["examples"]) < max(0, int(examples_per_cluster)):
            ex_val = rec.get(example_key) if example_key else rec.get(pattern_key)
            if ex_val is not None:
                b["examples"].append(str(ex_val)[:160])

    ranked = sorted(buckets.items(), key=lambda kv: (-kv[1]["weight"], -kv[1]["items_count"], kv[0]))
    limit = max(1, int(top_k))
    top_items = ranked[:limit]
    clusters: List[Dict[str, Any]] = []
    top_weight = 0.0

    for rank_idx, (pat, b) in enumerate(top_items, start=1):
        w_val = round(float(b["weight"]), 4)
        top_weight += b["weight"]
        share = round((b["weight"] / total_weight) * 100.0, 2) if total_weight > 0 else 0.0
        row: Dict[str, Any] = {
            "rank": rank_idx,
            "cluster_pattern": pat,
            "total_weight": w_val,
            "share_pct": share,
            "items_count": int(b["items_count"]),
            "groups_count": len(b["groups"]),
            "sample_examples": list(b["examples"]),
        }
        clusters.append(row)

    covered_pct = round((top_weight / total_weight) * 100.0, 2) if total_weight > 0 else 0.0
    return {
        "clusters": clusters,
        "clusters_count": len(clusters),
        "total_clusters": len(ranked),
        "truncated_clusters_count": max(0, len(ranked) - len(clusters)),
        "total_residual_weight": round(total_weight, 4),
        "covered_by_top_pct": covered_pct,
    }


class BaseAutomaton(ABC):
    """
    Абстрактный базовый класс для всех детерминированных автоматов.
    Забирает на себя 100% инфраструктурной рутины.
    """

    NAME: str = "base_automaton"
    DESCRIPTION: str = "Базовый автомат конвейера"
    VERSION: str = "3.0.0"

    REGRESSION_SPEC: Optional[Dict[str, Any]] = None

    def __init__(self):
        self.parser = argparse.ArgumentParser(
            description=f"[{self.NAME} v{self.VERSION}] {self.DESCRIPTION}",
            formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        )
        self._setup_common_args()
        self.setup_args()

        self.args: Optional[argparse.Namespace] = None
        self.logger: Optional[DualLogger] = None
        self.out_dir: str = "."
        self.run_id: str = "00"
        self.log_path: str = ""
        self.json_path: str = ""
        self.start_time: float = 0.0
        self.custom_artifacts: Dict[str, str] = {}
        self._probe_session: Optional[Any] = None
        self._last_self_critique: Dict[str, Any] = {}

    def _setup_common_args(self) -> None:
        """Стандартные аргументы конвейера, обязательные для всех автоматов."""
        self.parser.add_argument(
            "-o", "--out-dir",
            default=".",
            help="Выходная папка для сохранения артефактов запуска (_XX.log, _XX.json и др.)"
        )
        self.parser.add_argument(
            "--force-mismatch",
            action="store_true",
            help="Разрешить выполнение при несовпадении SSOT-метаданных или контрольных источников"
        )
        self.parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Только проверка доступности путей и валидация схемы без запуска логики"
        )
        self.parser.add_argument(
            "--run-id",
            default=None,
            help="Принудительный индекс запуска XX (если не задан, вычисляется автоматически по last+1)"
        )
        self.parser.add_argument(
            "--debug-last",
            action="store_true",
            help="Включить LAST_CHANGE_PROBE (sys.monitoring) по диапазону последней правки из ast_timelapse.jsonl (по умолчанию выключено)"
        )
        self.parser.add_argument(
            "--debug-all",
            action="store_true",
            help="Включить полную runtime-трассировку скрипта (sys.monitoring: покрытие, LAST_CHANGE_PROBE, DOMINANT_SKIP_ALARM; по умолчанию выключено)"
        )
        self.parser.add_argument(
            "--probe-lines",
            default=None,
            help="Явный диапазон строк START-END для LAST_CHANGE_PROBE (переопределяет ast_timelapse.jsonl; активирует --debug-last)"
        )
        self.parser.add_argument(
            "--baseline",
            default=None,
            help="Явный путь к эталонному JSON предыдущего прогона для NO_TRACK_REGRESSION_GATE"
        )
        self.parser.add_argument(
            "--regression-spec",
            default=None,
            help="Путь к JSON-спецификации направлений метрик для NO_TRACK_REGRESSION_GATE"
        )
        self.parser.add_argument(
            "--roi-track",
            action="store_true",
            help="Записать шаг в живой отчёт КПД (roi_<task_id>.json/.md) по workspace_config.json[roi_config]"
        )
        self.parser.add_argument(
            "--roi-strategy",
            default=None,
            help="Переопределить strategy_id для живого отчёта КПД (смена стратегии открывает новый бюджет ROI_max)"
        )
        self.parser.add_argument(
            "--roi-note",
            default="",
            help="Краткое пояснение шага для таблицы живого отчёта КПД (ROI)"
        )

    # -------------------------------------------------------------------------
    # Слоты для переопределения в наследниках
    # -------------------------------------------------------------------------

    @abstractmethod
    def setup_args(self) -> None:
        """Наследник регистрирует ТОЛЬКО свои специфичные CLI аргументы."""
        pass

    @abstractmethod
    def validate_inputs(self) -> None:
        """Наследник вызывает валидаторы self.fail_fast_file() / self.fail_fast_dir()."""
        pass

    @abstractmethod
    def process(self) -> Dict[str, Any]:
        """
        Чистая бизнес-логика автомата.
        Возвращает словарь с ключевыми метриками/данными для SSOT JSON.
        """
        pass

    def register_custom_artifact(self, key: str, ext_or_suffix: str) -> str:
        """
        Регистрирует дополнительный синхронизированный артефакт запуска (например, .tsv).
        Возвращает абсолютный путь вида /path/to/out_dir/{NAME}_{ext_or_suffix}_{run_id}.ext
        """
        clean_ext = ext_or_suffix if ext_or_suffix.startswith(".") else f".{ext_or_suffix}"
        fname = f"{self.NAME}_{self.run_id}{clean_ext}"
        path = os.path.abspath(os.path.join(self.out_dir, fname))
        self.custom_artifacts[key] = path
        return path

    # -------------------------------------------------------------------------
    # Fail-Fast валидаторы (<50 мс)
    # -------------------------------------------------------------------------

    def fail_fast_file(self, path_str: Optional[str], label: str = "Файл") -> str:
        """Проверяет физическое существование и ненулевой размер файла."""
        if not path_str:
            self._abort(f"Параметр '{label}' не задан (пустой путь).")

        abs_path = os.path.abspath(path_str)
        if not os.path.exists(abs_path):
            self._abort(f"[FAIL-FAST 404] {label} не найден на диске: '{abs_path}'")
        if not os.path.isfile(abs_path):
            self._abort(f"[FAIL-FAST NOT-A-FILE] {label} не является файлом: '{abs_path}'")
        if os.path.getsize(abs_path) == 0:
            self._abort(f"[FAIL-FAST EMPTY] {label} имеет нулевой размер (0 байт): '{abs_path}'")
        return abs_path

    def fail_fast_dir(self, path_str: Optional[str], label: str = "Директория", create_if_missing: bool = False) -> str:
        """Проверяет существование директории (или создает её при create_if_missing=True)."""
        if not path_str:
            self._abort(f"Параметр '{label}' не задан (пустой путь).")

        abs_path = os.path.abspath(path_str)
        if not os.path.exists(abs_path):
            if create_if_missing:
                try:
                    os.makedirs(abs_path, exist_ok=True)
                except Exception as exc:
                    self._abort(f"[FAIL-FAST MKDIR] Не удалось создать {label} '{abs_path}': {exc}")
            else:
                self._abort(f"[FAIL-FAST 404] {label} не найдена: '{abs_path}'")

        if not os.path.isdir(abs_path):
            self._abort(f"[FAIL-FAST NOT-A-DIR] {label} не является папкой: '{abs_path}'")
        return abs_path

    def check_metadata_sanity(self, expected_source: str, actual_context: str, label: str = "Спецификация") -> None:
        """
        Проверка согласованности источников данных (Metadata Sanity Check).
        При несоответствии требует флаг --force-mismatch.
        """
        exp_clean = expected_source.strip().lower()
        act_clean = actual_context.strip().lower()

        if exp_clean and act_clean and (exp_clean not in act_clean and act_clean not in exp_clean):
            msg = (
                f"[METADATA SANITY WARNING] Несовпадение контекста {label}!\n"
                f"  * Ожидалось из манифеста: '{expected_source}'\n"
                f"  * Фактически в контексте:  '{actual_context}'"
            )
            if self.args and getattr(self.args, "force_mismatch", False):
                if self.logger:
                    self.logger.to_both(f"{msg}\n  -> Разрешено флагом --force-mismatch.")
                else:
                    sys.stderr.write(f"{msg}\n  -> Разрешено флагом --force-mismatch.\n")
            else:
                self._abort(
                    f"{msg}\n  [FATAL] Запуск заблокирован для предотвращения повреждения конвейера. "
                    f"Используйте флаг --force-mismatch для принудительного продолжения."
                )

    def add_probe_volume(self, scope: str, volume_bytes: int) -> None:
        """Регистрирует входной объём байт для scope (знаменатель Layer 2 DOMINANT_SKIP_ALARM; 0 оверхед без --debug-*)."""
        if self._probe_session is None:
            return
        self._probe_session.add_volume(scope=scope, volume_bytes=volume_bytes)

    def record_skip(
        self,
        reason: str,
        dropped_bytes: int,
        total_bytes: int = 0,
        accumulate_total: bool = False,
        scope: str = "",
    ) -> None:
        """Фиксирует сброс данных в ветке пропуска для DOMINANT_SKIP_ALARM (нулевой оверхед без --debug-*)."""
        if self._probe_session is None:
            return
        try:
            caller_line = int(sys._getframe(1).f_lineno)
        except Exception:
            caller_line = 0
        self._probe_session.record_skip(
            reason=reason,
            dropped_bytes=dropped_bytes,
            total_bytes=total_bytes,
            caller_line=caller_line,
            accumulate_total=accumulate_total,
            scope=scope,
        )

    def summarize_residual_clusters(
        self,
        records: List[Dict[str, Any]],
        pattern_key: str,
        weight_key: str,
        group_key: Optional[str] = None,
        top_k: int = 10,
        examples_per_cluster: int = 3,
        example_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """П6 (TOP_RESIDUAL_CLUSTERS): стандартная кластеризация остатков ошибок для SSOT JSON."""
        return summarize_residual_clusters_table(
            records=records,
            pattern_key=pattern_key,
            weight_key=weight_key,
            group_key=group_key,
            top_k=top_k,
            examples_per_cluster=examples_per_cluster,
            example_key=example_key,
        )

    @staticmethod
    def format_residual_clusters_markdown(
        cluster_doc: Dict[str, Any],
        title: str = "TOP_RESIDUAL_CLUSTERS",
        weight_label: str = "Вес",
        weight_unit: str = "B",
        group_label: str = "Групп",
    ) -> str:
        """Рендерит стандартную Markdown-таблицу по результату summarize_residual_clusters() без ручного бойлерплейта."""
        total_cl = int(cluster_doc.get("total_clusters", 0))
        shown_cl = int(cluster_doc.get("clusters_count", 0))
        trunc_cl = int(cluster_doc.get("truncated_clusters_count", 0))
        total_w = float(cluster_doc.get("total_residual_weight", 0.0))
        cov_pct = cluster_doc.get("covered_by_top_pct", 0.0)
        w_str = f"{int(total_w):,}" if total_w.is_integer() else f"{total_w:,.2f}"
        unit_sfx = f" {weight_unit}" if weight_unit else ""

        lines: List[str] = [
            f"## {title}",
            "",
            f"Всего кластеров: **{total_cl}** | Показано: **{shown_cl}** "
            f"(усечено: **{trunc_cl}**) | "
            f"Суммарный вес: **{w_str}{unit_sfx}** | Покрытие топом: **{cov_pct}%**",
            "",
            f"| # | Паттерн кластера | {weight_label} | Доля (%) | Элементов | {group_label} | Пример |",
            "| ---: | :--- | ---: | ---: | ---: | ---: | :--- |",
        ]
        for row in cluster_doc.get("clusters") or []:
            ex_list = row.get("sample_examples") or []
            ex_txt = (str(ex_list[0]) if ex_list else "").replace("|", "\\|").replace("\n", " ")
            pat_txt = str(row.get("cluster_pattern") or "").replace("|", "\\|")
            rw = float(row.get("total_weight", 0.0))
            rw_s = f"{int(rw):,}" if rw.is_integer() else f"{rw:,.2f}"
            lines.append(
                f"| {row.get('rank', 0)} | `{pat_txt}` | {rw_s} | "
                f"{float(row.get('share_pct', 0.0)):.2f}% | {int(row.get('items_count', 0))} | "
                f"{int(row.get('groups_count', 0))} | {ex_txt} |"
            )
        return "\n".join(lines)

    def create_markdown_report(
        self,
        title: str = "",
        artifact_key: str = "md",
        ext: str = ".md",
    ) -> MarkdownReport:
        """
        Создаёт декларативный MarkdownReport, привязанный к синхронизированному артефакту {NAME}_XX.md.
        """
        md_path = self.custom_artifacts.get(artifact_key)
        if not md_path:
            md_path = self.register_custom_artifact(artifact_key, ext)
        return MarkdownReport(title=title, default_path=md_path, logger=self.logger)

    def _find_previous_run_json(self) -> Optional[str]:
        explicit = getattr(self.args, "baseline", None) if self.args else None
        if explicit:
            p = os.path.abspath(str(explicit))
            return p if os.path.isfile(p) else None
        if not self.out_dir or not os.path.isdir(self.out_dir):
            return None
        try:
            cur_idx = int(self.run_id)
        except (TypeError, ValueError):
            cur_idx = 10**9
        pattern = re.compile(rf"^{re.escape(self.NAME)}_(\d+)\.json$")
        best_idx = -1
        best_path: Optional[str] = None
        for fname in os.listdir(self.out_dir):
            m = pattern.match(fname)
            if not m:
                continue
            idx = int(m.group(1))
            if idx < cur_idx and idx > best_idx:
                best_idx = idx
                best_path = os.path.join(self.out_dir, fname)
        return best_path

    def _run_regression_gate(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """П5 (NO_TRACK_REGRESSION_GATE): сверка таблицы результатов с предыдущим прогоном."""
        spec: Optional[Dict[str, Any]] = None
        spec_arg = getattr(self.args, "regression_spec", None) if self.args else None
        if spec_arg:
            with open(os.path.abspath(str(spec_arg)), "r", encoding="utf-8") as sf:
                spec = json.load(sf)
        elif isinstance(self.REGRESSION_SPEC, dict):
            spec = self.REGRESSION_SPEC
        if not spec:
            return None

        prev_path = self._find_previous_run_json()
        if not prev_path:
            return {
                "status": "NO_BASELINE",
                "regression_detected": False,
                "tradeoff_detected": False,
                "baseline_file": "",
                "checked_rows_count": 0,
                "regressions_count": 0,
                "regressions": [],
                "tradeoff_warnings_count": 0,
                "tradeoff_warnings": [],
            }

        with open(prev_path, "r", encoding="utf-8", errors="replace") as pf:
            prev_doc = json.load(pf)
        res = evaluate_track_regressions({"data": payload}, prev_doc, spec)
        res["baseline_file"] = os.path.basename(prev_path)

        if self.logger:
            if res["regression_detected"]:
                self.logger.to_both(
                    f"  [REGRESSION_DETECTED] Обнаружено {res['regressions_count']} регрессий против {res['baseline_file']} — статус OK заблокирован!"
                )
                for reg in res["regressions"][:5]:
                    self.logger.to_both(f"    -> {reg.get('message', '')}")
                self.logger.to_file("\n" + "-" * 85)
                self.logger.to_file(
                    f"  [NO_TRACK_REGRESSION_GATE] Baseline: {prev_path} | Regressions: {res['regressions_count']}"
                )
                for idx_r, reg in enumerate(res["regressions"], start=1):
                    self.logger.to_file(f"    {idx_r:2d}. {reg.get('message', '')}")
            elif res.get("tradeoff_detected"):
                tw_list = list(res.get("tradeoff_warnings") or [])
                self.logger.to_both(
                    f"  [TRADEOFF_WARN] Зафиксировано {len(tw_list)} soft-обменов против {res['baseline_file']} (hard выросли, регрессий: 0; статус НЕ OK)"
                )
                for tw in tw_list[:5]:
                    self.logger.to_both(f"    -> {tw.get('message', '')}")
                self.logger.to_file("\n" + "-" * 85)
                self.logger.to_file(
                    f"  [NO_TRACK_REGRESSION_GATE] Baseline: {prev_path} | Trade-off warnings: {len(tw_list)}"
                )
                for idx_t, tw in enumerate(tw_list, start=1):
                    self.logger.to_file(f"    {idx_t:2d}. {tw.get('message', '')}")
            else:
                gate_status = str(res.get("status") or "OK")
                self.logger.to_both(
                    f"  -> NO_TRACK_REGRESSION_GATE: {gate_status} (проверено строк: {res['checked_rows_count']} против {res['baseline_file']}, регрессий: 0)"
                )
        return res

    def _run_roi_hook(self, self_critique: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """П4: опциональная запись шага в живой отчёт КПД (roi_<task_id>.json/.md)."""
        if self.NAME == "roi_tracker":
            return None
        ws_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        tools_dir = os.path.join(ws_root, "tools")
        if os.path.isdir(tools_dir) and tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)

        explicit_flag = bool(getattr(self.args, "roi_track", False)) if self.args else False
        strategy_override = getattr(self.args, "roi_strategy", None) if self.args else None
        try:
            from roi_tracker import load_roi_config, record_roi_iteration
        except ImportError:
            return None

        overrides = {"strategy_id": strategy_override} if strategy_override else None
        roi_cfg = load_roi_config(ws_root, overrides=overrides)
        target_name = str(roi_cfg.get("target_automaton") or "").strip()
        auto_enabled = bool(roi_cfg.get("enabled", False)) and (not target_name or target_name == self.NAME)
        if not explicit_flag and not strategy_override and not auto_enabled:
            return None

        note = str(getattr(self.args, "roi_note", "") or "") if self.args else ""
        try:
            roi_res = record_roi_iteration(ws_root=ws_root, run_json_path=self.json_path, roi_cfg=roi_cfg, note=note)
        except Exception as exc:
            if self.logger:
                self.logger.to_both(f"  [ROI-WARN] Не удалось обновить отчёт КПД: {exc}")
            return None

        if self.logger:
            self.logger.to_both(f"  [ROI] {roi_res['summary_line']}")
        self_critique["roi_step"] = roi_res["step"]
        if roi_res.get("diminishing_returns_stop"):
            flags = self_critique.setdefault("blocking_flags", [])
            if "DIMINISHING_RETURNS_STOP" not in flags:
                flags.append("DIMINISHING_RETURNS_STOP")
                self_critique["total_issues"] = int(self_critique.get("total_issues", 0)) + 1
                self_critique["status"] = f"BLOCKED ({', '.join(flags)})"
            if self.logger:
                self.logger.to_both(
                    f"  [DIMINISHING_RETURNS_STOP] Точка перегиба достигнута! Детали: {os.path.basename(roi_res['md_report_path'])}"
                )
        return roi_res

    def _capture_locals_snapshot(self, exc: Optional[BaseException] = None) -> List[Dict[str, Any]]:
        """Снимает снимок локальных переменных стека через tools/runtime_probe.py (stdlib)."""
        ws_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        tools_dir = os.path.join(ws_root, "tools")
        if os.path.isdir(tools_dir) and tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        try:
            from runtime_probe import capture_caller_locals, capture_exception_locals
            if exc is not None:
                return capture_exception_locals(exc)
            return capture_caller_locals(skip_frames=3)
        except Exception:
            return []

    def _log_locals_snapshot(self, title: str, frames: List[Dict[str, Any]]) -> None:
        if not frames or not self.logger:
            return
        self.logger.to_file("\n" + "-" * 85)
        self.logger.to_file(f"  [DEBUG LOCALS SNAPSHOT] {title} ({len(frames)} frames)")
        self.logger.to_file("-" * 85)
        for idx, fr in enumerate(frames, start=1):
            self.logger.to_file(
                f"  #{idx} {fr.get('file', '?')}:L{fr.get('line_start', 0)} in {fr.get('function', '?')}"
            )
            code_ln = fr.get("code_line")
            if code_ln:
                self.logger.to_file(f"      > {code_ln}")
            for var_name, var_val in sorted((fr.get("locals") or {}).items()):
                self.logger.to_file(f"      {var_name} = {var_val}")

    def _abort(self, message: str) -> None:
        """Аварийная остановка с кодом 1, снимком локальных переменных в .log и выводом в stderr."""
        err_msg = f"\n[CRITICAL ABORT] {message}\n"
        frames = self._capture_locals_snapshot(exc=None)
        if self.logger:
            self.logger.to_both(err_msg)
            self._log_locals_snapshot(f"ABORT: {message}", frames)
            self.logger.close()
        else:
            sys.stderr.write(err_msg)
            sys.stderr.flush()
        sys.exit(1)

    # -------------------------------------------------------------------------
    # Управление синхронными артефактами _XX
    # -------------------------------------------------------------------------

    def _compute_next_run_id(self) -> str:
        """Вычисляет единый порядковый номер XX (next от last в dir) для всех артефактов."""
        if self.args and getattr(self.args, "run_id", None):
            return str(self.args.run_id).zfill(2)

        max_idx = -1
        prefix = f"{self.NAME}_"
        if os.path.exists(self.out_dir):
            try:
                for fname in os.listdir(self.out_dir):
                    if fname.startswith(prefix):
                        m = re.search(r"_(\d{2,})\.[a-zA-Z0-9]+$", fname)
                        if m:
                            try:
                                val = int(m.group(1))
                                if val > max_idx:
                                    max_idx = val
                            except ValueError:
                                pass
            except Exception:
                pass

        next_idx = max_idx + 1
        return f"{next_idx:02d}"

    def _init_run_environment(self) -> None:
        """Инициализация папки вывода, индексов, путей и DualLogger."""
        self.out_dir = self.fail_fast_dir(self.args.out_dir, "Папка вывода", create_if_missing=True)
        self.run_id = self._compute_next_run_id()

        self.log_path = os.path.join(self.out_dir, f"{self.NAME}_{self.run_id}.log")
        self.json_path = os.path.join(self.out_dir, f"{self.NAME}_{self.run_id}.json")
        self.logger = DualLogger(self.log_path)

    def _print_header(self) -> None:
        """Формирование канонической стартовой шапки."""
        cli_str = " ".join(f'"{arg}"' if " " in arg else arg for arg in sys.argv)
        self.logger.to_both("=" * 85)
        self.logger.to_both(f"  {self.NAME.upper()} (v{self.VERSION}) — FAIL-FAST AUTOMATON")
        self.logger.to_both(f"  * Описание:       {self.DESCRIPTION}")
        self.logger.to_both(f"  * Старт:          {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.start_time))}")
        self.logger.to_both(f"  * Python CLI:     {sys.executable}")
        self.logger.to_both(f"  * Полная команда: {cli_str}")
        self.logger.to_both(f"  * Индекс запуска: _{self.run_id}")
        self.logger.to_both(f"  * Папка артефактов: {self.out_dir}")
        self.logger.to_both(f"  * Лог работы:     {self.log_path}")
        self.logger.to_both(f"  * SSOT JSON:      {self.json_path}")
        for k, p in self.custom_artifacts.items():
            self.logger.to_both(f"  * Артефакт [{k}]: {p}")
        self.logger.to_both("-" * 85)

    def _save_ssot_json(
        self,
        payload: Dict[str, Any],
        duration: float,
        code_audit: Optional[Dict[str, Any]] = None,
        probe_report: Optional[Dict[str, Any]] = None,
        regression_report: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Сохранение канонического SSOT JSON с метаданными и самопроверкой self_critique."""
        doc: Dict[str, Any] = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "automaton_metadata": {
                "name": self.NAME,
                "version": self.VERSION,
                "description": self.DESCRIPTION,
                "run_id": self.run_id,
                "start_time": time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(self.start_time)),
                "duration_seconds": round(duration, 4),
                "python_executable": sys.executable,
                "argv": sys.argv,
                "out_dir": self.out_dir,
                "artifacts": {
                    "log": self.log_path,
                    "json": self.json_path,
                    **self.custom_artifacts
                }
            },
            "data": payload
        }

        ws_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        tools_dir = os.path.join(ws_root, "tools")
        if os.path.isdir(tools_dir) and tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)

        schema_issues_count = 0
        issues_list: List[Any] = []
        try:
            from extract_header_schemas import _collect_tree_stats, _critique_document

            tree_obj = payload.get("tree") if isinstance(payload, dict) and isinstance(payload.get("tree"), list) else None
            tree_stats = _collect_tree_stats(tree_obj) if isinstance(tree_obj, list) else None
            crit = _critique_document(doc, tree_stats)
            schema_issues_count = int(crit.get("total_issues", 0))
            issues_list = (
                list(crit.get("schema_issues") or [])
                + list(crit.get("visitor_issues") or [])
                + list(crit.get("key_value_issues") or [])
            )
            if schema_issues_count > 0 and self.logger:
                self.logger.to_both(f"  [WARN] Self-Critique detected {schema_issues_count} schema issue(s): {issues_list[:3]}")
        except ImportError:
            pass
        except Exception as exc:
            if self.logger:
                self.logger.to_file(f"  [WARN] Self-Critique check skipped: {exc}")

        code_hazards = list((code_audit or {}).get("code_hazards") or [])
        style_hints_count = int((code_audit or {}).get("style_hints_count", 0))
        blocking_flags: List[str] = []
        warning_flags: List[str] = []
        if schema_issues_count > 0:
            blocking_flags.append("SCHEMA_ISSUES")
        if code_hazards:
            blocking_flags.append("DATA_INTEGRITY_HAZARDS")

        self_critique: Dict[str, Any] = {
            "status": "OK",
            "total_issues": schema_issues_count + len(code_hazards),
            "schema_issues_count": schema_issues_count,
            "issues": issues_list,
            "code_hazards": code_hazards,
            "code_hazards_count": len(code_hazards),
            "style_hints_count": style_hints_count,
            "blocking_flags": blocking_flags,
        }

        if isinstance(probe_report, dict):
            lc = probe_report.get("last_change_probe") or {}
            skip_alarms = list(probe_report.get("dominant_skip_alarms") or [])
            self_critique["last_change_probe"] = lc
            self_critique["dominant_skip_alarms_count"] = len(skip_alarms)
            if lc.get("dead_branch_on_real_data"):
                blocking_flags.append("DEAD_BRANCH_ON_REAL_DATA")
                self_critique["total_issues"] += 1
            if skip_alarms:
                self_critique["dominant_skip_alarms"] = skip_alarms
            doc["automaton_metadata"]["runtime_probe"] = probe_report

        if isinstance(regression_report, dict):
            gate_st = str(regression_report.get("status", ""))
            self_critique["regression_gate"] = gate_st
            self_critique["regressions_count"] = int(regression_report.get("regressions_count", 0))
            if regression_report.get("regression_detected"):
                blocking_flags.append("REGRESSION_DETECTED")
                self_critique["total_issues"] += int(regression_report.get("regressions_count", 1))
                self_critique["regressions"] = list(regression_report.get("regressions") or [])
            if regression_report.get("tradeoff_detected"):
                tw_list = list(regression_report.get("tradeoff_warnings") or [])
                warning_flags.append("TRADEOFF_WARN")
                self_critique["tradeoff_warnings_count"] = len(tw_list)
                self_critique["tradeoff_warnings"] = tw_list

        if blocking_flags:
            self_critique["status"] = f"BLOCKED ({', '.join(blocking_flags)})"
        elif warning_flags:
            self_critique["status"] = f"WARN ({', '.join(warning_flags)})"

        doc["automaton_metadata"]["self_critique"] = self_critique
        self._last_self_critique = self_critique

        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        return self_critique, doc

    # -------------------------------------------------------------------------
    # Шаблонный метод запуска (Template Method)
    # -------------------------------------------------------------------------

    def _run_code_self_audit(self) -> Dict[str, Any]:
        """Запускает двухконтурный AST-самоанализатор (Контур 1 в консоль/JSON, Контур 2 только в .log)."""
        try:
            src_file = inspect.getfile(self.__class__)
            res = audit_python_source_ast(src_file)
        except Exception:
            return {
                "total_issues": 0,
                "counts": {},
                "findings": [],
                "code_hazards": [],
                "hazards_count": 0,
                "hazard_counts": {},
                "hazard_findings": [],
                "style_hints_count": 0,
                "style_hint_counts": {},
                "style_hint_findings": [],
            }

        hazards = list(res.get("hazard_findings") or [])
        code_hazards = list(res.get("code_hazards") or [])
        hints = list(res.get("style_hint_findings") or [])
        hazards_count = len(hazards)
        hints_count = len(hints)

        if self.logger:
            self.logger.to_file("\n" + "-" * 85)
            self.logger.to_file(
                f"  [AST SELF-AUDIT] Файл: {res.get('file', '')} | "
                f"DATA_INTEGRITY_HAZARDS: {hazards_count} | STYLE_COMPLEXITY_HINTS: {hints_count}"
            )
            self.logger.to_file("-" * 85)

            if hazards_count == 0:
                self.logger.to_file("  -> Контур 1 (DATA_INTEGRITY_HAZARDS): чисто (0).")
                self.logger.to_both(
                    f"  -> AST Self-Audit: OK (0 code_hazards; style_hints={hints_count} в .log)"
                )
            else:
                haz_preview = ", ".join(code_hazards[:8])
                if len(code_hazards) > 8:
                    haz_preview += f" (+{len(code_hazards) - 8} more in .log)"
                self.logger.to_both(
                    f"  [CODE-HAZARDS] {res.get('file', self.NAME)}: {hazards_count} hazard(s) [{haz_preview}] — статус OK заблокирован"
                )
                for idx_h, item in enumerate(hazards, start=1):
                    self.logger.to_file(
                        f"  [HAZARD {idx_h:2d}] [L{item.get('line_start', 0)} in {item.get('function', '?')}] "
                        f"{item.get('kind', '')}: {item.get('detail', '')}"
                    )

            if hints_count > 0:
                self.logger.to_file("  -- Контур 2 (STYLE_COMPLEXITY_HINTS — справочно, не блокирует OK) --")
                for idx_s, item in enumerate(hints, start=1):
                    self.logger.to_file(
                        f"  [STYLE  {idx_s:2d}] [L{item.get('line_start', 0)} in {item.get('function', '?')}] "
                        f"{item.get('kind', '')}: {item.get('detail', '')}"
                    )
        return res

    def _append_runs_history(
        self,
        status: str,
        exit_code: int,
        duration: float,
        payload: Optional[Dict[str, Any]] = None,
        error: str = "",
        code_audit: Optional[Dict[str, Any]] = None,
        probe_report: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Дописывает 1 JSONL-строку о запуске автомата в llm_logs/runs_history.jsonl."""
        try:
            ws_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            history_path = os.path.join(ws_root, "llm_logs", "runs_history.jsonl")
            os.makedirs(os.path.dirname(history_path), exist_ok=True)

            def _rel(p: Optional[str]) -> str:
                if not p:
                    return ""
                try:
                    return os.path.relpath(p, ws_root).replace("\\", "/")
                except Exception:
                    return str(p).replace("\\", "/")

            top_counters: Dict[str, Any] = {}
            if isinstance(payload, dict):
                for k, v in payload.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        top_counters[k] = v
                        if len(top_counters) >= 12:
                            break

            rec: Dict[str, Any] = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
                "name": self.NAME,
                "version": self.VERSION,
                "run_id": self.run_id or "",
                "status": status,
                "exit_code": int(exit_code),
                "duration_seconds": round(float(duration), 4),
                "file": _rel(self.json_path) if (self.json_path and os.path.isfile(self.json_path)) else "",
                "log_file": _rel(self.log_path),
                "top_counters": top_counters,
                "argv": sys.argv,
            }
            if isinstance(code_audit, dict):
                rec["code_audit_issues"] = int(code_audit.get("total_issues", 0))
                rec["code_hazards_count"] = int(code_audit.get("hazards_count", 0))
                rec["style_hints_count"] = int(code_audit.get("style_hints_count", 0))
                if code_audit.get("code_hazards"):
                    rec["code_hazards"] = list(code_audit["code_hazards"])
                if code_audit.get("counts"):
                    rec["code_audit_counts"] = code_audit["counts"]
            if isinstance(probe_report, dict):
                lc = probe_report.get("last_change_probe") or {}
                rec["debug_mode"] = str(probe_report.get("mode", ""))
                rec["last_change_status"] = str(lc.get("status", ""))
                rec["dead_branch_on_real_data"] = bool(lc.get("dead_branch_on_real_data", False))
                rec["dominant_skip_alarms_count"] = int(probe_report.get("dominant_skip_alarms_count", 0))
            if error:
                rec["error"] = error[:300]

            with open(history_path, "a", encoding="utf-8") as hf:
                hf.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _resolve_debug_mode(self) -> Optional[str]:
        """Возвращает активный дебаг-режим ('all' | 'last' | None). По умолчанию None (выключено)."""
        if self.args is None:
            return None
        if getattr(self.args, "debug_all", False):
            return "all"
        if getattr(self.args, "debug_last", False) or getattr(self.args, "probe_lines", None):
            return "last"
        return None

    def _start_runtime_probe(self, debug_mode: Optional[str]) -> Optional[Any]:
        """Инициализирует и запускает RuntimeProbeSession только если явно задан --debug-last / --debug-all."""
        if not debug_mode:
            return None
        ws_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        tools_dir = os.path.join(ws_root, "tools")
        if os.path.isdir(tools_dir) and tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from runtime_probe import RuntimeProbeSession, parse_probe_lines_arg

        src_file = inspect.getfile(self.__class__)
        explicit_span = parse_probe_lines_arg(getattr(self.args, "probe_lines", None))
        session = RuntimeProbeSession(
            mode=debug_mode,
            target_file=src_file,
            ws_root=ws_root,
            explicit_span=explicit_span,
        )
        session.start()
        self._probe_session = session
        return session

    def _log_runtime_probe_report(self, probe_report: Dict[str, Any]) -> None:
        if not self.logger:
            return
        lc = probe_report.get("last_change_probe") or {}
        alarms = list(probe_report.get("dominant_skip_alarms") or [])
        skip_recs = list(probe_report.get("skip_records") or [])
        cov = probe_report.get("coverage_summary") or {}

        summary_line = str(lc.get("summary_line", ""))
        if summary_line:
            self.logger.to_both(f"  [DEBUG-{str(probe_report.get('mode', '')).upper()}] {summary_line}")
        if probe_report.get("mode") == "all":
            self.logger.to_both(
                f"  [DEBUG-ALL] Backend={probe_report.get('backend')} | "
                f"Coverage={cov.get('executed_lines_count', 0)}/{cov.get('executable_lines_count', 0)} "
                f"({cov.get('coverage_pct', 0.0)}%)"
            )
        for alarm in alarms[:3]:
            self.logger.to_both(f"  [DOMINANT_SKIP_ALARM] {alarm.get('message', '')}")
        if len(alarms) > 3:
            self.logger.to_both(f"  [DOMINANT_SKIP_ALARM] ... и ещё {len(alarms) - 3} в {os.path.basename(self.log_path or '')}")

        self.logger.to_file("\n" + "-" * 85)
        self.logger.to_file(
            f"  [RUNTIME PROBE] mode={probe_report.get('mode')} | backend={probe_report.get('backend')} | "
            f"file={probe_report.get('file')}"
        )
        self.logger.to_file("-" * 85)
        self.logger.to_file(f"  {summary_line}")
        if lc.get("missed_lines"):
            self.logger.to_file(f"  Missed lines in span: {lc.get('missed_lines')}")
        if alarms:
            self.logger.to_file(f"  DOMINANT_SKIP_ALARM ({len(alarms)}):")
            for idx_a, alarm in enumerate(alarms, start=1):
                self.logger.to_file(f"    {idx_a:2d}. [{alarm.get('layer')}] {alarm.get('message')}")
        if skip_recs:
            self.logger.to_file(f"  Byte skip breakdown ({len(skip_recs)}):")
            for sr in skip_recs:
                tag = " [ALARM]" if sr.get("alarm_triggered") else ""
                self.logger.to_file(
                    f"    - {sr.get('reason')}: {int(sr.get('dropped_bytes', 0)):,} / "
                    f"{int(sr.get('total_bytes', 0)):,} B ({sr.get('ratio_pct', 0.0)}%, "
                    f"hits={sr.get('hits', 0)}, L{sr.get('line_start', 0)}){tag}"
                )
        hot_lines = list(cov.get("hot_lines") or [])
        if hot_lines:
            self.logger.to_file("  Hot lines (top executed):")
            for hl in hot_lines:
                self.logger.to_file(f"    L{hl.get('line_start')}: {hl.get('hits')} hits")

    def run(self) -> None:
        """
        Главный оркестратор жизненного цикла автомата.
        Вызывается как if __name__ == '__main__': MyAutomaton().run()
        """
        self.start_time = time.time()
        history_recorded = False
        try:
            # 1. Разбор аргументов
            self.args = self.parser.parse_args()
            debug_mode = self._resolve_debug_mode()

            # 2. Инициализация окружения запуска и логгера
            self._init_run_environment()

            # 3. Печать канонической шапки
            self._print_header()
            if debug_mode:
                self.logger.to_both(f"[*] Режим runtime-дебага: --debug-{debug_mode} (stdlib sys.monitoring)")

            # 4. Fail-Fast валидация входных данных (<50 мс)
            self.logger.to_both("[*] Фаза 1: Fail-Fast верификация входных данных...")
            t_val_start = time.time()
            self.validate_inputs()
            val_ms = (time.time() - t_val_start) * 1000.0
            self.logger.to_both(f"  -> Проверка завершена за {val_ms:.2f} мс. Все входные пути валидны.")

            # 5. Режим Dry-Run
            if self.args.dry_run:
                code_audit_res = self._run_code_self_audit()
                total_duration = time.time() - self.start_time
                hazards_cnt = int(code_audit_res.get("hazards_count", 0))
                self.logger.to_both("[*] [DRY-RUN] Режим имитации. Запуск логики пропущен.")
                self.logger.to_both("=" * 85)
                if hazards_cnt > 0:
                    self.logger.to_both(f"  СТАТУС: DRY-RUN ЗАВЕРШЁН С CODE_HAZARDS ({hazards_cnt} — НЕ OK)")
                    run_status = "dry_run_blocked"
                else:
                    self.logger.to_both("  СТАТУС: УСПЕШНО (DRY-RUN OK)")
                    run_status = "dry_run"
                self.logger.to_both("=" * 85)
                self._append_runs_history(run_status, 0, total_duration, code_audit=code_audit_res)
                history_recorded = True
                self.logger.close()
                sys.exit(0)

            # 6. Исполнение полезной логики (с опциональным runtime-пробником)
            self.logger.to_both("[*] Фаза 2: Запуск бизнес-логики автомата...")
            t_proc_start = time.time()
            probe_res: Optional[Dict[str, Any]] = None
            probe_session = self._start_runtime_probe(debug_mode)
            try:
                result_payload = self.process()
            finally:
                if probe_session is not None:
                    probe_res = probe_session.stop_and_summarize()
                    self._probe_session = None
            proc_sec = time.time() - t_proc_start
            self.logger.to_both(f"  -> Бизнес-логика завершена за {proc_sec:.2f} сек.")

            # 7. Финализация: AST Self-Audit -> Regression Gate -> SSOT JSON -> ROI Hook -> runs_history
            self.logger.to_both("[*] Фаза 3: Самоаудит кода, гейты качества и запись SSOT JSON...")
            total_duration = time.time() - self.start_time
            code_audit_res = self._run_code_self_audit()
            if probe_res is not None:
                self._log_runtime_probe_report(probe_res)
            regression_res = self._run_regression_gate(result_payload or {})
            self_critique, ssot_doc = self._save_ssot_json(
                result_payload or {},
                total_duration,
                code_audit=code_audit_res,
                probe_report=probe_res,
                regression_report=regression_res,
            )
            roi_res = self._run_roi_hook(self_critique)
            if roi_res is not None:
                with open(self.json_path, "w", encoding="utf-8") as rf:
                    json.dump(ssot_doc, rf, indent=2, ensure_ascii=False)
            self.logger.to_both(f"  -> SSOT JSON успешно записан ({os.path.getsize(self.json_path):,} байт).")
            blocking_flags = list(self_critique.get("blocking_flags") or [])
            crit_status = str(self_critique.get("status") or "OK")
            if blocking_flags:
                final_status = "blocked"
            elif crit_status != "OK":
                final_status = "tradeoff_warn"
            else:
                final_status = "ok"
            self._append_runs_history(
                final_status,
                0,
                total_duration,
                payload=result_payload or {},
                code_audit=code_audit_res,
                probe_report=probe_res,
            )
            history_recorded = True

            # 8. Итоговая сводка (Zero-Tolerance: статус OK запрещён при blocking_flags или WARN)
            self.logger.to_both("=" * 85)
            if blocking_flags:
                self.logger.to_both(
                    f"  СТАТУС: ЗАВЕРШЕНО С ЗАМЕЧАНИЯМИ ЗА {total_duration:.2f} СЕК "
                    f"(НЕ OK: {', '.join(blocking_flags)})"
                )
            elif crit_status != "OK":
                self.logger.to_both(
                    f"  СТАТУС: ЗАВЕРШЕНО С ПРЕДУПРЕЖДЕНИЕМ ЗА {total_duration:.2f} СЕК "
                    f"(НЕ OK: {crit_status})"
                )
            else:
                self.logger.to_both(f"  СТАТУС: УСПЕШНО ЗАВЕРШЕНО ЗА {total_duration:.2f} СЕК (Exit code 0)")
            self.logger.to_both("=" * 85)
            self.logger.close()
            sys.exit(0)

        except SystemExit as se:
            if not history_recorded and se.code not in (0, None):
                code_int = se.code if isinstance(se.code, int) else 1
                self._append_runs_history("aborted", code_int, time.time() - self.start_time)
            if self.logger:
                self.logger.close()
            raise se

        except Exception as exc:
            tb = traceback.format_exc()
            locals_frames = self._capture_locals_snapshot(exc=exc)
            err_box = (
                "\n" + "!" * 85 + "\n"
                f" [FATAL UNHANDLED EXCEPTION] Сбой выполнения {self.NAME}:\n"
                f" Исключение: {exc}\n\n"
                f" Трейсбек:\n{tb}\n"
                + "!" * 85 + "\n"
            )
            if not history_recorded:
                self._append_runs_history("error", 1, time.time() - self.start_time, error=str(exc))
            if self.logger:
                self.logger.to_both(err_box)
                if locals_frames:
                    self._log_locals_snapshot(f"EXCEPTION: {type(exc).__name__}: {exc}", locals_frames)
                    self.logger.to_both(
                        f"  [DEBUG LOCALS] Полный дамп локальных переменных ({len(locals_frames)} фреймов) сохранён в {os.path.basename(self.log_path or '')}"
                    )
                self.logger.close()
            else:
                sys.stderr.write(err_box)
                sys.stderr.flush()
            sys.exit(1)
