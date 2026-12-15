# ADR 0002 — SQLite in WAL mode, with group commit

**Status:** accepted

## Context

ADR 0001 needs durable storage that intake writes to before each ACK and that delivery workers
read from and update. Requirements:

* a commit must survive a process crash (and, as far as the hardware allows, a power cut);
* the store must hold delivery state too: attempts, next retry time, dead letters;
* it should be easy to inspect by hand when something goes wrong at 3 a.m.

## Decision

One SQLite file (`store.py`):

* **WAL journal mode.** A commit appends to a write-ahead log instead of rewriting pages in
  place, and readers don't block the writer. Intake (writer) and delivery workers (readers and
  small writers) work side by side.
* **Intake connection: `synchronous=FULL`.** Each commit waits for fsync, because the ACK that
  follows promises the message is safe.
* **Delivery connections: `synchronous=NORMAL`.** Marking a message delivered doesn't wait for
  fsync. A crash can lose that mark, never the message itself, and the cost is one extra,
  harmless redelivery (ADR 0003). This setting is per connection, so the two coexist.
* **Group commit.** The writer takes *everything queued* and commits it in one transaction, so
  one fsync covers many messages. While one commit runs, new messages pile up and go in the
  next one. With one connection there is nothing to group; with many, batches form by
  themselves. No timer is involved, so a lone message is never delayed.
* **One writer thread.** All intake database work runs on one dedicated thread
  (`ThreadPoolExecutor(max_workers=1)`), so the asyncio event loop never blocks on an fsync.

## Consequences

**Measured** (BENCHMARKS.md): on a disk where fsync really reaches the SSD (~1.1 ms per flush
on this laptop's Windows drive), one commit per message stays at 47–66 messages/s whatever the
number of senders, while group commit reaches 114 with 8 senders and 181 with 64 (3.2×). Inside
WSL2's virtual disk, fsync returns in microseconds, intake becomes CPU-bound, and batching makes
no reliable difference. That contrast is itself a finding: on a real disk, the speed of fsync
decides how much a durable queue can take.

**Easy operations.** `sqlite3 data/bridge.db "SELECT state, COUNT(*) FROM messages GROUP BY
state"` answers most questions. Dead letters are rows; requeueing is an UPDATE.

**One machine.** SQLite is a file on one disk. If that machine is lost, so is the backlog not yet
delivered. A highly available deployment would need replication (or a broker), which is out of
scope.

**Write concurrency is one writer at a time.** Delivery marks and intake commits take turns.
Each is short; at hospital volumes this has not been a bottleneck in the benchmarks.

## Alternatives

**A file per message** (the classic "spool directory"): simple, but deduplication, ordering
queries and retry scheduling all become hand-written index structures.

**PostgreSQL:** concurrent writers and replication, at the cost of a server to run.

**fsync per message without batching:** that is `--no-group-commit`, kept so the difference can
be measured.
