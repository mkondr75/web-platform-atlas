#!/usr/bin/env python3
"""
Экстрактор самодокументируемых заголовков (`metadata`) и структур сущностей из крупных JSON-файлов.
Наследуется от BaseAutomaton (tools/base_automaton.py).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from base_automaton import BaseAutomaton


def _summarize_value_shape(val: Any) -> Dict[str, Any]:
    """Полное описание формы значения, списков объектов и словарей однотипных записей."""
    if isinstance(val, dict):
        keys = sorted(val.keys())
        info: Dict[str, Any] = {"type": "dict", "len": len(val), "keys": keys}
        dict_vals = [v for v in val.values() if isinstance(v, dict)]
        if len(val) > 0 and len(dict_vals) == len(val):
            rec_keys: set = set()
            for dv in dict_vals:
                rec_keys.update(dv.keys())
            info["record_value_keys"] = sorted(rec_keys)
            if len(keys) > 25:
                info["keys"] = keys[:25] + [f"... (+{len(keys) - 25} dynamic IDs)"]
        return info
    if isinstance(val, list):
        item_types = sorted({type(x).__name__ for x in val})
        info = {"type": "list", "len": len(val), "item_types": item_types}
        if val and isinstance(val[0], dict):
            type_field = next(
                (c for c in ("type", "kind", "entity_type", "category", "role") if any(isinstance(x, dict) and c in x for x in val)),
                None,
            )
            if type_field:
                counts: Dict[str, int] = {}
                keys_by_type: Dict[str, set] = {}
                for item in val:
                    if isinstance(item, dict):
                        tval = str(item.get(type_field, "<none>"))
                        counts[tval] = counts.get(tval, 0) + 1
                        keys_by_type.setdefault(tval, set()).update(item.keys())
                info["discriminator_field"] = type_field
                info["entity_types"] = {
                    k: {"count": counts[k], "keys": sorted(keys_by_type[k])}
                    for k in sorted(counts)
                }
            else:
                all_keys: set = set()
                for item in val:
                    if isinstance(item, dict):
                        all_keys.update(item.keys())
                info["item_keys"] = sorted(all_keys)
        return info
    return {"type": type(val).__name__}


DIAGNOSTIC_EMPTY_TOKENS = (
    "error", "err", "anomal", "leak", "orphan", "abort",
    "warn", "issue", "candidate", "fix", "extra_close", "unseen", "truncat",
    "new_path", "new_val", "absent", "non_done", "compaction", "drop",
    "special_edit", "json_revision", "runs_before", "runs_during", "ast_patch",
    "mirror", "lost", "gained", "missing",
)

FORBIDDEN_KEY_ALIASES = {
    "file_name": "file",
    "name_file": "file",
    "filename": "file",
    "filepath": "file",
    "src_file": "source_file",
    "file_source": "source_file",
    "start_line": "line_start",
    "begin_line": "line_start",
    "end_line": "line_end",
    "finish_line": "line_end",
}


def _is_empty_val(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def _is_diagnostic_key(key_path: str) -> bool:
    k_low = key_path.lower()
    return any(tok in k_low for tok in DIAGNOSTIC_EMPTY_TOKENS)


def _track_obj_keys(
    prefix: str,
    obj: Dict[str, Any],
    key_types: Dict[str, set],
    key_totals: Dict[str, int],
    key_non_empty: Dict[str, int],
    depth: int = 0,
    max_depth: int = 4,
) -> None:
    for k, v in obj.items():
        k_str = str(k)
        if k_str.startswith("py:") or k_str.startswith("c:@") or k_str.startswith("$.") or "/" in k_str or "\\" in k_str:
            continue
        path = f"{prefix}.{k_str}"
        key_totals[path] = key_totals.get(path, 0) + 1
        if not _is_empty_val(v):
            key_non_empty[path] = key_non_empty.get(path, 0) + 1
        if v is not None:
            key_types.setdefault(path, set()).add(type(v).__name__)
        if depth < max_depth:
            if isinstance(v, dict) and v and len(v) <= 35:
                _track_obj_keys(path, v, key_types, key_totals, key_non_empty, depth + 1, max_depth)
            elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v[:20]):
                for sub_it in v[:50]:
                    if isinstance(sub_it, dict):
                        _track_obj_keys(f"{path}[]", sub_it, key_types, key_totals, key_non_empty, depth + 1, max_depth)


def _track_payload_list(
    kind: str,
    items: Any,
    payload_all: Dict[str, set],
    payload_req: Dict[str, set],
    key_types: Dict[str, set],
    key_totals: Dict[str, int],
    key_non_empty: Dict[str, int],
) -> int:
    if not isinstance(items, list):
        return 0
    count = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        count += 1
        kset = set(it.keys())
        payload_all.setdefault(kind, set()).update(kset)
        if kind not in payload_req:
            payload_req[kind] = set(kset)
        else:
            payload_req[kind] &= kset
        _track_obj_keys(kind, it, key_types, key_totals, key_non_empty)
    return count


def _collect_tree_stats(tree: List[Any], rec_key: str = "children") -> Dict[str, Any]:
    stack = [x for x in tree if isinstance(x, dict)]
    stats: Dict[str, Any] = {
        "top_len": len(tree),
        "total_nodes": 0,
        "total_sections": 0,
        "total_entities": 0,
        "nodes_with_text": 0,
        "nodes_with_links": 0,
        "nodes_with_dfns": 0,
        "total_links": 0,
        "total_dfns": 0,
        "total_wpt_tests": 0,
        "node_types": {},
        "key_types": {},
        "key_totals": {},
        "key_non_empty": {},
        "payload_all_keys": {},
        "payload_req_keys": {},
    }
    while stack:
        node = stack.pop()
        stats["total_nodes"] += 1
        ntype = str(node.get("type", "<none>"))
        stats["node_types"][ntype] = stats["node_types"].get(ntype, 0) + 1
        if ntype == "section":
            stats["total_sections"] += 1
        else:
            stats["total_entities"] += 1

        _track_obj_keys("node", node, stats["key_types"], stats["key_totals"], stats["key_non_empty"])
        props = node.get("props")
        if isinstance(props, dict):
            _track_obj_keys("props", props, stats["key_types"], stats["key_totals"], stats["key_non_empty"])
            if props.get("text") or props.get("raw_text") or props.get("title"):
                stats["nodes_with_text"] += 1
            n_links = _track_payload_list(
                "link", props.get("links"), stats["payload_all_keys"], stats["payload_req_keys"],
                stats["key_types"], stats["key_totals"], stats["key_non_empty"]
            )
            if n_links > 0:
                stats["nodes_with_links"] += 1
                stats["total_links"] += n_links
            n_dfns = _track_payload_list(
                "dfn", props.get("dfns"), stats["payload_all_keys"], stats["payload_req_keys"],
                stats["key_types"], stats["key_totals"], stats["key_non_empty"]
            )
            if n_dfns > 0:
                stats["nodes_with_dfns"] += 1
                stats["total_dfns"] += n_dfns
            wpt_list = props.get("wpt_tests") if "wpt_tests" in props else props.get("wpt_links")
            stats["total_wpt_tests"] += _track_payload_list(
                "wpt_test", wpt_list, stats["payload_all_keys"], stats["payload_req_keys"],
                stats["key_types"], stats["key_totals"], stats["key_non_empty"]
            )

        children = node.get(rec_key)
        if isinstance(children, list):
            for ch in children:
                if isinstance(ch, dict):
                    stack.append(ch)
    return stats


def _build_suggested_visitor_contract(data: Dict[str, Any], tree_stats: Dict[str, Any] | None) -> Dict[str, Any]:
    if "tree" in data and tree_stats:
        payload_schemas = {}
        for kind, all_k in sorted(tree_stats["payload_all_keys"].items()):
            req_k = tree_stats["payload_req_keys"].get(kind, set())
            payload_schemas[kind] = {
                "required_fields": sorted(req_k),
                "optional_fields": sorted(all_k - req_k),
            }
        return {
            "version": "2.1-auto",
            "root_container": "tree",
            "recursion_key": "children",
            "node_type_key": "type",
            "node_id_key": "id",
            "node_props_key": "props",
            "observed_node_types": tree_stats["node_types"],
            "payload_schemas": payload_schemas,
        }
    non_meta = [k for k in data.keys() if k != "metadata"]
    root_cont = non_meta[0] if non_meta else "data"
    val = data.get(root_cont)
    return {
        "version": "1.0-auto",
        "root_container": root_cont,
        "container_type": type(val).__name__,
        "entries_count": len(val) if isinstance(val, (dict, list)) else 0,
    }


def _critique_document(data: Dict[str, Any], tree_stats: Dict[str, Any] | None) -> Dict[str, Any]:
    schema_issues: List[str] = []
    visitor_issues: List[str] = []
    key_value_issues: List[str] = []
    suggested_visitor: Dict[str, Any] | None = None

    is_automaton = isinstance(data.get("automaton_metadata"), dict) and "data" in data
    is_config_or_schema_doc = any(
        k in data for k in ("workspace_version", "schema_registry_version", "hooks", "mcpServers")
    )
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else (
        data.get("automaton_metadata") if is_automaton else None
    )
    body = data["data"] if (is_automaton and isinstance(data.get("data"), dict)) else data

    if not isinstance(meta, dict):
        if not is_config_or_schema_doc:
            schema_issues.append("MISSING_METADATA: Нет секции 'metadata' или 'automaton_metadata'.")
        meta = {}
    elif not is_automaton:
        for req_m in ("format_version", "generated_at"):
            if req_m not in meta:
                schema_issues.append(f"MISSING_METADATA_FIELD: В 'metadata' отсутствует '{req_m}'.")
        for mk, mv in meta.items():
            if _is_empty_val(mv) and not _is_diagnostic_key(mk):
                key_value_issues.append(f"EMPTY_METADATA_KEY: metadata.{mk} пуст ({mv!r}).")
    else:
        for req_a in ("name", "version", "run_id", "start_time", "duration_seconds"):
            if req_a not in meta:
                schema_issues.append(f"MISSING_AUTOMATON_META: В 'automaton_metadata' отсутствует '{req_a}'.")

    for scope_name, scope_dict in (("metadata", meta), ("data", body if isinstance(body, dict) else {})):
        for k, v in scope_dict.items():
            if k.lower() in FORBIDDEN_KEY_ALIASES:
                key_value_issues.append(
                    f"FORBIDDEN_KEY_ALIAS: '{scope_name}.{k}' — используй канон '{FORBIDDEN_KEY_ALIASES[k.lower()]}'."
                )
            if not isinstance(v, int) or isinstance(v, bool):
                continue
            if k.startswith("total_") and k.endswith("_count"):
                key_value_issues.append(f"HYBRID_COUNTER_NAME: '{scope_name}.{k}' смешивает префикс 'total_' и суффикс '_count'.")
            target_col = None
            if k.startswith("total_"):
                cand = k[len("total_"):]
                target_col = cand if cand in body else (cand if cand in data else None)
            elif k.endswith("_count"):
                cand = k[:-len("_count")]
                for plural in (cand, cand + "s", cand + "es"):
                    if plural in body or plural in data:
                        target_col = plural
                        break
            if target_col and isinstance(body.get(target_col, data.get(target_col)), (list, dict)):
                col_obj = body.get(target_col, data.get(target_col))
                actual_len = len(col_obj)
                if v != actual_len:
                    schema_issues.append(
                        f"COUNTER_MISMATCH: Счётчик '{scope_name}.{k}'={v}, но фактический len('{target_col}')={actual_len}."
                    )

    if isinstance(tree_stats, dict):
        actual_total = tree_stats["total_nodes"]
        for tk in ("total_nodes", "nodes_count"):
            if tk in meta and isinstance(meta[tk], int) and meta[tk] != actual_total:
                schema_issues.append(
                    f"TREE_COUNTER_MISMATCH: metadata.{tk}={meta[tk]}, но фактическое число узлов в 'tree'={actual_total}."
                )
            if isinstance(body, dict) and tk in body and isinstance(body[tk], int) and body[tk] != actual_total:
                schema_issues.append(
                    f"TREE_COUNTER_MISMATCH: data.{tk}={body[tk]}, но фактическое число узлов в 'tree'={actual_total}."
                )

        vc = meta.get("visitor_contract") or (body.get("visitor_contract") if isinstance(body, dict) else None)
        suggested_visitor = _build_suggested_visitor_contract(data, tree_stats)
        if not isinstance(vc, dict):
            visitor_issues.append("MISSING_VISITOR_CONTRACT: Документ содержит дерево 'tree', но нет 'visitor_contract'.")
        else:
            decl_types = set(vc.get("node_types") or vc.get("observed_node_types") or [])
            actual_types = set(tree_stats["node_types"].keys())
            if decl_types:
                missing_types = sorted(actual_types - decl_types)
                extra_types = sorted(decl_types - actual_types)
                if missing_types:
                    visitor_issues.append(
                        f"UNDECLARED_NODE_TYPES: В 'tree' встречены типы узлов вне visitor_contract: {missing_types}."
                    )
                if extra_types:
                    visitor_issues.append(
                        f"DEAD_VISITOR_NODE_TYPES: В visitor_contract заявлены типы, которых нет в 'tree': {extra_types}."
                    )

        for full_k, total_cnt in sorted(tree_stats["key_totals"].items()):
            short_k = full_k.rsplit(".", 1)[-1].replace("[]", "")
            if short_k.lower() in FORBIDDEN_KEY_ALIASES:
                key_value_issues.append(
                    f"FORBIDDEN_KEY_ALIAS: '{full_k}' — используй канон '{FORBIDDEN_KEY_ALIASES[short_k.lower()]}'."
                )
            non_empty_cnt = tree_stats["key_non_empty"].get(full_k, 0)
            if total_cnt > 0 and non_empty_cnt == 0 and not _is_diagnostic_key(full_k):
                key_value_issues.append(
                    f"EMPTY_TREE_NODE_KEY: Ключ узла '{full_k}' всегда пуст (0/{total_cnt} непустых)."
                )

    if isinstance(body, dict):
        for bk, bv in body.items():
            if bk == "tree":
                continue
            records_list: Optional[List[Dict[str, Any]]] = None
            prefix_label = f"{bk}[]"
            if isinstance(bv, list) and bv and all(isinstance(x, dict) for x in bv[:50]):
                records_list = [x for x in bv if isinstance(x, dict)]
                prefix_label = f"{bk}[]"
            elif isinstance(bv, dict) and bv:
                sample_vals = list(bv.values())[:50]
                if all(isinstance(x, dict) for x in sample_vals):
                    records_list = [x for x in bv.values() if isinstance(x, dict)]
                    prefix_label = f"{bk}{{}}"

            if records_list:
                p_all: Dict[str, set] = {}
                p_req: Dict[str, set] = {}
                k_types: Dict[str, set] = {}
                k_totals: Dict[str, int] = {}
                k_non_empty: Dict[str, int] = {}
                _track_payload_list(prefix_label, records_list, p_all, p_req, k_types, k_totals, k_non_empty)
                for full_k, present_cnt in sorted(k_totals.items()):
                    lk = full_k.rsplit(".", 1)[-1].replace("[]", "")
                    if lk.lower() in FORBIDDEN_KEY_ALIASES:
                        key_value_issues.append(
                            f"FORBIDDEN_KEY_ALIAS: '{full_k}' — используй канон '{FORBIDDEN_KEY_ALIASES[lk.lower()]}'."
                        )
                    if present_cnt > 0 and k_non_empty.get(full_k, 0) == 0 and not _is_diagnostic_key(full_k):
                        key_value_issues.append(
                            f"EMPTY_DATA_KEY: '{full_k}' всегда пуст (0/{present_cnt})."
                        )

    return {
        "total_issues": len(schema_issues) + len(visitor_issues) + len(key_value_issues),
        "schema_issues": schema_issues,
        "visitor_issues": visitor_issues,
        "key_value_issues": key_value_issues,
        "suggested_visitor_contract": suggested_visitor,
    }


def _norm_key_tokens(key: str) -> tuple:
    k_low = key.lower().strip()
    parts = [p for p in k_low.split("_") if p]
    if not parts:
        return ()
    is_counter = (
        k_low.startswith(("total_", "num_", "cnt_", "nodes_with_", "aligned_"))
        or k_low.endswith(("_count", "_cnt", "_total"))
    )
    if is_counter:
        c_noise = {"total", "num", "cnt", "count"}
        core = [p for p in parts if p not in c_noise]
        return ("COUNTER", *sorted(core if core else parts))

    normalized_parts = ["path_or_name" if p in ("name", "path", "file", "source") else p for p in parts]
    if len(parts) > 1 and parts[-1] in ("source", "file", "path"):
        core_f = parts[:-1]
        return ("FIELD", *sorted(core_f))
    return ("FIELD", *sorted(normalized_parts))


def _collect_shape_keys(shape: Dict[str, Any], out: set) -> None:
    if not isinstance(shape, dict):
        return
    if "record_value_keys" in shape:
        for rk in shape.get("record_value_keys") or []:
            out.add(str(rk))
    else:
        for k in shape.get("keys") or []:
            if not str(k).startswith("... ("):
                out.add(str(k))
    for ik in shape.get("item_keys") or []:
        out.add(str(ik))
    for et_info in (shape.get("entity_types") or {}).values():
        if isinstance(et_info, dict):
            for ek in et_info.get("keys") or []:
                out.add(str(ek))
    for fk, fv in (shape.get("fields") or {}).items():
        out.add(str(fk))
        if isinstance(fv, dict):
            _collect_shape_keys(fv, out)


def _detect_cross_file_key_zoo(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    clusters: Dict[tuple, Dict[str, List[str]]] = {}
    for r in results:
        fname = r["file"]
        all_keys: set = set()
        meta = r.get("metadata")
        if isinstance(meta, dict):
            all_keys.update(meta.keys())
        top = r.get("top_level") or {}
        for tk, tv in top.items():
            if tk not in ("metadata", "automaton_metadata", "$schema"):
                all_keys.add(tk)
            if isinstance(tv, dict):
                _collect_shape_keys(tv, all_keys)
        for k in all_keys:
            if k.startswith("#") or k.startswith("http") or "/" in k or ":" in k or k.startswith("... ("):
                continue
            sig = _norm_key_tokens(k)
            if sig:
                clusters.setdefault(sig, {}).setdefault(k, []).append(fname)
    zoo: List[Dict[str, Any]] = []
    for sig, variants in sorted(clusters.items()):
        if len(variants) > 1:
            zoo.append({
                "token_core": f"{sig[0]}:{'_'.join(sig[1:])}",
                "variants": {k: sorted(set(files)) for k, files in sorted(variants.items())},
            })
    return zoo




def _extract_file_header_schema(path: Path, base_dir: Path | None = None) -> Dict[str, Any]:
    size_bytes = path.stat().st_size
    rel_name = path.relative_to(base_dir).as_posix() if base_dir and path.is_relative_to(base_dir) else path.name
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    if not isinstance(data, dict):
        return {
            "file": rel_name,
            "size_bytes": size_bytes,
            "root_type": type(data).__name__,
            "metadata": None,
            "top_level": _summarize_value_shape(data),
            "critique": {"total_issues": 1, "schema_issues": ["ROOT_NOT_DICT"], "visitor_issues": [], "key_value_issues": []},
        }

    top_level: Dict[str, Any] = {}
    for k, v in data.items():
        if k in ("metadata", "automaton_metadata"):
            top_level[k] = {"type": "dict", "keys": list(v.keys()) if isinstance(v, dict) else type(v).__name__}
        elif k == "data" and isinstance(v, dict):
            top_level[k] = {
                "type": "dict",
                "keys": list(v.keys()),
                "fields": {dk: _summarize_value_shape(dv) for dk, dv in v.items()},
            }
        else:
            top_level[k] = _summarize_value_shape(v)

    tree_obj = data.get("tree") if isinstance(data.get("tree"), list) else (
        data["data"].get("tree") if isinstance(data.get("data"), dict) and isinstance(data["data"].get("tree"), list) else None
    )
    tree_stats = _collect_tree_stats(tree_obj) if isinstance(tree_obj, list) else None
    critique = _critique_document(data, tree_stats)
    header_meta = data.get("metadata") if "metadata" in data else data.get("automaton_metadata")

    return {
        "file": rel_name,
        "size_bytes": size_bytes,
        "root_type": "dict",
        "top_level_keys": list(data.keys()),
        "metadata": header_meta,
        "top_level": top_level,
        "tree_stats_summary": {
            k: v for k, v in (tree_stats or {}).items()
            if k not in ("key_types", "key_totals", "key_non_empty", "payload_all_keys", "payload_req_keys")
        } if tree_stats else None,
        "critique": critique,
    }


def _render_markdown(results: List[Dict[str, Any]], key_zoo: List[Dict[str, Any]]) -> str:
    lines: List[str] = ["# Ревизия схем, `visitor_contract` и зоопарка ключей JSON\n"]
    lines.append("| Файл | Размер | Визитор | Предъяв (Схема / Визитор / Ключи) | Ключи верхнего уровня |")
    lines.append("| :--- | ---: | :---: | :---: | :--- |")
    for r in results:
        mb = f"{r['size_bytes'] / (1024 * 1024):.2f} MB"
        top_keys = ", ".join(r.get("top_level_keys") or [])
        meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
        has_vc = "YES" if isinstance(meta.get("visitor_contract"), dict) else "NO"
        crit = r.get("critique") or {}
        s_cnt = len(crit.get("schema_issues") or [])
        v_cnt = len(crit.get("visitor_issues") or [])
        k_cnt = len(crit.get("key_value_issues") or [])
        tot = crit.get("total_issues", 0)
        lines.append(f"| `{r['file']}` | {mb} | `{has_vc}` | **{tot}** (`{s_cnt}` / `{v_cnt}` / `{k_cnt}`) | `{top_keys}` |")

    lines.append("\n---\n\n## 1. Межфайловый зоопарк ключей `metadata` (Cross-File Key Zoo)\n")
    if key_zoo:
        lines.append("| Смысловое ядро | Разнобой имён ключей по файлам |")
        lines.append("| :--- | :--- |")
        for z in key_zoo:
            variants_str = " vs ".join(f"`{k}` ({', '.join(flist)})" for k, flist in z["variants"].items())
            lines.append(f"| `{z['token_core']}` | {variants_str} |")
    else:
        lines.append("- Разнобоя однокоренных ключей между файлами не обнаружено.")

    for r in results:
        crit = r.get("critique") or {}
        lines.append(f"\n---\n\n## `{r['file']}` ({r['size_bytes']:,} байт) — Предъяв: `{crit.get('total_issues', 0)}`\n")
        lines.append("### Предъявы и самокритика (`critique`)")
        if crit.get("total_issues", 0) == 0:
            lines.append("- Замечаний по схеме, визитору и ключам не обнаружено.")
        else:
            for msg in crit.get("schema_issues") or []:
                lines.append(f"- **[SCHEMA]** `{msg}`")
            for msg in crit.get("visitor_issues") or []:
                lines.append(f"- **[VISITOR]** `{msg}`")
            for msg in crit.get("key_value_issues") or []:
                lines.append(f"- **[KEYS/VALUES]** `{msg}`")

        if crit.get("suggested_visitor_contract"):
            lines.append("\n### Авто-предложенный `visitor_contract` (по фактическим данным)")
            lines.append("```json")
            lines.append(json.dumps(crit["suggested_visitor_contract"], ensure_ascii=False, indent=2))
            lines.append("```")

        lines.append("\n### `metadata`")
        lines.append("```json")
        lines.append(json.dumps(r.get("metadata"), ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("\n### Структура верхнего уровня и сущности (полная)")
        lines.append("```json")
        lines.append(json.dumps(r.get("top_level"), ensure_ascii=False, indent=2))
        lines.append("```")

    return "\n".join(lines) + "\n"


class ExtractHeaderSchemasAutomaton(BaseAutomaton):
    NAME = "extract_header_schemas"
    DESCRIPTION = "Экстрактор секций metadata и форматов сущностей из крупных JSON без дампа контента"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "-i",
            "--input-dir",
            default="incoming",
            help="Папка с JSON-файлами (по умолчанию incoming)",
        )
        self.parser.add_argument(
            "-r",
            "--recursive",
            action="store_true",
            help="Рекурсивно искать *.json в подпапках (пропуская служебные build/build_ast/llm_logs/.agents)",
        )
        self.parser.add_argument(
            "--all-runs",
            action="store_true",
            help="Включать все исторические прогоны *_XX.json (по умолчанию берётся только последний _XX каждого семейства)",
        )
        self.parser.add_argument(
            "--files",
            nargs="*",
            default=None,
            help="Конкретные имена файлов внутри --input-dir (если не указаны — все *.json)",
        )

    def validate_inputs(self) -> None:
        raw_inp = Path(self.args.input_dir.strip())
        skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", "build", "build_ast", "build_json", "llm_logs", "dist", ".agents"}
        if raw_inp.is_file():
            checked_f = Path(self.fail_fast_file(str(raw_inp), f"JSON {raw_inp.name}")).resolve()
            self.input_dir = checked_f.parent
            self.target_files = [checked_f]
            self.md_path = Path(self.register_custom_artifact("md", ".md"))
            return

        self.input_dir = Path(self.fail_fast_dir(self.args.input_dir, "Папка с JSON")).resolve()
        if self.args.files:
            raw_files = [
                Path(self.fail_fast_file(str(self.input_dir / name), f"JSON {name}"))
                for name in self.args.files
            ]
        elif self.args.recursive:
            raw_files = []
            for p in sorted(self.input_dir.rglob("*.json")):
                rel_parts = p.relative_to(self.input_dir).parts[:-1]
                if any(part in skip_dirs for part in rel_parts):
                    continue
                if p.is_file() and p.stat().st_size > 0:
                    raw_files.append(p)
        else:
            raw_files = sorted(
                p for p in self.input_dir.iterdir()
                if p.is_file() and p.suffix.lower() == ".json" and p.stat().st_size > 0
            )

        if not raw_files:
            self.fail_fast_file(str(self.input_dir / "*.json"), "JSON-файлы во входной папке")

        if self.args.all_runs or self.args.files:
            self.target_files = raw_files
        else:
            latest_by_family: Dict[tuple, tuple] = {}
            non_rotated: List[Path] = []
            for p in raw_files:
                stem = p.stem
                parts = stem.rsplit("_", 1)
                if len(parts) == 2 and parts[1].isdigit():
                    fam_key = (p.parent, parts[0])
                    run_num = int(parts[1])
                    if fam_key not in latest_by_family or run_num >= latest_by_family[fam_key][0]:
                        latest_by_family[fam_key] = (run_num, p)
                else:
                    non_rotated.append(p)
            self.target_files = sorted(non_rotated + [v[1] for v in latest_by_family.values()])

        self.md_path = Path(self.register_custom_artifact("md", ".md"))

    def process(self) -> Dict[str, Any]:
        results: List[Dict[str, Any]] = []
        total_critique = 0
        for path in self.target_files:
            info = _extract_file_header_schema(path, base_dir=self.input_dir)
            results.append(info)
            crit = info.get("critique") or {}
            c_cnt = crit.get("total_issues", 0)
            total_critique += c_cnt
            self.logger.to_both(
                f"[*] {info['file']} ({path.stat().st_size:,} байт) -> предъяв: {c_cnt} "
                f"(schema={len(crit.get('schema_issues') or [])}, "
                f"visitor={len(crit.get('visitor_issues') or [])}, "
                f"keys={len(crit.get('key_value_issues') or [])})"
            )
            for msg in (crit.get("schema_issues") or []) + (crit.get("visitor_issues") or []) + (crit.get("key_value_issues") or []):
                self.logger.to_file(f"    [CRITIQUE] {info['file']}: {msg}")

        key_zoo = _detect_cross_file_key_zoo(results)
        self.logger.to_both(f"[*] Межфайловых конфликтов нейминга (Key Zoo): {len(key_zoo)} | Всего предъяв: {total_critique}")
        for z in key_zoo:
            self.logger.to_file(f"    [KEY-ZOO] {z['token_core']}: {z['variants']}")

        self.md_path.write_text(_render_markdown(results, key_zoo), encoding="utf-8")
        self.logger.to_both(f"[*] Отчёт сохранён: {self.md_path}")

        return {
            "files_count": len(results),
            "total_critique_issues": total_critique,
            "cross_file_key_zoo": key_zoo,
            "files": results,
        }


if __name__ == "__main__":
    ExtractHeaderSchemasAutomaton().run()
