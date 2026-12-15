"""HL7 version 2 messages: parse, read fields, escape and serialise.

An HL7 v2 message is plain text. Segments are separated by carriage returns,
fields by ``|``, repetitions by ``~``, components by ``^`` and subcomponents
by ``&``:

    MSH|^~\\&|HIMS|CITYHOSP|BRIDGE|CITYHOSP|20261215093000||ADT^A04^ADT_A01|MSG000001|P|2.5
    PID|1||MRN000123^^^CITYHOSP^MR||Kumar^Ravi||19850312|M

Two details make HL7 easy to get wrong:

* The delimiters are not fixed. The message declares them itself: the 4th
  character is the field separator, and MSH-2 lists the other four. A parser
  must read them from each message.
* MSH is numbered differently from every other segment. MSH-1 *is* the field
  separator character, so after splitting on ``|``, MSH fields are shifted by
  one. ``Segment`` hides that so ``field(n)`` means "HL7 field n" everywhere.

Values can contain the delimiters only in escaped form (``\\F\\`` for ``|``
and so on). Splitting always happens on the raw text first, and unescaping
happens last, per value. The other order would split on delimiters that were
escaped on purpose.
"""

from __future__ import annotations

import re
from typing import NamedTuple

SEGMENT_SEPARATOR = "\r"
_SEGMENT_NAME = re.compile(r"[A-Z][A-Z0-9]{2}\Z")


class HL7Error(ValueError):
    """The text is not a usable HL7 v2 message."""


class Encoding(NamedTuple):
    field: str = "|"
    component: str = "^"
    repetition: str = "~"
    escape: str = "\\"
    subcomponent: str = "&"

    @property
    def msh2(self) -> str:
        return self.component + self.repetition + self.escape + self.subcomponent


DEFAULT_ENCODING = Encoding()


# --- escaping ---------------------------------------------------------------------------


def unescape(value: str, enc: Encoding = DEFAULT_ENCODING) -> str:
    """Turn HL7 escape sequences back into the characters they stand for."""
    esc = enc.escape
    if esc not in value:
        return value  # the common case: nothing to do
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch != esc:
            out.append(ch)
            i += 1
            continue
        end = value.find(esc, i + 1)
        if end == -1:  # an unterminated escape: keep the rest literally
            out.append(value[i:])
            break
        out.append(_decode_escape(value[i + 1 : end], enc))
        i = end + 1
    return "".join(out)


def _decode_escape(code: str, enc: Encoding) -> str:
    simple = {"F": enc.field, "S": enc.component, "T": enc.subcomponent, "R": enc.repetition, "E": enc.escape}
    if code in simple:
        return simple[code]
    if code == ".br":
        return "\n"
    if code in ("H", "N"):  # highlighting on/off: formatting only
        return ""
    if code.startswith("X") and len(code) > 1:
        try:
            return bytes.fromhex(code[1:]).decode("utf-8", errors="replace")
        except ValueError:
            pass
    # Character-set switches (\C..\, \M..\) and anything unknown: keep the text, never lose data.
    return f"{enc.escape}{code}{enc.escape}"


def escape(value: str, enc: Encoding = DEFAULT_ENCODING) -> str:
    """Escape a value so it can be placed inside a field."""
    esc = enc.escape
    value = value.replace(esc, f"{esc}E{esc}")  # first, or the escapes below would be escaped again
    value = value.replace(enc.field, f"{esc}F{esc}")
    value = value.replace(enc.component, f"{esc}S{esc}")
    value = value.replace(enc.repetition, f"{esc}R{esc}")
    value = value.replace(enc.subcomponent, f"{esc}T{esc}")
    value = value.replace("\r", f"{esc}X0D{esc}").replace("\n", f"{esc}.br{esc}")
    return value


# --- segments and messages --------------------------------------------------------------


class Segment:
    """One segment. ``field(n)`` uses HL7 numbering for every segment type, MSH included."""

    __slots__ = ("name", "_fields", "enc")

    def __init__(self, name: str, fields: list[str], enc: Encoding) -> None:
        self.name = name
        self._fields = fields  # _fields[0] is the name; _fields[n] is field n
        self.enc = enc

    def field(self, n: int) -> str:
        """Field n as raw (still escaped) text, or "" if the segment is shorter."""
        return self._fields[n] if n < len(self._fields) else ""

    def repetitions(self, n: int) -> list[str]:
        """The repetitions of field n, raw. MSH-1 and MSH-2 are never split."""
        raw = self.field(n)
        if not raw:
            return []
        if self.name == "MSH" and n <= 2:
            return [raw]
        return raw.split(self.enc.repetition)

    def components(self, n: int, rep: int = 0) -> list[str]:
        """Components of one repetition of field n, unescaped (first subcomponent of each)."""
        reps = self.repetitions(n)
        if rep >= len(reps):
            return []
        if self.name == "MSH" and n <= 2:
            return [reps[rep]]
        enc = self.enc
        return [unescape(c.split(enc.subcomponent)[0], enc) for c in reps[rep].split(enc.component)]

    def get(self, n: int, component: int = 1, rep: int = 0) -> str:
        """One value: field n, component (1-based), repetition (0-based). "" if absent."""
        comps = self.components(n, rep)
        return comps[component - 1] if component <= len(comps) else ""

    def all_components(self, n: int) -> list[list[str]]:
        """Every repetition of field n, each as its list of components."""
        return [self.components(n, r) for r in range(len(self.repetitions(n)))]

    def encode(self) -> str:
        if self.name == "MSH":
            # _fields = ["MSH", "|", "^~\\&", ...]: the separator is not a field in the text.
            return self.name + self.enc.field + self.enc.field.join(self._fields[2:])
        return self.enc.field.join(self._fields)

    def __repr__(self) -> str:
        return f"Segment({self.encode()!r})"


class Message:
    __slots__ = ("segments", "enc")

    def __init__(self, segments: list[Segment], enc: Encoding) -> None:
        self.segments = segments
        self.enc = enc

    @classmethod
    def parse(cls, text: str) -> Message:
        # Senders differ: \r is standard, but \n and \r\n turn up in practice.
        text = text.replace("\r\n", "\r").replace("\n", "\r").strip("\r")
        if not text.startswith("MSH") or len(text) < 8:
            raise HL7Error("a message must start with an MSH segment")
        fs = text[3]
        end = text.find(fs, 4)
        enc_chars = text[4:end] if end != -1 else text[4:]
        if len(enc_chars) < 4:
            raise HL7Error(f"MSH-2 must declare 4 encoding characters, got {enc_chars!r}")
        enc = Encoding(fs, enc_chars[0], enc_chars[1], enc_chars[2], enc_chars[3])
        if len(set(enc)) != 5 or fs.isalnum():
            raise HL7Error("the delimiters must be 5 distinct, non-alphanumeric characters")

        segments = []
        for line in text.split(SEGMENT_SEPARATOR):
            if not line.strip():
                continue
            name = line[:3]
            if not _SEGMENT_NAME.match(name):
                raise HL7Error(f"bad segment name {name!r}")
            fields = line.split(fs)
            if name == "MSH":
                fields.insert(1, fs)  # MSH-1 is the separator itself
            segments.append(Segment(name, fields, enc))
        return cls(segments, enc)

    # --- navigation ---

    def first(self, name: str) -> Segment | None:
        for seg in self.segments:
            if seg.name == name:
                return seg
        return None

    def all(self, name: str) -> list[Segment]:
        return [seg for seg in self.segments if seg.name == name]

    def require(self, name: str) -> Segment:
        seg = self.first(name)
        if seg is None:
            raise HL7Error(f"missing {name} segment")
        return seg

    @property
    def msh(self) -> Segment:
        return self.segments[0]

    @property
    def message_type(self) -> tuple[str, str]:
        """(message code, trigger event), e.g. ("ADT", "A04")."""
        return self.msh.get(9, 1), self.msh.get(9, 2)

    @property
    def type_name(self) -> str:
        code, trigger = self.message_type
        return f"{code}^{trigger}"

    @property
    def control_id(self) -> str:
        """MSH-10: the sender's unique id for this message, echoed back in the ACK."""
        return self.msh.get(10)

    @property
    def sender(self) -> str:
        """Sending application and facility (MSH-3, MSH-4), e.g. "HIMS|CITYHOSP"."""
        return f"{self.msh.get(3)}|{self.msh.get(4)}"

    def encode(self) -> str:
        return SEGMENT_SEPARATOR.join(seg.encode() for seg in self.segments) + SEGMENT_SEPARATOR


def build_segment(name: str, values: list[str], enc: Encoding = DEFAULT_ENCODING) -> Segment:
    """A segment from already-encoded field values (values[0] is field 1; for MSH, field 3)."""
    if name == "MSH":
        return Segment(name, ["MSH", enc.field, enc.msh2, *values], enc)
    return Segment(name, [name, *values], enc)


def make_segment(name: str, fields: dict[int, str], enc: Encoding = DEFAULT_ENCODING) -> str:
    """Segment text from {HL7 field number: encoded value}. Missing fields are left empty,
    so a value can't land in the wrong position by miscounting separators."""
    first = 3 if name == "MSH" else 1
    top = max(fields, default=first - 1)
    return build_segment(name, [fields.get(i, "") for i in range(first, top + 1)], enc).encode()
