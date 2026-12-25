#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RUNTIME PROBE & DIAGNOSTICS (Stdlib-only: sys.monitoring / sys.settrace / ast / traceback)
Обеспечивает дебаг-режимы BaseAutomaton (`--debug-last`, `--debug-all`, default: OFF):
- LAST_CHANGE_PROBE: проверка исполнения строк/веток последней правки из llm_logs/ast_timelapse.jsonl
  (с приоритетом diff-строк old_body vs new_body и однократным DISABLE на горячих циклах)
  с вердиктами HIT / PARTIAL / MISS и флагом DEAD_BRANCH_ON_REAL_DATA.
- DOMINANT_SKIP_ALARM: двухслойный радар доминирующих веток пропуска (умный счётчик guard-веток
  continue/break/return в циклах + точный трекер байтов add_probe_volume()/record_skip()).
- capture_exception_locals / capture_caller_locals: снимок локальных переменных при сбоях и _abort().
"""

from __future__ import annotations

import ast
import difflib
import inspect
import json
import os
import sys
import traceback
from types import CodeType, FrameType
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

_ACTIVE_PROBE_SESSION: Optional["RuntimeProbeSession"] = None
_SKIP_COUNTER_HINTS = ("skip", "drop", "ignore", "miss", "err", "boil", "reject", "omit", "discard")
_OUTPUT_MUTATION_METHODS = frozenset({"append", "extend", "add", "update", "write", "insert"})


def add_probe_volume_active(scope: str, volume_bytes: int) -> None:
    """Модульный хелпер для свободных функций: добавляет объём входных байт для scope (0 оверхед без --debug-*)."""
    sess = _ACTIVE_PROBE_SESSION
    if sess is None:
        return
    sess.add_volume(scope=scope, volume_bytes=volume_bytes)


def record_skip_active(
    reason: str,
    dropped_bytes: int,
    total_bytes: int = 0,
    scope: str = "",
    accumulate_total: bool = False,
) -> None:
    """Модульный хелпер для свободных функций: фиксирует пропуск в активной сессии без проброса self."""
    sess = _ACTIVE_PROBE_SESSION
    if sess is None:
        return
    try:
        caller_line = int(sys._getframe(1).f_lineno)
    except Exception:
        caller_line = 0
    sess.record_skip(
        reason=reason,
        dropped_bytes=dropped_bytes,
        total_bytes=total_bytes,
        caller_line=caller_line,
        accumulate_total=accumulate_total,
        scope=scope,
    )


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def _norm_rel(path_str: str, ws_root: str) -> str:
    try:
        return os.path.relpath(os.path.abspath(path_str), os.path.abspath(ws_root)).replace("\\", "/")
    except ValueError:
        return str(path_str).replace("\\", "/")


def parse_probe_lines_arg(spec: Optional[str]) -> Optional[Tuple[int, int]]:
    """Разбирает спецификацию диапазона строк вида '160-175', '160:175' или '160'."""
    if not spec:
        return None
    raw = str(spec).strip()
    if not raw:
        return None
    sep = "-" if "-" in raw else (":" if ":" in raw else "")
    if sep:
        parts = raw.split(sep, 1)
        start = int(parts[0].strip())
        end = int(parts[1].strip())
    else:
        start = int(raw)
        end = start
    if start <= 0 or end < start:
        raise ValueError(f"Invalid --probe-lines span: '{spec}' (expected START-END with 1 <= START <= END)")
    return (start, end)


def _compute_diff_changed_lines(old_body: Any, new_body: Any, new_line_start: int) -> List[int]:
    """Вычисляет точные номера добавленных/изменённых строк в new_body относительно old_body."""
    if not isinstance(old_body, str) or not isinstance(new_body, str) or not new_body:
        return []
    old_lines = old_body.splitlines()
    new_lines = new_body.splitlines()
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    changed: Set[int] = set()
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag in ("replace", "insert"):
            for j in range(j1, j2):
                changed.add(new_line_start + j)
    return sorted(changed)

def _find_last_run_timestamp(ws_root: str, target_file: str) -> str:
    """Находит timestamp (`YYYY-MM-DD HH:MM:SS`) последнего прогона скрипта `target_file` в `llm_logs/runs_history.jsonl`."""
    hist_path = os.path.join(os.path.abspath(ws_root), "llm_logs", "runs_history.jsonl")
    if not os.path.isfile(hist_path):
        return ""
    target_rel_low = _norm_rel(target_file, ws_root).lower()
    target_stem_low = os.path.splitext(os.path.basename(target_file))[0].lower()
    last_ts = ""
    with open(hist_path, "r", encoding="utf-8", errors="replace") as f:
        for raw_ln in f:
            ln = raw_ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rec_name = str(rec.get("name", "")).strip().lower()
            argv_list = rec.get("argv") or []
            argv0 = str(argv_list[0]).replace("\\", "/").lower() if isinstance(argv_list, list) and argv_list else ""
            if (
                rec_name == target_stem_low
                or argv0.endswith("/" + target_rel_low)
                or os.path.basename(argv0) == os.path.basename(target_rel_low)
            ):
                ts_val = str(rec.get("ts", "")).strip().replace("T", " ")
                if ts_val:
                    last_ts = ts_val
    return last_ts


def _resolve_current_ast_entity_spans(target_file: str) -> Dict[str, Tuple[int, int]]:
    """Возвращает карту `{entity_name: (line_start, line_end)}` по текущему AST файла на диске."""
    if not os.path.isfile(target_file):
        return {}
    try:
        with open(target_file, "r", encoding="utf-8", errors="replace") as f:
            tree = ast.parse(f.read(), filename=target_file)
    except SyntaxError:
        return {}

    spans: Dict[str, Tuple[int, int]] = {}

    def _walk(nodes: List[ast.stmt], prefix: str) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                l_s = int(getattr(node, "lineno", 0) or 0)
                l_e = int(getattr(node, "end_lineno", l_s) or l_s)
                qual = f"{prefix}.{node.name}" if prefix else node.name
                if l_s > 0 and l_e >= l_s:
                    spans[node.name] = (l_s, l_e)
                    spans[qual] = (l_s, l_e)
                if isinstance(node, ast.ClassDef):
                    _walk(node.body, qual)

    _walk(tree.body, "")
    return spans

def _merge_batch_change_entries(
    active_batch: List[Dict[str, Any]],
    target_file: str,
    parse_errors_count: int,
) -> Dict[str, Any]:
    if len(active_batch) == 1:
        single = dict(active_batch[0])
        single.pop("old_body", None)
        single.pop("new_body", None)
        single["revisions_count"] = 1
        single["patched_entities"] = [single["entity_name"]] if single.get("entity_name") else []
        return single

    cur_spans = _resolve_current_ast_entity_spans(target_file)
    latest_by_entity: Dict[str, Dict[str, Any]] = {}
    ordered_entities: List[str] = []
    for e in active_batch:
        ename = str(e.get("entity_name") or f"L{e['line_start']}-{e['line_end']}")
        if ename not in latest_by_entity:
            ordered_entities.append(ename)
        latest_by_entity[ename] = e

    merged_changed: Set[int] = set()
    min_start = min(int(e["line_start"]) for e in active_batch)
    max_end = max(int(e["line_end"]) for e in active_batch)
    for ename in ordered_entities:
        e = latest_by_entity[ename]
        if ename in cur_spans:
            c_start, c_end = cur_spans[ename]
            min_start = min(min_start, c_start)
            max_end = max(max_end, c_end)
            c_lines = _compute_diff_changed_lines(e.get("old_body"), e.get("new_body"), c_start)
            merged_changed.update(c_lines if c_lines else range(c_start, c_end + 1))
        else:
            e_lines = list(e.get("changed_lines") or [])
            merged_changed.update(e_lines if e_lines else range(int(e["line_start"]), int(e["line_end"]) + 1))

    last_e = active_batch[-1]
    return {
        "rev_id": str(last_e.get("rev_id", "")),
        "ts": str(last_e.get("ts", "")),
        "entity_name": "+".join(ordered_entities),
        "patched_entities": ordered_entities,
        "revisions_count": len(active_batch),
        "mode": str(last_e.get("mode", "")),
        "line_start": min_start,
        "line_end": max_end,
        "changed_lines": sorted(merged_changed),
        "reason": str(last_e.get("reason", "")),
        "file": str(last_e.get("file", "")),
        "parse_errors_count": parse_errors_count,
    }


def find_last_change_span(ws_root: str, target_file: str) -> Optional[Dict[str, Any]]:
    """
    Находит все AST-правки для `target_file` в `llm_logs/ast_timelapse.jsonl`,
    сделанные после предыдущего запуска автомата (по `llm_logs/runs_history.jsonl`),
    либо последнюю AST-правку, если после предыдущего запуска новых правок не было.
    """
    tl_path = os.path.join(os.path.abspath(ws_root), "llm_logs", "ast_timelapse.jsonl")
    if not os.path.isfile(tl_path):
        return None

    target_rel_low = _norm_rel(target_file, ws_root).lower()
    target_base_low = os.path.basename(target_file).lower()
    exact_entries: List[Dict[str, Any]] = []
    base_entries: List[Dict[str, Any]] = []
    parse_errors_count = 0

    with open(tl_path, "r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            ln = raw_line.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                parse_errors_count += 1
                continue
            if not isinstance(rec, dict) or str(rec.get("mode", "")).lower() == "delete":
                continue
            l_start = rec.get("new_line_start")
            l_end = rec.get("new_line_end")
            if not isinstance(l_start, int) or not isinstance(l_end, int) or l_start <= 0 or l_end < l_start:
                continue

            rec_file = str(rec.get("file", "")).replace("\\", "/").lstrip("./").lower()
            changed_lines = _compute_diff_changed_lines(rec.get("old_body"), rec.get("new_body"), l_start)
            entry = {
                "rev_id": str(rec.get("rev_id", "")),
                "ts": str(rec.get("ts", "")),
                "entity_name": str(rec.get("entity_name", "")),
                "mode": str(rec.get("mode", rec.get("action", ""))),
                "line_start": l_start,
                "line_end": l_end,
                "old_body": rec.get("old_body"),
                "new_body": rec.get("new_body"),
                "changed_lines": changed_lines,
                "reason": str(rec.get("reason", "")),
                "file": str(rec.get("file", "")),
                "parse_errors_count": parse_errors_count,
            }
            if rec_file == target_rel_low:
                exact_entries.append(entry)
            elif os.path.basename(rec_file) == target_base_low:
                base_entries.append(entry)

    candidates = exact_entries or base_entries
    if not candidates:
        return None

    last_run_ts = _find_last_run_timestamp(ws_root, target_file)
    if last_run_ts:
        since_run = [e for e in candidates if str(e.get("ts", "")).replace("T", " ") > last_run_ts]
    else:
        since_run = list(candidates)

    active_batch = since_run if since_run else [candidates[-1]]
    return _merge_batch_change_entries(active_batch, target_file, parse_errors_count)


def _is_docstring_stmt(stmt: ast.stmt, parent: ast.AST) -> bool:
    if not isinstance(parent, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    body = getattr(parent, "body", None)
    if not body or body[0] is not stmt:
        return False
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _condition_preview(node: ast.AST, max_len: int = 80) -> str:
    if hasattr(ast, "unparse"):
        try:
            text = ast.unparse(node).replace("\n", " ").strip()
            return text if len(text) <= max_len else text[: max_len - 3] + "..."
        except Exception:
            return type(node).__name__
    return type(node).__name__


def _is_happy_path_exit_block(stmts: List[ast.stmt], stmt: ast.stmt, guard_cond: str) -> bool:
    """Возвращает True, если ветка с continue/break/return — это нормальный happy-path (пишет результат/счётчик), а не пропуск данных."""
    if not guard_cond:
        return True
    if isinstance(stmt, ast.Return) and stmt.value is not None:
        if not (isinstance(stmt.value, ast.Constant) and stmt.value.value in (None, False, 0, "")):
            return True
    for sib in stmts:
        if sib is stmt:
            continue
        for sub in ast.walk(sib):
            if isinstance(sub, ast.AugAssign) and isinstance(sub.target, ast.Name):
                vlow = sub.target.id.lower()
                if not any(h in vlow for h in _SKIP_COUNTER_HINTS):
                    return True
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                if sub.func.attr in _OUTPUT_MUTATION_METHODS:
                    return True
    return False


def _collect_ast_probe_metadata(
    target_file: str,
    span: Optional[Tuple[int, int]],
    changed_lines: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Извлекает исполняемые строки (по span и по diff) и guard-точки пропуска в циклах по AST целевого файла."""
    with open(target_file, "r", encoding="utf-8", errors="replace") as f:
        src = f.read()
    tree = ast.parse(src, filename=target_file)

    all_exec_lines: Set[int] = set()
    span_exec_lines: Set[int] = set()
    diff_exec_lines: Set[int] = set()
    changed_set: Set[int] = set(changed_lines or [])
    loop_skip_sites: List[Dict[str, Any]] = []
    enclosing_fn = ""

    def _in_span(lineno: int) -> bool:
        if span is None:
            return True
        return span[0] <= lineno <= span[1]

    def _visit_block(
        stmts: List[ast.stmt],
        parent: ast.AST,
        fn_name: str,
        enclosing_loop: Optional[Tuple[int, int]],
        guard_cond: str,
    ) -> None:
        nonlocal enclosing_fn
        for stmt in stmts:
            lineno = int(getattr(stmt, "lineno", 0) or 0)
            end_lineno = int(getattr(stmt, "end_lineno", lineno) or lineno)

            if _is_docstring_stmt(stmt, parent):
                continue

            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sub_name = f"{fn_name}.{stmt.name}" if fn_name else stmt.name
                if span is not None and lineno <= span[0] and end_lineno >= span[1]:
                    enclosing_fn = sub_name
                _visit_block(stmt.body, stmt, sub_name, None, "")
                continue

            if isinstance(stmt, ast.ClassDef):
                sub_name = f"{fn_name}.{stmt.name}" if fn_name else stmt.name
                _visit_block(stmt.body, stmt, sub_name, None, "")
                continue

            if lineno > 0:
                all_exec_lines.add(lineno)
                if _in_span(lineno):
                    span_exec_lines.add(lineno)
                    if lineno in changed_set:
                        diff_exec_lines.add(lineno)

            if enclosing_loop is not None and isinstance(stmt, (ast.Continue, ast.Break, ast.Return)):
                if not _is_happy_path_exit_block(stmts, stmt, guard_cond):
                    loop_line, loop_body_first = enclosing_loop
                    loop_skip_sites.append({
                        "function": fn_name or "<module>",
                        "loop_line": loop_line,
                        "loop_body_first_line": loop_body_first,
                        "skip_line": lineno,
                        "skip_kind": type(stmt).__name__.lower(),
                        "condition": guard_cond,
                    })

            if isinstance(stmt, ast.If):
                cond_txt = _condition_preview(stmt.test)
                _visit_block(stmt.body, stmt, fn_name, enclosing_loop, cond_txt)
                if stmt.orelse:
                    _visit_block(stmt.orelse, stmt, fn_name, enclosing_loop, f"else({cond_txt})")
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                body_first = int(getattr(stmt.body[0], "lineno", lineno) or lineno) if stmt.body else lineno
                _visit_block(stmt.body, stmt, fn_name, (lineno, body_first), "")
                if stmt.orelse:
                    _visit_block(stmt.orelse, stmt, fn_name, enclosing_loop, guard_cond)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _visit_block(stmt.body, stmt, fn_name, enclosing_loop, guard_cond)
            elif isinstance(stmt, ast.Try):
                _visit_block(stmt.body, stmt, fn_name, enclosing_loop, guard_cond)
                for h in stmt.handlers:
                    h_cond = f"except {_condition_preview(h.type)}" if h.type else "except"
                    _visit_block(h.body, h, fn_name, enclosing_loop, h_cond)
                if stmt.orelse:
                    _visit_block(stmt.orelse, stmt, fn_name, enclosing_loop, guard_cond)
                if stmt.finalbody:
                    _visit_block(stmt.finalbody, stmt, fn_name, enclosing_loop, guard_cond)

    _visit_block(tree.body, tree, "", None, "")
    return {
        "all_executable_lines": sorted(all_exec_lines),
        "span_executable_lines": sorted(span_exec_lines),
        "diff_executable_lines": sorted(diff_exec_lines),
        "loop_skip_sites": loop_skip_sites,
        "enclosing_function": enclosing_fn,
    }


def _safe_repr(value: Any, max_len: int = 240) -> str:
    try:
        raw = repr(value)
    except Exception as exc:
        return f"<unrepresentable {type(value).__name__}: {exc}>"
    if len(raw) <= max_len:
        return raw
    return f"{raw[:max_len]}... [truncated, len={len(raw)}]"


def capture_exception_locals(
    exc: BaseException,
    max_frames: int = 10,
    max_val_len: int = 240,
) -> List[Dict[str, Any]]:
    """Снимает снимок локальных переменных по стеку исключения (stdlib TracebackException)."""
    frames_out: List[Dict[str, Any]] = []
    tb_exc = traceback.TracebackException.from_exception(exc, capture_locals=True)
    stack_frames = list(tb_exc.stack)[-max_frames:]
    for fs in stack_frames:
        loc_map: Dict[str, str] = {}
        if fs.locals:
            for k, v in fs.locals.items():
                val_s = str(v)
                if len(val_s) > max_val_len:
                    val_s = f"{val_s[:max_val_len]}... [truncated, len={len(val_s)}]"
                loc_map[str(k)] = val_s
        frames_out.append({
            "file": str(fs.filename).replace("\\", "/"),
            "line_start": int(fs.lineno or 0),
            "function": str(fs.name),
            "code_line": str(fs.line or "").strip(),
            "locals": loc_map,
        })
    return frames_out


def capture_caller_locals(
    skip_frames: int = 2,
    max_frames: int = 6,
    max_val_len: int = 240,
) -> List[Dict[str, Any]]:
    """Снимает снимок локальных переменных активного стека вызовов (для _abort())."""
    frames_out: List[Dict[str, Any]] = []
    frame: Optional[FrameType] = inspect.currentframe()
    try:
        for _ in range(skip_frames):
            if frame is None:
                break
            frame = frame.f_back
        count = 0
        while frame is not None and count < max_frames:
            loc_map: Dict[str, str] = {}
            for k, v in list(frame.f_locals.items()):
                if str(k).startswith("__"):
                    continue
                loc_map[str(k)] = _safe_repr(v, max_len=max_val_len)
            frames_out.append({
                "file": str(frame.f_code.co_filename).replace("\\", "/"),
                "line_start": int(frame.f_lineno),
                "function": str(frame.f_code.co_name),
                "locals": loc_map,
            })
            frame = frame.f_back
            count += 1
    finally:
        del frame
    return frames_out


class RuntimeProbeSession:
    """
    Управляет сессией трассировки (sys.monitoring в Python 3.12+ с fallback на sys.settrace)
    для режимов `--debug-last` и `--debug-all`.
    """

    def __init__(
        self,
        mode: str,
        target_file: str,
        ws_root: str,
        explicit_span: Optional[Tuple[int, int]] = None,
        dominant_branch_pct: float = 50.0,
        dominant_branch_min_iters: int = 20,
        dominant_skip_byte_pct: float = 15.0,
    ) -> None:
        self.mode = mode  # "last" | "all"
        self.target_file = os.path.abspath(target_file)
        self.target_norm = _norm_path(self.target_file)
        self.ws_root = os.path.abspath(ws_root)
        self.dominant_branch_pct = float(dominant_branch_pct)
        self.dominant_branch_min_iters = int(dominant_branch_min_iters)
        self.dominant_skip_byte_pct = float(dominant_skip_byte_pct)

        self.last_change_rec: Optional[Dict[str, Any]] = None
        if explicit_span is not None:
            self.last_change_rec = {
                "rev_id": "manual",
                "entity_name": "",
                "line_start": explicit_span[0],
                "line_end": explicit_span[1],
                "changed_lines": [],
                "reason": "--probe-lines override",
            }
        else:
            self.last_change_rec = find_last_change_span(self.ws_root, self.target_file)

        span_tuple: Optional[Tuple[int, int]] = None
        changed_lines: List[int] = []
        if self.last_change_rec is not None:
            span_tuple = (
                int(self.last_change_rec["line_start"]),
                int(self.last_change_rec["line_end"]),
            )
            changed_lines = list(self.last_change_rec.get("changed_lines") or [])
        self.ast_meta = _collect_ast_probe_metadata(self.target_file, span_tuple, changed_lines=changed_lines)
        if self.last_change_rec is not None and not self.last_change_rec.get("entity_name"):
            self.last_change_rec["entity_name"] = self.ast_meta.get("enclosing_function", "")

        self.line_hits: Dict[int, int] = {}
        self.scope_volumes: Dict[str, int] = {}
        self.skip_records: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
        self.backend: str = "none"
        self._tool_id: Optional[int] = None
        self._monitored_codes: List[CodeType] = []
        self._prev_trace: Optional[Callable[..., Any]] = None
        self._active: bool = False

    def add_volume(self, scope: str, volume_bytes: int) -> None:
        """Регистрирует знаменатель объёма входных байт для `scope` (1 раз на файл/трек)."""
        sc = str(scope or "default")
        self.scope_volumes[sc] = self.scope_volumes.get(sc, 0) + max(0, int(volume_bytes))

    def record_skip(
        self,
        reason: str,
        dropped_bytes: int,
        total_bytes: int = 0,
        caller_line: int = 0,
        accumulate_total: bool = False,
        scope: str = "",
    ) -> None:
        """Фиксирует явный сброс данных в ветке пропуска (Layer 2 DOMINANT_SKIP_ALARM)."""
        line_no = int(caller_line)
        if line_no <= 0:
            try:
                line_no = int(sys._getframe(1).f_lineno)
            except Exception:
                line_no = 0
        sc = str(scope or "")
        key = (line_no, sc, str(reason))
        bucket = self.skip_records.setdefault(
            key, {"hits": 0, "dropped_bytes": 0, "total_bytes": 0, "scope": sc}
        )
        bucket["hits"] += 1
        bucket["dropped_bytes"] += max(0, int(dropped_bytes))
        tb = max(0, int(total_bytes))
        if accumulate_total:
            bucket["total_bytes"] += tb
        elif tb > bucket["total_bytes"]:
            bucket["total_bytes"] = tb

    def start(self) -> None:
        """Включает трассировку строк только для целевого файла и регистрирует активную сессию."""
        global _ACTIVE_PROBE_SESSION
        if self._active:
            return
        _ACTIVE_PROBE_SESSION = self
        if hasattr(sys, "monitoring") and self._start_sys_monitoring():
            self.backend = "sys.monitoring"
            self._active = True
            return
        self._start_settrace()
        self.backend = "sys.settrace"
        self._active = True

    def _code_matches_mode(self, code: CodeType) -> bool:
        """В mode='last' отсекает горячие функции вне диапазона последней правки (нулевой оверхед на остальной файл)."""
        if self.mode != "last" or self.last_change_rec is None:
            return True
        s_start = int(self.last_change_rec["line_start"])
        s_end = int(self.last_change_rec["line_end"])
        first_ln = int(getattr(code, "co_firstlineno", 0) or 0)
        if first_ln > s_end:
            return False
        if hasattr(code, "co_lines"):
            max_ln = first_ln
            for _, _, ln in code.co_lines():
                if ln is not None and ln > max_ln:
                    max_ln = ln
            return max_ln >= s_start
        return True

    def _start_sys_monitoring(self) -> bool:
        mon = sys.monitoring
        candidate_ids = [mon.PROFILER_ID, 3, 4, 5, 2]
        chosen_id: Optional[int] = None
        for cid in candidate_ids:
            try:
                mon.use_tool_id(cid, "agy_runtime_probe")
                chosen_id = cid
                break
            except ValueError:
                continue
        if chosen_id is None:
            return False

        self._tool_id = chosen_id
        target_norm = self.target_norm
        line_hits = self.line_hits
        monitored_codes = self._monitored_codes
        disable_token = mon.DISABLE
        line_ev = mon.events.LINE
        code_matches = self._code_matches_mode
        is_last_mode = self.mode == "last"

        def _on_py_start(code: CodeType, instruction_offset: int) -> Any:
            if _norm_path(code.co_filename) == target_norm and code_matches(code):
                mon.set_local_events(chosen_id, code, line_ev)
                monitored_codes.append(code)
            return disable_token

        def _on_line(code: CodeType, line_number: int) -> Any:
            line_hits[line_number] = line_hits.get(line_number, 0) + 1
            if is_last_mode:
                return disable_token
            return None

        mon.register_callback(chosen_id, mon.events.PY_START, _on_py_start)
        mon.register_callback(chosen_id, line_ev, _on_line)
        mon.set_events(chosen_id, mon.events.PY_START)
        return True

    def _start_settrace(self) -> None:
        target_norm = self.target_norm
        line_hits = self.line_hits
        code_matches = self._code_matches_mode
        self._prev_trace = sys.gettrace()

        def _local_trace(frame: FrameType, event: str, arg: Any) -> Any:
            if event == "line":
                ln = frame.f_lineno
                line_hits[ln] = line_hits.get(ln, 0) + 1
            return _local_trace

        def _global_trace(frame: FrameType, event: str, arg: Any) -> Any:
            if event == "call" and _norm_path(frame.f_code.co_filename) == target_norm and code_matches(frame.f_code):
                return _local_trace
            return None

        sys.settrace(_global_trace)

    def stop(self) -> None:
        """Безопасно отключает трассировку и освобождает слот sys.monitoring."""
        global _ACTIVE_PROBE_SESSION
        if _ACTIVE_PROBE_SESSION is self:
            _ACTIVE_PROBE_SESSION = None
        if not self._active:
            return
        self._active = False
        if self.backend == "sys.monitoring" and self._tool_id is not None:
            mon = sys.monitoring
            tid = self._tool_id
            try:
                mon.set_events(tid, 0)
                for code in self._monitored_codes:
                    mon.set_local_events(tid, code, 0)
                mon.register_callback(tid, mon.events.PY_START, None)
                mon.register_callback(tid, mon.events.LINE, None)
            finally:
                mon.free_tool_id(tid)
                self._tool_id = None
                self._monitored_codes.clear()
        elif self.backend == "sys.settrace":
            sys.settrace(self._prev_trace)
            self._prev_trace = None

    def _resolve_target_exec_lines(self) -> Tuple[List[int], str]:
        diff_lines = list(self.ast_meta.get("diff_executable_lines") or [])
        if diff_lines:
            return diff_lines, "diff_lines"
        return list(self.ast_meta.get("span_executable_lines") or []), "entity_span"

    def _build_last_change_report(self) -> Dict[str, Any]:
        if self.last_change_rec is None:
            return {
                "status": "NO_SPAN_FOUND",
                "dead_branch_on_real_data": False,
                "detail": "Последняя правка текущего файла не найдена в llm_logs/ast_timelapse.jsonl (и не задан --probe-lines).",
                "summary_line": "LAST_CHANGE: NO_SPAN_FOUND (нет записи в ast_timelapse.jsonl)",
            }

        l_start = int(self.last_change_rec["line_start"])
        l_end = int(self.last_change_rec["line_end"])
        entity = str(self.last_change_rec.get("entity_name") or "<span_range>")
        rev_id = str(self.last_change_rec.get("rev_id", ""))
        revs_cnt = int(self.last_change_rec.get("revisions_count", 1))
        patched_entities = list(self.last_change_rec.get("patched_entities") or ([entity] if entity else []))
        exec_lines, probe_scope = self._resolve_target_exec_lines()

        if not exec_lines:
            return {
                "status": "NO_EXECUTABLE_LINES",
                "dead_branch_on_real_data": False,
                "probe_scope": probe_scope,
                "rev_id": rev_id,
                "revisions_count": revs_cnt,
                "patched_entities": patched_entities,
                "entity_name": entity,
                "line_start": l_start,
                "line_end": l_end,
                "executable_lines_count": 0,
                "hit_lines_count": 0,
                "missed_lines_count": 0,
                "total_hits": 0,
                "missed_lines": [],
                "summary_line": f"LAST_CHANGE: {entity} L{l_start}-{l_end} [{probe_scope}] -> NO_EXECUTABLE_LINES",
            }

        hit_lines = [ln for ln in exec_lines if self.line_hits.get(ln, 0) > 0]
        missed_lines = [ln for ln in exec_lines if self.line_hits.get(ln, 0) == 0]
        total_hits = sum(self.line_hits.get(ln, 0) for ln in exec_lines)

        if total_hits == 0:
            status = "MISS"
            dead_flag = True
        elif missed_lines:
            status = "PARTIAL"
            dead_flag = False
        else:
            status = "HIT"
            dead_flag = False

        scope_tag = " [diff]" if probe_scope == "diff_lines" else ""
        summary_line = (
            f"LAST_CHANGE: {entity} L{l_start}-{l_end}{scope_tag} -> {status} "
            f"({len(hit_lines)}/{len(exec_lines)} lines, {total_hits} hits)"
        )
        if dead_flag:
            summary_line += " [DEAD_BRANCH_ON_REAL_DATA]"

        return {
            "status": status,
            "dead_branch_on_real_data": dead_flag,
            "probe_scope": probe_scope,
            "rev_id": rev_id,
            "revisions_count": revs_cnt,
            "patched_entities": patched_entities,
            "entity_name": entity,
            "line_start": l_start,
            "line_end": l_end,
            "executable_lines_count": len(exec_lines),
            "hit_lines_count": len(hit_lines),
            "missed_lines_count": len(missed_lines),
            "total_hits": total_hits,
            "missed_lines": missed_lines,
            "summary_line": summary_line,
        }

    def _effective_skip_total(self, stats: Dict[str, Any]) -> int:
        sc = str(stats.get("scope") or "")
        if sc and self.scope_volumes.get(sc, 0) > 0:
            return int(self.scope_volumes[sc])
        return int(stats.get("total_bytes", 0))

    def _build_dominant_skip_alarms(self) -> List[Dict[str, Any]]:
        alarms: List[Dict[str, Any]] = []

        # Layer 1: automatic branch-dominance radar on loops (only meaningful in full-count mode='all')
        if self.mode == "all":
            for site in self.ast_meta.get("loop_skip_sites") or []:
                skip_ln = int(site["skip_line"])
                loop_iters = max(
                    self.line_hits.get(int(site["loop_line"]), 0),
                    self.line_hits.get(int(site["loop_body_first_line"]), 0),
                )
                skip_hits = self.line_hits.get(skip_ln, 0)
                if loop_iters < self.dominant_branch_min_iters or skip_hits <= 0:
                    continue
                ratio_pct = round((skip_hits / loop_iters) * 100.0, 2)
                if ratio_pct >= self.dominant_branch_pct:
                    alarms.append({
                        "layer": "branch_radar",
                        "kind": "DOMINANT_SKIP_ALARM",
                        "line_start": skip_ln,
                        "function": str(site["function"]),
                        "skip_kind": str(site["skip_kind"]),
                        "hits": skip_hits,
                        "loop_iters": loop_iters,
                        "ratio_pct": ratio_pct,
                        "condition": str(site["condition"]),
                        "message": (
                            f"Line {skip_ln} ({site['function']}) triggered {site['skip_kind']} "
                            f"{skip_hits}/{loop_iters} iters ({ratio_pct}%) via {site['condition']}"
                        ),
                    })

        # Layer 2: explicit byte-skip tracker via BaseAutomaton.record_skip() / record_skip_active()
        for (line_no, sc, reason), stats in sorted(self.skip_records.items()):
            dropped = int(stats["dropped_bytes"])
            total_b = self._effective_skip_total(stats)
            hits = int(stats["hits"])
            share_pct = round((dropped / total_b) * 100.0, 2) if total_b > 0 else 0.0
            label = f"{sc}:{reason}" if sc else reason
            if (total_b > 0 and share_pct >= self.dominant_skip_byte_pct) or (total_b == 0 and dropped > 0):
                alarms.append({
                    "layer": "byte_tracker",
                    "kind": "DOMINANT_SKIP_ALARM",
                    "line_start": line_no,
                    "hits": hits,
                    "dropped_bytes": dropped,
                    "total_bytes": total_b,
                    "ratio_pct": share_pct,
                    "reason": label,
                    "message": (
                        f"Line {line_no} skipped {dropped:,} bytes ({share_pct}%) "
                        f"across {hits} hits via {label}"
                        if total_b > 0
                        else f"Line {line_no} skipped {dropped:,} bytes across {hits} hits via {label}"
                    ),
                })

        alarms.sort(key=lambda x: (-float(x.get("ratio_pct", 0.0)), int(x.get("line_start", 0))))
        return alarms

    def stop_and_summarize(self) -> Dict[str, Any]:
        """Останавливает трассировку и возвращает полный структурированный отчёт."""
        self.stop()
        use_span_scope = self.mode == "last" and self.last_change_rec is not None
        if use_span_scope:
            cov_exec, cov_scope = self._resolve_target_exec_lines()
        else:
            cov_exec = list(self.ast_meta.get("all_executable_lines") or [])
            cov_scope = "full_file"
        executed_cov = [ln for ln in cov_exec if self.line_hits.get(ln, 0) > 0]
        cov_pct = round((len(executed_cov) / len(cov_exec)) * 100.0, 2) if cov_exec else 0.0
        hot_lines = (
            sorted(
                ((ln, cnt) for ln, cnt in self.line_hits.items() if cnt > 0),
                key=lambda kv: (-kv[1], kv[0]),
            )[:15]
            if self.mode == "all"
            else []
        )

        last_probe = self._build_last_change_report()
        skip_alarms = self._build_dominant_skip_alarms()

        skip_records_list: List[Dict[str, Any]] = []
        for (line_no, sc, reason), stats in sorted(self.skip_records.items()):
            dropped = int(stats["dropped_bytes"])
            total_b = self._effective_skip_total(stats)
            hits = int(stats["hits"])
            share_pct = round((dropped / total_b) * 100.0, 2) if total_b > 0 else 0.0
            label = f"{sc}:{reason}" if sc else reason
            alarm_hit = bool(
                (total_b > 0 and share_pct >= self.dominant_skip_byte_pct)
                or (total_b == 0 and dropped > 0)
            )
            skip_records_list.append({
                "line_start": line_no,
                "reason": label,
                "hits": hits,
                "dropped_bytes": dropped,
                "total_bytes": total_b,
                "ratio_pct": share_pct,
                "alarm_triggered": alarm_hit,
            })
        skip_records_list.sort(key=lambda x: (-float(x["ratio_pct"]), -int(x["dropped_bytes"]), str(x["reason"])))

        report: Dict[str, Any] = {
            "mode": self.mode,
            "backend": self.backend,
            "file": _norm_rel(self.target_file, self.ws_root),
            "last_change_probe": last_probe,
            "dominant_skip_alarms": skip_alarms,
            "dominant_skip_alarms_count": len(skip_alarms),
            "coverage_summary": {
                "scope": cov_scope,
                "executable_lines_count": len(cov_exec),
                "executed_lines_count": len(executed_cov),
                "coverage_pct": cov_pct,
                "hot_lines": [{"line_start": ln, "hits": cnt} for ln, cnt in hot_lines],
            },
        }
        if skip_records_list:
            report["skip_records"] = skip_records_list
            report["skip_records_count"] = len(skip_records_list)
        return report
