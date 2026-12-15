"""Synthetic outpatient (OPD) traffic: realistic HL7 v2 messages for made-up patients.

Each patient goes through the stages of an OPD visit, as a hospital's systems
would report them:

    registration desk   ADT^A04  register the patient, open the visit
    (some patients)     ADT^A08  correct the phone number or address
    doctor              ORM^O01  order lab tests
    laboratory          ORU^R01  results (sometimes preliminary first, then final)
    doctor / pharmacy   RDE^O11  prescriptions
    registration desk   ADT^A03  close the visit

A small share of patients is admitted (ADT^A01) instead of seen as outpatients.
Visits overlap in time, so the message stream interleaves many patients, like a
real hospital feed. All names, numbers and results are random; nothing comes
from real people.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .hl7 import escape, make_segment

FIRST_NAMES = [
    "Aarav", "Vivaan", "Aditya", "Arjun", "Karthik", "Rahul", "Suresh", "Ravi", "Vijay", "Manoj", "Imran", "Joseph",
    "Ananya", "Diya", "Priya", "Lakshmi", "Meera", "Kavya", "Divya", "Fathima", "Sneha", "Deepa", "Anjali", "Mary",
]
LAST_NAMES = [
    "Kumar", "Sharma", "Iyer", "Nair", "Reddy", "Menon", "Pillai", "Rao", "Krishnan", "Subramanian", "Patel", "Das",
    "Fernandes", "Khan", "Joseph", "Varghese", "Naidu", "Gowda", "Shetty", "Murthy", "Raman", "Chandran",
]
STREETS = ["Anna Salai", "MG Road", "Gandhi Nagar", "Nehru Street", "Lake View Road", "Temple Street", "Station Road"]
CITIES = [("Chennai", "TN", "600"), ("Coimbatore", "TN", "641"), ("Bengaluru", "KA", "560"), ("Kochi", "KL", "682"),
          ("Thiruvananthapuram", "KL", "695"), ("Pune", "MH", "411")]
DOCTORS = [("D1001", "Iyer", "Lakshmi"), ("D1002", "Menon", "Arun"), ("D1003", "Reddy", "Sanjay"),
           ("D1004", "Fernandes", "Clara"), ("D1005", "Khan", "Salim")]
DEPARTMENTS = [("GEN", "OPD-GEN"), ("CAR", "OPD-CARD"), ("END", "OPD-ENDO"), ("ORT", "OPD-ORTHO")]

# LOINC code, name, unit (UCUM), normal low, normal high, decimals
TESTS = {
    "718-7": ("Hemoglobin", "g/dL", 12.0, 17.0, 1),
    "6690-2": ("Leukocytes", "10*3/uL", 4.0, 11.0, 1),
    "777-3": ("Platelets", "10*3/uL", 150, 410, 0),
    "4548-4": ("Hemoglobin A1c", "%", 4.0, 5.6, 1),
    "1558-6": ("Fasting glucose", "mg/dL", 70, 100, 0),
    "2160-0": ("Creatinine", "mg/dL", 0.6, 1.3, 2),
    "3016-3": ("TSH", "m[IU]/L", 0.4, 4.0, 2),
    "2093-3": ("Cholesterol", "mg/dL", 125, 200, 0),
}
# What a doctor orders: a single test, or a panel with several results.
ORDERABLE = [
    ("58410-2", "CBC panel", ["718-7", "6690-2", "777-3"]),
    ("4548-4", "Hemoglobin A1c", ["4548-4"]),
    ("1558-6", "Fasting glucose", ["1558-6"]),
    ("2160-0", "Creatinine", ["2160-0"]),
    ("3016-3", "TSH", ["3016-3"]),
    ("2093-3", "Cholesterol", ["2093-3"]),
]
# Formulary code, name, dose, unit, timing, form, dispense quantity
DRUGS = [
    ("PCM500", "Paracetamol 500 mg tablet", "500", "mg", "TID", "TAB", 15),
    ("MET500", "Metformin 500 mg tablet", "500", "mg", "BID", "TAB", 60),
    ("AML5", "Amlodipine 5 mg tablet", "5", "mg", "QD", "TAB", 30),
    ("ATV10", "Atorvastatin 10 mg tablet", "10", "mg", "QD", "TAB", 30),
    ("PAN40", "Pantoprazole 40 mg tablet", "40", "mg", "AM", "TAB", 14),
    ("AZI500", "Azithromycin 500 mg tablet", "500", "mg", "QD", "TAB", 3),
]


@dataclass(frozen=True)
class GeneratorConfig:
    patients: int = 1_000
    seed: int = 7
    start: datetime = datetime(2026, 12, 15, 8, 0)
    hours: float = 10.0  # registrations are spread over a working day
    update_share: float = 0.2  # patients whose details are corrected (A08)
    admit_share: float = 0.05  # admitted as inpatients (A01) instead of OPD
    preliminary_share: float = 0.3  # results sent as preliminary first, then final


@dataclass(frozen=True)
class Event:
    time: datetime
    mrn: str
    text: str


def _ts(t: datetime) -> str:
    return t.strftime("%Y%m%d%H%M%S")


class _Builder:
    """Builds messages field by field, by HL7 field number, so positions can't drift."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.counters: dict[str, int] = {}

    def next_id(self, prefix: str, width: int = 8) -> str:
        n = self.counters[prefix] = self.counters.get(prefix, 0) + 1
        return f"{prefix}{n:0{width}d}"

    @staticmethod
    def segment(name: str, fields: dict[int, str]) -> str:
        return make_segment(name, fields)

    def message(self, app: str, msg_type: str, structure: str, t: datetime, segments: list[str]) -> str:
        msh = self.segment("MSH", {
            3: app, 4: "CITYHOSP", 5: "BRIDGE", 6: "CITYHOSP", 7: _ts(t),
            9: f"{msg_type}^{structure}", 10: self.next_id(app), 11: "P", 12: "2.5",
        })
        return "\r".join([msh, *segments]) + "\r"


@dataclass
class _Patient:
    mrn: str
    family: str
    given: str
    sex: str
    birth: str
    phone: str
    address: str
    visit: str
    patient_class: str
    department: tuple[str, str]
    doctor: tuple[str, str, str]

    def pid(self, b: _Builder) -> str:
        return b.segment("PID", {
            1: "1", 3: f"{self.mrn}^^^CITYHOSP^MR", 5: f"{escape(self.family)}^{escape(self.given)}",
            7: self.birth, 8: self.sex, 11: self.address, 13: f"{self.phone}^PRN^CP",
        })

    def pv1(self, b: _Builder, start: datetime | None = None, end: datetime | None = None) -> str:
        code, location = self.department
        doc = self.doctor
        return b.segment("PV1", {
            1: "1", 2: self.patient_class, 3: f"{location}^R{int(self.visit[-2:]) % 9 + 1}^^CITYHOSP",
            7: f"{doc[0]}^{doc[1]}^{doc[2]}^^^Dr.", 10: code, 19: self.visit,
            44: _ts(start) if start else "", 45: _ts(end) if end else "",
        })

    def doctor_xcn(self) -> str:
        return f"{self.doctor[0]}^{self.doctor[1]}^{self.doctor[2]}^^^Dr."


def _random_patient(b: _Builder, cfg: GeneratorConfig) -> _Patient:
    rng = b.rng
    sex = rng.choice("MF")
    given = rng.choice(FIRST_NAMES[:12] if sex == "M" else FIRST_NAMES[12:])
    city, state, pin = rng.choice(CITIES)
    birth = cfg.start.date() - timedelta(days=rng.randint(18 * 365, 85 * 365))
    address = f"{rng.randint(1, 250)} {rng.choice(STREETS)}^^{city}^{state}^{pin}{rng.randint(1, 120):03d}^IND^H"
    return _Patient(
        mrn=b.next_id("CH", 7),
        family=rng.choice(LAST_NAMES),
        given=given,
        sex=sex,
        birth=birth.strftime("%Y%m%d"),
        phone=f"9{rng.randint(100_000_000, 999_999_999)}",
        address=address,
        visit=b.next_id("V", 8),
        patient_class="I" if rng.random() < cfg.admit_share else "O",
        department=rng.choice(DEPARTMENTS),
        doctor=rng.choice(DOCTORS),
    )


def _journey(b: _Builder, cfg: GeneratorConfig, p: _Patient, arrival: datetime) -> list[Event]:
    rng = b.rng
    events: list[Event] = []

    def add(t: datetime, app: str, msg_type: str, structure: str, segments: list[str]) -> None:
        events.append(Event(t, p.mrn, b.message(app, msg_type, structure, t, segments)))

    admit = p.patient_class == "I"
    trigger = "A01" if admit else "A04"
    t = arrival
    add(t, "HIMS", f"ADT^{trigger}", "ADT_A01", [b.segment("EVN", {1: trigger, 2: _ts(t)}), p.pid(b), p.pv1(b, start=t)])

    if rng.random() < cfg.update_share:
        t_update = t + timedelta(minutes=rng.randint(2, 20))
        p.phone = f"9{rng.randint(100_000_000, 999_999_999)}"
        add(t_update, "HIMS", "ADT^A08", "ADT_A01",
            [b.segment("EVN", {1: "A08", 2: _ts(t_update)}), p.pid(b), p.pv1(b, start=t)])

    # The doctor orders 1-3 tests.
    t_order = t + timedelta(minutes=rng.randint(15, 60))
    orders = []
    segments = [p.pid(b), p.pv1(b)]
    for orderable in rng.sample(ORDERABLE, rng.randint(1, 3)):
        placer = b.next_id("ORD")
        priority = "S" if rng.random() < 0.1 else "R"
        segments.append(b.segment("ORC", {1: "NW", 2: placer, 9: _ts(t_order), 12: p.doctor_xcn()}))
        segments.append(b.segment("OBR", {1: str(len(orders) + 1), 2: placer,
                                          4: f"{orderable[0]}^{orderable[1]}^LN", 27: f"^^^^^{priority}"}))
        orders.append((placer, orderable))
    add(t_order, "HIMS", "ORM^O01", "ORM_O01", segments)

    # The lab reports each order; some first as preliminary, then final.
    last_result = t_order
    for placer, (code, name, components) in orders:
        filler = b.next_id("LAB")
        collected = t_order + timedelta(minutes=rng.randint(10, 40))
        values = {c: _result_value(rng, c) for c in components}
        statuses = ["P", "F"] if rng.random() < cfg.preliminary_share else ["F"]
        t_result = collected
        for status in statuses:
            t_result += timedelta(minutes=rng.randint(15, 40) if status == "P" else rng.randint(30, 150))
            if status == "F" and len(statuses) == 2:
                # the final result can differ slightly from the preliminary one
                values = {c: _result_value(rng, c) if rng.random() < 0.3 else v for c, v in values.items()}
            obx = [_obx(b, i + 1, c, values[c], status) for i, c in enumerate(components)]
            add(t_result, "LIS", "ORU^R01", "ORU_R01", [
                p.pid(b), p.pv1(b),
                b.segment("ORC", {1: "RE", 2: placer, 3: filler}),
                b.segment("OBR", {1: "1", 2: placer, 3: filler, 4: f"{code}^{name}^LN", 7: _ts(collected),
                                  22: _ts(t_result), 25: status}),
                *obx,
            ])
        last_result = max(last_result, t_result)

    # Prescriptions after the results.
    t_rx = last_result + timedelta(minutes=rng.randint(10, 40))
    segments = [p.pid(b), p.pv1(b)]
    for drug in rng.sample(DRUGS, rng.randint(1, 2)):
        code, name, dose, unit, timing, form, qty = drug
        segments.append(b.segment("ORC", {1: "NW", 2: b.next_id("RX"), 9: _ts(t_rx), 12: p.doctor_xcn()}))
        segments.append(b.segment("RXE", {1: f"1^{timing}", 2: f"{code}^{name}^CITYFORM", 3: dose, 5: f"{unit}^{unit}",
                                          6: form, 7: f"^{_instruction(timing)}", 10: str(qty), 11: f"{form}^tablet",
                                          12: "0"}))
        segments.append(b.segment("RXR", {1: "PO^Oral^HL70162"}))
    add(t_rx, "HIMS", "RDE^O11", "RDE_O11", segments)

    # The visit ends (or, for an inpatient, discharge later).
    t_end = t_rx + (timedelta(days=rng.randint(1, 4)) if admit else timedelta(minutes=rng.randint(5, 30)))
    add(t_end, "HIMS", "ADT^A03", "ADT_A03",
        [b.segment("EVN", {1: "A03", 2: _ts(t_end)}), p.pid(b), p.pv1(b, start=t, end=t_end)])
    return events


def _instruction(timing: str) -> str:
    return {"BID": "Twice a day after food", "TID": "Three times a day after food", "QD": "Once a day",
            "AM": "Once a day before breakfast"}.get(timing, "As directed")


def _result_value(rng: random.Random, code: str) -> float:
    _, _, low, high, _ = TESTS[code]
    mid, spread = (low + high) / 2, (high - low) / 2
    return max(0.01, rng.gauss(mid, spread * 0.9))


def _obx(b: _Builder, set_id: int, code: str, value: float, status: str) -> str:
    name, unit, low, high, decimals = TESTS[code]
    flag = "H" if value > high else "L" if value < low else "N"
    return b.segment("OBX", {1: str(set_id), 2: "NM", 3: f"{code}^{name}^LN", 5: f"{value:.{decimals}f}",
                             6: f"{unit}^{unit}^UCUM", 7: f"{low}-{high}", 8: flag, 11: status})


def generate(cfg: GeneratorConfig = GeneratorConfig()) -> list[Event]:
    """All messages for cfg.patients visits, in time order (interleaved across patients)."""
    rng = random.Random(cfg.seed)
    b = _Builder(rng)
    events: list[Event] = []
    for _ in range(cfg.patients):
        arrival = cfg.start + timedelta(seconds=rng.uniform(0, cfg.hours * 3600))
        events += _journey(b, cfg, _random_patient(b, cfg), arrival)
    # Python's sort is stable: one patient's messages with equal times keep their order.
    events.sort(key=lambda e: e.time)
    return events


def write(events: list[Event], path: Path) -> None:
    """One message per line; segments inside a message are separated by \\r as HL7 requires."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        for event in events:
            f.write(event.text.rstrip("\r") + "\n")


def read(path: Path) -> list[str]:
    """Read a file written by write(): one message per line.

    Split on \\n only. Iterating over a file opened with newline="" also ends a line at every
    \\r, which here means at every segment.
    """
    text = path.read_bytes().decode("utf-8")
    return [line.rstrip("\r") + "\r" for line in text.split("\n") if line.strip()]
