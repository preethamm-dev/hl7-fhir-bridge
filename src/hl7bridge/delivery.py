"""Delivery: forward stored messages to the FHIR server, with retries.

Several worker *threads* share the work. That is the opposite choice to a
CPU-bound program: a delivery worker spends nearly all its time waiting for
the network, and a waiting thread releases the GIL, so threads overlap well
here (measured in BENCHMARKS.md).

**Order per patient.** Messages about one patient must arrive in order: a
demographics update must not be overtaken by the registration it updates. Each
patient belongs to exactly one worker (``crc32(MRN) % workers``), and a worker
only takes the *oldest* pending message of each patient. If that one is waiting
to be retried, the patient's later messages wait too; other patients don't.

**Retries.** A transient failure is retried after an exponential backoff with
jitter: about 0.5 s, 1 s, 2 s, 4 s... capped at 60 s. The jitter (a random part
of the wait) keeps many messages that failed together from all retrying at the
same instant. A permanent failure, or too many attempts, moves the message to
the dead-letter queue.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .fhirclient import FhirClient, SendResult
from .store import MessageStore

log = logging.getLogger("hl7bridge.delivery")


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 10
    base_delay: float = 0.5
    max_delay: float = 60.0

    def delay(self, attempts_so_far: int, rng: random.Random, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_delay)
        ceiling = min(self.max_delay, self.base_delay * 2**attempts_so_far)
        return rng.uniform(ceiling / 2, ceiling)  # "equal jitter": at least half the backoff


@dataclass
class DeliveryStats:
    delivered: int = 0
    retried: int = 0
    dead: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, delivered: int = 0, retried: int = 0, dead: int = 0) -> None:
        with self.lock:
            self.delivered += delivered
            self.retried += retried
            self.dead += dead

    def as_dict(self) -> dict:
        return {"delivered": self.delivered, "retried": self.retried, "dead": self.dead}


class DeliveryWorker(threading.Thread):
    def __init__(
        self,
        index: int,
        workers: int,
        db_path: Path | str,
        client_factory: Callable[[], FhirClient],
        policy: RetryPolicy,
        stop: threading.Event,
        stats: DeliveryStats,
        poll_interval: float = 0.25,
        seed: int | None = None,
    ) -> None:
        super().__init__(name=f"delivery-{index}", daemon=True)
        self.index = index
        self.workers = workers
        self.db_path = db_path
        self.client_factory = client_factory
        self.policy = policy
        self.stop_event = stop
        self.stats = stats
        self.poll_interval = poll_interval
        self.wake = threading.Event()  # set by intake when new messages are stored
        self.rng = random.Random(seed)

    def run(self) -> None:
        store = MessageStore(self.db_path, durable=False)
        client = self.client_factory()
        try:
            while not self.stop_event.is_set():
                if not self._deliver_due(store, client):
                    self._sleep(store)
        except Exception:
            log.exception("delivery worker %d stopped", self.index)
            raise
        finally:
            client.close()
            store.close()

    def _sleep(self, store: MessageStore) -> None:
        """Wait for new messages, the next retry, or the poll interval, whichever is first."""
        timeout = self.poll_interval
        next_due = store.next_due_time(self.index, self.workers)
        if next_due is not None:
            timeout = max(0.001, min(timeout, next_due - time.time()))
        self.wake.wait(timeout)
        self.wake.clear()

    def _deliver_due(self, store: MessageStore, client: FhirClient) -> bool:
        due = store.due(self.index, self.workers, time.time())
        for message in due:
            if self.stop_event.is_set():
                break
            result = client.send_transaction(message.bundle)
            self._record(store, message.seq, message.control_id, message.attempts, result)
        return bool(due)

    def _record(self, store: MessageStore, seq: int, control_id: str, attempts: int, result: SendResult) -> None:
        if result.ok:
            store.mark_delivered(seq)
            self.stats.add(delivered=1)
            return
        attempts += 1
        if result.permanent or attempts >= self.policy.max_attempts:
            reason = result.error if result.permanent else f"gave up after {attempts} attempts: {result.error}"
            store.mark_dead(seq, reason)
            self.stats.add(dead=1)
            log.warning("message %s moved to the dead-letter queue: %s", control_id, reason)
            return
        wait = self.policy.delay(attempts - 1, self.rng, result.retry_after)
        store.schedule_retry(seq, time.time() + wait, result.error)
        self.stats.add(retried=1)
        log.info("message %s failed (%s); retry %d in %.2fs", control_id, result.error, attempts, wait)
