# hl7-fhir-bridge — Interview Guide

How to talk about this project in an interview. Answers are written as **reasoning chains**:
each answer leads naturally to the next question an interviewer is likely to ask, so practise
them as conversations, not as definitions.

Tags: ★ = the questions that most often decide how the project is judged.

Ground rules:

- Every number here comes from `docs/BENCHMARKS.md` or `results/crash-test.json`. If asked "on
  what hardware?", the answer is "one laptop, 4 cores, under WSL2". Never quote a number without
  that context.
- Say "I built" only about what's in the repo. If asked about Mirth, Rhapsody or HAPI FHIR in
  production, say what they do and how this project relates; don't claim production experience
  with them.
- The healthcare domain knowledge (OPD stages, why lab data mustn't overwrite registration data)
  is a strength: use it, but don't claim clinical expertise.

---

## The 60-second pitch

> "Hospitals run many systems (registration, lab, pharmacy) that talk HL7 version 2, a
> pipe-delimited format from the late eighties, over raw TCP. Everything new, including national
> health records, wants FHIR, which is JSON over REST. I built the bridge between them from
> scratch in Python.
>
> It parses HL7 itself, converts registrations, lab orders, lab results and prescriptions into FHIR
> resources, and validates them against HL7's official FHIR schema before accepting a message.
>
> The hard part is reliability. A message is acknowledged only after it's committed to disk, and
> delivery to the FHIR server is idempotent, using conditional updates keyed by the hospital's own
> numbers, so retries can never create duplicates. Each patient's messages stay in order. To prove
> it, I kill the bridge with `kill -9` ten times while sending a day of traffic, against a FHIR
> server that deliberately fails requests and drops responses, and the final data matches a
> reference answer exactly: nothing lost, nothing duplicated."

Then stop. Let them pick the thread.

---

# Level 1 — Beginner

## 1.1 "What does your project do?"

It's an integration engine. Hospital systems send it HL7 v2 messages over TCP: "patient
registered", "test ordered", "result ready", "prescription written". It stores each one safely,
acknowledges it, converts it to FHIR resources (Patient, Encounter, ServiceRequest,
DiagnosticReport, Observation, MedicationRequest) and delivers them to a FHIR server, retrying
until they're accepted.

→ Likely next: *"What's HL7 v2 / FHIR?"* or *"Why is that hard?"*

## 1.2 "What are HL7 v2 and FHIR?"

HL7 v2 is the messaging standard almost every hospital runs: text lines called segments (`PID` for
patient, `OBX` for a result), fields separated by `|`, components by `^`. It's event-oriented:
"this happened".

FHIR is HL7's modern standard: resources as JSON, with a REST API. It's data-oriented: "here is the
patient, here is the result". India's ABDM health records use it.

## 1.3 "Why is it hard? Isn't it just format conversion?"

The conversion is the easy half. The hard half is that it must never lose or duplicate clinical
data, while the process can crash at any instant and the FHIR server can be slow, down, or answer
after a timeout. A lost lab result or a duplicated patient is a real safety problem.

→ Likely next: *"So how do you guarantee that?"* → 2.1.

## 1.4 "How did you test it?"

Four layers. 60 automated tests (parser edge cases, MLLP framing split at every byte position,
each message type, idempotency, retries). A reference answer: apply every message in order to an
in-memory FHIR store, with no concurrency and no failures. An end-to-end test with faults. And the
crash test: `kill -9` under load, ten times, then compare with the reference. All of it runs in
GitHub Actions on every push.

---

# Level 2 — Intermediate

## 2.1 "When do you send the ACK?" ★

Only after the message is committed to SQLite and fsynced. Walk the crash windows:

- die before the commit: the sender got no ACK, so it resends;
- die after the commit but before the ACK: the sender resends, and I recognise the duplicate by
  sender plus control id (MSH-10) and answer AA again without storing it twice;
- die after the ACK: the message is on disk and gets delivered after restart.

No window loses a message or stores it twice. That's store and forward.

→ *"Why not forward to FHIR first, then ACK?"* Then every sender stalls whenever the FHIR server is
slow, because HL7 senders send one message at a time per connection. Store and forward decouples
them.

## 2.2 "What happens if the FHIR server times out?" ★

That's the hard case, because I can't know whether it applied the Bundle. So I retry, and make the
retry harmless: every resource is written with a FHIR conditional request keyed by a business
identifier. `PUT Patient?identifier=mrn-system|CH0001234` means "update the patient with this MRN,
or create it". Doing it twice gives the same state as once. At-least-once delivery plus idempotent
writes gives the effect of exactly-once.

→ *"How do you know it works?"* The crash test's FHIR server applies 2% of Bundles and then drops
the connection without answering. Those get retried, and the final data still has no duplicates.

## 2.3 "How do retries work?" ★

I classify each outcome. 2xx: delivered. Timeouts, connection errors, 429 and 5xx like 503:
transient, retried with exponential backoff (0.5 s, 1, 2, 4... capped at 60 s) plus jitter, and I
respect `Retry-After`. Other 4xx: permanent, straight to the dead-letter queue, because sending a
bad request again won't help. After 10 failed attempts a transient failure also goes there. Dead
letters wait for a person, who can requeue them from the CLI.

→ *"Why jitter?"* If an outage fails 500 messages together, without jitter they all retry at the
same instant and knock the server over again.

## 2.4 "How do you keep messages in order?" ★

Per patient, not globally. A message is eligible only if it's the oldest pending message of its
patient: one SQL query with a correlated `MIN(seq)` subquery. If that message is waiting for a
retry, the patient's later messages wait; other patients don't. Patients are split across worker
threads by CRC32 of the MRN, so one patient is never delivered by two workers at once.

→ *"Why does order matter if writes are idempotent?"* Idempotent makes *repeats* safe, not
*reordering*. An old address delivered after the new one would overwrite it.

## 2.5 "Threads or processes? Why?" ★

Threads, because delivery is I/O-bound: a worker spends almost all its time waiting for the FHIR
server, and a thread waiting on a socket releases the GIL. Measured with a 5 ms server: 150 messages
a second with one thread, 294 with two, 682 with eight, and slower with sixteen, where the GIL
and SQLite's write lock start to dominate. In my other project, a fraud-detection
stream engine, the work is CPU-bound, so I used processes there. Same language, opposite choice,
measured both times.

## 2.6 "What do AA, AE and AR mean?"

AA: accepted and stored. AE: the content is wrong. I send it for a bad date or a missing MRN, with
an ERR segment saying where (`PID^1^7`) and what (`102^Data type error`). AR: rejected for reasons
other than content: unsupported message type, or storage temporarily failed, so try later.

---

# Level 3 — Advanced

## 3.1 "Tell me about a bug." ★ the Nagle story

One delivery worker did 23 messages a second against a local server. 1/23 is about 43 ms, and a
suspiciously round 40 ms smells like a timer, not slow code. The cause was Nagle's algorithm on
the server interacting with delayed ACKs on the client: Python's `http.server` writes headers and
body as two small sends, the body waits for the ACK of the headers, and the client delays that
ACK by up to 40 ms. Setting TCP_NODELAY took one worker from 23 to about 1,360 messages a second.

↳ *"How did you find it?"* Measured throughput per worker, did the arithmetic, recognised the
40 ms signature.

## 3.2 "Tell me about group commit." ★

fsync costs about the same for one message as for a hundred. So the writer takes everything queued
and commits it in one transaction, one fsync. While a commit runs, new messages queue up and go in
the next batch. No timer, so a lone message isn't delayed. The database work runs on one dedicated
thread so the asyncio event loop keeps serving connections during the fsync.

↳ *"Did it help?"* On a disk where fsync really flushes, yes: with one commit per message
intake stayed at 47–66 messages a second no matter how many senders; with group commit it was 114
at 8 senders and 181 at 64, 3.2 times more. With one sender it can't help, and there was nothing
to group.

↳ *"What did you learn from measuring it?"* That inside WSL2, fsync returned in 5 µs, much too fast
to have reached an SSD, so durability inside that VM is weaker than the code asks for. On the
Windows drive it was 1.1 ms. Durability depends on the whole stack.

## 3.3 "Why validate before the ACK instead of during delivery?" ★

So the sender learns about bad data immediately, with an AE pointing at the exact field, while
someone still remembers the message. If I validated later, every content error would become a dead
letter traced back by hand. And I reject rather than guess: a birth date I can't parse isn't
dropped or "fixed", because a quietly wrong clinical record is worse than a visible error.

↳ *"What does schema validation not catch?"* FHIRPath invariants, terminology bindings beyond fixed
lists, most cardinality. It doesn't even require `Observation.status`. So it's necessary, not
sufficient; tests cover what the converter must always set, and the full check is HL7's Java
validator.

↳ *"Isn't validation slow?"* It's 85–90% of the CPU per message. It was about 2 ms; profiling showed
the time was in `$ref` resolution, not checking. Validating each resource against its own
definition, and inlining the primitive types, cut it by about 40%, to 0.3–1.3 ms. That limits one
process to roughly 350–550 messages a second, comfortably above a busy hospital's peak of tens to
a few hundred.

## 3.4 "Why does a lab result only *conditionally create* the patient?"

Because only the registration system owns demographics. The lab's copy of the patient in its PID
segment may be older or abbreviated. If the lab message did a conditional update, it could
overwrite a corrected address with an old one. So ADT uses `PUT` (update or create); lab and
pharmacy use `POST` with `ifNoneExist` (create only if absent). There's a test for exactly that.

## 3.5 "How does the crash test decide pass or fail?"

Three checks. Every generated message is in the store exactly once: the set of (sender, control id)
pairs equals the generated set. Every message ends up delivered, none dead. And the FHIR server's
canonical state, meaning resources keyed by business identifier with server ids and versions
stripped, equals the reference state exactly. The canonical-state function also fails if two
resources share an identifier: that's the duplicate check.

↳ *"What can't it prove?"* Power-cut safety. `kill -9` kills the process, but the OS still flushes
its cache. Power loss depends on the disk honouring fsync, and I measured that inside WSL2 it
doesn't.

---

# Level 4 — Deep follow-ups

## 4.1 "Why is MSH numbered differently?"

MSH-1 is defined as the field separator character itself. So after splitting `MSH|^~\&|HIMS` on
`|`, HIMS is at index 2 but is MSH-3. My parser inserts the separator as a fake field for MSH, so
`field(n)` means HL7 field n everywhere.

## 4.2 "How do you find message boundaries on TCP?"

MLLP: `0x0B` before, `0x1C 0x0D` after. TCP is a byte stream, so the decoder buffers and returns
complete frames. Edge cases: the two-byte end marker split across reads (I rescan one byte back),
junk before a start byte, a new start before an end (the sender abandoned a frame), a size limit.
The test splits a stream at every byte position.

## 4.3 "Why CRC32 to assign patients to workers?"

Python randomises `hash()` for strings on every interpreter start. CRC32 is stable, so the
assignment means the same after a restart and is easy to reason about.

## 4.4 "Why SQLite and not Kafka or Postgres?"

A busy hospital produces tens to hundreds of messages per second; one SQLite file in WAL mode
handles that, and it's one file to inspect at 3 a.m. The limit is that it lives on one machine:
losing the machine loses the undelivered backlog. For high availability I'd move the queue to
something replicated.

## 4.5 "What would you do with three more days?"

1. Patient merge (ADT^A40): two MRNs that turn out to be the same person. The hardest identity
   problem in hospital integration.
2. Run the crash test against HAPI FHIR, a real server, instead of my stand-in.
3. Billing (DFT^P03 → ChargeItem), to complete the OPD flow.

---

# "What if" questions

| Question | Short answer |
|---|---|
| What if the FHIR server is down for a day? | Intake keeps accepting; messages wait as pending with backoff capped at 60 s; when it returns, the backlog drains, still in order per patient. Disk space is the limit. |
| What if two hospitals use the same MRN? | The identifier system distinguishes them: each facility gets its own system URI. |
| What if a sender reuses a control id for a new message? | Different content under the same id → AE 205; I don't silently drop the new message. |
| What if a message is dead-lettered and later requeued? | It's delivered after messages that came after it; ADR 0005 documents that trade-off. |
| What about patient privacy? | The store holds PHI in plain text; production needs disk encryption, access control, retention, and TLS on MLLP. |

---

# Red flags — things not to say

- ❌ "It's exactly-once." → It's at-least-once delivery with idempotent writes: the *effect* is
  exactly-once.
- ❌ "Validated FHIR, so it's correct." → Schema-valid isn't fully valid; say what JSON Schema
  doesn't check.
- ❌ "It's production-ready." → Single machine, no TLS, seven message types, a stand-in FHIR server.
- ❌ "Threads don't work in Python." → They're right here, for I/O-bound work.
- ❌ Quoting a benchmark number without "on my laptop, under WSL2".

---

# How to practise

1. Say the 60-second pitch out loud until it takes under a minute without notes.
2. Draw the architecture from memory, then narrate the journey of one message (learning guide,
   chapter 3).
3. For each ★ question, answer it, then the "↳" follow-ups, without looking.
4. Run `python3 -m hl7bridge crash-test --patients 300 --kills 4` and explain every field of the
   report.
5. Read a real ORU message line by line and say which FHIR field each value lands in.
