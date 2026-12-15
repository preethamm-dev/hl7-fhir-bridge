"""The reference answer: what the FHIR server should hold after a set of messages.

The messages are converted and applied one by one, in order, to a fresh
in-memory ``FhirStore``. No network, no threads, no crashes, no retries: a
result that is obviously right. A real run (with faults, kills and duplicate
deliveries) must end in exactly the same canonical state.

Why "in order" is enough although the bridge delivers in parallel: every
resource belongs to one patient, and the bridge keeps each patient's messages
in arrival order. Patients don't share resources, so the interleaving between
patients can't change the end state.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .convert import MappingConfig, convert
from .fhirserver import FhirStore
from .hl7 import Message


def expected_state(messages: list[str], mapping: MappingConfig = MappingConfig()) -> dict[str, dict]:
    store = FhirStore()
    for text in messages:
        store.transaction(convert(Message.parse(text), mapping).bundle)
    return store.canonical_state()


@dataclass
class Comparison:
    expected: int
    actual: int
    missing: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    different: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.missing or self.unexpected or self.different)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "expected_resources": self.expected,
            "actual_resources": self.actual,
            "missing": self.missing[:20],
            "unexpected": self.unexpected[:20],
            "different": self.different[:20],
        }


def compare(expected: dict[str, dict], actual: dict[str, dict]) -> Comparison:
    result = Comparison(len(expected), len(actual))
    result.missing = sorted(expected.keys() - actual.keys())
    result.unexpected = sorted(actual.keys() - expected.keys())
    result.different = sorted(k for k in expected.keys() & actual.keys() if expected[k] != actual[k])
    return result
