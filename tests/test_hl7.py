import unittest

from hl7bridge.hl7 import HL7Error, Message, escape, unescape
from hl7bridge.hl7time import to_fhir_date, to_fhir_datetime, to_fhir_instant
from hl7bridge.mllp import END, START, FrameTooLarge, MllpDecoder, frame

from samples import adt


class ParserTest(unittest.TestCase):
    def test_msh_fields_use_hl7_numbering(self):
        msg = Message.parse(adt())
        self.assertEqual(msg.msh.field(1), "|")
        self.assertEqual(msg.msh.field(2), "^~\\&")
        self.assertEqual(msg.msh.get(3), "HIMS")
        self.assertEqual(msg.message_type, ("ADT", "A04"))
        self.assertEqual(msg.control_id, "MSG0001")
        self.assertEqual(msg.sender, "HIMS|CITYHOSP")

    def test_components_repetitions_and_subcomponents(self):
        msg = Message.parse("MSH|^~\\&|A|B|C|D|20261215||ADT^A08|1|P|2.5\rPID|1||X1^^^H^MR~Y2^^^N^NI||Rao&Jr^Anil")
        pid = msg.require("PID")
        self.assertEqual(pid.repetitions(3), ["X1^^^H^MR", "Y2^^^N^NI"])
        self.assertEqual(pid.get(3, 1, rep=1), "Y2")
        self.assertEqual(pid.get(3, 5, rep=1), "NI")
        self.assertEqual(pid.get(5, 1), "Rao")  # first subcomponent only
        self.assertEqual(pid.get(5, 2), "Anil")
        self.assertEqual(pid.get(40), "")  # past the end is just empty

    def test_delimiters_are_read_from_each_message(self):
        msg = Message.parse("MSH#!*%$#A#B#C#D#20261215##ADT!A04#7#P#2.5\rPID#1##M1!!!H!MR##Das!Asha")
        self.assertEqual(msg.message_type, ("ADT", "A04"))
        self.assertEqual(msg.require("PID").get(5, 2), "Asha")

    def test_newline_segment_separators_are_accepted(self):
        msg = Message.parse(adt().replace("\r", "\r\n"))
        self.assertEqual([s.name for s in msg.segments], ["MSH", "EVN", "PID", "PV1"])

    def test_encode_round_trips(self):
        text = adt()
        self.assertEqual(Message.parse(text).encode(), text)

    def test_rejects_non_messages(self):
        for bad in ["", "PID|1", "MSH|^~", "MSH|^^\\&|x", "MSH|^~\\&|A\rpid|1"]:
            with self.subTest(bad=bad), self.assertRaises(HL7Error):
                Message.parse(bad)


class EscapeTest(unittest.TestCase):
    def test_round_trip_of_every_delimiter(self):
        value = "a|b^c~d\\e&f\ng"
        escaped = escape(value)
        for ch in "|^~&\n":
            self.assertNotIn(ch, escaped)
        self.assertEqual(unescape(escaped), value)

    def test_escaped_delimiters_do_not_split_fields(self):
        msg = Message.parse("MSH|^~\\&|A|B|C|D|1||ADT^A08|1|P|2.5\rNTE|1||Dose 5\\S\\10 mg \\F\\ daily")
        self.assertEqual(msg.require("NTE").get(3), "Dose 5^10 mg | daily")

    def test_hex_and_unknown_escapes(self):
        self.assertEqual(unescape("a\\X0D\\b"), "a\rb")
        self.assertEqual(unescape("keep \\Zcustom\\ text"), "keep \\Zcustom\\ text")


class MllpTest(unittest.TestCase):
    def test_every_split_point(self):
        stream = frame(b"first") + frame(b"second message")
        for cut in range(len(stream) + 1):
            decoder = MllpDecoder()
            got = decoder.feed(stream[:cut]) + decoder.feed(stream[cut:])
            self.assertEqual(got, [b"first", b"second message"], cut)

    def test_byte_by_byte(self):
        decoder = MllpDecoder()
        got = []
        for b in frame(b"abc") + frame(b"def"):
            got += decoder.feed(bytes([b]))
        self.assertEqual(got, [b"abc", b"def"])

    def test_junk_and_abandoned_frames_are_discarded(self):
        decoder = MllpDecoder()
        got = decoder.feed(b"noise" + START + b"half a mess" + START + b"whole" + END)
        self.assertEqual(got, [b"whole"])
        self.assertEqual(decoder.discarded_bytes, len(b"noise") + len(b"half a mess"))

    def test_frame_size_limit(self):
        decoder = MllpDecoder(max_frame_bytes=10)
        with self.assertRaises(FrameTooLarge):
            decoder.feed(START + b"x" * 11)


class TimeTest(unittest.TestCase):
    def test_precision_is_kept_for_dates(self):
        self.assertEqual(to_fhir_date("1985"), "1985")
        self.assertEqual(to_fhir_date("198503"), "1985-03")
        self.assertEqual(to_fhir_date("19850312"), "1985-03-12")

    def test_datetimes_get_seconds_and_a_zone(self):
        self.assertEqual(to_fhir_datetime("202612150930"), "2026-12-15T09:30:00+05:30")
        self.assertEqual(to_fhir_datetime("20261215093012.5-0400"), "2026-12-15T09:30:12.5-04:00")
        self.assertEqual(to_fhir_datetime("20261215"), "2026-12-15")

    def test_instants_need_seconds(self):
        self.assertIsNone(to_fhir_instant("202612150930"))
        self.assertEqual(to_fhir_instant("20261215093000"), "2026-12-15T09:30:00+05:30")

    def test_garbage(self):
        for bad in ["", "2026-12-15", "15/12/2026", "2026121"]:
            self.assertIsNone(to_fhir_datetime(bad), bad)


if __name__ == "__main__":
    unittest.main()
