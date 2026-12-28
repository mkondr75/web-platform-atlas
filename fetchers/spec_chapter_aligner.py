#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SPEC_CHAPTER_ALIGNER (Fail-Fast Automaton)
HTML-first побайтный выравниватель глав .wattsi/.bs <-> compiled HTML (монотонный forward-курсор, без багов Wattsi и без CEF)
"""

import bisect
import html
import json
import os
import re
import sys
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))
for _cand in (_SCRIPT_DIR, os.path.join(_SCRIPT_DIR, "tools"), os.path.join(_SCRIPT_DIR, "..", "tools")):
    _cand_abs = os.path.abspath(_cand)
    if os.path.isfile(os.path.join(_cand_abs, "base_automaton.py")) and _cand_abs not in sys.path:
        sys.path.insert(0, _cand_abs)
        break

from base_automaton import BaseAutomaton

DEFAULT_MAX_ATTRS_BYTES: int = 2000
DEFAULT_MAX_BODY_BYTES: int = 2000
DEFAULT_MAX_CODE_BYTES: int = 200000

BLOCK_BOUNDARIES: Tuple[bytes, ...] = (
    b"</div>", b"</p>", b"</section>", b"</article>", b"</table>", b"</pre>",
    b"<section", b"<div", b"<p", b"<table",
)
CIRCLED_MAP: Dict[str, str] = {
    "①": "-2", "②": "-3", "③": "-4", "④": "-5", "⑤": "-6",
    "⑥": "-7", "⑦": "-8", "⑧": "-9", "⑨": "-10",
}
MD_ATX_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
MD_ID_SUFFIX_RE = re.compile(r"\s*\{#([^}\s]+)\}\s*$")
INLINE_ID_RE = re.compile(rb'\bid\s*=\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s>]+))', re.IGNORECASE)
SELF_LINK_RE = re.compile(rb'class\s*=\s*["\']?[^"\'>]*self-link[^"\'>]*["\']?[^>]*href\s*=\s*["\']#([^"\']+)["\']', re.IGNORECASE)
NORM_TITLE_RE = re.compile(r"[^a-z0-9а-яё]+", re.IGNORECASE)


def _norm_id(raw_id: str) -> str:
    s = (raw_id or "").strip().lower()
    for c_ch, suf in CIRCLED_MAP.items():
        if c_ch in s:
            s = s.replace(c_ch, suf)
    return s


def _norm_title(title: str) -> str:
    t = html.unescape(title or "").strip().lower()
    t = NORM_TITLE_RE.sub(" ", t).strip()
    return t


def _parse_id_from_attrs_and_body(raw_attrs: bytes, raw_body: bytes) -> str:
    """Извлекает id сначала из атрибутов <hX>, затем из вложенного <dfn/span id=...> или a.self-link."""
    m = INLINE_ID_RE.search(raw_attrs)
    if m:
        val = m.group(1) or m.group(2) or m.group(3) or b""
        s = val.decode("utf-8", errors="replace").strip()
        if s:
            return s
    m2 = SELF_LINK_RE.search(raw_body)
    if m2:
        s = m2.group(1).decode("utf-8", errors="replace").strip()
        if s:
            return s
    m3 = INLINE_ID_RE.search(raw_body)
    if m3:
        val = m3.group(1) or m3.group(2) or m3.group(3) or b""
        s = val.decode("utf-8", errors="replace").strip()
        if s:
            return s
    return ""


def _clean_title_bytes(raw_body: bytes) -> Tuple[str, str, str]:
    """Очищает тело заголовка от вложенных тегов, извлекает номер секции и чистый заголовок."""
    out_chars: List[int] = []
    in_tag = False
    n = len(raw_body)
    idx = 0
    while idx < n:
        b = raw_body[idx]
        if not in_tag and b == 60 and (idx + 1 < n and raw_body[idx + 1] == 60):
            end_dbl = raw_body.find(b">>", idx + 2)
            if end_dbl != -1:
                out_chars.append(60)
                out_chars.extend(raw_body[idx + 2 : end_dbl])
                out_chars.append(62)
                idx = end_dbl + 2
                continue
        if b == 60:
            in_tag = True
        elif b == 62 and in_tag:
            in_tag = False
        elif not in_tag:
            out_chars.append(b)
        idx += 1

    raw_text = html.unescape(bytes(out_chars).decode("utf-8", errors="replace")).strip()
    norm_text = " ".join(raw_text.split())
    sec_num = ""
    title_clean = norm_text

    if norm_text:
        first_token = norm_text.split(" ")[0]
        valid_num = True
        has_digit = False
        for ch in first_token:
            if ch.isdigit():
                has_digit = True
            elif ch != ".":
                if not (len(first_token) > 1 and first_token[0].isupper() and ch == "."):
                    valid_num = False
                    break
        if valid_num and (has_digit or (len(first_token) == 1 and first_token[0].isupper())):
            sec_num = first_token.rstrip(".")
            title_clean = norm_text[len(first_token) :].strip()

    return sec_num, title_clean, norm_text


def run_heading_fsm(
    file_bytes: bytes,
    source_label: str,
    max_attrs_bytes: int = DEFAULT_MAX_ATTRS_BYTES,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    max_code_bytes: int = DEFAULT_MAX_CODE_BYTES,
) -> Dict[str, Any]:
    """Побайтный потоковый FSM для извлечения заголовков <h1..h6> вне <!-- --> и <pre>/<code>."""
    total_len = len(file_bytes)
    chapters: List[Dict[str, Any]] = []
    code_samples: List[Dict[str, Any]] = []
    aborts: List[Dict[str, Any]] = []

    def record_abort(pos: int, code: str, state_name: str, span_bytes: bytes) -> None:
        ctx = span_bytes[:40].decode("utf-8", errors="replace").replace("\n", "\\n").replace("\r", "")
        aborts.append({"pos": pos, "code": code, "state": state_name, "context": ctx})

    S_DATA, S_TAG_START, S_TAG_NAME, S_TAG_ATTRS, S_GENERIC_ATTRS, S_HEADING_BODY = 0, 1, 2, 3, 4, 5
    state = S_DATA
    h_level = h_start_pos = h_open_end_pos = h_attrs_start_pos = h_body_start_pos = 0
    h_start_line = 1
    quote_char: Optional[int] = None
    is_escaped = False
    code_depth = code_start_pos = 0
    pending_code_open = pending_code_close = False
    tag_name_buf = bytearray()
    is_closing_tag = False
    line_no = 1
    i = 0

    while i < total_len:
        b = file_bytes[i]
        if code_depth > 0 and (i - code_start_pos) > max_code_bytes:
            record_abort(i, "ABORT_CODE_BLOCK_FUSE_EXCEEDED", "CODE_BLOCK_ACTIVE", file_bytes[code_start_pos : code_start_pos + 30])
            code_depth = 0

        if state == S_DATA and b == 60 and file_bytes.startswith(b"<!--", i):
            close_c = file_bytes.find(b"-->", i + 4)
            if close_c != -1:
                line_no += file_bytes.count(b"\n", i, close_c + 3)
                i = close_c + 3
                continue

        if state == S_DATA:
            if b == 60:
                state = S_TAG_START
                tag_name_buf.clear()
                is_closing_tag = False
        elif state == S_TAG_START:
            if b == 47:  # '/'
                is_closing_tag = True
                state = S_TAG_NAME
            elif (97 <= b <= 122) or (65 <= b <= 90) or b == 33:
                tag_name_buf.append(b)
                state = S_TAG_NAME
            else:
                state = S_DATA
        elif state == S_TAG_NAME:
            if (97 <= b <= 122) or (65 <= b <= 90) or (48 <= b <= 57) or b == 45:
                tag_name_buf.append(b)
            elif b in (32, 9, 13, 10):
                name_bytes = bytes(tag_name_buf).lower()
                is_heading = (not is_closing_tag) and len(name_bytes) == 2 and name_bytes[0] == 104 and (49 <= name_bytes[1] <= 54)
                is_code = name_bytes in (b"pre", b"code")
                quote_char = None
                is_escaped = False
                h_attrs_start_pos = i
                if is_heading:
                    h_level = int(name_bytes[1:2])
                    h_start_pos = i - len(name_bytes) - 1
                    h_start_line = line_no
                    state = S_TAG_ATTRS
                else:
                    state = S_GENERIC_ATTRS
                    pending_code_open = is_code and (not is_closing_tag)
                    pending_code_close = is_code and is_closing_tag
                    if pending_code_open and code_depth == 0:
                        code_start_pos = i - len(name_bytes) - 1
            elif b == 62:  # '>'
                name_bytes = bytes(tag_name_buf).lower()
                is_heading = (not is_closing_tag) and len(name_bytes) == 2 and name_bytes[0] == 104 and (49 <= name_bytes[1] <= 54)
                is_code = name_bytes in (b"pre", b"code")
                state = S_DATA
                if is_closing_tag:
                    if is_code and code_depth > 0:
                        code_depth -= 1
                elif is_heading:
                    h_level = int(name_bytes[1:2])
                    h_start_pos = i - len(name_bytes) - 1
                    h_start_line = line_no
                    h_open_end_pos = i + 1
                    h_body_start_pos = i + 1
                    h_attrs_start_pos = i
                    state = S_HEADING_BODY
                elif is_code:
                    if code_depth == 0:
                        code_start_pos = i - len(name_bytes) - 1
                    code_depth += 1
            else:
                state = S_DATA
        elif state == S_TAG_ATTRS:
            if (i - h_attrs_start_pos) > max_attrs_bytes:
                record_abort(i, "ABORT_ATTRS_LEN_EXCEEDED", "S_TAG_ATTRS", file_bytes[h_attrs_start_pos : h_attrs_start_pos + 30])
                state = S_DATA
                quote_char = None
                h_level = 0
                if b == 10:
                    line_no += 1
                i += 1
                continue
            if quote_char is None:
                if b in (34, 39):
                    quote_char = b
                    is_escaped = False
                elif b == 62:
                    h_open_end_pos = i + 1
                    h_body_start_pos = i + 1
                    state = S_HEADING_BODY
                elif b == 60:
                    record_abort(i, "ABORT_UNEXPECTED_TAG_OPEN", "S_TAG_ATTRS", file_bytes[i : i + 30])
                    state = S_TAG_START
                    tag_name_buf.clear()
                    is_closing_tag = False
                    quote_char = None
                    h_level = 0
            else:
                if is_escaped:
                    is_escaped = False
                elif b == 92:
                    is_escaped = True
                elif b == quote_char:
                    quote_char = None
        elif state == S_GENERIC_ATTRS:
            if quote_char is None:
                if b in (34, 39):
                    quote_char = b
                    is_escaped = False
                elif b == 62:
                    if pending_code_open:
                        code_depth += 1
                        pending_code_open = False
                    elif pending_code_close:
                        if code_depth > 0:
                            code_depth -= 1
                        pending_code_close = False
                    state = S_DATA
                elif b == 60:
                    state = S_TAG_START
                    tag_name_buf.clear()
                    is_closing_tag = False
                    pending_code_open = False
                    pending_code_close = False
            else:
                if is_escaped:
                    is_escaped = False
                elif b == 92:
                    is_escaped = True
                elif b == quote_char:
                    quote_char = None
        elif state == S_HEADING_BODY:
            if (i - h_body_start_pos) > max_body_bytes:
                record_abort(i, "ABORT_BODY_LEN_EXCEEDED", "S_HEADING_BODY", file_bytes[h_body_start_pos : h_body_start_pos + 30])
                state = S_DATA
                h_level = 0
                if b == 10:
                    line_no += 1
                i += 1
                continue
            if b == 60:
                if file_bytes.startswith(b"<<", i):
                    end_dbl = file_bytes.find(b">>", i + 2, min(total_len, i + 256))
                    if end_dbl != -1:
                        line_no += file_bytes.count(b"\n", i, end_dbl + 2)
                        i = end_dbl + 2
                        continue

                matched_block = False
                for boundary in BLOCK_BOUNDARIES:
                    if file_bytes.startswith(boundary, i):
                        record_abort(i, f"ABORT_BLOCK_BOUNDARY_HIT:{boundary.decode('ascii', errors='ignore')}", "S_HEADING_BODY", boundary)
                        state = S_DATA
                        h_level = 0
                        matched_block = True
                        break
                if matched_block:
                    i += 1
                    continue

                # Коллизия только с реальным новым тегом заголовка <h1..h6> (не <hr>/<head>)
                if (i + 3 < total_len) and file_bytes[i + 1] in (104, 72) and (49 <= file_bytes[i + 2] <= 54) and file_bytes[i + 3] in (32, 9, 13, 10, 62):
                    record_abort(i, "ABORT_NEW_HEADING_COLLISION", "S_HEADING_BODY", file_bytes[i : i + 15])
                    state = S_DATA
                    h_level = 0
                    i += 1
                    continue

                t_close_l = f"</h{h_level}>".encode("ascii")
                t_close_u = f"</H{h_level}>".encode("ascii")
                if file_bytes.startswith(t_close_l, i) or file_bytes.startswith(t_close_u, i):
                    close_len = len(t_close_l)
                    h_close_end = i + close_len
                    raw_attrs = file_bytes[h_attrs_start_pos : max(h_attrs_start_pos, h_open_end_pos - 1)]
                    raw_body = file_bytes[h_body_start_pos:i]
                    sect_id = _parse_id_from_attrs_and_body(raw_attrs, raw_body)
                    sec_num, title_clean, raw_text = _clean_title_bytes(raw_body)
                    is_w_dev = b"w-dev" in raw_attrs.lower()

                    line_no += file_bytes.count(b"\n", i, h_close_end)
                    rec = {
                        "source": source_label,
                        "tag": f"h{h_level}",
                        "level": h_level,
                        "raw_byte_start": h_start_pos,
                        "raw_byte_header_end": h_close_end,
                        "byte_end": total_len,
                        "line_start": h_start_line,
                        "line_end": h_start_line,
                        "section_number": sec_num,
                        "semantic_id": sect_id,
                        "title": title_clean,
                        "raw_text": raw_text,
                        "is_w_dev": is_w_dev,
                    }
                    if code_depth > 0:
                        code_samples.append(rec)
                    else:
                        chapters.append(rec)
                    state = S_DATA
                    h_level = 0
                    i = h_close_end
                    continue

        if b == 10:
            line_no += 1
        i += 1

    total_lines = line_no
    for idx in range(len(chapters)):
        if idx + 1 < len(chapters):
            chapters[idx]["line_end"] = max(chapters[idx]["line_start"], chapters[idx + 1]["line_start"] - 1)
            chapters[idx]["byte_end"] = chapters[idx + 1]["raw_byte_start"]
        else:
            chapters[idx]["line_end"] = max(chapters[idx]["line_start"], total_lines)
            chapters[idx]["byte_end"] = total_len

    return {
        "source": source_label,
        "total_bytes": total_len,
        "total_lines": total_lines,
        "chapters": chapters,
        "code_samples": code_samples,
        "aborts": aborts,
    }


def extract_bikeshed_markdown_headings(file_bytes: bytes, source_label: str) -> List[Dict[str, Any]]:
    """Извлекает Markdown-заголовки Bikeshed (ATX #..###### и Setext ====/----) вне <pre>/<!-- -->."""
    raw_lines = file_bytes.splitlines(keepends=True)
    headings: List[Dict[str, Any]] = []
    in_pre = False
    in_comment = False
    byte_off = 0
    prev_line_str = ""
    prev_line_no = 0
    prev_byte_off = 0

    for ln_no, raw_b in enumerate(raw_lines, start=1):
        line_str = raw_b.decode("utf-8", errors="replace")
        low = line_str.lower()
        st = line_str.strip()

        if "<!--" in low and "-->" not in low:
            in_comment = True
        if in_comment:
            if "-->" in low:
                in_comment = False
            prev_line_str = ""
            byte_off += len(raw_b)
            continue

        if "<pre" in low and "</pre>" not in low:
            in_pre = True
        if in_pre:
            if "</pre>" in low:
                in_pre = False
            prev_line_str = ""
            byte_off += len(raw_b)
            continue

        # 1. ATX-заголовки: ## Title {#id}
        m_atx = MD_ATX_RE.match(st)
        if m_atx:
            lvl = len(m_atx.group(1))
            body = m_atx.group(2).rstrip("#").strip()
            sid = ""
            m_id = MD_ID_SUFFIX_RE.search(body)
            if m_id:
                sid = m_id.group(1).strip()
                body = body[: m_id.start()].strip()
            sec_num, title_clean, raw_txt = _clean_title_bytes(body.encode("utf-8"))
            headings.append({
                "source": source_label, "tag": f"h{lvl}", "level": lvl,
                "raw_byte_start": byte_off, "raw_byte_header_end": byte_off + len(raw_b),
                "byte_end": len(file_bytes), "line_start": ln_no, "line_end": ln_no,
                "section_number": sec_num, "semantic_id": sid, "title": title_clean,
                "raw_text": raw_txt, "is_w_dev": False,
            })
            prev_line_str = ""
            byte_off += len(raw_b)
            continue

        # 2. Setext-заголовки: Title \n ===== / -----
        if prev_line_str and len(st) >= 3 and (set(st) == {"="} or set(st) == {"-"}) and not prev_line_str.startswith("<"):
            lvl = 2 if st[0] == "=" else 3
            body = prev_line_str
            sid = ""
            m_id = MD_ID_SUFFIX_RE.search(body)
            if m_id:
                sid = m_id.group(1).strip()
                body = body[: m_id.start()].strip()
            sec_num, title_clean, raw_txt = _clean_title_bytes(body.encode("utf-8"))
            headings.append({
                "source": source_label, "tag": f"h{lvl}", "level": lvl,
                "raw_byte_start": prev_byte_off, "raw_byte_header_end": byte_off + len(raw_b),
                "byte_end": len(file_bytes), "line_start": prev_line_no, "line_end": prev_line_no,
                "section_number": sec_num, "semantic_id": sid, "title": title_clean,
                "raw_text": raw_txt, "is_w_dev": False,
            })
            prev_line_str = ""
            byte_off += len(raw_b)
            continue

        prev_line_str = st
        prev_line_no = ln_no
        prev_byte_off = byte_off
        byte_off += len(raw_b)

    total_lines = len(raw_lines)
    for idx in range(len(headings)):
        if idx + 1 < len(headings):
            headings[idx]["line_end"] = max(headings[idx]["line_start"], headings[idx + 1]["line_start"] - 1)
            headings[idx]["byte_end"] = headings[idx + 1]["raw_byte_start"]
        else:
            headings[idx]["line_end"] = max(headings[idx]["line_start"], total_lines)
            headings[idx]["byte_end"] = len(file_bytes)
    return headings


def _lis_pairs(pairs: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Возвращает наибольшую строго возрастающую подпоследовательность по src_idx (гарантирует монотонность якорей)."""
    if not pairs:
        return []
    tails: List[int] = []
    tail_indices: List[int] = []
    prev_idx = [-1] * len(pairs)

    for i, (_hi, si) in enumerate(pairs):
        pos = bisect.bisect_left(tails, si)
        if pos == len(tails):
            tails.append(si)
            tail_indices.append(i)
        else:
            tails[pos] = si
            tail_indices[pos] = i
        if pos > 0:
            prev_idx[i] = tail_indices[pos - 1]

    res: List[Tuple[int, int]] = []
    cur = tail_indices[-1]
    while cur != -1:
        res.append(pairs[cur])
        cur = prev_idx[cur]
    res.reverse()
    return res


def align_html_to_source(
    html_chapters_raw: List[Dict[str, Any]],
    src_chapters: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    HTML-first двухпроходное монотонное выравнивание глав:
      1) Отсекаем верхние мета-заголовки HTML до первой нумерованной секции.
      2) Проход 1: фиксируем строго монотонные уникальные ID-якоря (LIS) — разбиваем на замкнутые окна.
      3) Проход 2: внутри каждого окна [lo_src..hi_src] идём монотонным forward-курсором по id / (level, title) / title.
    """
    first_num_idx = -1
    for idx, ch in enumerate(html_chapters_raw):
        sn = str(ch.get("section_number") or "").strip()
        if sn and sn[0].isdigit():
            first_num_idx = idx
            break
    top_meta_ignored = first_num_idx if first_num_idx > 0 else 0
    html_chs = html_chapters_raw[first_num_idx:] if first_num_idx > 0 else list(html_chapters_raw)

    # Нормализация ключей
    h_ids = [_norm_id(c.get("semantic_id", "")) for c in html_chs]
    h_titles = [_norm_title(c.get("title", "")) for c in html_chs]
    s_ids = [_norm_id(c.get("semantic_id", "")) for c in src_chapters]
    s_titles = [_norm_title(c.get("title", "")) for c in src_chapters]

    h_id_freq = Counter(x for x in h_ids if x)
    s_id_freq = Counter(x for x in s_ids if x)
    s_unique_id_pos = {sid: si for si, sid in enumerate(s_ids) if sid and s_id_freq[sid] == 1}

    # Проход 1: уникальные ID-якоря + LIS по src_idx
    raw_anchor_pairs: List[Tuple[int, int]] = []
    for hi, hid in enumerate(h_ids):
        if hid and h_id_freq[hid] == 1 and hid in s_unique_id_pos:
            raw_anchor_pairs.append((hi, s_unique_id_pos[hid]))
    anchors = _lis_pairs(raw_anchor_pairs)

    matched_map: Dict[int, Tuple[int, str]] = {hi: (si, "anchor_unique_id") for hi, si in anchors}

    # Проход 2: окна между якорями [h_lo..h_hi) <-> [s_lo..s_hi)
    windows: List[Tuple[int, int, int, int]] = []
    prev_h, prev_s = -1, -1
    for ah, asrc in anchors:
        windows.append((prev_h + 1, ah, prev_s + 1, asrc))
        prev_h, prev_s = ah, asrc
    windows.append((prev_h + 1, len(html_chs), prev_s + 1, len(src_chapters)))

    for h_lo, h_hi, s_lo, s_hi in windows:
        if h_lo >= h_hi or s_lo >= s_hi:
            continue
        s_cursor = s_lo
        for hi in range(h_lo, h_hi):
            if hi in matched_map:
                continue
            hid = h_ids[hi]
            htitle = h_titles[hi]
            hlevel = int(html_chs[hi].get("level") or 2)
            found_si = -1
            method = ""

            # 2.1: совпадение id в окне
            if hid:
                for si in range(s_cursor, s_hi):
                    if s_ids[si] == hid:
                        found_si, method = si, "window_id"
                        break
            # 2.2: совпадение (level, title) в окне
            if found_si == -1 and htitle:
                for si in range(s_cursor, s_hi):
                    if s_titles[si] == htitle and int(src_chapters[si].get("level") or 2) == hlevel:
                        found_si, method = si, "window_level_title"
                        break
            # 2.3: совпадение title (любой level — Wattsi может сдвигать h4->h5)
            if found_si == -1 and htitle:
                for si in range(s_cursor, s_hi):
                    if s_titles[si] == htitle:
                        found_si, method = si, "window_title"
                        break
            # 2.4: мягкий префикс title (если len >= 10)
            if found_si == -1 and len(htitle) >= 10:
                cands = [
                    si for si in range(s_cursor, s_hi)
                    if s_titles[si] and (s_titles[si].startswith(htitle) or htitle.startswith(s_titles[si]))
                ]
                if len(cands) == 1:
                    found_si, method = cands[0], "window_title_prefix"

            if found_si != -1:
                matched_map[hi] = (found_si, method)
                s_cursor = found_si + 1

    # Проверка строгой монотонности
    monotonicity_errors = 0
    last_si = -1
    for hi in range(len(html_chs)):
        if hi in matched_map:
            si = matched_map[hi][0]
            if si <= last_si:
                monotonicity_errors += 1
            last_si = si

    method_hist: Counter = Counter()
    chapters_by_number: Dict[str, Dict[str, Any]] = {}
    unmatched_titles: List[str] = []

    for idx, hch in enumerate(html_chs, start=1):
        key = f"{idx:04d}"
        sid = str(hch.get("semantic_id") or "").strip()
        title = str(hch.get("title") or "")
        slug = sid or f"sec_{idx}"
        safe_slug = "".join(c if (c.isalnum() or c in "-_") else "_" for c in slug).strip("_") or f"sec_{idx}"

        m_info = matched_map.get(idx - 1)
        if m_info is not None:
            si, meth = m_info
            sch = src_chapters[si]
            method_hist[meth] += 1
            bs_ls = int(sch.get("line_start") or 0)
            bs_le = int(sch.get("line_end") or 0)
            src_bs = int(sch.get("raw_byte_start") or 0)
            src_be = int(sch.get("byte_end") or 0)
        else:
            meth = "html_only"
            method_hist[meth] += 1
            bs_ls = bs_le = src_bs = src_be = 0
            unmatched_titles.append(f"[{key}] {hch.get('section_number', '')} {title} (#{sid})")

        chapters_by_number[key] = {
            "section_number": str(hch.get("section_number") or ""),
            "semantic_id": sid,
            "section_idx": idx,
            "line_start": int(hch.get("line_start") or 0),
            "line_end": int(hch.get("line_end") or 0),
            "html_line_start": int(hch.get("line_start") or 0),
            "html_line_end": int(hch.get("line_end") or 0),
            "html_byte_start": int(hch.get("raw_byte_start") or 0),
            "html_byte_end": int(hch.get("byte_end") or 0),
            "bs_line_start": bs_ls,
            "bs_line_end": bs_le,
            "src_byte_start": src_bs,
            "src_byte_end": src_be,
            "match_method": meth,
            "title": title,
            "file_name": f"{key}_{safe_slug}.txt",
            "raw_text": str(hch.get("raw_text") or title),
            "tag": str(hch.get("tag") or "h2"),
            "level": int(hch.get("level") or 2),
        }

    matched_cnt = len(matched_map)
    total_cnt = len(html_chs)
    cov_pct = round((matched_cnt / total_cnt * 100.0), 2) if total_cnt else 0.0
    stats = {
        "source_mode": "html_first_monotonic",
        "total_chapters": total_cnt,
        "matched_source_chapters": matched_cnt,
        "html_only_chapters": total_cnt - matched_cnt,
        "source_match_pct": cov_pct,
        "top_meta_headers_ignored": top_meta_ignored,
        "monotonicity_errors": monotonicity_errors,
        "method_breakdown": dict(method_hist),
    }
    master_doc = {
        "stats": stats,
        "chapters_by_number": chapters_by_number,
    }
    diag = {
        "unmatched_titles": unmatched_titles,
        "anchors_count": len(anchors),
    }
    return master_doc, diag


def _render_aligner_md(
    manifest_rel: str,
    rows: List[Dict[str, Any]],
    unmatched_details: List[Dict[str, Any]],
) -> str:
    lines: List[str] = [
        "# Отчёт HTML-first выравнивания глав (`spec_chapter_aligner`)",
        "",
        f"- **Манифест:** `{manifest_rel}`",
        f"- **Спецификаций:** `{len(rows)}`",
        "",
        "| Spec ID | Компилятор | Режим исходника | HTML глав | Src глав | Совпало | Покрытие % | Монотонность err |",
        "|---|:---:|:---:|---:|---:|---:|---:|:---:|",
    ]
    for r in rows:
        lines.append(
            f"| `{r['spec_id']}` | `{r['compiler']}` | `{r['src_parser_mode']}` | "
            f"{r['html_chapters']} | {r['src_chapters']} | {r['matched_chapters']} | "
            f"{r['match_pct']:.2f}% | **{r['monotonicity_errors']}** |"
        )
    if unmatched_details:
        lines.extend(["", "## Непривязанные к исходнику HTML-главы (обычно авто-индексы Bikeshed или `<pre class=include>`)", ""])
        for item in unmatched_details:
            lines.append(f"### `{item['spec_id']}` ({item['count']} глав)")
            for t in item["titles"]:
                lines.append(f"- {t}")
            lines.append("")
    return "\n".join(lines) + "\n"


class SpecChapterAligner(BaseAutomaton):
    NAME = "spec_chapter_aligner"
    DESCRIPTION = "HTML-first побайтный выравниватель глав .wattsi/.bs <-> compiled HTML (монотонный forward-курсор, без багов Wattsi и без CEF)"
    VERSION = "1.0.0"

    def setup_args(self) -> None:
        """Регистрация специфичных CLI параметров."""
        self.parser.add_argument(
            "--manifest",
            default=os.path.join(_SCRIPT_DIR, "downloads", "master_downloads.json"),
            help="Путь к локальному master_downloads.json (по умолчанию fetchers/downloads/master_downloads.json)",
        )
        self.parser.add_argument(
            "--specs",
            default="",
            help="Опциональный фильтр spec_id через запятую",
        )

    def validate_inputs(self) -> None:
        """Fail-Fast верификация путей (<50 мс)."""
        self.manifest_path = self.fail_fast_file(self.args.manifest, "master_downloads.json")
        self.md_path = self.register_custom_artifact("md", ".md")

    def process(self) -> Dict[str, Any]:
        """Строит HTML-first master_index.json для всех спецификаций с монотонным выравниванием исходника."""
        with open(self.manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        specs_dict = manifest.get("specs") or {}
        if not isinstance(specs_dict, dict) or not specs_dict:
            self._abort(f"В {self.manifest_path} отсутствует непустой словарь 'specs'.")

        spec_filter = {s.strip() for s in self.args.specs.split(",") if s.strip()} if self.args.specs else set()
        target_ids = [sid for sid in sorted(specs_dict.keys()) if (not spec_filter or sid in spec_filter)]
        if not target_ids:
            self._abort(f"По фильтру --specs='{self.args.specs}' не найдено спецификаций.")

        self.logger.to_both(f"[*] Выравнивание глав (HTML-first, монотонный forward): {len(target_ids)} спецификаций")

        summary_rows: List[Dict[str, Any]] = []
        align_errors: List[Dict[str, Any]] = []
        unmatched_details: List[Dict[str, Any]] = []
        total_html_chapters = 0
        total_matched_chapters = 0
        total_monotonicity_errors = 0

        for sid in target_ids:
            info = specs_dict[sid]
            paths = info.get("paths") or {}
            compiler = str(info.get("compiler") or "bikeshed").lower()

            html_rel = str(paths.get("html_file") or "")
            exp_rel = str(paths.get("expanded_source_file") or "")
            src_rel = exp_rel if (exp_rel and exp_rel != "none") else str(paths.get("source_file") or "")
            ora_idx_rel = str(paths.get("oracle_index") or f"fetchers/oracles/{sid}/chapters/master_index.json")

            html_abs = html_rel if os.path.isabs(html_rel) else os.path.join(_ROOT_DIR, html_rel)
            src_abs = src_rel if os.path.isabs(src_rel) else os.path.join(_ROOT_DIR, src_rel)
            ora_idx_abs = ora_idx_rel if os.path.isabs(ora_idx_rel) else os.path.join(_ROOT_DIR, ora_idx_rel)

            if not os.path.isfile(html_abs):
                align_errors.append({"spec_id": sid, "error": f"missing_html_file: {html_rel}"})
                continue

            with open(html_abs, "rb") as fh:
                html_bytes = fh.read()
            html_res = run_heading_fsm(html_bytes, source_label=f"{sid}_html")

            src_chapters: List[Dict[str, Any]] = []
            src_parser_mode = "none"
            if src_rel and os.path.isfile(src_abs):
                with open(src_abs, "rb") as fs:
                    src_bytes = fs.read()
                src_fsm = run_heading_fsm(src_bytes, source_label=f"{sid}_src")
                html_tag_chs = src_fsm["chapters"]
                if compiler == "bikeshed":
                    md_chs = extract_bikeshed_markdown_headings(src_bytes, source_label=f"{sid}_bs_md")
                    if md_chs and html_tag_chs:
                        by_line: Dict[int, Dict[str, Any]] = {int(c["line_start"]): c for c in html_tag_chs}
                        for mc in md_chs:
                            by_line.setdefault(int(mc["line_start"]), mc)
                        merged_chs = sorted(by_line.values(), key=lambda x: int(x["raw_byte_start"]))
                        total_src_lines = len(src_bytes.splitlines())
                        for idx_c in range(len(merged_chs)):
                            if idx_c + 1 < len(merged_chs):
                                merged_chs[idx_c]["line_end"] = max(
                                    int(merged_chs[idx_c]["line_start"]),
                                    int(merged_chs[idx_c + 1]["line_start"]) - 1,
                                )
                                merged_chs[idx_c]["byte_end"] = int(merged_chs[idx_c + 1]["raw_byte_start"])
                            else:
                                merged_chs[idx_c]["line_end"] = max(int(merged_chs[idx_c]["line_start"]), total_src_lines)
                                merged_chs[idx_c]["byte_end"] = len(src_bytes)
                        src_chapters = merged_chs
                        src_parser_mode = "bikeshed_hybrid"
                    elif md_chs:
                        src_chapters = md_chs
                        src_parser_mode = "bikeshed_markdown"
                    else:
                        src_chapters = html_tag_chs
                        src_parser_mode = "html_tag_fsm"
                else:
                    src_chapters = html_tag_chs
                    src_parser_mode = "html_tag_fsm"

            master_doc, diag = align_html_to_source(html_res["chapters"], src_chapters)
            master_doc["spec_id"] = sid
            master_doc["compiler"] = compiler
            master_doc["source_file"] = os.path.relpath(html_abs, _ROOT_DIR).replace("\\", "/")
            master_doc["raw_source_file"] = os.path.relpath(src_abs, _ROOT_DIR).replace("\\", "/") if os.path.isfile(src_abs) else "none"
            master_doc["src_parser_mode"] = src_parser_mode
            master_doc["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            master_doc["chapters_count"] = len(master_doc["chapters_by_number"])

            os.makedirs(os.path.dirname(ora_idx_abs), exist_ok=True)
            tmp_p = f"{ora_idx_abs}.tmp"
            with open(tmp_p, "w", encoding="utf-8") as fout:
                json.dump(master_doc, fout, ensure_ascii=False, indent=2)
            os.replace(tmp_p, ora_idx_abs)

            st = master_doc["stats"]
            h_cnt = int(st["total_chapters"])
            m_cnt = int(st["matched_source_chapters"])
            mono_err = int(st["monotonicity_errors"])
            total_html_chapters += h_cnt
            total_matched_chapters += m_cnt
            total_monotonicity_errors += mono_err

            if mono_err > 0:
                align_errors.append({"spec_id": sid, "error": f"monotonicity_errors={mono_err}"})

            if diag["unmatched_titles"]:
                unmatched_details.append({
                    "spec_id": sid,
                    "count": len(diag["unmatched_titles"]),
                    "titles": diag["unmatched_titles"],
                })

            summary_rows.append({
                "spec_id": sid,
                "compiler": compiler,
                "src_parser_mode": src_parser_mode,
                "file": os.path.relpath(ora_idx_abs, _ROOT_DIR).replace("\\", "/"),
                "html_chapters": h_cnt,
                "src_chapters": len(src_chapters),
                "anchors_count": diag["anchors_count"],
                "matched_chapters": m_cnt,
                "html_only_chapters": int(st["html_only_chapters"]),
                "match_pct": float(st["source_match_pct"]),
                "monotonicity_errors": mono_err,
                "html_aborts_count": len(html_res["aborts"]),
            })
            self.logger.to_both(
                f"  [OK] {sid:<18} | {src_parser_mode:<17} | HTML={h_cnt:>4} Src={len(src_chapters):>4} | "
                f"match={m_cnt:>4}/{h_cnt:<4} ({st['source_match_pct']:5.1f}%) | mono_err={mono_err}"
            )

        manifest_rel = os.path.relpath(self.manifest_path, _ROOT_DIR).replace("\\", "/")
        md_text = _render_aligner_md(manifest_rel, summary_rows, unmatched_details)
        with open(self.md_path, "w", encoding="utf-8") as fm:
            fm.write(md_text)

        final_status = "ok" if not align_errors else "completed_with_errors"
        overall_pct = round((total_matched_chapters / total_html_chapters * 100.0), 2) if total_html_chapters else 0.0
        self.logger.to_both(
            f"[+] Итог ({final_status}): specs={len(summary_rows)} | глав HTML={total_html_chapters:,} | "
            f"сопоставлено с исходником={total_matched_chapters:,} ({overall_pct:.2f}%) | mono_err={total_monotonicity_errors}"
        )
        self.logger.to_both(f"[+] Полный MD-отчёт: {self.md_path}")

        return {
            "status": final_status,
            "source_file": manifest_rel,
            "file": os.path.relpath(self.md_path, _ROOT_DIR).replace("\\", "/"),
            "specs_summary_count": len(summary_rows),
            "specs_summary": summary_rows,
            "total_html_chapters": total_html_chapters,
            "total_matched_chapters": total_matched_chapters,
            "overall_match_pct": overall_pct,
            "total_monotonicity_errors": total_monotonicity_errors,
            "align_errors_count": len(align_errors),
            "align_errors": align_errors,
        }


if __name__ == "__main__":
    SpecChapterAligner().run()
