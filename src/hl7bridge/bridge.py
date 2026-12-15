"""The bridge process: intake and delivery together.

    sending systems ──MLLP──▶ Intake ──commit──▶ SQLite ──▶ DeliveryWorker × N ──HTTP──▶ FHIR server
                     ◀──ACK──        (fsync)                 (threads)

Intake runs on the asyncio event loop in the main thread; each delivery worker
is a thread. When intake stores a message, it wakes the workers, so delivery
starts within milliseconds instead of waiting for the next poll.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .convert import MappingConfig
from .delivery import DeliveryStats, DeliveryWorker, RetryPolicy
from .fhirclient import FhirClient
from .fhirschema import FhirSchema
from .intake import Intake, IntakeConfig

log = logging.getLogger("hl7bridge")


@dataclass
class BridgeConfig:
    db_path: Path
    fhir_url: str | None  # None: accept and store only (used to measure intake alone)
    host: str = "127.0.0.1"
    port: int = 2575  # the port conventionally used for MLLP
    workers: int = 4
    intake: IntakeConfig = field(default_factory=IntakeConfig)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    mapping: MappingConfig = field(default_factory=MappingConfig)
    http_timeout: float = 10.0
    poll_interval: float = 0.25
    seed: int | None = None


class Bridge:
    def __init__(self, config: BridgeConfig, schema: FhirSchema | None = None) -> None:
        self.config = config
        self.schema = schema or FhirSchema()
        self.stop_event = threading.Event()
        self.delivery_stats = DeliveryStats()
        self.workers: list[DeliveryWorker] = []
        self.intake = Intake(config.db_path, self.schema, config.mapping, config.intake, on_stored=self._wake)
        self.port: int | None = None

    def _wake(self) -> None:
        for worker in self.workers:
            worker.wake.set()

    def _start_workers(self) -> None:
        cfg = self.config
        if not cfg.fhir_url:
            return
        for i in range(cfg.workers):
            worker = DeliveryWorker(
                i,
                cfg.workers,
                cfg.db_path,
                lambda: FhirClient(cfg.fhir_url, cfg.http_timeout),
                cfg.retry,
                self.stop_event,
                self.delivery_stats,
                cfg.poll_interval,
                None if cfg.seed is None else cfg.seed + i,
            )
            worker.start()
            self.workers.append(worker)

    async def start(self) -> int:
        self.schema.resource_types  # load the schema now, not on the first message  # noqa: B018
        self.port = await self.intake.start(self.config.host, self.config.port)
        self._start_workers()
        log.info("listening on %s:%d, %d delivery workers", self.config.host, self.port, len(self.workers))
        return self.port

    async def stop(self) -> None:
        await self.intake.stop()
        self.stop_event.set()
        self._wake()
        for worker in self.workers:
            worker.join(timeout=15)

    async def run_until_signalled(self, ready_file: Path | None = None) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        port = await self.start()
        if ready_file:
            ready_file.write_text(f"{port} {os.getpid()}\n")
        await stop.wait()
        log.info("stopping")
        await self.stop()

    def stats(self) -> dict:
        return {"intake": self.intake.stats.as_dict(), "delivery": self.delivery_stats.as_dict()}
