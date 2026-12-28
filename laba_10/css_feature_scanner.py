#!/usr/bin/env python3
"""
laba_10/css_feature_scanner.py — Детерминированный stdlib-сканер HTML/CSS-признаков WPT (0 regex).

Извлекает за один линейный проход из исходника WPT-теста:
  - HTML-метаданные (<link rel="help|stylesheet|match|mismatch">, <meta name="fuzzy">,
    <script>, <iframe>, <svg>, <canvas>, <img>, локальные пути сабресурсов);
  - Фактические CSS-свойства (сверка по словарю известных свойств), @-правила,
    CSS-функции, ключевые слова раскладки (flex/grid/table/position/float/writing-mode/ahem);
  - Классификацию JS API в testharness-тестах (css_static_api vs dom_dynamic vs testdriver).
"""

import posixpath
from html.parser import HTMLParser
from typing import Any, Dict, List, Set, Tuple


_TRACKED_FUNCTIONS = frozenset({
    "calc", "var", "min", "max", "clamp", "env", "attr", "url",
    "rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch", "color", "color-mix",
    "linear-gradient", "radial-gradient", "conic-gradient", "repeating-linear-gradient",
    "counter", "counters", "fit-content", "minmax", "repeat",
    "translate", "translatex", "translatey", "translate3d", "rotate", "scale", "matrix", "matrix3d",
    "cubic-bezier", "steps", "anchor", "anchor-size", "light-dark", "if",
})

_FLEX_DISPLAYS = frozenset({"flex", "inline-flex", "-webkit-flex", "-webkit-box"})
_GRID_DISPLAYS = frozenset({"grid", "inline-grid", "subgrid"})
_TABLE_DISPLAYS = frozenset({
    "table", "inline-table", "table-row", "table-cell", "table-row-group",
    "table-header-group", "table-footer-group", "table-column", "table-column-group", "table-caption",
})
_RUBY_DISPLAYS = frozenset({"ruby", "ruby-base", "ruby-text", "ruby-base-container", "ruby-text-container"})
_VERTICAL_WM = frozenset({"vertical-rl", "vertical-lr", "sideways-rl", "sideways-lr"})

_STOP_PROPS_TRANSFORMS = frozenset({
    "transform", "transform-origin", "transform-style", "perspective", "perspective-origin",
    "backface-visibility", "translate", "rotate", "scale", "offset-path", "offset-distance",
})
_STOP_PROPS_ANIM = frozenset({
    "animation", "animation-name", "animation-duration", "animation-timing-function",
    "animation-timeline", "transition", "transition-property", "transition-duration",
    "scroll-timeline", "view-timeline",
})
_STOP_PROPS_FX = frozenset({
    "filter", "backdrop-filter", "mask", "mask-image", "mask-clip", "mask-composite",
    "clip-path", "mix-blend-mode", "isolation", "background-blend-mode", "shape-outside",
})
_STOP_PROPS_MULTICOL = frozenset({
    "column-count", "column-width", "columns", "column-span", "column-fill",
    "column-rule", "break-before", "break-after", "break-inside", "orphans", "widows",
})
_STOP_PROPS_ANCHOR = frozenset({
    "anchor-name", "position-anchor", "position-area", "position-try",
    "position-try-fallbacks", "position-visibility",
})
_STOP_PROPS_VIEW_TRANS = frozenset({
    "view-transition-name", "view-transition-class",
})
_STOP_PROPS_GEN_CONTENT = frozenset({
    "content", "counter-reset", "counter-increment", "counter-set", "quotes",
})
_STOP_PROPS_CONTAIN = frozenset({
    "container", "container-type", "container-name", "content-visibility",
})

_STATIC_CSS_JS_TOKENS = (
    "getcomputedstyle", "css.supports", "queryselector", "getboundingclientrect",
    "getclientrects", "test_valid_value", "test_invalid_value", "test_computed_value",
    "csstext", "style.setproperty", "style.getpropertyvalue", "cssrule", "stylesheets",
    "css.registerproperty",
)
_DYNAMIC_JS_TOKENS = (
    "appendchild", "removechild", "insertbefore", "innerhtml", "dispatchevent",
    "requestanimationframe", "getanimations", "resizeobserver", "intersectionobserver",
    "mutationobserver", "fetch(", "xmlhttprequest", "postmessage", "scrollto", "scrollby",
    "settimeout", "setinterval", "addeventlistener", "classlist.", "setattribute(",
)
_TESTDRIVER_TOKENS = (
    "testdriver.js", "testdriver-vendor.js", "test_driver.", "test_driver_internal",
)


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("-", "_")


def _resolve_local_ref(base_file: str, raw_href: str) -> str:
    href = raw_href.strip()
    if not href or href.startswith(("#", "data:", "javascript:", "mailto:", "about:")):
        return ""
    low = href.lower()
    if low.startswith(("http://", "https://", "//")):
        return ""
    for sep in ("#", "?"):
        idx = href.find(sep)
        if idx >= 0:
            href = href[:idx]
    href = href.strip()
    if not href:
        return ""
    if href.startswith("/"):
        norm = posixpath.normpath(href.lstrip("/"))
    else:
        base_dir = posixpath.dirname(base_file)
        norm = posixpath.normpath(posixpath.join(base_dir, href))
    if norm.startswith("..") or norm == ".":
        return ""
    return norm.lstrip("/")


class _WptHtmlCollector(HTMLParser):
    def __init__(self, rel_file: str) -> None:
        super().__init__(convert_charrefs=True)
        self.rel_file = rel_file
        self.in_style = False
        self.in_script = False
        self.style_chunks: List[str] = []
        self.inline_styles: List[str] = []
        self.script_chunks: List[str] = []
        self.script_srcs: List[str] = []
        self.help_urls: List[str] = []
        self.stylesheet_hrefs: List[str] = []
        self.local_refs: Set[str] = set()
        self.has_fuzzy = False
        self.has_script = False
        self.has_iframe = False
        self.has_svg = False
        self.has_canvas = False
        self.has_img = False
        self.has_doctype = False

    def handle_decl(self, decl: str) -> None:
        if decl.strip().lower().startswith("doctype"):
            self.has_doctype = True

    def _record_local(self, raw_url: str) -> str:
        resolved = _resolve_local_ref(self.rel_file, raw_url)
        if resolved:
            self.local_refs.add(resolved)
        return resolved

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Any]]) -> None:
        t = tag.lower()
        amap: Dict[str, str] = {}
        for k, v in attrs:
            if k:
                amap[k.lower()] = "" if v is None else str(v)

        st_attr = amap.get("style", "")
        if st_attr:
            self.inline_styles.append(st_attr)

        if t == "style":
            self.in_style = True
        elif t == "script":
            self.has_script = True
            self.in_script = True
            src = amap.get("src", "").strip()
            if src:
                self.script_srcs.append(src)
                self._record_local(src)
        elif t == "link":
            self._handle_link(amap)
        elif t == "meta":
            if amap.get("name", "").strip().lower() == "fuzzy":
                self.has_fuzzy = True
        elif t == "iframe":
            self.has_iframe = True
            self._record_local(amap.get("src", ""))
        elif t == "svg":
            self.has_svg = True
        elif t == "canvas":
            self.has_canvas = True
        elif t == "img":
            self.has_img = True
            self._record_local(amap.get("src", ""))

    def _handle_link(self, amap: Dict[str, str]) -> None:
        rel_tokens = set(amap.get("rel", "").lower().split())
        href = amap.get("href", "").strip()
        if not href:
            return
        if "help" in rel_tokens:
            self.help_urls.append(href)
        if "stylesheet" in rel_tokens:
            self.stylesheet_hrefs.append(href)
            self._record_local(href)
        if "match" in rel_tokens or "mismatch" in rel_tokens:
            self._record_local(href)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "style":
            self.in_style = False
        elif t == "script":
            self.in_script = False

    def handle_data(self, data: str) -> None:
        if self.in_style:
            self.style_chunks.append(data)
        elif self.in_script:
            self.script_chunks.append(data)


def _strip_css_comments(text: str) -> str:
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end < 0:
                break
            out.append(" ")
            i = end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _record_decl_keywords(
    prop: str, val_low: str, flags: Dict[str, int]
) -> None:
    tokens = [tok.strip(";,! ") for tok in val_low.split() if tok.strip(";,! ")]
    if prop == "display":
        for tok in tokens:
            if tok in _FLEX_DISPLAYS:
                flags["uses_flex"] = 1
            elif tok in _GRID_DISPLAYS:
                flags["uses_grid"] = 1
            elif tok in _TABLE_DISPLAYS:
                flags["uses_table"] = 1
            elif tok in _RUBY_DISPLAYS:
                flags["uses_ruby"] = 1
    elif prop == "position":
        if "absolute" in tokens or "fixed" in tokens:
            flags["uses_abspos"] = 1
        if "sticky" in tokens:
            flags["uses_sticky"] = 1
    elif prop == "float":
        if any(tok not in ("none", "initial", "unset", "inherit", "revert") for tok in tokens):
            flags["uses_float"] = 1
    elif prop == "writing-mode":
        if any(tok in _VERTICAL_WM for tok in tokens):
            flags["uses_writing_mode_vertical"] = 1
    elif prop == "direction":
        if "rtl" in tokens:
            flags["uses_rtl"] = 1
    elif prop in ("font-family", "font"):
        if "ahem" in val_low:
            flags["uses_ahem"] = 1
    elif prop == "unicode-bidi":
        if any(tok not in ("normal", "initial", "unset", "inherit") for tok in tokens):
            flags["uses_bidi"] = 1


def _update_prop_stop_flags(prop: str, flags: Dict[str, int]) -> None:
    if prop.startswith("grid-") or prop == "grid":
        flags["uses_grid"] = 1
    elif prop.startswith("flex-") or prop == "flex":
        flags["uses_flex"] = 1
    elif prop in _STOP_PROPS_TRANSFORMS:
        flags["uses_transforms"] = 1
    elif prop in _STOP_PROPS_ANIM:
        flags["uses_animations"] = 1
    elif prop in _STOP_PROPS_FX:
        flags["uses_filters_masks"] = 1
    elif prop in _STOP_PROPS_MULTICOL:
        flags["uses_multicol_break"] = 1
    elif prop in _STOP_PROPS_ANCHOR:
        flags["uses_anchor_pos"] = 1
    elif prop in _STOP_PROPS_VIEW_TRANS:
        flags["uses_view_transitions"] = 1
    elif prop in _STOP_PROPS_GEN_CONTENT:
        flags["uses_generated_content"] = 1
    elif prop in _STOP_PROPS_CONTAIN:
        flags["uses_container_queries"] = 1

def _skip_quoted(low: str, i: int) -> int:
    n = len(low)
    q = low[i]
    i += 1
    while i < n and low[i] != q:
        if low[i] == "\\":
            i += 1
        i += 1
    return i + 1


def _scan_at_rule(low: str, i: int, at_rules: Set[str], flags: Dict[str, int]) -> int:
    n = len(low)
    j = i + 1
    while j < n and _is_ident_char(low[j]):
        j += 1
    if j <= i + 1:
        return j
    ar = "@" + low[i + 1 : j]
    at_rules.add(ar)
    flag_map = {
        "@page": "uses_paged_media",
        "@font-face": "has_font_face",
        "@keyframes": "uses_animations",
        "@container": "uses_container_queries",
    }
    fk = flag_map.get(ar)
    if fk:
        flags[fk] = 1
    return j


def _scan_ident_token(
    low: str,
    i: int,
    known_props: Set[str],
    props: Set[str],
    funcs: Set[str],
    flags: Dict[str, int],
) -> int:
    n = len(low)
    j = i + 1
    while j < n and _is_ident_char(low[j]):
        j += 1
    ident = low[i:j]
    if j < n and low[j] == "(":
        if ident in _TRACKED_FUNCTIONS:
            funcs.add(ident)
        return j
    k = j
    while k < n and low[k] in (" ", "\t", "\r", "\n"):
        k += 1
    if k >= n or low[k] != ":":
        return j
    is_boundary = (i == 0) or (low[i - 1] in ("{", ";", " ", "\t", "\r", "\n"))
    if not is_boundary:
        return j
    if ident.startswith("--") and len(ident) > 2:
        flags["has_custom_prop"] = 1
    elif ident in known_props:
        props.add(ident)
        _update_prop_stop_flags(ident, flags)
        val_end = _find_decl_end(low, k + 1)
        _record_decl_keywords(ident, low[k + 1 : val_end].strip(), flags)
    return j


def scan_css_features(
    css_blocks: List[str],
    inline_styles: List[str],
    known_props: Set[str],
) -> Dict[str, Any]:
    props: Set[str] = set()
    at_rules: Set[str] = set()
    funcs: Set[str] = set()
    flags: Dict[str, int] = {
        "has_custom_prop": 0,
        "uses_flex": 0,
        "uses_grid": 0,
        "uses_table": 0,
        "uses_ruby": 0,
        "uses_abspos": 0,
        "uses_sticky": 0,
        "uses_float": 0,
        "uses_writing_mode_vertical": 0,
        "uses_rtl": 0,
        "uses_bidi": 0,
        "uses_ahem": 0,
        "uses_transforms": 0,
        "uses_animations": 0,
        "uses_filters_masks": 0,
        "uses_multicol_break": 0,
        "uses_anchor_pos": 0,
        "uses_view_transitions": 0,
        "uses_generated_content": 0,
        "uses_container_queries": 0,
        "uses_paged_media": 0,
        "has_font_face": 0,
    }

    combined_parts: List[str] = []
    for blk in css_blocks:
        if blk:
            combined_parts.append(blk)
    for inl in inline_styles:
        if inl:
            combined_parts.append("{" + inl + "}")
    if not combined_parts:
        return {"props": props, "at_rules": at_rules, "funcs": funcs, "flags": flags}

    text = _strip_css_comments("\n".join(combined_parts))
    low = text.lower()
    if "ahem" in low:
        flags["uses_ahem"] = 1

    n = len(low)
    i = 0
    while i < n:
        ch = low[i]
        if ch in ('"', "'"):
            i = _skip_quoted(low, i)
        elif ch == "@":
            i = _scan_at_rule(low, i, at_rules, flags)
        elif ch.isalpha() or ch == "-":
            i = _scan_ident_token(low, i, known_props, props, funcs, flags)
        else:
            i += 1

    return {"props": props, "at_rules": at_rules, "funcs": funcs, "flags": flags}


def _find_decl_end(low: str, start: int) -> int:
    n = len(low)
    i = start
    depth = 0
    while i < n:
        ch = low[i]
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n and low[i] != q:
                if low[i] == "\\":
                    i += 1
                i += 1
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and ch in (";", "}", "\n"):
            return i
        i += 1
    return min(n, start + 240)


def classify_testharness_script(
    script_srcs: List[str], script_chunks: List[str]
) -> Dict[str, Any]:
    srcs_low = " ".join(s.lower() for s in script_srcs)
    body_low = "\n".join(script_chunks).lower()
    all_low = srcs_low + "\n" + body_low

    uses_th = 1 if "testharness.js" in srcs_low else 0
    uses_td = 1 if any(tok in all_low for tok in _TESTDRIVER_TOKENS) else 0
    has_static = 1 if any(tok in all_low for tok in _STATIC_CSS_JS_TOKENS) else 0
    has_dyn = 1 if any(tok in all_low for tok in _DYNAMIC_JS_TOKENS) else 0

    if uses_td:
        bucket = "testdriver_webdriver"
    elif has_static and not has_dyn:
        bucket = "css_static_api_pure"
    elif has_static and has_dyn:
        bucket = "css_api_with_dom_mutation"
    elif has_dyn:
        bucket = "dom_or_webapi_dynamic"
    elif uses_th or body_low.strip():
        bucket = "js_other_script"
    else:
        bucket = "no_script"

    return {
        "uses_testharness_js": uses_th,
        "uses_testdriver_js": uses_td,
        "js_api_bucket": bucket,
    }


def scan_wpt_html_bytes(
    rel_file: str,
    raw_bytes: bytes,
    known_props: Set[str],
    zip_files_set: Set[str],
) -> Dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace")
    has_wptserve_tpl = 1 if ("{{" in text and "}}" in text) else 0

    collector = _WptHtmlCollector(rel_file)
    html_parse_error = 0
    try:
        collector.feed(text)
        collector.close()
    except Exception:
        html_parse_error = 1

    css_res = scan_css_features(collector.style_chunks, collector.inline_styles, known_props)
    js_res = classify_testharness_script(collector.script_srcs, collector.script_chunks)

    missing_refs = [p for p in sorted(collector.local_refs) if p not in zip_files_set]
    ext_css_in_zip = 0
    for href in collector.stylesheet_hrefs:
        resolved = _resolve_local_ref(rel_file, href)
        if resolved and resolved in zip_files_set:
            ext_css_in_zip += 1

    return {
        "byte_size": len(raw_bytes),
        "html_parse_error": html_parse_error,
        "has_doctype": 1 if collector.has_doctype else 0,
        "has_wptserve_tpl": has_wptserve_tpl,
        "has_fuzzy": 1 if collector.has_fuzzy else 0,
        "has_script": 1 if collector.has_script else 0,
        "has_iframe": 1 if collector.has_iframe else 0,
        "has_svg": 1 if collector.has_svg else 0,
        "has_canvas": 1 if collector.has_canvas else 0,
        "has_img": 1 if collector.has_img else 0,
        "has_external_css": 1 if collector.stylesheet_hrefs else 0,
        "ext_css_in_zip_count": ext_css_in_zip,
        "help_urls": collector.help_urls,
        "local_refs_count": len(collector.local_refs),
        "missing_local_refs_count": len(missing_refs),
        "missing_local_refs": missing_refs,
        "props": sorted(css_res["props"]),
        "at_rules": sorted(css_res["at_rules"]),
        "funcs": sorted(css_res["funcs"]),
        "flags": css_res["flags"],
        "uses_testharness_js": js_res["uses_testharness_js"],
        "uses_testdriver_js": js_res["uses_testdriver_js"],
        "js_api_bucket": js_res["js_api_bucket"],
    }
