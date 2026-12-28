import collections
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton
from spec_table_kit import strip_slot_markers

CDDL_FILE_SUFFIXES: Tuple[str, ...] = (
    "-remote-cddl",
    "-local-cddl",
    "-all",
)

CDDL_ASSIGN_OPS: Tuple[str, ...] = ("//=", "/=", "=")


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _pct(num: int, den: int) -> float:
    return round((100.0 * num / den), 2) if den > 0 else 0.0


def _strip_cddl_comment(line: str) -> str:
    """Удаляет CDDL-комментарий (; до конца строки) вне строковых литералов без regex."""
    in_str = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == ";":
                return line[:idx]
    return line


def _is_cddl_ident(token: str) -> bool:
    """Проверяет валидность имени CDDL-правила (RFC 8610) без regex."""
    if not token:
        return False
    first = token[0]
    if not (first.isalpha() or first in "_$@"):
        return False
    for ch in token[1:]:
        if not (ch.isalnum() or ch in "-_.$@"):
            return False
    return True


def _split_cddl_header(clean_line: str) -> Tuple[str, str, str]:
    """Если строка начинает правило CDDL (Name = ... / /= / //=), возвращает (name, op, rhs)."""
    stripped = clean_line.strip()
    if not stripped:
        return "", "", ""
    for op in CDDL_ASSIGN_OPS:
        pos = stripped.find(op)
        if pos <= 0:
            continue
        lhs = stripped[:pos].strip()
        rhs = stripped[pos + len(op) :].strip()
        # Отсекаем совпадение '=' внутри '//=' или '/=' или '=>'
        if op == "=" and (stripped[pos - 1] in ("/", "=") or (pos + 1 < len(stripped) and stripped[pos + 1] in (">", "="))):
            continue
        # Возможный generic-параметр: RuleName<T>
        base_name = lhs.split("<", 1)[0].strip() if "<" in lhs else lhs
        if _is_cddl_ident(base_name):
            return base_name, op, rhs
    return "", "", ""


def _update_bracket_depth(line: str, depth: int) -> int:
    """Обновляет глубину вложенности скобок () {} [] вне строковых литералов."""
    in_str = False
    escaped = False
    for ch in line:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in "({[":
                depth += 1
            elif ch in ")}]":
                depth = max(0, depth - 1)
    return depth


def _norm_cddl_body(lines: List[str]) -> str:
    """Нормализует тело CDDL-правила (схлопывает пробелы и пустые строки)."""
    return " ".join(" ".join(lines).split())


def _parse_cddl_rules(text: str) -> Dict[str, Dict[str, Any]]:
    """Парсит CDDL-текст в словарь {rule_name_lower: {name, ops, clauses_count, body_norm}}."""
    rules: Dict[str, Dict[str, Any]] = {}
    cur_key = ""
    cur_lines: List[str] = []
    depth = 0

    def _flush() -> None:
        nonlocal cur_key, cur_lines
        if not cur_key:
            return
        body = _norm_cddl_body(cur_lines)
        if body:
            rules[cur_key]["clauses"].append(body)
        cur_key = ""
        cur_lines = []

    for raw_line in text.splitlines():
        clean = _strip_cddl_comment(raw_line)
        if not clean.strip():
            continue
        if depth == 0:
            rname, rop, rhs = _split_cddl_header(clean)
            if rname:
                _flush()
                rkey = rname.lower()
                if rkey not in rules:
                    rules[rkey] = {
                        "name": rname,
                        "ops": set(),
                        "clauses": [],
                    }
                rules[rkey]["ops"].add(rop)
                cur_key = rkey
                cur_lines = [f"{rname} {rop} {rhs}".strip()]
                depth = _update_bracket_depth(clean, depth)
                continue
        if cur_key:
            cur_lines.append(clean.strip())
        depth = _update_bracket_depth(clean, depth)

    _flush()
    for entry in rules.values():
        uniq_clauses = sorted(set(entry["clauses"]))
        entry["ops"] = sorted(entry["ops"])
        entry["clauses"] = uniq_clauses
        entry["clauses_count"] = len(uniq_clauses)
        entry["body_norm"] = " | ".join(uniq_clauses)
    return rules


def _base_shortname_from_cddl(cddl_shortname: str) -> Tuple[str, str]:
    """Разделяет cddl_specs.shortname на (base_shortname, variant)."""
    for suf in CDDL_FILE_SUFFIXES:
        if cddl_shortname.endswith(suf):
            return cddl_shortname[: -len(suf)], suf.lstrip("-")
    return cddl_shortname, "single"


def _load_curated_cddl(
    curated_db: str,
    spec_filter: Optional[Set[str]],
) -> Dict[str, Any]:
    """Загружает все 22 строки cddl_specs и маппинг на локальные 41 спеки из webref_curated.db."""
    conn = _open_ro_sqlite(curated_db)
    try:
        sn_to_spec_id: Dict[str, str] = {}
        mapped_specs_count = 0
        for r in conn.execute("SELECT shortname, spec_id FROM specs"):
            sn = str(r["shortname"] or "")
            sid = str(r["spec_id"] or "")
            if not sid:
                continue
            if spec_filter and (sid not in spec_filter and sn not in spec_filter):
                continue
            sn_to_spec_id[sn] = sid
            mapped_specs_count += 1

        oracle_total_files = 0
        cddl_files_summary: List[Dict[str, Any]] = []
        local_oracle_by_spec: Dict[str, Dict[str, Any]] = {}

        for r in conn.execute("SELECT cddl_file, shortname, body_cddl FROM cddl_specs ORDER BY cddl_file"):
            oracle_total_files += 1
            cfile = str(r["cddl_file"] or "")
            csn = str(r["shortname"] or "")
            body = str(r["body_cddl"] or "")
            base_sn, variant = _base_shortname_from_cddl(csn)
            local_sid = sn_to_spec_id.get(base_sn, "")
            parsed = _parse_cddl_rules(body)
            cddl_files_summary.append({
                "cddl_file": cfile,
                "cddl_shortname": csn,
                "base_shortname": base_sn,
                "variant": variant,
                "local_spec_id": local_sid or "-",
                "bytes_count": len(body.encode("utf-8")),
                "rules_count": len(parsed),
            })
            if local_sid:
                bucket = local_oracle_by_spec.setdefault(
                    local_sid,
                    {
                        "spec_id": local_sid,
                        "shortname": base_sn,
                        "variants": {},
                    },
                )
                bucket["variants"][variant] = {
                    "cddl_file": cfile,
                    "rules": parsed,
                }

        return {
            "mapped_specs_count": mapped_specs_count,
            "oracle_total_files": oracle_total_files,
            "cddl_files_summary": cddl_files_summary,
            "local_oracle_by_spec": local_oracle_by_spec,
        }
    finally:
        conn.close()


def _extract_local_cddl_rules(spec_db_path: str) -> Dict[str, Any]:
    """Извлекает CDDL-правила из spec_core.db (units WHERE entity_type='grammar')."""
    conn = _open_ro_sqlite(spec_db_path)
    try:
        unit_rows = conn.execute(
            "SELECT unit_id, raw_class FROM units WHERE entity_type = 'grammar' ORDER BY slot_ord_start"
        ).fetchall()
        grammar_uids = [str(r["unit_id"]) for r in unit_rows]
        cddl_class_units_count = sum(
            1 for r in unit_rows if "cddl" in str(r["raw_class"] or "").lower()
        )
        blocks: List[str] = []
        if grammar_uids:
            uid_set = set(grammar_uids)
            by_uid: Dict[str, List[str]] = collections.defaultdict(list)
            for s in conn.execute(
                "SELECT unit_id, orig FROM slots WHERE unit_id != '' ORDER BY slot_ord"
            ):
                uid = str(s["unit_id"] or "")
                if uid in uid_set:
                    clean_lines = [
                        strip_slot_markers(ln) for ln in str(s["orig"] or "").splitlines()
                    ]
                    by_uid[uid].append("\n".join(clean_lines))
            for uid in grammar_uids:
                chunk = "\n".join(by_uid.get(uid, []))
                if chunk.strip():
                    blocks.append(chunk)
        combined = "\n\n".join(blocks)
        rules = _parse_cddl_rules(combined)
        return {
            "grammar_units_count": len(grammar_uids),
            "cddl_class_units_count": cddl_class_units_count,
            "rules": rules,
        }
    finally:
        conn.close()


class AuditCddlVsCuratedAutomaton(BaseAutomaton):
    NAME = "audit_cddl_vs_curated"
    DESCRIPTION = (
        "Аудит извлечения CDDL-грамматик строго из db_v2/store/ (entity_type='grammar') "
        "против webref_curated.db:cddl_specs."
    )
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--curated-db",
            default=os.path.join(_ROOT_DIR, "webref", "webref_curated.db"),
            help="Путь к webref/webref_curated.db",
        )
        self.parser.add_argument(
            "--store-dir",
            default=os.path.join(_ROOT_DIR, "db_v2", "store"),
            help="Путь к db_v2/store",
        )
        self.parser.add_argument(
            "--specs",
            default="",
            help="Опциональный фильтр спек через запятую (spec_id или shortname)",
        )

    def validate_inputs(self) -> None:
        self.curated_db = self.fail_fast_file(self.args.curated_db, "webref_curated.db")
        self.store_dir = self.fail_fast_dir(self.args.store_dir, "db_v2/store")
        self.specs_dir = self.fail_fast_dir(
            os.path.join(self.store_dir, "specs"),
            "db_v2/store/specs",
        )

    def _render_report_md(self, payload: Dict[str, Any]) -> None:
        md = self.create_markdown_report("CDDL Specs Audit vs webref_curated.db")
        md.h2("1. Сводные метрики")
        md.kv({
            "Локальных спек (mapped)": payload["mapped_specs_count"],
            "Файлов cddl_specs в оракуле (всего)": payload["oracle_total_files"],
            "Локальных спек с CDDL в оракуле": payload["local_cddl_specs_count"],
            "Oracle CDDL правил (уникальных)": payload["oracle_rules_count"],
            "Local CDDL правил (уникальных)": payload["local_rules_count"],
            "Matched / FN / FP": (
                f"{payload['matched_rules_count']} / {payload['fn_issues_count']} / {payload['fp_issues_count']}"
            ),
            "Recall / Precision": f"{payload['recall_pct']}% / {payload['precision_pct']}%",
            "Exact Body Match": f"{payload['body_exact_match_count']}/{payload['matched_rules_count']} ({payload['body_exact_match_pct']}%)",
        })

        md.h2("2. Сверка по локальным CDDL-спекам")
        md.table(
            payload["specs_summary"],
            [
                ("spec_id", "Spec ID", "left", None),
                ("grammar_units_count", "Grammar Units", "right", None),
                ("oracle_rules_count", "Oracle Rules", "right", None),
                ("local_rules_count", "Local Rules", "right", None),
                ("matched_rules_count", "Matched", "right", None),
                ("fn_count", "FN", "right", None),
                ("fp_count", "FP", "right", None),
                ("recall_pct", "Recall %", "right", None),
                ("precision_pct", "Prec %", "right", None),
                ("body_exact_match_pct", "Body Exact %", "right", None),
            ],
        )

        md.h2("3. Все 22 файла cddl_specs в оракуле")
        md.table(
            payload["cddl_files_summary"],
            [
                ("cddl_file", "CDDL File", "left", None),
                ("base_shortname", "Base Spec", "left", None),
                ("variant", "Variant", "left", None),
                ("local_spec_id", "Local Spec", "left", None),
                ("bytes_count", "Bytes", "right", None),
                ("rules_count", "Rules", "right", None),
            ],
        )
        md.save()

    def process(self) -> Dict[str, Any]:
        spec_filter: Optional[Set[str]] = None
        if self.args.specs.strip():
            spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()}

        self.logger.to_both(f"[*] Загрузка oracle cddl_specs из {self.curated_db}")
        oracle_data = _load_curated_cddl(self.curated_db, spec_filter)
        local_oracle_by_spec = oracle_data["local_oracle_by_spec"]

        specs_summary: List[Dict[str, Any]] = []
        fn_issues: List[Dict[str, Any]] = []
        fp_issues: List[Dict[str, Any]] = []
        body_mismatch_issues: List[Dict[str, Any]] = []

        oracle_rules_count = 0
        local_rules_count = 0
        matched_rules_count = 0
        body_exact_match_count = 0

        for sid, sp_data in sorted(local_oracle_by_spec.items()):
            spec_db_path = os.path.join(self.specs_dir, f"{sid}.db")
            if not os.path.isfile(spec_db_path):
                continue

            variants = sp_data["variants"]
            # Канонический полный набор правил — вариант 'all' (если есть), иначе объединение всех вариантов
            if "all" in variants:
                oracle_rules = variants["all"]["rules"]
            else:
                oracle_rules = {}
                for v in variants.values():
                    oracle_rules.update(v["rules"])

            local_ext = _extract_local_cddl_rules(spec_db_path)
            local_rules = local_ext["rules"]

            sp_o = len(oracle_rules)
            sp_l = len(local_rules)
            sp_m = 0
            sp_fn = 0
            sp_fp = 0
            sp_body_ok = 0

            for rkey, o_rule in sorted(oracle_rules.items()):
                l_rule = local_rules.get(rkey)
                if l_rule is not None:
                    sp_m += 1
                    if o_rule["body_norm"] == l_rule["body_norm"]:
                        sp_body_ok += 1
                    else:
                        body_mismatch_issues.append({
                            "spec_id": sid,
                            "rule_name": o_rule["name"],
                            "oracle_clauses": o_rule["clauses_count"],
                            "local_clauses": l_rule["clauses_count"],
                            "oracle_preview": o_rule["body_norm"][:160],
                            "local_preview": l_rule["body_norm"][:160],
                        })
                else:
                    sp_fn += 1
                    fn_issues.append({
                        "spec_id": sid,
                        "rule_name": o_rule["name"],
                        "oracle_ops": ",".join(o_rule["ops"]),
                        "oracle_clauses": o_rule["clauses_count"],
                    })

            for rkey, l_rule in sorted(local_rules.items()):
                if rkey not in oracle_rules:
                    sp_fp += 1
                    fp_issues.append({
                        "spec_id": sid,
                        "rule_name": l_rule["name"],
                        "local_ops": ",".join(l_rule["ops"]),
                        "local_clauses": l_rule["clauses_count"],
                    })

            oracle_rules_count += sp_o
            local_rules_count += sp_l
            matched_rules_count += sp_m
            body_exact_match_count += sp_body_ok

            specs_summary.append({
                "spec_id": sid,
                "shortname": sp_data["shortname"],
                "grammar_units_count": local_ext["grammar_units_count"],
                "cddl_class_units_count": local_ext["cddl_class_units_count"],
                "oracle_rules_count": sp_o,
                "local_rules_count": sp_l,
                "matched_rules_count": sp_m,
                "fn_count": sp_fn,
                "fp_count": sp_fp,
                "recall_pct": _pct(sp_m, sp_o),
                "precision_pct": _pct(sp_m, sp_l),
                "body_exact_match_pct": _pct(sp_body_ok, sp_m),
            })

        payload: Dict[str, Any] = {
            "mapped_specs_count": oracle_data["mapped_specs_count"],
            "oracle_total_files": oracle_data["oracle_total_files"],
            "local_cddl_specs_count": len(specs_summary),
            "oracle_rules_count": oracle_rules_count,
            "local_rules_count": local_rules_count,
            "matched_rules_count": matched_rules_count,
            "recall_pct": _pct(matched_rules_count, oracle_rules_count),
            "precision_pct": _pct(matched_rules_count, local_rules_count),
            "body_exact_match_count": body_exact_match_count,
            "body_exact_match_pct": _pct(body_exact_match_count, matched_rules_count),
            "specs_summary": specs_summary,
            "cddl_files_summary": oracle_data["cddl_files_summary"],
            "cddl_files_summary_count": len(oracle_data["cddl_files_summary"]),
            "fn_issues_count": len(fn_issues),
            "fn_issues": fn_issues,
            "fp_issues_count": len(fp_issues),
            "fp_issues": fp_issues,
            "body_mismatch_issues_count": len(body_mismatch_issues),
            "body_mismatch_issues": body_mismatch_issues,
        }

        self._render_report_md(payload)
        self.logger.to_both(
            f"[+] CDDL Audit: local_specs={len(specs_summary)} | "
            f"oracle_rules={oracle_rules_count} | matched={matched_rules_count} | "
            f"recall={payload['recall_pct']}% | precision={payload['precision_pct']}% | "
            f"body_exact={payload['body_exact_match_pct']}% | FN={len(fn_issues)} | FP={len(fp_issues)}"
        )
        return payload


if __name__ == "__main__":
    AuditCddlVsCuratedAutomaton().run()
