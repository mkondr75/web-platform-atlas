# -*- coding: utf-8 -*-
"""
laba_04/html5_parser/tokenizer_doctype.py — Состояния токенизатора HTML5 для
Markup declaration open, Comment*, Bogus comment, DOCTYPE* и CDATA* (WHATWG HTML §13.2.5, 0 regex).
"""

from typing import Any, Callable, Dict

from input_stream import is_ascii_alpha, is_ascii_alphanumeric, is_ascii_whitespace


def _is_ws(ch: str) -> bool:
    return is_ascii_whitespace(ord(ch))


def state_bogus_comment(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_comment()
        tok.emit_eof()
    elif ch == ">":
        tok.emit_comment()
        tok.state = "Data state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.cur_comment.append("\ufffd")
    else:
        tok.cur_comment.append(ch)


def state_markup_declaration_open(tok: Any) -> None:
    if tok.stream.peek_slice(2) == "--":
        tok.stream.advance(2)
        tok.cur_comment = []
        tok.state = "Comment start state"
    elif tok.stream.peek_slice(7).lower() == "doctype":
        tok.stream.advance(7)
        tok.state = "DOCTYPE state"
    elif tok.stream.peek_slice(7) == "[CDATA[":
        tok.stream.advance(7)
        if tok.allow_cdata:
            tok.state = "CDATA section state"
        else:
            tok.emit_error("cdata-in-html-content")
            tok.cur_comment = list("[CDATA[")
            tok.state = "Bogus comment state"
    else:
        tok.emit_error("incorrectly-opened-comment")
        tok.cur_comment = []
        tok.state = "Bogus comment state"


def state_comment_start(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.state = "Comment start dash state"
    elif ch == ">":
        tok.emit_error("abrupt-closing-of-empty-comment")
        tok.emit_comment()
        tok.state = "Data state"
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Comment state"


def state_comment_start_dash(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.state = "Comment end state"
    elif ch == ">":
        tok.emit_error("abrupt-closing-of-empty-comment")
        tok.emit_comment()
        tok.state = "Data state"
    elif ch is None:
        tok.emit_error("eof-in-comment")
        tok.emit_comment()
        tok.emit_eof()
    else:
        tok.cur_comment.append("-")
        tok.stream.reconsume()
        tok.state = "Comment state"


def state_comment(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "<":
        tok.cur_comment.append(ch)
        tok.state = "Comment less-than sign state"
    elif ch == "-":
        tok.state = "Comment end dash state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.cur_comment.append("\ufffd")
    elif ch is None:
        tok.emit_error("eof-in-comment")
        tok.emit_comment()
        tok.emit_eof()
    else:
        tok.cur_comment.append(ch)


def state_comment_less_than_sign(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "!":
        tok.cur_comment.append(ch)
        tok.state = "Comment less-than sign bang state"
    elif ch == "<":
        tok.cur_comment.append(ch)
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Comment state"


def state_comment_less_than_sign_bang(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.state = "Comment less-than sign bang dash state"
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Comment state"


def state_comment_less_than_sign_bang_dash(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.state = "Comment less-than sign bang dash dash state"
    else:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Comment end dash state"


def state_comment_less_than_sign_bang_dash_dash(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == ">" or ch is None:
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "Comment end state"
    else:
        tok.emit_error("nested-comment")
        tok.stream.reconsume()
        tok.state = "Comment end state"


def state_comment_end_dash(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.state = "Comment end state"
    elif ch is None:
        tok.emit_error("eof-in-comment")
        tok.emit_comment()
        tok.emit_eof()
    else:
        tok.cur_comment.append("-")
        tok.stream.reconsume()
        tok.state = "Comment state"


def state_comment_end(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == ">":
        tok.emit_comment()
        tok.state = "Data state"
    elif ch == "!":
        tok.state = "Comment end bang state"
    elif ch == "-":
        tok.cur_comment.append("-")
    elif ch is None:
        tok.emit_error("eof-in-comment")
        tok.emit_comment()
        tok.emit_eof()
    else:
        tok.cur_comment.append("--")
        tok.stream.reconsume()
        tok.state = "Comment state"


def state_comment_end_bang(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "-":
        tok.cur_comment.append("--!")
        tok.state = "Comment end dash state"
    elif ch == ">":
        tok.emit_error("incorrectly-closed-comment")
        tok.emit_comment()
        tok.state = "Data state"
    elif ch is None:
        tok.emit_error("eof-in-comment")
        tok.emit_comment()
        tok.emit_eof()
    else:
        tok.cur_comment.append("--!")
        tok.stream.reconsume()
        tok.state = "Comment state"


def state_doctype(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.start_doctype(force_quirks=True)
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        tok.state = "Before DOCTYPE name state"
    elif ch == ">":
        tok.stream.reconsume()
        tok.state = "Before DOCTYPE name state"
    else:
        tok.emit_error("missing-whitespace-before-doctype-name")
        tok.stream.reconsume()
        tok.state = "Before DOCTYPE name state"


def state_before_doctype_name(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.start_doctype(force_quirks=True)
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        return
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.start_doctype(name="\ufffd")
        tok.state = "DOCTYPE name state"
    elif ch == ">":
        tok.emit_error("missing-doctype-name")
        tok.start_doctype(force_quirks=True)
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        tok.start_doctype(name=ch.lower())
        tok.state = "DOCTYPE name state"


def state_doctype_name(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        tok.state = "After DOCTYPE name state"
    elif ch == ">":
        tok.emit_doctype()
        tok.state = "Data state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        tok.doctype_name.append("\ufffd")
    else:
        tok.doctype_name.append(ch.lower())


def state_after_doctype_name(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        return
    elif ch == ">":
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        tok.stream.reconsume()
        peek6 = tok.stream.peek_slice(6).lower()
        if peek6 == "public":
            tok.stream.advance(6)
            tok.state = "After DOCTYPE public keyword state"
        elif peek6 == "system":
            tok.stream.advance(6)
            tok.state = "After DOCTYPE system keyword state"
        else:
            tok.emit_error("invalid-character-sequence-after-doctype-name")
            tok.doctype_force_quirks = True
            tok.state = "Bogus DOCTYPE state"


def state_after_doctype_public_keyword(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        tok.state = "Before DOCTYPE public identifier state"
    elif ch == '"':
        tok.emit_error("missing-whitespace-after-doctype-public-keyword")
        tok.doctype_public = []
        tok.state = "DOCTYPE public identifier (double-quoted) state"
    elif ch == "'":
        tok.emit_error("missing-whitespace-after-doctype-public-keyword")
        tok.doctype_public = []
        tok.state = "DOCTYPE public identifier (single-quoted) state"
    elif ch == ">":
        tok.emit_error("missing-doctype-public-identifier")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        tok.emit_error("missing-quote-before-doctype-public-identifier")
        tok.doctype_force_quirks = True
        tok.stream.reconsume()
        tok.state = "Bogus DOCTYPE state"


def state_before_doctype_public_identifier(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        return
    elif ch == '"':
        tok.doctype_public = []
        tok.state = "DOCTYPE public identifier (double-quoted) state"
    elif ch == "'":
        tok.doctype_public = []
        tok.state = "DOCTYPE public identifier (single-quoted) state"
    elif ch == ">":
        tok.emit_error("missing-doctype-public-identifier")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        tok.emit_error("missing-quote-before-doctype-public-identifier")
        tok.doctype_force_quirks = True
        tok.stream.reconsume()
        tok.state = "Bogus DOCTYPE state"


def _doctype_id_quoted(tok: Any, quote: str, target_attr: str, next_state: str, eof_err: str) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error(eof_err)
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif ch == quote:
        tok.state = next_state
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")
        getattr(tok, target_attr).append("\ufffd")
    elif ch == ">":
        tok.emit_error("abrupt-doctype-public-identifier" if target_attr == "doctype_public" else "abrupt-doctype-system-identifier")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        getattr(tok, target_attr).append(ch)


def state_doctype_public_dq(tok: Any) -> None:
    _doctype_id_quoted(tok, '"', "doctype_public", "After DOCTYPE public identifier state", "eof-in-doctype")


def state_doctype_public_sq(tok: Any) -> None:
    _doctype_id_quoted(tok, "'", "doctype_public", "After DOCTYPE public identifier state", "eof-in-doctype")


def state_after_doctype_public_identifier(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        tok.state = "Between DOCTYPE public and system identifiers state"
    elif ch == ">":
        tok.emit_doctype()
        tok.state = "Data state"
    elif ch == '"':
        tok.emit_error("missing-whitespace-between-doctype-public-and-system-identifiers")
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (double-quoted) state"
    elif ch == "'":
        tok.emit_error("missing-whitespace-between-doctype-public-and-system-identifiers")
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (single-quoted) state"
    else:
        tok.emit_error("missing-quote-before-doctype-system-identifier")
        tok.doctype_force_quirks = True
        tok.stream.reconsume()
        tok.state = "Bogus DOCTYPE state"


def state_between_doctype_pub_sys(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        return
    elif ch == ">":
        tok.emit_doctype()
        tok.state = "Data state"
    elif ch == '"':
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (double-quoted) state"
    elif ch == "'":
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (single-quoted) state"
    else:
        tok.emit_error("missing-quote-before-doctype-system-identifier")
        tok.doctype_force_quirks = True
        tok.stream.reconsume()
        tok.state = "Bogus DOCTYPE state"


def state_after_doctype_system_keyword(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        tok.state = "Before DOCTYPE system identifier state"
    elif ch == '"':
        tok.emit_error("missing-whitespace-after-doctype-system-keyword")
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (double-quoted) state"
    elif ch == "'":
        tok.emit_error("missing-whitespace-after-doctype-system-keyword")
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (single-quoted) state"
    elif ch == ">":
        tok.emit_error("missing-doctype-system-identifier")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        tok.emit_error("missing-quote-before-doctype-system-identifier")
        tok.doctype_force_quirks = True
        tok.stream.reconsume()
        tok.state = "Bogus DOCTYPE state"


def state_before_doctype_system_identifier(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        return
    elif ch == '"':
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (double-quoted) state"
    elif ch == "'":
        tok.doctype_system = []
        tok.state = "DOCTYPE system identifier (single-quoted) state"
    elif ch == ">":
        tok.emit_error("missing-doctype-system-identifier")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        tok.emit_error("missing-quote-before-doctype-system-identifier")
        tok.doctype_force_quirks = True
        tok.stream.reconsume()
        tok.state = "Bogus DOCTYPE state"


def state_doctype_system_dq(tok: Any) -> None:
    _doctype_id_quoted(tok, '"', "doctype_system", "After DOCTYPE system identifier state", "eof-in-doctype")


def state_doctype_system_sq(tok: Any) -> None:
    _doctype_id_quoted(tok, "'", "doctype_system", "After DOCTYPE system identifier state", "eof-in-doctype")


def state_after_doctype_system_identifier(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-doctype")
        tok.doctype_force_quirks = True
        tok.emit_doctype()
        tok.emit_eof()
    elif _is_ws(ch):
        return
    elif ch == ">":
        tok.emit_doctype()
        tok.state = "Data state"
    else:
        tok.emit_error("unexpected-character-after-doctype-system-identifier")
        tok.stream.reconsume()
        tok.state = "Bogus DOCTYPE state"


def state_bogus_doctype(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_doctype()
        tok.emit_eof()
    elif ch == ">":
        tok.emit_doctype()
        tok.state = "Data state"
    elif ch == "\u0000":
        tok.emit_error("unexpected-null-character")


def state_cdata_section(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is None:
        tok.emit_error("eof-in-cdata")
        tok.emit_eof()
    elif ch == "]":
        tok.state = "CDATA section bracket state"
    else:
        tok.emit_char(ch)


def state_cdata_section_bracket(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "]":
        tok.state = "CDATA section end state"
    else:
        tok.emit_char("]")
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "CDATA section state"


def state_cdata_section_end(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "]":
        tok.emit_char("]")
    elif ch == ">":
        tok.state = "Data state"
    else:
        tok.emit_char("]]")
        if ch is not None:
            tok.stream.reconsume()
        tok.state = "CDATA section state"


def _convert_temp_buffer_to_comment(tok: Any) -> None:
    tok.cur_comment = ["?"] + list(tok.temp_buffer)


def state_pi_open(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is not None and (is_ascii_alpha(ch) or ch == "_"):
        tok.stream.reconsume()
        tok.state = "Processing instruction target state"
    elif ch is None:
        tok.emit_error("eof-in-processing-instruction")
        tok.emit_eof()
    else:
        tok.emit_error("invalid-first-character-of-processing-instruction-target")
        _convert_temp_buffer_to_comment(tok)
        tok.stream.reconsume()
        tok.state = "Bogus comment state"


def state_pi_target(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is not None and (_is_ws(ch) or ch in ("?", ">")):
        target = "".join(tok.temp_buffer)
        if target.lower() in ("xml", "xml-stylesheet"):
            tok.emit_error("disallowed-processing-instruction-target")
            _convert_temp_buffer_to_comment(tok)
            tok.stream.reconsume()
            tok.state = "Bogus comment state"
        else:
            tok.start_pi(target)
            tok.stream.reconsume()
            tok.state = "After processing instruction target state"
    elif ch is not None and (is_ascii_alphanumeric(ch) or ch in ("-", "_")):
        tok.temp_buffer.append(ch)
    elif ch is None:
        tok.emit_error("eof-in-processing-instruction")
        tok.emit_eof()
    else:
        tok.emit_error("invalid-processing-instruction-target")
        _convert_temp_buffer_to_comment(tok)
        tok.stream.reconsume()
        tok.state = "Bogus comment state"


def state_after_pi_target(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch is not None and _is_ws(ch):
        return
    if ch is not None:
        tok.stream.reconsume()
    tok.state = "Processing instruction data state"


def state_pi_data(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == "?":
        tok.state = "Processing instruction questionable state"
    elif ch == ">":
        tok.emit_pi()
        tok.state = "Data state"
    elif ch is None:
        tok.emit_error("eof-in-processing-instruction")
        tok.emit_eof()
    else:
        tok.cur_pi_data.append(ch)


def state_pi_questionable(tok: Any) -> None:
    ch = tok.stream.consume()
    if ch == ">":
        tok.emit_pi()
        tok.state = "Data state"
    elif ch is None:
        tok.emit_error("eof-in-processing-instruction")
        tok.emit_eof()
    else:
        tok.cur_pi_data.append("?")
        tok.stream.reconsume()
        tok.state = "Processing instruction data state"


DOCTYPE_COMMENT_STATES: Dict[str, Callable[[Any], None]] = {
    "Bogus comment state": state_bogus_comment,
    "Markup declaration open state": state_markup_declaration_open,
    "Comment start state": state_comment_start,
    "Comment start dash state": state_comment_start_dash,
    "Comment state": state_comment,
    "Comment less-than sign state": state_comment_less_than_sign,
    "Comment less-than sign bang state": state_comment_less_than_sign_bang,
    "Comment less-than sign bang dash state": state_comment_less_than_sign_bang_dash,
    "Comment less-than sign bang dash dash state": state_comment_less_than_sign_bang_dash_dash,
    "Comment end dash state": state_comment_end_dash,
    "Comment end state": state_comment_end,
    "Comment end bang state": state_comment_end_bang,
    "DOCTYPE state": state_doctype,
    "Before DOCTYPE name state": state_before_doctype_name,
    "DOCTYPE name state": state_doctype_name,
    "After DOCTYPE name state": state_after_doctype_name,
    "After DOCTYPE public keyword state": state_after_doctype_public_keyword,
    "Before DOCTYPE public identifier state": state_before_doctype_public_identifier,
    "DOCTYPE public identifier (double-quoted) state": state_doctype_public_dq,
    "DOCTYPE public identifier (single-quoted) state": state_doctype_public_sq,
    "After DOCTYPE public identifier state": state_after_doctype_public_identifier,
    "Between DOCTYPE public and system identifiers state": state_between_doctype_pub_sys,
    "After DOCTYPE system keyword state": state_after_doctype_system_keyword,
    "Before DOCTYPE system identifier state": state_before_doctype_system_identifier,
    "DOCTYPE system identifier (double-quoted) state": state_doctype_system_dq,
    "DOCTYPE system identifier (single-quoted) state": state_doctype_system_sq,
    "After DOCTYPE system identifier state": state_after_doctype_system_identifier,
    "Bogus DOCTYPE state": state_bogus_doctype,
    "CDATA section state": state_cdata_section,
    "CDATA section bracket state": state_cdata_section_bracket,
    "CDATA section end state": state_cdata_section_end,
    "Processing instruction open state": state_pi_open,
    "Processing instruction target state": state_pi_target,
    "After processing instruction target state": state_after_pi_target,
    "Processing instruction data state": state_pi_data,
    "Processing instruction questionable state": state_pi_questionable,
}
