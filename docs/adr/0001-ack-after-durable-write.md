# ADR 0001 — Acknowledge a message only after it is durably stored

**Status:** accepted

## Context

A hospital system (registration desk, lab, pharmacy) sends an HL7 message over MLLP and waits
for an acknowledgement (ACK). Once it receives AA ("application accept"), it considers the
message delivered and moves on; many systems never look at it again.

The bridge sits between those systems and a FHIR server that can be slow, down for maintenance,
or rejecting requests. Three designs are possible:

1. **ACK on receipt**, then convert and forward. The sender is never slowed down, but a crash
   between the ACK and the forward loses the message, and nobody knows. In healthcare that can
   mean a lab result that silently never reaches the patient's record.
2. **Forward first, ACK after the FHIR server answers** ("synchronous pass-through"). Nothing is
   lost, but every sender stalls whenever the FHIR server is slow or down. HL7 senders usually
   send one message at a time per connection, so one slow downstream blocks the whole feed.
3. **Store and forward:** write the message to durable storage, ACK, then deliver
   asynchronously with retries.

## Decision

Store and forward (option 3), with a strict order of events:

1. parse, convert and validate (bad content is answered AE/AR immediately, see ADR 0004);
2. commit the message to SQLite and wait for fsync (ADR 0002);
3. only then send AA.

`intake.py` enforces this: the ACK is built in `_reply`, which runs only when the writer's
commit future has completed.

## Consequences

**No acknowledged message is lost.** A crash before the commit means no ACK, so the sender
resends. A crash after the commit means the message is on disk and will be delivered after the
restart. The crash test kills the bridge with SIGKILL at random moments and checks that every
message the senders sent is in the store exactly once.

**Senders are decoupled from the FHIR server.** If the FHIR server is down, intake keeps
accepting at full speed and the backlog drains later.

**Duplicates become our problem.** If the bridge commits a message and dies before the ACK
leaves, the sender resends a message that is already stored. The store recognises it by
(sending application and facility, MSH-10 control id) and answers AA again without storing it
twice. The same control id with *different* content is refused with AE (error 205), because
that is a sender bug that must not be hidden.

**The ACK means "stored", not "in the patient record".** A sender that needs to know the data
reached the FHIR server can't learn it from the ACK. That is the usual contract of a
store-and-forward design; the bridge's `status` and `dlq` commands are where that question is
answered.

## Alternatives

**Enhanced acknowledgement mode** (MSH-15/16): a commit ACK on receipt, then an application ACK
later. More precise, but few systems implement it, and it still needs durable storage between
the two ACKs. Original mode is what hospital systems overwhelmingly use.

**A message broker** (Kafka, RabbitMQ) instead of SQLite: durable and scalable, but another
server to run and operate, for volumes (tens to hundreds of messages per second at a busy
hospital) that one SQLite file handles comfortably. See ADR 0002.
