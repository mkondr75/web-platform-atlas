#!/usr/bin/env python3
"""
Детерминированный аудит слоя spec_refs (библиографических ссылок normative / informative)
в локальном корпусе db_v2/store/ против оракула webref/webref_curated.db (0 regex).

Извлекает библиографию строго из db_v2/store/specs/<spec_id>.db
(chapters + slots + slot_anchors + tokens_json) и сверяет по всем 41 локальным спекам
с webref_curated.db:spec_refs (ref_name, ref_kind, ref_url).
"""

import collections
import json
import os
import sqlite3
import sys
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton  # noqa: E402

_INDEX_TAILS = ("/index.html", "/overview.html", "/index.htm")
_BIBLIO_ANCHOR_PREFIXES = ("biblio-", "bib-", "refs", "ref-")
_REF_CHAPTER_HINTS = (
    "references",
    "normative-references",
    "informative-references",
    "sec-normative-references",
    "refs",
)


def _rel_posix(path: str) -> str:
    return os.path.relpath(path, _ROOT_DIR).replace("\\", "/")


def _open_ro_sqlite(db_path: str) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(os.path.abspath(db_path).replace("\\", "/")) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _norm_url(raw_url: str) -> str:
    """Нормализует URL для сравнения (http->https, lowercase host, без хвостового /)."""
    s = (raw_url or "").strip()
    if not s:
        return ""
    parts = urllib.parse.urlsplit(s)
    scheme = (parts.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    netloc = (parts.netloc or "").lower()
    path = parts.path or ""
    low_path = path.lower()
    for tail in _INDEX_TAILS:
        if low_path.endswith(tail):
            path = path[: len(path) - len(tail)]
            break
    path = path.rstrip("/")
    frag = f"#{parts.fragment}" if parts.fragment else ""
    query = f"?{parts.query}" if parts.query else ""
    return f"{scheme}://{netloc}{path}{query}{frag}" if netloc else s


def _strip_slot_markers(text: str) -> str:
    """Снимает слотовые маркеры «L1:текст» / «C1:текст» / «X1» в чистый текст (0 regex)."""
    if "«" not in text:
        return " ".join(text.split())
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "«":
            colon_pos = text.find(":", i + 1)
            close_pos = text.find("»", i + 1)
            if close_pos == -1:
                out.append(ch)
                i += 1
            elif colon_pos != -1 and colon_pos < close_pos:
                i = colon_pos + 1
            else:
                i = close_pos + 1
        elif ch == "»":
            i += 1
        else:
            out.append(ch)
            i += 1
    return " ".join("".join(out).split())


def _frag_from_url(url: str) -> str:
    s = (url or "").strip()
    if "#" in s:
        return s.split("#", 1)[1].strip()
    return ""


def _classify_section_kind(title: str, frag: str, current_kind: str) -> str:
    """Определяет kind раздела библиографии (normative | informative) по заголовку/якорю."""
    t_low = (title or "").lower()
    f_low = (frag or "").lower()
    if "informative" in f_low or "non-normative" in f_low or "informative" in t_low or "non-normative" in t_low:
        return "informative"
    if "normative" in f_low or "normative" in t_low:
        return "normative"
    return current_kind


def _is_references_chapter(chapter: str, semantic_id: str, anchor_url: str, title: str) -> bool:
    """Проверяет, относится ли глава к разделу References (0 regex)."""
    frag = _frag_from_url(anchor_url).lower()
    sem = (semantic_id or "").lower()
    ch = (chapter or "").lower()
    t_low = (title or "").strip().lower()
    for hint in _REF_CHAPTER_HINTS:
        if frag == hint or sem == hint or ch.endswith("_" + hint):
            return True
    if t_low in ("references", "normative references", "informative references"):
        return True
    if t_low.endswith(" references") and ("normative" in t_low or "informative" in t_low):
        return True
    return False


def _extract_first_http_url(tokens_json: str) -> str:
    """Достаёт первый внешний HTTP(S) URL из tokens_json слота def_desc."""
    if not tokens_json or tokens_json == "[]":
        return ""
    tokens = json.loads(tokens_json)
    if not isinstance(tokens, list):
        return ""
    for tok in tokens:
        if not isinstance(tok, dict):
            continue
        jk = str(tok.get("jargon_key") or "")
        if jk.startswith("href:http://") or jk.startswith("href:https://"):
            return jk[5:].strip()
    return ""


def _extract_ref_name_from_dt(plain_dt: str, dt_frags: List[str]) -> str:
    """Извлекает имя библиографической ссылки из текста <dt> (вида [NAME]) и якорей."""
    s = plain_dt.strip()
    if s.startswith("[") and "]" in s:
        inner = s[1 : s.index("]")].strip()
        if inner:
            return inner
    for frag in dt_frags:
        f_low = frag.lower()
        for pref in _BIBLIO_ANCHOR_PREFIXES:
            if f_low.startswith(pref) and len(frag) > len(pref):
                return s if s else frag[len(pref) :]
    return ""


def _load_curated_refs(
    curated_db: str,
    spec_filter: Optional[Set[str]],
) -> Dict[str, Any]:
    """Загружает локальные спеки и oracle spec_refs из webref_curated.db."""
    conn = _open_ro_sqlite(curated_db)
    try:
        mapped_specs: List[Dict[str, Any]] = []
        sn_to_spec_id: Dict[str, str] = {}
        for r in conn.execute("SELECT shortname, spec_id, has_refs FROM specs"):
            sn = str(r["shortname"] or "")
            sid = str(r["spec_id"] or "")
            if not sid:
                continue
            if spec_filter and (sid not in spec_filter and sn not in spec_filter):
                continue
            mapped_specs.append({
                "shortname": sn,
                "spec_id": sid,
                "has_refs": int(r["has_refs"] or 0),
            })
            sn_to_spec_id[sn] = sid
        mapped_specs.sort(key=lambda x: x["spec_id"])
        local_sns = set(sn_to_spec_id.keys())

        oracle_total_all = 0
        oracle_refs_by_sn: Dict[str, Dict[str, Dict[str, str]]] = {sn: {} for sn in local_sns}
        oracle_dup_names = 0
        for r in conn.execute("SELECT shortname, ref_name, ref_kind, ref_url FROM spec_refs"):
            oracle_total_all += 1
            sn = str(r["shortname"] or "")
            if sn not in local_sns:
                continue
            rname = str(r["ref_name"] or "").strip()
            rkind = str(r["ref_kind"] or "").strip().lower()
            rurl = str(r["ref_url"] or "").strip()
            canon = rname.lower()
            if canon in oracle_refs_by_sn[sn]:
                oracle_dup_names += 1
                # Если одна ссылка указана и normative, и informative — приоритет normative
                if oracle_refs_by_sn[sn][canon]["ref_kind"] != "normative" and rkind == "normative":
                    oracle_refs_by_sn[sn][canon] = {
                        "ref_name": rname,
                        "ref_kind": rkind,
                        "ref_url": rurl,
                    }
                continue
            oracle_refs_by_sn[sn][canon] = {
                "ref_name": rname,
                "ref_kind": rkind,
                "ref_url": rurl,
            }

        return {
            "mapped_specs": mapped_specs,
            "sn_to_spec_id": sn_to_spec_id,
            "oracle_total_all": oracle_total_all,
            "oracle_dup_names": oracle_dup_names,
            "oracle_refs_by_sn": oracle_refs_by_sn,
        }
    finally:
        conn.close()


def _extract_local_spec_refs(spec_db: str) -> Dict[str, Any]:
    """Извлекает библиографические ссылки (normative/informative) из одной spec_core БД."""
    conn = _open_ro_sqlite(spec_db)
    try:
        chapters = list(
            conn.execute(
                "SELECT chapter, chapter_ord, semantic_id, anchor_url, title, level "
                "FROM chapters ORDER BY chapter_ord"
            )
        )
        ref_chapters: List[Dict[str, Any]] = []
        in_refs_tree = False
        refs_root_level = 99
        for ch in chapters:
            ch_id = str(ch["chapter"] or "")
            sem = str(ch["semantic_id"] or "")
            aurl = str(ch["anchor_url"] or "")
            title = str(ch["title"] or "")
            lvl = int(ch["level"] or 0)
            is_ref = _is_references_chapter(ch_id, sem, aurl, title)
            if is_ref:
                in_refs_tree = True
                refs_root_level = min(refs_root_level, lvl if lvl > 0 else 2)
                ref_chapters.append(dict(ch))
            elif in_refs_tree and lvl > refs_root_level:
                ref_chapters.append(dict(ch))
            elif in_refs_tree and lvl <= refs_root_level and lvl > 0:
                in_refs_tree = False
                refs_root_level = 99

        if not ref_chapters:
            return {
                "ref_chapters": [],
                "refs_map": {},
                "dt_slots_seen": 0,
                "roles_in_ref_chapters": {},
            }

        ch_names = [c["chapter"] for c in ref_chapters]
        ch_meta = {c["chapter"]: c for c in ref_chapters}
        placeholders = ",".join("?" for _ in ch_names)

        # Загружаем якоря слотов в главах библиографии
        slot_frags: Dict[str, List[str]] = collections.defaultdict(list)
        for r in conn.execute(
            f"SELECT sa.slot_id, a.anchor_url "
            f"FROM slot_anchors sa "
            f"JOIN anchors a ON a.anchor_id = sa.anchor_id "
            f"JOIN slots s ON s.slot_id = sa.slot_id "
            f"WHERE s.chapter IN ({placeholders})",
            ch_names,
        ):
            frag = _frag_from_url(str(r["anchor_url"] or ""))
            if frag:
                slot_frags[str(r["slot_id"])].append(frag)

        # Загружаем слоты в порядке chapter_ord -> slot_ord
        ch_ord_map = {c["chapter"]: int(c["chapter_ord"]) for c in ref_chapters}
        raw_slots = list(
            conn.execute(
                f"SELECT slot_id, slot_ord, chapter, role, unit_kind, orig, tokens_json "
                f"FROM slots WHERE chapter IN ({placeholders})",
                ch_names,
            )
        )
        raw_slots.sort(key=lambda r: (ch_ord_map.get(str(r["chapter"]), 0), int(r["slot_ord"])))

        refs_map: Dict[str, Dict[str, str]] = {}
        roles_counter: collections.Counter = collections.Counter()
        current_kind = "normative"
        last_chapter = ""
        pending_ref_canon = ""
        dt_slots_seen = 0

        for r in raw_slots:
            ch_id = str(r["chapter"])
            if ch_id != last_chapter:
                cm = ch_meta[ch_id]
                current_kind = _classify_section_kind(
                    str(cm["title"] or ""),
                    _frag_from_url(str(cm["anchor_url"] or "")) or str(cm["semantic_id"] or ""),
                    current_kind,
                )
                last_chapter = ch_id
                pending_ref_canon = ""

            role = str(r["role"] or "")
            roles_counter[role] += 1
            sid = str(r["slot_id"])
            plain = _strip_slot_markers(str(r["orig"] or ""))
            frags = slot_frags.get(sid, [])

            if role == "heading":
                frag_joined = " ".join(frags)
                current_kind = _classify_section_kind(plain, frag_joined, current_kind)
                pending_ref_canon = ""
                continue

            if role == "def_term":
                dt_slots_seen += 1
                ref_name = _extract_ref_name_from_dt(plain, frags)
                if ref_name:
                    canon = ref_name.lower()
                    pending_ref_canon = canon
                    if canon not in refs_map or (
                        refs_map[canon]["ref_kind"] != "normative" and current_kind == "normative"
                    ):
                        refs_map[canon] = {
                            "ref_name": ref_name,
                            "ref_kind": current_kind,
                            "ref_url": _extract_first_http_url(str(r["tokens_json"] or "")),
                            "chapter": ch_id,
                        }
                else:
                    pending_ref_canon = ""
                continue

            if role == "def_desc" and pending_ref_canon:
                url = _extract_first_http_url(str(r["tokens_json"] or ""))
                if url and not refs_map[pending_ref_canon]["ref_url"]:
                    refs_map[pending_ref_canon]["ref_url"] = url
                continue

            pending_ref_canon = ""

        return {
            "ref_chapters": ch_names,
            "refs_map": refs_map,
            "dt_slots_seen": dt_slots_seen,
            "roles_in_ref_chapters": dict(roles_counter),
        }
    finally:
        conn.close()


def _pct(num: int, den: int) -> float:
    return round((100.0 * num / den), 2) if den > 0 else 100.0


class AuditRefsVsCuratedAutomaton(BaseAutomaton):
    NAME = "audit_refs_vs_curated"
    DESCRIPTION = (
        "Детерминированный аудит слоя spec_refs (normative / informative библиография) "
        "в db_v2/store/ против webref/webref_curated.db (0 regex)."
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
        raw_specs = (self.args.specs or "").strip()
        self.spec_filter: Optional[Set[str]] = (
            {s.strip() for s in raw_specs.split(",") if s.strip()} if raw_specs else None
        )

    def _render_report_md(
        self,
        summary: Dict[str, Any],
        per_spec: List[Dict[str, Any]],
        fn_clusters: Dict[str, Any],
        fp_clusters: Dict[str, Any],
    ) -> str:
        md = self.create_markdown_report("Аудит слоя spec_refs: db_v2/store vs webref_curated.db")
        md.h2("1. Глобальная сводка (41 локальная спека)")
        md.kv([
            ("Локальных спек", f"{summary['mapped_specs_count']} (с найденной главой References: {summary['specs_with_ref_chapter']})"),
            ("Oracle spec_refs (всего в БД / на 41 спеке)", f"{summary['oracle_total_all']} / {summary['oracle_refs_count']}"),
            ("Local refs извлечено из db_v2/store/", f"{summary['local_refs_count']}"),
            ("Matched по ref_name (case-insensitive)", f"{summary['matched_name_count']} / {summary['oracle_refs_count']} ({summary['name_recall_pct']}%)"),
            ("Matched по ref_kind (normative/informative)", f"{summary['kind_matched_count']} / {summary['matched_name_count']} ({summary['kind_accuracy_pct']}%)"),
            ("Matched по ref_url (norm)", f"{summary['url_matched_count']} / {summary['url_comparable_count']} ({summary['url_accuracy_pct']}%)"),
            ("FN / FP / Kind mismatch", f"{summary['fn_count']} / {summary['fp_count']} / {summary['kind_mismatch_count']}"),
        ])

        md.h2("2. Матрица по спецификациям")
        md.table(
            per_spec,
            [
                ("spec_id", "spec_id", "l"),
                ("ref_chapters_count", "RefCh", "r"),
                ("oracle_refs", "Oracle", "r"),
                ("local_refs", "Local", "r"),
                ("matched_name", "Match", "r"),
                ("fn_count", "FN", "r"),
                ("fp_count", "FP", "r"),
                ("kind_mismatch", "KindErr", "r"),
                ("recall_pct", "Recall %", "r", "{:.2f}"),
            ],
        )

        md.h2("3. Кластеры FN")
        md.note(self.format_residual_clusters_markdown(
            fn_clusters, title="TOP_FN_CLUSTERS", weight_label="Ссылок", weight_unit="", group_label="Спек"
        ))

        md.h2("4. Кластеры FP")
        md.note(self.format_residual_clusters_markdown(
            fp_clusters, title="TOP_FP_CLUSTERS", weight_label="Ссылок", weight_unit="", group_label="Спек"
        ))
        return md.save()

    def process(self) -> Dict[str, Any]:
        self.logger.to_both(f"[*] Загрузка оракула spec_refs: {_rel_posix(self.curated_db)}")
        curated = _load_curated_refs(self.curated_db, self.spec_filter)

        per_spec: List[Dict[str, Any]] = []
        fn_records: List[Dict[str, Any]] = []
        fp_records: List[Dict[str, Any]] = []
        kind_mismatch_records: List[Dict[str, Any]] = []

        oracle_refs_total = 0
        local_refs_total = 0
        matched_name_total = 0
        kind_matched_total = 0
        kind_mismatch_total = 0
        url_comparable_total = 0
        url_matched_total = 0
        specs_with_ref_chapter = 0

        for sp in curated["mapped_specs"]:
            sn = sp["shortname"]
            sid = sp["spec_id"]
            spec_db = os.path.join(self.store_dir, "specs", f"{sid}.db")
            if not os.path.isfile(spec_db):
                continue

            oracle_map = curated["oracle_refs_by_sn"].get(sn, {})
            local_res = _extract_local_spec_refs(spec_db)
            local_map = local_res["refs_map"]
            if local_res["ref_chapters"]:
                specs_with_ref_chapter += 1

            o_keys = set(oracle_map.keys())
            l_keys = set(local_map.keys())
            m_keys = o_keys & l_keys
            fn_keys = sorted(o_keys - l_keys)
            fp_keys = sorted(l_keys - o_keys)

            spec_kind_match = 0
            spec_kind_err = 0
            for k in sorted(m_keys):
                o_rec = oracle_map[k]
                l_rec = local_map[k]
                if o_rec["ref_kind"] == l_rec["ref_kind"]:
                    spec_kind_match += 1
                else:
                    spec_kind_err += 1
                    kind_mismatch_records.append({
                        "spec_id": sid,
                        "shortname": sn,
                        "ref_name": o_rec["ref_name"],
                        "oracle_kind": o_rec["ref_kind"],
                        "local_kind": l_rec["ref_kind"],
                        "chapter": l_rec["chapter"],
                    })
                if o_rec["ref_url"]:
                    url_comparable_total += 1
                    if _norm_url(o_rec["ref_url"]) == _norm_url(l_rec["ref_url"]):
                        url_matched_total += 1

            fn_reason = "no_ref_chapter" if not local_res["ref_chapters"] else (
                "no_dt_slots_in_ref_chapter" if local_res["dt_slots_seen"] == 0 else "missed_in_dt"
            )
            for k in fn_keys:
                o_rec = oracle_map[k]
                fn_records.append({
                    "spec_id": sid,
                    "shortname": sn,
                    "ref_name": o_rec["ref_name"],
                    "ref_kind": o_rec["ref_kind"],
                    "ref_url": o_rec["ref_url"],
                    "reason": fn_reason,
                    "cluster_pattern": f"{fn_reason}|{sid}",
                    "weight": 1,
                })

            for k in fp_keys:
                l_rec = local_map[k]
                fp_records.append({
                    "spec_id": sid,
                    "shortname": sn,
                    "ref_name": l_rec["ref_name"],
                    "ref_kind": l_rec["ref_kind"],
                    "ref_url": l_rec["ref_url"],
                    "chapter": l_rec["chapter"],
                    "cluster_pattern": f"extra_local_ref|{sid}",
                    "weight": 1,
                })

            oracle_refs_total += len(o_keys)
            local_refs_total += len(l_keys)
            matched_name_total += len(m_keys)
            kind_matched_total += spec_kind_match
            kind_mismatch_total += spec_kind_err

            per_spec.append({
                "spec_id": sid,
                "shortname": sn,
                "has_refs_in_oracle": sp["has_refs"],
                "ref_chapters_count": len(local_res["ref_chapters"]),
                "ref_chapters": local_res["ref_chapters"],
                "dt_slots_seen": local_res["dt_slots_seen"],
                "oracle_refs": len(o_keys),
                "local_refs": len(l_keys),
                "matched_name": len(m_keys),
                "fn_count": len(fn_keys),
                "fp_count": len(fp_keys),
                "kind_matched": spec_kind_match,
                "kind_mismatch": spec_kind_err,
                "recall_pct": _pct(len(m_keys), len(o_keys)),
            })

        fn_clusters = self.summarize_residual_clusters(
            fn_records,
            pattern_key="cluster_pattern",
            weight_key="weight",
            group_key="spec_id",
            top_k=30,
            example_key="ref_name",
        )
        fp_clusters = self.summarize_residual_clusters(
            fp_records,
            pattern_key="cluster_pattern",
            weight_key="weight",
            group_key="spec_id",
            top_k=30,
            example_key="ref_name",
        )

        summary = {
            "mapped_specs_count": len(curated["mapped_specs"]),
            "specs_with_ref_chapter": specs_with_ref_chapter,
            "oracle_total_all": curated["oracle_total_all"],
            "oracle_dup_names": curated["oracle_dup_names"],
            "oracle_refs_count": oracle_refs_total,
            "local_refs_count": local_refs_total,
            "matched_name_count": matched_name_total,
            "fn_count": len(fn_records),
            "fp_count": len(fp_records),
            "kind_matched_count": kind_matched_total,
            "kind_mismatch_count": kind_mismatch_total,
            "url_comparable_count": url_comparable_total,
            "url_matched_count": url_matched_total,
            "name_recall_pct": _pct(matched_name_total, oracle_refs_total),
            "kind_accuracy_pct": _pct(kind_matched_total, matched_name_total),
            "url_accuracy_pct": _pct(url_matched_total, url_comparable_total),
        }
        md_path = self._render_report_md(summary, per_spec, fn_clusters, fp_clusters)

        self.logger.to_both(
            f"[+] Итог spec_refs: matched={matched_name_total}/{oracle_refs_total} "
            f"({summary['name_recall_pct']}%), kind_acc={summary['kind_accuracy_pct']}%, "
            f"FN={len(fn_records)}, FP={len(fp_records)}, KindErr={kind_mismatch_total}"
        )
        self.logger.to_both(f"[+] Отчёт MD: {_rel_posix(md_path)}")

        status = "success" if (len(fn_records) == 0 and kind_mismatch_total == 0) else "needs_review"
        return {
            "status": status,
            "curated_db": _rel_posix(self.curated_db),
            "store_dir": _rel_posix(self.store_dir),
            "report_md": _rel_posix(md_path),
            **summary,
            "per_spec": per_spec,
            "fn_clusters": fn_clusters,
            "fp_clusters": fp_clusters,
            "fn_records": fn_records,
            "fp_records": fp_records,
            "kind_mismatch_records": kind_mismatch_records,
        }


if __name__ == "__main__":
    AuditRefsVsCuratedAutomaton().run()
