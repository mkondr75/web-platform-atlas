# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/tree_foreign.py — Обработчик foreign content (SVG/MathML, §13.2.6.5)
и верхнеуровневый фасад Html5Parser (parse_document / parse_fragment, 0 regex).
"""

import json
from typing import Any, Callable, Dict, List, Optional

from dom import (
    NS_HTML,
    NS_MATHML,
    NS_SVG,
    Document,
    DocumentFragment,
    Element,
)
from entities import EntityTables
from input_stream import is_ascii_whitespace
from tokenizer import Html5Tokenizer
from tree_core import SpecElementSets, TreeBuilderCore
from tree_modes_body import mode_in_body
from tree_modes_head import HEAD_AND_DOC_MODES
from tree_modes_table import TABLE_AND_TEMPLATE_MODES


_BREAKOUT_HTML_TAGS = frozenset({
    "b", "big", "blockquote", "body", "br", "center", "code", "dd", "div", "dl", "dt", "em",
    "embed", "h1", "h2", "h3", "h4", "h5", "h6", "head", "hr", "i", "img", "li", "listing",
    "menu", "meta", "nobr", "ol", "p", "pre", "ruby", "s", "small", "span", "strong", "strike",
    "sub", "sup", "table", "tt", "u", "ul", "var",
})

_FOREIGN_NS_PREFIX_ATTRS: Dict[str, str] = {
    "xlink:actuate": "xlink actuate",
    "xlink:arcrole": "xlink arcrole",
    "xlink:href": "xlink href",
    "xlink:role": "xlink role",
    "xlink:show": "xlink show",
    "xlink:title": "xlink title",
    "xlink:type": "xlink type",
    "xml:lang": "xml lang",
    "xml:space": "xml space",
    "xmlns": "xmlns",
    "xmlns:xlink": "xmlns xlink",
}


def adjust_foreign_attrs(attrs: Dict[str, str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in attrs.items():
        mapped = _FOREIGN_NS_PREFIX_ATTRS.get(k, k)
        out[mapped] = v
    return out


def foreign_content_handler(tb: Any, tok: List[Any]) -> None:
    kind = tok[0]
    if kind == "Character":
        ch = tok[1]
        if ch == "\u0000":
            tb.insert_character("\ufffd")
            return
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
    if kind == "StartTag":
        tag = tok[1]
        attrs = tok[2]
        self_closing = len(tok) > 3 and bool(tok[3])
        is_font_break = tag == "font" and any(k in attrs for k in ("color", "face", "size"))
        if tag in _BREAKOUT_HTML_TAGS or is_font_break:
            while len(tb.open_elements) > 1:
                cur = tb.current_node()
                if cur is None or cur.namespace == NS_HTML:
                    break
                if tb._is_mathml_text_integration(cur) or tb._is_html_integration(cur):
                    break
                tb.pop_current()
            tb.mode_dispatch[tb.insertion_mode](tb, tok)
            return
        adj = tb.adjusted_current_node()
        ns = adj.namespace if adj is not None else NS_HTML
        if ns == NS_MATHML:
            final_name = tag
            final_attrs = tb.adjust_mathml_attrs(attrs)
        elif ns == NS_SVG:
            final_name = tb.adjust_svg_tag_name(tag)
            final_attrs = tb.adjust_svg_attrs(attrs)
        else:
            final_name = tag
            final_attrs = dict(attrs)
        tb.insert_element(final_name, final_attrs, namespace=ns, push=not self_closing)
        return
    if kind == "EndTag":
        tag = tok[1]
        if tag in ("br", "p"):
            while len(tb.open_elements) > 1:
                cur = tb.current_node()
                if cur is None or cur.namespace == NS_HTML:
                    break
                if tb._is_mathml_text_integration(cur) or tb._is_html_integration(cur):
                    break
                tb.pop_current()
            tb.mode_dispatch[tb.insertion_mode](tb, tok)
            return
        for i in range(len(tb.open_elements) - 1, -1, -1):
            node = tb.open_elements[i]
            if node.namespace == NS_HTML:
                tb.mode_dispatch[tb.insertion_mode](tb, tok)
                return
            if node.name.lower() == tag:
                while len(tb.open_elements) > i:
                    tb.pop_current()
                return


def _build_mode_dispatch() -> Dict[str, Callable[[Any, List[Any]], None]]:
    table: Dict[str, Callable[[Any, List[Any]], None]] = {}
    table.update(HEAD_AND_DOC_MODES)
    table.update(TABLE_AND_TEMPLATE_MODES)
    table["in body"] = mode_in_body
    return table


class Html5Parser:
    """Полный 3-слойный детерминированный HTML5-DOM парсер (L1 + L2 + L3, 0 regex)."""

    def __init__(self, tables_json_path: str) -> None:
        self.tables_json_path = tables_json_path
        self.entity_tables = EntityTables(tables_json_path)
        self.elem_sets = SpecElementSets(tables_json_path)
        with open(tables_json_path, "r", encoding="utf-8") as fh:
            bundle = json.load(fh)
        adj = bundle.get("foreign_adjustments", {})
        self.svg_tag_map: Dict[str, str] = dict(adj.get("svg_tags", {}))
        self.svg_attr_map: Dict[str, str] = dict(adj.get("svg_attrs", {}))
        self.mathml_attr_map: Dict[str, str] = dict(adj.get("mathml_attrs", {"definitionurl": "definitionURL"}))

        self.tokenizer = Html5Tokenizer(self.entity_tables)
        self.mode_dispatch = _build_mode_dispatch()
        self.tb = TreeBuilderCore(
            self.elem_sets,
            self.tokenizer,
            self.mode_dispatch,
            foreign_content_handler,
        )
        self.tb.adjust_svg_tag_name = lambda name: self.svg_tag_map.get(name, name)
        self.tb.adjust_svg_attrs = self._adjust_svg_attrs
        self.tb.adjust_mathml_attrs = self._adjust_mathml_attrs

    def _adjust_svg_attrs(self, attrs: Dict[str, str]) -> Dict[str, str]:
        step1 = {self.svg_attr_map.get(k, k): v for k, v in attrs.items()}
        return adjust_foreign_attrs(step1)

    def _adjust_mathml_attrs(self, attrs: Dict[str, str]) -> Dict[str, str]:
        step1 = {self.mathml_attr_map.get(k, k): v for k, v in attrs.items()}
        return adjust_foreign_attrs(step1)

    def parse_document(self, html: str, scripting: bool = False) -> Document:
        self.tb.reset(scripting=scripting, fragment_context=None)
        self.tokenizer.tokenize(
            html,
            initial_state="Data state",
            last_start_tag="",
            allow_cdata=False,
            token_callback=self.tb.process_token,
        )
        return self.tb.document

    def parse_fragment(self, html: str, context_spec: str, scripting: bool = False) -> DocumentFragment:
        parts = context_spec.strip().split(" ")
        if len(parts) == 2 and parts[0] == "svg":
            ctx = Element(parts[1], NS_SVG)
        elif len(parts) == 2 and parts[0] == "math":
            ctx = Element(parts[1], NS_MATHML)
        else:
            ctx = Element(parts[0], NS_HTML)

        self.tb.reset(scripting=scripting, fragment_context=ctx)
        root_html = Element("html", NS_HTML)
        self.tb.document.append_child(root_html)
        self.tb.open_elements.append(root_html)
        if ctx.namespace == NS_HTML and ctx.name == "template":
            self.tb.template_modes.append("in template")
        self.tb.reset_insertion_mode()
        self.tb.sync_tokenizer_cdata()

        init_state = "Data state"
        if ctx.namespace == NS_HTML:
            if ctx.name in ("title", "textarea"):
                init_state = "RCDATA state"
            elif ctx.name in ("style", "xmp", "iframe", "noembed", "noframes"):
                init_state = "RAWTEXT state"
            elif ctx.name == "script":
                init_state = "Script data state"
            elif ctx.name == "noscript" and scripting:
                init_state = "RAWTEXT state"
            elif ctx.name == "plaintext":
                init_state = "PLAINTEXT state"

        self.tokenizer.tokenize(
            html,
            initial_state=init_state,
            last_start_tag="",
            allow_cdata=(ctx.namespace != NS_HTML),
            token_callback=self.tb.process_token,
        )
        frag = DocumentFragment()
        for child in list(root_html.children):
            root_html.remove_child(child)
            frag.append_child(child)
        return frag
