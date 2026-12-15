"""The whole bridge, in-process: MLLP in, FHIR out, with faults."""

import asyncio
import json
import tempfile
import threading
import time
import unittest
import urllib.request
import zlib
from pathlib import Path

from hl7bridge.ack import ack_code
from hl7bridge.bridge import Bridge, BridgeConfig
from hl7bridge.crashtest import CrashTestConfig, run_crash_test
from hl7bridge.delivery import RetryPolicy
from hl7bridge.fhirserver import Faults, start_in_thread
from hl7bridge.generator import GeneratorConfig, generate
from hl7bridge.hl7 import Message
from hl7bridge.sender import MllpClient, send_parallel
from hl7bridge.store import MessageStore
from hl7bridge.verify import compare, expected_state

import samples


class RunningBridge:
    """A bridge on its own event-loop thread, for tests."""

    def __init__(self, db: Path, fhir_url: str | None, workers: int = 3) -> None:
        self.bridge = Bridge(BridgeConfig(db_path=db, fhir_url=fhir_url, port=0, workers=workers,
                                          retry=RetryPolicy(max_attempts=20, base_delay=0.01, max_delay=0.2),
                                          poll_interval=0.05, seed=5))
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self.bridge.start())
            ready.set()
            self.loop.run_forever()

        threading.Thread(target=run, daemon=True).start()
        ready.wait(30)
        self.port = self.bridge.port

    def stop(self) -> None:
        asyncio.run_coroutine_threadsafe(self.bridge.stop(), self.loop).result(30)
        self.loop.call_soon_threadsafe(self.loop.stop)
        while self.loop.is_running():
            time.sleep(0.01)
        self.loop.close()


def wait_until_delivered(db: Path, timeout: float = 60) -> dict:
    store = MessageStore(db, durable=False)
    try:
        deadline = time.time() + timeout
        while store.counts()["pending"] and time.time() < deadline:
            time.sleep(0.05)
        return store.counts()
    finally:
        store.close()


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Path(self.dir.name) / "bridge.db"
        self.fhir = start_in_thread(faults=Faults(error_rate=0.1, lost_response_rate=0.05, seed=2))

    def tearDown(self):
        self.fhir.shutdown()
        self.fhir.server_close()
        self.dir.cleanup()

    def server_state(self) -> dict:
        with urllib.request.urlopen(self.fhir.url + "/_admin/state") as r:
            return json.load(r)

    def test_end_to_end_with_faults(self):
        events = generate(GeneratorConfig(patients=80, seed=4))
        streams = [[] for _ in range(4)]
        for e in events:
            streams[zlib.crc32(e.mrn.encode()) % 4].append(e.text)
        bridge = RunningBridge(self.db, self.fhir.url)
        try:
            stats = send_parallel("127.0.0.1", bridge.port, streams)
            counts = wait_until_delivered(self.db)
        finally:
            bridge.stop()
        self.assertEqual(stats.acks, {"AA": len(events)})
        self.assertEqual(counts["delivered"], len(events))
        self.assertGreater(bridge.bridge.delivery_stats.retried, 0)  # the faults really happened
        comparison = compare(expected_state([e.text for e in events]), self.server_state())
        self.assertTrue(comparison.ok, comparison.as_dict())

    def test_acks_for_duplicates_conflicts_and_bad_messages(self):
        bridge = RunningBridge(self.db, self.fhir.url)
        client = MllpClient("127.0.0.1", bridge.port)
        try:
            self.assertEqual(ack_code(client.send(samples.adt())), ("AA", "MSG0001"))
            again = Message.parse(client.send(samples.adt()))  # a resend after a lost ACK
            self.assertEqual((again.require("MSA").get(1), again.require("MSA").get(3)),
                             ("AA", "duplicate: already received"))
            conflict = client.send(samples.adt("A08"))  # same control id, different content
            self.assertEqual(ack_code(conflict)[0], "AE")
            bad_date = client.send(samples.adt(control_id="M9", pid=samples.PID.replace("19850312", "12/03/1985")))
            err = Message.parse(bad_date).require("ERR")
            self.assertEqual((ack_code(bad_date)[0], err.get(3, 1), err.components(2)), ("AE", "102", ["PID", "1", "7"]))
            unsupported = client.send(samples.message(samples.msh("SIU^S12", "M10"), samples.PID))
            self.assertEqual(ack_code(unsupported)[0], "AR")
            self.assertEqual(ack_code(client.send("this is not HL7"))[0], "AR")
            wait_until_delivered(self.db)
        finally:
            client.close()
            bridge.stop()
        # The ACK doesn't wait for a refused message to be recorded: that happens afterwards, on the
        # database thread. Stopping the bridge finishes that thread's work, so count after it.
        counts = wait_until_delivered(self.db)
        self.assertEqual((counts["delivered"], counts["rejected"]), (1, 4))

    def test_dead_letters_wait_for_a_person_then_go_through(self):
        wrong_url = self.fhir.url.replace("/fhir", "/wrong")  # every request gets a 404
        bridge = RunningBridge(self.db, wrong_url)
        client = MllpClient("127.0.0.1", bridge.port)
        try:
            for text in (samples.adt(), samples.orm(), samples.oru()):
                self.assertEqual(ack_code(client.send(text))[0], "AA")  # accepted: the problem is downstream
            counts = wait_until_delivered(self.db)
        finally:
            client.close()
            bridge.stop()
        self.assertEqual(counts["dead"], 3)
        store = MessageStore(self.db, durable=False)
        self.assertEqual([row[5][:8] for row in store.dead_letters()], ["HTTP 404"] * 3)
        self.assertEqual(store.requeue(), 3)  # someone fixed the URL
        store.close()
        bridge = RunningBridge(self.db, self.fhir.url)
        try:
            counts = wait_until_delivered(self.db)
        finally:
            bridge.stop()
        self.assertEqual(counts["delivered"], 3)
        expected = expected_state([samples.adt(), samples.orm(), samples.oru()])
        self.assertTrue(compare(expected, self.server_state()).ok)


class CrashTest(unittest.TestCase):
    def test_kill_9_loses_and_duplicates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = run_crash_test(CrashTestConfig(workdir=Path(tmp) / "crash", patients=150, kills=4, seed=5,
                                                    kill_window_s=(0.2, 0.6)))
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertEqual(report["kills"], 4)


if __name__ == "__main__":
    unittest.main()
