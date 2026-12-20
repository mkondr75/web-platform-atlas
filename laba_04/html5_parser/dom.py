# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/dom.py — Слой L3: Минимальная объектная модель DOM +
канонический html5lib tree-dump сериализатор (0 regex, C++-ready __slots__).
"""

from typing import Dict, List, Optional, Tuple


NS_HTML = "http://www.w3.org/1999/xhtml"
NS_SVG = "http://www.w3.org/2000/svg"
NS_MATHML = "http://www.w3.org/1998/Math/MathML"
NS_XLINK = "http://www.w3.org/1999/xlink"
NS_XML = "http://www.w3.org/XML/1998/namespace"
NS_XMLNS = "http://www.w3.org/2000/xmlns/"


class Node:
    __slots__ = ("parent", "children")

    def __init__(self) -> None:
        self.parent: Optional["Node"] = None
        self.children: List["Node"] = []

    def append_child(self, node: "Node") -> "Node":
        if node.parent is not None:
            node.parent.remove_child(node)
        node.parent = self
        self.children.append(node)
        return node

    def insert_before(self, node: "Node", ref: Optional["Node"]) -> "Node":
        if ref is None:
            return self.append_child(node)
        if node.parent is not None:
            node.parent.remove_child(node)
        idx = self.children.index(ref)
        node.parent = self
        self.children.insert(idx, node)
        return node

    def remove_child(self, node: "Node") -> None:
        self.children.remove(node)
        node.parent = None


class Document(Node):
    __slots__ = ("quirks_mode",)

    def __init__(self) -> None:
        super().__init__()
        self.quirks_mode: str = "no-quirks"


class DocumentFragment(Node):
    __slots__ = ()


class DocumentType(Node):
    __slots__ = ("name", "public_id", "system_id")

    def __init__(self, name: str = "", public_id: str = "", system_id: str = "") -> None:
        super().__init__()
        self.name = name
        self.public_id = public_id
        self.system_id = system_id


class Element(Node):
    __slots__ = ("name", "namespace", "attrs", "template_content")

    def __init__(
        self,
        name: str,
        namespace: str = NS_HTML,
        attrs: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__()
        self.name = name
        self.namespace = namespace
        # Ключ атрибута: либо простое имя ("href"), либо "xlink href" / "xml lang" / "xmlns xlink"
        self.attrs: Dict[str, str] = dict(attrs) if attrs else {}
        self.template_content: Optional[DocumentFragment] = (
            DocumentFragment() if (namespace == NS_HTML and name == "template") else None
        )


class Text(Node):
    __slots__ = ("data",)

    def __init__(self, data: str) -> None:
        super().__init__()
        self.data = data


class Comment(Node):
    __slots__ = ("data",)

    def __init__(self, data: str) -> None:
        super().__init__()
        self.data = data


class ProcessingInstruction(Node):
    __slots__ = ("target", "data")

    def __init__(self, target: str, data: str) -> None:
        super().__init__()
        self.target = target
        self.data = data


def _format_elem_name(el: Element) -> str:
    if el.namespace == NS_SVG:
        return f"svg {el.name}"
    if el.namespace == NS_MATHML:
        return f"math {el.name}"
    return el.name


def _serialize_children(children: List[Node], depth: int, out: List[str]) -> None:
    prefix = "| " + ("  " * depth)
    child_prefix = "| " + ("  " * (depth + 1))
    i = 0
    n = len(children)
    while i < n:
        node = children[i]
        if isinstance(node, Text):
            parts = [node.data]
            while i + 1 < n and isinstance(children[i + 1], Text):
                i += 1
                parts.append(children[i].data)
            out.append(f'{prefix}"{"".join(parts)}"')
        elif isinstance(node, Comment):
            out.append(f"{prefix}<!-- {node.data} -->")
        elif isinstance(node, ProcessingInstruction):
            out.append(f"{prefix}<?{node.target} {node.data}?>")
        elif isinstance(node, DocumentType):
            if node.public_id or node.system_id:
                out.append(f'{prefix}<!DOCTYPE {node.name} "{node.public_id}" "{node.system_id}">')
            else:
                out.append(f"{prefix}<!DOCTYPE {node.name}>")
        elif isinstance(node, Element):
            out.append(f"{prefix}<{_format_elem_name(node)}>")
            for k in sorted(node.attrs.keys()):
                out.append(f'{child_prefix}{k}="{node.attrs[k]}"')
            if node.template_content is not None:
                out.append(f"{child_prefix}content")
                _serialize_children(node.template_content.children, depth + 2, out)
            else:
                _serialize_children(node.children, depth + 1, out)
        i += 1


def serialize_html5lib_tree(root: Node) -> str:
    """Сериализует Document или DocumentFragment в канонический формат WPT html5lib."""
    out: List[str] = []
    _serialize_children(root.children, 0, out)
    return "\n".join(out)
