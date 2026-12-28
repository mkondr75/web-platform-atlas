#!/usr/bin/env python3
"""
fetchers/run_full_fetch.py — Единый Fail-Fast оркестратор полного цикла
обновления материала (webref + WPT + MDN + 64 спеки + CEF) и сборки Атласа (db_v2).

Режимы (--stage):
  - fetch (по умолчанию): external_bundles -> browser_specs -> fetch_specs (all 64)
                          -> align_chapters -> cef_oracle -> wpt_snapshot -> webref_db -> materials_registry
  - build:                corpus_vocab -> slot_extractor -> jargon_vocab -> pack_specs_v2
                          -> fts_index -> index_wpt -> index_mdn -> html5_tests_db -> audit_entities -> audit_links
  - all:                  fetch + build одним заходом.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
for _p in (_TOOLS_DIR, _ROOT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from base_automaton import BaseAutomaton
from io_kit import atomic_write_json, read_json

USER_AGENT = "WebPlatformAtlas-FullFetch/1.0 (+https://github.com/w3c/browser-specs)"
BROWSER_SPECS_URLS: Tuple[str, ...] = (
    "https://w3c.github.io/browser-specs/index.json",
    "https://raw.githubusercontent.com/w3c/browser-specs/main/ed/index.json",
)

FETCH_STEP_ORDER: Tuple[str, ...] = (
    "external_bundles",
    "browser_specs",
    "fetch_specs",
    "align_chapters",
    "cef_oracle",
    "wpt_snapshot",
    "webref_db",
    "materials_registry",
)

BUILD_STEP_ORDER: Tuple[str, ...] = (
    "slot_extractor",
    "jargon_vocab",
    "pack_specs_v2",
    "fts_index",
    "index_wpt",
    "index_mdn",
    "html5_tests_db",
    "audit_entities",
    "audit_links",
)


def _check_cdp_alive(host: str, port: int, logger: Any, timeout: float = 3.0) -> Tuple[bool, str]:
    """Проверяет доступность Chrome/CEF CDP по /json/version."""
    url = f"http://{host}:{port}/json/version"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        browser = str(data.get("Browser") or "unknown")
        return True, browser
    except Exception as exc:
        logger.to_file(f"  [!] CDP probe failed ({url}): {exc}")
        return False, str(exc)


def _refresh_browser_specs_file(target_path: str, timeout: int, logger: Any) -> Dict[str, Any]:
    """Обновляет fetchers/browser_specs.json с официального зеркала w3c/browser-specs."""
    last_err = ""
    for url in BROWSER_SPECS_URLS:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            parsed = json.loads(raw.decode("utf-8"))
            rows = parsed.get("results") if isinstance(parsed, dict) else parsed
            if not isinstance(rows, list) or len(rows) < 500:
                last_err = f"unexpected payload shape from {url}"
                continue
            sample = rows[0] if rows else {}
            if not isinstance(sample, dict) or "shortname" not in sample:
                last_err = f"missing 'shortname' key in {url}"
                continue
            atomic_write_json(target_path, rows)
            logger.to_both(f"    -> [OK] browser_specs.json обновлён из {url} ({len(rows)} спек)")
            return {"status": "ok", "url": url, "records_count": len(rows)}
        except Exception as exc:
            last_err = f"{url}: {exc}"
            logger.to_file(f"  [!] browser_specs mirror error: {last_err}")
    raise RuntimeError(f"Не удалось обновить browser_specs.json: {last_err}")


def _resolve_wpt_command(
    force_download: bool,
    wpt_timeout: int,
    logger: Any,
) -> Tuple[List[str], str]:
    """Выбирает команду для fetch_wpt_snapshot.py: локальная перепаковка при совпадении SHA или свежая загрузка."""
    wpt_dir = os.path.join(_ROOT_DIR, "fetchers", "external", "wpt_snapshots")
    man_ptr_path = os.path.join(wpt_dir, "wpt_manifest_latest.json")
    latest_path = os.path.join(wpt_dir, "latest.json")

    if not force_download and os.path.isfile(man_ptr_path) and os.path.isfile(latest_path):
        man_ptr = read_json(man_ptr_path)
        latest = read_json(latest_path)
        man_sha = str(man_ptr.get("commit_sha") or "").strip().lower()
        lat_sha = str(latest.get("commit_sha") or "").strip().lower()
        arc_rel = str(latest.get("archive_file") or "").strip()
        man_gz_rel = str(man_ptr.get("file") or "").strip()
        arc_abs = os.path.join(_ROOT_DIR, arc_rel) if arc_rel else ""
        man_gz_abs = os.path.join(_ROOT_DIR, man_gz_rel) if man_gz_rel else ""
        if man_sha and man_sha == lat_sha and arc_abs and os.path.isfile(arc_abs) and man_gz_abs and os.path.isfile(man_gz_abs):
            logger.to_both(
                f"    [*] WPT commit_sha={man_sha[:10]} не изменился — перепаковка среза 64 спек из {arc_rel}"
            )
            cmd = [
                sys.executable,
                "fetchers/fetch_wpt_snapshot.py",
                "--from-archive",
                arc_rel,
                "--wpt-manifest",
                man_gz_rel,
                "--overwrite",
                "-o",
                "fetchers/out",
            ]
            return cmd, f"repack_from_archive({man_sha[:10]})"

    cmd = [
        sys.executable,
        "fetchers/fetch_wpt_snapshot.py",
        "--full",
        "--sync-manifest",
        "--overwrite",
        "--timeout",
        str(wpt_timeout),
        "-o",
        "fetchers/out",
    ]
    return cmd, "full_sync_manifest_download"


class RunFullFetchAutomaton(BaseAutomaton):
    NAME = "run_full_fetch"
    DESCRIPTION = "Единый Fail-Fast оркестратор фетчера (webref+WPT+MDN+64 спеки+CEF) и сборки Атласа (db_v2)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "--stage",
            choices=("fetch", "build", "all"),
            default="fetch",
            help="Какой контур запускать: fetch (сырьё+оракулы), build (сборка db_v2), all (оба)",
        )
        self.parser.add_argument(
            "--from-step",
            default="",
            help="Возобновить выполнение начиная с указанного шага (например cef_oracle или pack_specs_v2)",
        )
        self.parser.add_argument(
            "--only-steps",
            default="",
            help="Запустить только перечисленные через запятую шаги",
        )
        self.parser.add_argument(
            "--specs",
            default="",
            help="Опциональный фильтр spec_id через запятую (передаётся в fetch_specs/align_chapters/cef_oracle)",
        )
        self.parser.add_argument(
            "--cdp-host",
            default="127.0.0.1",
            help="Хост Chrome/CEF CDP для cef_batch_crawler.py (по умолчанию 127.0.0.1)",
        )
        self.parser.add_argument(
            "--cdp-port",
            type=int,
            default=9222,
            help="Порт Chrome/CEF CDP для cef_batch_crawler.py (по умолчанию 9222)",
        )
        self.parser.add_argument(
            "--skip-cef",
            action="store_true",
            help="Пропустить шаг cef_oracle (если Chrome/CEF CDP ещё не запущен)",
        )
        self.parser.add_argument(
            "--skip-browser-specs",
            action="store_true",
            help="Не обновлять fetchers/browser_specs.json из сети (использовать локальный)",
        )
        self.parser.add_argument(
            "--force-wpt-download",
            action="store_true",
            help="Принудительно скачать свежий WPT через git_bare, даже если commit_sha совпал с latest.json",
        )
        self.parser.add_argument(
            "--http-timeout",
            type=int,
            default=120,
            help="Таймаут HTTP-загрузок (секунды, по умолчанию 120)",
        )
        self.parser.add_argument(
            "--wpt-timeout",
            type=int,
            default=900,
            help="Таймаут загрузки WPT (секунды, по умолчанию 900)",
        )
        self.parser.add_argument(
            "--continue-on-audit-warn",
            action="store_true",
            help="Не считать ненулевой код возврата audit_entities/audit_links фатальной остановкой build",
        )

    def validate_inputs(self) -> None:
        self.sources_path = self.fail_fast_file(
            os.path.join(_ROOT_DIR, "fetchers", "sources.json"),
            "Реестр спецификаций fetchers/sources.json",
        )
        src_doc = read_json(self.sources_path)
        self.sources_count = len(src_doc.get("sources") or [])
        if self.sources_count == 0:
            self._abort("Список sources в fetchers/sources.json пуст.")

        if self.args.stage == "fetch":
            base_steps = list(FETCH_STEP_ORDER)
        elif self.args.stage == "build":
            base_steps = list(BUILD_STEP_ORDER)
        else:
            base_steps = list(FETCH_STEP_ORDER) + list(BUILD_STEP_ORDER)

        only_raw = [s.strip() for s in self.args.only_steps.split(",") if s.strip()]
        if only_raw:
            known = set(FETCH_STEP_ORDER) | set(BUILD_STEP_ORDER)
            unknown = [s for s in only_raw if s not in known]
            if unknown:
                self._abort(f"Неизвестные шаги в --only-steps: {', '.join(unknown)}")
            selected = [s for s in (list(FETCH_STEP_ORDER) + list(BUILD_STEP_ORDER)) if s in set(only_raw)]
        else:
            selected = base_steps

        from_step = self.args.from_step.strip()
        if from_step:
            if from_step not in selected:
                self._abort(f"Шаг --from-step='{from_step}' отсутствует в плане: {', '.join(selected)}")
            selected = selected[selected.index(from_step):]

        if self.args.skip_cef and "cef_oracle" in selected:
            selected.remove("cef_oracle")
        if self.args.skip_browser_specs and "browser_specs" in selected:
            selected.remove("browser_specs")

        if not selected:
            self._abort("Итоговый список шагов пуст.")

        self.planned_steps: List[str] = selected

    def _build_subprocess_cmd(self, step: str) -> Tuple[List[str], str]:
        specs_arg = ["--specs", self.args.specs.strip()] if self.args.specs.strip() else []
        t_http = str(self.args.http_timeout)

        static_cmds: Dict[str, Tuple[List[str], str]] = {
            "external_bundles": (
                [sys.executable, "fetchers/fetch_external_bundles.py", "--timeout", t_http, "-o", "fetchers/out"],
                "webref_curated + wpt_manifest + mdn + html5lib",
            ),
            "fetch_specs": (
                [
                    sys.executable,
                    "fetchers/fetch_specs.py",
                    "--download",
                    "--resolve-includes",
                    "--timeout",
                    t_http,
                    *specs_arg,
                    "-o",
                    "fetchers/out",
                ],
                f"download_all({self.sources_count} specs)",
            ),
            "align_chapters": (
                [sys.executable, "fetchers/spec_chapter_aligner.py", *specs_arg, "-o", "fetchers/out"],
                "html_first_chapter_alignment",
            ),
            "cef_oracle": (
                [
                    sys.executable,
                    "fetchers/cef_batch_crawler.py",
                    "--host",
                    self.args.cdp_host,
                    "--port",
                    str(self.args.cdp_port),
                    *specs_arg,
                    "-o",
                    "fetchers/out",
                ],
                f"cdp_{self.args.cdp_host}:{self.args.cdp_port}",
            ),
            "webref_db": (
                [sys.executable, "webref/build_webref_curated_db.py", "-o", "webref/out"],
                "rebuild_webref_curated_db",
            ),
            "materials_registry": (
                [sys.executable, "fetchers/build_materials_registry.py", "-o", "fetchers/out"],
                "rebuild_materials_registry",
            ),
            "slot_extractor": (
                [sys.executable, "compiler/html_slot_extractor.py", "-o", "compiler/out"],
                f"extract_slots({self.sources_count} specs)",
            ),
            "jargon_vocab": (
                [sys.executable, "compiler/html_jargon_vocab.py", "-o", "compiler/out"],
                "build_glossary_and_links",
            ),
            "pack_specs_v2": (
                [sys.executable, "db_v2/pack_specs_v2.py", "-o", "db_v2/out"],
                f"pack_db_v2_store({self.sources_count} specs)",
            ),
            "fts_index": (
                [sys.executable, "db_v2/build_fts_index.py", "-o", "db_v2/out"],
                "rebuild_fts5_indexes",
            ),
            "index_wpt": (
                [sys.executable, "fetchers/index_wpt_from_snapshot.py", "-o", "fetchers/out"],
                "index_wpt_to_evidence",
            ),
            "index_mdn": (
                [sys.executable, "fetchers/index_mdn_to_evidence.py", "-o", "fetchers/out"],
                "index_mdn_to_evidence",
            ),
            "html5_tests_db": (
                [sys.executable, "laba_04/build_html5_tests_db.py", "-o", "laba_04/out"],
                "rebuild_html5_oracle_tests_db",
            ),
            "audit_entities": (
                [sys.executable, "laba_02/audit_entities_vs_curated.py", "-o", "laba_02"],
                "audit_entities_vs_curated",
            ),
            "audit_links": (
                [sys.executable, "laba_02/audit_links_and_graph.py", "-o", "laba_02"],
                "audit_links_and_graph",
            ),
        }
        if step == "wpt_snapshot":
            return _resolve_wpt_command(self.args.force_wpt_download, self.args.wpt_timeout, self.logger)
        return static_cmds[step]

    def _execute_single_step(self, step: str, idx: int, total: int) -> Dict[str, Any]:
        st0 = time.perf_counter()
        if step == "browser_specs":
            self.logger.to_both(f"[*] [{idx}/{total}] Шаг '{step}': обновление fetchers/browser_specs.json")
            target = os.path.join(_ROOT_DIR, "fetchers", "browser_specs.json")
            try:
                info = _refresh_browser_specs_file(target, self.args.http_timeout, self.logger)
                return {
                    "step": step,
                    "detail": f"records={info['records_count']} ({info['url']})",
                    "exit_code": 0,
                    "status": "ok",
                    "duration_seconds": round(time.perf_counter() - st0, 2),
                }
            except Exception as exc:
                self.logger.to_both(f"[FAIL-FAST ABORT] Шаг 'browser_specs' упал: {exc}")
                return {
                    "step": step,
                    "detail": str(exc),
                    "exit_code": 1,
                    "status": "failed",
                    "duration_seconds": round(time.perf_counter() - st0, 2),
                }

        if step == "cef_oracle":
            alive, info = _check_cdp_alive(self.args.cdp_host, self.args.cdp_port, self.logger)
            if not alive:
                msg = (
                    f"Chrome/CEF CDP недоступен на {self.args.cdp_host}:{self.args.cdp_port} ({info}). "
                    "Запустите браузер с --remote-debugging-port=9222 или перезапустите с --from-step cef_oracle."
                )
                self.logger.to_both(f"[FAIL-FAST ABORT] {msg}")
                return {
                    "step": step,
                    "detail": msg,
                    "exit_code": 2,
                    "status": "failed",
                    "duration_seconds": round(time.perf_counter() - st0, 2),
                }
            self.logger.to_both(f"    [*] CDP подключён: {info}")

        cmd, detail = self._build_subprocess_cmd(step)
        self.logger.to_both(f"[*] [{idx}/{total}] Шаг '{step}' ({detail}): {' '.join(cmd[1:])}")
        proc = subprocess.run(cmd, cwd=_ROOT_DIR, check=False)
        dur = round(time.perf_counter() - st0, 2)
        rc = int(proc.returncode)
        ok = rc == 0
        if not ok and self.args.continue_on_audit_warn and step in ("audit_entities", "audit_links"):
            self.logger.to_both(f"    -> [WARN] {step} завершился с rc={rc} за {dur}s (продолжаем по флагу)")
            status = "warn"
        elif ok:
            self.logger.to_both(f"    -> [OK] {step} за {dur}s")
            status = "ok"
        else:
            self.logger.to_both(f"[FAIL-FAST ABORT] Шаг '{step}' завершился с exit_code={rc} ({dur}s). Остановка!")
            status = "failed"
        return {
            "step": step,
            "detail": detail,
            "exit_code": rc,
            "status": status,
            "duration_seconds": dur,
        }

    def process(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        total = len(self.planned_steps)
        self.logger.to_both(
            f"[*] Конвейер run_full_fetch | stage={self.args.stage} | specs_in_sources={self.sources_count} | шагов={total}"
        )
        self.logger.to_file(f"Planned steps: {self.planned_steps}")

        results: List[Dict[str, Any]] = []
        failed_step = ""
        failed_rc = 0

        for idx, step in enumerate(self.planned_steps, start=1):
            row = self._execute_single_step(step, idx, total)
            results.append(row)
            if row["status"] == "failed":
                failed_step = step
                failed_rc = int(row["exit_code"])
                break

        total_sec = round(time.perf_counter() - t0, 2)
        passed = sum(1 for r in results if r["status"] in ("ok", "warn"))
        final_status = "ok" if not failed_step else "failed"

        md = self.create_markdown_report(
            f"Оркестратор полного обновления (`stage={self.args.stage}`, `{self.sources_count}` спек)"
        )
        md.h2("1. Сводка")
        md.kv([
            ("Статус", final_status),
            ("Контур (`--stage`)", self.args.stage),
            ("Спецификаций в `sources.json`", str(self.sources_count)),
            ("Шагов выполнено / пройдено", f"{len(results)} / {passed} (из {total})"),
            ("Суммарное время", f"{total_sec}s"),
            ("Упавший шаг", failed_step or "нет"),
        ])
        md.h2("2. Хронология шагов")
        md.table(
            results,
            [
                ("step", "Шаг", "left", None),
                ("status", "Статус", "left", None),
                ("exit_code", "RC", "right", None),
                ("duration_seconds", "Время (с)", "right", "{:.2f}"),
                ("detail", "Детали", "left", None),
            ],
        )
        md_path = md.save()

        self.logger.to_both(
            f"[+] Итог ({self.args.stage}): {passed}/{total} шагов OK за {total_sec}s | Отчёт: {md_path}"
            + (f" | ABORTED on {failed_step} (rc={failed_rc})" if failed_step else "")
        )

        payload: Dict[str, Any] = {
            "status": final_status,
            "stage": self.args.stage,
            "sources_count": self.sources_count,
            "steps_planned_count": total,
            "steps_executed_count": len(results),
            "steps_passed_count": passed,
            "failed_step": failed_step,
            "failed_exit_code": failed_rc,
            "duration_seconds": total_sec,
            "steps": results,
            "steps_count": len(results),
        }
        if failed_step:
            self.logger.to_file(f"FAIL-FAST SUMMARY: {payload}")
            sys.exit(failed_rc if failed_rc > 0 else 1)
        return payload


if __name__ == "__main__":
    RunFullFetchAutomaton().run()
