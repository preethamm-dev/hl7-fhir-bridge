# ADR 0006 — HL7 timestamps without a time zone are taken as configured local time

**Status:** accepted

## Context

HL7 v2 timestamps may carry an offset (`20261215093000+0530`) but very often don't
(`20261215093000`). FHIR's `dateTime` *requires* a time zone whenever a time of day is
present, and FHIR's `instant` requires one always.

## Decision

A timestamp without an offset is interpreted in the configured zone,
`MappingConfig.default_tz`, `+05:30` (India Standard Time) by default. An explicit offset in the
message always wins. Dates without a time (birth dates) stay dates, at their original precision
(`1985`, `1985-03`, `1985-03-12`).

## Consequences

**Correct for the common case:** a hospital's systems record local time, and a hospital is in one
zone. India has no daylight saving, so a fixed offset is exact all year.

**Wrong if a sender uses another zone without saying so**, for example a cloud lab system
writing UTC. That has to be fixed by configuration per deployment (or by the sender adding
offsets); the bridge can't detect it.

**Precision is kept, not invented.** `202612150930` (to the minute) becomes
`2026-12-15T09:30:00+05:30` because FHIR's schema requires seconds; the added `:00` is a
formatting requirement, not new information.

## Alternatives

**Reject times without zones:** correct in theory, but it would reject most real HL7 traffic.

**Treat them as UTC:** a silent 5½-hour shift on every timestamp from an Indian hospital.
