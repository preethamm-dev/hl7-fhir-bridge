# ADR 0004 — Convert and validate before acknowledging; reject rather than guess

**Status:** accepted

## Context

Two questions:

1. **When** should conversion to FHIR happen: at intake, before the ACK, or later, during
   delivery?
2. **What** should happen to data that doesn't fit: a birth date written `12/03/1985`, a sex
   code `X`, a lab value `seven`?

## Decision

**Convert and validate at intake, before the ACK.**

* Content problems are answered with AE (application error) immediately, with an ERR segment
  saying what is wrong and where: `ERR|^PID^1^7|102^Data type error^HL70357|E|...`. The
  sending system's team sees the error at the source, while the context is fresh.
* Unsupported message types, events or versions are answered with AR (application reject).
* Only messages that convert to *valid* FHIR are stored, and the store keeps the exact Bundle
  that will be delivered. Refused messages are kept in a `rejected` table for investigation.

**Validate against the official FHIR R4 JSON Schema**, published by HL7 and stored unmodified
in `schema/`. It's an independent check on the converter: a misspelled field, a code outside its
value set or a malformed date fails.

**Reject, never guess.** An invalid date is not dropped or "fixed"; the message is refused.
Silently losing or inventing clinical data is worse than a visible error.

## Consequences

**Every stored message is deliverable as far as the content goes.** The dead-letter queue only
ever holds *delivery* problems (the server refused, or retries ran out), which keeps it small
and meaningful.

**The ACK takes longer.** Validation costs 0.3–1.3 ms per message, 85–90% of the CPU spent on
it (BENCHMARKS.md), and it runs on the event loop. That caps intake at roughly 350–550 messages
per second per process on this laptop, above a hospital's real peak of tens to a few hundred.
Two optimisations, neither of which changes what is checked: each resource is validated against
its own definition rather than the schema's "any of 145 resource types" `oneOf`; and the
definitions of primitive types are copied in place of their `$ref`s, because resolving a
reference cost more than the check it led to (this cut validation time by about 40%).

**One dependency.** `jsonschema` is the only package outside the standard library. Writing a
JSON Schema validator is not the point of this project, and a hand-written one would be a weaker
judge of the converter than the standard implementation.

**JSON Schema is necessary, not sufficient.** It doesn't check FHIRPath invariants, terminology
bindings beyond fixed enums, or most cardinality (for example, it doesn't require
`Observation.status`, which FHIR does). The converter always sets those fields and the tests
check them. The complete check is HL7's Java validator, which is out of scope.

## Alternatives

**Convert during delivery:** a faster ACK, but every content error becomes a dead letter that
someone has to trace back to the sending system, after that system has long forgotten the
message.

**Lenient parsing with defaults** (unknown sex → "unknown", bad date → omitted): more messages
get through, but the record quietly differs from what the clinician entered.
