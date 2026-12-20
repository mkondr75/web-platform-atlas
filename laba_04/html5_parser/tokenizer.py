# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/tokenizer.py — Слой L2: Table-Driven HTML5 Tokenizer
(WHATWG HTML §13.2.5, 0 regex, 1-в-1 структура под перенос на C++).
Опирается на Слой L1 (input_stream.py + entities.py) и tokenizer_doctype.py.
"""

from typing import Any, Callable, Dict, List, Optional, Tuple

from entities import EntityTables, consume_character_reference
from input_stream import (
    InputStream,
    is_ascii_alpha,
    is_ascii_whitespace,
    preprocess_input_stream,
)
from tokenizer_doctype import DOCTYPE_COMMENT_STATES


def _is_ws(ch: str) -> bool:
    return is_ascii_whitespace(ord(ch))


def _state_data(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_eof()
    elif ch == "&":
        tok.emit_char(consume_character_reference(tok.stream, tok.tables, False, tok.emit_error))
    elif ch == "<":
        tok.state = "Tag open state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char(ch)
    else:
        tok.emit_char(ch)


def _state_rcdata(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_eof()
    elif ch == "&":
        tok.emit_char(consume_character_reference(tok.stream, tok.tables, False, tok.emit_error))
    elif ch == "<":
        tok.state = "RCDATA less-than sign state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
    else:
        tok.emit_char(ch)


def _state_rawtext(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_eof()
    elif ch == "<":
        tok.state = "RAWTEXT less-than sign state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
    else:
        tok.emit_char(ch)


def _state_script_data(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_eof()
    elif ch == "<":
        tok.state = "Script data less-than sign state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
    else:
        tok.emit_char(ch)


def _state_plaintext(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_eof()
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
    else:
        tok.emit_char(ch)


def _state_tag_open(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "!":
        tok.state = "Markup declaration open state"
    elif ch == "/":
        tok.state = "End tag open state"
    elif ch is not None and is_ascii_alpha(ch):
        tok.start_tag(is_end=False)
        tok.stream.reconsume()
        tok.state = "Tag name state"
    elif ch == "?":
        tok.temp_buffer = []
        tok.state = "Processing instruction open state"
    elif ch is None:
        tok.emit_error("eof-before-tag-name")
        tok.emit_char("<")
        tok.emit_eof()
    else:
        tok.emit_error("invalid-first-character-of-tag-name")
        tok.emit_char("<")
        tok.stream.reconsume()
        tok.state = "Data state"


def _state_end_tag_open(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is not None and is_ascii_alpha(ch):
        tok.start_tag(is_end=True)
        tok.stream.reconsume()
        tok.state = "Tag name state"
    elif ch == ">":
        tok.emit_error("missing-end-tag-name")
        tok.state = "Data state"
    elif ch is None:
        tok.emit_error("eof-before-tag-name")
        tok.emit_char("</")
        tok.emit_eof()
    else:
        tok.emit_error("invalid-first-character-of-tag-name")
        tok.cur_comment = []
        tok.stream.reconsume()
        tok.state = "Bogus comment state"


def _state_tag_name(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-tag")
        tok.emit_eof()
    elif _is_ws(ch):
        tok.state = "Before attribute name state"
    elif ch == "/":
        tok.state = "Self-closing start tag state"
    elif ch == ">":
        tok.state = "Data state"
        tok.emit_tag()
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.cur_tag_name.append("\ufffd")
    else:
        tok.cur_tag_name.append(ch.lower())


def _end_tag_open_helper(tok: "Html5Tokenizer", next_name_state: str, fallback_state: str) -> None:
    ch = tok.stream.consume()
    if ch is not None and is_ascii_alpha(ch):
        tok.start_tag(is_end=True)
        tok.stream.reconsume()
        tok.state = next_name_state
    else:
        tok.emit_char("</")
        if ch is not None:
            tok.stream.reconsume()
        tok.state = fallback_state


def _end_tag_name_helper(tok: "Html5Tokenizer", fallback_state: str) -> None:
    ch = tok.stream.consume()
    if ch is not None and _is_ws(ch) and tok.is_appropriate_end_tag():
        tok.state = "Before attribute name state"
    elif ch == "/" and tok.is_appropriate_end_tag():
        tok.state = "Self-closing start tag state"
    elif ch == ">" and tok.is_appropriate_end_tag():
        tok.state = "Data state"
        tok.emit_tag()
    elif ch is not None and is_ascii_alpha(ch):
        tok.cur_tag_name.append(ch.lower())
        tok.temp_buffer.append(ch)
    else:
        tok.emit_char("</" + "".join(tok.temp_buffer))
        if ch is not None:
            tok.stream.reconsume()
        tok.state = fallback_state


def _state_rcdata_lt(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "/":
        tok.temp_buffer = []
        tok.state = "RCDATA end tag open state"
    else:
        tok.emit_char("<")
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "RCDATA state"


def _state_rcdata_end_tag_open(tok: "Html5Tokenizer") -> None:
    _end_tag_open_helper(tok, "RCDATA end tag name state", "RCDATA state")


def _state_rcdata_end_tag_name(tok: "Html5Tokenizer") -> None:
    _end_tag_name_helper(tok, "RCDATA state")


def _state_rawtext_lt(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "/":
        tok.temp_buffer = []
        tok.state = "RAWTEXT end tag open state"
    else:
        tok.emit_char("<")
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "RAWTEXT state"


def _state_rawtext_end_tag_open(tok: "Html5Tokenizer") -> None:
    _end_tag_open_helper(tok, "RAWTEXT end tag name state", "RAWTEXT state")


def _state_rawtext_end_tag_name(tok: "Html5Tokenizer") -> None:
    _end_tag_name_helper(tok, "RAWTEXT state")


def _state_script_data_lt(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "/":
        tok.temp_buffer = []
        tok.state = "Script data end tag open state"
    elif ch == "!":
        tok.emit_char("<!")
        tok.state = "Script data escape start state"
    else:
        tok.emit_char("<")
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Script data state"


def _state_script_data_end_tag_open(tok: "Html5Tokenizer") -> None:
    _end_tag_open_helper(tok, "Script data end tag name state", "Script data state")


def _state_script_data_end_tag_name(tok: "Html5Tokenizer") -> None:
    _end_tag_name_helper(tok, "Script data state")


def _state_script_escape_start(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.emit_char("-")
        tok.state = "Script data escape start dash state"
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Script data state"


def _state_script_escape_start_dash(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.emit_char("-")
        tok.state = "Script data escaped dash dash state"
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Script data state"


def _state_script_escaped(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-script-html-comment-like-text")
        tok.emit_eof()
    elif ch == "-":
        tok.emit_char("-")
        tok.state = "Script data escaped dash state"
    elif ch == "<":
        tok.state = "Script data escaped less-than sign state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
    else:
        tok.emit_char(ch)


def _state_script_escaped_dash(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-script-html-comment-like-text")
        tok.emit_eof()
    elif ch == "-":
        tok.emit_char("-")
        tok.state = "Script data escaped dash dash state"
    elif ch == "<":
        tok.state = "Script data escaped less-than sign state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
        tok.state = "Script data escaped state"
    else:
        tok.emit_char(ch)
        tok.state = "Script data escaped state"


def _state_script_escaped_dash_dash(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-script-html-comment-like-text")
        tok.emit_eof()
    elif ch == "-":
        tok.emit_char("-")
    elif ch == "<":
        tok.state = "Script data escaped less-than sign state"
    elif ch == ">":
        tok.emit_char(">")
        tok.state = "Script data state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
        tok.state = "Script data escaped state"
    else:
        tok.emit_char(ch)
        tok.state = "Script data escaped state"


def _state_script_escaped_lt(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "/":
        tok.temp_buffer = []
        tok.state = "Script data escaped end tag open state"
    elif ch is not None and is_ascii_alpha(ch):
        tok.temp_buffer = []
        tok.emit_char("<")
        tok.stream.reconsume()
        tok.state = "Script data double escape start state"
    else:
        tok.emit_char("<")
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Script data escaped state"


def _state_script_escaped_end_tag_open(tok: "Html5Tokenizer") -> None:
    _end_tag_open_helper(tok, "Script data escaped end tag name state", "Script data escaped state")


def _state_script_escaped_end_tag_name(tok: "Html5Tokenizer") -> None:
    _end_tag_name_helper(tok, "Script data escaped state")


def _state_script_double_escape_start(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is not None and (_is_ws(ch) or ch in ("/", ">")):
        tok.emit_char(ch)
        if "".join(tok.temp_buffer) == "script":
            tok.state = "Script data double escaped state"
        else:
            tok.state = "Script data escaped state"
    elif ch is not None and is_ascii_alpha(ch):
        tok.temp_buffer.append(ch.lower())
        tok.emit_char(ch)
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Script data escaped state"


def _state_script_double_escaped(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-script-html-comment-like-text")
        tok.emit_eof()
    elif ch == "-":
        tok.emit_char("-")
        tok.state = "Script data double escaped dash state"
    elif ch == "<":
        tok.emit_char("<")
        tok.state = "Script data double escaped less-than sign state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
    else:
        tok.emit_char(ch)


def _state_script_double_escaped_dash(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-script-html-comment-like-text")
        tok.emit_eof()
    elif ch == "-":
        tok.emit_char("-")
        tok.state = "Script data double escaped dash dash state"
    elif ch == "<":
        tok.emit_char("<")
        tok.state = "Script data double escaped less-than sign state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
        tok.state = "Script data double escaped state"
    else:
        tok.emit_char(ch)
        tok.state = "Script data double escaped state"


def _state_script_double_escaped_dash_dash(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-script-html-comment-like-text")
        tok.emit_eof()
    elif ch == "-":
        tok.emit_char("-")
    elif ch == "<":
        tok.emit_char("<")
        tok.state = "Script data double escaped less-than sign state"
    elif ch == ">":
        tok.emit_char(">")
        tok.state = "Script data state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.emit_char("\ufffd")
        tok.state = "Script data double escaped state"
    else:
        tok.emit_char(ch)
        tok.state = "Script data double escaped state"


def _state_script_double_escaped_lt(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch == "/":
        tok.temp_buffer = []
        tok.emit_char("/")
        tok.state = "Script data double escape end state"
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Script data double escaped state"


def _state_script_double_escape_end(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is not None and (_is_ws(ch) or ch in ("/", ">")):
        tok.emit_char(ch)
        if "".join(tok.temp_buffer) == "script":
            tok.state = "Script data escaped state"
        else:
            tok.state = "Script data double escaped state"
    elif ch is not None and is_ascii_alpha(ch):
        tok.temp_buffer.append(ch.lower())
        tok.emit_char(ch)
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Script data double escaped state"


def _state_before_attr_name(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None or ch in ("/", ">"):
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "After attribute name state"
    elif _is_ws(ch):
        return
    elif ch == "=":
        tok.emit_error("unexpected-equals-sign-before-attribute-name")
        tok.start_attr(name="=")
        tok.state = "Attribute name state"
    else:
        tok.start_attr()
        tok.stream.reconsume()
        tok.state = "Attribute name state"


def _state_attr_name(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None or _is_ws(ch) or ch in ("/", ">"):
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "After attribute name state"
    elif ch == "=":
        tok.state = "Before attribute value state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.cur_attr_name.append("\ufffd")
    elif ch in ('"', "'", "<"):
        tok.emit_error("unexpected-character-in-attribute-name")
        tok.cur_attr_name.append(ch)
    else:
        tok.cur_attr_name.append(ch.lower())


def _state_after_attr_name(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-tag")
        tok.emit_eof()
    elif _is_ws(ch):
        return
    elif ch == "/":
        tok.finish_attr()
        tok.state = "Self-closing start tag state"
    elif ch == "=":
        tok.state = "Before attribute value state"
    elif ch == ">":
        tok.finish_attr()
        tok.state = "Data state"
        tok.emit_tag()
    else:
        tok.finish_attr()
        tok.start_attr()
        tok.stream.reconsume()
        tok.state = "Attribute name state"


def _state_before_attr_value(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is not None and _is_ws(ch):
        return
    if ch == '"':
        tok.state = "Attribute value (double-quoted) state"
    elif ch == "'":
        tok.state = "Attribute value (single-quoted) state"
    elif ch == ">":
        tok.emit_error("missing-attribute-value")
        tok.finish_attr()
        tok.state = "Data state"
        tok.emit_tag()
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Attribute value (unquoted) state"


def _attr_value_quoted(tok: "Html5Tokenizer", quote: str) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-tag")
        tok.emit_eof()
    elif ch == quote:
        tok.finish_attr()
        tok.state = "After attribute value (quoted) state"
    elif ch == "&":
        tok.cur_attr_val.append(consume_character_reference(tok.stream, tok.tables, True, tok.emit_error))
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.cur_attr_val.append("\ufffd")
    else:
        tok.cur_attr_val.append(ch)


def _state_attr_value_dq(tok: "Html5Tokenizer") -> None:
    _attr_value_quoted(tok, '"')


def _state_attr_value_sq(tok: "Html5Tokenizer") -> None:
    _attr_value_quoted(tok, "'")


def _state_attr_value_unquoted(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-tag")
        tok.emit_eof()
    elif _is_ws(ch):
        tok.finish_attr()
        tok.state = "Before attribute name state"
    elif ch == "&":
        tok.cur_attr_val.append(consume_character_reference(tok.stream, tok.tables, True, tok.emit_error))
    elif ch == ">":
        tok.finish_attr()
        tok.state = "Data state"
        tok.emit_tag()
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.cur_attr_val.append("\ufffd")
    elif ch in ('"', "'", "<", "=", "`"):
        tok.emit_error("unexpected-character-in-unquoted-attribute-value")
        tok.cur_attr_val.append(ch)
    else:
        tok.cur_attr_val.append(ch)


def _state_after_attr_value_quoted(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-tag")
        tok.emit_eof()
    elif _is_ws(ch):
        tok.state = "Before attribute name state"
    elif ch == "/":
        tok.state = "Self-closing start tag state"
    elif ch == ">":
        tok.state = "Data state"
        tok.emit_tag()
    else:
        tok.emit_error("missing-whitespace-between-attributes")
        tok.stream.reconsume()
        tok.state = "Before attribute name state"


def _state_self_closing_start_tag(tok: "Html5Tokenizer") -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-tag")
        tok.emit_eof()
    elif ch == ">":
        tok.cur_tag_self_closing = True
        tok.state = "Data state"
        tok.emit_tag()
    else:
        tok.emit_error("unexpected-solidus-in-tag")
        tok.stream.reconsume()
        tok.state = "Before attribute name state"


_CORE_STATES: Dict[str, Callable[["Html5Tokenizer"], None]] = {
    "Data state": _state_data,
    "RCDATA state": _state_rcdata,
    "RAWTEXT state": _state_rawtext,
    "Script data state": _state_script_data,
    "PLAINTEXT state": _state_plaintext,
    "Tag open state": _state_tag_open,
    "End tag open state": _state_end_tag_open,
    "Tag name state": _state_tag_name,
    "RCDATA less-than sign state": _state_rcdata_lt,
    "RCDATA end tag open state": _state_rcdata_end_tag_open,
    "RCDATA end tag name state": _state_rcdata_end_tag_name,
    "RAWTEXT less-than sign state": _state_rawtext_lt,
    "RAWTEXT end tag open state": _state_rawtext_end_tag_open,
    "RAWTEXT end tag name state": _state_rawtext_end_tag_name,
    "Script data less-than sign state": _state_script_data_lt,
    "Script data end tag open state": _state_script_data_end_tag_open,
    "Script data end tag name state": _state_script_data_end_tag_name,
    "Script data escape start state": _state_script_escape_start,
    "Script data escape start dash state": _state_script_escape_start_dash,
    "Script data escaped state": _state_script_escaped,
    "Script data escaped dash state": _state_script_escaped_dash,
    "Script data escaped dash dash state": _state_script_escaped_dash_dash,
    "Script data escaped less-than sign state": _state_script_escaped_lt,
    "Script data escaped end tag open state": _state_script_escaped_end_tag_open,
    "Script data escaped end tag name state": _state_script_escaped_end_tag_name,
    "Script data double escape start state": _state_script_double_escape_start,
    "Script data double escaped state": _state_script_double_escaped,
    "Script data double escaped dash state": _state_script_double_escaped_dash,
    "Script data double escaped dash dash state": _state_script_double_escaped_dash_dash,
    "Script data double escaped less-than sign state": _state_script_double_escaped_lt,
    "Script data double escape end state": _state_script_double_escape_end,
    "Before attribute name state": _state_before_attr_name,
    "Attribute name state": _state_attr_name,
    "After attribute name state": _state_after_attr_name,
    "Before attribute value state": _state_before_attr_value,
    "Attribute value (double-quoted) state": _state_attr_value_dq,
    "Attribute value (single-quoted) state": _state_attr_value_sq,
    "Attribute value (unquoted) state": _state_attr_value_unquoted,
    "After attribute value (quoted) state": _state_after_attr_value_quoted,
    "Self-closing start tag state": _state_self_closing_start_tag,
}

ALL_TOKENIZER_STATES: Dict[str, Callable[["Html5Tokenizer"], None]] = {}
ALL_TOKENIZER_STATES.update(_CORE_STATES)
ALL_TOKENIZER_STATES.update(DOCTYPE_COMMENT_STATES)


class Html5Tokenizer:
    """Единый table-driven токенизатор HTML5 (0 regex, C++-ready)."""

    def __init__(self, tables: EntityTables) -> None:
        self.tables = tables
        self.stream = InputStream("")
        self.state = "Data state"
        self.last_start_tag = ""
        self.allow_cdata = False
        self.done = False

        self.tokens: List[Any] = []
        self.errors: List[str] = []
        self._pending_chars: List[str] = []
        self._token_callback: Optional[Callable[[List[Any]], None]] = None

        self.cur_tag_is_end = False
        self.cur_tag_name: List[str] = []
        self.cur_tag_attrs: Dict[str, str] = {}
        self.cur_tag_self_closing = False
        self.cur_attr_active = False
        self.cur_attr_name: List[str] = []
        self.cur_attr_val: List[str] = []

        self.cur_comment: List[str] = []
        self.temp_buffer: List[str] = []

        self.doctype_name: Optional[List[str]] = None
        self.doctype_public: Optional[List[str]] = None
        self.doctype_system: Optional[List[str]] = None
        self.doctype_force_quirks = False

    def _emit_token(self, tok: List[Any]) -> None:
        if self._token_callback is not None:
            self._token_callback(tok)
        else:
            self.tokens.append(tok)

    def _flush_chars(self) -> None:
        if self._pending_chars:
            self._emit_token(["Character", "".join(self._pending_chars)])
            self._pending_chars = []

    def emit_char(self, text: str) -> None:
        if not text:
            return
        if self._token_callback is not None:
            for ch in text:
                self._token_callback(["Character", ch])
        else:
            self._pending_chars.append(text)

    def emit_error(self, code: str) -> None:
        self.errors.append(code)

    def emit_eof(self) -> None:
        self._flush_chars()
        if self._token_callback is not None:
            self._token_callback(["EOF"])
        self.done = True

    def start_tag(self, is_end: bool) -> None:
        self.cur_tag_is_end = is_end
        self.cur_tag_name = []
        self.cur_tag_attrs = {}
        self.cur_tag_self_closing = False
        self.cur_attr_active = False
        self.cur_attr_name = []
        self.cur_attr_val = []

    def start_attr(self, name: str = "") -> None:
        self.cur_attr_active = True
        self.cur_attr_name = [name] if name else []
        self.cur_attr_val = []

    def finish_attr(self) -> None:
        if not self.cur_attr_active:
            return
        attr_name = "".join(self.cur_attr_name)
        attr_val = "".join(self.cur_attr_val)
        if attr_name in self.cur_tag_attrs:
            self.emit_error("duplicate-attribute")
        else:
            self.cur_tag_attrs[attr_name] = attr_val
        self.cur_attr_active = False
        self.cur_attr_name = []
        self.cur_attr_val = []

    def is_appropriate_end_tag(self) -> bool:
        return bool(self.last_start_tag) and "".join(self.cur_tag_name) == self.last_start_tag

    def emit_tag(self) -> None:
        self._flush_chars()
        name = "".join(self.cur_tag_name)
        if self.cur_tag_is_end:
            if self.cur_tag_attrs:
                self.emit_error("end-tag-with-attributes")
            if self.cur_tag_self_closing:
                self.emit_error("end-tag-with-trailing-solidus")
            self._emit_token(["EndTag", name])
        else:
            self.last_start_tag = name
            if self.cur_tag_self_closing:
                self._emit_token(["StartTag", name, dict(self.cur_tag_attrs), True])
            else:
                self._emit_token(["StartTag", name, dict(self.cur_tag_attrs)])

    def emit_comment(self) -> None:
        self._flush_chars()
        self._emit_token(["Comment", "".join(self.cur_comment)])
        self.cur_comment = []

    def start_pi(self, target: str) -> None:
        self.cur_pi_target = target
        self.cur_pi_data: List[str] = []

    def emit_pi(self) -> None:
        self._flush_chars()
        self._emit_token(["ProcessingInstruction", self.cur_pi_target, "".join(self.cur_pi_data)])
        self.cur_pi_target = ""
        self.cur_pi_data = []

    def start_doctype(self, name: Optional[str] = None, force_quirks: bool = False) -> None:
        self.doctype_name = [name] if name is not None else None
        self.doctype_public = None
        self.doctype_system = None
        self.doctype_force_quirks = force_quirks

    def emit_doctype(self) -> None:
        self._flush_chars()
        name = "".join(self.doctype_name) if self.doctype_name is not None else None
        pub = "".join(self.doctype_public) if self.doctype_public is not None else None
        sys_id = "".join(self.doctype_system) if self.doctype_system is not None else None
        correctness = not self.doctype_force_quirks
        self._emit_token(["DOCTYPE", name, pub, sys_id, correctness])

    def tokenize(
        self,
        raw_input: str,
        initial_state: str = "Data state",
        last_start_tag: str = "",
        allow_cdata: bool = False,
        token_callback: Optional[Callable[[List[Any]], None]] = None,
    ) -> Tuple[List[Any], List[str]]:
        self.errors = []
        self.tokens = []
        self._pending_chars = []
        self._token_callback = token_callback
        self.done = False
        self.state = initial_state
        self.last_start_tag = last_start_tag
        self.allow_cdata = allow_cdata or (initial_state == "CDATA section state")

        clean = preprocess_input_stream(raw_input)
        self.stream = InputStream(clean, on_error=self.emit_error)

        while not self.done:
            handler = ALL_TOKENIZER_STATES.get(self.state)
            if handler is None:
                raise RuntimeError(f"Unknown tokenizer state: {self.state}")
            handler(self)

        return self.tokens, self.errors
