# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/input_stream.py — Слой L1: Input Stream Preprocessing
(WHATWG HTML #preprocessing-the-input-stream + WHATWG Infra code point predicates, 0 regex).
"""

from typing import Callable, List, Optional, Tuple


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

# WHATWG Infra #noncharacter: U+FDD0..U+FDEF or low 16 bits == 0xFFFE / 0xFFFF
def is_noncharacter(cp: int) -> bool:
    if 0xFDD0 <= cp <= 0xFDEF:
        return True
    low = cp & 0xFFFF
    return (low == 0xFFFE or low == 0xFFFF) and cp <= 0x10FFFF


def is_surrogate(cp: int) -> bool:
    return 0xD800 <= cp <= 0xDFFF


def is_c0_control(cp: int) -> bool:
    return 0x0000 <= cp <= 0x001F


def is_control(cp: int) -> bool:
    return is_c0_control(cp) or (0x007F <= cp <= 0x009F)


def is_ascii_whitespace(cp: int) -> bool:
    return cp in (0x0009, 0x000A, 0x000C, 0x000D, 0x0020)


def is_ascii_digit(ch: str) -> bool:
    return len(ch) == 1 and "0" <= ch <= "9"


def is_ascii_upper_hex(ch: str) -> bool:
    return len(ch) == 1 and ("0" <= ch <= "9" or "A" <= ch <= "F")


def is_ascii_lower_hex(ch: str) -> bool:
    return len(ch) == 1 and ("0" <= ch <= "9" or "a" <= ch <= "f")


def is_ascii_hex_digit(ch: str) -> bool:
    return len(ch) == 1 and ch in _HEX_DIGITS


def is_ascii_upper_alpha(ch: str) -> bool:
    return len(ch) == 1 and "A" <= ch <= "Z"


def is_ascii_lower_alpha(ch: str) -> bool:
    return len(ch) == 1 and "a" <= ch <= "z"


def is_ascii_alpha(ch: str) -> bool:
    return len(ch) == 1 and ("A" <= ch <= "Z" or "a" <= ch <= "z")


def is_ascii_alphanumeric(ch: str) -> bool:
    return len(ch) == 1 and ("0" <= ch <= "9" or "A" <= ch <= "Z" or "a" <= ch <= "z")


def decode_double_escaped(text: str) -> str:
    """Декодирует \\uXXXX последовательности из doubleEscaped WPT-тестов (0 regex)."""
    out: List[str] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "\\" and i + 5 < n and text[i + 1] == "u":
            h = text[i + 2 : i + 6]
            if all(c in _HEX_DIGITS for c in h):
                out.append(chr(int(h, 16)))
                i += 6
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def preprocess_input_stream(
    raw_text: str,
    on_error: Optional[Callable[[str, int, int], None]] = None,
) -> str:
    """
    WHATWG HTML #preprocessing-the-input-stream:
    - Нормализует CRLF (\\r\\n) и одиночный CR (\\r) в LF (\\n).
    - Фиксирует surrogate-in-input-stream, noncharacter-in-input-stream,
      control-character-in-input-stream (кроме U+0000 NULL, ASCII whitespace и U+000B?
      По спеке: U+000B и прочие C0/C1 controls кроме ASCII whitespace и U+0000).
    """
    out: List[str] = []
    n = len(raw_text)
    i = 0
    line = 1
    col = 1
    while i < n:
        ch = raw_text[i]
        if ch == "\r":
            if i + 1 < n and raw_text[i + 1] == "\n":
                i += 2
            else:
                i += 1
            out.append("\n")
            line += 1
            col = 1
            continue
        if ch == "\n":
            out.append("\n")
            line += 1
            col = 1
            i += 1
            continue

        cp = ord(ch)
        if on_error is not None:
            if is_surrogate(cp):
                on_error("surrogate-in-input-stream", line, col)
            elif is_noncharacter(cp):
                on_error("noncharacter-in-input-stream", line, col)
            elif is_control(cp) and not is_ascii_whitespace(cp) and cp != 0x0000:
                on_error("control-character-in-input-stream", line, col)

        out.append(ch)
        col += 1
        i += 1
    return "".join(out)


class InputStream:
    """Детерминированный потоковый курсор по препроцессированному HTML (1-в-1 под C++)."""

    def __init__(self, text: str, on_error: Optional[Callable[[str], None]] = None) -> None:
        self.text = text
        self.length = len(text)
        self.pos = 0
        self._on_error = on_error
        self._max_checked_pos = -1

    def _check_char(self, idx: int, ch: str) -> None:
        if self._on_error is None or idx <= self._max_checked_pos:
            return
        self._max_checked_pos = idx
        cp = ord(ch)
        if is_surrogate(cp):
            self._on_error("surrogate-in-input-stream")
        elif is_noncharacter(cp):
            self._on_error("noncharacter-in-input-stream")
        elif is_control(cp) and not is_ascii_whitespace(cp) and cp != 0x0000:
            self._on_error("control-character-in-input-stream")

    def eof(self) -> bool:
        return self.pos >= self.length

    def consume(self) -> Optional[str]:
        if self.pos >= self.length:
            self.pos = self.length + 1
            return None
        idx = self.pos
        ch = self.text[idx]
        self.pos += 1
        self._check_char(idx, ch)
        return ch

    def reconsume(self) -> None:
        if self.pos > 0:
            self.pos -= 1

    def peek(self, offset: int = 0) -> Optional[str]:
        idx = self.pos + offset
        if 0 <= idx < self.length:
            return self.text[idx]
        return None

    def peek_slice(self, count: int) -> str:
        if count > 0 and self.pos < self.length:
            self._check_char(self.pos, self.text[self.pos])
        return self.text[self.pos : self.pos + count]

    def advance(self, count: int) -> None:
        end = min(self.length, self.pos + count)
        for idx in range(self.pos, end):
            self._check_char(idx, self.text[idx])
        self.pos = end

    def snapshot(self) -> int:
        return self.pos

    def restore(self, saved_pos: int) -> None:
        self.pos = saved_pos
