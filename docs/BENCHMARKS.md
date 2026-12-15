# Benchmarks

Raw data: [`results/benchmarks.json`](../results/benchmarks.json) and
[`results/crash-test.json`](../results/crash-test.json). Reproduce with
`python -m hl7bridge bench` and `python -m hl7bridge crash-test`.

**Machine:** one laptop, Intel Core i5-1135G7 (4 cores / 8 threads), 3.7 GiB RAM given to WSL2
(Ubuntu), Python 3.14.4. **Data:** synthetic OPD traffic for 1,500 patients, 10,164 messages.
**Method:** the bridge and the FHIR server run as separate processes, as in real use; each case
runs 3 times on fresh state and the median is shown (all runs are in the JSON).

These numbers show *where the time goes and what scales*. They aren't a claim about absolute
speed, and a laptop under WSL2 is a noisy place to measure: differences smaller than the spread
between runs are reported as "no difference".

---

## 1. Where the CPU time goes, per message

| Message | Parse | Convert | Validate | Resources |
|---|---:|---:|---:|---:|
| ADT^A04 registration | 5 µs | 84 µs | 613 µs | 2 |
| ADT^A08 update | 7 µs | 50 µs | 298 µs | 1 |
| ADT^A03 visit end | 5 µs | 95 µs | 627 µs | 2 |
| ORM^O01 lab order | 8 µs | 138 µs | 1,017 µs | 3 |
| ORU^R01 lab results | 14 µs | 187 µs | 1,323 µs | 3.4 |
| RDE^O11 prescription | 8 µs | 155 µs | 1,174 µs | 2.5 |

**Validation against the FHIR schema is about 85–90% of the CPU cost of a message.** Parsing
HL7 is almost free. The cost of validation grows with the number and size of resources. This is
after the two optimisations described in ADR 0004 (validating per resource type and inlining
primitive types), which cut it by about 40%.

## 2. Intake: messages per second, and group commit

3,000 messages, sent by 1, 8 or 64 connections at once, each connection waiting for its ACK
before sending the next message (as HL7 senders do). No delivery, to measure intake alone.

**Two disks**, because fsync behaves very differently on them on this laptop:

| | write + fsync of 4 KiB |
|---|---:|
| ext4 inside WSL2 | 0.005 ms |
| Windows NTFS drive (through `/mnt/c`) | 1.09 ms |

5 µs is far too fast for data to reach an SSD: inside the WSL2 virtual machine, fsync evidently
stops at a cache. The Windows drive shows the cost of a real flush. So the Windows drive is the
realistic case for a durable queue, and the WSL2 disk shows what happens when fsync is nearly
free.

**Windows drive (real fsync):**

| Connections | One commit per message | Group commit | ACK p50 / p99, group commit |
|---:|---:|---:|---|
| 1 | 66 msg/s | 47 msg/s | 18 / 91 ms |
| 8 | 47 msg/s | **114 msg/s** | 52 / 307 ms |
| 64 | 56 msg/s | **181 msg/s** | 242 / 1,177 ms |

With one commit per message, throughput is flat however many senders there are: every message
waits its turn for its own flush. With group commit, throughput grows with the number of
connections, because more messages are waiting when each commit starts: **2.4× at 8 connections,
3.2× at 64.** With one connection there is nothing to group, so both modes do the same work (the
66 vs 47 difference is within the spread between runs: 55–69 vs 44–67).

**Inside WSL2 (fsync nearly free):**

| Connections | One commit per message | Group commit |
|---:|---:|---:|
| 1 | 477 msg/s | 337 msg/s |
| 8 | 508 msg/s | 423 msg/s |
| 64 | 379 msg/s | 535 msg/s |

Here intake is limited by **CPU**, not the disk: roughly 350–550 messages per second, the rate at
which one event loop can parse, convert and validate (section 1). Group commit can't help much
when commits cost almost nothing. The runs vary a lot (for example 309–358 vs 412–487 at one
connection, where the two modes run identical code), so I read this table as "CPU-bound, no
reliable difference", not as group commit being slower.

**Context:** a busy hospital sends tens, at most a few hundred, messages per second at peak. Both
limits are above that, but on a real disk only *with* group commit and enough concurrent senders.

## 3. Delivery: worker threads against a slow server

A backlog of 10,164 stored messages, delivered to a FHIR server that takes 5 ms per request (a
realistic network plus database time). Each patient's messages stay in order.

| Delivery threads | Messages/s | vs 1 thread |
|---:|---:|---:|
| 1 | 150 | 1.0× |
| 2 | 294 | 2.0× |
| 4 | 506 | 3.4× |
| 8 | 682 | 4.5× |
| 16 | 592 | 3.9× |

One thread manages 150 messages a second: each request is 5 ms of waiting plus about 1.7 ms of
work. While a thread waits for the server, it releases the GIL, so other threads run: two threads
are exactly twice as fast. Beyond that, the remaining work competes for one core in the bridge
(the GIL) and in the test FHIR server, and the threads compete for SQLite's single write lock. Past
8 threads, contention costs more than the extra overlap gains.

**Threads are right here and were wrong in fraudstream**, the CPU-bound stream engine where threads
didn't scale at all: same language, opposite workload.

## 4. Latency at a steady rate

100 messages per second, FHIR server at 5 ms per request, 4 delivery threads. Time from the
commit at intake to the "delivered" mark:

| | |
|---|---:|
| median | **12.9 ms** (runs: 12.8, 12.9, 13.1) |
| p99 | 134 ms |

The median is about the server's 5 ms plus waking a worker, querying for due messages and the HTTP
round trip. The tail comes from waiting for SQLite's single write lock. In an instrumented run,
marking a message delivered took 0.3 ms at the median but 37 ms at the 99th percentile. Five
connections (intake and four workers) take turns for that lock, and a connection that finds it
taken waits in growing steps instead of being woken when it frees. Marking a whole batch
delivered in one transaction would cut that traffic; it's the next optimisation.

(Measured with `bench --only steady`. The first full run measured 91 ms here, at the end of a long
suite on a machine that was short of memory; three separate runs reproduced 13 ms.)

## 5. A bug the benchmarks found

The first delivery measurement was **23 messages per second** for one thread, about 43 ms per
request against a server that answers in under a millisecond. The cause was Nagle's algorithm in
the test server interacting with TCP delayed ACKs: the response headers and body were sent as two
small writes, and the second waited up to 40 ms for the client to acknowledge the first. With
TCP_NODELAY, one thread delivers about 1,360 messages per second to a server with no added latency.
The learning guide (chapter 17) has the details.

---

## Crash test

[`results/crash-test.json`](../results/crash-test.json): 2,000 patients, **13,677 messages**,
sent over 8 connections. The bridge was killed with **SIGKILL 10 times** at random moments and
restarted with 2, 3 or 4 delivery threads in turn. The FHIR server failed 5% of requests with 503
and, for 2%, applied the request and then dropped the connection without answering.

| Check | Result |
|---|---|
| Messages acknowledged AA | 13,677 of 13,677 |
| Resent by senders after no ACK (bridge killed) | 384, recognised as duplicates where already stored |
| Messages lost | **0** |
| Every message stored exactly once | **yes** |
| Delivered / dead-lettered | 13,677 / 0 |
| Transactions applied by the server | 13,977: **300 repeat deliveries**, from lost responses and kills |
| FHIR resources vs the reference answer | **20,401 = 20,401**: none missing, none extra, none different |
| Time | 107 s |

The 300 repeated deliveries are the point of the test: the server applied those Bundles twice,
and because every write is a conditional request keyed by a business identifier, the data still
matches the reference exactly, with no duplicate patients or results.
