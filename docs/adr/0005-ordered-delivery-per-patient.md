# ADR 0005 — Deliver in order per patient, in parallel across patients, with threads

**Status:** accepted

## Context

Messages about one patient depend on each other. A demographics update (A08) must not be
overtaken by the registration (A04) it corrects, or the older data wins. A final lab result
must not be overtaken by the preliminary one.

Delivering strictly in arrival order, one message at a time, is safe but slow: each request
waits for a network round trip, so one worker manages only about 1 / latency messages per
second. Delivering everything in parallel is fast but breaks the ordering.

## Decision

* **Order per patient.** A message is eligible for delivery only if it is the *oldest pending
  message of its patient* (MRN). One SQL query (`MessageStore.due`) finds exactly those. If a
  patient's oldest message is waiting for a retry, that patient's later messages wait too;
  other patients carry on.
* **Parallel across patients.** N delivery workers; each patient belongs to one worker by
  `crc32(MRN) % N`. CRC32, not Python's `hash()`, because `hash()` of a string changes every time
  the interpreter starts, and ownership must mean the same thing after a restart.
* **Threads, not processes.** A delivery worker spends nearly all its time waiting for the
  network, and a thread waiting on a socket releases the GIL. Threads give real parallelism for
  this I/O-bound work without the cost of processes (contrast with CPU-bound work, where the GIL
  makes threads useless).
* **Dead letters don't block.** A message moved to the dead-letter queue no longer holds back
  the patient's later messages. Blocking them forever would stop all of that patient's data on
  one bad message.

## Consequences

**Measured** (BENCHMARKS.md): with a FHIR server that takes 5 ms per request, 1 thread delivers
150 messages/s, 2 threads 294, 4 threads 506, 8 threads 682. At 16 it drops to 592: the remaining
CPU work (GIL) and SQLite's single write lock outweigh the extra overlap. The default is 4.

**The number of workers can change between restarts.** Patients are simply re-divided; nothing
is stored per worker. The crash test restarts with 4, 2 and 3 workers in turn.

**A hot patient is serial.** One patient's messages never go faster than one at a time. That is
the price of the ordering guarantee, and patients produce a handful of messages per visit, so
it doesn't matter in practice.

**Skipping a dead letter can reorder.** If message 1 of a patient is dead-lettered and message 2
is delivered, a later requeue of message 1 delivers it *after* message 2. Whoever requeues must
judge whether that's acceptable. The alternative, stopping the patient's queue, trades this for
a guaranteed delay of everything else about that patient.

**Order across different senders is arrival order.** If the lab system sends a result before the
registration desk's ADT arrives, the result goes first. That's safe here: the result creates the
patient only if absent (ADR 0003), and the later ADT then updates the demographics.

## Alternatives

**A queue per patient in memory:** faster to schedule, but rebuilt on every restart and lost on a
crash; the SQL query is the single source of truth and survives anything.

**asyncio for delivery:** would also handle many concurrent requests, but `http.client` is
blocking; an async HTTP client would be a second dependency.
