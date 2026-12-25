#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FETCH_SPECS (Fail-Fast Automaton)
Загрузчик и локальный индексатор оригиналов W3C/WHATWG (sources.json + обогащение WPT из browser_specs.json -> master_downloads.json)
"""

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
for _cand in (_SCRIPT_DIR, os.path.join(_SCRIPT_DIR, "tools"), os.path.join(_SCRIPT_DIR, "..", "tools")):
    _cand_abs = os.path.abspath(_cand)
    if os.path.isfile(os.path.join(_cand_abs, "base_automaton.py")) and _cand_abs not in sys.path:
        sys.path.insert(0, _cand_abs)
        break

from base_automaton import BaseAutomaton

USER_AGENT = "agy2-spec-fetcher/1.0 (+https://github.com/w3c/browser-specs)"
DATE_FILE_RE = re.compile(r"^(.+)_(\d{8})\.(html|bs|wattsi)$", re.IGNORECASE)
BS_INCLUDE_RE = re.compile(
    r"<pre\s+class=['\"]?include['\"]?\s*>(.*?)</pre>",
    re.IGNORECASE | re.DOTALL,
)


def _sha256_and_lines(path: str) -> Tuple[int, int, str]:
    """Вычисляет (size_bytes, line_count, sha256_hex) файла потоково."""
    h = hashlib.sha256()
    total_bytes = 0
    nl_count = 0
    last_byte = b""
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            total_bytes += len(chunk)
            nl_count += chunk.count(b"\n")
            last_byte = chunk[-1:]
            h.update(chunk)
    lines = nl_count + (1 if total_bytes > 0 and last_byte != b"\n" else 0)
    return total_bytes, lines, h.hexdigest()


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _download_bytes(url: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _load_browser_specs_wpt_index(browser_specs_path: str) -> Dict[str, Dict[str, Any]]:
    """Индексирует browser_specs.json по shortname -> WPT testPaths/excludePaths и метаданные серии."""
    if not browser_specs_path or not os.path.isfile(browser_specs_path):
        return {}
    with open(browser_specs_path, "r", encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list):
        return {}
    idx: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sn = str(row.get("shortname") or "").strip().lower()
        if not sn:
            continue
        tests = row.get("tests") or {}
        if not isinstance(tests, dict):
            tests = {}
        repo = str(tests.get("repository") or "https://github.com/web-platform-tests/wpt")
        t_paths = [str(p) for p in (tests.get("testPaths") or []) if str(p).strip()]
        e_paths = [str(p) for p in (tests.get("excludePaths") or []) if str(p).strip()]
        idx[sn] = {
            "repository": repo,
            "test_paths": t_paths,
            "exclude_paths": e_paths,
            "spec_url": str(row.get("url") or ""),
            "nightly_url": str((row.get("nightly") or {}).get("url") or ""),
        }
    return idx


def _find_latest_downloaded_pair(
    downloads_dir: str,
    spec_id: str,
    src_ext: str,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Находит самую свежую дату (YYYYMMDD) и пару (source_file, html_file) для spec_id."""
    by_date: Dict[str, Dict[str, str]] = {}
    if os.path.isdir(downloads_dir):
        for fname in sorted(os.listdir(downloads_dir)):
            m = DATE_FILE_RE.match(fname)
            if not m:
                continue
            sid, dstamp, ext = m.group(1), m.group(2), m.group(3).lower()
            if sid != spec_id:
                continue
            by_date.setdefault(dstamp, {})[ext] = os.path.join(downloads_dir, fname)

    for dstamp in sorted(by_date.keys(), reverse=True):
        entry = by_date[dstamp]
        if "html" in entry and src_ext in entry:
            return dstamp, entry[src_ext], entry["html"]
    for dstamp in sorted(by_date.keys(), reverse=True):
        entry = by_date[dstamp]
        if "html" in entry:
            return dstamp, entry.get(src_ext), entry["html"]
    return "", None, None


def _preprocess_uievents_txt_defs(raw_blocks: Dict[str, str]) -> Dict[str, str]:
    """Эмулирует build.py из w3c/uievents: собирает [[#name]]..[[/]] и подставляет [[+name]] в sections/*.txt."""
    defs: Dict[str, List[str]] = {}
    def_start_re = re.compile(r"^\s*\[\[#([a-zA-Z0-9_-]+)\]\]\s*$")
    def_end_re = re.compile(r"^\s*\[\[/\]\]\s*$")
    inc_re = re.compile(r"^(\s*)\[\[\+([a-zA-Z0-9_-]+)\]\]\s*$")

    for _p, txt in raw_blocks.items():
        cur_def = ""
        for ln in txt.splitlines():
            m_s = def_start_re.match(ln)
            if m_s and not cur_def:
                cur_def = m_s.group(1)
                defs[cur_def] = []
                continue
            if def_end_re.match(ln) and cur_def:
                cur_def = ""
                continue
            if cur_def:
                defs[cur_def].append(ln)

    out_blocks: Dict[str, str] = {}
    for p, txt in raw_blocks.items():
        lines_out: List[str] = []
        for ln in txt.splitlines():
            if def_start_re.match(ln) or def_end_re.match(ln):
                continue
            m_i = inc_re.match(ln)
            if m_i:
                prefix, dname = m_i.group(1), m_i.group(2)
                for dln in defs.get(dname, []):
                    lines_out.append(f"{prefix}{dln.lstrip()}")
                continue
            lines_out.append(ln)
        out_blocks[p] = "\n".join(lines_out)
    return out_blocks


def _resolve_bikeshed_includes(
    bs_text: str,
    repo: str,
    branch: str,
    source_path: str,
    timeout: int = 60,
    depth: int = 0,
) -> Tuple[str, int, List[str]]:
    """Разворачивает директивы Bikeshed <pre class=include>path: ...</pre> (включая фолбэк .include -> .txt для w3c/uievents)."""
    if depth >= 3 or not repo:
        return bs_text, 0, []
    base_dir = os.path.dirname(source_path).replace("\\", "/")
    candidate_branches: List[str] = []
    for br in (branch, "main", "master", "gh-pages"):
        if br and br not in candidate_branches:
            candidate_branches.append(br)
    resolved_cnt = 0
    errors: List[str] = []

    raw_fetched: Dict[str, Tuple[str, str]] = {}
    for m in BS_INCLUDE_RE.finditer(bs_text):
        body = m.group(1)
        rel_p = ""
        for ln in body.splitlines():
            st = ln.strip()
            if st.lower().startswith("path:"):
                rel_p = st.split(":", 1)[1].strip()
                break
        if not rel_p or rel_p in raw_fetched:
            continue
        full_rel = f"{base_dir}/{rel_p}".lstrip("/") if base_dir else rel_p.lstrip("/")
        cand_paths = [full_rel]
        if full_rel.endswith(".include"):
            cand_paths.append(full_rel[: -len(".include")] + ".txt")
        last_err = ""
        loaded = False
        for br in candidate_branches:
            if loaded:
                break
            for cp in cand_paths:
                raw_url = f"https://raw.githubusercontent.com/{repo}/{br}/{cp}"
                try:
                    inc_text = _download_bytes(raw_url, timeout=timeout).decode("utf-8", errors="replace")
                    raw_fetched[rel_p] = ( f"{cp} ({br})", inc_text )
                    loaded = True
                    break
                except Exception as exc:
                    last_err = f"{raw_url} -> {exc}"
        if not loaded and last_err:
            errors.append(last_err)

    processed_texts = _preprocess_uievents_txt_defs({k: v[1] for k, v in raw_fetched.items()})

    def _repl(m: re.Match) -> str:
        nonlocal resolved_cnt
        body = m.group(1)
        rel_p = ""
        for ln in body.splitlines():
            st = ln.strip()
            if st.lower().startswith("path:"):
                rel_p = st.split(":", 1)[1].strip()
                break
        if not rel_p or rel_p not in processed_texts:
            return m.group(0)
        label = raw_fetched[rel_p][0]
        inc_body = processed_texts[rel_p]
        if rel_p.endswith("stylesheet-extra.include"):
            return m.group(0)
        resolved_cnt += 1
        return f"<!-- BEGIN INCLUDE: {label} -->\n{inc_body}\n<!-- END INCLUDE: {label} -->"

    out_text = BS_INCLUDE_RE.sub(_repl, bs_text)
    return out_text, resolved_cnt, errors


def _render_fetch_md(
    mode: str,
    manifest_rel: str,
    rows: List[Dict[str, Any]],
    issues: List[Dict[str, Any]],
) -> str:
    lines: List[str] = [
        "# Отчёт индексации/загрузки спецификаций (`fetch_specs`)",
        "",
        f"- **Режим:** `{mode}`",
        f"- **Манифест:** `{manifest_rel}`",
        f"- **Спецификаций:** `{len(rows)}`",
        f"- **Проблем:** `{len(issues)}`",
        "",
        "| Spec ID | Компилятор | Дата | Source (КБ) | HTML (КБ) | WPT paths | Статус |",
        "|---|:---:|:---:|---:|---:|---:|:---:|",
    ]
    for r in rows:
        lines.append(
            f"| `{r['spec_id']}` | `{r['compiler']}` | `{r['date_stamp']}` | "
            f"{r['source_bytes'] / 1024:.1f} | {r['html_bytes'] / 1024:.1f} | "
            f"{r['wpt_paths_count']} | `{r['status']}` |"
        )
    if issues:
        lines.extend(["", "## Проблемы", ""])
        for it in issues:
            lines.append(f"- `{it['spec_id']}`: {it['error']}")
    return "\n".join(lines) + "\n"


class FetchSpecs(BaseAutomaton):
    NAME = "fetch_specs"
    DESCRIPTION = "Загрузчик и локальный индексатор оригиналов W3C/WHATWG (sources.json + обогащение WPT из browser_specs.json -> master_downloads.json)"
    VERSION = "1.0.1"

    def setup_args(self) -> None:
        """Регистрация специфичных CLI параметров."""
        self.parser.add_argument(
            "--sources",
            default=os.path.join(_SCRIPT_DIR, "sources.json"),
            help="Путь к реестру sources.json (SSOT URL спецификаций)",
        )
        self.parser.add_argument(
            "--browser-specs",
            default=os.path.join(_SCRIPT_DIR, "browser_specs.json"),
            help="Путь к каталогу browser_specs.json для обогащения WPT testPaths",
        )
        self.parser.add_argument(
            "--downloads-dir",
            default=os.path.join(_SCRIPT_DIR, "downloads"),
            help="Папка загруженных оригиналов и master_downloads.json (по умолчанию fetchers/downloads)",
        )
        self.parser.add_argument(
            "--oracles-dir",
            default=os.path.join(_SCRIPT_DIR, "oracles"),
            help="Базовая папка локальных оракулов/индексов глав (по умолчанию fetchers/oracles)",
        )
        self.parser.add_argument(
            "--download",
            action="store_true",
            help="Скачать свежие оригиналы из сети (по умолчанию работает безопасный локальный --reindex-only)",
        )
        self.parser.add_argument(
            "--resolve-includes",
            action="store_true",
            help="При --download разворачивать Bikeshed <pre class=include> в отдельную *_expanded.bs копию",
        )
        self.parser.add_argument(
            "--specs",
            default="",
            help="Опциональный фильтр spec_id через запятую",
        )
        self.parser.add_argument(
            "--timeout",
            type=int,
            default=120,
            help="Таймаут HTTP-загрузки в секундах",
        )

    def validate_inputs(self) -> None:
        """Fail-Fast верификация путей (<50 мс)."""
        self.sources_path = self.fail_fast_file(self.args.sources, "sources.json")
        self.browser_specs_path = os.path.abspath(self.args.browser_specs)
        self.downloads_dir = os.path.abspath(self.args.downloads_dir)
        self.oracles_dir = os.path.abspath(self.args.oracles_dir)
        if not self.args.download:
            self.fail_fast_dir(self.downloads_dir, "Директория downloads")
        self.md_path = self.register_custom_artifact("md", ".md")

    def process(self) -> Dict[str, Any]:
        """Индексация локальной базы downloads/ или загрузка свежих оригиналов + сборка автономного master_downloads.json."""
        with open(self.sources_path, "r", encoding="utf-8") as f:
            src_doc = json.load(f)
        sources_list = src_doc.get("sources") or []
        if not isinstance(sources_list, list) or not sources_list:
            self._abort(f"В {self.sources_path} отсутствует непустой список 'sources'.")

        wpt_index = _load_browser_specs_wpt_index(self.browser_specs_path)
        spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()} if self.args.specs else set()
        os.makedirs(self.downloads_dir, exist_ok=True)

        manifest_path = os.path.join(self.downloads_dir, "master_downloads.json")
        now_iso = datetime.now(timezone.utc).isoformat()
        today_stamp = time.strftime("%Y%m%d")
        mode_label = "DOWNLOAD" if self.args.download else "REINDEX_LOCAL"

        self.logger.to_both(
            f"[*] Режим: {mode_label} | Реестр: {os.path.basename(self.sources_path)} ({len(sources_list)} спек) "
            f"| Справочник WPT: {len(wpt_index)} записей"
        )

        # При фильтре --specs сохраняем остальные записи из существующего master_downloads.json
        manifest_specs: Dict[str, Dict[str, Any]] = {}
        if spec_filter and os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as fprev:
                    prev_m = json.load(fprev)
                if isinstance(prev_m.get("specs"), dict):
                    manifest_specs.update(prev_m["specs"])
            except Exception as exc:
                self.logger.to_file(f"  [!] Не удалось прочитать предыдущий манифест {manifest_path}: {exc}")

        summary_rows: List[Dict[str, Any]] = []
        fetch_errors: List[Dict[str, Any]] = []

        for entry in sources_list:
            spec_id = str(entry.get("id") or "").strip()
            if not spec_id:
                continue
            if spec_filter and spec_id not in spec_filter:
                continue

            shortname = str(entry.get("shortname") or spec_id).strip()
            compiler = str(entry.get("type") or "bikeshed").strip().lower()
            src_ext = "wattsi" if compiler == "wattsi" else "bs"
            raw_url = str(entry.get("raw_url") or "").strip()
            html_url = str(entry.get("html_url") or "").strip()
            repo = str(entry.get("repo") or "").strip()
            branch = str(entry.get("branch") or "main").strip()
            source_path_repo = str(entry.get("source_path") or "").strip()

            wpt_meta = wpt_index.get(shortname.lower()) or {
                "repository": "https://github.com/web-platform-tests/wpt",
                "test_paths": [],
                "exclude_paths": [],
                "spec_url": html_url,
                "nightly_url": html_url,
            }

            date_stamp = ""
            local_src: Optional[str] = None
            local_html: Optional[str] = None
            status_label = "UP_TO_DATE"
            expanded_src_rel = "none"

            if self.args.download:
                date_stamp = today_stamp
                local_src = os.path.join(self.downloads_dir, f"{spec_id}_{date_stamp}.{src_ext}")
                local_html = os.path.join(self.downloads_dir, f"{spec_id}_{date_stamp}.html")
                try:
                    src_data = _download_bytes(raw_url, timeout=self.args.timeout)
                    with open(local_src, "wb") as fs:
                        fs.write(src_data)
                    html_data = _download_bytes(html_url, timeout=self.args.timeout)
                    with open(local_html, "wb") as fh:
                        fh.write(html_data)
                    status_label = "DOWNLOADED"
                    if self.args.resolve_includes and src_ext == "bs":
                        bs_txt = src_data.decode("utf-8", errors="replace")
                        exp_txt, inc_cnt, inc_errs = _resolve_bikeshed_includes(
                            bs_txt, repo, branch, source_path_repo, timeout=self.args.timeout
                        )
                        for ie in inc_errs:
                            self.logger.to_file(f"  [!] {spec_id} include warning: {ie}")
                        if inc_cnt > 0:
                            exp_path = os.path.join(self.downloads_dir, f"{spec_id}_{date_stamp}_expanded.bs")
                            with open(exp_path, "w", encoding="utf-8") as fe:
                                fe.write(exp_txt)
                            expanded_src_rel = os.path.relpath(exp_path, _ROOT_DIR).replace("\\", "/")
                except Exception as exc:
                    fetch_errors.append({"spec_id": spec_id, "error": f"download_failed: {exc}"})
                    self.logger.to_both(f"  [!] {spec_id}: ошибка загрузки — {exc}")
                    continue
            else:
                date_stamp, local_src, local_html = _find_latest_downloaded_pair(self.downloads_dir, spec_id, src_ext)
                if not local_html or not local_src:
                    fetch_errors.append({
                        "spec_id": spec_id,
                        "error": f"missing_local_files: src={bool(local_src)}, html={bool(local_html)}",
                    })
                    self.logger.to_both(f"  [!] {spec_id}: не найдена пара (.{src_ext} + .html) в {self.downloads_dir}")
                    continue
                exp_cand = os.path.join(self.downloads_dir, f"{spec_id}_{date_stamp}_expanded.bs")
                if not os.path.isfile(exp_cand) and self.args.resolve_includes and src_ext == "bs":
                    with open(local_src, "rb") as f_raw:
                        bs_txt = f_raw.read().decode("utf-8", errors="replace")
                    if "<pre" in bs_txt and "include" in bs_txt:
                        try:
                            fresh_bs = _download_bytes(raw_url, timeout=self.args.timeout).decode("utf-8", errors="replace")
                            if "<pre" in fresh_bs and "include" in fresh_bs and len(fresh_bs) >= len(bs_txt):
                                bs_txt = fresh_bs
                                with open(local_src, "w", encoding="utf-8") as f_upd:
                                    f_upd.write(bs_txt)
                        except Exception as exc:
                            self.logger.to_file(f"  [!] Не удалось обновить корневой {raw_url}: {exc}")
                        exp_txt, inc_cnt, inc_errs = _resolve_bikeshed_includes(
                            bs_txt, repo, branch, source_path_repo, timeout=self.args.timeout
                        )
                        for ie in inc_errs:
                            self.logger.to_both(f"  [!] {spec_id} include err: {ie}")
                        if inc_cnt > 0:
                            with open(exp_cand, "w", encoding="utf-8") as fe:
                                fe.write(exp_txt)
                            self.logger.to_both(f"  [+] {spec_id}: развёрнуто {inc_cnt} <pre class=include> -> {os.path.basename(exp_cand)}")
                if os.path.isfile(exp_cand):
                    expanded_src_rel = os.path.relpath(exp_cand, _ROOT_DIR).replace("\\", "/")

            s_bytes, s_lines, s_sha = _sha256_and_lines(local_src)
            h_bytes, h_lines, h_sha = _sha256_and_lines(local_html)

            src_rel = os.path.relpath(local_src, _ROOT_DIR).replace("\\", "/")
            html_rel = os.path.relpath(local_html, _ROOT_DIR).replace("\\", "/")
            ora_dir_rel = os.path.relpath(os.path.join(self.oracles_dir, spec_id), _ROOT_DIR).replace("\\", "/")
            ora_idx_rel = f"{ora_dir_rel}/chapters/master_index.json"

            manifest_specs[spec_id] = {
                "id": spec_id,
                "shortname": shortname,
                "title": str(entry.get("name") or spec_id),
                "organization": str(entry.get("organization") or ""),
                "compiler": compiler,
                "date_stamp": date_stamp,
                "status": status_label,
                "last_synced": now_iso,
                "paths": {
                    "source_file": src_rel,
                    "expanded_source_file": expanded_src_rel,
                    "html_file": html_rel,
                    "oracle_dir": ora_dir_rel,
                    "oracle_index": ora_idx_rel,
                },
                "metrics": {
                    "source_bytes": s_bytes,
                    "source_lines": s_lines,
                    "source_sha256": s_sha,
                    "html_bytes": h_bytes,
                    "html_lines": h_lines,
                    "html_sha256": h_sha,
                },
                "upstream": {
                    "source_url": raw_url,
                    "html_url": html_url,
                    "repo": repo,
                    "branch": branch,
                    "source_path": source_path_repo,
                },
                "wpt": {
                    "repository": wpt_meta["repository"],
                    "test_paths": wpt_meta["test_paths"],
                    "exclude_paths": wpt_meta["exclude_paths"],
                },
            }

            summary_rows.append({
                "spec_id": spec_id,
                "shortname": shortname,
                "compiler": compiler,
                "date_stamp": date_stamp,
                "source_file": src_rel,
                "html_file": html_rel,
                "source_bytes": s_bytes,
                "html_bytes": h_bytes,
                "wpt_paths_count": len(wpt_meta["test_paths"]),
                "status": status_label,
            })
            self.logger.to_both(
                f"  [OK] {spec_id:<18} | {compiler:<8} | {date_stamp} | "
                f"src={s_bytes / 1024:>7.1f}KB html={h_bytes / 1024:>8.1f}KB | wpt_dirs={len(wpt_meta['test_paths'])}"
            )

        manifest_doc = {
            "version": "3.1.0",
            "last_updated": now_iso,
            "workspace_root": _ROOT_DIR.replace("\\", "/"),
            "specs_count": len(manifest_specs),
            "specs": manifest_specs,
        }
        _atomic_write_json(manifest_path, manifest_doc)
        manifest_rel = os.path.relpath(manifest_path, _ROOT_DIR).replace("\\", "/")

        md_text = _render_fetch_md(mode_label, manifest_rel, summary_rows, fetch_errors)
        with open(self.md_path, "w", encoding="utf-8") as fm:
            fm.write(md_text)

        final_status = "ok" if not fetch_errors else "completed_with_errors"
        self.logger.to_both(
            f"[+] Итог ({final_status}): проиндексировано {len(summary_rows)}/{len(sources_list)} спек | "
            f"всего в манифесте={len(manifest_specs)} | ошибок={len(fetch_errors)} | манифест: {manifest_rel}"
        )

        return {
            "status": final_status,
            "mode": mode_label,
            "source_file": os.path.relpath(self.sources_path, _ROOT_DIR).replace("\\", "/"),
            "file": manifest_rel,
            "specs_summary_count": len(summary_rows),
            "specs_summary": summary_rows,
            "fetch_errors_count": len(fetch_errors),
            "fetch_errors": fetch_errors,
        }


if __name__ == "__main__":
    FetchSpecs().run()
