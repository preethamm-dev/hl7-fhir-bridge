"""The durable message store: every accepted message, and its delivery state.

This SQLite file is the heart of store-and-forward. The rule that makes the
bridge safe is simple: **a message is acknowledged (AA) only after it has been
committed here.** If the process dies a microsecond after the commit, the
message is still on disk and will be delivered after a restart. If it dies a
microsecond before, the sender never got an ACK and will send it again.

Life of a message::

    pending ──delivered──▶ delivered
       │ ▲
       │ └─ transient failure: attempts + 1, retry after a backoff
       └──── permanent failure, or too many attempts ──▶ dead  (the dead-letter queue)

``dead`` messages wait for a person. ``requeue`` puts them back to pending.

Duplicates: (sender, control id) is unique. A sender that didn't get an ACK
resends the same message with the same MSH-10, and the second copy is
recognised and acknowledged without being stored twice. If the same control
id arrives with *different* content, that's a sender bug, and it's refused.

Durability settings (ADR 0002):

* WAL journal mode: a commit appends to a log file, so readers (the delivery
  workers) never block the writer (intake).
* Intake uses ``synchronous=FULL``: each commit waits for fsync, because the
  ACK that follows promises the message is safe.
* Delivery workers use ``synchronous=NORMAL``: marking a message delivered
  doesn't wait for fsync. A crash can lose that mark, but never the message,
  and the only cost is one extra, harmless, redelivery.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
import zlib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    seq          INTEGER PRIMARY KEY,   -- arrival order
    sender       TEXT NOT NULL,         -- MSH-3|MSH-4
    control_id   TEXT NOT NULL,         -- MSH-10
    digest       TEXT NOT NULL,         -- SHA-256 of the message text
    type         TEXT NOT NULL,         -- e.g. ADT^A04
    patient_key  TEXT NOT NULL,         -- the MRN: delivery is in order per patient
    shard        INTEGER NOT NULL,      -- CRC32 of patient_key: which delivery worker owns it
    received_at  REAL NOT NULL,
    raw          TEXT NOT NULL,         -- the HL7 message as received
    bundle       TEXT NOT NULL,         -- the FHIR transaction Bundle to deliver (JSON)
    state        TEXT NOT NULL DEFAULT 'pending',
    attempts     INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL DEFAULT 0,
    last_error   TEXT,
    delivered_at REAL,
    UNIQUE (sender, control_id)
);
-- Finds the oldest pending message of a patient, which is the only one allowed to be delivered.
CREATE INDEX IF NOT EXISTS pending_by_patient ON messages (patient_key, seq) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS pending_by_seq ON messages (seq) WHERE state = 'pending';

CREATE TABLE IF NOT EXISTS rejected (    -- messages answered AE/AR: kept for whoever investigates
    id          INTEGER PRIMARY KEY,
    received_at REAL NOT NULL,
    sender      TEXT,
    control_id  TEXT,
    code        TEXT NOT NULL,
    reason      TEXT NOT NULL,
    raw         TEXT NOT NULL
);
"""


class State(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"
    DEAD = "dead"


class Outcome(StrEnum):
    STORED = "stored"
    DUPLICATE = "duplicate"  # same sender, control id and content: already safe
    CONFLICT = "conflict"  # same sender and control id, different content


@dataclass(frozen=True)
class Incoming:
    sender: str
    control_id: str
    type: str
    patient_key: str
    raw: str
    bundle: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.raw.encode()).hexdigest()


@dataclass(frozen=True)
class Due:
    seq: int
    control_id: str
    type: str
    patient_key: str
    bundle: str
    attempts: int


def shard_of(patient_key: str) -> int:
    # CRC32, not hash(): Python randomises str hashes per process, and the shard must
    # mean the same thing after a restart.
    return zlib.crc32(patient_key.encode())


def connect(path: Path | str, *, durable: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA synchronous={'FULL' if durable else 'NORMAL'}")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


class MessageStore:
    """One connection. Intake, each delivery worker and the CLI each open their own."""

    def __init__(self, path: Path | str, *, durable: bool = True) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = connect(self.path, durable=durable)
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # --- intake ---

    def insert_batch(self, items: list[Incoming], now: float | None = None) -> list[Outcome]:
        """Store messages in ONE transaction: one fsync for the whole batch (group commit)."""
        now = time.time() if now is None else now
        outcomes = []
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for item in items:
                cur = conn.execute(
                    "INSERT INTO messages (sender, control_id, digest, type, patient_key, shard, received_at, raw, bundle)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (sender, control_id) DO NOTHING",
                    (item.sender, item.control_id, item.digest, item.type, item.patient_key,
                     shard_of(item.patient_key), now, item.raw, item.bundle),
                )
                if cur.rowcount == 1:
                    outcomes.append(Outcome.STORED)
                    continue
                (digest,) = conn.execute(
                    "SELECT digest FROM messages WHERE sender = ? AND control_id = ?", (item.sender, item.control_id)
                ).fetchone()
                outcomes.append(Outcome.DUPLICATE if digest == item.digest else Outcome.CONFLICT)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return outcomes

    def record_rejected(self, rows: list[tuple[str, str, str, str, str]], now: float | None = None) -> None:
        """Rows of (sender, control_id, code, reason, raw)."""
        now = time.time() if now is None else now
        self.conn.execute("BEGIN")
        try:
            self.conn.executemany(
                "INSERT INTO rejected (received_at, sender, control_id, code, reason, raw) VALUES (?, ?, ?, ?, ?, ?)",
                [(now, *row) for row in rows],
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # --- delivery ---

    def due(self, worker: int, workers: int, now: float, limit: int = 64) -> list[Due]:
        """Messages worker `worker` of `workers` may deliver now, oldest first.

        Only the oldest pending message of each patient qualifies: if it is waiting for a
        retry, that patient's later messages wait too (they could depend on it), while
        other patients carry on.
        """
        rows = self.conn.execute(
            """
            SELECT m.seq, m.control_id, m.type, m.patient_key, m.bundle, m.attempts
            FROM messages m
            WHERE m.state = 'pending'
              AND m.shard % :workers = :worker
              AND m.next_attempt <= :now
              AND m.seq = (SELECT MIN(seq) FROM messages p WHERE p.state = 'pending' AND p.patient_key = m.patient_key)
            ORDER BY m.seq
            LIMIT :limit
            """,
            {"workers": workers, "worker": worker, "now": now, "limit": limit},
        ).fetchall()
        return [Due(*row) for row in rows]

    def next_due_time(self, worker: int, workers: int) -> float | None:
        """When this worker's next retry falls due (only patients' oldest messages count)."""
        row = self.conn.execute(
            """
            SELECT MIN(m.next_attempt) FROM messages m
            WHERE m.state = 'pending' AND m.shard % ? = ?
              AND m.seq = (SELECT MIN(seq) FROM messages p WHERE p.state = 'pending' AND p.patient_key = m.patient_key)
            """,
            (workers, worker),
        ).fetchone()
        return row[0]

    def mark_delivered(self, seq: int, now: float | None = None) -> None:
        self.conn.execute(
            "UPDATE messages SET state = 'delivered', attempts = attempts + 1, delivered_at = ?, last_error = NULL"
            " WHERE seq = ?",
            (time.time() if now is None else now, seq),
        )

    def schedule_retry(self, seq: int, next_attempt: float, error: str) -> None:
        self.conn.execute(
            "UPDATE messages SET attempts = attempts + 1, next_attempt = ?, last_error = ? WHERE seq = ?",
            (next_attempt, error, seq),
        )

    def mark_dead(self, seq: int, error: str) -> None:
        self.conn.execute(
            "UPDATE messages SET state = 'dead', attempts = attempts + 1, last_error = ? WHERE seq = ?", (error, seq)
        )

    # --- operations ---

    def counts(self) -> dict[str, int]:
        out = {state.value: 0 for state in State}
        out.update(self.conn.execute("SELECT state, COUNT(*) FROM messages GROUP BY state").fetchall())
        out["rejected"] = self.conn.execute("SELECT COUNT(*) FROM rejected").fetchone()[0]
        return out

    def dead_letters(self, limit: int = 100) -> list[tuple]:
        return self.conn.execute(
            "SELECT seq, sender, control_id, type, attempts, last_error FROM messages WHERE state = 'dead'"
            " ORDER BY seq LIMIT ?",
            (limit,),
        ).fetchall()

    def requeue(self, seqs: list[int] | None = None) -> int:
        """Put dead letters back in the queue, after someone has fixed the cause."""
        where = "state = 'dead'" + (f" AND seq IN ({','.join('?' * len(seqs))})" if seqs else "")
        cur = self.conn.execute(
            f"UPDATE messages SET state = 'pending', attempts = 0, next_attempt = 0 WHERE {where}", seqs or []
        )
        return cur.rowcount

    def control_ids(self) -> set[tuple[str, str]]:
        return set(self.conn.execute("SELECT sender, control_id FROM messages").fetchall())
