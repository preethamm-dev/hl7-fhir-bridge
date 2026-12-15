"""An MLLP client, the way a hospital system sends messages: send, wait for the ACK, repeat.

If the ACK doesn't arrive (timeout, refused or broken connection), the client
reconnects and sends the *same* message again, with the same control id. That
is at-least-once delivery from the sender's side, and it's why the bridge must
recognise duplicates.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .ack import ack_code
from .mllp import MllpDecoder, frame


class SendFailed(Exception):
    pass


class MllpClient:
    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._decoder = MllpDecoder()

    def connect(self) -> None:
        self.close()
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        self._decoder = MllpDecoder()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def send(self, message: str) -> str:
        """Send one message and return the ACK text. Raises OSError/SendFailed on any problem."""
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        self._sock.sendall(frame(message.encode("utf-8")))
        while True:
            data = self._sock.recv(65536)
            if not data:
                raise SendFailed("connection closed before the ACK arrived")
            frames = self._decoder.feed(data)
            if frames:
                return frames[0].decode("utf-8", "replace")


@dataclass
class SenderStats:
    sent: int = 0
    acks: dict[str, int] = field(default_factory=dict)
    resends: int = 0
    latencies: list[float] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, code: str, latency: float, resends: int) -> None:
        with self.lock:
            self.sent += 1
            self.acks[code] = self.acks.get(code, 0) + 1
            self.resends += resends
            self.latencies.append(latency)


def send_all(
    host: str,
    port: int,
    messages: list[str],
    stats: SenderStats,
    *,
    timeout: float = 10.0,
    give_up_after: float = 120.0,
    pace_s: float = 0.0,
    on_ack: Callable[[str, str], None] | None = None,
) -> None:
    """Send messages in order on one connection, resending each until it is acknowledged.

    With pace_s, start one message every pace_s seconds (a steady rate) instead of
    as fast as the ACKs come back.
    """
    client = MllpClient(host, port, timeout)
    first = time.perf_counter()
    try:
        for i, message in enumerate(messages):
            if pace_s:
                time.sleep(max(0.0, first + i * pace_s - time.perf_counter()))
            started = time.perf_counter()
            resends = 0
            while True:
                try:
                    reply = client.send(message)
                    break
                except (OSError, SendFailed) as exc:
                    client.close()
                    if time.perf_counter() - started > give_up_after:
                        raise SendFailed(f"no ACK after {give_up_after:.0f}s: {exc}") from exc
                    resends += 1
                    time.sleep(min(0.05 * resends, 0.5))
            code, _ = ack_code(reply)
            stats.record(code, time.perf_counter() - started, resends)
            if on_ack:
                on_ack(message, code)
    finally:
        client.close()


def send_parallel(host: str, port: int, streams: list[list[str]], **kwargs) -> SenderStats:
    """One connection per stream, all at once. Returns when every message is acknowledged."""
    stats = SenderStats()
    errors: list[BaseException] = []

    def run(stream: list[str]) -> None:
        try:
            send_all(host, port, stream, stats, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - reported to the caller below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(s,), daemon=True) for s in streams]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return stats
