# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/tree_modes_body.py — Режим вставки HTML5 "in body" (§13.2.6.4.7, 0 regex).
"""

from typing import Any, Dict, List

from dom import NS_HTML, NS_MATHML, NS_SVG
from input_stream import is_ascii_whitespace


_HEAD_ONLY_START = frozenset({
    "base", "basefont", "bgsound", "link", "meta", "noframes", "script", "style", "template", "title",
})
_BLOCK_CLOSE_P = frozenset({
    "address", "article", "aside", "blockquote", "center", "details", "dialog", "dir", "div", "dl",
    "fieldset", "figcaption", "figure", "footer", "header", "hgroup", "main", "menu", "nav", "ol",
    "p", "search", "section", "summary", "ul",
})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_VOID_BODY_TAGS = frozenset({"area", "br", "embed", "img", "keygen", "wbr"})
_RAWTEXT_BODY_TAGS = frozenset({"noembed", "iframe"})
_FORMATTING_SIMPLE = frozenset({
    "b", "big", "code", "em", "font", "i", "s", "small", "strike", "strong", "tt", "u",
})
_ALL_FORMATTING_END = _FORMATTING_SIMPLE | frozenset({"a", "nobr"})
_APPLET_LIKE = frozenset({"applet", "marquee", "object"})
_BLOCK_END_TAGS = (_BLOCK_CLOSE_P - frozenset({"p"})) | frozenset({"button", "listing", "pre"})
_RUBY_TAGS = frozenset({"rb", "rtc"})
_RUBY_RP_RT = frozenset({"rp", "rt"})


def _merge_missing_attrs(target_el: Any, attrs: Dict[str, str]) -> None:
    for k, v in attrs.items():
        if k not in target_el.attrs:
            target_el.attrs[k] = v


def _close_open_tag_in_scope(tb: Any, tag: str, scope_kind: str = "default") -> None:
    if not tb.has_in_scope(tag, scope_kind):
        return
    tb.generate_implied_end_tags(exclude=tag)
    tb.pop_until_html(tag)


def _handle_li_start(tb: Any, attrs: Dict[str, str]) -> None:
    tb.frameset_ok = False
    for node in reversed(tb.open_elements):
        if node.namespace == NS_HTML and node.name == "li":
            tb.generate_implied_end_tags(exclude="li")
            tb.pop_until_html("li")
            break
        if tb.sets.is_special(node) and not (node.namespace == NS_HTML and node.name in ("address", "div", "p")):
            break
    if tb.has_in_scope("p", "button"):
        tb.close_p_element()
    tb.insert_element("li", attrs)


def _handle_dd_dt_start(tb: Any, tag: str, attrs: Dict[str, str]) -> None:
    tb.frameset_ok = False
    for node in reversed(tb.open_elements):
        if node.namespace == NS_HTML and node.name in ("dd", "dt"):
            tb.generate_implied_end_tags(exclude=node.name)
            tb.pop_until_html(node.name)
            break
        if tb.sets.is_special(node) and not (node.namespace == NS_HTML and node.name in ("address", "div", "p")):
            break
    if tb.has_in_scope("p", "button"):
        tb.close_p_element()
    tb.insert_element(tag, attrs)


def _handle_form_start(tb: Any, attrs: Dict[str, str]) -> None:
    in_tpl = bool(tb.template_modes) or any(
        el.namespace == NS_HTML and el.name == "template" for el in tb.open_elements
    )
    if tb.form_element is not None and not in_tpl:
        return
    if tb.has_in_scope("p", "button"):
        tb.close_p_element()
    el = tb.insert_element("form", attrs)
    if not in_tpl:
        tb.form_element = el


def _handle_select_start(tb: Any, attrs: Dict[str, str]) -> None:
    if tb.has_in_scope("select", "default"):
        tb.pop_until_html("select")
        return
    tb.reconstruct_active_formatting()
    tb.insert_element("select", attrs)
    tb.frameset_ok = False


def _handle_start_tag_media_and_forms(tb: Any, tag: str, attrs: Dict[str, str]) -> bool:
    if tag in _VOID_BODY_TAGS:
        tb.reconstruct_active_formatting()
        tb.insert_element(tag, attrs, push=False)
        tb.frameset_ok = False
        return True
    if tag == "input":
        if tb.fragment_context is not None and tb.fragment_context.namespace == NS_HTML and tb.fragment_context.name == "select":
            return True
        if tb.has_in_scope("select", "default"):
            tb.pop_until_html("select")
        tb.reconstruct_active_formatting()
        tb.insert_element("input", attrs, push=False)
        if attrs.get("type", "").lower() != "hidden":
            tb.frameset_ok = False
        return True
    if tag in ("param", "source", "track"):
        tb.insert_element(tag, attrs, push=False)
        return True
    if tag == "hr":
        if tb.has_in_scope("p", "button"):
            tb.close_p_element()
        if tb.has_in_scope("select", "default"):
            tb.generate_implied_end_tags()
        tb.insert_element("hr", attrs, push=False)
        tb.frameset_ok = False
        return True
    if tag == "image":
        tb.reconstruct_active_formatting()
        tb.insert_element("img", attrs, push=False)
        tb.frameset_ok = False
        return True
    if tag == "textarea":
        tb.insert_element("textarea", attrs)
        tb.ignore_lf = True
        tb.tokenizer.state = "RCDATA state"
        tb.original_insertion_mode = tb.insertion_mode
        tb.frameset_ok = False
        tb.insertion_mode = "text"
        return True
    if tag == "xmp":
        if tb.has_in_scope("p", "button"):
            tb.close_p_element()
        tb.reconstruct_active_formatting()
        tb.frameset_ok = False
        tb.parse_rawtext_or_rcdata("xmp", attrs, "RAWTEXT state")
        return True
    if tag in _RAWTEXT_BODY_TAGS or (tag == "noscript" and tb.scripting):
        tb.frameset_ok = False
        tb.parse_rawtext_or_rcdata(tag, attrs, "RAWTEXT state")
        return True
    if tag == "select":
        _handle_select_start(tb, attrs)
        return True
    if tag in ("optgroup", "option"):
        cur = tb.current_node()
        if cur is not None and cur.namespace == NS_HTML and cur.name == "option":
            tb.pop_current()
        if tag == "optgroup":
            cur2 = tb.current_node()
            if cur2 is not None and cur2.namespace == NS_HTML and cur2.name == "optgroup":
                tb.pop_current()
        tb.reconstruct_active_formatting()
        tb.insert_element(tag, attrs)
        return True
    if tag in _RUBY_TAGS:
        if tb.has_in_scope("ruby"):
            tb.generate_implied_end_tags()
        tb.insert_element(tag, attrs)
        return True
    if tag in _RUBY_RP_RT:
        if tb.has_in_scope("ruby"):
            tb.generate_implied_end_tags(exclude="rtc")
        tb.insert_element(tag, attrs)
        return True
    return False


def _handle_start_tag_body(tb: Any, tok: List[Any]) -> None:
    tag = tok[1]
    attrs = tok[2]
    self_closing = len(tok) > 3 and bool(tok[3])

    if tag == "html":
        if not any(el.namespace == NS_HTML and el.name == "template" for el in tb.open_elements):
            if tb.open_elements:
                _merge_missing_attrs(tb.open_elements[0], attrs)
        return
    if tag in _HEAD_ONLY_START:
        tb.mode_dispatch["in head"](tb, tok)
        return
    if tag == "body":
        if len(tb.open_elements) < 2 or tb.open_elements[1].name != "body":
            return
        if any(el.namespace == NS_HTML and el.name == "template" for el in tb.open_elements):
            return
        tb.frameset_ok = False
        _merge_missing_attrs(tb.open_elements[1], attrs)
        return
    if tag == "frameset":
        if len(tb.open_elements) < 2 or tb.open_elements[1].name != "body" or not tb.frameset_ok:
            return
        body_el = tb.open_elements[1]
        if body_el.parent is not None:
            body_el.parent.remove_child(body_el)
        while len(tb.open_elements) > 1:
            tb.pop_current()
        tb.insert_element("frameset", attrs)
        tb.insertion_mode = "in frameset"
        return
    if tag in _BLOCK_CLOSE_P:
        if tb.has_in_scope("p", "button"):
            tb.close_p_element()
        tb.insert_element(tag, attrs)
        return
    if tag in _HEADING_TAGS:
        if tb.has_in_scope("p", "button"):
            tb.close_p_element()
        cur = tb.current_node()
        if cur is not None and cur.namespace == NS_HTML and cur.name in _HEADING_TAGS:
            tb.pop_current()
        tb.insert_element(tag, attrs)
        return
    if tag in ("pre", "listing"):
        if tb.has_in_scope("p", "button"):
            tb.close_p_element()
        tb.insert_element(tag, attrs)
        tb.ignore_lf = True
        tb.frameset_ok = False
        return
    if tag == "form":
        _handle_form_start(tb, attrs)
        return
    if tag == "li":
        _handle_li_start(tb, attrs)
        return
    if tag in ("dd", "dt"):
        _handle_dd_dt_start(tb, tag, attrs)
        return
    if tag == "plaintext":
        if tb.has_in_scope("p", "button"):
            tb.close_p_element()
        tb.insert_element("plaintext", attrs)
        tb.tokenizer.state = "PLAINTEXT state"
        return
    if tag == "button":
        if tb.has_in_scope("button"):
            tb.generate_implied_end_tags()
            tb.pop_until_html("button")
        tb.reconstruct_active_formatting()
        tb.insert_element("button", attrs)
        tb.frameset_ok = False
        return
    if tag == "a":
        for entry in reversed(tb.active_formatting):
            if entry is None:
                break
            if entry.namespace == NS_HTML and entry.name == "a":
                tb.adoption_agency("a")
                if entry in tb.active_formatting:
                    tb.active_formatting.remove(entry)
                if entry in tb.open_elements:
                    tb.open_elements.remove(entry)
                break
        tb.reconstruct_active_formatting()
        el = tb.insert_element("a", attrs)
        tb.push_formatting_element(el)
        return
    if tag in _FORMATTING_SIMPLE:
        tb.reconstruct_active_formatting()
        el = tb.insert_element(tag, attrs)
        tb.push_formatting_element(el)
        return
    if tag == "nobr":
        tb.reconstruct_active_formatting()
        if tb.has_in_scope("nobr"):
            tb.adoption_agency("nobr")
            tb.reconstruct_active_formatting()
        el = tb.insert_element("nobr", attrs)
        tb.push_formatting_element(el)
        return
    if tag in _APPLET_LIKE:
        tb.reconstruct_active_formatting()
        tb.insert_element(tag, attrs)
        tb.push_formatting_marker()
        tb.frameset_ok = False
        return
    if tag == "table":
        if tb.document.quirks_mode != "quirks" and tb.has_in_scope("p", "button"):
            tb.close_p_element()
        tb.insert_element("table", attrs)
        tb.frameset_ok = False
        tb.insertion_mode = "in table"
        return
    if _handle_start_tag_media_and_forms(tb, tag, attrs):
        return
    if tag == "math":
        tb.reconstruct_active_formatting()
        adj_attrs = tb.adjust_mathml_attrs(attrs)
        tb.insert_element("math", adj_attrs, namespace=NS_MATHML, push=not self_closing)
        return
    if tag == "svg":
        tb.reconstruct_active_formatting()
        adj_attrs = tb.adjust_svg_attrs(attrs)
        tb.insert_element("svg", adj_attrs, namespace=NS_SVG, push=not self_closing)
        return
    if tag in ("caption", "col", "colgroup", "frame", "head", "tbody", "td", "tfoot", "th", "thead", "tr"):
        return
    tb.reconstruct_active_formatting()
    tb.insert_element(tag, attrs)


def _handle_end_tag_body(tb: Any, tok: List[Any]) -> None:
    tag = tok[1]
    if tag == "template":
        tb.mode_dispatch["in head"](tb, tok)
        return
    if tag == "body":
        if not tb.has_in_scope("body"):
            return
        tb.insertion_mode = "after body"
        return
    if tag == "html":
        if not tb.has_in_scope("body"):
            return
        tb.insertion_mode = "after body"
        tb.process_token(tok)
        return
    if tag in _BLOCK_END_TAGS:
        _close_open_tag_in_scope(tb, tag)
        return
    if tag == "form":
        in_tpl = bool(tb.template_modes) or any(
            el.namespace == NS_HTML and el.name == "template" for el in tb.open_elements
        )
        if not in_tpl:
            node = tb.form_element
            tb.form_element = None
            if node is None or not tb.has_element_in_scope(node):
                return
            tb.generate_implied_end_tags()
            if node in tb.open_elements:
                tb.open_elements.remove(node)
                tb.sync_tokenizer_cdata()
        else:
            _close_open_tag_in_scope(tb, "form")
        return
    if tag == "p":
        if not tb.has_in_scope("p", "button"):
            tb.insert_element("p", {})
        tb.close_p_element()
        return
    if tag == "li":
        _close_open_tag_in_scope(tb, "li", "list_item")
        return
    if tag in ("dd", "dt"):
        _close_open_tag_in_scope(tb, tag)
        return
    if tag in _HEADING_TAGS:
        if not tb.has_in_scope(_HEADING_TAGS):
            return
        tb.generate_implied_end_tags()
        tb.pop_until_html(_HEADING_TAGS)
        return
    if tag in _ALL_FORMATTING_END:
        tb.adoption_agency(tag)
        return
    if tag in _APPLET_LIKE:
        if not tb.has_in_scope(tag):
            return
        tb.generate_implied_end_tags()
        tb.pop_until_html(tag)
        tb.clear_formatting_to_marker()
        return
    if tag == "br":
        tb.reconstruct_active_formatting()
        tb.insert_element("br", {}, push=False)
        tb.frameset_ok = False
        return
    tb._any_other_end_tag(tag)


def mode_in_body(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "Character":
        ch = tok[1]
        if ch == "\u0000":
            return
        tb.reconstruct_active_formatting()
        tb.insert_character(ch)
        if not is_ascii_whitespace(ord(ch)):
            tb.frameset_ok = False
        return
    if kind == "Comment":
        tb.insert_comment(tok[1])
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2])
        return
    if kind == "DOCTYPE":
        return
    if kind == "EOF":
        if tb.template_modes:
            tb.mode_dispatch["in template"](tb, tok)
            return
        tb.stop_parsing = True
        return
    if kind == "StartTag":
        _handle_start_tag_body(tb, tok)
        return
    if kind == "EndTag":
        _handle_end_tag_body(tb, tok)
