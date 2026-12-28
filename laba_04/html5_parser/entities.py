# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/entities.py — Слой L1: Детерминированный декодер Character References
(WHATWG HTML #character-reference-state .. #numeric-character-reference-end-state, 0 regex).
Все 2 231 именованных сущностей и 27 Win-1252 замен загружаются из html5_spec_tables.json.
"""

import json
from typing import Any, Callable, Dict, List, Optional, Tuple

from input_stream import (
    InputStream,
    is_ascii_alphanumeric,
    is_ascii_digit,
    is_ascii_hex_digit,
    is_ascii_whitespace,
    is_control,
    is_noncharacter,
    is_surrogate,
)


class _TrieNode:
    __slots__ = ("children", "value", "key")

    def __init__(self) -> None:
        self.children: Dict[str, "_TrieNode"] = {}
        self.value: Optional[str] = None
        self.key: Optional[str] = None


class EntityTables:
    """Компилирует Trie по 2 231 сущностям и таблицу Win-1252 из html5_spec_tables.json."""

    def __init__(self, tables_json_path: str) -> None:
        with open(tables_json_path, "r", encoding="utf-8") as fh:
            bundle = json.load(fh)

        self.root = _TrieNode()
        self.named_count = 0
        named_map: Dict[str, Dict[str, Any]] = bundle["named_character_references"]
        for raw_key, entry in named_map.items():
            key = raw_key[1:] if raw_key.startswith("&") else raw_key
            chars = str(entry["characters"])
            node = self.root
            for ch in key:
                nxt = node.children.get(ch)
                if nxt is None:
                    nxt = _TrieNode()
                    node.children[ch] = nxt
                node = nxt
            node.value = chars
            node.key = key
            self.named_count += 1

        self.win1252_replacements: Dict[int, int] = {}
        raw_repl: Dict[str, int] = bundle["numeric_character_reference_replacements"]
        for hex_key, target_cp in raw_repl.items():
            self.win1252_replacements[int(hex_key, 16)] = int(target_cp)

    def match_longest_named(self, stream: InputStream) -> Tuple[Optional[str], Optional[str]]:
        """
        Максимальное совпадение (maximum munch) в Trie начиная с текущей позиции stream.
        Если совпало — сдвигает stream.pos на длину совпавшего ключа и возвращает (key, chars).
        """
        start_pos = stream.pos
        node = self.root
        best_pos = -1
        best_key: Optional[str] = None
        best_val: Optional[str] = None

        cur_pos = start_pos
        text = stream.text
        length = stream.length
        while cur_pos < length:
            ch = text[cur_pos]
            nxt = node.children.get(ch)
            if nxt is None:
                break
            node = nxt
            cur_pos += 1
            if node.value is not None:
                best_pos = cur_pos
                best_key = node.key
                best_val = node.value

        if best_pos >= 0:
            stream.pos = best_pos
            return best_key, best_val
        return None, None


def _finalize_numeric_codepoint(
    code: int,
    tables: EntityTables,
    emit_error: Optional[Callable[[str], None]],
) -> str:
    """WHATWG HTML #numeric-character-reference-end-state."""
    if code == 0x00:
        if emit_error is not None:
            emit_error("null-character-reference")
        return "\ufffd"
    if code > 0x10FFFF:
        if emit_error is not None:
            emit_error("character-reference-outside-unicode-range")
        return "\ufffd"
    if is_surrogate(code):
        if emit_error is not None:
            emit_error("surrogate-character-reference")
        return "\ufffd"
    if is_noncharacter(code):
        if emit_error is not None:
            emit_error("noncharacter-character-reference")
        return chr(code)
    if code == 0x0D or (is_control(code) and not is_ascii_whitespace(code)):
        if emit_error is not None:
            emit_error("control-character-reference")
        replaced = tables.win1252_replacements.get(code)
        if replaced is not None:
            return chr(replaced)
    return chr(code)


def _consume_numeric_reference(
    stream: InputStream,
    tables: EntityTables,
    emit_error: Optional[Callable[[str], None]],
) -> str:
    """WHATWG HTML #numeric-character-reference-state .. #numeric-character-reference-end-state."""
    buf: List[str] = ["&", "#"]
    nxt = stream.peek()
    is_hex = nxt in ("x", "X")
    if is_hex:
        buf.append(stream.consume() or "")

    digits: List[str] = []
    code = 0
    while True:
        ch = stream.peek()
        if ch is None:
            break
        if is_hex:
            if not is_ascii_hex_digit(ch):
                break
            stream.consume()
            digits.append(ch)
            if code <= 0x110000:
                code = code * 16 + int(ch, 16)
        else:
            if not is_ascii_digit(ch):
                break
            stream.consume()
            digits.append(ch)
            if code <= 0x110000:
                code = code * 10 + (ord(ch) - 48)

    if not digits:
        if emit_error is not None:
            emit_error("absence-of-digits-in-numeric-character-reference")
        return "".join(buf)

    if stream.peek() == ";":
        stream.consume()
    else:
        if emit_error is not None:
            emit_error("missing-semicolon-after-character-reference")

    return _finalize_numeric_codepoint(code, tables, emit_error)


def consume_character_reference(
    stream: InputStream,
    tables: EntityTables,
    in_attribute: bool = False,
    emit_error: Optional[Callable[[str], None]] = None,
) -> str:
    """
    Вызывается сразу после того, как '&' уже потреблён из stream.
    Возвращает декодированную строку (или сырые символы при отсутствии/отмене совпадения).
    """
    nxt = stream.peek()
    if nxt is None:
        return "&"

    if nxt == "#":
        stream.consume()
        return _consume_numeric_reference(stream, tables, emit_error)

    if not is_ascii_alphanumeric(nxt):
        return "&"

    matched_key, matched_chars = tables.match_longest_named(stream)
    if matched_key is not None and matched_chars is not None:
        ends_semi = matched_key.endswith(";")
        after = stream.peek()
        if in_attribute and not ends_semi and after is not None and (after == "=" or is_ascii_alphanumeric(after)):
            return "&" + matched_key
        if not ends_semi and emit_error is not None:
            emit_error("missing-semicolon-after-character-reference")
        return matched_chars

    # Ambiguous ampersand state
    raw_alnum: List[str] = []
    while True:
        ch = stream.peek()
        if ch is not None and is_ascii_alphanumeric(ch):
            raw_alnum.append(stream.consume() or "")
        else:
            break
    if stream.peek() == ";":
        if emit_error is not None:
            emit_error("unknown-named-character-reference")
    return "&" + "".join(raw_alnum)
