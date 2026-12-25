"""
simulate_live_update.py (Fail-Fast Automaton)
Симулятор live-update для db_v2: сравнивает исторические HTML-срезы спецификаций
против актуальных через HtmlSlotParser (read-only) и измеряет:
  1) разрушение наивного join по slot_id (сдвиг индексов),
  2) мгновенную выживаемость по orig_hash (db_v2 без пересборки langs/ и users/),
  3) выживаемость semantic_id (HTML id заголовков),
  4) перехват изменённых абзацев в reverify_queue по token-overlap внутри той же главы.
"""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from typing import Any, Dict, List, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
for _cand in (
    _SCRIPT_DIR,
    os.path.join(_ROOT_DIR, "tools"),
    os.path.join(_ROOT_DIR, "compiler"),
):
    _cand_abs = os.path.abspath(_cand)
    if os.path.isdir(_cand_abs) and _cand_abs not in sys.path:
        sys.path.insert(0, _cand_abs)

from base_automaton import BaseAutomaton
from html_slot_extractor import HtmlSlotParser, _load_vocab_sets

_WORD_RE = re.compile(r"[a-zA-Z0-9_-]{2,}")
_MARKER_RE = re.compile(r"\{\{[A-Z]\d+\}\}")


def _orig_hash_16(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()[:16]


def _word_set(orig: str) -> Set[str]:
    clean = _MARKER_RE.sub(" ", orig).lower()
    return set(_WORD_RE.findall(clean))


def _resolve_abs(rel_or_abs: str) -> str:
    if os.path.isabs(rel_or_abs):
        return rel_or_abs
    return os.path.abspath(os.path.join(_ROOT_DIR, rel_or_abs))


def _extract_in_memory(
    spec_id: str,
    html_path: str,
    valid_tags: Set[str],
    void_tags: Set[str],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    with open(html_path, "rb") as fh:
        raw = fh.read()
    parser = HtmlSlotParser(spec_id, raw, valid_tags, void_tags)
    parser.parse()
    return parser.slots, parser.slot_heading_ids


def _discover_history_files(
    history_dir: str,
    spec_id: str,
    shortname: str,
) -> List[Tuple[str, str]]:
    if not history_dir or not os.path.isdir(history_dir):
        return []
    found: List[Tuple[str, str]] = []
    prefixes = [spec_id.lower()]
    if shortname and shortname.lower() != spec_id.lower():
        prefixes.append(shortname.lower())

    for fname in os.listdir(history_dir):
        low = fname.lower()
        if not low.endswith(".html"):
            continue
        stem = low[:-5]
        matched = False
        label = stem
        for pfx in prefixes:
            if stem == pfx:
                matched = True
                label = "undated"
                break
            if stem.startswith(pfx + "_"):
                matched = True
                label = stem[len(pfx) + 1 :]
                break
        if matched:
            found.append((label, os.path.join(history_dir, fname)))

    found.sort(key=lambda x: x[0])
    return found


def _load_lang_translated_hashes(store_dir: str, lang: str, spec_id: str) -> Set[bytes]:
    lang_db = os.path.join(store_dir, "langs", lang, f"{spec_id}.db")
    if not os.path.isfile(lang_db):
        return set()
    conn = sqlite3.connect(f"file:{lang_db}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT orig_hash FROM slot_translations").fetchall()
        return {bytes(r[0]) for r in rows if r[0]}
    finally:
        conn.close()


def _estimate_fuzzy_reverify(
    lost_by_heading: Dict[str, List[Set[str]]],
    added_by_heading: Dict[str, List[Set[str]]],
    threshold: float = 0.50,
) -> int:
    caught = 0
    for hid, lost_list in lost_by_heading.items():
        cand_list = added_by_heading.get(hid)
        if not cand_list:
            continue
        for w_old in lost_list:
            if len(w_old) < 3:
                continue
            best_sim = 0.0
            for w_new in cand_list:
                if not w_new:
                    continue
                inter = len(w_old & w_new)
                if inter == 0:
                    continue
                union = len(w_old | w_new)
                sim = inter / union
                if sim > best_sim:
                    best_sim = sim
            if best_sim >= threshold:
                caught += 1
    return caught


def _compare_slot_snapshots(
    spec_id: str,
    old_label: str,
    new_label: str,
    old_slots: List[Dict[str, Any]],
    old_hids: List[str],
    new_slots: List[Dict[str, Any]],
    new_hids: List[str],
    ru_hashes: Set[bytes],
) -> Dict[str, Any]:
    old_records: List[Tuple[str, bytes, str, str]] = []
    for idx, sl in enumerate(old_slots):
        sid = str(sl.get("id") or f"s_{idx + 1:06d}")
        orig = str(sl.get("orig") or "")
        hid = old_hids[idx] if idx < len(old_hids) else ""
        old_records.append((sid, _orig_hash_16(orig), hid, orig))

    new_by_id: Dict[str, bytes] = {}
    new_hashes: Set[bytes] = set()
    new_heading_set: Set[str] = set()
    new_records: List[Tuple[str, bytes, str, str]] = []
    for idx, sl in enumerate(new_slots):
        sid = str(sl.get("id") or f"s_{idx + 1:06d}")
        orig = str(sl.get("orig") or "")
        ohash = _orig_hash_16(orig)
        hid = new_hids[idx] if idx < len(new_hids) else ""
        new_by_id[sid] = ohash
        new_hashes.add(ohash)
        if hid:
            new_heading_set.add(hid)
        new_records.append((sid, ohash, hid, orig))

    old_hashes: Set[bytes] = set()
    old_heading_set: Set[str] = set()
    naive_id_hits = 0
    hash_hits = 0
    ru_present_in_old = 0
    ru_survived = 0
    lost_by_heading: Dict[str, List[Set[str]]] = defaultdict(list)

    for sid, ohash, hid, orig in old_records:
        old_hashes.add(ohash)
        if hid:
            old_heading_set.add(hid)
        if new_by_id.get(sid) == ohash:
            naive_id_hits += 1
        in_new = ohash in new_hashes
        if in_new:
            hash_hits += 1
        else:
            lost_by_heading[hid].append(_word_set(orig))

        if ru_hashes and ohash in ru_hashes:
            ru_present_in_old += 1
            if in_new:
                ru_survived += 1

    added_by_heading: Dict[str, List[Set[str]]] = defaultdict(list)
    for _sid, ohash, hid, orig in new_records:
        if ohash not in old_hashes:
            added_by_heading[hid].append(_word_set(orig))

    total_old = len(old_records)
    total_new = len(new_records)
    lost_count = total_old - hash_hits
    fuzzy_caught = _estimate_fuzzy_reverify(lost_by_heading, added_by_heading, threshold=0.50)

    old_h_cnt = len(old_heading_set)
    h_survived = len(old_heading_set & new_heading_set)

    pct = lambda a, b: round((a / b * 100.0), 2) if b else 100.0
    return {
        "spec_id": spec_id,
        "transition": f"{old_label} -> {new_label}",
        "old_slots_count": total_old,
        "new_slots_count": total_new,
        "slot_delta": total_new - total_old,
        "naive_slot_id_hits": naive_id_hits,
        "naive_slot_id_pct": pct(naive_id_hits, total_old),
        "orig_hash_hits": hash_hits,
        "orig_hash_survival_pct": pct(hash_hits, total_old),
        "lost_or_changed_slots": lost_count,
        "fuzzy_reverify_caught": fuzzy_caught,
        "fuzzy_reverify_pct": pct(fuzzy_caught, lost_count) if lost_count else 100.0,
        "effective_recovery_pct": pct(hash_hits + fuzzy_caught, total_old),
        "old_headings_count": old_h_cnt,
        "headings_survived": h_survived,
        "headings_survival_pct": pct(h_survived, old_h_cnt),
        "ru_in_old_count": ru_present_in_old,
        "ru_survived_count": ru_survived,
        "ru_survival_pct": pct(ru_survived, ru_present_in_old) if ru_present_in_old else 0.0,
    }


def _render_sim_md(results: List[Dict[str, Any]], history_dir: str) -> str:
    lines: List[str] = [
        "# Симуляция Live-Update `db_v2` на реальных исторических срезах",
        "",
        f"- **Источник истории:** `{history_dir}`",
        f"- **Проверено переходов:** `{len(results)}`",
        "",
        "| Спека | Переход | Old→New слотов | Наивный `slot_id` | **`orig_hash` (db_v2)** | Изменено | Поймано в `reverify` | Итого сохр. | `semantic_id` глав | RU выжило |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        ru_str = (
            f"{r['ru_survived_count']}/{r['ru_in_old_count']} ({r['ru_survival_pct']:.1f}%)"
            if r["ru_in_old_count"] > 0
            else "—"
        )
        lines.append(
            f"| `{r['spec_id']}` | `{r['transition']}` | "
            f"{r['old_slots_count']:,}→{r['new_slots_count']:,} ({r['slot_delta']:+d}) | "
            f"{r['naive_slot_id_pct']:.2f}% | "
            f"**{r['orig_hash_survival_pct']:.2f}%** | "
            f"{r['lost_or_changed_slots']:,} | "
            f"{r['fuzzy_reverify_caught']:,} ({r['fuzzy_reverify_pct']:.1f}%) | "
            f"{r['effective_recovery_pct']:.2f}% | "
            f"{r['headings_survival_pct']:.2f}% | {ru_str} |"
        )
    return "\n".join(lines) + "\n"


class SimulateLiveUpdateAutomaton(BaseAutomaton):
    NAME = "simulate_live_update"
    DESCRIPTION = (
        "Симулятор live-update db_v2: замеряет сдвиг slot_id vs выживаемость orig_hash, "
        "semantic_id глав и перехват reverify_queue на реальных исторических HTML-срезах"
    )
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--history-dir",
            required=True,
            help="Папка с историческими HTML-версиями (например, fetchers/downloads)",
        )
        self.parser.add_argument(
            "-m",
            "--manifest",
            default=os.path.join(_ROOT_DIR, "fetchers", "downloads", "master_downloads.json"),
            help="Путь к актуальному master_downloads.json",
        )
        self.parser.add_argument(
            "--vocab",
            default=os.path.join(_ROOT_DIR, "compiler", "corpus_tag_vocab.json"),
            help="Путь к compiler/corpus_tag_vocab.json",
        )
        self.parser.add_argument(
            "--store-dir",
            default=os.path.join(_SCRIPT_DIR, "store"),
            help="Папка db_v2/store для проверки выживаемости реальных RU-переводов",
        )
        self.parser.add_argument(
            "--lang",
            default="ru",
            help="Язык для проверки выживаемости переводов (default: ru)",
        )
        self.parser.add_argument(
            "-s",
            "--specs",
            default="",
            help="Опциональный фильтр spec_id через запятую (по умолчанию все найденные)",
        )

    def validate_inputs(self) -> None:
        self.history_dir = self.fail_fast_dir(self.args.history_dir, "Папка исторических HTML")
        self.manifest_path = self.fail_fast_file(self.args.manifest, "Актуальный master_downloads.json")
        self.vocab_path = self.fail_fast_file(self.args.vocab, "Словарь тегов corpus_tag_vocab.json")
        self.md_report_path = self.register_custom_artifact("md_report", ".md")

    def process(self) -> Dict[str, Any]:
        t0 = time.time()
        with open(self.manifest_path, "r", encoding="utf-8") as fm:
            manifest = json.load(fm)
        all_specs: Dict[str, Dict[str, Any]] = manifest.get("specs") or {}
        valid_tags, void_tags = _load_vocab_sets(self.vocab_path)

        spec_filter = (
            {s.strip() for s in self.args.specs.split(",") if s.strip()}
            if self.args.specs
            else set()
        )
        target_ids = [sid for sid in all_specs.keys() if (not spec_filter or sid in spec_filter)]

        results: List[Dict[str, Any]] = []
        for sid in target_ids:
            s_info = all_specs[sid]
            shortname = str(s_info.get("shortname") or sid)
            cur_rel = str((s_info.get("paths") or {}).get("html_file") or "")
            cur_abs = _resolve_abs(cur_rel)
            if not cur_abs or not os.path.isfile(cur_abs):
                continue

            hist_files = _discover_history_files(self.history_dir, sid, shortname)
            if not hist_files:
                continue

            cur_date = str(s_info.get("date_stamp") or "current")
            new_slots, new_hids = _extract_in_memory(sid, cur_abs, valid_tags, void_tags)
            ru_hashes = _load_lang_translated_hashes(self.args.store_dir, self.args.lang, sid)

            for old_label, old_path in hist_files:
                old_slots, old_hids = _extract_in_memory(sid, old_path, valid_tags, void_tags)
                res = _compare_slot_snapshots(
                    spec_id=sid,
                    old_label=old_label,
                    new_label=cur_date,
                    old_slots=old_slots,
                    old_hids=old_hids,
                    new_slots=new_slots,
                    new_hids=new_hids,
                    ru_hashes=ru_hashes,
                )
                results.append(res)
                self.logger.to_both(
                    f"  [{sid:<17} {res['transition']:<22}] "
                    f"slot_id={res['naive_slot_id_pct']:>6.2f}% | "
                    f"orig_hash={res['orig_hash_survival_pct']:>6.2f}% | "
                    f"+reverify={res['effective_recovery_pct']:>6.2f}% | "
                    f"headings={res['headings_survival_pct']:>6.2f}%"
                )

        if not results:
            self._abort(f"Не найдено ни одной исторической пары в {self.history_dir}")

        md_text = _render_sim_md(results, self.history_dir)
        with open(self.md_report_path, "w", encoding="utf-8") as fh:
            fh.write(md_text)

        avg_naive = round(sum(r["naive_slot_id_pct"] for r in results) / len(results), 2)
        avg_hash = round(sum(r["orig_hash_survival_pct"] for r in results) / len(results), 2)
        avg_eff = round(sum(r["effective_recovery_pct"] for r in results) / len(results), 2)
        self.logger.to_both(
            f"[+] Проверено переходов: {len(results)} за {time.time() - t0:.2f}s | "
            f"avg slot_id={avg_naive:.2f}% vs avg orig_hash={avg_hash:.2f}% "
            f"(+reverify={avg_eff:.2f}%)"
        )
        self.logger.to_both(f"[+] Полный отчёт: {self.md_report_path}")

        return {
            "history_dir": self.history_dir,
            "md_report_file": str(self.md_report_path),
            "avg_naive_slot_id_pct": avg_naive,
            "avg_orig_hash_survival_pct": avg_hash,
            "avg_effective_recovery_pct": avg_eff,
            "results": results,
            "results_count": len(results),
        }


if __name__ == "__main__":
    SimulateLiveUpdateAutomaton().run()
