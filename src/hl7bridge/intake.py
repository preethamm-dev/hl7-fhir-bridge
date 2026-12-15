"""Intake: the MLLP listener. Receive, check, store durably, then acknowledge.

One asyncio event loop serves every connection. For each message:

1. parse it and convert it to a FHIR Bundle, validated against the schema.
   Bad content is answered AE (error) or AR (reject) straight away, so the
   sending system's team sees the problem at the source;
2. queue it for the writer;
3. the writer commits queued messages to SQLite and fsyncs;
4. only then is the ACK (AA) sent.

**Group commit.** An fsync takes about as long for one message as for a
hundred, so the writer commits *everything that is queued* in one transaction.
While one commit is in progress, new messages pile up and go together in the
next one. With many connections this multiplies throughput; with one
connection it changes nothing (ADR 0002, measured in BENCHMARKS.md).

The database work runs on one dedicated thread, so the event loop is never
blocked by an fsync and keeps reading from other connections meanwhile.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import ack
from .convert import (
    DATA_TYPE_ERROR,
    UNSUPPORTED_EVENT,
    UNSUPPORTED_MESSAGE_TYPE,
    UNSUPPORTED_VERSION,
    MappingConfig,
    MappingError,
    convert,
)
from .fhirschema import FhirSchema
from .hl7 import HL7Error, Message
from .mllp import FrameTooLarge, MllpDecoder, frame
from .store import Incoming, MessageStore, Outcome

log = logging.getLogger("hl7bridge.intake")

APPLICATION_INTERNAL_ERROR = 207
DUPLICATE_KEY = 205
_REJECT_CODES = {UNSUPPORTED_MESSAGE_TYPE, UNSUPPORTED_EVENT, UNSUPPORTED_VERSION}


@dataclass
class IntakeConfig:
    group_commit: bool = True
    max_batch: int = 512
    max_frame_bytes: int = 1 << 20
    idle_timeout: float = 600.0  # close connections that stay silent this long


@dataclass
class IntakeStats:
    accepted: int = 0
    duplicates: int = 0
    rejected: int = 0
    commits: int = 0
    connections: int = 0
    batch_sizes: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        sizes = self.batch_sizes
        return {
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
            "commits": self.commits,
            "mean_batch": round(sum(sizes) / len(sizes), 2) if sizes else 0,
            "max_batch": max(sizes, default=0),
        }


def decode(payload: bytes) -> str:
    # HL7 v2 defaults to ASCII, and MSH-18 can name another character set. UTF-8 covers
    # ASCII; Latin-1 can decode any byte, so a message is never lost to a decoding error.
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("latin-1")


def _log_if_failed(future) -> None:
    if not future.cancelled() and future.exception() is not None:
        log.error("could not record a refused message: %s", future.exception())


class Intake:
    def __init__(
        self,
        db_path: Path | str,
        schema: FhirSchema,
        mapping: MappingConfig = MappingConfig(),
        config: IntakeConfig = IntakeConfig(),
        on_stored: Callable[[], None] | None = None,
    ) -> None:
        self.db_path = db_path
        self.schema = schema
        self.mapping = mapping
        self.config = config
        self.on_stored = on_stored or (lambda: None)
        self.stats = IntakeStats()
        self._db_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="intake-db")
        self._store: MessageStore | None = None
        self._queue: asyncio.Queue[tuple[Incoming, asyncio.Future]] = asyncio.Queue()
        self._writer: asyncio.Task | None = None
        self._server: asyncio.Server | None = None

    # --- lifecycle ---

    async def start(self, host: str, port: int) -> int:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._db_thread, self._open_store)
        self._writer = asyncio.create_task(self._writer_loop(), name="intake-writer")
        self._server = await asyncio.start_server(self._handle, host, port, limit=1 << 16)
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        while not self._queue.empty():  # let queued messages finish so their senders get ACKs
            await asyncio.sleep(0.01)
        if self._writer:
            self._writer.cancel()
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._db_thread, self._close_store)
        self._db_thread.shutdown()

    def _open_store(self) -> None:
        self._store = MessageStore(self.db_path, durable=True)

    def _close_store(self) -> None:
        if self._store:
            self._store.close()

    # --- connections ---

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        decoder = MllpDecoder(self.config.max_frame_bytes)
        self.stats.connections += 1
        try:
            while True:
                try:
                    data = await asyncio.wait_for(reader.read(1 << 16), self.config.idle_timeout)
                except TimeoutError:
                    break
                if not data:
                    break
                try:
                    payloads = decoder.feed(data)
                except FrameTooLarge as exc:
                    log.warning("closing connection: %s", exc)
                    break
                # A sender may pipeline several messages. Submit them all, then answer in order.
                pending = [self._submit(p) for p in payloads]
                for item in pending:
                    reply = await item if isinstance(item, asyncio.Future) else item
                    writer.write(frame(reply.encode("utf-8")))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.stats.connections -= 1
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    def _submit(self, payload: bytes) -> str | asyncio.Future:
        """Check one message. Returns the ACK now if it's refused, else a future for it."""
        text = decode(payload)
        try:
            msg = Message.parse(text)
        except HL7Error as exc:
            self._reject("", "", ack.REJECT, str(exc), text)
            return ack.build_reject_unparseable(str(exc))
        try:
            conversion = convert(msg, self.mapping)
            errors = self.schema.bundle_errors(conversion.bundle)
            if errors:
                raise MappingError(f"the FHIR output is invalid: {errors[0]}", "", DATA_TYPE_ERROR)
        except MappingError as exc:
            code = ack.REJECT if exc.code in _REJECT_CODES else ack.ERROR
            self._reject(msg.sender, msg.control_id, code, str(exc), text)
            return ack.build_ack(msg, code, exc.text, error_code=exc.code, location=exc.location)
        if not msg.control_id:
            self._reject(msg.sender, "", ack.ERROR, "MSH-10 is empty", text)
            return ack.build_ack(msg, ack.ERROR, "a message control id is required", error_code=101, location="MSH-10")

        incoming = Incoming(
            sender=msg.sender,
            control_id=msg.control_id,
            type=msg.type_name,
            patient_key=conversion.patient_key,
            raw=text,
            bundle=json.dumps(conversion.bundle, separators=(",", ":"), ensure_ascii=False),
        )
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        self._queue.put_nowait((incoming, done))
        reply = loop.create_future()
        done.add_done_callback(lambda f: reply.set_result(self._reply(msg, f)))
        return reply

    def _reply(self, msg: Message, done: asyncio.Future) -> str:
        if done.exception() is not None:
            # Couldn't store it (disk full, I/O error). AR means "not processed, for reasons
            # unrelated to the content": the sender should try again later.
            log.error("storing %s failed: %s", msg.control_id, done.exception())
            return ack.build_ack(msg, ack.REJECT, "temporarily unable to store the message",
                                 error_code=APPLICATION_INTERNAL_ERROR)
        outcome = done.result()
        if outcome is Outcome.STORED:
            self.stats.accepted += 1
            return ack.build_ack(msg, ack.ACCEPT)
        if outcome is Outcome.DUPLICATE:
            self.stats.duplicates += 1  # already stored safely: acknowledge again
            return ack.build_ack(msg, ack.ACCEPT, "duplicate: already received")
        self._reject(msg.sender, msg.control_id, ack.ERROR, "control id reused with different content", msg.encode())
        return ack.build_ack(msg, ack.ERROR, "MSH-10 was already used for a different message",
                             error_code=DUPLICATE_KEY, location="MSH-10")

    def _reject(self, sender: str, control_id: str, code: str, reason: str, raw: str) -> None:
        self.stats.rejected += 1
        log.info("refused %s %s: %s %s", sender, control_id, code, reason)
        row = (sender, control_id, code, reason, raw)
        # Fire and forget, on the database thread: the ACK doesn't wait for this record. The
        # sender already has the AE/AR, but a record that fails to save must still be visible.
        self._db_thread.submit(self._store.record_rejected, [row]).add_done_callback(_log_if_failed)

    # --- the writer: group commit ---

    async def _writer_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            batch = [await self._queue.get()]
            if self.config.group_commit:
                while len(batch) < self.config.max_batch and not self._queue.empty():
                    batch.append(self._queue.get_nowait())
            try:
                outcomes = await loop.run_in_executor(
                    self._db_thread, self._store.insert_batch, [incoming for incoming, _ in batch]
                )
            except Exception as exc:  # noqa: BLE001 - every waiting sender must get an answer
                for _, done in batch:
                    done.set_exception(exc)
                continue
            self.stats.commits += 1
            if len(self.stats.batch_sizes) < 100_000:
                self.stats.batch_sizes.append(len(batch))
            for (_, done), outcome in zip(batch, outcomes):
                done.set_result(outcome)
            if Outcome.STORED in outcomes:
                self.on_stored()
