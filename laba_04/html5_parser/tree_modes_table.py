# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/tree_modes_table.py — Табличные и template-режимы вставки HTML5 §13.2.6.4:
in table, in table text, in caption, in column group, in table body,
in row, in cell, in template (0 regex).
"""

from typing import Any, Callable, Dict, List

from dom import NS_HTML
from input_stream import is_ascii_whitespace


def _is_ws_char(tok: List[Any]) -> bool:
    return tok[0] == "Character" and len(tok[1]) == 1 and is_ascii_whitespace(ord(tok[1]))


def _clear_stack_back_to(tb: Any, names: Any) -> None:
    while tb.open_elements:
        cur = tb.open_elements[-1]
        if cur.namespace == NS_HTML and cur.name in names:
            break
        tb.pop_current()


def _mode_in_table(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    cur = tb.current_node()
    if kind == "Character" and cur is not None and cur.namespace == NS_HTML and cur.name in (
        "table", "tbody", "template", "tfoot", "thead", "tr"
    ):
        tb.pending_table_chars = []
        tb.original_insertion_mode = tb.insertion_mode
        tb.insertion_mode = "in table text"
        tb.process_token(tok)
        return
    if kind == "Comment":
        tb.insert_comment(tok[1])
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2])
        return
    if kind == "DOCTYPE":
        return
    if kind == "StartTag":
        tag = tok[1]
        attrs = tok[2]
        if tag == "caption":
            _clear_stack_back_to(tb, ("table", "template", "html"))
            tb.push_formatting_marker()
            tb.insert_element("caption", attrs)
            tb.insertion_mode = "in caption"
            return
        if tag == "colgroup":
            _clear_stack_back_to(tb, ("table", "template", "html"))
            tb.insert_element("colgroup", attrs)
            tb.insertion_mode = "in column group"
            return
        if tag == "col":
            _clear_stack_back_to(tb, ("table", "template", "html"))
            tb.insert_element("colgroup", {})
            tb.insertion_mode = "in column group"
            tb.process_token(tok)
            return
        if tag in ("tbody", "tfoot", "thead"):
            _clear_stack_back_to(tb, ("table", "template", "html"))
            tb.insert_element(tag, attrs)
            tb.insertion_mode = "in table body"
            return
        if tag in ("td", "th", "tr"):
            _clear_stack_back_to(tb, ("table", "template", "html"))
            tb.insert_element("tbody", {})
            tb.insertion_mode = "in table body"
            tb.process_token(tok)
            return
        if tag == "table":
            if not tb.has_in_scope("table", "table"):
                return
            tb.pop_until_html("table")
            tb.reset_insertion_mode()
            tb.process_token(tok)
            return
        if tag in ("style", "script", "template"):
            tb.mode_dispatch["in head"](tb, tok)
            return
        if tag == "input":
            if attrs.get("type", "").lower() == "hidden":
                tb.insert_element("input", attrs, push=False)
                return
        if tag == "form":
            in_tpl = any(el.namespace == NS_HTML and el.name == "template" for el in tb.open_elements)
            if in_tpl or tb.form_element is not None:
                return
            tb.form_element = tb.insert_element("form", attrs, push=False)
            return
    if kind == "EndTag":
        tag = tok[1]
        if tag == "table":
            if not tb.has_in_scope("table", "table"):
                return
            tb.pop_until_html("table")
            tb.reset_insertion_mode()
            return
        if tag in ("body", "caption", "col", "colgroup", "html", "tbody", "td", "tfoot", "th", "thead", "tr"):
            return
        if tag == "template":
            tb.mode_dispatch["in head"](tb, tok)
            return
    if kind == "EOF":
        tb.mode_dispatch["in body"](tb, tok)
        return
    tb.foster_parenting = True
    tb.mode_dispatch["in body"](tb, tok)
    tb.foster_parenting = False


def _mode_in_table_text(tb: Any, tok: List[Any]) -> None:
    if tok[0] == "Character":
        if tok[1] == "\u0000":
            return
        tb.pending_table_chars.append(tok[1])
        return
    has_non_ws = any(not is_ascii_whitespace(ord(ch)) for ch in tb.pending_table_chars)
    if has_non_ws:
        tb.foster_parenting = True
        for ch in tb.pending_table_chars:
            tb.mode_dispatch["in body"](tb, ["Character", ch])
        tb.foster_parenting = False
    else:
        for ch in tb.pending_table_chars:
            tb.insert_character(ch)
    tb.pending_table_chars = []
    tb.insertion_mode = tb.original_insertion_mode
    tb.process_token(tok)


def _mode_in_caption(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "EndTag" and tok[1] == "caption":
        if not tb.has_in_scope("caption", "table"):
            return
        tb.generate_implied_end_tags()
        tb.pop_until_html("caption")
        tb.clear_formatting_to_marker()
        tb.insertion_mode = "in table"
        return
    if (kind == "StartTag" and tok[1] in ("caption", "col", "colgroup", "tbody", "td", "tfoot", "th", "thead", "tr")) or (
        kind == "EndTag" and tok[1] == "table"
    ):
        if not tb.has_in_scope("caption", "table"):
            return
        tb.generate_implied_end_tags()
        tb.pop_until_html("caption")
        tb.clear_formatting_to_marker()
        tb.insertion_mode = "in table"
        tb.process_token(tok)
        return
    if kind == "EndTag" and tok[1] in ("body", "col", "colgroup", "html", "tbody", "td", "tfoot", "th", "thead", "tr"):
        return
    tb.mode_dispatch["in body"](tb, tok)


def _mode_in_colgroup(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if _is_ws_char(tok):
        tb.insert_character(tok[1])
        return
    if kind == "Comment":
        tb.insert_comment(tok[1])
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2])
        return
    if kind == "DOCTYPE":
        return
    if kind == "StartTag":
        tag = tok[1]
        if tag == "html":
            tb.mode_dispatch["in body"](tb, tok)
            return
        if tag == "col":
            tb.insert_element("col", tok[2], push=False)
            return
        if tag == "template":
            tb.mode_dispatch["in head"](tb, tok)
            return
    if kind == "EndTag":
        tag = tok[1]
        if tag == "colgroup":
            cur = tb.current_node()
            if cur is None or cur.namespace != NS_HTML or cur.name != "colgroup":
                return
            tb.pop_current()
            tb.insertion_mode = "in table"
            return
        if tag == "col":
            return
        if tag == "template":
            tb.mode_dispatch["in head"](tb, tok)
            return
    if kind == "EOF":
        tb.mode_dispatch["in body"](tb, tok)
        return
    cur = tb.current_node()
    if cur is None or cur.namespace != NS_HTML or cur.name != "colgroup":
        return
    tb.pop_current()
    tb.insertion_mode = "in table"
    tb.process_token(tok)


def _mode_in_table_body(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "StartTag":
        tag = tok[1]
        if tag == "tr":
            _clear_stack_back_to(tb, ("tbody", "tfoot", "thead", "template", "html"))
            tb.insert_element("tr", tok[2])
            tb.insertion_mode = "in row"
            return
        if tag in ("th", "td"):
            _clear_stack_back_to(tb, ("tbody", "tfoot", "thead", "template", "html"))
            tb.insert_element("tr", {})
            tb.insertion_mode = "in row"
            tb.process_token(tok)
            return
        if tag in ("caption", "col", "colgroup", "tbody", "tfoot", "thead"):
            if not tb.has_in_scope(("tbody", "thead", "tfoot"), "table"):
                return
            _clear_stack_back_to(tb, ("tbody", "tfoot", "thead", "template", "html"))
            tb.pop_current()
            tb.insertion_mode = "in table"
            tb.process_token(tok)
            return
    if kind == "EndTag":
        tag = tok[1]
        if tag in ("tbody", "tfoot", "thead"):
            if not tb.has_in_scope(tag, "table"):
                return
            _clear_stack_back_to(tb, ("tbody", "tfoot", "thead", "template", "html"))
            tb.pop_current()
            tb.insertion_mode = "in table"
            return
        if tag == "table":
            if not tb.has_in_scope(("tbody", "thead", "tfoot"), "table"):
                return
            _clear_stack_back_to(tb, ("tbody", "tfoot", "thead", "template", "html"))
            tb.pop_current()
            tb.insertion_mode = "in table"
            tb.process_token(tok)
            return
        if tag in ("body", "caption", "col", "colgroup", "html", "td", "th", "tr"):
            return
    tb.mode_dispatch["in table"](tb, tok)


def _mode_in_row(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "StartTag":
        tag = tok[1]
        if tag in ("th", "td"):
            _clear_stack_back_to(tb, ("tr", "template", "html"))
            tb.insert_element(tag, tok[2])
            tb.insertion_mode = "in cell"
            tb.push_formatting_marker()
            return
        if tag in ("caption", "col", "colgroup", "tbody", "tfoot", "thead", "tr"):
            if not tb.has_in_scope("tr", "table"):
                return
            _clear_stack_back_to(tb, ("tr", "template", "html"))
            tb.pop_current()
            tb.insertion_mode = "in table body"
            tb.process_token(tok)
            return
    if kind == "EndTag":
        tag = tok[1]
        if tag == "tr":
            if not tb.has_in_scope("tr", "table"):
                return
            _clear_stack_back_to(tb, ("tr", "template", "html"))
            tb.pop_current()
            tb.insertion_mode = "in table body"
            return
        if tag == "table":
            if not tb.has_in_scope("tr", "table"):
                return
            _clear_stack_back_to(tb, ("tr", "template", "html"))
            tb.pop_current()
            tb.insertion_mode = "in table body"
            tb.process_token(tok)
            return
        if tag in ("tbody", "tfoot", "thead"):
            if not tb.has_in_scope(tag, "table") or not tb.has_in_scope("tr", "table"):
                return
            _clear_stack_back_to(tb, ("tr", "template", "html"))
            tb.pop_current()
            tb.insertion_mode = "in table body"
            tb.process_token(tok)
            return
        if tag in ("body", "caption", "col", "colgroup", "html", "td", "th"):
            return
    tb.mode_dispatch["in table"](tb, tok)


def _close_cell(tb: Any) -> None:
    tb.generate_implied_end_tags()
    tb.pop_until_html(("td", "th"))
    tb.clear_formatting_to_marker()
    tb.insertion_mode = "in row"


def _mode_in_cell(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "EndTag":
        tag = tok[1]
        if tag in ("td", "th"):
            if not tb.has_in_scope(tag, "table"):
                return
            tb.generate_implied_end_tags()
            tb.pop_until_html(tag)
            tb.clear_formatting_to_marker()
            tb.insertion_mode = "in row"
            return
        if tag in ("body", "caption", "col", "colgroup", "html"):
            return
        if tag in ("table", "tbody", "tfoot", "thead", "tr"):
            if not tb.has_in_scope(tag, "table"):
                return
            _close_cell(tb)
            tb.process_token(tok)
            return
    if kind == "StartTag" and tok[1] in ("caption", "col", "colgroup", "tbody", "td", "tfoot", "th", "thead", "tr"):
        if not tb.has_in_scope(("td", "th"), "table"):
            return
        _close_cell(tb)
        tb.process_token(tok)
        return
    tb.mode_dispatch["in body"](tb, tok)


def _mode_in_template(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind in ("Character", "Comment", "ProcessingInstruction", "DOCTYPE"):
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "StartTag":
        tag = tok[1]
        if tag in ("base", "basefont", "bgsound", "link", "meta", "noframes", "script", "style", "template", "title"):
            tb.mode_dispatch["in head"](tb, tok)
            return
        if tag in ("caption", "colgroup", "tbody", "tfoot", "thead"):
            tb.template_modes.pop()
            tb.template_modes.append("in table")
            tb.insertion_mode = "in table"
            tb.process_token(tok)
            return
        if tag == "col":
            tb.template_modes.pop()
            tb.template_modes.append("in column group")
            tb.insertion_mode = "in column group"
            tb.process_token(tok)
            return
        if tag == "tr":
            tb.template_modes.pop()
            tb.template_modes.append("in table body")
            tb.insertion_mode = "in table body"
            tb.process_token(tok)
            return
        if tag in ("td", "th"):
            tb.template_modes.pop()
            tb.template_modes.append("in row")
            tb.insertion_mode = "in row"
            tb.process_token(tok)
            return
        tb.template_modes.pop()
        tb.template_modes.append("in body")
        tb.insertion_mode = "in body"
        tb.process_token(tok)
        return
    if kind == "EndTag":
        if tok[1] == "template":
            tb.mode_dispatch["in head"](tb, tok)
        return
    if kind == "EOF":
        if not any(el.namespace == NS_HTML and el.name == "template" for el in tb.open_elements):
            tb.stop_parsing = True
            return
        tb.pop_until_html("template")
        tb.clear_formatting_to_marker()
        if tb.template_modes:
            tb.template_modes.pop()
        tb.reset_insertion_mode()
        tb.process_token(tok)


TABLE_AND_TEMPLATE_MODES: Dict[str, Callable[[Any, List[Any]], None]] = {
    "in table": _mode_in_table,
    "in table text": _mode_in_table_text,
    "in caption": _mode_in_caption,
    "in column group": _mode_in_colgroup,
    "in table body": _mode_in_table_body,
    "in row": _mode_in_row,
    "in cell": _mode_in_cell,
    "in template": _mode_in_template,
}
