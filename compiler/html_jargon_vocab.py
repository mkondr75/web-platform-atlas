#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HTML_JARGON_VOCAB (Fail-Fast Automaton — Stage 6.3)
Сбор канонического терминологического глоссария и аудит редакторского шума
по унифицированным HTML-слотам (compiler/html_slots/*_slots.json).
"""

from collections import Counter, defaultdict
import hashlib
import html
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urlsplit

WS_BYTES = frozenset((9, 10, 12, 13, 32))
VALID_MARKER_LETTERS = frozenset(("L", "C", "E", "V"))
EXCLUDED_CHAPTERS = frozenset(("0000_preamble", "9999_post"))
WANTED_L_ATTRS = frozenset((
    "class",
    "data-dfn-type",
    "data-dfn-for",
    "data-lt",
    "data-link-type",
    "data-link-for",
    "data-link-spec",
))

WANTED_HEADING_ATTRS = frozenset((
    "id",
    "class",
    "data-dfn-type",
    "data-dfn-for",
    "data-lt",
    "data-export",
))

WANTED_EMU_ATTRS = frozenset((
    "id",
    "type",
    "aoid",
    "name",
    "class",
    "data-dfn-type",
    "data-dfn-for",
    "data-lt",
))
EMU_CLAUSE_TYPE_TO_DFN_TYPE: Dict[str, str] = {
    "abstract operation": "abstract-op",
    "host-defined abstract operation": "abstract-op",
    "implementation-defined abstract operation": "abstract-op",
    "sdo": "abstract-op",
    "syntax-directed operation": "abstract-op",
    "numeric method": "abstract-op",
    "built-in function": "method",
    "concrete method": "method",
    "internal method": "method",
}
CODE_DFN_LINK_TYPES = frozenset((
    "property", "value", "descriptor", "type", "function", "at-rule",
    "selector", "grammar", "idl", "interface", "method", "attribute",
    "dict-member", "dictionary", "enum", "enum-value", "element",
    "element-attr", "attr-value", "event", "scheme", "http-header",
    "css", "const", "typedef", "callback", "exception",
    "extended-attribute", "namespace", "argument", "constructor",
    "stringifier", "iterable", "maplike", "setlike", "element-state",
    "permission", "header", "media-feature", "production",
))
PROSE_DFN_TYPES = frozenset(("dfn", "abstract-op", "concept", "state"))

CODE_FRAG_PREFIXES = (
    "valdef-", "propdef-", "funcdef-", "typedef-", "at-ruledef-",
    "selectordef-", "descdef-", "idl-", "xattr-", "comb-",
)
HTTPS_NORMALIZE_SUFFIXES = (".spec.whatwg.org", "drafts.csswg.org", "w3c.github.io")
STRIP_INDEX_SUFFIXES = ("/index.html", "/overview.html")
TERM_CLASS_ORDER = ("prose", "mixed", "code_frozen", "biblio", "section_ref")


def _clean_spaces(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def _is_attr_char(b: int) -> bool:
    return b not in WS_BYTES and b not in (61, 62, 47, 34, 39)


def _extract_attrs_subset(header: bytes, wanted: frozenset) -> Dict[str, str]:
    """Побайтовый разбор интересующих HTML-атрибутов из внутренней части тега."""
    out: Dict[str, str] = {}
    n = len(header)
    i = 0
    while i < n:
        while i < n and (header[i] in WS_BYTES or header[i] == 47):
            i += 1
        if i >= n:
            break
        if header[i] in (61, 34, 39):
            q = header[i]
            i += 1
            if q in (34, 39):
                end_q = header.find(bytes([q]), i)
                i = (end_q + 1) if end_q != -1 else n
            continue
        ns = i
        while i < n and _is_attr_char(header[i]):
            i += 1
        name = header[ns:i].decode("ascii", errors="replace").lower()
        if not name:
            i += 1
            continue
        while i < n and header[i] in WS_BYTES:
            i += 1
        if i >= n or header[i] != 61:
            if name in wanted:
                out[name] = ""
            continue
        i += 1
        while i < n and header[i] in WS_BYTES:
            i += 1
        if i >= n:
            break
        v0 = header[i]
        if v0 in (34, 39):
            end_q = header.find(bytes([v0]), i + 1)
            val_bytes = header[i + 1:end_q] if end_q != -1 else header[i + 1:]
            i = (end_q + 1) if end_q != -1 else n
        else:
            vs = i
            while i < n and header[i] not in WS_BYTES and header[i] != 62:
                i += 1
            val_bytes = header[vs:i]
        if name in wanted:
            out[name] = html.unescape(val_bytes.decode("utf-8", errors="replace"))
    return out


def _read_token_html_attrs(raw_html: Optional[bytes], tok: Dict[str, Any]) -> Dict[str, str]:
    """Точечно читает атрибуты открывающего тега <a ...> / <dfn ...> из raw_html."""
    if raw_html is None:
        return {}
    bs = int(tok.get("byte_start", 0))
    olen = int(tok.get("open_bytes_len", 0))
    tag = str(tok.get("tag", ""))
    prefix_len = 1 + len(tag)
    if olen <= prefix_len + 1 or bs < 0 or bs + olen > len(raw_html):
        return {}
    inner = raw_html[bs + prefix_len:bs + olen - 1]
    return _extract_attrs_subset(inner, WANTED_L_ATTRS)

def _strip_leading_secno(text: str) -> str:
    """Убирает ведущий номер секции вроде '8.1. ' или '2.7.5 ' без регулярных выражений."""
    s = text.lstrip()
    i = 0
    n = len(s)
    while i < n and (s[i].isdigit() or s[i] == "."):
        i += 1
    if i > 0 and i < n and s[i].isspace():
        return s[i:].lstrip()
    return s


def _read_heading_open_attrs(raw_html: Optional[bytes], slot: Dict[str, Any]) -> Dict[str, str]:
    """Точечно читает атрибуты открывающего тега <h1..h6 ...> перед byte_start heading-слота."""
    if raw_html is None:
        return {}
    bs = int(slot.get("byte_start", 0))
    if bs <= 0 or bs > len(raw_html):
        return {}
    win_start = max(0, bs - 4096)
    search_end = bs
    while search_end > win_start:
        pos = raw_html.rfind(b"<h", win_start, search_end)
        if pos == -1:
            pos = raw_html.rfind(b"<H", win_start, search_end)
        if pos == -1:
            return {}
        if pos + 3 <= bs and 49 <= raw_html[pos + 2] <= 54:
            nxt = raw_html[pos + 3] if pos + 3 < bs else 0
            if nxt in WS_BYTES or nxt == 62:
                gt = raw_html.find(b">", pos + 3, bs)
                if gt != -1:
                    return _extract_attrs_subset(raw_html[pos + 3:gt], WANTED_HEADING_ATTRS)
        search_end = pos
    return {}

def _read_ecmarkup_container_attrs(
    raw_html: Optional[bytes],
    slot: Dict[str, Any],
    tag_prefixes: Tuple[bytes, ...],
) -> Dict[str, str]:
    """Точечно читает атрибуты ближайшего открывающего ecmarkup-контейнера (<emu-clause>, <emu-annex>, <emu-production>) перед byte_start слота."""
    if raw_html is None:
        return {}
    bs = int(slot.get("byte_start", 0))
    if bs <= 0 or bs > len(raw_html):
        return {}
    win_start = max(0, bs - 4096)
    best_pos = -1
    best_prefix_len = 0
    for pref in tag_prefixes:
        pos = raw_html.rfind(pref, win_start, bs)
        if pos > best_pos:
            nxt_idx = pos + len(pref)
            if nxt_idx < bs and (raw_html[nxt_idx] in WS_BYTES or raw_html[nxt_idx] == 62):
                best_pos = pos
                best_prefix_len = len(pref)
    if best_pos == -1:
        return {}
    gt = raw_html.find(b">", best_pos + best_prefix_len, bs)
    if gt == -1:
        return {}
    return _extract_attrs_subset(raw_html[best_pos + best_prefix_len:gt], WANTED_EMU_ATTRS)


def _extract_heading_dfn_candidate(
    spec_id: str,
    spec_base: str,
    slot: Dict[str, Any],
    s_idx: int,
    slots: List[Dict[str, Any]],
    plain_text: str,
    plain_cache: Dict[int, str],
    l_tokens: List[Dict[str, Any]],
    l_spans: Dict[int, Dict[str, Any]],
    raw_html: Optional[bytes],
) -> Tuple[str, Optional[Dict[str, Any]], int]:
    """Извлекает <dfn>-определение из заголовка <h1..h6> (Wattsi <dfn> без id или Bikeshed dfn-paneled)."""
    h_attrs = _read_heading_open_attrs(raw_html, slot)
    h_id = h_attrs.get("id", "").strip()
    if not h_id:
        for anc in (slot.get("anchors") or []):
            if anc.get("owner_kind") in ("heading", "section") and anc.get("frag"):
                h_id = str(anc["frag"]).strip()
                break
    if not h_id:
        return "", None, -1

    bare_tok: Optional[Dict[str, Any]] = None
    for tok in l_tokens:
        if str(tok.get("tag", "")) == "dfn":
            jk = str(tok.get("jargon_key", ""))
            if jk == "dfn_bare" or jk.startswith("dfn_meta:"):
                bare_tok = tok
                break

    h_classes = h_attrs.get("class", "").split()
    h_dfn_type = h_attrs.get("data-dfn-type", "").strip().lower()
    is_heading_dfn = (bare_tok is not None) or ("dfn-paneled" in h_classes) or bool(h_dfn_type)

    emu_dfn_type = ""
    emu_aoid = ""
    if not is_heading_dfn:
        emu_attrs = _read_ecmarkup_container_attrs(raw_html, slot, (b"<emu-clause", b"<emu-annex"))
        if emu_attrs.get("id", "").strip() == h_id:
            emu_raw_type = emu_attrs.get("type", "").strip().lower()
            emu_aoid = emu_attrs.get("aoid", "").strip()
            if emu_raw_type in EMU_CLAUSE_TYPE_TO_DFN_TYPE:
                emu_dfn_type = EMU_CLAUSE_TYPE_TO_DFN_TYPE[emu_raw_type]
            elif emu_aoid:
                emu_dfn_type = "abstract-op"
            if emu_dfn_type:
                is_heading_dfn = True

    if not is_heading_dfn:
        return "", None, -1

    canon_key, skip_reason = _canonicalize_jargon_key(f"dfn:{h_id}", spec_id, spec_base)
    if skip_reason or not canon_key:
        return "", None, -1

    handled_tok_idx = -1
    if bare_tok is not None:
        t_idx = int(bare_tok.get("idx", -1))
        handled_tok_idx = t_idx
        span = l_spans.get(t_idx)
        tok_attrs = _read_token_html_attrs(raw_html, bare_tok)
        dfn_lt = tok_attrs.get("data-lt", "").strip() or h_attrs.get("data-lt", "").strip()
        surface = span["surface_text"] if span else ""
        template = (span["template_text"] or surface) if span else ""
        if not surface and dfn_lt:
            surface = _clean_spaces(dfn_lt.split("|")[0])
            template = surface
        dfn_type = tok_attrs.get("data-dfn-type", "").strip().lower() or h_dfn_type or "dfn"
        dfn_for = tok_attrs.get("data-dfn-for", "").strip() or h_attrs.get("data-dfn-for", "").strip()
        wrapped_in_code = bool(span["wrapped_in_code"]) if span else False
        has_inner_code = bool(span["has_inner_code"]) if span else False
    else:
        dfn_lt = h_attrs.get("data-lt", "").strip()
        if emu_aoid:
            surface = emu_aoid
        elif dfn_lt:
            surface = _clean_spaces(dfn_lt.split("|")[0])
        else:
            surface = _clean_spaces(_strip_leading_secno(plain_text))
        template = surface
        dfn_type = h_dfn_type or emu_dfn_type or "dfn"
        dfn_for = h_attrs.get("data-dfn-for", "").strip()
        wrapped_in_code = False
        has_inner_code = False

    if not surface:
        return "", None, -1

    entry = {
        "canonical_key": canon_key,
        "canonical_term": surface,
        "canonical_template": template or surface,
        "defining_spec": spec_id,
        "dfn_type": dfn_type,
        "dfn_for": dfn_for,
        "dfn_lt": dfn_lt,
        "dfn_slot_id": f"{spec_id}:{slot.get('id', '')}",
        "dfn_chapter": str(slot.get("chapter", "")),
        "dfn_line_start": int(slot.get("line_start", 0)),
        "wrapped_in_code": wrapped_in_code,
        "has_inner_code": has_inner_code,
        "in_pre": False,
        "definition_context": _build_dfn_context(slots, s_idx, plain_cache),
    }
    return canon_key, entry, handled_tok_idx

def _extract_emu_production_dfn_candidate(
    spec_id: str,
    spec_base: str,
    slot: Dict[str, Any],
    s_idx: int,
    slots: List[Dict[str, Any]],
    plain_cache: Dict[int, str],
    raw_html: Optional[bytes],
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Регистрирует <emu-production id='prod-...' name='...'> как канонический dfn (dfn_type='grammar')."""
    anchors = slot.get("anchors") or []
    prod_id = ""
    for anc in anchors:
        if anc.get("owner_kind") == "emu-production" and anc.get("frag"):
            prod_id = str(anc["frag"]).strip()
            break
    if not prod_id:
        return "", None
    emu_attrs = _read_ecmarkup_container_attrs(raw_html, slot, (b"<emu-production",))
    if emu_attrs.get("id", "").strip() != prod_id:
        return "", None
    gram_attrs = _read_ecmarkup_container_attrs(raw_html, slot, (b"<emu-grammar",))
    if gram_attrs.get("type", "").strip().lower() == "example":
        return "", None
    prod_name = emu_attrs.get("name", "").strip()
    if not prod_name:
        return "", None
    canon_key, skip_reason = _canonicalize_jargon_key(f"dfn:{prod_id}", spec_id, spec_base)
    if skip_reason or not canon_key:
        return "", None
    entry = {
        "canonical_key": canon_key,
        "canonical_term": prod_name,
        "canonical_template": prod_name,
        "defining_spec": spec_id,
        "dfn_type": "grammar",
        "dfn_for": "",
        "dfn_lt": prod_name,
        "dfn_slot_id": f"{spec_id}:{slot.get('id', '')}",
        "dfn_chapter": str(slot.get("chapter", "")),
        "dfn_line_start": int(slot.get("line_start", 0)),
        "wrapped_in_code": True,
        "has_inner_code": True,
        "in_pre": False,
        "definition_context": _build_dfn_context(slots, s_idx, plain_cache),
    }
    return canon_key, entry

def _is_external_dfn_proxy(
    tok: Dict[str, Any],
    l_tokens: List[Dict[str, Any]],
    spec_id: str,
    spec_base: str,
) -> bool:
    """Возвращает True для dependency-обёрток <dfn id='...'><a href='https://other-spec/...'>...</a></dfn>."""
    bs = int(tok.get("byte_start", 0))
    be = int(tok.get("byte_end", 0))
    olen = int(tok.get("open_bytes_len", 0))
    clen = int(tok.get("close_bytes_len", 0))
    inner_s = bs + olen
    inner_e = be - clen
    if inner_e <= inner_s:
        return False
    for other in l_tokens:
        if other is tok or str(other.get("tag", "")) != "a":
            continue
        obs = int(other.get("byte_start", 0))
        obe = int(other.get("byte_end", 0))
        if obs == inner_s and obe == inner_e:
            jk = str(other.get("jargon_key", ""))
            if jk.startswith(("href:http://", "href:https://")):
                canon_a, skip_r = _canonicalize_jargon_key(jk, spec_id, spec_base)
                if not skip_r and canon_a:
                    a_base = canon_a.split("#", 1)[0]
                    if a_base != spec_base:
                        return True
    return False


def _normalize_url_base(raw_url: str) -> str:
    """Нормализует базовый URL спецификации (scheme+host lowercase, без завершающего '/')."""
    u = raw_url.strip()
    if not u:
        return ""
    sp = urlsplit(u)
    scheme = (sp.scheme or "https").lower()
    netloc = sp.netloc.lower()
    if scheme == "http" and (
        netloc in HTTPS_NORMALIZE_SUFFIXES
        or any(netloc.endswith(sfx) for sfx in HTTPS_NORMALIZE_SUFFIXES)
    ):
        scheme = "https"
    path = sp.path or ""
    low_path = path.lower()
    for sfx in STRIP_INDEX_SUFFIXES:
        if low_path.endswith(sfx):
            path = path[:-len(sfx)]
            break
    path = path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def _canonicalize_jargon_key(jargon_key: str, spec_id: str, spec_base: str) -> Tuple[str, str]:
    """Приводит jargon_key токена <a>/<dfn> к единому межспековому каноническому ключу."""
    if not jargon_key:
        return "", "empty_jargon_key"
    if jargon_key.startswith("dfn:"):
        frag = unquote(jargon_key[4:].strip()).strip().lower()
        if not frag:
            return "", "empty_dfn_id"
        return f"{spec_base}#{frag}", ""
    if jargon_key.startswith("href:"):
        raw_href = jargon_key[5:].strip()
        if not raw_href or raw_href == "#":
            return "", "empty_or_hash_href"
        low_href = raw_href.lower()
        if low_href.startswith(("javascript:", "mailto:", "data:")):
            return "", "non_doc_scheme"
        if raw_href.startswith("#"):
            frag = unquote(raw_href[1:].strip()).strip().lower()
            if not frag:
                return "", "empty_or_hash_href"
            return f"{spec_base}#{frag}", ""
        if "#" in raw_href:
            url_part, frag_part = raw_href.split("#", 1)
            frag = unquote(frag_part.strip()).strip().lower()
        else:
            url_part, frag = raw_href, ""
        sp = urlsplit(url_part)
        if not sp.scheme and not sp.netloc:
            if frag:
                return f"{spec_base}#{frag}", ""
            return "", "relative_no_fragment"
        netloc = sp.netloc.lower()
        low_path = sp.path.lower()
        if netloc == "html.spec.whatwg.org" and low_path.startswith("/multipage/") and frag:
            return f"https://html.spec.whatwg.org#{frag}", ""
        if netloc in ("tc39.es", "tc39.github.io") and (low_path == "/ecma262" or low_path.startswith("/ecma262/")) and frag:
            return f"https://tc39.es/ecma262#{frag}", ""
        if netloc == "svgwg.org" and low_path.startswith("/svg2-draft/") and low_path.endswith(".html") and frag:
            return f"https://svgwg.org/svg2-draft#{frag}", ""
        base = _normalize_url_base(url_part)
        if sp.query:
            base = f"{base}?{sp.query}"
        return (f"{base}#{frag}" if frag else base), ""
    if jargon_key.startswith("x:"):
        val = jargon_key[2:].strip().lower()
        return (f"x:{spec_id}:{val}", "") if val else ("", "empty_x_internal")
    if jargon_key.startswith("dfn_meta:"):
        val = jargon_key[9:].strip().lower()
        return (f"dfn_meta:{spec_id}:{val}", "") if val else ("", "empty_dfn_meta")
    return "", f"unsupported_key:{jargon_key.split(':', 1)[0]}"


def _extract_slot_l_spans(
    orig: str,
    tokens: List[Dict[str, Any]],
) -> Tuple[str, Dict[int, Dict[str, Any]]]:
    """За один проход извлекает plain-текст слота и для каждого L-токена surface_text, template_text и C-флаги."""
    tok_tags: Dict[Tuple[str, int], str] = {
        (str(t["kind"]), int(t["idx"])): str(t.get("tag", "code")).lower() or "code"
        for t in tokens
    }
    plain_parts: List[str] = []
    stack: List[Tuple[str, int]] = []
    l_spans: Dict[int, Dict[str, Any]] = {}

    def _emit_text(chunk: str) -> None:
        if not chunk:
            return
        plain_parts.append(chunk)
        has_non_ws = bool(chunk.strip())
        for pos_s, (kind, idx) in enumerate(stack):
            if kind == "L":
                l_spans[idx]["parts"].append(chunk)
                if not any(k == "C" for k, _ in stack[pos_s + 1:]):
                    l_spans[idx]["tpl_parts"].append(chunk)
                    if has_non_ws:
                        l_spans[idx]["has_prose_text"] = True

    i = 0
    n = len(orig)
    while i < n:
        pos = orig.find("<", i)
        if pos == -1:
            _emit_text(orig[i:])
            break
        if pos > i:
            _emit_text(orig[i:pos])
        gt = orig.find(">", pos + 1)
        if gt == -1:
            _emit_text(orig[pos:])
            break
        body = orig[pos + 1:gt]
        is_close = body.startswith("/")
        is_self = (not is_close) and body.endswith("/")
        core = body[1:] if is_close else (body[:-1] if is_self else body)

        matched = False
        if len(core) >= 3 and core[0] in VALID_MARKER_LETTERS and core[1] == "_" and core[2:].isdigit():
            kind = core[0]
            idx = int(core[2:])
            if (kind, idx) in tok_tags:
                matched = True
                if is_self and kind == "V":
                    pass
                elif is_close and kind in ("L", "C", "E"):
                    if stack and stack[-1] == (kind, idx):
                        stack.pop()
                elif (not is_close) and (not is_self) and kind in ("L", "C", "E"):
                    if kind == "L":
                        l_spans[idx] = {
                            "parts": [],
                            "tpl_parts": [],
                            "wrapped_in_code": any(k == "C" for k, _ in stack),
                            "has_inner_code": False,
                            "has_prose_text": False,
                        }
                    elif kind == "C":
                        c_placeholder = f"{{{tok_tags[(kind, idx)]}}}"
                        for pos_s, (k, l_idx) in enumerate(stack):
                            if k == "L":
                                l_spans[l_idx]["has_inner_code"] = True
                                if not any(sk == "C" for sk, _ in stack[pos_s + 1:]):
                                    l_spans[l_idx]["tpl_parts"].append(c_placeholder)
                    stack.append((kind, idx))
                i = gt + 1
        if not matched:
            _emit_text("<")
            i = pos + 1

    for info in l_spans.values():
        surface = _clean_spaces("".join(info.pop("parts")))
        tpl_raw = _clean_spaces("".join(info.pop("tpl_parts")))
        has_prose = bool(info.pop("has_prose_text"))
        if info["has_inner_code"] and not has_prose:
            info["wrapped_in_code"] = True
            info["has_inner_code"] = False
            info["template_text"] = surface
        else:
            info["template_text"] = tpl_raw or surface
        info["surface_text"] = surface
    return _clean_spaces("".join(plain_parts)), l_spans

def _build_dfn_context(
    slots: List[Dict[str, Any]],
    slot_idx: int,
    plain_cache: Dict[int, str],
) -> str:
    """Формирует атомарный контекст определения (для <dt> подклеивает смежные <dd>)."""
    slot = slots[slot_idx]
    base_txt = plain_cache.get(slot_idx, "")
    if slot.get("role") != "def_term":
        return base_txt
    ch = slot.get("chapter", "")
    desc_parts: List[str] = []
    j = slot_idx + 1
    while j < len(slots) and len(desc_parts) < 3:
        nxt = slots[j]
        if nxt.get("chapter", "") != ch or nxt.get("role") != "def_desc":
            break
        if j not in plain_cache:
            plain_cache[j], _ = _extract_slot_l_spans(str(nxt.get("orig", "")), nxt.get("tokens") or [])
        txt = plain_cache[j]
        if txt:
            desc_parts.append(txt)
        j += 1
    if not desc_parts:
        return base_txt
    return f"{base_txt} — {' '.join(desc_parts)}" if base_txt else " ".join(desc_parts)


def _looks_like_code_surface(text: str) -> bool:
    """Проверяет, является ли поверхность чисто синтаксическим/кодовым символом."""
    t = text.strip()
    if not t:
        return True
    if not any("a" <= ch.lower() <= "z" for ch in t):
        return True
    if " " not in t:
        if t.startswith(("@", "::", ":")):
            return True
        if (t.startswith("<") and t.endswith(">")) or (t.startswith("[") and t.endswith("]")):
            return True
        if t.endswith("()") or ("(" in t and t.endswith(")")):
            return True
    return False


def _classify_term(
    canon_key: str,
    dfn_info: Optional[Dict[str, Any]],
    body_occs: List[Dict[str, Any]],
    pre_occs: List[Dict[str, Any]],
    raw_variants: Counter,
) -> Tuple[str, bool]:
    """Классифицирует канонический якорь в (term_class, translatable)."""
    frag = canon_key.split("#", 1)[1] if "#" in canon_key else ""
    dfn_type = (dfn_info.get("dfn_type", "") if dfn_info else "").lower()
    all_occs = body_occs if body_occs else pre_occs
    lt_counts = Counter(o["link_type"] for o in all_occs if o["link_type"])
    top_lt = lt_counts.most_common(1)[0][0] if lt_counts else ""

    if frag.startswith(("biblio-", "refs")) or top_lt == "biblio" or dfn_type == "biblio":
        return "biblio", False

    if canon_key.startswith(("http://", "https://")) and "#" not in canon_key:
        return "section_ref", False
    if dfn_info is None and not top_lt and raw_variants:
        if all(v.startswith(("§", "http://", "https://")) for v in raw_variants):
            return "section_ref", False

    if dfn_type in CODE_DFN_LINK_TYPES:
        return "code_frozen", False
    if dfn_type not in PROSE_DFN_TYPES and top_lt in CODE_DFN_LINK_TYPES:
        return "code_frozen", False
    if dfn_type not in PROSE_DFN_TYPES and frag.startswith(CODE_FRAG_PREFIXES):
        return "code_frozen", False
    if not body_occs and pre_occs:
        return "code_frozen", False
    if not body_occs and not pre_occs and dfn_info and (dfn_info.get("in_pre") or dfn_info.get("wrapped_in_code")):
        return "code_frozen", False
    if body_occs:
        code_wrap_ratio = sum(1 for o in body_occs if o["wrapped_in_code"]) / len(body_occs)
        if code_wrap_ratio == 1.0:
            return "code_frozen", False
        if dfn_info and dfn_info.get("wrapped_in_code") and code_wrap_ratio >= 0.85:
            return "code_frozen", False
    if dfn_type not in PROSE_DFN_TYPES and raw_variants and all(_looks_like_code_surface(v) for v in raw_variants):
        return "code_frozen", False

    has_inner = bool(dfn_info and dfn_info.get("has_inner_code")) or any(o["has_inner_code"] for o in body_occs)
    if has_inner:
        return "mixed", True
    return "prose", True


def _load_html_bytes_checked(
    meta: Dict[str, Any],
    spec_id: str,
    no_html_attrs: bool,
    force_mismatch: bool,
    anomalies: List[Dict[str, Any]],
) -> Tuple[Optional[bytes], bool]:
    """Загружает raw_html для точечного чтения атрибутов и сверяет SHA256."""
    if no_html_attrs:
        return None, False
    src_file = str(meta.get("source_file", "")).strip()
    if not src_file or not os.path.isfile(src_file):
        anomalies.append({
            "spec_id": spec_id,
            "kind": "MISSING_SOURCE_HTML",
            "file": src_file,
        })
        return None, False
    with open(src_file, "rb") as f:
        raw_html = f.read()
    expected_sha = str(meta.get("source_sha256", "")).strip().lower()
    if expected_sha:
        actual_sha = hashlib.sha256(raw_html).hexdigest().lower()
        if actual_sha != expected_sha:
            anomalies.append({
                "spec_id": spec_id,
                "kind": "SOURCE_HTML_SHA256_MISMATCH",
                "file": src_file,
            })
            if not force_mismatch:
                return None, False
    return raw_html, True


def _ingest_spec_slots(
    spec_id: str,
    spec_info: Dict[str, Any],
    slots_path: str,
    no_html_attrs: bool,
    force_mismatch: bool,
    dfn_registry: Dict[str, Dict[str, Any]],
    body_links: Dict[str, List[Dict[str, Any]]],
    pre_links: Dict[str, List[Dict[str, Any]]],
    skipped_reasons: Counter,
    anomalies: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Читает один <spec_id>_slots.json и наполняет реестры dfn_registry / body_links / pre_links."""
    t0 = time.time()
    with open(slots_path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    meta = doc.get("metadata") or {}
    slots: List[Dict[str, Any]] = doc.get("slots") or []
    upstream_url = str((spec_info.get("upstream") or {}).get("html_url", "")).strip()
    spec_base = _normalize_url_base(upstream_url) or f"spec://{spec_id}"
    raw_html, html_enriched = _load_html_bytes_checked(meta, spec_id, no_html_attrs, force_mismatch, anomalies)

    plain_cache: Dict[int, str] = {}
    spec_dfns = 0
    spec_body_links = 0
    spec_pre_links = 0
    spec_skipped = 0
    pending_section_id = ""
    pending_section_ch = ""
    pending_section_idx = -10

    for s_idx, slot in enumerate(slots):
        tokens = slot.get("tokens") or []
        l_tokens = [t for t in tokens if t.get("kind") == "L"]
        role = str(slot.get("role", ""))
        unit_kind = str(slot.get("unit_kind", ""))
        if not l_tokens and role != "heading" and unit_kind != "grammar":
            continue

        ch = str(slot.get("chapter", ""))
        slot_id = str(slot.get("id", ""))
        line_start = int(slot.get("line_start", 0))
        is_excluded_ch = ch in EXCLUDED_CHAPTERS

        plain_text, l_spans = _extract_slot_l_spans(str(slot.get("orig", "")), tokens)
        plain_cache[s_idx] = plain_text

        handled_tok_idx = -1
        if role == "heading" and not is_excluded_ch:
            pending_section_id = ""
            pending_section_ch = ""
            pending_section_idx = -10
            h_key, h_entry, handled_tok_idx = _extract_heading_dfn_candidate(
                spec_id, spec_base, slot, s_idx, slots, plain_text, plain_cache,
                l_tokens, l_spans, raw_html,
            )
            if h_key and h_entry is not None:
                spec_dfns += 1
                if h_key not in dfn_registry:
                    dfn_registry[h_key] = h_entry
            else:
                for anc in (slot.get("anchors") or []):
                    if anc.get("owner_kind") == "section" and anc.get("frag"):
                        pending_section_id = str(anc["frag"]).strip()
                        pending_section_ch = ch
                        pending_section_idx = s_idx
                        break
        elif unit_kind == "grammar" and not is_excluded_ch:
            g_key, g_entry = _extract_emu_production_dfn_candidate(
                spec_id, spec_base, slot, s_idx, slots, plain_cache, raw_html,
            )
            if g_key and g_entry is not None:
                spec_dfns += 1
                if g_key not in dfn_registry:
                    dfn_registry[g_key] = g_entry

        for tok in l_tokens:
            tag = str(tok.get("tag", ""))
            t_idx = int(tok.get("idx", -1))
            if t_idx == handled_tok_idx:
                continue
            span = l_spans.get(t_idx)
            if span is None:
                skipped_reasons["missing_marker_span"] += 1
                spec_skipped += 1
                continue

            attrs = _read_token_html_attrs(raw_html, tok)
            classes = attrs.get("class", "").split()
            if "self-link" in classes:
                skipped_reasons["self_link"] += 1
                spec_skipped += 1
                continue

            if is_excluded_ch:
                skipped_reasons[f"excluded_chapter:{ch}"] += 1
                spec_skipped += 1
                continue

            raw_jk = str(tok.get("jargon_key", ""))
            if (
                tag == "dfn"
                and raw_jk == "dfn_bare"
                and pending_section_id
                and ch == pending_section_ch
                and s_idx <= pending_section_idx + 3
            ):
                raw_jk = f"dfn:{pending_section_id}"
                pending_section_id = ""
            canon_key, skip_reason = _canonicalize_jargon_key(raw_jk, spec_id, spec_base)
            if skip_reason:
                skipped_reasons[skip_reason] += 1
                spec_skipped += 1
                continue

            surface = span["surface_text"]
            template = span["template_text"] or surface
            if tag == "dfn":
                if _is_external_dfn_proxy(tok, l_tokens, spec_id, spec_base):
                    skipped_reasons["external_dfn_proxy"] += 1
                    spec_skipped += 1
                    continue
                dfn_lt = attrs.get("data-lt", "").strip()
                if not surface and dfn_lt:
                    surface = _clean_spaces(dfn_lt.split("|")[0])
                    template = surface
                if not surface:
                    skipped_reasons["empty_dfn_surface"] += 1
                    spec_skipped += 1
                    continue
                spec_dfns += 1
                if canon_key not in dfn_registry:
                    dfn_registry[canon_key] = {
                        "canonical_key": canon_key,
                        "canonical_term": surface,
                        "canonical_template": template,
                        "defining_spec": spec_id,
                        "dfn_type": attrs.get("data-dfn-type", "").strip().lower() or "dfn",
                        "dfn_for": attrs.get("data-dfn-for", "").strip(),
                        "dfn_lt": dfn_lt,
                        "dfn_slot_id": f"{spec_id}:{slot_id}",
                        "dfn_chapter": ch,
                        "dfn_line_start": line_start,
                        "wrapped_in_code": span["wrapped_in_code"],
                        "has_inner_code": span["has_inner_code"],
                        "in_pre": role == "pre_block",
                        "definition_context": _build_dfn_context(slots, s_idx, plain_cache),
                    }
            elif tag == "a":
                if not surface:
                    skipped_reasons["empty_link_surface"] += 1
                    spec_skipped += 1
                    continue
                occ = {
                    "spec": spec_id,
                    "chapter": ch,
                    "slot_id": slot_id,
                    "line_start": line_start,
                    "text": surface,
                    "clean_text": surface.strip("()[]{}\"'`"),
                    "template_text": template,
                    "clean_template": template.strip("()[]{}\"'`"),
                    "wrapped_in_code": span["wrapped_in_code"],
                    "has_inner_code": span["has_inner_code"],
                    "link_type": attrs.get("data-link-type", "").strip().lower(),
                    "in_pre": role == "pre_block",
                }
                if role == "pre_block":
                    pre_links[canon_key].append(occ)
                    spec_pre_links += 1
                else:
                    body_links[canon_key].append(occ)
                    spec_body_links += 1

    return {
        "spec_id": spec_id,
        "compiler": str(spec_info.get("compiler", "")),
        "file": slots_path,
        "source_file": str(meta.get("source_file", "")),
        "canonical_base": spec_base,
        "html_attrs_enriched": html_enriched,
        "slots_scanned": len(slots),
        "dfns_registered": spec_dfns,
        "body_links": spec_body_links,
        "pre_links": spec_pre_links,
        "skipped_tokens": spec_skipped,
        "duration_seconds": round(time.time() - t0, 3),
    }


def _build_glossary_entries(
    dfn_registry: Dict[str, Dict[str, Any]],
    body_links: Dict[str, List[Dict[str, Any]]],
    pre_links: Dict[str, List[Dict[str, Any]]],
    base_to_spec: Dict[str, str],
    sample_limit: int,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Собирает итоговые записи глоссария с шаблонными вариантами {code}/{var}, классификацией и сводкой."""
    all_target_keys = sorted(set(body_links.keys()) | set(pre_links.keys()) | set(dfn_registry.keys()))
    records: List[Dict[str, Any]] = []

    class_entries: Counter = Counter()
    class_usages: Counter = Counter()
    class_cross: Counter = Counter()
    class_high_noise: Counter = Counter()
    class_tpl_high_noise: Counter = Counter()

    dfn_resolved = 0
    exact_1_name = 0
    high_noise = 0
    tpl_exact_1_name = 0
    tpl_high_noise = 0
    cross_spec = 0

    for key in all_target_keys:
        b_occs = body_links.get(key, [])
        p_occs = pre_links.get(key, [])
        primary_occs = b_occs if b_occs else p_occs
        all_occs = b_occs + p_occs

        dfn_info = dfn_registry.get(key)
        has_dfn = dfn_info is not None
        if has_dfn:
            dfn_resolved += 1

        raw_variants = Counter(o["text"] for o in primary_occs if o["text"])
        clean_variants = Counter(o["clean_text"].lower() for o in primary_occs if o["clean_text"])
        tpl_variants = Counter(o["template_text"] for o in primary_occs if o["template_text"])
        clean_tpl_variants = Counter(o["clean_template"].lower() for o in primary_occs if o["clean_template"])

        noise_score = len(clean_variants)
        tpl_noise_score = len(clean_tpl_variants)
        if noise_score == 1:
            exact_1_name += 1
        elif noise_score >= 3:
            high_noise += 1
        if tpl_noise_score == 1:
            tpl_exact_1_name += 1
        elif tpl_noise_score >= 3:
            tpl_high_noise += 1

        specs_ref = sorted({o["spec"] for o in all_occs})
        if dfn_info:
            defining_spec = dfn_info["defining_spec"]
        elif "#" in key:
            base_part = key.split("#", 1)[0]
            defining_spec = base_to_spec.get(base_part, "external")
        else:
            defining_spec = "external"

        specs_involved = set(specs_ref)
        if defining_spec != "external":
            specs_involved.add(defining_spec)
        is_cross = len(specs_involved) > 1
        if is_cross:
            cross_spec += 1

        term_class, translatable = _classify_term(key, dfn_info, b_occs, p_occs, raw_variants)
        class_entries[term_class] += 1
        class_usages[term_class] += len(b_occs)
        if is_cross:
            class_cross[term_class] += 1
        if noise_score >= 3:
            class_high_noise[term_class] += 1
        if tpl_noise_score >= 3:
            class_tpl_high_noise[term_class] += 1

        canon_term = dfn_info["canonical_term"] if dfn_info else (raw_variants.most_common(1)[0][0] if raw_variants else key)
        canon_tpl = dfn_info["canonical_template"] if dfn_info else (tpl_variants.most_common(1)[0][0] if tpl_variants else canon_term)
        lt_counts = Counter(o["link_type"] for o in all_occs if o["link_type"])
        inferred_type = dfn_info["dfn_type"] if dfn_info else (lt_counts.most_common(1)[0][0] if lt_counts else "")

        samples: List[Dict[str, Any]] = []
        seen_sample_keys: Set[Tuple[str, str]] = set()
        for occ in primary_occs:
            sk = (occ["spec"], occ["template_text"])
            if len(samples) < sample_limit and (sk not in seen_sample_keys or len(primary_occs) <= sample_limit):
                seen_sample_keys.add(sk)
                samples.append({
                    "spec": occ["spec"],
                    "chapter": occ["chapter"],
                    "slot_id": occ["slot_id"],
                    "line_start": occ["line_start"],
                    "text": occ["text"],
                    "template": occ["template_text"],
                    "wrapped_in_code": occ["wrapped_in_code"],
                    "in_pre": occ["in_pre"],
                })
        if not samples and primary_occs:
            o0 = primary_occs[0]
            samples.append({
                "spec": o0["spec"],
                "chapter": o0["chapter"],
                "slot_id": o0["slot_id"],
                "line_start": o0["line_start"],
                "text": o0["text"],
                "template": o0["template_text"],
                "wrapped_in_code": o0["wrapped_in_code"],
                "in_pre": o0["in_pre"],
            })

        ordered_variants = dict(raw_variants.most_common())
        ordered_tpl_variants = dict(tpl_variants.most_common())
        records.append({
            "canonical_key": key,
            "canonical_term": canon_term,
            "canonical_template": canon_tpl,
            "term_class": term_class,
            "translatable": translatable,
            "has_dfn": has_dfn,
            "defining_spec": defining_spec,
            "dfn_type": inferred_type,
            "dfn_for": dfn_info["dfn_for"] if dfn_info else "",
            "dfn_lt": dfn_info["dfn_lt"] if dfn_info else "",
            "dfn_slot_id": dfn_info["dfn_slot_id"] if dfn_info else "",
            "dfn_chapter": dfn_info["dfn_chapter"] if dfn_info else "",
            "definition_context": dfn_info["definition_context"] if dfn_info else "",
            "specs_referencing": specs_ref,
            "specs_referencing_count": len(specs_ref),
            "is_cross_spec": is_cross,
            "usages_count": len(b_occs),
            "pre_block_usages_count": len(p_occs),
            "total_usages": len(all_occs),
            "noise_score": noise_score,
            "template_noise_score": tpl_noise_score,
            "text_variants_count": len(ordered_variants),
            "text_variants": ordered_variants,
            "template_variants_count": len(ordered_tpl_variants),
            "template_variants": ordered_tpl_variants,
            "sample_usages_count": len(samples),
            "sample_usages": samples,
        })

    records.sort(key=lambda r: (r["translatable"], r["template_noise_score"], r["noise_score"], r["usages_count"]), reverse=True)
    entries_dict: Dict[str, Dict[str, Any]] = {r["canonical_key"]: r for r in records}

    unreferenced_dfns = sum(1 for k in dfn_registry if k not in body_links and k not in pre_links)
    total_unique = len(records)
    translatable_entries = class_entries["prose"] + class_entries["mixed"]
    translatable_usages = class_usages["prose"] + class_usages["mixed"]
    total_body_usages = sum(class_usages.values())

    class_breakdown: List[Dict[str, Any]] = []
    for cls in TERM_CLASS_ORDER:
        cnt = int(class_entries[cls])
        usg = int(class_usages[cls])
        class_breakdown.append({
            "term_class": cls,
            "translatable": cls in ("prose", "mixed"),
            "entries_count": cnt,
            "entries_pct": round((cnt / total_unique * 100.0) if total_unique else 0.0, 2),
            "body_usages": usg,
            "body_usages_pct": round((usg / total_body_usages * 100.0) if total_body_usages else 0.0, 2),
            "cross_spec_entries": int(class_cross[cls]),
            "high_noise_entries": int(class_high_noise[cls]),
            "template_high_noise_entries": int(class_tpl_high_noise[cls]),
        })

    summary = {
        "total_unique_targets": total_unique,
        "dfn_resolved_targets": dfn_resolved,
        "dfn_resolved_pct": round((dfn_resolved / total_unique * 100.0) if total_unique else 0.0, 2),
        "unreferenced_dfns": unreferenced_dfns,
        "translatable_targets": translatable_entries,
        "translatable_targets_pct": round((translatable_entries / total_unique * 100.0) if total_unique else 0.0, 2),
        "translatable_body_usages": translatable_usages,
        "translatable_body_usages_pct": round((translatable_usages / total_body_usages * 100.0) if total_body_usages else 0.0, 2),
        "exact_1_name_targets": exact_1_name,
        "exact_1_name_pct": round((exact_1_name / total_unique * 100.0) if total_unique else 0.0, 2),
        "high_noise_targets": high_noise,
        "high_noise_pct": round((high_noise / total_unique * 100.0) if total_unique else 0.0, 2),
        "template_exact_1_name_targets": tpl_exact_1_name,
        "template_exact_1_name_pct": round((tpl_exact_1_name / total_unique * 100.0) if total_unique else 0.0, 2),
        "template_high_noise_targets": tpl_high_noise,
        "template_high_noise_pct": round((tpl_high_noise / total_unique * 100.0) if total_unique else 0.0, 2),
        "cross_spec_targets": cross_spec,
        "cross_spec_pct": round((cross_spec / total_unique * 100.0) if total_unique else 0.0, 2),
        "class_breakdown": class_breakdown,
    }
    return entries_dict, records, summary


def _render_markdown_report(
    spec_rows: List[Dict[str, Any]],
    records: List[Dict[str, Any]],
    summary: Dict[str, Any],
    skipped_reasons: Counter,
    anomalies: List[Dict[str, Any]],
) -> str:
    """Формирует полный аналитический Markdown-отчёт (без урезания критических списков)."""
    lines: List[str] = [
        "# Отчёт Stage 6.3: Канонический глоссарий и аудит редакторского шума (`html_jargon_vocab` v1.1.0)",
        "",
        "## 1. Сводка по спецификациям корпуса",
        "",
        "| Spec ID | Compiler | Слотов | `<dfn>` | Body-ссылок | Pre-ссылок | Пропущено | HTML-атрибуты | Время |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :---: | ---: |",
    ]
    for r in spec_rows:
        lines.append(
            f"| `{r['spec_id']}` | {r['compiler']} | {r['slots_scanned']:,} | {r['dfns_registered']:,} "
            f"| {r['body_links']:,} | {r['pre_links']:,} | {r['skipped_tokens']:,} "
            f"| {'YES' if r['html_attrs_enriched'] else 'NO'} | {r['duration_seconds']:.2f}s |"
        )

    lines.extend([
        "",
        "## 2. Классификация понятий (`term_class`) и экономия токенов",
        "",
        f"- **Уникальных целевых понятий:** `{summary['total_unique_targets']:,}`",
        f"- **Связано с `<dfn>` в корпусе:** `{summary['dfn_resolved_targets']:,}` (`{summary['dfn_resolved_pct']:.2f}%`) | Неиспользуемых `<dfn>`: `{summary['unreferenced_dfns']:,}`",
        f"- **Переводимое ядро (`prose` + `mixed`):** `{summary['translatable_targets']:,}` понятий (`{summary['translatable_targets_pct']:.2f}%`) / `{summary['translatable_body_usages']:,}` body-ссылок (`{summary['translatable_body_usages_pct']:.2f}%`)",
        f"- **Строгие термины 1:1 (raw / template):** `{summary['exact_1_name_targets']:,}` (`{summary['exact_1_name_pct']:.2f}%`) / **`{summary['template_exact_1_name_targets']:,}` (`{summary['template_exact_1_name_pct']:.2f}%`)**",
        f"- **Высокий шум `>=3` (raw / template):** `{summary['high_noise_targets']:,}` (`{summary['high_noise_pct']:.2f}%`) / **`{summary['template_high_noise_targets']:,}` (`{summary['template_high_noise_pct']:.2f}%`)**",
        f"- **Межспецификационные мосты (`is_cross_spec`):** `{summary['cross_spec_targets']:,}` (`{summary['cross_spec_pct']:.2f}%`)",
        f"- **Аномалии проверки:** `{len(anomalies)}`",
        "",
        "| Класс | Переводимый | Понятий | Доля понятий | Body-ссылок | Доля ссылок | Cross-Spec | Шум raw (`>=3`) | Шум tpl (`>=3`) |",
        "| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for cb in summary["class_breakdown"]:
        lines.append(
            f"| `{cb['term_class']}` | {'YES' if cb['translatable'] else 'NO'} | {cb['entries_count']:,} "
            f"| {cb['entries_pct']:.2f}% | {cb['body_usages']:,} | {cb['body_usages_pct']:.2f}% "
            f"| {cb['cross_spec_entries']:,} | {cb['high_noise_entries']:,} | {cb['template_high_noise_entries']:,} |"
        )

    lines.extend(["", "## 3. Диагностика отсеянных токенов", ""])
    if skipped_reasons:
        lines.append("| Причина отсева | Кол-во |")
        lines.append("| :--- | ---: |")
        for reason, cnt in skipped_reasons.most_common():
            lines.append(f"| `{reason}` | {cnt:,} |")
    else:
        lines.append("Отсеянных токенов нет.")

    cross_trans = sorted(
        [r for r in records if r["translatable"] and r["is_cross_spec"]],
        key=lambda x: (x["usages_count"], x["template_noise_score"]),
        reverse=True,
    )
    lines.extend([
        "",
        f"## 4. Полный список межспецификационных мостов (`prose` + `mixed`: {len(cross_trans)} шт.)",
        "",
        "| # | Канонический якорь | Класс | Термин | Определён в | `<dfn>` | Ссылок | Шум raw/tpl | Спеки |",
        "| ---: | :--- | :--- | :--- | :--- | :---: | ---: | :---: | :--- |",
    ])
    for i, r in enumerate(cross_trans, 1):
        term_esc = r["canonical_template"].replace("|", "\\|")
        specs_s = ", ".join(r["specs_referencing"])
        lines.append(
            f"| {i} | `{r['canonical_key']}` | `{r['term_class']}` | `{term_esc}` "
            f"| `{r['defining_spec']}` | {'Y' if r['has_dfn'] else 'N'} | {r['usages_count']:,} "
            f"| {r['noise_score']}/{r['template_noise_score']} | {specs_s} |"
        )

    noisy_trans = sorted(
        [r for r in records if r["translatable"] and r["template_noise_score"] >= 3],
        key=lambda x: (x["template_noise_score"], x["noise_score"], x["usages_count"]),
        reverse=True,
    )
    lines.extend([
        "",
        f"## 5. Полный список зашумлённых переводимых терминов (`prose` + `mixed`, `template_noise_score >= 3`: {len(noisy_trans)} шт.)",
        "",
    ])
    for i, r in enumerate(noisy_trans, 1):
        lines.append(f"### [{i:03d}] `{r['canonical_key']}`")
        lines.append(
            f"- **Термин:** `{r['canonical_term']}` | **Класс:** `{r['term_class']}` | "
            f"**Определён в:** `{r['defining_spec']}` (`has_dfn={r['has_dfn']}`) | **Body-ссылок:** `{r['usages_count']:,}` | "
            f"**Шум raw/tpl:** `{r['noise_score']}` -> **`{r['template_noise_score']}`** | **Спеки:** {', '.join(r['specs_referencing'])}"
        )
        tpl_parts = [f"{cnt}x `{txt}`" for txt, cnt in r["template_variants"].items()]
        lines.append(f"- **Шаблоны (`{{code}}/{{var}}`):** {', '.join(tpl_parts)}")
        if r["template_variants"] != r["text_variants"]:
            var_parts = [f"{cnt}x `{txt}`" for txt, cnt in r["text_variants"].items()]
            lines.append(f"- **Исходные поверхности:** {', '.join(var_parts)}")
        if r["definition_context"]:
            lines.append(f"- **Определение:** {r['definition_context']}")
        lines.append("")

    code_cross = sorted(
        [r for r in records if r["term_class"] == "code_frozen" and r["is_cross_spec"]],
        key=lambda x: x["total_usages"],
        reverse=True,
    )[:30]
    lines.extend([
        "## 6. Контрольный срез `code_frozen` Cross-Spec мостов (топ-30 по частоте)",
        "",
        "| # | Канонический якорь | Термин | `dfn_type` | Определён в | `<dfn>` | Всего ссылок | Спеки |",
        "| ---: | :--- | :--- | :--- | :--- | :---: | ---: | :--- |",
    ])
    for i, r in enumerate(code_cross, 1):
        term_esc = r["canonical_term"].replace("|", "\\|")
        lines.append(
            f"| {i} | `{r['canonical_key']}` | `{term_esc}` | `{r['dfn_type']}` "
            f"| `{r['defining_spec']}` | {'Y' if r['has_dfn'] else 'N'} | {r['total_usages']:,} | {', '.join(r['specs_referencing'])} |"
        )

    lines.append("")
    return "\n".join(lines)

_CURR_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_CURR_DIR)
_TOOLS_DIR = os.path.join(_ROOT_DIR, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from base_automaton import BaseAutomaton


class HtmlJargonVocab(BaseAutomaton):
    NAME = "html_jargon_vocab"
    DESCRIPTION = "Сбор канонического терминологического глоссария и аудит редакторского шума по HTML-слотам корпуса"
    VERSION = "1.1.1"

    def setup_args(self) -> None:
        self.parser.add_argument(
            "-m", "--manifest",
            default=os.path.join(_ROOT_DIR, "fetchers", "downloads", "master_downloads.json"),
            help="Путь к master_downloads.json",
        )
        self.parser.add_argument(
            "--slots-dir",
            default=os.path.join(_CURR_DIR, "html_slots"),
            help="Папка с <spec_id>_slots.json",
        )
        self.parser.add_argument(
            "--glossary-out",
            default=os.path.join(_CURR_DIR, "html_jargon_glossary.json"),
            help="Путь для сохранения машинного глоссария корпуса",
        )
        self.parser.add_argument(
            "-s", "--specs",
            default="",
            help="Опциональный фильтр спецификаций через запятую (по умолчанию все 10)",
        )
        self.parser.add_argument(
            "--no-html-attrs",
            action="store_true",
            help="Отключить дочитывание HTML-атрибутов из исходных compiled HTML",
        )
        self.parser.add_argument(
            "--sample-limit",
            type=int,
            default=8,
            help="Максимум примеров sample_usages на одну запись глоссария",
        )

    def validate_inputs(self) -> None:
        self.manifest_path = self.fail_fast_file(self.args.manifest, "Манифест master_downloads.json")
        self.slots_dir = self.fail_fast_dir(self.args.slots_dir, "Папка html_slots")
        self.glossary_out = os.path.abspath(self.args.glossary_out).replace("\\", "/")
        os.makedirs(os.path.dirname(self.glossary_out), exist_ok=True)
        self.md_path = self.register_custom_artifact("md", ".md")

    def _select_target_specs(self, manifest: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any], str]]:
        raw_filter = [t.strip().lower() for t in self.args.specs.replace(";", ",").split(",") if t.strip()]
        selected: List[Tuple[str, Dict[str, Any], str]] = []
        for spec_id, info in manifest.get("specs", {}).items():
            if raw_filter:
                sid_l = spec_id.lower()
                short_l = str(info.get("shortname", "")).strip().lower()
                if not any(f in sid_l or f in short_l for f in raw_filter):
                    continue
            slots_path = os.path.join(self.slots_dir, f"{spec_id}_slots.json").replace("\\", "/")
            if not os.path.isfile(slots_path):
                self._abort(f"Отсутствует файл слотов для {spec_id}: {slots_path}")
            selected.append((spec_id, info, slots_path))
        if not selected:
            self._abort(f"По фильтру --specs='{self.args.specs}' не найдено ни одной спецификации.")
        return selected

    def process(self) -> Dict[str, Any]:
        with open(self.manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        targets = self._select_target_specs(manifest)
        self.logger.to_both(f"[*] Спецификаций к сборке глоссария: {len(targets)} | HTML-атрибуты: {'OFF' if self.args.no_html_attrs else 'ON'}")

        dfn_registry: Dict[str, Dict[str, Any]] = {}
        body_links: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        pre_links: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        skipped_reasons: Counter = Counter()
        anomalies: List[Dict[str, Any]] = []
        spec_rows: List[Dict[str, Any]] = []

        for idx, (spec_id, spec_info, slots_path) in enumerate(targets, start=1):
            row = _ingest_spec_slots(
                spec_id=spec_id,
                spec_info=spec_info,
                slots_path=slots_path,
                no_html_attrs=bool(self.args.no_html_attrs),
                force_mismatch=bool(self.args.force_mismatch),
                dfn_registry=dfn_registry,
                body_links=body_links,
                pre_links=pre_links,
                skipped_reasons=skipped_reasons,
                anomalies=anomalies,
            )
            spec_rows.append(row)
            self.logger.to_both(
                f"  [{idx}/{len(targets)}] {spec_id:<20}: slots={row['slots_scanned']:>6,}, "
                f"dfns={row['dfns_registered']:>5,}, body_a={row['body_links']:>6,}, "
                f"pre_a={row['pre_links']:>5,}, skip={row['skipped_tokens']:>5,} "
                f"({'HTML+' if row['html_attrs_enriched'] else 'JSON-only'}, {row['duration_seconds']:.2f}s)"
            )

        base_to_spec: Dict[str, str] = {r["canonical_base"]: r["spec_id"] for r in spec_rows if r.get("canonical_base")}
        entries_dict, records, summary = _build_glossary_entries(
            dfn_registry=dfn_registry,
            body_links=body_links,
            pre_links=pre_links,
            base_to_spec=base_to_spec,
            sample_limit=max(1, int(self.args.sample_limit)),
        )

        total_slots = sum(r["slots_scanned"] for r in spec_rows)
        total_dfns = sum(r["dfns_registered"] for r in spec_rows)
        total_body_links = sum(r["body_links"] for r in spec_rows)
        total_pre_links = sum(r["pre_links"] for r in spec_rows)
        total_skipped = sum(r["skipped_tokens"] for r in spec_rows)

        glossary_doc: Dict[str, Any] = {
            "metadata": {
                "schema_name": "html_jargon_glossary_v1",
                "format_version": "1.1.0",
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "tool": self.NAME,
                "tool_version": self.VERSION,
                "html_attrs_enriched": all(r["html_attrs_enriched"] for r in spec_rows),
                "specs_included_count": len(spec_rows),
                "specs_included": [r["spec_id"] for r in spec_rows],
            },
            "summary": {
                "total_slots_scanned": total_slots,
                "total_dfns_registered": total_dfns,
                "total_body_links": total_body_links,
                "total_pre_links": total_pre_links,
                "total_skipped_tokens": total_skipped,
                "total_unique_targets": summary["total_unique_targets"],
                "dfn_resolved_targets": summary["dfn_resolved_targets"],
                "dfn_resolved_pct": summary["dfn_resolved_pct"],
                "unreferenced_dfns": summary["unreferenced_dfns"],
                "translatable_targets": summary["translatable_targets"],
                "translatable_targets_pct": summary["translatable_targets_pct"],
                "translatable_body_usages": summary["translatable_body_usages"],
                "translatable_body_usages_pct": summary["translatable_body_usages_pct"],
                "exact_1_name_targets": summary["exact_1_name_targets"],
                "exact_1_name_pct": summary["exact_1_name_pct"],
                "high_noise_targets": summary["high_noise_targets"],
                "high_noise_pct": summary["high_noise_pct"],
                "template_exact_1_name_targets": summary["template_exact_1_name_targets"],
                "template_exact_1_name_pct": summary["template_exact_1_name_pct"],
                "template_high_noise_targets": summary["template_high_noise_targets"],
                "template_high_noise_pct": summary["template_high_noise_pct"],
                "cross_spec_targets": summary["cross_spec_targets"],
                "cross_spec_pct": summary["cross_spec_pct"],
                "class_breakdown_count": len(summary["class_breakdown"]),
                "class_breakdown": summary["class_breakdown"],
                "skipped_tokens_by_reason": dict(skipped_reasons.most_common()),
            },
            "entries_count": len(entries_dict),
            "entries": entries_dict,
        }
        with open(self.glossary_out, "w", encoding="utf-8") as fg:
            json.dump(glossary_doc, fg, ensure_ascii=False, indent=2)

        md_text = _render_markdown_report(spec_rows, records, summary, skipped_reasons, anomalies)
        with open(self.md_path, "w", encoding="utf-8") as fmd:
            fmd.write(md_text)

        self.logger.to_both(
            f"[+] Глоссарий собран: targets={summary['total_unique_targets']:,} "
            f"(translatable={summary['translatable_targets']:,} [{summary['translatable_targets_pct']:.1f}%], "
            f"dfn_resolved={summary['dfn_resolved_pct']:.1f}%, cross_spec={summary['cross_spec_targets']:,}, "
            f"high_noise={summary['high_noise_targets']:,}->tpl:{summary['template_high_noise_targets']:,}, anomalies={len(anomalies)})"
        )
        self.logger.to_both(f"[+] JSON-глоссарий: {self.glossary_out}")
        self.logger.to_both(f"[+] Markdown-отчёт: {self.md_path}")

        verdict = "CLEAN_GLOSSARY" if not anomalies else "GLOSSARY_WITH_DIAGNOSTICS"
        return {
            "verdict": verdict,
            "file": self.glossary_out,
            "html_attrs_requested": not bool(self.args.no_html_attrs),
            "total_slots_scanned": total_slots,
            "total_dfns_registered": total_dfns,
            "total_body_links": total_body_links,
            "total_pre_links": total_pre_links,
            "total_skipped_tokens": total_skipped,
            "total_unique_targets": summary["total_unique_targets"],
            "dfn_resolved_targets": summary["dfn_resolved_targets"],
            "dfn_resolved_pct": summary["dfn_resolved_pct"],
            "unreferenced_dfns": summary["unreferenced_dfns"],
            "translatable_targets": summary["translatable_targets"],
            "translatable_targets_pct": summary["translatable_targets_pct"],
            "translatable_body_usages": summary["translatable_body_usages"],
            "translatable_body_usages_pct": summary["translatable_body_usages_pct"],
            "exact_1_name_targets": summary["exact_1_name_targets"],
            "exact_1_name_pct": summary["exact_1_name_pct"],
            "high_noise_targets": summary["high_noise_targets"],
            "high_noise_pct": summary["high_noise_pct"],
            "template_exact_1_name_targets": summary["template_exact_1_name_targets"],
            "template_exact_1_name_pct": summary["template_exact_1_name_pct"],
            "template_high_noise_targets": summary["template_high_noise_targets"],
            "template_high_noise_pct": summary["template_high_noise_pct"],
            "cross_spec_targets": summary["cross_spec_targets"],
            "cross_spec_pct": summary["cross_spec_pct"],
            "specs_count": len(spec_rows),
            "specs": spec_rows,
            "class_breakdown_count": len(summary["class_breakdown"]),
            "class_breakdown": summary["class_breakdown"],
            "skipped_tokens_by_reason": dict(skipped_reasons.most_common()),
            "anomalies_count": len(anomalies),
            "anomalies": anomalies,
        }


if __name__ == "__main__":
    HtmlJargonVocab().run()
