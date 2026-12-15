import tempfile
import unittest
from pathlib import Path

from hl7bridge import ack
from hl7bridge.convert import (
    DATA_TYPE_ERROR,
    REQUIRED_FIELD_MISSING,
    TABLE_VALUE_NOT_FOUND,
    UNSUPPORTED_EVENT,
    UNSUPPORTED_MESSAGE_TYPE,
    UNSUPPORTED_VERSION,
    MappingError,
    convert,
)
from hl7bridge.fhirschema import FhirSchema
from hl7bridge.generator import GeneratorConfig, generate, read, write
from hl7bridge.hl7 import Message
from hl7bridge.hl7 import make_segment as seg

import samples

SCHEMA = FhirSchema()


def bundle_of(text: str) -> dict:
    bundle = convert(Message.parse(text)).bundle
    errors = SCHEMA.bundle_errors(bundle)
    if errors:
        raise AssertionError(errors)
    return bundle


def resources(bundle: dict, rtype: str) -> list[dict]:
    return [e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == rtype]


class RegistrationTest(unittest.TestCase):
    def test_a04_writes_patient_and_encounter(self):
        bundle = bundle_of(samples.adt("A04"))
        (patient,) = resources(bundle, "Patient")
        (encounter,) = resources(bundle, "Encounter")
        self.assertEqual(patient["identifier"][0]["value"], "CH0001234")
        self.assertEqual(patient["name"][0], {"family": "Kumar", "given": ["Ravi", "S"], "prefix": ["Mr."]})
        self.assertEqual(patient["gender"], "male")
        self.assertEqual(patient["birthDate"], "1985-03-12")
        self.assertEqual(patient["telecom"], [{"system": "phone", "value": "9876543210", "use": "mobile"}])
        self.assertEqual(patient["address"][0]["city"], "Chennai")
        self.assertEqual(encounter["status"], "arrived")
        self.assertEqual(encounter["class"]["code"], "AMB")
        self.assertEqual(encounter["period"], {"start": "2026-12-15T09:30:00+05:30"})
        self.assertEqual(encounter["participant"][0]["individual"]["display"], "Dr. Lakshmi Iyer")
        # The encounter points at the patient entry in the same Bundle.
        self.assertEqual(encounter["subject"]["reference"], bundle["entry"][0]["fullUrl"])

    def test_adt_owns_demographics_so_it_puts_the_patient(self):
        request = bundle_of(samples.adt("A08"))["entry"][0]["request"]
        self.assertEqual(request["method"], "PUT")
        self.assertTrue(request["url"].startswith("Patient?identifier="))

    def test_a08_updates_only_the_patient(self):
        self.assertEqual(convert(Message.parse(samples.adt("A08"))).resources, ("Patient",))

    def test_a03_finishes_the_encounter(self):
        (encounter,) = resources(bundle_of(samples.adt("A03")), "Encounter")
        self.assertEqual(encounter["status"], "finished")
        self.assertEqual(encounter["period"]["end"], "2026-12-15T09:30:00+05:30")  # from EVN-2

    def test_a01_is_an_inpatient_admission(self):
        pv1 = samples.PV1.replace("|O|", "|I|", 1)
        (encounter,) = resources(bundle_of(samples.adt("A01", pv1=pv1)), "Encounter")
        self.assertEqual((encounter["status"], encounter["class"]["code"]), ("in-progress", "IMP"))


class OrdersAndResultsTest(unittest.TestCase):
    def test_lab_order(self):
        bundle = bundle_of(samples.orm())
        first, second = resources(bundle, "ServiceRequest")
        self.assertEqual(first["status"], "active")
        self.assertEqual(first["priority"], "stat")
        self.assertEqual(first["code"]["coding"][0], {"system": "http://loinc.org", "code": "4548-4",
                                                       "display": "Hemoglobin A1c"})
        self.assertEqual(first["authoredOn"], "2026-12-15T09:45:00+05:30")
        self.assertEqual(first["encounter"]["identifier"]["value"], "V000777")
        self.assertEqual(second["identifier"][0]["value"], "ORD000102")

    def test_orders_only_create_the_patient_if_absent(self):
        request = bundle_of(samples.orm())["entry"][0]["request"]
        self.assertEqual(request["method"], "POST")
        self.assertIn("ifNoneExist", request)

    def test_results(self):
        bundle = bundle_of(samples.oru())
        (report,) = resources(bundle, "DiagnosticReport")
        a1c, glucose, comment = resources(bundle, "Observation")
        self.assertEqual(report["status"], "final")
        self.assertEqual(report["issued"], "2026-12-15T12:10:00+05:30")
        self.assertEqual(len(report["result"]), 3)
        self.assertEqual(report["basedOn"][0]["identifier"]["value"], "ORD000101")
        self.assertEqual(a1c["valueQuantity"], {"value": 7.8, "unit": "%", "system": "http://unitsofmeasure.org",
                                                "code": "%"})
        self.assertEqual(a1c["referenceRange"][0]["low"], {"value": 4.0})
        self.assertEqual(a1c["interpretation"][0]["coding"][0]["code"], "H")
        self.assertEqual(glucose["valueQuantity"]["comparator"], ">")
        self.assertEqual(comment["valueString"], "Sample slightly haemolysed")
        self.assertEqual(a1c["identifier"][0]["value"], "LAB778-1")

    def test_preliminary_then_final_update_the_same_resources(self):
        prelim = bundle_of(samples.oru("L1", status="P"))
        final = bundle_of(samples.oru("L2", status="F"))
        self.assertEqual([e["request"]["url"] for e in prelim["entry"]], [e["request"]["url"] for e in final["entry"]])
        self.assertEqual(resources(prelim, "DiagnosticReport")[0]["status"], "preliminary")

    def test_pharmacy_order(self):
        (rx,) = resources(bundle_of(samples.rde()), "MedicationRequest")
        dosage = rx["dosageInstruction"][0]
        self.assertEqual(rx["status"], "active")
        self.assertEqual(rx["medicationCodeableConcept"]["text"], "Metformin 500 mg tablet")
        self.assertEqual(dosage["timing"]["code"]["coding"][0]["code"], "BID")
        self.assertEqual(dosage["route"]["coding"][0]["code"], "PO")
        self.assertEqual(dosage["doseAndRate"][0]["doseQuantity"], {"value": 500.0, "unit": "mg"})
        self.assertEqual(rx["dispenseRequest"], {"quantity": {"value": 60.0, "unit": "tablet"},
                                                 "numberOfRepeatsAllowed": 2})

    def test_discontinued_prescription(self):
        (rx,) = resources(bundle_of(samples.rde(order_control="DC")), "MedicationRequest")
        self.assertEqual(rx["status"], "stopped")

    def test_same_message_same_bundle(self):
        self.assertEqual(bundle_of(samples.oru()), bundle_of(samples.oru()))


class RejectionTest(unittest.TestCase):
    def assert_rejected(self, text: str, code: int, location: str):
        with self.assertRaises(MappingError) as ctx:
            convert(Message.parse(text))
        self.assertEqual((ctx.exception.code, ctx.exception.location), (code, location))

    def test_missing_mrn(self):
        pid = seg("PID", {1: "1", 5: "Kumar^Ravi"})
        self.assert_rejected(samples.adt(pid=pid), REQUIRED_FIELD_MISSING, "PID-3")

    def test_bad_birth_date(self):
        pid = samples.PID.replace("19850312", "1985-03-12")
        self.assert_rejected(samples.adt(pid=pid), DATA_TYPE_ERROR, "PID-7")

    def test_unknown_sex_code(self):
        pid = samples.PID.replace("|M|", "|X|")
        self.assert_rejected(samples.adt(pid=pid), TABLE_VALUE_NOT_FOUND, "PID-8")

    def test_missing_visit_number(self):
        pv1 = samples.PV1.replace("V000777", "")
        self.assert_rejected(samples.adt(pv1=pv1), REQUIRED_FIELD_MISSING, "PV1-19")

    def test_non_numeric_result(self):
        self.assert_rejected(samples.oru(a1c="seven"), DATA_TYPE_ERROR, "OBX-5")

    def test_unsupported_types_versions_and_events(self):
        self.assert_rejected(samples.message(samples.msh("SIU^S12", "1"), samples.PID), UNSUPPORTED_MESSAGE_TYPE, "MSH-9")
        self.assert_rejected(samples.message(samples.msh("ADT^A40", "1"), samples.PID), UNSUPPORTED_EVENT, "MSH-9")
        self.assert_rejected(samples.message(samples.msh("ADT^A04", "1", version="3.0"), samples.PID),
                             UNSUPPORTED_VERSION, "MSH-12")


class SchemaTest(unittest.TestCase):
    def test_the_schema_catches_mistakes(self):
        good = {"resourceType": "Patient", "gender": "male", "birthDate": "1985-03-12"}
        self.assertEqual(SCHEMA.resource_errors(good), [])
        for broken, why in [
            ({**good, "gender": "man"}, "not one of"),
            ({**good, "birthDate": "1985-3-12"}, "does not match"),
            ({**good, "brithDate": "1985-03-12"}, "Additional properties"),
            ({**good, "id": "has space"}, "does not match"),
            ({"resourceType": "Patinet"}, "unknown resourceType"),
        ]:
            with self.subTest(why=why):
                errors = SCHEMA.resource_errors(broken)
                self.assertTrue(any(why in e for e in errors), errors)

    def test_every_generated_message_converts_to_valid_fhir(self):
        for event in generate(GeneratorConfig(patients=150, seed=3)):
            bundle = convert(Message.parse(event.text)).bundle
            self.assertEqual(SCHEMA.bundle_errors(bundle), [], event.text)

    def test_message_files_read_back_whole_messages(self):
        events = generate(GeneratorConfig(patients=20, seed=5))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "messages.hl7"
            write(events, path)
            self.assertEqual(read(path), [e.text for e in events])
            # the same file after an editor on Windows converted it to CRLF line endings
            path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
            self.assertEqual(read(path), [e.text for e in events])


class AckTest(unittest.TestCase):
    def test_accept_echoes_the_control_id_and_swaps_sender_and_receiver(self):
        reply = Message.parse(ack.build_ack(Message.parse(samples.adt()), ack.ACCEPT))
        self.assertEqual(reply.message_type, ("ACK", "A04"))
        self.assertEqual((reply.msh.get(3), reply.msh.get(5)), ("BRIDGE", "HIMS"))
        self.assertEqual(ack.ack_code(reply.encode()), ("AA", "MSG0001"))

    def test_errors_say_what_and_where(self):
        original = Message.parse(samples.adt())
        reply = Message.parse(ack.build_ack(original, ack.ERROR, "bad date", error_code=102, location="PID-7"))
        err = reply.require("ERR")
        self.assertEqual(err.components(2), ["PID", "1", "7"])
        self.assertEqual(err.get(3, 1), "102")
        self.assertEqual(err.get(8), "bad date")

    def test_unparseable_input_still_gets_an_answer(self):
        self.assertEqual(ack.ack_code(ack.build_reject_unparseable("not HL7")), ("AR", ""))


if __name__ == "__main__":
    unittest.main()
