# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/tree_core.py — Ядро построителя DOM-дерева HTML5 (Слой L3):
стек открытых элементов, active formatting elements, scope-проверки,
foster parenting, Adoption Agency Algorithm (WHATWG HTML §13.2.6, 0 regex).
Все категории элементов грузятся из laba_04/out/html5_spec_tables.json.
"""

import json
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from dom import (
    NS_HTML,
    NS_MATHML,
    NS_SVG,
    Comment,
    Document,
    DocumentFragment,
    DocumentType,
    Element,
    Node,
    ProcessingInstruction,
    Text,
)


class SpecElementSets:
    """Наборы категорий элементов, загруженные из SSOT html5_spec_tables.json."""

    def __init__(self, tables_json_path: str) -> None:
        with open(tables_json_path, "r", encoding="utf-8") as fh:
            bundle = json.load(fh)
        cats = bundle["element_categories"]
        sp = cats["special"]
        self.special_html: FrozenSet[str] = frozenset(sp["html"])
        self.special_mathml: FrozenSet[str] = frozenset(sp["mathml"])
        self.special_svg: FrozenSet[str] = frozenset(sp["svg"])
        self.formatting_html: FrozenSet[str] = frozenset(cats["formatting"]["html"])
        e2 = cats["elements_2"]
        self.void_html: FrozenSet[str] = frozenset(e2["void"]["elements"])
        self.rawtext_html: FrozenSet[str] = frozenset(e2["rawtext"]["elements"])
        self.rcdata_html: FrozenSet[str] = frozenset(e2["escapable_rawtext"]["elements"])

    def is_special(self, el: Element) -> bool:
        if el.namespace == NS_HTML:
            return el.name in self.special_html
        if el.namespace == NS_MATHML:
            return el.name in self.special_mathml
        if el.namespace == NS_SVG:
            return el.name in self.special_svg
        return False

    def is_formatting(self, el: Element) -> bool:
        return el.namespace == NS_HTML and el.name in self.formatting_html


_DEFAULT_SCOPE_HTML = frozenset({
    "applet", "caption", "html", "table", "td", "th", "marquee", "object", "template",
})
_DEFAULT_SCOPE_MATHML = frozenset({"mi", "mo", "mn", "ms", "mtext", "annotation-xml"})
_DEFAULT_SCOPE_SVG = frozenset({"foreignObject", "desc", "title"})
_LIST_ITEM_EXTRA_HTML = frozenset({"ol", "ul"})
_BUTTON_EXTRA_HTML = frozenset({"button"})
_TABLE_SCOPE_HTML = frozenset({"html", "table", "template"})
_FOSTER_TABLE_HTML = frozenset({"table", "tbody", "tfoot", "thead", "tr"})
_IMPLIED_END_TAGS = frozenset({"dd", "dt", "li", "optgroup", "option", "p", "rb", "rp", "rt", "rtc"})
_IMPLIED_END_THOROUGH = _IMPLIED_END_TAGS | frozenset({
    "caption", "colgroup", "tbody", "td", "tfoot", "th", "thead", "tr",
})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


class TreeBuilderCore:
    """Состояние и фундаментальные операции построителя дерева HTML5."""

    def __init__(
        self,
        elem_sets: SpecElementSets,
        tokenizer: Any,
        mode_dispatch: Dict[str, Callable[["TreeBuilderCore", List[Any]], None]],
        foreign_handler: Callable[["TreeBuilderCore", List[Any]], None],
    ) -> None:
        self.sets = elem_sets
        self.tokenizer = tokenizer
        self.mode_dispatch = mode_dispatch
        self.foreign_handler = foreign_handler
        self.reset(scripting=False, fragment_context=None)

    def reset(
        self,
        scripting: bool = False,
        fragment_context: Optional[Element] = None,
    ) -> None:
        self.document = Document()
        self.open_elements: List[Element] = []
        self.active_formatting: List[Optional[Element]] = []
        self.head_element: Optional[Element] = None
        self.form_element: Optional[Element] = None
        self.scripting = scripting
        self.frameset_ok = True
        self.foster_parenting = False
        self.insertion_mode = "initial"
        self.original_insertion_mode = "initial"
        self.template_modes: List[str] = []
        self.pending_table_chars: List[str] = []
        self.fragment_context: Optional[Element] = fragment_context
        self.ignore_lf = False
        self.stop_parsing = False

    def current_node(self) -> Optional[Element]:
        return self.open_elements[-1] if self.open_elements else None

    def adjusted_current_node(self) -> Optional[Element]:
        if len(self.open_elements) == 1 and self.fragment_context is not None:
            return self.fragment_context
        return self.current_node()

    def sync_tokenizer_cdata(self) -> None:
        adj = self.adjusted_current_node()
        self.tokenizer.allow_cdata = adj is not None and adj.namespace != NS_HTML

    def _is_scope_barrier(self, el: Element, scope_kind: str) -> bool:
        if scope_kind == "table":
            return el.namespace == NS_HTML and el.name in _TABLE_SCOPE_HTML
        if scope_kind == "select":
            return not (el.namespace == NS_HTML and el.name in ("optgroup", "option"))
        if el.namespace == NS_HTML:
            if el.name in _DEFAULT_SCOPE_HTML:
                return True
            if scope_kind == "list_item" and el.name in _LIST_ITEM_EXTRA_HTML:
                return True
            if scope_kind == "button" and el.name in _BUTTON_EXTRA_HTML:
                return True
            return False
        if el.namespace == NS_MATHML:
            return el.name in _DEFAULT_SCOPE_MATHML
        if el.namespace == NS_SVG:
            return el.name in _DEFAULT_SCOPE_SVG
        return False

    def has_in_scope(self, names: Any, scope_kind: str = "default") -> bool:
        target_set = {names} if isinstance(names, str) else names
        for el in reversed(self.open_elements):
            if el.namespace == NS_HTML and el.name in target_set:
                return True
            if self._is_scope_barrier(el, scope_kind):
                return False
        return False

    def has_element_in_scope(self, target: Element, scope_kind: str = "default") -> bool:
        for el in reversed(self.open_elements):
            if el is target:
                return True
            if self._is_scope_barrier(el, scope_kind):
                return False
        return False

    def _foster_insertion_location(self) -> Tuple[Node, Optional[Node]]:
        last_template_idx = -1
        last_table_idx = -1
        for i, el in enumerate(self.open_elements):
            if el.namespace == NS_HTML and el.name == "template":
                last_template_idx = i
            elif el.namespace == NS_HTML and el.name == "table":
                last_table_idx = i
        if last_template_idx >= 0 and (last_table_idx < 0 or last_template_idx > last_table_idx):
            tpl = self.open_elements[last_template_idx]
            assert tpl.template_content is not None
            return tpl.template_content, None
        if last_table_idx < 0:
            return self.open_elements[0], None
        table_el = self.open_elements[last_table_idx]
        if table_el.parent is not None:
            return table_el.parent, table_el
        prev_el = self.open_elements[last_table_idx - 1]
        if prev_el.template_content is not None:
            return prev_el.template_content, None
        return prev_el, None

    def appropriate_place(self, override_target: Optional[Element] = None) -> Tuple[Node, Optional[Node]]:
        target = override_target if override_target is not None else self.current_node()
        if target is None:
            return self.document, None
        if self.foster_parenting and target.namespace == NS_HTML and target.name in _FOSTER_TABLE_HTML:
            return self._foster_insertion_location()
        if target.template_content is not None:
            return target.template_content, None
        return target, None

    def insert_node(self, node: Node, override_target: Optional[Element] = None) -> Node:
        parent, before = self.appropriate_place(override_target)
        return parent.insert_before(node, before)

    def insert_element(
        self,
        name: str,
        attrs: Optional[Dict[str, str]] = None,
        namespace: str = NS_HTML,
        push: bool = True,
    ) -> Element:
        el = Element(name=name, namespace=namespace, attrs=attrs)
        self.insert_node(el)
        if push:
            self.open_elements.append(el)
            self.sync_tokenizer_cdata()
        return el

    def insert_character(self, ch: str) -> None:
        parent, before = self.appropriate_place()
        if isinstance(parent, Document):
            return
        if before is None:
            if parent.children and isinstance(parent.children[-1], Text):
                parent.children[-1].data += ch
                return
            parent.append_child(Text(ch))
        else:
            idx = parent.children.index(before)
            if idx > 0 and isinstance(parent.children[idx - 1], Text):
                parent.children[idx - 1].data += ch
                return
            parent.insert_before(Text(ch), before)

    def insert_comment(self, data: str, target: Optional[Node] = None) -> None:
        if target is not None:
            target.append_child(Comment(data))
        else:
            self.insert_node(Comment(data))

    def insert_pi(self, target_name: str, data: str, dest: Optional[Node] = None) -> None:
        if dest is not None:
            dest.append_child(ProcessingInstruction(target_name, data))
        else:
            self.insert_node(ProcessingInstruction(target_name, data))

    def pop_current(self) -> Element:
        el = self.open_elements.pop()
        self.sync_tokenizer_cdata()
        return el

    def pop_until_html(self, names: Any) -> Optional[Element]:
        target_set = {names} if isinstance(names, str) else names
        while self.open_elements:
            el = self.pop_current()
            if el.namespace == NS_HTML and el.name in target_set:
                return el
        return None

    def generate_implied_end_tags(self, exclude: str = "", thorough: bool = False) -> None:
        allowed = _IMPLIED_END_THOROUGH if thorough else _IMPLIED_END_TAGS
        while self.open_elements:
            cur = self.open_elements[-1]
            if cur.namespace == NS_HTML and cur.name in allowed and cur.name != exclude:
                self.pop_current()
            else:
                break

    def close_p_element(self) -> None:
        self.generate_implied_end_tags(exclude="p")
        self.pop_until_html("p")

    def push_formatting_marker(self) -> None:
        self.active_formatting.append(None)

    def push_formatting_element(self, el: Element) -> None:
        matches: List[int] = []
        for idx in range(len(self.active_formatting) - 1, -1, -1):
            entry = self.active_formatting[idx]
            if entry is None:
                break
            if entry.namespace == el.namespace and entry.name == el.name and entry.attrs == el.attrs:
                matches.append(idx)
        if len(matches) >= 3:
            del self.active_formatting[matches[-1]]
        self.active_formatting.append(el)

    def clear_formatting_to_marker(self) -> None:
        while self.active_formatting:
            entry = self.active_formatting.pop()
            if entry is None:
                break

    def reconstruct_active_formatting(self) -> None:
        if not self.active_formatting:
            return
        last = self.active_formatting[-1]
        if last is None or last in self.open_elements:
            return
        idx = len(self.active_formatting) - 1
        while idx > 0:
            prev = self.active_formatting[idx - 1]
            if prev is None or prev in self.open_elements:
                break
            idx -= 1
        while idx < len(self.active_formatting):
            entry = self.active_formatting[idx]
            assert entry is not None
            clone = self.insert_element(entry.name, dict(entry.attrs), entry.namespace)
            self.active_formatting[idx] = clone
            idx += 1

    def adoption_agency(self, subject: str) -> None:
        cur = self.current_node()
        if cur is not None and cur.namespace == NS_HTML and cur.name == subject:
            if cur not in self.active_formatting:
                self.pop_current()
                return
        for _outer in range(8):
            fmt_idx = -1
            for i in range(len(self.active_formatting) - 1, -1, -1):
                entry = self.active_formatting[i]
                if entry is None:
                    break
                if entry.namespace == NS_HTML and entry.name == subject:
                    fmt_idx = i
                    break
            if fmt_idx < 0:
                self._any_other_end_tag(subject)
                return
            fmt_el = self.active_formatting[fmt_idx]
            assert fmt_el is not None
            if fmt_el not in self.open_elements:
                del self.active_formatting[fmt_idx]
                return
            if not self.has_element_in_scope(fmt_el):
                return
            stack_idx = self.open_elements.index(fmt_el)
            furthest_idx = -1
            for i in range(stack_idx + 1, len(self.open_elements)):
                if self.sets.is_special(self.open_elements[i]):
                    furthest_idx = i
                    break
            if furthest_idx < 0:
                while len(self.open_elements) > stack_idx:
                    self.pop_current()
                del self.active_formatting[fmt_idx]
                return
            furthest_block = self.open_elements[furthest_idx]
            common_ancestor = self.open_elements[stack_idx - 1]
            bookmark = fmt_idx
            node_stack_idx = furthest_idx
            last_node: Node = furthest_block
            for inner in range(1, 1000):
                node_stack_idx -= 1
                node = self.open_elements[node_stack_idx]
                if node is fmt_el:
                    break
                in_af = node in self.active_formatting
                if inner > 3 and in_af:
                    af_pos = self.active_formatting.index(node)
                    del self.active_formatting[af_pos]
                    if af_pos < bookmark:
                        bookmark -= 1
                    in_af = False
                if not in_af:
                    del self.open_elements[node_stack_idx]
                    continue
                new_el = Element(node.name, node.namespace, dict(node.attrs))
                af_pos = self.active_formatting.index(node)
                self.active_formatting[af_pos] = new_el
                self.open_elements[node_stack_idx] = new_el
                node = new_el
                if last_node is furthest_block:
                    bookmark = af_pos + 1
                if last_node.parent is not None:
                    last_node.parent.remove_child(last_node)
                node.append_child(last_node)
                last_node = node
            if last_node.parent is not None:
                last_node.parent.remove_child(last_node)
            self.insert_node(last_node, override_target=common_ancestor)
            clone_fmt = Element(fmt_el.name, fmt_el.namespace, dict(fmt_el.attrs))
            for child in list(furthest_block.children):
                furthest_block.remove_child(child)
                clone_fmt.append_child(child)
            furthest_block.append_child(clone_fmt)
            old_af_pos = self.active_formatting.index(fmt_el)
            del self.active_formatting[old_af_pos]
            if old_af_pos < bookmark:
                bookmark -= 1
            self.active_formatting.insert(bookmark, clone_fmt)
            self.open_elements.remove(fmt_el)
            fb_pos = self.open_elements.index(furthest_block)
            self.open_elements.insert(fb_pos + 1, clone_fmt)
            self.sync_tokenizer_cdata()

    def _any_other_end_tag(self, name: str) -> None:
        for i in range(len(self.open_elements) - 1, -1, -1):
            node = self.open_elements[i]
            if node.namespace == NS_HTML and node.name == name:
                self.generate_implied_end_tags(exclude=name)
                while len(self.open_elements) > i:
                    self.pop_current()
                return
            if self.sets.is_special(node):
                return

    def reset_insertion_mode(self) -> None:
        last = False
        for i in range(len(self.open_elements) - 1, -1, -1):
            node = self.open_elements[i]
            if i == 0:
                last = True
                if self.fragment_context is not None:
                    node = self.fragment_context
            if node.namespace != NS_HTML:
                if last:
                    self.insertion_mode = "in body"
                    return
                continue
            nm = node.name
            if nm in ("td", "th") and not last:
                self.insertion_mode = "in cell"
                return
            if nm == "tr":
                self.insertion_mode = "in row"
                return
            if nm in ("tbody", "thead", "tfoot"):
                self.insertion_mode = "in table body"
                return
            if nm == "caption":
                self.insertion_mode = "in caption"
                return
            if nm == "colgroup":
                self.insertion_mode = "in column group"
                return
            if nm == "table":
                self.insertion_mode = "in table"
                return
            if nm == "template":
                self.insertion_mode = self.template_modes[-1] if self.template_modes else "in body"
                return
            if nm == "head" and not last:
                self.insertion_mode = "in head"
                return
            if nm == "body":
                self.insertion_mode = "in body"
                return
            if nm == "frameset":
                self.insertion_mode = "in frameset"
                return
            if nm == "html":
                self.insertion_mode = "before head" if self.head_element is None else "after head"
                return
            if last:
                self.insertion_mode = "in body"
                return

    def _is_mathml_text_integration(self, el: Element) -> bool:
        return el.namespace == NS_MATHML and el.name in ("mi", "mo", "mn", "ms", "mtext")

    def _is_html_integration(self, el: Element) -> bool:
        if el.namespace == NS_SVG and el.name in ("foreignObject", "desc", "title"):
            return True
        if el.namespace == NS_MATHML and el.name == "annotation-xml":
            enc = el.attrs.get("encoding", "").lower()
            return enc in ("text/html", "application/xhtml+xml")
        return False

    def _use_html_rules(self, tok: List[Any]) -> bool:
        if not self.open_elements:
            return True
        adj = self.adjusted_current_node()
        if adj is None or adj.namespace == NS_HTML:
            return True
        kind = tok[0]
        if kind == "EOF":
            return True
        if self._is_mathml_text_integration(adj):
            if kind == "StartTag" and tok[1] not in ("mglyph", "malignmark"):
                return True
            if kind == "Character":
                return True
        if adj.namespace == NS_MATHML and adj.name == "annotation-xml":
            if kind == "StartTag" and tok[1] == "svg":
                return True
        if self._is_html_integration(adj):
            if kind in ("StartTag", "Character"):
                return True
        return False

    def process_token(self, tok: List[Any]) -> None:
        if self.stop_parsing:
            return
        if self.ignore_lf:
            self.ignore_lf = False
            if tok[0] == "Character" and tok[1] == "\n":
                return
        if self._use_html_rules(tok):
            handler = self.mode_dispatch[self.insertion_mode]
            handler(self, tok)
        else:
            self.foreign_handler(self, tok)

    def parse_rawtext_or_rcdata(self, name: str, attrs: Dict[str, str], next_tok_state: str) -> None:
        self.insert_element(name, attrs)
        self.tokenizer.state = next_tok_state
        self.original_insertion_mode = self.insertion_mode
        self.insertion_mode = "text"
