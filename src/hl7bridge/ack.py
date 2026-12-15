"""Acknowledgements (ACK messages).

Every HL7 message sent over MLLP gets an ACK back, which echoes the original
MSH-10 control id in MSA-2. The code in MSA-1 tells the sender what happened:

    AA  application accept   stored durably; the sender can forget it
    AE  application error    understood, but the content is wrong; don't resend as-is
    AR  application reject   can't be processed at all (unsupported type, unreadable)

A sender that gets no ACK (timeout, dropped connection) sends the same message
again. That is why the bridge deduplicates on (sender, control id).

An AE or AR also carries an ERR segment saying *what* is wrong and *where*:
ERR-2 is the location (segment^sequence^field), ERR-3 a code from HL7 table
0357 (101 = required field missing, 102 = data type error...), ERR-4 the
severity, and ERR-8 a human-readable message.
"""

from __future__ import annotations

import itertools
from datetime import datetime

from .hl7 import DEFAULT_ENCODING, Encoding, Message, build_segment, escape

ACCEPT = "AA"
ERROR = "AE"
REJECT = "AR"

_counter = itertools.count(1)

ERROR_TEXT = {  # HL7 table 0357
    100: "Segment sequence error",
    101: "Required field missing",
    102: "Data type error",
    103: "Table value not found",
    200: "Unsupported message type",
    201: "Unsupported event code",
    203: "Unsupported version id",
    205: "Duplicate key identifier",
    207: "Application internal error",
}


def _timestamp(now: datetime | None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d%H%M%S")


def _error_location(location: str, enc: Encoding) -> str:
    """ "PID-7" -> "PID^1^7"; "OBX-5.2" -> "OBX^1^5^1^2" (segment^sequence^field^repetition^component)."""
    if not location:
        return ""
    segment, _, rest = location.partition("-")
    field, _, component = rest.partition(".")
    parts = [segment, "1", field] + (["1", component] if component else [])
    return enc.component.join(p for p in parts if p)


def _err_segment(text: str, error_code: int, location: str, enc: Encoding):
    code = f"{error_code}{enc.component}{escape(ERROR_TEXT.get(error_code, ''), enc)}{enc.component}HL70357"
    #                         ERR-1 ERR-2 location                    ERR-3 ERR-4 ERR-5..7  ERR-8
    return build_segment("ERR", ["", _error_location(location, enc), code, "E", "", "", "", escape(text, enc)], enc)


def build_ack(
    original: Message,
    code: str,
    text: str = "",
    *,
    error_code: int | None = None,
    location: str = "",
    now: datetime | None = None,
) -> str:
    """An ACK for a message that could be parsed."""
    msh = original.msh
    enc = original.enc
    _, trigger = original.message_type
    fields = [
        msh.field(5),  # MSH-3: we are now the sender, so swap sending and receiving
        msh.field(6),
        msh.field(3),
        msh.field(4),
        _timestamp(now),
        "",
        f"ACK{enc.component}{trigger}{enc.component}ACK" if trigger else "ACK",
        f"ACK{next(_counter):08d}",
        msh.field(11) or "P",
        msh.field(12) or "2.5",
    ]
    segments = [
        build_segment("MSH", fields, enc),
        build_segment("MSA", [code, escape(original.control_id, enc), escape(text, enc)], enc),
    ]
    if error_code is not None:
        segments.append(_err_segment(text, error_code, location, enc))
    return "\r".join(s.encode() for s in segments) + "\r"


def build_reject_unparseable(reason: str, now: datetime | None = None, enc: Encoding = DEFAULT_ENCODING) -> str:
    """An AR for bytes that aren't a readable HL7 message: there is no control id to echo."""
    msh = build_segment("MSH", ["BRIDGE", "", "", "", _timestamp(now), "", "ACK", f"ACK{next(_counter):08d}", "P", "2.5"], enc)
    msa = build_segment("MSA", [REJECT, "", escape(reason, enc)], enc)
    err = _err_segment(reason, 100, "MSH", enc)
    return "\r".join(s.encode() for s in (msh, msa, err)) + "\r"


def ack_code(ack_text: str) -> tuple[str, str]:
    """(MSA-1 code, MSA-2 control id) from an ACK message."""
    msg = Message.parse(ack_text)
    msa = msg.require("MSA")
    return msa.get(1), msa.get(2)
