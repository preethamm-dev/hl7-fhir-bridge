# hl7-fhir-bridge

A hospital integration engine, built from scratch in Python. It receives **HL7 v2** messages
from hospital systems over **MLLP** (TCP), converts them to **FHIR R4** resources validated
against HL7's official schema, and delivers them to a FHIR server with **store-and-forward**
guarantees: a message is acknowledged only once it is on disk, and delivery is retried,
deduplicated and kept in order per patient, so nothing is lost or duplicated even when the
bridge is killed with `kill -9` or the FHIR server fails.

```
registration desk ─┐                                                ┌─▶ Patient, Encounter
lab system        ─┼─ HL7 v2 / MLLP ─▶ hl7-fhir-bridge ── FHIR R4 ──┼─▶ ServiceRequest
pharmacy          ─┘                   durable store     (HTTP)     ├─▶ DiagnosticReport, Observation
                   ◀───── ACK ──────   retries, order               └─▶ MedicationRequest
```

## Why

Most hospitals still run systems that speak HL7 v2, a pipe-delimited messaging standard from the
late 1980s. New applications and national health-record platforms speak FHIR. Something has to
translate between them, continuously and without ever losing a lab result or creating a second
copy of a patient. That reliability is the engineering problem this project is about.

## What it handles

The message types follow the stages of an outpatient (OPD) visit:

| Stage | HL7 v2 | FHIR R4 |
|---|---|---|
| Registration | ADT^A04 (outpatient), ADT^A01 (admission) | Patient, Encounter |
| Details corrected | ADT^A08 | Patient |
| Lab order | ORM^O01 | ServiceRequest |
| Lab results | ORU^R01 (numeric, structured, text and coded values) | DiagnosticReport, Observation |
| Prescription | RDE^O11 | MedicationRequest |
| Visit end / discharge | ADT^A03 | Encounter (finished) |

## How it works

| | |
|---|---|
| **Parsing** | HL7 v2 parser written from scratch: delimiters read from each message, MSH field numbering, repetitions, components, escape sequences. MLLP framing tolerant of any TCP split. |
| **Validation** | Every Bundle is checked against the official FHIR R4 JSON Schema before the message is accepted. Bad data is answered **AE** with an ERR segment naming the field (`PID^1^7`, `102^Data type error`). Nothing is guessed. |
| **Durability** | A message is ACKed (**AA**) only after it is committed to SQLite (WAL, fsync). Group commit puts every waiting message into one transaction. |
| **Duplicates** | Resent messages are recognised by sender + control id and acknowledged again, not stored twice. A reused control id with different content is refused. |
| **Idempotent delivery** | Every resource is written with a FHIR conditional request keyed by the hospital's own identifier (MRN, visit, order number), in one transaction Bundle per message. Delivering twice = delivering once. |
| **Retries** | Transient failures (timeouts, 429, 5xx) are retried with exponential backoff and jitter, honouring `Retry-After`. Permanent failures go to a **dead-letter queue** that can be inspected and requeued. |
| **Ordering** | Each patient's messages are delivered in order; different patients in parallel, on worker threads. |

Design decisions and their trade-offs: [docs/adr](docs/adr).

## Proof

**The crash test** (runs in CI on every push) sends a day of synthetic OPD traffic over 8
connections while killing the bridge with SIGKILL 10 times at random moments, restarting it with a
different number of delivery workers each time. Meanwhile the FHIR server fails 5% of requests
with 503 and, for another 2%, applies the request and then drops the connection without
answering. The test passes only if every message is stored exactly once, every message is
delivered, and the FHIR server's data equals a reference answer computed without any concurrency
or failure.

**Latest run** ([results/crash-test.json](results/crash-test.json)): 2,000 patients, 13,677
messages, 10 kills. 0 messages lost, every message stored exactly once, all delivered, 300 repeat
deliveries absorbed by idempotent writes, and the FHIR server's 20,401 resources identical to the
reference.

## Results

One laptop (Intel i5-1135G7, 4 cores, WSL2), Python 3.14. Details and analysis in
[BENCHMARKS.md](docs/BENCHMARKS.md).

**Group commit, on a disk where fsync really flushes** (messages/s, senders waiting for each ACK):

| Concurrent senders | One commit per message | Group commit |
|---:|---:|---:|
| 1 | 66 | 47 (same work; within run-to-run spread) |
| 8 | 47 | **114** |
| 64 | 56 | **181** |

**Delivery threads**, FHIR server taking 5 ms per request (I/O-bound, so threads overlap despite
the GIL):

| Threads | 1 | 2 | 4 | 8 | 16 |
|---|---:|---:|---:|---:|---:|
| Messages/s | 150 | 294 | 506 | **682** | 592 |

* **Steady 100 msg/s:** median 12.9 ms from receipt to delivery (p99 134 ms, waiting for SQLite's
  write lock).
* **CPU per message:** parsing 5–14 µs, conversion 50–190 µs, schema validation 0.3–1.3 ms, which
  is about 85–90% of the total.
* **Found by measuring:** Nagle's algorithm plus delayed ACKs made every delivery take ~40 ms; with
  TCP_NODELAY, one thread went from 23 to ~1,360 messages/s. Inside WSL2, fsync returns in 5 µs,
  too fast to have reached the SSD.

## Quick start

Python 3.12+ and one dependency, `jsonschema`.

```bash
pip install jsonschema                       # or: sudo apt install python3-jsonschema
export PYTHONPATH=src

python -m hl7bridge fhir-server --listen 127.0.0.1:8080 &           # a small FHIR server
python -m hl7bridge run --listen 127.0.0.1:2575 --fhir http://127.0.0.1:8080/fhir --db data/bridge.db &

python -m hl7bridge generate --patients 200 --out data/messages.hl7  # synthetic OPD traffic
python -m hl7bridge send --to 127.0.0.1:2575 --file data/messages.hl7
python -m hl7bridge status --db data/bridge.db
curl -s "http://127.0.0.1:8080/fhir/Patient?identifier=https://cityhospital.example.org/fhir/sid/mrn|CH0000001"
```

Other commands:

```bash
python -m hl7bridge convert message.hl7            # print the FHIR Bundle for one message, validated
python -m hl7bridge dlq list --db data/bridge.db   # dead letters, with the last error
python -m hl7bridge dlq requeue --db data/bridge.db
python -m hl7bridge crash-test --out results/crash-test.json
python -m hl7bridge bench --out results/benchmarks.json
```

Tests: `PYTHONPATH=src:tests python -m unittest discover -s tests` (60 tests).

`fhirserver.py` is an in-memory stand-in for tests and the demo, implementing the FHIR transaction
features the bridge uses (conditional update and create, `urn:uuid` references) plus fault
injection. The bridge speaks standard FHIR R4 and doesn't depend on it.

## Limits

- One machine: the store is a single SQLite file, so the undelivered backlog is only as safe as
  that disk. No replication.
- JSON Schema validation is necessary but not complete: it doesn't check FHIRPath invariants or
  terminology bindings.
- Original-mode acknowledgements only; no TLS on MLLP; seven message types (no transfers, merges,
  scheduling or billing yet).
- Patient data is stored unencrypted. All data in this repository is synthetic.

## Documentation

- [Learning guide](docs/LEARNING_GUIDE.md): every concept from first principles
- [Interview guide](docs/INTERVIEW_GUIDE.md)
- [Benchmarks](docs/BENCHMARKS.md)
- [Architecture decision records](docs/adr)
