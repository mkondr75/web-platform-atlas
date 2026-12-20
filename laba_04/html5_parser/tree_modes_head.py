# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/tree_modes_head.py — Режимы вставки HTML5 §13.2.6.4:
initial, before html, before head, in head, in head noscript, after head,
text, after body, in frameset, after frameset, after after body, after after frameset (0 regex).
"""

from typing import Any, Callable, Dict, List

from dom import NS_HTML, DocumentType
from input_stream import is_ascii_whitespace


def _is_ws_char(tok: List[Any]) -> bool:
    return tok[0] == "Character" and len(tok[1]) == 1 and is_ascii_whitespace(ord(tok[1]))

def _is_quirky_doctype(pub: str, sys_id: str) -> bool:
    p = pub.lower()
    s = sys_id.lower()
    if s == "http://www.ibm.com/data/dtd/v11/ibmxhtml1-transitional.dtd":
        return True
    if p in ("html", "-//w3o//dtd w3 html strict 3.0//en//", "-/w3c/dtd html 4.0 transitional/en"):
        return True
    if p.startswith("-//w3c//dtd html 3.") or p.startswith("-//w3c//dtd html 4.0 transitional//"):
        return True
    return False


def _mode_initial(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if _is_ws_char(tok):
        return
    if kind == "Comment":
        tb.insert_comment(tok[1], target=tb.document)
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2], dest=tb.document)
        return
    if kind == "DOCTYPE":
        name = tok[1] if tok[1] is not None else ""
        pub = tok[2] if tok[2] is not None else ""
        sys_id = tok[3] if tok[3] is not None else ""
        correct = bool(tok[4])
        tb.document.append_child(DocumentType(name, pub, sys_id))
        if not correct or name != "html" or _is_quirky_doctype(pub, sys_id):
            tb.document.quirks_mode = "quirks"
        tb.insertion_mode = "before html"
        return
    tb.document.quirks_mode = "quirks"
    tb.insertion_mode = "before html"
    tb.process_token(tok)


def _mode_before_html(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "DOCTYPE":
        return
    if kind == "Comment":
        tb.insert_comment(tok[1], target=tb.document)
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2], dest=tb.document)
        return
    if _is_ws_char(tok):
        return
    if kind == "StartTag" and tok[1] == "html":
        tb.insert_element("html", tok[2])
        tb.insertion_mode = "before head"
        return
    if kind == "EndTag" and tok[1] not in ("head", "body", "html", "br"):
        return
    tb.insert_element("html", {})
    tb.insertion_mode = "before head"
    tb.process_token(tok)


def _mode_before_head(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if _is_ws_char(tok):
        return
    if kind == "Comment":
        tb.insert_comment(tok[1])
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2])
        return
    if kind == "DOCTYPE":
        return
    if kind == "StartTag" and tok[1] == "html":
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "StartTag" and tok[1] == "head":
        tb.head_element = tb.insert_element("head", tok[2])
        tb.insertion_mode = "in head"
        return
    if kind == "EndTag" and tok[1] not in ("head", "body", "html", "br"):
        return
    tb.head_element = tb.insert_element("head", {})
    tb.insertion_mode = "in head"
    tb.process_token(tok)


def _mode_in_head(tb: Any, tok: List[Any]) -> None:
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
        attrs = tok[2]
        if tag == "html":
            tb.mode_dispatch["in body"](tb, tok)
            return
        if tag in ("base", "basefont", "bgsound", "link", "meta"):
            tb.insert_element(tag, attrs, push=False)
            return
        if tag == "title":
            tb.parse_rawtext_or_rcdata("title", attrs, "RCDATA state")
            return
        if tag in ("noframes", "style") or (tag == "noscript" and tb.scripting):
            tb.parse_rawtext_or_rcdata(tag, attrs, "RAWTEXT state")
            return
        if tag == "noscript" and not tb.scripting:
            tb.insert_element("noscript", attrs)
            tb.insertion_mode = "in head noscript"
            return
        if tag == "script":
            tb.parse_rawtext_or_rcdata("script", attrs, "Script data state")
            return
        if tag == "template":
            tb.insert_element("template", attrs)
            tb.push_formatting_marker()
            tb.insertion_mode = "in template"
            tb.template_modes.append("in template")
            return
        if tag == "head":
            return
    if kind == "EndTag":
        tag = tok[1]
        if tag == "head":
            tb.pop_current()
            tb.insertion_mode = "after head"
            return
        if tag == "template":
            if not any(el.namespace == NS_HTML and el.name == "template" for el in tb.open_elements):
                return
            tb.generate_implied_end_tags(thorough=True)
            tb.pop_until_html("template")
            tb.clear_formatting_to_marker()
            if tb.template_modes:
                tb.template_modes.pop()
            tb.reset_insertion_mode()
            return
        if tag not in ("body", "html", "br"):
            return
    tb.pop_current()
    tb.insertion_mode = "after head"
    tb.process_token(tok)


def _mode_in_head_noscript(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "DOCTYPE":
        return
    if kind == "StartTag" and tok[1] == "html":
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "EndTag" and tok[1] == "noscript":
        tb.pop_current()
        tb.insertion_mode = "in head"
        return
    if _is_ws_char(tok) or kind in ("Comment", "ProcessingInstruction"):
        tb.mode_dispatch["in head"](tb, tok)
        return
    if kind == "StartTag" and tok[1] in ("basefont", "bgsound", "link", "meta", "noframes", "style"):
        tb.mode_dispatch["in head"](tb, tok)
        return
    if kind == "StartTag" and tok[1] in ("head", "noscript"):
        return
    if kind == "EndTag" and tok[1] != "br":
        return
    tb.pop_current()
    tb.insertion_mode = "in head"
    tb.process_token(tok)


def _mode_after_head(tb: Any, tok: List[Any]) -> None:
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
        attrs = tok[2]
        if tag == "html":
            tb.mode_dispatch["in body"](tb, tok)
            return
        if tag == "body":
            tb.insert_element("body", attrs)
            tb.frameset_ok = False
            tb.insertion_mode = "in body"
            return
        if tag == "frameset":
            tb.insert_element("frameset", attrs)
            tb.insertion_mode = "in frameset"
            return
        if tag in ("base", "basefont", "bgsound", "link", "meta", "noframes", "script", "style", "template", "title"):
            if tb.head_element is not None:
                tb.open_elements.append(tb.head_element)
                tb.mode_dispatch["in head"](tb, tok)
                if tb.head_element in tb.open_elements:
                    tb.open_elements.remove(tb.head_element)
                    tb.sync_tokenizer_cdata()
            return
        if tag == "head":
            return
    if kind == "EndTag":
        if tok[1] == "template":
            tb.mode_dispatch["in head"](tb, tok)
            return
        if tok[1] not in ("body", "html", "br"):
            return
    tb.insert_element("body", {})
    tb.insertion_mode = "in body"
    tb.process_token(tok)


def _mode_text(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "Character":
        tb.insert_character(tok[1])
        return
    if kind == "EOF":
        tb.pop_current()
        tb.insertion_mode = tb.original_insertion_mode
        tb.process_token(tok)
        return
    if kind == "EndTag":
        tb.pop_current()
        tb.insertion_mode = tb.original_insertion_mode


def _mode_after_body(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if _is_ws_char(tok):
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "Comment":
        tb.insert_comment(tok[1], target=tb.open_elements[0])
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2], dest=tb.open_elements[0])
        return
    if kind == "DOCTYPE":
        return
    if kind == "StartTag" and tok[1] == "html":
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "EndTag" and tok[1] == "html":
        if tb.fragment_context is not None:
            return
        tb.insertion_mode = "after after body"
        return
    if kind == "EOF":
        tb.stop_parsing = True
        return
    tb.insertion_mode = "in body"
    tb.process_token(tok)


def _mode_in_frameset(tb: Any, tok: List[Any]) -> None:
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
        elif tag == "frameset":
            tb.insert_element("frameset", tok[2])
        elif tag == "frame":
            tb.insert_element("frame", tok[2], push=False)
        elif tag == "noframes":
            tb.mode_dispatch["in head"](tb, tok)
        return
    if kind == "EndTag" and tok[1] == "frameset":
        cur = tb.current_node()
        if cur is not None and cur is tb.open_elements[0]:
            return
        tb.pop_current()
        cur2 = tb.current_node()
        if tb.fragment_context is None and (cur2 is None or cur2.name != "frameset"):
            tb.insertion_mode = "after frameset"
        return
    if kind == "EOF":
        tb.stop_parsing = True


def _mode_after_frameset(tb: Any, tok: List[Any]) -> None:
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
    if kind == "StartTag" and tok[1] == "html":
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "EndTag" and tok[1] == "html":
        tb.insertion_mode = "after after frameset"
        return
    if kind == "StartTag" and tok[1] == "noframes":
        tb.mode_dispatch["in head"](tb, tok)
        return
    if kind == "EOF":
        tb.stop_parsing = True


def _mode_after_after_body(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "Comment":
        tb.insert_comment(tok[1], target=tb.document)
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2], dest=tb.document)
        return
    if kind == "DOCTYPE" or _is_ws_char(tok) or (kind == "StartTag" and tok[1] == "html"):
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "EOF":
        tb.stop_parsing = True
        return
    tb.insertion_mode = "in body"
    tb.process_token(tok)


def _mode_after_after_frameset(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "Comment":
        tb.insert_comment(tok[1], target=tb.document)
        return
    if kind == "ProcessingInstruction":
        tb.insert_pi(tok[1], tok[2], dest=tb.document)
        return
    if kind == "DOCTYPE" or _is_ws_char(tok) or (kind == "StartTag" and tok[1] == "html"):
        tb.mode_dispatch["in body"](tb, tok)
        return
    if kind == "EOF":
        tb.stop_parsing = True
        return
    if kind == "StartTag" and tok[1] == "noframes":
        tb.mode_dispatch["in head"](tb, tok)


HEAD_AND_DOC_MODES: Dict[str, Callable[[Any, List[Any]], None]] = {
    "initial": _mode_initial,
    "before html": _mode_before_html,
    "before head": _mode_before_head,
    "in head": _mode_in_head,
    "in head noscript": _mode_in_head_noscript,
    "after head": _mode_after_head,
    "text": _mode_text,
    "after body": _mode_after_body,
    "in frameset": _mode_in_frameset,
    "after frameset": _mode_after_frameset,
    "after after body": _mode_after_after_body,
    "after after frameset": _mode_after_after_frameset,
}
