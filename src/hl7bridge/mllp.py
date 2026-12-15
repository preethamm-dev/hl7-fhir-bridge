"""MLLP: how HL7 v2 messages are framed on a TCP connection.

TCP delivers a stream of bytes, not messages. One read can return half a
message, or three messages and the start of a fourth. MLLP (Minimal Lower
Layer Protocol) marks where each message starts and ends:

    0x0B  <message bytes>  0x1C 0x0D
    start                  end

``MllpDecoder`` is incremental: feed it whatever a read returned, and it gives
back every complete message so far, keeping the rest for next time.
"""

from __future__ import annotations

START = b"\x0b"
END = b"\x1c\x0d"


class FrameTooLarge(ValueError):
    """A frame grew past the size limit without an end marker."""


def frame(payload: bytes) -> bytes:
    return START + payload + END


class MllpDecoder:
    def __init__(self, max_frame_bytes: int = 1 << 20) -> None:
        self.max_frame_bytes = max_frame_bytes
        self._buf = bytearray()
        self._in_frame = False
        self._scan_from = 0  # where to resume looking for END, so long frames aren't rescanned
        self.discarded_bytes = 0  # bytes outside any frame, or from frames cut short

    def feed(self, data: bytes) -> list[bytes]:
        buf = self._buf
        buf += data
        frames: list[bytes] = []
        while True:
            if not self._in_frame:
                start = buf.find(START)
                if start == -1:
                    self.discarded_bytes += len(buf)
                    buf.clear()
                    return frames
                self.discarded_bytes += start
                del buf[: start + 1]
                self._in_frame = True
                self._scan_from = 0

            end = buf.find(END, self._scan_from)
            restart = buf.find(START, 0, end if end != -1 else len(buf))
            if restart != -1:
                # A new start marker before the end: the sender abandoned the previous
                # frame (for example it crashed mid-message). Drop the partial frame.
                self.discarded_bytes += restart
                del buf[: restart + 1]
                self._scan_from = 0
                continue
            if end == -1:
                if len(buf) > self.max_frame_bytes:
                    raise FrameTooLarge(f"frame exceeds {self.max_frame_bytes} bytes")
                # END is two bytes: its first byte may already be here, so rescan one back.
                self._scan_from = max(0, len(buf) - 1)
                return frames
            frames.append(bytes(buf[:end]))
            del buf[: end + len(END)]
            self._in_frame = False
