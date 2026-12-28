#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ROI TRACKER ("КПД третьего рода") — живой накопительный отчёт эффективности кода на задачу.

- Настраиваемый параметр задачи берётся из `workspace_config.json["roi_config"]`
  (имя метрики, json_pointer, direction: lower_is_better | higher_is_better, strategy_id, пороги).
- Изменение объёма и сложности Python-кода (Δ_py_lines, Δ_py_branches, churn_lines)
  считается АВТОМАТИЧЕСКИ по `llm_logs/ast_timelapse.jsonl` между шагами.
- Формула: ROI = Δ_metric / max(1, max(0, Δ_py_lines) + branch_weight * max(0, Δ_py_branches)).
- Особые режимы:
  * DECLARATIVE_EDIT / SIMPLIFICATION_GAIN — улучшение при нулевом/отрицательном приросте .py (не штрафуется).
  * THRASH_STEP / STAGNATION — Δ_metric <= 0 (идёт в серию падения ROI).
  * DIMINISHING_RETURNS_STOP — 2 (настраивается) шага подряд с ROI < 0.2 * ROI_max текущей стратегии.
- Ведёт один живой отчёт на задачу: `llm_logs/roi_<task_id>.json` + `llm_logs/roi_<task_id>.md`.
"""

from __future__ import annotations

import copy
import difflib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

TOOLS_DIR = str(Path(__file__).resolve().parent)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

from base_automaton import BaseAutomaton


_DEFAULT_ROI_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "task_id": "workspace_default",
    "strategy_id": "s1",
    "target_automaton": "",
    "metric": {
        "name": "issues_count",
        "json_pointer": "/data/issues_count",
        "direction": "lower_is_better",
        "unit": "items",
    },
    "tracked_py_files": [],
    "branch_weight": 5,
    "relative_drop_ratio": 0.2,
    "consecutive_stop_steps": 2,
    "report_dir": "llm_logs",
}


def load_roi_config(ws_root: str, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Читает секцию `roi_config` из `workspace_config.json` и применяет опциональные оверрайды."""
    cfg = copy.deepcopy(_DEFAULT_ROI_CONFIG)
    cfg_path = os.path.join(os.path.abspath(ws_root), "workspace_config.json")
    if os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
            raw = json.load(f)
        user_roi = raw.get("roi_config")
        if isinstance(user_roi, dict):
            for k, v in user_roi.items():
                if k == "metric" and isinstance(v, dict):
                    cfg["metric"].update(v)
                elif k != "description":
                    cfg[k] = copy.deepcopy(v)

    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if v is None or v == "":
                continue
            if k == "metric" and isinstance(v, dict):
                for mk, mv in v.items():
                    if mv is not None and mv != "":
                        cfg["metric"][mk] = mv
            else:
                cfg[k] = copy.deepcopy(v)
    return cfg


def _resolve_plain_pointer(doc: Any, pointer: str) -> Any:
    raw = str(pointer or "").strip()
    if not raw or raw == "/":
        return doc
    parts = [p.replace("~1", "/").replace("~0", "~") for p in raw.lstrip("/").split("/")]
    cur = doc
    for part in parts:
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(f"JSON pointer key not found: '{part}' in '{pointer}'")
            cur = cur[part]
        elif isinstance(cur, list):
            idx = int(part)
            cur = cur[idx]
        else:
            raise KeyError(f"Cannot traverse '{part}' on {type(cur).__name__} in '{pointer}'")
    return cur


def resolve_json_pointer(doc: Any, pointer: str) -> Any:
    """
    Резолвит RFC 6901 JSON Pointer (`/data/total_noteq_bytes`, `/data/results/0/val`)
    или агрегатный указатель по wildcard (`sum:/data/results/*/ora_noteq_bytes`,
    `avg:...`, `min:...`, `max:...`, `count:/data/results/*`).
    """
    raw = str(pointer or "").strip()
    agg_op = ""
    for prefix in ("sum:", "avg:", "min:", "max:", "count:"):
        if raw.lower().startswith(prefix):
            agg_op = prefix[:-1]
            raw = raw[len(prefix):].strip()
            break
    if not agg_op:
        return _resolve_plain_pointer(doc, raw)

    if "/*" not in raw:
        raise ValueError(f"Aggregate ROI pointer '{pointer}' must contain wildcard '/*'")
    base_ptr, rest_ptr = raw.split("/*", 1)
    container = _resolve_plain_pointer(doc, base_ptr or "/")
    if isinstance(container, list):
        items = container
    elif isinstance(container, dict):
        items = list(container.values())
    else:
        raise ValueError(f"Aggregate base '{base_ptr}' must be list or dict, got {type(container).__name__}")

    if agg_op == "count":
        return float(len(items))

    sub_ptr = rest_ptr.strip()
    nums: List[float] = []
    for item in items:
        val = _resolve_plain_pointer(item, sub_ptr) if sub_ptr else item
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"Non-numeric element at '{pointer}': {val!r}")
        nums.append(float(val))
    if not nums:
        return 0.0
    if agg_op == "sum":
        return round(sum(nums), 6)
    if agg_op == "avg":
        return round(sum(nums) / len(nums), 6)
    if agg_op == "min":
        return min(nums)
    return max(nums)


def _estimate_churn_lines(rec: Dict[str, Any], delta_lines: int) -> int:
    old_body = rec.get("old_body")
    new_body = rec.get("new_body")
    if isinstance(old_body, str) and isinstance(new_body, str):
        old_l = old_body.splitlines()
        new_l = new_body.splitlines()
        sm = difflib.SequenceMatcher(None, old_l, new_l)
        changed = 0
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag != "equal":
                changed += max(i2 - i1, j2 - j1)
        return changed
    return abs(delta_lines)


def _norm_tracked_set(tracked_py_files: Optional[List[str]]) -> set:
    if not tracked_py_files:
        return set()
    return {str(p).replace("\\", "/").lstrip("./").lower() for p in tracked_py_files if str(p).strip()}


def compute_ast_code_delta(
    ws_root: str,
    since_rev_id: str = "",
    tracked_py_files: Optional[List[str]] = None,
    baseline_only: bool = False,
) -> Dict[str, Any]:
    """
    Автоматически считает изменение строк, ветвлений и churn по `llm_logs/ast_timelapse.jsonl`
    строго после ревизии `since_rev_id`.
    """
    tl_path = os.path.join(os.path.abspath(ws_root), "llm_logs", "ast_timelapse.jsonl")
    records: List[Dict[str, Any]] = []
    parse_errors_count = 0
    if os.path.isfile(tl_path):
        with open(tl_path, "r", encoding="utf-8", errors="replace") as f:
            for raw_ln in f:
                ln = raw_ln.strip()
                if not ln:
                    continue
                try:
                    rec = json.loads(ln)
                except json.JSONDecodeError:
                    parse_errors_count += 1
                    continue
                if isinstance(rec, dict):
                    records.append(rec)

    last_rev_id = str(records[-1].get("rev_id", "")) if records else ""
    if baseline_only or not records:
        return {
            "revisions_count": 0,
            "last_ast_rev_id": last_rev_id,
            "touched_files": [],
            "delta_py_lines": 0,
            "delta_py_branches": 0,
            "delta_max_depth": 0,
            "churn_lines": 0,
            "parse_errors_count": parse_errors_count,
        }

    start_idx = 0
    if since_rev_id:
        for idx, rec in enumerate(records):
            if str(rec.get("rev_id", "")) == since_rev_id:
                start_idx = idx + 1

    window = records[start_idx:]
    tracked = _norm_tracked_set(tracked_py_files)
    delta_lines = 0
    delta_branches = 0
    delta_depth = 0
    churn_lines = 0
    touched: List[str] = []
    seen_files = set()
    counted = 0

    for rec in window:
        rec_file = str(rec.get("file", "")).replace("\\", "/").lstrip("./")
        rec_low = rec_file.lower()
        if tracked and rec_low not in tracked and os.path.basename(rec_low) not in tracked:
            continue
        before = rec.get("ast_metrics_before") or {}
        after = rec.get("ast_metrics_after") or {}
        if isinstance(before, dict) and isinstance(after, dict) and (before or after):
            d_l = int(after.get("lines", 0)) - int(before.get("lines", 0))
            d_b = int(after.get("branches", 0)) - int(before.get("branches", 0))
            d_d = int(after.get("max_depth", 0)) - int(before.get("max_depth", 0))
        else:
            old_span = max(0, int(rec.get("old_line_end", 0)) - int(rec.get("old_line_start", 0)) + 1)
            new_span = max(0, int(rec.get("new_line_end", 0)) - int(rec.get("new_line_start", 0)) + 1)
            d_l = new_span - old_span
            d_b = 0
            d_d = 0

        delta_lines += d_l
        delta_branches += d_b
        delta_depth += d_d
        churn_lines += _estimate_churn_lines(rec, d_l)
        counted += 1
        if rec_file and rec_low not in seen_files:
            seen_files.add(rec_low)
            touched.append(rec_file)

    return {
        "revisions_count": counted,
        "last_ast_rev_id": last_rev_id,
        "touched_files": touched,
        "delta_py_lines": delta_lines,
        "delta_py_branches": delta_branches,
        "delta_max_depth": delta_depth,
        "churn_lines": churn_lines,
        "parse_errors_count": parse_errors_count,
    }


def _render_roi_markdown(report_data: Dict[str, Any]) -> str:
    metric = report_data["metric"]
    task_id = report_data["task_id"]
    cur_strat = report_data["current_strategy_id"]
    cur_verdict = report_data["current_verdict"]
    stop_flag = report_data["diminishing_returns_stop"]
    bw = report_data["branch_weight"]
    drop_pct = round(float(report_data["relative_drop_ratio"]) * 100.0, 1)
    consec = report_data["consecutive_stop_steps"]
    steps = report_data.get("steps") or []
    has_secondary = any(isinstance(st.get("secondary_metrics"), dict) and st.get("secondary_metrics") for st in steps)

    lines: List[str] = [
        f"# Живой отчёт КПД кода (ROI): `{task_id}`",
        "",
        f"- **Целевая метрика:** `{metric['name']}` (`{metric['json_pointer']}`, `{metric['direction']}`, единица: `{metric.get('unit', '')}`)",
        f"- **Формула:** `ROI = Δ_metric / max(1, max(0, Δ_py_lines) + {bw} * max(0, Δ_py_branches))`",
        f"- **Правило остановки:** `{consec}` шага подряд с `ROI < {drop_pct}% * ROI_max` текущей стратегии → `DIMINISHING_RETURNS_STOP`",
        f"- **Текущая стратегия:** `{cur_strat}` | **Вердикт:** `{cur_verdict}` | **STOP:** `{stop_flag}`",
        "",
    ]

    if stop_flag:
        lines.extend([
            "> [!WARNING]",
            "> **DIMINISHING_RETURNS_STOP:** Точка перегиба достигнута. Запрещено усложнять `.py`; разрешены только декларативные правки `.json`, смена стратегии (`strategy_id`) или остановка.",
            "",
        ])

    sec_hdr = " Вторичные метрики |" if has_secondary else ""
    sec_sep = "---|" if has_secondary else ""
    lines.extend([
        "## Таблица итераций",
        "",
        f"| Шаг | Стратегия | Режим | Метрика | Δ метрики | Δ строк | Δ веток | Churn | ROI | ROI/ROI_max | Тренд | Вердикт |{sec_hdr} Примечание |",
        f"|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|{sec_sep}---|",
    ])

    for st in steps:
        ratio = st.get("roi_ratio")
        ratio_s = f"{ratio * 100:.1f}%" if isinstance(ratio, (int, float)) else "—"
        bar_len = int(round(max(0.0, min(1.0, float(ratio))) * 10)) if isinstance(ratio, (int, float)) else 0
        trend_bar = ("#" * bar_len + "." * (10 - bar_len)) if isinstance(ratio, (int, float)) else "—"
        roi_val = st.get("roi")
        roi_s = f"{roi_val:.2f}" if isinstance(roi_val, (int, float)) else "—"
        sec_cell = ""
        if has_secondary:
            sec_map = st.get("secondary_metrics") or {}
            sec_txt = ", ".join(f"{k}={v}" for k, v in sec_map.items()) if sec_map else "—"
            sec_cell = f" {sec_txt} |"
        lines.append(
            f"| {st['step_index']} | `{st['strategy_id']}` | `{st['step_mode']}` | "
            f"{st['metric_value']} | {st['delta_metric']:+.2f} | {st['delta_py_lines']:+d} | "
            f"{st['delta_py_branches']:+d} | {st['churn_lines']} | {roi_s} | {ratio_s} | "
            f"`{trend_bar}` | **{st['verdict']}** |{sec_cell} {st.get('note', '')} |"
        )

    lines.extend(["", "## Сводка по стратегиям", ""])
    lines.append("| Стратегия | Шагов | ROI_max (code) | Best Δ | Серия падения | Последний вердикт |")
    lines.append("|---|---:|---:|---:|---:|---|")
    for sid, sinfo in (report_data.get("strategies") or {}).items():
        rmax = float(sinfo.get("roi_max", 0.0))
        rmax_s = f"{rmax:.2f}" if rmax > 0.0 else "—"
        best_g = float(sinfo.get("best_gain", 0.0))
        best_g_s = f"{best_g:+.2f}" if best_g != 0.0 else "—"
        lines.append(
            f"| `{sid}` | {sinfo.get('steps_count', 0)} | {rmax_s} | {best_g_s} | "
            f"{sinfo.get('low_roi_streak', 0)} | **{sinfo.get('last_verdict', '')}** |"
        )
    lines.append("")
    return "\n".join(lines)


def _compute_step_roi_verdict(
    prev_step: Optional[Dict[str, Any]],
    cur_metric: float,
    direction: str,
    code_delta: Dict[str, Any],
    strat_state: Dict[str, Any],
    branch_weight: int,
    relative_drop_ratio: float,
    consecutive_stop_steps: int,
    metric_changed: bool = False,
) -> Dict[str, Any]:
    if prev_step is None or metric_changed:
        if metric_changed:
            strat_state["roi_max"] = 0.0
            strat_state["best_gain"] = 0.0
            strat_state["low_roi_streak"] = 0
        mode_name = "METRIC_EPOCH_BASELINE" if metric_changed else "BASELINE"
        return {
            "delta_metric": 0.0,
            "code_cost": 0,
            "roi": None,
            "roi_ratio": None,
            "residual_cleared_ratio": 0.0,
            "step_mode": mode_name,
            "verdict": "BASELINE",
            "diminishing_returns_stop": False,
        }

    prev_metric = float(prev_step["metric_value"])
    delta_metric = (prev_metric - cur_metric) if direction == "lower_is_better" else (cur_metric - prev_metric)
    residual_cleared = (
        round(delta_metric / prev_metric, 4)
        if (direction == "lower_is_better" and prev_metric > 0.0 and delta_metric > 0.0)
        else 0.0
    )
    d_lines = int(code_delta["delta_py_lines"])
    d_branches = int(code_delta["delta_py_branches"])
    churn = int(code_delta["churn_lines"])
    revs_cnt = int(code_delta.get("revisions_count", 0))
    code_cost = max(0, d_lines) + int(branch_weight) * max(0, d_branches)

    roi_max = float(strat_state.get("roi_max", 0.0))
    low_streak = int(strat_state.get("low_roi_streak", 0))

    if delta_metric == 0 and code_cost == 0 and churn == 0 and revs_cnt == 0:
        return {
            "delta_metric": 0.0,
            "code_cost": 0,
            "roi": None,
            "roi_ratio": None,
            "residual_cleared_ratio": 0.0,
            "step_mode": "NOOP_REPEAT",
            "verdict": "NOOP_REPEAT",
            "diminishing_returns_stop": False,
        }

    if delta_metric > float(strat_state.get("best_gain", 0.0)):
        strat_state["best_gain"] = round(delta_metric, 4)

    if delta_metric > 0 and code_cost == 0:
        step_mode = "SIMPLIFICATION_GAIN" if (d_lines < 0 or d_branches < 0) else "DECLARATIVE_EDIT"
        roi_val = round(delta_metric, 4)
        raw_ratio = round(roi_val / roi_max, 4) if roi_max > 0 else 1.0
        roi_ratio = round(max(raw_ratio, residual_cleared), 4)
        strat_state["low_roi_streak"] = 0
        return {
            "delta_metric": round(delta_metric, 4),
            "code_cost": 0,
            "roi": roi_val,
            "roi_ratio": roi_ratio,
            "residual_cleared_ratio": residual_cleared,
            "step_mode": step_mode,
            "verdict": "CONTINUE",
            "diminishing_returns_stop": False,
        }

    if delta_metric <= 0:
        step_mode = "THRASH_STEP" if (code_cost > 0 or churn > 0) else "STAGNATION"
        roi_val = round(delta_metric / max(1, code_cost), 4)
        low_streak += 1
        roi_ratio = 0.0
    else:
        step_mode = "CODE_STEP"
        roi_val = round(delta_metric / max(1, code_cost), 4)
        if roi_val > roi_max:
            roi_max = roi_val
            strat_state["roi_max"] = roi_max
        raw_ratio = round(roi_val / roi_max, 4) if roi_max > 0 else 1.0
        roi_ratio = round(max(raw_ratio, residual_cleared), 4)
        if roi_ratio < relative_drop_ratio:
            low_streak += 1
        else:
            low_streak = 0

    strat_state["low_roi_streak"] = low_streak
    stop_now = low_streak >= int(consecutive_stop_steps)
    if stop_now:
        verdict = "DIMINISHING_RETURNS_STOP"
    elif low_streak > 0 and low_streak == int(consecutive_stop_steps) - 1:
        verdict = "DIMINISHING_RETURNS_WARNING"
    else:
        verdict = "CONTINUE"

    return {
        "delta_metric": round(delta_metric, 4),
        "code_cost": code_cost,
        "roi": roi_val,
        "roi_ratio": roi_ratio,
        "residual_cleared_ratio": residual_cleared,
        "step_mode": step_mode,
        "verdict": verdict,
        "diminishing_returns_stop": stop_now,
    }

def _extract_secondary_metrics(run_doc: Dict[str, Any], roi_cfg: Dict[str, Any]) -> Dict[str, float]:
    secondary_vals: Dict[str, float] = {}
    for sec_spec in roi_cfg.get("secondary_metrics") or []:
        if not isinstance(sec_spec, dict) or not sec_spec.get("name") or not sec_spec.get("json_pointer"):
            continue
        s_raw = resolve_json_pointer(run_doc, str(sec_spec["json_pointer"]))
        if not isinstance(s_raw, bool) and isinstance(s_raw, (int, float)):
            secondary_vals[str(sec_spec["name"])] = round(float(s_raw), 4)
    return secondary_vals


def _load_existing_roi_state(
    json_report_path: str,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Any]]:
    if not os.path.isfile(json_report_path):
        return [], {}, {}
    with open(json_report_path, "r", encoding="utf-8", errors="replace") as f:
        prev_doc = json.load(f)
    prev_data = prev_doc.get("data") if isinstance(prev_doc, dict) else {}
    if not isinstance(prev_data, dict):
        return [], {}, {}
    existing_steps = list(prev_data.get("steps") or [])
    strategies = copy.deepcopy(prev_data.get("strategies") or {})
    prev_report_metric = dict(prev_data.get("metric") or {})
    return existing_steps, strategies, prev_report_metric


def _detect_metric_epoch_change(
    prev_step: Optional[Dict[str, Any]],
    prev_report_metric: Dict[str, Any],
    cur_pointer: str,
    cur_dir: str,
) -> bool:
    if prev_step is None:
        return False
    prev_pointer = str(prev_step.get("metric_pointer") or prev_report_metric.get("json_pointer") or "").strip()
    prev_dir = str(prev_step.get("metric_direction") or prev_report_metric.get("direction") or "").strip()
    if prev_pointer and prev_pointer != cur_pointer:
        return True
    if prev_dir and prev_dir != cur_dir:
        return True
    return False


def record_roi_iteration(
    ws_root: str,
    run_json_path: str,
    roi_cfg: Dict[str, Any],
    note: str = "",
) -> Dict[str, Any]:
    """
    Добавляет итерацию в живой отчёт `roi_<task_id>.json` + `roi_<task_id>.md`.
    Автоматически читает значение целевой метрики (и опциональных `secondary_metrics`) из `run_json_path`
    и дельту кода из `ast_timelapse.jsonl`. При смене `metric.json_pointer` автоматически открывает новую эпоху.
    """
    ws_abs = os.path.abspath(ws_root)
    with open(run_json_path, "r", encoding="utf-8", errors="replace") as f:
        run_doc = json.load(f)

    metric_cfg = dict(roi_cfg.get("metric") or _DEFAULT_ROI_CONFIG["metric"])
    cur_pointer = str(metric_cfg["json_pointer"]).strip()
    cur_dir = str(metric_cfg.get("direction", "lower_is_better")).strip()
    cur_name = str(metric_cfg.get("name", "metric")).strip()
    raw_val = resolve_json_pointer(run_doc, cur_pointer)
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
        raise ValueError(
            f"ROI metric at '{cur_pointer}' must be numeric, got {type(raw_val).__name__}: {raw_val!r}"
        )
    cur_metric = float(raw_val)
    secondary_vals = _extract_secondary_metrics(run_doc, roi_cfg)

    task_id = str(roi_cfg.get("task_id") or "workspace_default").strip()
    strategy_id = str(roi_cfg.get("strategy_id") or "s1").strip()
    branch_weight = int(roi_cfg.get("branch_weight", 5))
    rel_drop = float(roi_cfg.get("relative_drop_ratio", 0.2))
    consec_steps = int(roi_cfg.get("consecutive_stop_steps", 2))
    report_dir = os.path.join(ws_abs, str(roi_cfg.get("report_dir") or "llm_logs"))
    os.makedirs(report_dir, exist_ok=True)

    json_report_path = os.path.join(report_dir, f"roi_{task_id}.json")
    md_report_path = os.path.join(report_dir, f"roi_{task_id}.md")

    existing_steps, strategies, prev_report_metric = _load_existing_roi_state(json_report_path)
    prev_step = existing_steps[-1] if existing_steps else None
    metric_changed = _detect_metric_epoch_change(prev_step, prev_report_metric, cur_pointer, cur_dir)

    since_rev = str(prev_step.get("last_ast_rev_id", "")) if prev_step else ""
    code_delta = compute_ast_code_delta(
        ws_root=ws_abs,
        since_rev_id=since_rev,
        tracked_py_files=list(roi_cfg.get("tracked_py_files") or []),
        baseline_only=(prev_step is None),
    )

    strat_state = strategies.setdefault(
        strategy_id,
        {"steps_count": 0, "roi_max": 0.0, "best_gain": 0.0, "low_roi_streak": 0, "last_verdict": "BASELINE"},
    )
    eval_res = _compute_step_roi_verdict(
        prev_step=prev_step,
        cur_metric=cur_metric,
        direction=cur_dir,
        code_delta=code_delta,
        strat_state=strat_state,
        branch_weight=branch_weight,
        relative_drop_ratio=rel_drop,
        consecutive_stop_steps=consec_steps,
        metric_changed=metric_changed,
    )

    try:
        rel_run = os.path.relpath(os.path.abspath(run_json_path), ws_abs).replace("\\", "/")
    except ValueError:
        rel_run = str(run_json_path).replace("\\", "/")

    if eval_res["step_mode"] == "NOOP_REPEAT" and prev_step is not None:
        noop_step: Dict[str, Any] = {
            "step_index": int(prev_step.get("step_index", len(existing_steps) - 1)),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "strategy_id": strategy_id,
            "file": rel_run,
            "metric_name": cur_name,
            "metric_pointer": cur_pointer,
            "metric_direction": cur_dir,
            "metric_value": cur_metric,
            "delta_metric": 0.0,
            "step_mode": "NOOP_REPEAT",
            "verdict": "NOOP_REPEAT",
            "diminishing_returns_stop": False,
        }
        return {
            "step": noop_step,
            "skipped_noop": True,
            "json_report_path": json_report_path,
            "md_report_path": md_report_path,
            "diminishing_returns_stop": False,
            "summary_line": (
                f"ROI skipped (NOOP_REPEAT: 0 AST-правок, Δ={cur_name}=0 -> "
                f"{cur_metric}, серия падения без изменений: {int(strat_state.get('low_roi_streak', 0))})"
            ),
        }

    step_note = str(note or "").strip() or f"auto:{str(eval_res['step_mode']).lower()}"
    touched = list(code_delta["touched_files"])

    step_rec: Dict[str, Any] = {
        "step_index": len(existing_steps),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "strategy_id": strategy_id,
        "file": rel_run,
        "metric_name": cur_name,
        "metric_pointer": cur_pointer,
        "metric_direction": cur_dir,
        "metric_value": cur_metric,
        "delta_metric": eval_res["delta_metric"],
        "residual_cleared_ratio": eval_res.get("residual_cleared_ratio", 0.0),
        "delta_py_lines": code_delta["delta_py_lines"],
        "delta_py_branches": code_delta["delta_py_branches"],
        "delta_max_depth": code_delta["delta_max_depth"],
        "churn_lines": code_delta["churn_lines"],
        "code_cost": eval_res["code_cost"],
        "ast_revisions_count": code_delta["revisions_count"],
        "last_ast_rev_id": code_delta["last_ast_rev_id"],
        "step_mode": eval_res["step_mode"],
        "roi": eval_res["roi"],
        "roi_ratio": eval_res["roi_ratio"],
        "strategy_roi_max": round(float(strat_state.get("roi_max", 0.0)), 4),
        "low_roi_streak": int(strat_state.get("low_roi_streak", 0)),
        "verdict": eval_res["verdict"],
        "diminishing_returns_stop": eval_res["diminishing_returns_stop"],
        "note": step_note,
    }
    if touched:
        step_rec["touched_files"] = touched
    if secondary_vals:
        step_rec["secondary_metrics"] = secondary_vals

    existing_steps.append(step_rec)
    strat_state["steps_count"] = int(strat_state.get("steps_count", 0)) + 1
    strat_state["last_verdict"] = eval_res["verdict"]

    report_data: Dict[str, Any] = {
        "task_id": task_id,
        "metric": metric_cfg,
        "current_strategy_id": strategy_id,
        "current_verdict": eval_res["verdict"],
        "diminishing_returns_stop": eval_res["diminishing_returns_stop"],
        "branch_weight": branch_weight,
        "relative_drop_ratio": rel_drop,
        "consecutive_stop_steps": consec_steps,
        "strategies": strategies,
        "steps": existing_steps,
        "steps_count": len(existing_steps),
    }

    full_doc: Dict[str, Any] = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "automaton_metadata": {
            "name": "roi_tracker",
            "version": "1.2.0",
            "description": f"Живой накопительный отчёт КПД кода (ROI) по задаче '{task_id}'",
            "run_id": f"{len(existing_steps) - 1:02d}",
            "start_time": step_rec["ts"],
            "duration_seconds": 0.0,
            "python_executable": sys.executable,
            "argv": sys.argv,
            "out_dir": report_dir,
            "artifacts": {
                "json": json_report_path,
                "md": md_report_path,
            },
            "self_critique": {
                "status": "BLOCKED (DIMINISHING_RETURNS_STOP)" if eval_res["diminishing_returns_stop"] else "OK",
                "total_issues": 1 if eval_res["diminishing_returns_stop"] else 0,
                "issues": ["DIMINISHING_RETURNS_STOP"] if eval_res["diminishing_returns_stop"] else [],
            },
        },
        "data": report_data,
    }

    with open(json_report_path, "w", encoding="utf-8") as f:
        json.dump(full_doc, f, indent=2, ensure_ascii=False)
    with open(md_report_path, "w", encoding="utf-8") as f:
        f.write(_render_roi_markdown(report_data))

    return {
        "step": step_rec,
        "json_report_path": json_report_path,
        "md_report_path": md_report_path,
        "diminishing_returns_stop": eval_res["diminishing_returns_stop"],
        "summary_line": (
            f"ROI Step #{step_rec['step_index']} ({strategy_id}, {step_rec['step_mode']}): "
            f"{cur_name}={cur_metric} (Δ={step_rec['delta_metric']:+.2f}) | "
            f"Δpy={step_rec['delta_py_lines']:+d}L/{step_rec['delta_py_branches']:+d}br (churn={step_rec['churn_lines']}) | "
            f"ROI={step_rec['roi']} (ratio={step_rec['roi_ratio']}) -> {step_rec['verdict']}"
        ),
    }


class RoiTrackerAutomaton(BaseAutomaton):
    NAME = "roi_tracker"
    DESCRIPTION = "Накопительный трекер КПД кода (ROI = Δметрики / Δсложности AST) с сигналом DIMINISHING_RETURNS_STOP"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument("-w", "--workspace", default=".", help="Корень воркспейса (по умолчанию текущая папка)")
        self.parser.add_argument("--run-json", required=True, help="Путь к SSOT JSON прогона, из которого берётся метрика")
        self.parser.add_argument("--task-id", default=None, help="Переопределить task_id из workspace_config.json[roi_config]")
        self.parser.add_argument("--strategy-id", default=None, help="Переопределить strategy_id (смена стратегии сбрасывает ROI_max)")
        self.parser.add_argument("--metric-pointer", default=None, help="Переопределить JSON Pointer целевой метрики")
        self.parser.add_argument("--metric-name", default=None, help="Переопределить имя метрики")
        self.parser.add_argument("--direction", default=None, choices=["lower_is_better", "higher_is_better"], help="Направление улучшения метрики")
        self.parser.add_argument("--unit", default=None, help="Единица измерения метрики")
        self.parser.add_argument("--note", default="", help="Краткое пояснение шага для таблицы отчёта")

    def validate_inputs(self) -> None:
        self.ws_root = self.fail_fast_dir(self.args.workspace, "Корень воркспейса")
        self.run_json = self.fail_fast_file(self.args.run_json, "JSON-артефакт прогона")

    def process(self) -> Dict[str, Any]:
        overrides = {
            "task_id": self.args.task_id,
            "strategy_id": self.args.strategy_id,
            "metric": {
                "json_pointer": self.args.metric_pointer,
                "name": self.args.metric_name,
                "direction": self.args.direction,
                "unit": self.args.unit,
            },
        }
        cfg = load_roi_config(self.ws_root, overrides=overrides)
        res = record_roi_iteration(
            ws_root=self.ws_root,
            run_json_path=self.run_json,
            roi_cfg=cfg,
            note=self.args.note,
        )
        self.logger.to_both(f"[*] {res['summary_line']}")
        self.logger.to_both(f"[*] Живой отчёт обновлён: {res['md_report_path']}")
        return {
            "task_id": cfg["task_id"],
            "strategy_id": cfg["strategy_id"],
            "json_report_path": res["json_report_path"],
            "md_report_path": res["md_report_path"],
            "diminishing_returns_stop": res["diminishing_returns_stop"],
            "step": res["step"],
        }


if __name__ == "__main__":
    RoiTrackerAutomaton().run()
