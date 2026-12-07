"""Incrementally decode a leading JSON string field without exposing other fields."""

from __future__ import annotations

import json


class MarkdownFieldDecoder:
    """Read the first root property only; reordered properties defer to full validation.

    JSON escapes and UTF-16 surrogate pairs may cross provider delta boundaries.
    A complete JSON document must still be validated before publishing any actions.
    """

    def __init__(self, field: str = "analysis_markdown"):
        self.field = field
        self.started = False
        self.complete = False
        self._ignored = False
        self._prefix = ""
        self._escape = False
        self._unicode: str | None = None
        self._high: int | None = None

    def feed(self, chunk: str) -> str:
        if self.complete or self._ignored:
            return ""
        if not self.started:
            self._prefix += chunk
            root = self._prefix.lstrip()
            if not root:
                return ""
            if root[0] != "{":
                raise ValueError("Council output must be a JSON object")
            tail = root[1:].lstrip()
            try:
                key, end = json.JSONDecoder().raw_decode(tail)
            except json.JSONDecodeError:
                return ""
            if key != self.field:
                self._ignored = True
                self._prefix = ""
                return ""
            tail = tail[end:].lstrip()
            if not tail:
                return ""
            if tail[0] != ":":
                raise ValueError("Missing colon after council Markdown field")
            tail = tail[1:].lstrip()
            if not tail:
                return ""
            if tail[0] != '"':
                raise ValueError("Council Markdown must be a JSON string")
            self.started = True
            self._prefix = ""
            chunk = tail[1:]

        output: list[str] = []
        escapes = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
        for char in chunk:
            if self._unicode is not None:
                if char not in "0123456789abcdefABCDEF":
                    raise ValueError("Invalid JSON Unicode escape")
                self._unicode += char
                if len(self._unicode) == 4:
                    self._emit(int(self._unicode, 16), output)
                    self._unicode = None
            elif self._escape:
                self._escape = False
                if char == "u":
                    self._unicode = ""
                elif char in escapes:
                    self._emit(ord(escapes[char]), output)
                else:
                    raise ValueError("Invalid JSON string escape")
            elif char == "\\":
                self._escape = True
            elif char == '"':
                if self._high is not None:
                    raise ValueError("Unpaired Unicode surrogate")
                self.complete = True
                break
            elif ord(char) < 0x20:
                raise ValueError("Unescaped control character in JSON string")
            else:
                self._emit(ord(char), output)
        return "".join(output)

    def _emit(self, code: int, output: list[str]) -> None:
        if 0xD800 <= code <= 0xDBFF:
            if self._high is not None:
                raise ValueError("Unpaired Unicode surrogate")
            self._high = code
        elif 0xDC00 <= code <= 0xDFFF:
            if self._high is None:
                raise ValueError("Unpaired Unicode surrogate")
            output.append(chr(0x10000 + ((self._high - 0xD800) << 10) + code - 0xDC00))
            self._high = None
        else:
            if self._high is not None:
                raise ValueError("Unpaired Unicode surrogate")
            output.append(chr(code))

    def finish(self) -> None:
        if self.started and not self.complete:
            raise ValueError("Truncated council Markdown string")


def unique_json_object(pairs: list[tuple]) -> dict:
    """Reject duplicate keys so streamed text and final instructions cannot disagree."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate council JSON key: {key}")
        result[key] = value
    return result
