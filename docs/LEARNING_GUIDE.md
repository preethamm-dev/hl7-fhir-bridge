# hl7-fhir-bridge — Learning Guide

**This document is for me.** Not for recruiters, not for senior engineers. It is written so
that I can read it on my own, without needing someone to explain the vocabulary, and end up
able to close it and explain the system myself.

Rules it follows:

- **Every unfamiliar term gets a plain-English definition the first time it appears.**
- **Every concept goes simple → example → why it matters → how this project uses it → the
  actual code → trade-offs.**
- **Every section is tagged** so I know how deeply to learn it:

| Tag | Meaning |
|---|---|
| 🔴 **Must understand deeply** | I will be asked about this. Do not move on until I can explain it without notes. |
| 🟡 **Should understand** | Know what it is and why it is there. Being able to discuss it is enough. |
| 🟢 **Nice to know** | Read once. Do not spend study time memorising it. |

> Having this guide does not mean I know this material. It is the textbook, not the exam.

---

## Chapter 0 — How to use this

**First read (2 hours).** Chapters 1–3. Skip anything tagged 🟢. Goal: draw the system on
paper and say what happens to one registration message from the moment the hospital system
sends it to the moment it is in the FHIR server.

**Second read (the real work).** Chapters 4–16, one per sitting, with the code open next to it.
Run the commands. Change something and see which test fails.

**Coming back after weeks away?** Read chapter 3 (the journey of one message). It rebuilds the
whole mental model faster than anything else here.

**At the end of most chapters** there are questions. If I can't answer them with the code
closed, the chapter isn't finished.

Commands assume I'm in the repo folder with the path set:

```bash
cd ~/projects/hl7-fhir-bridge
export PYTHONPATH=src:tests
python3 -m unittest discover -s tests     # 60 tests, about 15 seconds
```

---

# Chapter 1 — What this project is

## The one-sentence version 🔴

**A hospital integration engine: it receives HL7 v2 messages from hospital systems over TCP,
converts them to FHIR, and delivers them to a FHIR server without ever losing or duplicating
one, even when it is killed or the server fails.**

## The words in that sentence 🔴

- **Hospital system.** Software in one department: the registration desk (patient
  administration), the lab (LIS, laboratory information system), the pharmacy, the doctor's
  ordering screen. A hospital has many, from different vendors.
- **HL7 v2.** The oldest and still most widely used standard for these systems to tell each
  other what happened: "patient registered", "test ordered", "result ready". It's plain text
  with `|` and `^` separators, designed in the late 1980s. Almost every hospital in the world
  runs it.
- **TCP / MLLP.** HL7 v2 messages travel over a plain TCP connection. MLLP (Minimal Lower Layer
  Protocol) is the tiny wrapper that marks where each message starts and ends.
- **FHIR** (said "fire"). The modern standard: the same kind of information, as JSON
  "resources" (Patient, Encounter, Observation...) behind a REST API. New apps, national health
  records (India's ABDM uses FHIR), and analytics want FHIR.
- **FHIR server.** A database with a FHIR API. Products: HAPI FHIR (open source), Azure Health
  Data Services, Google Cloud Healthcare API.
- **Integration engine.** The program in the middle that receives, converts, routes and
  delivers messages. Hospitals buy these (Mirth Connect, Rhapsody, Cloverleaf, InterSystems). This
  project is a small one, built from scratch.
- **Never losing or duplicating.** The hard part, and the point of the project.

## Why build one 🟡

Because the gap between HL7 v2 and FHIR is a real, current problem: hospitals run old systems
that speak v2, while everything new wants FHIR. Somebody has to translate, reliably, forever.

And because it combines several hard engineering problems in one realistic setting: parsing a
fiddly text format, framing on TCP, durability, idempotency, retries, ordering, and proving all
of it with crash tests.

It also connects to work I've done: at my job I documented a healthcare client's outpatient
(OPD) workflow (registration → consultation → lab → pharmacy → billing). The message types here
follow those stages.

## What it actually does 🔴

```
registration desk ─┐                                            ┌─▶ Patient, Encounter
lab system        ─┼─ HL7 v2 / MLLP ─▶  hl7-fhir-bridge  ─ FHIR ─┼─▶ ServiceRequest
pharmacy          ─┘     (TCP)          store, retry,    (HTTP) ├─▶ DiagnosticReport, Observation
                   ◀──── ACK ─────────  order, dedupe           └─▶ MedicationRequest
```

| HL7 message | Meaning | FHIR resources |
|---|---|---|
| ADT^A04 | outpatient registered | Patient + Encounter (arrived) |
| ADT^A01 | inpatient admitted | Patient + Encounter (in progress) |
| ADT^A08 | patient details corrected | Patient |
| ADT^A03 | visit ended / discharged | Patient + Encounter (finished) |
| ORM^O01 | lab test ordered | ServiceRequest |
| ORU^R01 | lab results | DiagnosticReport + Observations |
| RDE^O11 | prescription | MedicationRequest |

Proven by: 60 tests, a crash test that kills the bridge with `kill -9` again and again while a
deliberately unreliable FHIR server fails requests, and a comparison of the final FHIR data with
a reference answer.

**Questions.** What is HL7 v2? What is FHIR? Why does a hospital need something between them?
What does "never losing or duplicating" mean for a lab result?

---

# Chapter 2 — The architecture, in plain terms 🔴

## The shape of it

```
                         ┌──────────────────── one process ─────────────────────┐
 sending system ──MLLP──▶│ Intake (asyncio event loop, main thread)             │
                ◀──ACK───│   1. parse  2. convert  3. validate                  │
                         │   4. queue ──▶ writer ──▶ SQLite commit + fsync      │
                         │   5. ACK only after the commit                       │
                         │                              │                       │
                         │                       data/bridge.db                 │
                         │                              │                       │
                         │ DeliveryWorker × N (threads) ◀┘                       │
                         │   oldest pending message per patient → HTTP POST     │
                         │   ok → delivered │ transient → retry │ else → dead   │
                         └──────────────────────────────────────┬───────────────┘
                                                                ▼
                                                           FHIR server
```

## The three ideas to take from this

1. **Store and forward.** The ACK is sent after the message is safely on disk, never before
   (chapter 10). Delivery happens later, separately.
2. **Idempotent delivery.** Every FHIR write is keyed by the hospital's own numbers (MRN, order
   number), so sending something twice does no harm (chapter 12). That's what lets the bridge
   retry freely.
3. **Order per patient, parallel across patients** (chapter 14).

## Where the code lives

| File | What it does | Chapter |
|---|---|---|
| `hl7.py` | parse HL7 v2 text: segments, fields, components, escaping | 4 |
| `mllp.py` | find message boundaries in a TCP byte stream | 5 |
| `hl7time.py` | HL7 timestamps → FHIR dates | 7 |
| `convert.py` | HL7 message → FHIR transaction Bundle | 6, 7 |
| `ack.py` | build AA / AE / AR acknowledgements | 8 |
| `fhirschema.py` | validate against the official FHIR schema | 9 |
| `store.py` | the SQLite message store: states, retries, dead letters | 10, 13 |
| `intake.py` | the MLLP listener, with group commit | 11, 15 |
| `delivery.py` | delivery worker threads, retry policy | 13, 14 |
| `fhirclient.py` | HTTP POST to the FHIR server, classify the result | 13 |
| `bridge.py` | runs intake and delivery together | 2 |
| `fhirserver.py` | a small FHIR server for tests, with fault injection | 16 |
| `generator.py` | synthetic OPD traffic for made-up patients | 16 |
| `sender.py` | an MLLP client that behaves like a hospital system | 16 |
| `verify.py` | the reference answer | 16 |
| `crashtest.py` | kill -9 under load, then verify | 16 |
| `bench.py` | the benchmarks | 18 |

---

# Chapter 3 — The journey of one message 🔴

A patient, Ravi Kumar, registers at the OPD desk at 9:30.

## Step 1 — the registration system sends an ADT^A04

```
MSH|^~\&|HIMS|CITYHOSP|BRIDGE|CITYHOSP|20261215093000||ADT^A04^ADT_A01|HIMS00000001|P|2.5
EVN|A04|20261215093000
PID|1||CH0001234^^^CITYHOSP^MR||Kumar^Ravi||19850312|M|||12 Anna Salai^^Chennai^TN^600018^IND^H||9876543210^PRN^CP
PV1|1|O|OPD-GEN^R4^^CITYHOSP||||D1001^Iyer^Lakshmi^^^Dr.|||GEN|||||||||V000777
```

(Segments are really separated by carriage returns, `\r`; shown here on separate lines.) It is
wrapped in MLLP bytes, `0x0B` before and `0x1C 0x0D` after, and written to the TCP connection.

## Step 2 — intake finds the message in the byte stream

`MllpDecoder.feed()` gets whatever bytes TCP delivered and returns complete messages. TCP might
deliver this message in three pieces; the decoder waits until it has the end marker.

## Step 3 — parse

`Message.parse()` reads the delimiters from the message itself (`|` and `^~\&`), splits it into
segments and fields. `msg.message_type` is `("ADT", "A04")`, `msg.control_id` is
`HIMS00000001`.

## Step 4 — convert to FHIR

`convert()` builds a **transaction Bundle** with two entries:

- a Patient (name, birth date, sex, phone, address, MRN `CH0001234`), requested as
  `PUT Patient?identifier=…/mrn|CH0001234` ("create or update the patient with this MRN");
- an Encounter (visit `V000777`, status `arrived`, class ambulatory, doctor, room), pointing at
  the Patient entry.

## Step 5 — validate

`FhirSchema.bundle_errors()` checks both resources against the official FHIR R4 schema. If the
birth date had been `12/03/1985`, conversion would have already refused it, and the reply would
be **AE** with an ERR segment pointing at PID-7. Here everything is valid.

## Step 6 — store durably

The message, its Bundle, the patient key (`CH0001234`) and its arrival number go on a queue.
The writer thread commits everything on the queue in one SQLite transaction and waits for
fsync. The message is now in state `pending`.

## Step 7 — ACK

Only now does intake send `MSA|AA|HIMS00000001`. The registration system can forget the message.

## Step 8 — deliver

Intake wakes the delivery workers. Patient `CH0001234` belongs to worker `crc32("CH0001234") %
4`. That worker asks the store for the oldest pending message of each of its patients, gets
this one, and POSTs the Bundle to the FHIR server.

## Step 9 — the FHIR server applies it

No Patient has that MRN yet, so it creates Patient/1 and Encounter/2, and rewrites the
Encounter's reference to point at `Patient/1`. It answers 200 with `201 Created` for each entry.

## Step 10 — mark delivered

The worker sets the message to `delivered`. If the server had answered 503, the message would
stay `pending` with a retry time a little later; if it had answered 400, it would go to `dead`.

**Questions.** At which step is the message safe from a crash? What happens if the bridge dies
between step 6 and step 7? Between step 9 and step 10?

---

# Chapter 4 — HL7 v2: reading the format 🔴

## Simple version

An HL7 v2 message is lines of text. Each line is a **segment**, named by its first three letters
(MSH = message header, PID = patient identification, PV1 = patient visit, OBX = observation).
Inside a segment, `|` separates **fields**, numbered from 1. A field can be split further:

| Character | Separates | Example |
|---|---|---|
| `\r` | segments | (line breaks) |
| `\|` | fields | `PID\|1\|\|CH0001234` |
| `~` | repetitions of a field | `CH0001234^^^H^MR~1234-5678^^^UIDAI^NI` (two ids) |
| `^` | components | `Kumar^Ravi` (family^given) |
| `&` | subcomponents | rare |
| `\` | escape | `\F\` means a literal `\|` |

"PID-5.2" means: PID segment, field 5, component 2, the given name.

## Two traps 🔴

**1. The delimiters are declared by each message.** The 4th character of the message is the
field separator, and MSH-2 lists the other four (`^~\&`). They are almost always these, but a
parser must read them, not assume them. `Message.parse()` does:

```python
fs = text[3]
end = text.find(fs, 4)
enc_chars = text[4:end] if end != -1 else text[4:]
...
enc = Encoding(fs, enc_chars[0], enc_chars[1], enc_chars[2], enc_chars[3])
```

A test sends a message with `#!*%$` as delimiters and checks it parses.

**2. MSH is numbered differently.** MSH-1 is defined as *the field separator character itself*.
So in `MSH|^~\&|HIMS|...`, after splitting on `|`, `HIMS` is at index 2 but it is MSH-3. Every
other segment: index n is field n. `Message.parse()` inserts the separator as a fake first field
for MSH, so `field(n)` means "HL7 field n" everywhere:

```python
fields = line.split(fs)
if name == "MSH":
    fields.insert(1, fs)  # MSH-1 is the separator itself
```

## Escaping: split first, unescape last 🔴

A value that contains `|` (say, a doctor's note) is sent as `\F\`. The parser must split on the
real `|` characters first, and only then turn `\F\` back into `|`. Doing it the other way round
would split the note in two. `Segment.components()` splits by repetition, then component, then
subcomponent, and calls `unescape()` on each final value.

`escape()` does the reverse when the bridge writes an ACK, and it escapes the escape character
first, or it would escape its own escapes.

## Other details 🟡

- Senders use `\r`, but `\n` and `\r\n` turn up in practice; the parser accepts all three.
- Empty fields at the end of a segment are usually left out entirely, so `field(40)` on a short
  segment returns `""` rather than failing.
- Character sets: HL7 defaults to ASCII, MSH-18 can say otherwise. Intake decodes UTF-8 and falls
  back to Latin-1, which can decode any byte, so no message is lost to a decoding error.

**Questions.** Why can't a parser hard-code `|` and `^`? What is MSH-3 in
`MSH|^~\&|LIS|...`? Why is unescaping done last?

---

# Chapter 5 — MLLP: finding messages in a TCP stream 🔴

## Simple version

TCP delivers a stream of bytes, like water through a pipe. It does not keep the boundaries of
what was written. Two messages sent separately may arrive as one read; one message may arrive
in three reads. So every protocol on TCP needs **framing**: a way to know where a message ends.

MLLP's framing is two special bytes:

```
0x0B  <message>  0x1C 0x0D
start            end
```

## How this project uses it

`MllpDecoder` keeps a buffer. `feed(data)` appends whatever arrived and returns every complete
message found so far, keeping the rest:

```python
def feed(self, data: bytes) -> list[bytes]:
    buf = self._buf
    buf += data
    frames = []
    while True:
        if not self._in_frame:
            start = buf.find(START)
            ...                      # skip junk before the start byte
        end = buf.find(END, self._scan_from)
        ...
        if end == -1:
            self._scan_from = max(0, len(buf) - 1)   # see below
            return frames
        frames.append(bytes(buf[:end]))
        del buf[: end + len(END)]
        self._in_frame = False
```

## The edge cases, all tested 🔴

- **The end marker split across reads.** `0x1C` arrives at the end of one read and `0x0D` at the
  start of the next. That's why the next search starts *one byte back*. The test feeds a stream
  cut at *every* possible position.
- **Junk before a start byte** is skipped and counted.
- **A new start byte before the end** means the sender gave up on the previous message (it
  crashed mid-send); the partial message is dropped.
- **A frame that never ends** would grow forever, so there's a size limit (1 MiB); past it, the
  connection is closed.
- **Not rescanning** (🟢): `_scan_from` remembers where the search for the end marker got to, so a
  large message arriving in many small pieces isn't searched from the start each time.

**Questions.** Why does TCP need framing? What happens if `0x1C` and `0x0D` arrive in different
reads? Why is there a maximum frame size?

---

# Chapter 6 — FHIR in one chapter 🔴

## Resources

FHIR splits healthcare data into **resources**, each a JSON object with a `resourceType`:

```json
{"resourceType": "Patient",
 "identifier": [{"system": "https://cityhospital.example.org/fhir/sid/mrn", "value": "CH0001234"}],
 "name": [{"family": "Kumar", "given": ["Ravi"]}],
 "gender": "male", "birthDate": "1985-03-12"}
```

The ones this project writes: Patient, Encounter (a visit), ServiceRequest (an order),
DiagnosticReport (a report of results), Observation (one result), MedicationRequest (a
prescription).

## `id` vs `identifier` 🔴

This distinction is central to the whole design.

- **`id`**: the FHIR server's own id for the resource (`Patient/1`). Assigned by the server.
  The bridge never knows it in advance.
- **`identifier`**: a business identifier, the number the hospital uses (MRN `CH0001234`),
  with a **system**, a URI saying whose numbering it is (`…/sid/mrn`). The system matters
  because "1234" as an MRN and "1234" as an order number are different things.

## References

Resources point at each other: an Observation's `subject` is `{"reference": "Patient/1"}`. Inside
one Bundle, before the server has assigned ids, entries refer to each other by temporary
`urn:uuid:…` names, and the server rewrites them.

A reference can also be **logical**: `{"identifier": {"system": …, "value": "V000777"}}`, meaning
"the Encounter with this visit number", without knowing its id. The bridge uses that for
resources another message owns (chapter 12).

## Bundles and transactions 🔴

A **Bundle** is a list of entries. A **transaction** Bundle is applied **all-or-nothing**: if
one entry fails, none of them happen. Each entry says what to do:

```json
{"fullUrl": "urn:uuid:a0b6c293-…",
 "resource": {"resourceType": "Patient", …},
 "request": {"method": "PUT", "url": "Patient?identifier=…/mrn%7CCH0001234"}}
```

## Conditional requests 🔴

- **Conditional update**: `PUT Patient?identifier=system|value` means "find the Patient with this
  identifier; update it if it exists, create it if it doesn't". Idempotent: doing it twice gives
  the same result.
- **Conditional create**: `POST Patient` with `ifNoneExist: identifier=system|value` means "create
  it only if no Patient has this identifier". Also idempotent.

These two are what make retries safe (chapter 12).

## Terminologies 🟡

Codes come from shared code systems, identified by URI:

- **LOINC** (`http://loinc.org`): lab tests. `4548-4` is Hemoglobin A1c.
- **UCUM** (`http://unitsofmeasure.org`): units. `mg/dL`, `%`.
- **HL7 tables** (`http://terminology.hl7.org/CodeSystem/v2-0162`): HL7's own code lists (routes,
  identifier types...).
- Codes the hospital invented (its formulary) get a system under the hospital's own base URL.

**Questions.** What is the difference between `id` and `identifier`? What does a conditional
update do if the resource doesn't exist? Why use a transaction Bundle?

---

# Chapter 7 — The mapping, HL7 to FHIR 🟡

`convert.py`. One function per message family, all producing one transaction Bundle.

## What goes where (the main fields)

| HL7 | FHIR | Notes |
|---|---|---|
| PID-3 (type MR) | Patient.identifier | the MRN; required |
| PID-5 | Patient.name | family^given^middle^suffix^prefix |
| PID-7 | Patient.birthDate | precision kept |
| PID-8 | Patient.gender | M/F/O/U → male/female/other/unknown; anything else rejected |
| PID-11, PID-13 | address, telecom | |
| PV1-2 | Encounter.class | O → AMB, I → IMP, E → EMER |
| PV1-19 | Encounter.identifier | the visit number; required for ADT |
| PV1-44/45 | Encounter.period | admit / discharge times |
| ORC-1 | status | NW → active, CA → revoked, DC → revoked (stopped for drugs)... |
| ORC-2 / ORC-3 | identifiers | placer (who ordered) / filler (who performs) order numbers |
| OBR-4 | ServiceRequest.code, DiagnosticReport.code | LOINC |
| OBR-25 | DiagnosticReport.status | P → preliminary, F → final, C → corrected |
| OBX-2 + OBX-5 | Observation.value[x] | NM → valueQuantity, SN `>^400` → quantity with comparator, ST → valueString, CE → valueCodeableConcept |
| OBX-6, OBX-7, OBX-8 | unit, referenceRange, interpretation | `4.0-5.6` → low/high; H → high |
| RXE-2, RXE-1, RXR-1 | medication, timing, route | `1^BID` → twice a day |

## Ownership 🔴

ADT messages *own* the patient's demographics, so they `PUT` the Patient. Orders and results also
carry a PID segment, but it may be an older copy, so they only create the Patient if it doesn't
exist yet. Encounters are owned by ADT: an order points at its visit with a logical reference
instead of touching the Encounter.

## Rejecting instead of guessing 🔴

Every value that doesn't fit raises `MappingError(text, location, code)`:

```python
if raw not in _GENDER:
    raise MappingError(f"unknown sex code {raw!r}", "PID-8", TABLE_VALUE_NOT_FOUND)
```

The location and code go into the ERR segment of the AE reply (chapter 8). Nothing is silently
dropped or invented. In healthcare a visible error is better than a quietly wrong record.

## Timestamps 🟡

HL7 writes `20261215093000`, optionally with `+0530`. FHIR wants `2026-12-15T09:30:00+05:30`
and *requires* the zone. When the zone is missing, the configured default (`+05:30`, India) is
used (ADR 0006). Dates keep their precision: `1985` stays a year, it doesn't become 1 January.

## Deterministic output 🟢

Temporary `urn:uuid:` names are derived from the identifiers with `uuid5`, so the same message
always produces exactly the same Bundle, byte for byte. Tests compare Bundles directly.

## 🟢 A known limitation: decimal precision

FHIR says `5.40` and `5.4` are different (precision is meaningful). Python's `json` writes floats,
so `5.40` comes out as `5.4`. Fixing it needs custom JSON writing; noted, not done.

**Questions.** Why does an ORU only conditionally create the Patient? What happens to a message
with sex code `X`? Why must a missing time zone be filled in?

---

# Chapter 8 — Acknowledgements: AA, AE, AR 🔴

Every message gets an ACK back, which echoes the message's control id (MSH-10) in MSA-2. MSA-1 is
the verdict:

| Code | Meaning | When the bridge sends it | What the sender should do |
|---|---|---|---|
| **AA** | accepted | stored durably | forget the message |
| **AE** | error | the content is wrong (bad date, missing MRN, control id reused) | fix the data, don't resend as is |
| **AR** | reject | unsupported type/version, unreadable, or storage temporarily failed | resend later, or route elsewhere |

An AE or AR carries an **ERR segment**: where (ERR-2: `PID^1^7` = PID, first occurrence, field
7), what (ERR-3: code from HL7 table 0357, e.g. `102^Data type error`), how bad (ERR-4: `E`),
and a message for humans (ERR-8).

`ack.build_ack()` also swaps sender and receiver: the ACK's MSH-3 is the original's MSH-5.

**A duplicate gets AA again**, with the text "duplicate: already received". The message *is* safe,
which is all the sender needs to know.

**Questions.** What's the difference between AE and AR? Why does a duplicate get AA and not an
error?

---

# Chapter 9 — Validation against the official schema 🟡

## What it is

HL7 publishes a JSON Schema for FHIR R4: a machine-readable description of every resource
(allowed fields, types, patterns, code lists). `schema/fhir.schema.json.zip` is that file,
unmodified. `jsonschema` (the only dependency) checks resources against it.

## Why

It's an independent judge of the converter. Mistakes it catches (all in `SchemaTest`):

- a misspelled field (`brithDate`): "Additional properties are not allowed";
- a code outside its list (`"gender": "man"`);
- a malformed date (`1985-3-12`);
- an id with a space.

## What it doesn't catch 🔴

JSON Schema can't express FHIRPath invariants (rules across fields), terminology bindings beyond
fixed lists, or most cardinality. For example it doesn't require `Observation.status`, which
FHIR does. So: **necessary, not sufficient**. The converter always sets those fields, and tests
check them. The complete check is HL7's Java validator.

## Making it fast 🟢

Measured first: about 2 ms per message, mostly spent resolving `$ref`s (every field points at its
type's definition). Two changes, neither altering what is checked:

1. Validate each resource against its own definition, not the root schema's `oneOf` over all
   145 resource types.
2. Copy the definitions of primitive types (string, code, dateTime...) in place of their `$ref`.
   They contain no references themselves, so copying is safe. Complex types stay references,
   because some are recursive.

Result: about 40% faster; now 0.3–1.3 ms per message depending on its size (BENCHMARKS.md).

---

# Chapter 10 — Store and forward, and what "durable" means 🔴

## Simple version

The bridge promises the sender "I have your message" (AA). It must keep that promise even if it
crashes a microsecond later. So the message has to be **on disk** before the ACK goes out.

## The crash windows 🔴

| The bridge dies... | Sender got an ACK? | Message stored? | What happens |
|---|---|---|---|
| before the commit | no | no | sender resends; stored then |
| after the commit, before the ACK | no | yes | sender resends; recognised as a duplicate, AA again |
| after the ACK | yes | yes | delivered after restart |

In no row is a message lost, and in no row is it stored twice.

## fsync 🔴

Writing a file puts the data in the operating system's memory (page cache) first. It reaches the
disk later. `fsync` says "don't return until this is on the disk". SQLite with
`synchronous=FULL` calls fsync on every commit.

A process crash (`kill -9`) doesn't lose data in the page cache; the OS still has it. A power cut
does. fsync protects against both.

## WAL mode 🟡

In WAL (write-ahead log) mode, SQLite appends each committed transaction to a log file instead of
rewriting the database in place. Readers keep reading the old version while a write is happening,
so delivery workers never block intake.

## FULL for intake, NORMAL for delivery 🔴

`synchronous` is a setting per connection. Intake's connection uses FULL (its commit is a promise
to the sender). Delivery workers use NORMAL: marking a message delivered doesn't wait for fsync.
If a power cut loses that mark, the message is delivered again, and that's harmless (chapter 12).
Trading a rare harmless redelivery for fewer fsyncs.

## 🔴 A finding about this laptop

Measured: inside WSL2 (the Linux VM), write + fsync takes **0.005 ms**. On the Windows drive,
**1.09 ms**. A real flush to an SSD takes at least tenths of a millisecond, so 5 µs means the flush
inside the VM stops at a cache and doesn't reach the physical disk. On this machine, a power cut
could lose commits that the code asked to be durable. The code is right; the virtual disk doesn't
honour it. That's why the benchmarks measure intake on both disks.

Lesson: **durability depends on the whole stack**, not just on calling fsync.

**Questions.** Why can't the ACK be sent before the commit? What does fsync protect against that a
normal write doesn't? Why is NORMAL safe for delivery marks?

---

# Chapter 11 — Group commit 🔴

## Simple version

An fsync costs about the same for one message as for a hundred. So instead of one transaction per
message, commit **everything that's waiting** in one transaction: one fsync, many messages.

## Example

10 connections each send a message at the same moment. Without grouping: 10 commits, 10 fsyncs,
one after another; the last sender waits for all 10. With grouping: the first commit takes message
1; while it runs, messages 2–10 arrive and wait; the next commit takes all nine. Two fsyncs.

## How this project uses it

`Intake._writer_loop()`:

```python
while True:
    batch = [await self._queue.get()]           # wait for at least one
    if self.config.group_commit:
        while len(batch) < self.config.max_batch and not self._queue.empty():
            batch.append(self._queue.get_nowait())   # plus everything already waiting
    outcomes = await loop.run_in_executor(self._db_thread, self._store.insert_batch, [...])
    for (_, done), outcome in zip(batch, outcomes):
        done.set_result(outcome)                 # each sender's ACK can now go
```

No timer: a lone message is committed immediately, never held back waiting for company. Batches
form naturally when there's load.

`insert_batch` runs on a dedicated single thread, so the event loop keeps reading from other
connections while the fsync is in progress, which is exactly when the next batch builds up.

## Futures 🟡

A **future** is a placeholder for a result that doesn't exist yet. Each queued message carries
one; the connection handler `await`s it; the writer fills it in after the commit. That's how the
handler knows its message is safe and can send the ACK.

## Measured

On the Windows drive, where fsync really flushes: one commit per message gives 47–66
messages/s whatever the number of senders; group commit gives 114 with 8 senders and 181 with 64
(3.2×). With one sender there's nothing to group, so it makes no difference. Inside WSL2, where
fsync is nearly free, intake is limited by CPU instead, and group commit hardly matters.

**Questions.** Why does group commit help only with many connections? Why is there no timer? Why is
the database work on its own thread?

---

# Chapter 12 — Duplicates and idempotency 🔴

## Simple version

**Idempotent**: doing it twice has the same effect as doing it once. Pressing a lift button twice
is idempotent; paying a bill twice is not.

Every link in this system can repeat things:

- a sender that didn't get an ACK resends (**at-least-once** from the sender);
- the bridge retries a delivery whose response was lost (**at-least-once** to the server).

At-least-once plus idempotent processing equals the effect of **exactly once**. That's the whole
strategy, applied twice.

## At intake: recognising resent messages

`(sender, control_id)` is UNIQUE in the store. A resend hits the constraint:

```python
cur = conn.execute("INSERT ... ON CONFLICT (sender, control_id) DO NOTHING", ...)
if cur.rowcount == 1:
    outcomes.append(Outcome.STORED)
    continue
(digest,) = conn.execute("SELECT digest FROM messages WHERE sender = ? AND control_id = ?", ...)
outcomes.append(Outcome.DUPLICATE if digest == item.digest else Outcome.CONFLICT)
```

Same content (same SHA-256 digest) → a duplicate, AA again. Different content under the same
control id → a sender bug, refused with AE 205. Hiding that would mean silently dropping a real
message.

## At delivery: conditional requests

Every FHIR write is keyed by a business identifier (chapter 6, ADR 0003):

```
PUT Patient?identifier=…/mrn|CH0001234       update-or-create the patient with this MRN
PUT Observation?identifier=…/observation|LAB778-1
```

The hard case is a timeout: did the server apply the Bundle or not? The bridge can't know. With
conditional requests it doesn't need to: resending is safe either way.

## 🔴 Idempotent doesn't mean order-free

Applying message 1 twice is safe. Applying message 1 *after* message 2 isn't: an old phone number
would overwrite the new one. That's why chapter 14 keeps each patient's messages in order.

## Proof

- `test_redelivery_is_idempotent`: applying every message twice gives the same state as once.
- The crash test's FHIR server applies some Bundles and then hangs up without answering. The
  bridge retries those, and the final state must still equal the reference exactly.

**Questions.** What is idempotency? Why is a timeout the hard case? Why is a reused control id with
different content an error, not a duplicate?

---

# Chapter 13 — Retries, backoff and the dead-letter queue 🔴

## Classifying a failure

`FhirClient.send_transaction()` returns one of three outcomes:

| Result | Examples | Fate |
|---|---|---|
| ok | 200, 201 | delivered |
| transient | timeout, connection refused/reset, 408, 429, 500, 502, 503, 504 | retry later |
| permanent | 400, 404, 412, 422, other 4xx | dead-letter queue |

Transient means "the same request may work later". Permanent means "sending it again won't help;
a person must look".

## Exponential backoff with jitter 🔴

Retrying immediately hammers a server that is already struggling. So each retry waits longer:
about 0.5 s, 1 s, 2 s, 4 s... capped at 60 s. **Jitter** (randomness) spreads the retries: if 500
messages failed together during an outage, without jitter they'd all retry at the same instant
and knock the server over again.

```python
def delay(self, attempts_so_far, rng, retry_after=None):
    if retry_after is not None:
        return min(retry_after, self.max_delay)      # the server said how long to wait
    ceiling = min(self.max_delay, self.base_delay * 2**attempts_so_far)
    return rng.uniform(ceiling / 2, ceiling)         # "equal jitter"
```

`Retry-After` (a header a server sends with 429 or 503) is respected when present.

## The dead-letter queue 🔴

A message that fails permanently, or transiently too many times (10 by default), moves to state
`dead`. It stays there, with its last error, until a person decides:

```bash
python3 -m hl7bridge dlq list --db data/bridge.db
python3 -m hl7bridge dlq requeue --db data/bridge.db          # all, or give seq numbers
```

`test_dead_letters_wait_for_a_person_then_go_through` points the bridge at a wrong URL (every
request 404s, all three messages go dead), "fixes" the URL, requeues, and checks the data then
arrives correctly.

**Questions.** Why is 503 retried but 400 not? What is jitter for? What happens to a message after
10 failed attempts?

---

# Chapter 14 — Order per patient, and why threads 🔴

## The rule

A message may be delivered only if it is the **oldest pending message of its patient**. One SQL
query finds exactly those:

```sql
SELECT ... FROM messages m
WHERE m.state = 'pending'
  AND m.shard % :workers = :worker
  AND m.next_attempt <= :now
  AND m.seq = (SELECT MIN(seq) FROM messages p
               WHERE p.state = 'pending' AND p.patient_key = m.patient_key)
ORDER BY m.seq
```

If a patient's oldest message is waiting for a retry, the patient's later messages wait. Other
patients carry on. A partial index (`WHERE state = 'pending'`) keeps the inner query fast.

## Splitting patients between workers

`shard = crc32(MRN)`, and worker i of N takes the patients where `shard % N == i`. A patient
always belongs to exactly one worker, so two workers never deliver the same patient's messages at
the same time.

🔴 **Why CRC32 and not Python's `hash()`?** `hash()` of a string is randomised every time Python
starts (a defence against attacks that craft many keys with the same hash). After a restart the
same patient could land on a different worker. Harmless here, since nothing is stored per worker,
but CRC32 makes the assignment stable and explainable.

## Why threads here (and processes in fraudstream) 🔴

The **GIL** (global interpreter lock) lets only one thread run Python code at a time. But a
thread *waiting for the network* releases it. A delivery worker spends nearly all its time
waiting for the FHIR server's reply, so several threads really do overlap.

My other project, fraudstream, runs fraud rules: pure CPU work, so threads are useless there and
it uses processes. Same language, opposite choice, because the work is different. **CPU-bound →
processes; I/O-bound → threads (or asyncio).**

Measured (BENCHMARKS.md), with a FHIR server taking 5 ms per request: 1 thread 150 messages/s,
2 threads 294 (exactly double), 4 threads 506, 8 threads 682, and 16 threads *slower* (592),
because the remaining CPU work and SQLite's write lock become the bottleneck.

## Dead letters don't block 🟡

A dead message no longer counts as pending, so the patient's later messages proceed. The
alternative (block until a human acts) would hold up all of that patient's data. The cost: if the
dead message is requeued later, it arrives after messages that were sent after it. Documented in
ADR 0005.

**Questions.** What would go wrong if two workers delivered one patient's messages at the same
time? Why do threads help here when they didn't in fraudstream? What does a dead letter do to the
patient's queue?

---

# Chapter 15 — asyncio for intake 🟡

## Simple version

**asyncio** runs many connections on one thread. Each connection handler is a coroutine (an
`async def` function) that pauses at every `await` (waiting for data, waiting for a commit) and
lets others run. One thread can serve hundreds of idle-most-of-the-time hospital connections.

## The rule: never block the event loop

While one coroutine runs ordinary code, nothing else runs. A blocking call (an fsync, a `sleep`)
stalls *every* connection. So:

- the SQLite work goes to a dedicated thread via `loop.run_in_executor(self._db_thread, ...)`;
- parsing, converting and validating do run on the loop: 0.3–1.5 ms per message, acceptable
  (ADR 0004 discusses this). It's what limits intake to ~350–550 messages/s when the disk is fast.

## Pipelined senders 🟢

Most senders wait for each ACK. If one sends several messages without waiting, the handler
submits all of them before awaiting any, so they share a group commit, and the ACKs go back in
order.

---

# Chapter 16 — Testing: the reference answer and the crash test 🔴

## The reference answer

`verify.expected_state()` converts every message and applies it, in order, to a fresh in-memory
FHIR store. No network, no threads, no crashes: a result that is obviously right.

A real run, with any interleaving between patients, any number of duplicate deliveries, and any
crashes, must end in the same **canonical state**: every resource keyed by its business
identifier, with server ids and version numbers removed and references written as identifiers.
`FhirStore.canonical_state()` also fails if two resources share an identifier: that's the
duplicate check.

## The crash test

`python3 -m hl7bridge crash-test` (run in CI on every push):

1. Generates a day of OPD traffic: 2,000 patients, 13,677 messages.
2. Starts a FHIR server that fails 5% of requests with 503 and, for 2%, applies the Bundle and
   then drops the connection without answering.
3. Starts the bridge, and senders on 8 connections that resend until they get an ACK.
4. 10 times, at random moments: `kill -9` the bridge's whole process group, restart it with a
   different number of delivery workers (4, 2, 3...).
5. When everything has been sent and delivered, checks:
   - every generated message is in the store exactly once (none lost, none stored twice);
   - every message was delivered, none dead-lettered;
   - the FHIR server's canonical state equals the reference exactly.

Results are in `results/crash-test.json`.

## Why `kill -9` 🔴

SIGKILL can't be caught: no cleanup code runs, no `finally`, no flush. It's the closest a test
can get to pulling the plug on the process. (Not on the machine: the OS still flushes its page
cache, so this test can't prove power-cut safety. Chapter 10 discusses why that depends on the
disk.)

## The test files

| File | What |
|---|---|
| `test_hl7.py` | parsing, delimiters, escaping, MLLP at every split point, timestamps |
| `test_convert.py` | each message type, rejections with location and code, schema catches mistakes, every generated message converts to valid FHIR, ACK structure |
| `test_storage_and_server.py` | duplicates and conflicts, per-patient ordering, worker split, dead letters, FHIR transaction rules, idempotency, failure classification, backoff |
| `test_bridge.py` | the whole bridge with faults, ACK codes end to end, dead letters and requeue, a small crash test |

**Questions.** Why compare canonical states instead of raw server data? What does the crash test
prove, and what can't it prove?

---

# Chapter 17 — Bugs I hit, and what they taught 🔴

These are the best interview stories. Each was found by measuring or testing, not by guessing.

## 1. Every delivery took 40 ms: Nagle's algorithm and delayed ACKs

**Symptom.** One delivery worker managed 23 messages per second against a local server that
should answer in well under a millisecond. 1 / 23 ≈ 43 ms per request.

**Cause.** Two TCP features interacting:

- **Nagle's algorithm** (sender side): don't send a small packet while an earlier one hasn't
  been acknowledged; wait and combine.
- **Delayed ACK** (receiver side): don't acknowledge immediately; wait up to ~40 ms in case a
  reply can carry the ACK.

Python's `http.server` writes the response headers and the body as two separate small writes.
The body waited for the ACK of the headers (Nagle), and the client delayed that ACK (delayed
ACK). Every response: ~40 ms of nothing.

**Fix.** `disable_nagle_algorithm = True` on the handler (sets TCP_NODELAY). One worker went
from **23 to about 1,360 messages per second**. The bridge's own MLLP client already set
TCP_NODELAY, and asyncio sets it on server sockets by default.

**Lesson.** When a number is suspiciously round (40 ms), suspect a timer, not slow code.

## 2. A 404 broke the next request on the connection

**Symptom.** In the dead-letter test, the first message got the expected 404, but the second got
a 400 with an HTML error page.

**Cause.** On a 404, the test server answered without reading the request body. With HTTP
keep-alive, the next request is read from the same connection, so the server read the leftover
body as if it were the start of a new request. Garbage → 400.

**Fix.** Read the body first, before anything can fail. **Lesson:** on a persistent connection,
every request must be consumed completely, whatever the outcome.

## 3. Validation was slow because of `$ref`, not because of checking

Profiling showed most of the time in resolving schema references. Inlining the primitive types cut
validation time by about 40% (chapter 9). Also found: a property recomputing the set of resource
types on every call. **Lesson:** profile before optimising; the cost is rarely where you guess.

## 4. Delivery workers spun when a patient was blocked

`next_due_time()` first returned the earliest `next_attempt` of *any* pending message, including
messages queued behind another message of the same patient. Their `next_attempt` was 0 (in the
past), so the worker computed "wake up immediately", found nothing deliverable, and looped. Fixed
by asking the same question as `due()`: only patients' oldest messages count.

## 5. fsync that doesn't reach the disk

Not a bug in the code: a property of the environment, found by measuring (chapter 10).

## 6. `with sqlite3.connect(...)` doesn't close the connection

**Symptom.** The first full benchmark run had to be stopped because the machine was running out
of memory, and it failed with `unable to open database file` in the delivery cases.

**Cause.** The benchmark checked progress every 20 ms with:

```python
with sqlite3.connect(db) as conn:
    return conn.execute("SELECT COUNT(*) ...").fetchone()[0]
```

For a SQLite connection, the `with` block only *commits or rolls back* at the end. It doesn't
close the connection (unlike `with open(...)` for files). The connection is closed only when
Python frees the object, and here that happened late, in batches, when the garbage collector ran.

**Measured** (Python 3.14, 20,000 calls, which is about what the delivery cases make):

| | Open files, before → after | Peak memory, before → after |
|---|---|---|
| `with sqlite3.connect(...)` | 5 → 70 | 14 MB → 215 MB |
| `query()`, which calls `close()` | 5 → 5 | no growth |

So about 200 MB of memory went to connections waiting to be freed, on a machine with 3.7 GB. That
fits the memory pressure. Whether it alone caused the `unable to open database file` error I
didn't establish: after the fix, the full run completed without it.

**Fix.** A small `query()` helper in `bench.py` that closes the connection in `finally`. The
bridge itself was never affected: each component opens one `MessageStore` and closes it.

**Lesson.** Know exactly what a context manager does for each type; don't assume "with" means
"closed". And measure a suspected leak: the open-file count stayed low, so "out of file handles",
my first guess, was wrong; it was memory.

## 7. Reading a message file split every message into segments

**Symptom.** Running the README's quick start for the first time, `send` crashed at once with
`missing PID segment`.

**Cause.** The message file holds one message per line, and inside a message the segments are
separated by `\r`, as HL7 requires. `read()` opened the file with `newline=""` and iterated over
its lines. With `newline=""` Python still *splits* lines at `\r` as well as `\n` (it only stops
translating them), so every segment came back as a separate "message". The second one, `EVN`, has
no PID.

**Why the tests didn't catch it.** The tests, the crash test and the benchmarks all take messages
straight from `generate()`. Nothing read a file back.

**Fix.** Split the file's text on `\n` only. A new test writes a file, reads it back and compares,
and does it again after converting the line endings to Windows-style `\r\n`.

**Lesson.** Run your README exactly as a new user would. The one path no test covered was the
first one a user takes.

## 8. A test that passed on my laptop and failed in CI

**Symptom.** The first CI run failed on Python 3.12 and 3.13: the ACK test expected 4 refused
messages in the `rejected` table and found 2.

**Cause.** A refused message is recorded *after* its AE/AR is sent, on the database thread
("fire and forget"), so the ACK isn't slowed down. The test counted the table as soon as it had
the last ACK, before that thread had caught up. On my laptop the thread happened to be quicker
than the test; on the CI machines it wasn't. A race in the test, not in the bridge.

**How I confirmed it.** I made recording deliberately slow (a 0.3 s sleep) and ran the old test:
it then found 0 of 4, every time.

**Fix.** Count after stopping the bridge. Stopping runs the last database job (closing the store)
on the same single thread, after every queued record, so by then all of them are on disk. The
test now passes even with the slow recording. And a record that fails to save is now logged; a
fire-and-forget future used to swallow its exception silently.

**Lesson.** When work is deliberately asynchronous, a test must wait for a *guarantee* (here, a
clean stop), not for "it's usually done by now". A test that passes only on fast machines isn't
finished.

---

# Chapter 18 — What the benchmarks say 🟡

Full tables in `docs/BENCHMARKS.md`. What to take from them:

1. **Validation is most of the CPU cost** (85–90% per message). Parsing HL7 is almost free. If
   intake ever needed to be faster, validation is where to look (or move it to more processes).
2. **The disk decides how much a durable queue can take.** On the Windows drive (real fsync), one
   commit per message stays flat at 47–66 messages/s whatever the number of senders. Group commit
   grows with them: 114 at 8 senders, 181 at 64 (3.2×). Inside WSL2, where fsync is nearly free,
   intake is CPU-bound at ~350–550 and group commit makes no reliable difference.
3. **Threads scale I/O-bound work.** With a 5 ms server: 150 → 294 → 506 → 682 messages/s for 1,
   2, 4, 8 threads, then down at 16, where contention for the GIL and SQLite's write lock outweighs
   the gain.
4. **Latency is low; the tail is the database lock.** At a steady 100 msg/s: median 12.9 ms, p99
   134 ms. Instrumented: marking a message delivered takes 0.3 ms usually, 37 ms at p99.
5. **Measure twice.** One run of the latency case gave 91 ms; it was the last case of a long run on
   a machine short of memory. Three clean runs all gave 13 ms. A surprising number is a reason to
   re-measure, not to publish it.

---

# Chapter 19 — Limits, and what I'd do next 🟡

Honest limits:

- **One machine.** The store is one SQLite file. Losing the machine loses the undelivered
  backlog. High availability needs replication or a broker.
- **Validation isn't complete** (chapter 9). The Java validator would be the full check.
- **Original-mode ACKs only.** Enhanced mode (MSH-15/16) isn't implemented.
- **No TLS on MLLP.** Hospital networks often rely on a VPN; production would add TLS.
- **Seven message types.** Real feeds have dozens: transfers (A02), merges (A40, the hardest:
  two MRNs turn out to be one person), scheduling (SIU), documents (MDM), billing (DFT).
- **No PHI protection at rest.** The store holds patient data in plain text. Production needs
  disk encryption, access control and retention rules.
- **The FHIR server in this repo is a test stand-in**, not a product.

Next steps, in order:

1. Patient merge (ADT^A40): the classic hard problem of patient identity.
2. Run the crash test against HAPI FHIR, a real server.
3. Billing (DFT^P03 → ChargeItem), to complete the OPD flow.
4. Metrics: queue depth, delivery latency, dead-letter count, exposed for monitoring.

---

# Glossary

| Term | Meaning |
|---|---|
| ACK | acknowledgement message: AA accepted, AE error, AR reject |
| ADT | admit/discharge/transfer messages: patient and visit events |
| at-least-once | never lost, may be repeated |
| backoff | waiting longer after each failure before retrying |
| Bundle | a FHIR container of resources; a transaction Bundle is all-or-nothing |
| canonical state | the FHIR data with server ids removed, so two servers can be compared |
| conditional update | `PUT Type?identifier=…`: create or update by business identifier |
| conditional create | `POST` + `ifNoneExist`: create only if absent |
| control id | MSH-10, the sender's unique id for a message |
| dead-letter queue | messages that can't be delivered, waiting for a person |
| delayed ACK | TCP waits up to ~40 ms before acknowledging |
| encounter | a visit |
| event loop | asyncio's scheduler: one thread running many coroutines |
| filler / placer | the system performing an order / the system that placed it |
| fsync | force written data onto the disk |
| GIL | global interpreter lock: one thread runs Python code at a time |
| group commit | one transaction (and fsync) for many waiting messages |
| HL7 v2 | pipe-delimited messaging standard used in hospitals since the late 1980s |
| idempotent | doing it twice has the same effect as once |
| jitter | randomness added to retry delays |
| LOINC | code system for lab tests |
| MLLP | framing for HL7 over TCP: 0x0B … 0x1C 0x0D |
| MRN | medical record number, the hospital's patient id |
| Nagle's algorithm | TCP holds back small packets until earlier ones are acknowledged |
| OPD | outpatient department |
| resource | one FHIR object: Patient, Observation... |
| segment | one line of an HL7 message: MSH, PID, OBX... |
| store and forward | store durably, acknowledge, deliver later |
| UCUM | code system for units |
| WAL | write-ahead log: SQLite appends commits to a log file |

---

# What to study, in order

| Order | Topic | Chapter | Tag | Done when I can... |
|---|---|---|---|---|
| 1 | The journey of one message | 3 | 🔴 | narrate steps 1–10 from memory |
| 2 | Store and forward, crash windows | 10 | 🔴 | fill in the crash-window table on paper |
| 3 | Idempotency, conditional requests | 12, 6 | 🔴 | explain why a timeout is safe to retry |
| 4 | Order per patient, threads vs processes | 14 | 🔴 | write the "oldest pending" query and explain the GIL point |
| 5 | Retries, backoff, DLQ | 13 | 🔴 | classify 200 / 503 / 400 / timeout |
| 6 | Group commit | 11 | 🔴 | explain why it helps only with many connections |
| 7 | HL7 format and MLLP framing | 4, 5 | 🔴 | parse a PID line by hand, explain the MSH numbering trap |
| 8 | ACK codes | 8 | 🔴 | say when AA / AE / AR is sent |
| 9 | Bugs | 17 | 🔴 | tell the Nagle story in two minutes |
| 10 | Testing and the crash test | 16 | 🔴 | say what it proves and what it can't |
| 11 | FHIR basics | 6 | 🔴 | explain id vs identifier |
| 12 | Mapping details, validation, asyncio | 7, 9, 15 | 🟡 | discuss, not recite |
