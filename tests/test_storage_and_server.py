import json
import random
import tempfile
import unittest
from pathlib import Path

from hl7bridge.convert import convert
from hl7bridge.delivery import RetryPolicy
from hl7bridge.fhirclient import FhirClient
from hl7bridge.fhirserver import Faults, FhirError, FhirStore, start_in_thread
from hl7bridge.hl7 import Message
from hl7bridge.store import Incoming, MessageStore, Outcome, shard_of

import samples


def incoming(control_id: str, patient: str = "P1", raw: str | None = None) -> Incoming:
    return Incoming("HIMS|CITYHOSP", control_id, "ADT^A04", patient, raw or f"raw {control_id}", "{}")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = MessageStore(Path(self.dir.name) / "bridge.db")

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def test_duplicates_and_conflicts(self):
        outcomes = self.store.insert_batch([incoming("1"), incoming("2"), incoming("1")])
        self.assertEqual(outcomes, [Outcome.STORED, Outcome.STORED, Outcome.DUPLICATE])
        self.assertEqual(self.store.insert_batch([incoming("2", raw="different")]), [Outcome.CONFLICT])
        self.assertEqual(self.store.counts()["pending"], 2)

    def test_only_the_oldest_message_of_each_patient_is_due(self):
        self.store.insert_batch([incoming("1", "A"), incoming("2", "A"), incoming("3", "B")])
        due = self.store.due(0, 1, now=1e12)
        self.assertEqual([d.control_id for d in due], ["1", "3"])
        # A retry later holds back the patient's next message, but not other patients.
        self.store.schedule_retry(due[0].seq, next_attempt=1e12 + 60, error="503")
        self.assertEqual([d.control_id for d in self.store.due(0, 1, now=1e12)], ["3"])
        self.store.mark_delivered(due[1].seq)
        self.store.mark_dead(due[0].seq, "HTTP 400")  # a dead letter no longer blocks the patient
        self.assertEqual([d.control_id for d in self.store.due(0, 1, now=1e12)], ["2"])

    def test_workers_split_patients_between_them(self):
        self.store.insert_batch([incoming(str(i), f"patient-{i}") for i in range(40)])
        seen = []
        for worker in range(3):
            for d in self.store.due(worker, 3, now=1e12, limit=100):
                self.assertEqual(shard_of(d.patient_key) % 3, worker)
                seen.append(d.control_id)
        self.assertEqual(sorted(seen, key=int), [str(i) for i in range(40)])

    def test_dead_letters_can_be_requeued(self):
        self.store.insert_batch([incoming("1"), incoming("2", "Q")])
        for d in self.store.due(0, 1, now=1e12):
            self.store.mark_dead(d.seq, "HTTP 422")
        self.assertEqual(len(self.store.dead_letters()), 2)
        self.assertEqual(self.store.requeue([self.store.dead_letters()[0][0]]), 1)
        self.assertEqual(self.store.counts()["pending"], 1)
        self.assertEqual(self.store.requeue(), 1)
        self.assertEqual(self.store.counts()["dead"], 0)


class FhirStoreTest(unittest.TestCase):
    def apply(self, store: FhirStore, text: str) -> dict:
        return store.transaction(convert(Message.parse(text)).bundle)

    def test_conditional_update_creates_then_updates(self):
        store = FhirStore()
        first = self.apply(store, samples.adt("A04", "1"))
        second = self.apply(store, samples.adt("A03", "2"))
        self.assertEqual([e["response"]["status"] for e in first["entry"]], ["201 Created"] * 2)
        self.assertEqual([e["response"]["status"] for e in second["entry"]], ["200 OK"] * 2)
        self.assertEqual(store.counts(), {"Encounter": 1, "Patient": 1})
        encounter = next(s.resource for (t, _), s in store.resources.items() if t == "Encounter")
        self.assertEqual((encounter["status"], encounter["meta"]["versionId"]), ("finished", "2"))
        self.assertTrue(encounter["subject"]["reference"].startswith("Patient/"))

    def test_lab_data_never_overwrites_registration_demographics(self):
        store = FhirStore()
        self.apply(store, samples.adt())
        self.apply(store, samples.oru().replace("Kumar^Ravi", "Kumaar^R"))
        patient = next(s.resource for (t, _), s in store.resources.items() if t == "Patient")
        self.assertEqual(patient["name"][0]["family"], "Kumar")

    def test_redelivery_is_idempotent(self):
        once, twice = FhirStore(), FhirStore()
        for text in (samples.adt(), samples.orm(), samples.oru(), samples.rde()):
            self.apply(once, text)
            self.apply(twice, text)
            self.apply(twice, text)
        self.assertEqual(once.canonical_state(), twice.canonical_state())
        self.assertEqual(once.counts(), twice.counts())

    def test_state_does_not_depend_on_the_order_patients_arrive_in(self):
        texts = [samples.adt(), samples.oru()]
        other = [t.replace("CH0001234", "CH0009999").replace("V000777", "V000888")
                 .replace("ORD000101", "ORD9").replace("LAB778", "LAB9").replace("MSG0001", "X1") for t in texts]
        a, b = FhirStore(), FhirStore()
        for t in texts + other:
            self.apply(a, t)
        for t in [other[0], texts[0], other[1], texts[1]]:
            self.apply(b, t)
        self.assertEqual(a.canonical_state(), b.canonical_state())

    def test_a_failing_transaction_changes_nothing(self):
        store = FhirStore()
        bundle = convert(Message.parse(samples.oru())).bundle
        bundle["entry"][-1]["resource"]["subject"] = {"reference": "urn:uuid:not-in-this-bundle"}
        with self.assertRaises(FhirError) as ctx:
            store.transaction(bundle)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(store.counts(), {})


class FhirClientTest(unittest.TestCase):
    def setUp(self):
        self.server = start_in_thread(faults=Faults())
        self.bundle = json.dumps(convert(Message.parse(samples.adt())).bundle)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_success(self):
        client = FhirClient(self.server.url)
        self.assertTrue(client.send_transaction(self.bundle).ok)
        self.assertTrue(client.send_transaction(self.bundle).ok)  # same keep-alive connection
        client.close()

    def send(self, body: str):
        client = FhirClient(self.server.url, timeout=2)
        try:
            return client.send_transaction(body)
        finally:
            client.close()

    def test_unavailable_is_transient(self):
        self.server.faults.error_rate = 1.0
        result = self.send(self.bundle)
        self.assertEqual((result.ok, result.permanent, result.status), (False, False, 503))

    def test_lost_response_is_transient_and_the_retry_is_harmless(self):
        self.server.faults.lost_response_rate = 1.0
        self.assertEqual((self.send(self.bundle).ok, self.send(self.bundle).permanent), (False, False))
        self.server.faults.lost_response_rate = 0.0
        self.assertTrue(self.send(self.bundle).ok)
        self.assertEqual(self.server.store.counts(), {"Encounter": 1, "Patient": 1})
        self.assertEqual(self.server.store.transactions, 3)

    def test_bad_request_is_permanent(self):
        result = self.send('{"resourceType": "Bundle", "type": "batch"}')
        self.assertEqual((result.ok, result.permanent, result.status), (False, True, 400))
        self.assertIn("transaction", result.error)

    def test_nobody_listening_is_transient(self):
        url = self.server.url
        self.server.shutdown()
        self.server.server_close()
        self.server = start_in_thread()
        client = FhirClient(url, timeout=2)
        result = client.send_transaction(self.bundle)
        client.close()
        self.assertEqual((result.ok, result.permanent), (False, False))


class RetryPolicyTest(unittest.TestCase):
    def test_backoff_grows_and_is_capped(self):
        policy = RetryPolicy(base_delay=0.5, max_delay=60)
        rng = random.Random(1)
        for attempt, ceiling in [(0, 0.5), (1, 1.0), (3, 4.0), (10, 60.0)]:
            for _ in range(50):
                self.assertTrue(ceiling / 2 <= policy.delay(attempt, rng) <= ceiling)
        self.assertEqual(policy.delay(0, rng, retry_after=7), 7)
        self.assertEqual(policy.delay(0, rng, retry_after=600), 60)


if __name__ == "__main__":
    unittest.main()
