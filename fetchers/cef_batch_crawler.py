#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CEF_BATCH_CRAWLER (Fail-Fast Automaton, v3.0.0)
Пакетный краулер независимого браузерного Оракула из CEF/Chromium (CDP 9222) по master_downloads.json
"""

import json
import os
import socket
import struct
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
for _cand in (_SCRIPT_DIR, os.path.join(_SCRIPT_DIR, "tools"), os.path.join(_SCRIPT_DIR, "..", "tools")):
    _cand_abs = os.path.abspath(_cand)
    if os.path.isfile(os.path.join(_cand_abs, "base_automaton.py")) and _cand_abs not in sys.path:
        sys.path.insert(0, _cand_abs)
        break

from base_automaton import BaseAutomaton, DualLogger


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    """Гарантированно вычитывает точно n байт из сокета."""
    data = bytearray()
    while len(data) < n:
        packet = sock.recv(n - len(data))
        if not packet:
            return None
        data.extend(packet)
    return bytes(data)


def cdp_get_page_id(host: str, port: int, target_title_filter: Optional[str] = None) -> Optional[str]:
    """Возвращает ID активной вкладки CEF/Chromium по CDP HTTP API."""
    with urllib.request.urlopen(f"http://{host}:{port}/json", timeout=10) as response:
        targets = json.loads(response.read().decode("utf-8"))
    if not targets:
        return None
    target = None
    if target_title_filter:
        target = next((t for t in targets if target_title_filter in t.get("title", "")), None)
    if not target:
        target = next((t for t in targets if t.get("type") == "page"), targets[0])
    return str(target["id"])


def cdp_send_command(
    host: str,
    port: int,
    page_id: str,
    method: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: int = 120,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Отправляет одиночную CDP-команду по WebSocket. Возвращает (result_dict, error_str)."""
    if params is None:
        params = {}
    path = f"/devtools/page/{page_id}"
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        sock.sendall(handshake.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(1024)
            if not chunk:
                break
            resp += chunk

        payload = json.dumps({"id": 1, "method": method, "params": params}).encode("utf-8")
        mask = os.urandom(4)
        plen = len(payload)
        if plen <= 125:
            header = bytes([0x81, 0x80 | plen]) + mask
        elif plen <= 65535:
            header = bytes([0x81, 0x80 | 126, (plen >> 8) & 0xFF, plen & 0xFF]) + mask
        else:
            header = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", plen) + mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(header + masked)

        while True:
            full_payload = bytearray()
            opcode = 0
            while True:
                hdr = _recv_exact(sock, 2)
                if not hdr:
                    return None, f"WebSocket EOF on {method}"
                fin = hdr[0] & 0x80
                if opcode == 0:
                    opcode = hdr[0] & 0x0F
                frame_len = hdr[1] & 0x7F
                if frame_len == 126:
                    ext = _recv_exact(sock, 2)
                    if not ext:
                        return None, f"WebSocket EOF ext16 on {method}"
                    frame_len = struct.unpack("!H", ext)[0]
                elif frame_len == 127:
                    ext = _recv_exact(sock, 8)
                    if not ext:
                        return None, f"WebSocket EOF ext64 on {method}"
                    frame_len = struct.unpack("!Q", ext)[0]
                frame_data = _recv_exact(sock, frame_len)
                if frame_data is None:
                    return None, f"WebSocket EOF body on {method}"
                full_payload.extend(frame_data)
                if fin:
                    break
            if opcode == 0x8:
                return None, f"WebSocket closed by peer on {method}"
            if opcode in (0x9, 0xA):
                continue
            res = json.loads(full_payload.decode("utf-8"))
            if res.get("id") != 1:
                continue
            if "error" in res:
                return None, f"CDP error {method}: {res['error']}"
            return res.get("result"), ""
    except Exception as exc:
        return None, f"CDP socket exception {method}: {exc}"
    finally:
        sock.close()


def _path_to_file_url(abs_path: str) -> str:
    norm = os.path.abspath(abs_path).replace("\\", "/")
    if not norm.startswith("/"):
        norm = "/" + norm
    return "file://" + urllib.parse.quote(norm, safe="/:")


def _wait_for_dom_ready(
    host: str,
    port: int,
    page_id: str,
    expected_basename: str,
    nav_timeout: float = 60.0,
) -> Tuple[bool, str]:
    """Ждёт полной загрузки DOM и появления заголовков h2/h3 после Page.navigate."""
    t0 = time.time()
    check_js = (
        "(() => ({"
        "ready: document.readyState, "
        "href: String(location.href || ''), "
        "headings: document.querySelectorAll('h1,h2,h3,h4,h5,h6').length"
        "}))()"
    )
    last_state = ""
    while (time.time() - t0) < nav_timeout:
        res, err = cdp_send_command(
            host, port, page_id, "Runtime.evaluate",
            {"expression": check_js, "returnByValue": True},
            timeout=30,
        )
        if not err and res and "result" in res and isinstance(res["result"].get("value"), dict):
            val = res["result"]["value"]
            ready = str(val.get("ready") or "")
            href = urllib.parse.unquote(str(val.get("href") or "")).lower()
            h_cnt = int(val.get("headings") or 0)
            last_state = f"ready={ready}, headings={h_cnt}, href={href[-60:]}"
            if ready == "complete" and h_cnt >= 3 and expected_basename.lower() in href:
                time.sleep(0.8)
                return True, last_state
        time.sleep(0.5)
    return False, last_state or "timeout"


JS_EXTRACT_BATCH = r"""
((params) => {
    const chaptersBatch = params.chapters;
    let currentCursor = params.startCursor || 0;

    const allHeadings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6'));

    const headingEntries = allHeadings.map((h, idx) => {
        const secEl = h.closest('section') || h.parentElement;
        const secId = (secEl && secEl.id) ? secEl.id.toLowerCase() : '';
        const hId = h.id ? h.id.toLowerCase() : '';
        const innerIdEl = h.querySelector('[id]');
        const innerId = innerIdEl ? innerIdEl.id.toLowerCase() : '';
        const selfLink = h.querySelector('a.self-link');
        const selfLinkId = (selfLink && selfLink.getAttribute('href')) ? selfLink.getAttribute('href').replace(/^#/, '').toLowerCase() : '';

        const secnoEl = h.querySelector('.secno') || (secEl ? secEl.querySelector('.secno') : null);
        let secno = secnoEl ? secnoEl.innerText.trim() : '';
        secno = secno.replace(/^\s*#?\s*/, '').replace(/\s+$/, '');

        const cleanText = h.innerText.replace(/[\r\n\t]+/g, ' ').trim().toLowerCase();

        const circledMap = {
            '①': '-2', '②': '-3', '③': '-4', '④': '-5',
            '⑤': '-6', '⑥': '-7', '⑦': '-8', '⑧': '-9', '⑨': '-10'
        };

        const rawIds = [hId, innerId, secId, selfLinkId].filter(Boolean);
        const allIds = new Set(rawIds);
        for (const rawId of rawIds) {
            for (const [cChar, suffix] of Object.entries(circledMap)) {
                if (rawId.includes(cChar)) {
                    allIds.add(rawId.replace(new RegExp(cChar, 'g'), suffix));
                }
            }
        }

        return {
            el: h, idx: idx, ids: allIds,
            primaryId: hId || secId || innerId,
            secno: secno, cleanText: cleanText
        };
    });

    const results = [];

    for (let c = 0; c < chaptersBatch.length; c++) {
        const req = chaptersBatch[c];
        const chapterKey = req.chapter_key;
        const rawTargetId = req.semantic_id ? req.semantic_id.trim() : '';
        const targetId = rawTargetId.toLowerCase();
        const altId = chapterKey ? chapterKey.replace(/^sec_/, '').toLowerCase() : '';
        const targetSecno = req.section_number ? req.section_number.trim() : '';
        const targetTitle = req.title ? req.title.replace(/[\r\n\t]+/g, ' ').trim().toLowerCase() : '';

        let startH = null;
        let startIdx = -1;

        for (let i = currentCursor; i < headingEntries.length; i++) {
            const entryIds = headingEntries[i].ids;
            if ((targetId && entryIds.has(targetId)) || (altId && entryIds.has(altId))) {
                startH = headingEntries[i].el;
                startIdx = headingEntries[i].idx;
                currentCursor = i + 1;
                break;
            }
        }

        if (!startH && targetSecno) {
            for (let i = currentCursor; i < headingEntries.length; i++) {
                const entry = headingEntries[i];
                if (entry.secno === targetSecno || entry.secno === targetSecno + '.' || entry.secno.startsWith(targetSecno + ' ')) {
                    startH = entry.el;
                    startIdx = entry.idx;
                    currentCursor = i + 1;
                    break;
                }
            }
        }

        if (!startH && targetTitle) {
            for (let i = currentCursor; i < headingEntries.length; i++) {
                const entry = headingEntries[i];
                if (entry.cleanText === targetTitle || entry.cleanText.endsWith(' ' + targetTitle)) {
                    startH = entry.el;
                    startIdx = entry.idx;
                    currentCursor = i + 1;
                    break;
                }
            }
        }

        if (!startH) {
            const uncircledMap = { '-2': '①', '-3': '②', '-4': '③', '-5': '④', '-6': '⑤' };
            const searchIds = [];
            const addSearchId = (idStr) => {
                if (!idStr || searchIds.includes(idStr)) return;
                searchIds.push(idStr);
                for (const [suf, cChar] of Object.entries(uncircledMap)) {
                    if (idStr.endsWith(suf)) {
                        const circledVariant = idStr.slice(0, -suf.length) + cChar;
                        if (!searchIds.includes(circledVariant)) searchIds.push(circledVariant);
                    }
                }
            };
            if (altId && /-\d+$/.test(altId)) addSearchId(altId);
            if (rawTargetId) addSearchId(rawTargetId);
            if (targetId) addSearchId(targetId);
            if (altId) addSearchId(altId);

            for (const sId of searchIds) {
                const el = document.getElementById(sId) || document.querySelector(`[id="${CSS.escape(sId)}"]`);
                if (el) {
                    let h = el;
                    while (h && !/^H[1-6]$/i.test(h.tagName) && h !== document.body) {
                        const childH = h.querySelector('h1, h2, h3, h4, h5, h6');
                        if (childH) { h = childH; break; }
                        h = h.parentElement;
                    }
                    if (h && /^H[1-6]$/i.test(h.tagName)) {
                        const foundIdx = allHeadings.indexOf(h);
                        if (foundIdx >= 0) {
                            startH = h;
                            startIdx = foundIdx;
                            if (foundIdx >= currentCursor) currentCursor = foundIdx + 1;
                        }
                    } else {
                        startH = el;
                        startIdx = -1;
                    }
                    if (startH) break;
                }
            }

            if (!startH && targetSecno) {
                for (let i = 0; i < headingEntries.length; i++) {
                    const entry = headingEntries[i];
                    if (entry.secno === targetSecno || entry.secno === targetSecno + '.' || entry.secno.startsWith(targetSecno + ' ')) {
                        startH = entry.el;
                        startIdx = entry.idx;
                        if (i >= currentCursor) currentCursor = i + 1;
                        break;
                    }
                }
            }
        }

        if (!startH) {
            results.push({
                chapter_key: chapterKey, section_number: req.section_number,
                semantic_id: req.semantic_id, file_name: req.file_name,
                title: req.title, found: false, text: ""
            });
            continue;
        }

        let endH = null;
        if (startIdx >= 0 && startIdx + 1 < allHeadings.length) {
            endH = allHeadings[startIdx + 1];
        } else if (startH && startIdx === -1) {
            let next = startH.nextElementSibling;
            while (next && !/^H[1-6]$/i.test(next.tagName)) {
                const innerH = next.querySelector('h1, h2, h3, h4, h5, h6');
                if (innerH) { next = innerH; break; }
                next = next.nextElementSibling;
            }
            if (next && /^H[1-6]$/i.test(next.tagName)) endH = next;
        }

        const range = document.createRange();
        range.setStartBefore(startH);
        if (endH) {
            range.setEndBefore(endH);
        } else {
            range.setEndAfter(document.body.lastElementChild);
        }

        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        const text = sel.toString();
        sel.removeAllRanges();

        results.push({
            chapter_key: chapterKey, section_number: req.section_number,
            semantic_id: req.semantic_id, file_name: req.file_name,
            title: req.title, found: true, text: text
        });
    }

    return { results: results, nextCursor: currentCursor };
})
"""


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _crawl_single_spec(
    spec_id: str,
    html_abs: str,
    master_index_abs: str,
    host: str,
    port: int,
    page_id: str,
    batch_size: int,
    nav_timeout: float,
    no_navigate: bool,
    target_chapters: Optional[List[str]],
    logger: DualLogger,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], str]:
    """Снимает независимый браузерный Оракул для одной спецификации, бережно сохраняя метаданные master_index.json."""
    with open(master_index_abs, "r", encoding="utf-8") as f:
        master_doc = json.load(f)

    chapters_dict: Dict[str, Any] = master_doc.get("chapters_by_number") or {}
    if target_chapters:
        tset = set(target_chapters)
        ordered = [(k, v) for k, v in chapters_dict.items() if k in tset or v.get("semantic_id") in tset]
    else:
        ordered = list(chapters_dict.items())

    total_ch = len(ordered)
    if total_ch == 0:
        return {}, [], f"empty_chapters_after_filter for {spec_id}"

    t0 = time.time()
    if not no_navigate:
        file_url = _path_to_file_url(html_abs)
        _nav_res, nav_err = cdp_send_command(host, port, page_id, "Page.navigate", {"url": file_url}, timeout=60)
        if nav_err:
            return {}, [], f"navigate_error: {nav_err}"
        cdp_send_command(host, port, page_id, "Page.bringToFront", timeout=30)
        ok_ready, ready_info = _wait_for_dom_ready(host, port, page_id, os.path.basename(html_abs), nav_timeout=nav_timeout)
        if not ok_ready:
            return {}, [], f"dom_ready_timeout ({nav_timeout}s): {ready_info}"
        logger.to_file(f"[{spec_id}] DOM готов ({time.time() - t0:.2f}s): {ready_info}")

    chapters_dir = os.path.dirname(master_index_abs)
    os.makedirs(chapters_dir, exist_ok=True)

    matched_cnt = 0
    missing_list: List[Dict[str, Any]] = []
    current_cursor = 0

    for off in range(0, total_ch, batch_size):
        chunk = ordered[off : off + batch_size]
        payload = {
            "startCursor": 0 if target_chapters else current_cursor,
            "chapters": [
                {
                    "chapter_key": ck,
                    "section_number": ch.get("section_number", ""),
                    "semantic_id": ch.get("semantic_id", ""),
                    "file_name": ch.get("file_name", f"{ck}.txt"),
                    "title": ch.get("title", ""),
                }
                for ck, ch in chunk
            ],
        }
        js_expr = f"({JS_EXTRACT_BATCH})({json.dumps(payload, ensure_ascii=False)})"
        eval_res, eval_err = cdp_send_command(
            host, port, page_id, "Runtime.evaluate",
            {"expression": js_expr, "returnByValue": True, "awaitPromise": True},
            timeout=120,
        )
        if eval_err or not eval_res or "result" not in eval_res or "value" not in eval_res["result"]:
            return {}, missing_list, f"js_batch_error[{off}..{off + len(chunk)}]: {eval_err or str(eval_res)[:200]}"

        eval_val = eval_res["result"]["value"]
        current_cursor = int(eval_val.get("nextCursor", current_cursor))
        for item in eval_val.get("results") or []:
            ck = str(item["chapter_key"])
            fname = str(item["file_name"])
            raw_text = str(item.get("text") or "")
            found = bool(item.get("found", False))

            if found:
                matched_cnt += 1
            else:
                missing_list.append({
                    "spec_id": spec_id,
                    "chapter_key": ck,
                    "section_number": str(item.get("section_number") or ""),
                    "semantic_id": str(item.get("semantic_id") or ""),
                    "title": str(item.get("title") or ""),
                })

            with open(os.path.join(chapters_dir, fname), "w", encoding="utf-8") as fout:
                fout.write(raw_text)

            entry = chapters_dict.get(ck)
            if isinstance(entry, dict):
                entry["oracle_found"] = found
                entry["lines_count"] = len(raw_text.splitlines())
                entry["char_count"] = len(raw_text)

    total_lines = sum(int(v.get("lines_count") or 0) for v in chapters_dict.values())
    total_chars = sum(int(v.get("char_count") or 0) for v in chapters_dict.values())

    stats = master_doc.setdefault("stats", {})
    if isinstance(stats, dict):
        stats["oracle_crawled_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        stats["oracle_matched_chapters"] = matched_cnt if not target_chapters else sum(
            1 for v in chapters_dict.values() if v.get("oracle_found")
        )
        stats["oracle_missing_chapters"] = len(chapters_dict) - int(stats["oracle_matched_chapters"])
        stats["total_lines"] = total_lines
        stats["total_characters"] = total_chars

    _atomic_write_json(master_index_abs, master_doc)
    parent_mi = os.path.join(os.path.dirname(chapters_dir), "master_index.json")
    _atomic_write_json(parent_mi, master_doc)

    dur = round(time.time() - t0, 2)
    cov_pct = round((matched_cnt / total_ch * 100.0), 2) if total_ch else 0.0
    spec_rec = {
        "spec_id": spec_id,
        "file": os.path.relpath(master_index_abs, _ROOT_DIR).replace("\\", "/"),
        "chapters_total": total_ch,
        "oracle_matched": matched_cnt,
        "oracle_missing": len(missing_list),
        "match_pct": cov_pct,
        "total_lines": total_lines,
        "total_characters": total_chars,
        "duration_seconds": dur,
    }
    return spec_rec, missing_list, ""


def _render_crawler_md(
    host: str,
    port: int,
    rows: List[Dict[str, Any]],
    missing_warnings: List[Dict[str, Any]],
    crawl_errors: List[Dict[str, Any]],
) -> str:
    lines: List[str] = [
        "# Отчёт пакетного CEF-краулера браузерных Оракулов (`cef_batch_crawler`)",
        "",
        f"- **CDP endpoint:** `{host}:{port}`",
        f"- **Обработано спецификаций:** `{len(rows)}`",
        f"- **Ошибок прогона:** `{len(crawl_errors)}`",
        f"- **Ненайденных глав:** `{len(missing_warnings)}`",
        "",
        "| Spec ID | Глав | Извлечено | Пропущено | Покрытие % | Строк | Символов | Время (с) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| `{r['spec_id']}` | {r['chapters_total']} | **{r['oracle_matched']}** | {r['oracle_missing']} | "
            f"{r['match_pct']:.2f}% | {r['total_lines']:,} | {r['total_characters']:,} | {r['duration_seconds']:.2f} |"
        )
    if crawl_errors:
        lines.extend(["", "## Ошибки краулинга", ""])
        for e in crawl_errors:
            lines.append(f"- `{e['spec_id']}`: {e['error']}")
    if missing_warnings:
        lines.extend(["", "## Ненайденные в DOM главы", ""])
        for m in missing_warnings:
            lines.append(f"- `{m['spec_id']}` `[{m['chapter_key']}]` `{m['section_number']}` `#{m['semantic_id']}` — {m['title']}")
    return "\n".join(lines) + "\n"


class CefBatchCrawler(BaseAutomaton):
    NAME = "cef_batch_crawler"
    DESCRIPTION = "Пакетный краулер независимого браузерного Оракула из CEF/Chromium (CDP 9222) по master_downloads.json"
    VERSION = "3.0.0"

    def setup_args(self) -> None:
        """Регистрация специфичных CLI параметров."""
        self.parser.add_argument(
            "--manifest",
            default=os.path.join(_SCRIPT_DIR, "downloads", "master_downloads.json"),
            help="Путь к локальному master_downloads.json (по умолчанию fetchers/downloads/master_downloads.json)",
        )
        self.parser.add_argument("--host", default="127.0.0.1", help="Хост CEF/Chromium CDP (по умолчанию 127.0.0.1)")
        self.parser.add_argument("--port", type=int, default=9222, help="Порт CEF/Chromium CDP (по умолчанию 9222)")
        self.parser.add_argument("--specs", default="", help="Фильтр spec_id через запятую (по умолчанию все 10)")
        self.parser.add_argument("--chapters", default="", help="Точечный фильтр глав через запятую (для 1 спеки)")
        self.parser.add_argument("--batch-size", type=int, default=50, help="Глав за один CDP JS-вызов (по умолчанию 50)")
        self.parser.add_argument("--nav-timeout", type=float, default=60.0, help="Таймаут ожидания DOM ready в секундах")
        self.parser.add_argument("--no-navigate", action="store_true", help="Не перезагружать вкладку CEF (для одиночной спеки)")
        self.parser.add_argument(
            "--skip-existing",
            action="store_true",
            help="Пропускать спецификации, для которых уже есть oracle_crawled_at в master_index.json",
        )

    def validate_inputs(self) -> None:
        """Fail-Fast верификация путей (<50 мс)."""
        self.manifest_path = self.fail_fast_file(self.args.manifest, "master_downloads.json")
        self.md_path = self.register_custom_artifact("md", ".md")

    def process(self) -> Dict[str, Any]:
        """Пакетный сбор независимых браузерных Оракулов для всех выбранных спецификаций через CEF CDP."""
        with open(self.manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        specs_dict = manifest.get("specs") or {}
        if not isinstance(specs_dict, dict) or not specs_dict:
            self._abort(f"В {self.manifest_path} отсутствует непустой словарь 'specs'.")

        spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()} if self.args.specs else set()
        target_ids = [sid for sid in sorted(specs_dict.keys()) if (not spec_filter or sid in spec_filter)]
        if not target_ids:
            self._abort(f"По фильтру --specs='{self.args.specs}' не найдено спецификаций.")

        target_chapters = [c.strip() for c in self.args.chapters.split(",") if c.strip()] if self.args.chapters else None

        try:
            page_id = cdp_get_page_id(self.args.host, self.args.port)
        except Exception as exc:
            self._abort(
                f"Не удалось подключиться к CEF/Chromium CDP на http://{self.args.host}:{self.args.port}/json: {exc}. "
                f"Убедитесь, что CEF/Chrome запущен с флагом --remote-debugging-port={self.args.port}."
            )
        if not page_id:
            self._abort(f"На CDP {self.args.host}:{self.args.port} не найдено ни одной открытой вкладки (page).")

        self.logger.to_both(
            f"[*] Подключено к CEF CDP ({self.args.host}:{self.args.port}, page={page_id[:12]}...) | "
            f"Спецификаций: {len(target_ids)} | batch={self.args.batch_size}"
        )

        specs_summary: List[Dict[str, Any]] = []
        missing_warnings: List[Dict[str, Any]] = []
        crawl_errors: List[Dict[str, Any]] = []
        skipped_specs = 0

        for sid in target_ids:
            info = specs_dict[sid]
            paths = info.get("paths") or {}
            html_rel = str(paths.get("html_file") or "")
            mi_rel = str(paths.get("oracle_index") or f"fetchers/oracles/{sid}/chapters/master_index.json")

            html_abs = html_rel if os.path.isabs(html_rel) else os.path.join(_ROOT_DIR, html_rel)
            mi_abs = mi_rel if os.path.isabs(mi_rel) else os.path.join(_ROOT_DIR, mi_rel)

            if not os.path.isfile(html_abs):
                crawl_errors.append({"spec_id": sid, "error": f"missing_html_file: {html_rel}"})
                self.logger.to_both(f"  [!] {sid}: отсутствует HTML {html_rel}")
                continue
            if not os.path.isfile(mi_abs):
                crawl_errors.append({"spec_id": sid, "error": f"missing_master_index: {mi_rel} (сначала запустите spec_chapter_aligner.py)"})
                self.logger.to_both(f"  [!] {sid}: отсутствует {mi_rel}")
                continue

            if self.args.skip_existing and not target_chapters:
                with open(mi_abs, "r", encoding="utf-8") as fchk:
                    chk_doc = json.load(fchk)
                chk_stats = chk_doc.get("stats") or {}
                if chk_stats.get("oracle_crawled_at") and int(chk_stats.get("oracle_missing_chapters", 1)) == 0:
                    skipped_specs += 1
                    self.logger.to_both(f"  [SKIP] {sid:<18} — уже снят ({chk_stats['oracle_crawled_at']})")
                    continue

            self.logger.to_both(f"  [->] {sid:<18} | загрузка и сбор глав через CEF...")
            rec, miss, err = _crawl_single_spec(
                spec_id=sid,
                html_abs=html_abs,
                master_index_abs=mi_abs,
                host=self.args.host,
                port=self.args.port,
                page_id=page_id,
                batch_size=self.args.batch_size,
                nav_timeout=self.args.nav_timeout,
                no_navigate=bool(self.args.no_navigate and len(target_ids) == 1),
                target_chapters=target_chapters,
                logger=self.logger,
            )
            if err:
                crawl_errors.append({"spec_id": sid, "error": err})
                self.logger.to_both(f"  [ERR] {sid:<18} | {err}")
                continue

            specs_summary.append(rec)
            missing_warnings.extend(miss)
            self.logger.to_both(
                f"  [OK]  {sid:<18} | {rec['oracle_matched']}/{rec['chapters_total']} ({rec['match_pct']:.1f}%) | "
                f"miss={rec['oracle_missing']} | chars={rec['total_characters']:,} | {rec['duration_seconds']:.2f}s"
            )

        md_text = _render_crawler_md(self.args.host, self.args.port, specs_summary, missing_warnings, crawl_errors)
        with open(self.md_path, "w", encoding="utf-8") as fmd:
            fmd.write(md_text)

        if crawl_errors:
            final_status = "completed_with_errors"
        elif missing_warnings:
            final_status = "completed_with_warnings"
        else:
            final_status = "ok"

        tot_ch = sum(r["chapters_total"] for r in specs_summary)
        tot_ok = sum(r["oracle_matched"] for r in specs_summary)
        self.logger.to_both(
            f"[+] Итог ({final_status}): specs={len(specs_summary)} (skip={skipped_specs}) | "
            f"глав={tot_ok}/{tot_ch} | miss={len(missing_warnings)} | err={len(crawl_errors)}"
        )
        self.logger.to_both(f"[+] Полный MD-отчёт: {self.md_path}")

        return {
            "status": final_status,
            "source_file": os.path.relpath(self.manifest_path, _ROOT_DIR).replace("\\", "/"),
            "file": os.path.relpath(self.md_path, _ROOT_DIR).replace("\\", "/"),
            "cdp_host": self.args.host,
            "cdp_port": self.args.port,
            "skipped_specs": skipped_specs,
            "specs_summary_count": len(specs_summary),
            "specs_summary": specs_summary,
            "missing_chapters_warnings_count": len(missing_warnings),
            "missing_chapters_warnings": missing_warnings,
            "crawl_errors_count": len(crawl_errors),
            "crawl_errors": crawl_errors,
        }


if __name__ == "__main__":
    CefBatchCrawler().run()
