# ADR 0003 — Idempotent delivery: conditional requests keyed by business identifiers

**Status:** accepted

## Context

Delivery is at-least-once: a message is retried until the FHIR server confirms it. Some retries
repeat work that already succeeded:

* the server applied the Bundle but the response was lost (timeout, dropped connection);
* the bridge was killed after the server answered but before the "delivered" mark was saved
  (and that mark is deliberately not fsynced, ADR 0002).

If delivery simply created resources (`POST Patient`), every such retry would create a second
Patient, a second lab result: duplicate clinical data, the kind of error that is hard to undo
and dangerous to leave.

## Decision

Every resource is written by its **business identifier**, the number the hospital already uses,
never by a server-assigned id:

| Resource | Identifier | Request |
|---|---|---|
| Patient (ADT) | MRN, PID-3 | `PUT Patient?identifier=<mrn system>\|<mrn>` (conditional update) |
| Patient (lab, pharmacy) | MRN | `POST Patient` + `ifNoneExist` (conditional create) |
| Encounter | visit number, PV1-19 | conditional update |
| ServiceRequest | placer order number, ORC-2 | conditional update |
| DiagnosticReport | filler order number, OBR-3 | conditional update |
| Observation | filler order + OBX-1 | conditional update |
| MedicationRequest | pharmacy order number, ORC-2 | conditional update |

All entries of one message go in one **transaction** Bundle, applied all-or-nothing.

Two refinements:

* **Only ADT owns demographics.** Lab and pharmacy messages also carry PID, often an older or
  abbreviated copy. They use conditional *create*, so they can create a patient the server has
  never seen, but never overwrite the registration desk's data.
* **References to resources owned by another feed are logical.** An order points at its
  Encounter by visit number (`{"identifier": {...}}`), not by creating or updating it.

## Consequences

**Applying a message twice gives the same state as applying it once.** Tested directly
(`test_redelivery_is_idempotent`), and end to end: the crash test's server deliberately applies
some Bundles and then drops the connection, and the final data must equal the reference with no
duplicates. "At-least-once delivery + idempotent writes" is what is usually meant by
"exactly-once".

**Order still matters.** Idempotence makes *repeats* safe, not *reordering*: a stale message
delivered after a newer one would overwrite it. ADR 0005 keeps each patient's messages in order.

**Corrections work naturally.** A preliminary result followed by a final one is the same
identifier, so the final one updates the same Observation (version 2), as a clinician would
expect.

**It depends on the server.** The FHIR server must support transactions with conditional
update and conditional create, and identifier search. HAPI FHIR and the major cloud FHIR
services do. The small server in `fhirserver.py` implements exactly these rules for testing.

## Alternatives

**Client-assigned ids** (`PUT Patient/<hash of MRN>`): idempotent too and simpler for the server,
but it couples every resource id to this bridge's hashing scheme, and it doesn't express "create
only if absent".

**Deduplicating on the bridge side** (remember what was sent): it can't know whether a request
that timed out was applied, which is exactly the hard case.
