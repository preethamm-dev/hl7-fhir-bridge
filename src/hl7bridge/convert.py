"""HL7 v2 messages to FHIR R4 transaction Bundles.

Supported messages follow an outpatient (OPD) visit:

    ADT^A04  register an outpatient       -> Patient + Encounter
    ADT^A01  admit an inpatient           -> Patient + Encounter
    ADT^A08  update patient information   -> Patient
    ADT^A03  end the visit / discharge    -> Patient + Encounter (finished)
    ORM^O01  lab order                    -> ServiceRequest
    ORU^R01  lab results                  -> DiagnosticReport + Observations
    RDE^O11  pharmacy order               -> MedicationRequest

Every message becomes one FHIR *transaction* Bundle: the receiving server
applies all of its entries or none of them.

Each resource is written by its **business identifier** (the hospital's MRN,
visit number, order number) using conditional requests, never by a server id:

    PUT  Patient?identifier=<mrn system>|<mrn>     create or update ("conditional update")
    POST Patient + ifNoneExist                     create only if absent ("conditional create")

That makes delivery idempotent: sending the same Bundle twice leaves the server
in the same state as sending it once, which is what makes retries after a crash
safe (ADR 0003). Only ADT messages own patient demographics, so only they PUT
the Patient. Lab and pharmacy messages use a conditional create, so a lab
system's copy of the demographics never overwrites the registration desk's.

Bad data is rejected, never guessed at: an invalid date or a missing MRN raises
``MappingError``, which becomes an AE acknowledgement to the sender.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from urllib.parse import quote

from .hl7 import Message, Segment
from .hl7time import to_fhir_date, to_fhir_datetime, to_fhir_instant

# HL7 table 0357 error codes, used in the ERR segment of an AE/AR acknowledgement.
REQUIRED_FIELD_MISSING = 101
DATA_TYPE_ERROR = 102
TABLE_VALUE_NOT_FOUND = 103
UNSUPPORTED_MESSAGE_TYPE = 200
UNSUPPORTED_EVENT = 201
UNSUPPORTED_VERSION = 203

V2_0203 = "http://terminology.hl7.org/CodeSystem/v2-0203"  # identifier types
ACT_CODE = "http://terminology.hl7.org/CodeSystem/v3-ActCode"
INTERPRETATION = "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation"
OBS_CATEGORY = "http://terminology.hl7.org/CodeSystem/observation-category"
V2_0074 = "http://terminology.hl7.org/CodeSystem/v2-0074"  # diagnostic service sections
V2_0162 = "http://terminology.hl7.org/CodeSystem/v2-0162"  # routes of administration
TIMING_ABBREVIATION = "http://terminology.hl7.org/CodeSystem/v3-GTSAbbreviation"
UCUM = "http://unitsofmeasure.org"

# Coding-system names used in HL7 v2 CE/CWE fields, and their FHIR URIs.
KNOWN_CODE_SYSTEMS = {
    "LN": "http://loinc.org",
    "SCT": "http://snomed.info/sct",
    "SNM": "http://snomed.info/sct",
    "I10": "http://hl7.org/fhir/sid/icd-10",
    "UCUM": UCUM,
    "RXN": "http://www.nlm.nih.gov/research/umls/rxnorm",
    "HL70162": V2_0162,
}

_UUID_NAMESPACE = uuid.UUID("6f1d3c52-8a8b-4f7e-9c41-2b8e5a0c7d10")
_DECIMAL = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?\Z")


class MappingError(ValueError):
    """The message can't be converted. Carries what the ACK's ERR segment needs."""

    def __init__(self, text: str, location: str = "", code: int = DATA_TYPE_ERROR) -> None:
        super().__init__(f"{location}: {text}" if location else text)
        self.text = text
        self.location = location  # e.g. "PID-7"
        self.code = code


@dataclass(frozen=True)
class MappingConfig:
    base_url: str = "https://cityhospital.example.org/fhir"
    default_tz: str = "+05:30"

    def system(self, kind: str) -> str:
        """The identifier namespace for one kind of business id, e.g. system("mrn")."""
        return f"{self.base_url}/sid/{kind}"

    def code_system(self, v2_name: str) -> str:
        known = KNOWN_CODE_SYSTEMS.get(v2_name.upper())
        return known or f"{self.base_url}/CodeSystem/{(v2_name or 'local').lower()}"


@dataclass(frozen=True)
class Conversion:
    bundle: dict
    patient_key: str  # the MRN: messages about one patient are delivered in order
    resources: tuple[str, ...]  # resource types written, for logs and tests


SUPPORTED = {
    ("ADT", "A01"),
    ("ADT", "A03"),
    ("ADT", "A04"),
    ("ADT", "A08"),
    ("ORM", "O01"),
    ("ORU", "R01"),
    ("RDE", "O11"),
}


def check_supported(msg: Message) -> None:
    code, trigger = msg.message_type
    version = msg.msh.get(12)
    if version and not version.startswith("2."):
        raise MappingError(f"HL7 version {version} is not supported", "MSH-12", UNSUPPORTED_VERSION)
    if code not in {c for c, _ in SUPPORTED}:
        raise MappingError(f"message type {code} is not supported", "MSH-9", UNSUPPORTED_MESSAGE_TYPE)
    if (code, trigger) not in SUPPORTED:
        raise MappingError(f"event {code}^{trigger} is not supported", "MSH-9", UNSUPPORTED_EVENT)


def convert(msg: Message, cfg: MappingConfig = MappingConfig()) -> Conversion:
    check_supported(msg)
    code, trigger = msg.message_type
    builder = _BundleBuilder(cfg)
    pid = msg.first("PID")
    if pid is None:
        raise MappingError("the message has no PID segment", "PID", REQUIRED_FIELD_MISSING)
    mapper = _Mapper(cfg, msg)
    patient = mapper.patient(pid)
    mrn = patient["identifier"][0]["value"]

    if code == "ADT":
        patient_url = builder.put(patient, cfg.system("mrn"), mrn)
        if trigger != "A08":
            encounter = mapper.encounter(_required_segment(msg, "PV1"), trigger, patient_url)
            builder.put(encounter, cfg.system("visit"), encounter["identifier"][0]["value"])
    else:
        patient_url = builder.create_if_absent(patient, cfg.system("mrn"), mrn)
        encounter_ref = mapper.encounter_reference(msg.first("PV1"))
        if code == "ORM":
            mapper.lab_orders(builder, patient_url, encounter_ref)
        elif code == "ORU":
            mapper.lab_results(builder, patient_url, encounter_ref)
        else:
            mapper.pharmacy_orders(builder, patient_url, encounter_ref)

    return Conversion(builder.bundle(), mrn, tuple(e["resource"]["resourceType"] for e in builder.entries))


# --- the bundle -------------------------------------------------------------------------


class _BundleBuilder:
    def __init__(self, cfg: MappingConfig) -> None:
        self.cfg = cfg
        self.entries: list[dict] = []

    @staticmethod
    def full_url(resource_type: str, system: str, value: str) -> str:
        # Derived from the business identifier, so the same message always produces the
        # same Bundle, byte for byte. Tests and duplicate checks rely on that.
        return f"urn:uuid:{uuid.uuid5(_UUID_NAMESPACE, f'{resource_type}|{system}|{value}')}"

    @staticmethod
    def _query(system: str, value: str) -> str:
        return "identifier=" + quote(f"{system}|{value}", safe=":/")

    def put(self, resource: dict, system: str, value: str) -> str:
        rtype = resource["resourceType"]
        url = self.full_url(rtype, system, value)
        self.entries.append(
            {
                "fullUrl": url,
                "resource": _compact(resource),
                "request": {"method": "PUT", "url": f"{rtype}?{self._query(system, value)}"},
            }
        )
        return url

    def create_if_absent(self, resource: dict, system: str, value: str) -> str:
        rtype = resource["resourceType"]
        url = self.full_url(rtype, system, value)
        self.entries.append(
            {
                "fullUrl": url,
                "resource": _compact(resource),
                "request": {"method": "POST", "url": rtype, "ifNoneExist": self._query(system, value)},
            }
        )
        return url

    def bundle(self) -> dict:
        return {"resourceType": "Bundle", "type": "transaction", "entry": self.entries}


def _compact(value):
    """Drop empty values recursively: FHIR forbids "", [] and {} in resources."""
    if isinstance(value, dict):
        out = {k: _compact(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        out = [_compact(v) for v in value]
        return [v for v in out if v not in (None, "", [], {})]
    return value


def _required_segment(msg: Message, name: str) -> Segment:
    seg = msg.first(name)
    if seg is None:
        raise MappingError(f"the message has no {name} segment", name, REQUIRED_FIELD_MISSING)
    return seg


# --- field-level mapping ----------------------------------------------------------------

_GENDER = {"M": "male", "F": "female", "O": "other", "A": "other", "U": "unknown", "N": "unknown"}
_NAME_USE = {"L": "official", "D": "usual", "M": "maiden", "N": "nickname", "A": "anonymous"}
_ADDRESS_USE = {"H": "home", "B": "work", "O": "work", "C": "temp", "M": "home"}
_PATIENT_CLASS = {
    "O": ("AMB", "ambulatory"),
    "I": ("IMP", "inpatient encounter"),
    "E": ("EMER", "emergency"),
}
_ENCOUNTER_STATUS = {"A04": "arrived", "A01": "in-progress", "A03": "finished"}
_PRIORITY = {"S": "stat", "A": "asap", "R": "routine", "P": "routine", "T": "urgent"}

# ORC-1 order control -> FHIR request status. ("SC" means "look at ORC-5".)
_ORDER_CONTROL = {
    "NW": "active", "OK": "active", "RL": "active", "XO": "active", "XX": "active",
    "CA": "revoked", "CR": "revoked", "DC": "revoked", "OD": "revoked",
    "HD": "on-hold", "OH": "on-hold",
}
_ORDER_STATUS = {"CM": "completed", "IP": "active", "SC": "active", "A": "active",
                 "CA": "revoked", "DC": "revoked", "HD": "on-hold"}
# MedicationRequest uses different words for the same ideas.
_RX_STATUS = {"active": "active", "revoked": "cancelled", "on-hold": "on-hold", "completed": "completed"}
_RX_STOPPED = {"DC", "OD"}

_REPORT_STATUS = {  # OBR-25, HL7 table 0123
    "O": "registered", "I": "registered", "S": "registered", "A": "partial", "R": "partial",
    "P": "preliminary", "C": "corrected", "F": "final", "X": "cancelled",
}
_RESULT_STATUS = {  # OBX-11, HL7 table 0085
    "F": "final", "U": "final", "P": "preliminary", "R": "preliminary", "S": "preliminary",
    "C": "corrected", "I": "registered", "X": "cancelled", "D": "entered-in-error", "W": "entered-in-error",
}
# OBX-8 abnormal flags (HL7 table 0078) that have the same code in FHIR's interpretation code system.
_INTERPRETATIONS = {"L", "H", "LL", "HH", "N", "A", "AA", "<", ">", "U", "D", "B", "W", "S", "R", "I",
                    "MS", "VS", "NEG", "POS", "IND", "DET", "ND"}
_TIMING_CODES = {"BID", "TID", "QID", "AM", "PM", "QD", "QOD", "Q4H", "Q6H", "WK", "MO"}


class _Mapper:
    def __init__(self, cfg: MappingConfig, msg: Message) -> None:
        self.cfg = cfg
        self.msg = msg

    # --- data types ---

    def _datetime(self, seg: Segment, n: int, *, required: bool = False, instant: bool = False) -> str | None:
        raw = seg.get(n)
        if not raw:
            if required:
                raise MappingError("a timestamp is required", f"{seg.name}-{n}", REQUIRED_FIELD_MISSING)
            return None
        fn = to_fhir_instant if instant else to_fhir_datetime
        value = fn(raw, self.cfg.default_tz)
        if value is None:
            raise MappingError(f"{raw!r} is not a valid HL7 timestamp", f"{seg.name}-{n}")
        return value

    def _date(self, seg: Segment, n: int) -> str | None:
        raw = seg.get(n)
        if not raw:
            return None
        value = to_fhir_date(raw)
        if value is None:
            raise MappingError(f"{raw!r} is not a valid HL7 date", f"{seg.name}-{n}")
        return value

    def _decimal(self, text: str, location: str) -> float | None:
        text = text.strip()
        if not text:
            return None
        if not _DECIMAL.match(text):
            raise MappingError(f"{text!r} is not a number", location)
        return float(text)

    def codeable(self, seg: Segment, n: int, rep: int = 0) -> dict:
        """A CE/CWE field as a CodeableConcept: code^text^system^altcode^alttext^altsystem."""
        c = seg.components(n, rep) + [""] * 6
        codings = []
        for code, text, system in ((c[0], c[1], c[2]), (c[3], c[4], c[5])):
            if code:
                codings.append({"system": self.cfg.code_system(system), "code": code, "display": text})
        return {"coding": codings, "text": c[1] or c[4]}

    def _person_display(self, seg: Segment, n: int) -> dict | None:
        """An XCN (a doctor: id^family^given^middle^suffix^prefix) as a display-only reference."""
        c = seg.components(n) + [""] * 6
        if not any(c[:6]):
            return None
        display = " ".join(part for part in (c[5], c[2], c[3], c[1]) if part)
        ref = {"display": display or c[0]}
        if c[0]:
            ref["identifier"] = {"system": self.cfg.system("practitioner"), "value": c[0]}
        return ref

    # --- Patient ---

    def patient(self, pid: Segment) -> dict:
        mrn = self._mrn(pid)
        resource = {
            "resourceType": "Patient",
            "identifier": [
                {
                    "use": "usual",
                    "type": {"coding": [{"system": V2_0203, "code": "MR"}]},
                    "system": self.cfg.system("mrn"),
                    "value": mrn,
                }
            ],
            "active": True,
            "name": [self._name(c) for c in pid.all_components(5)],
            "telecom": [t for t in (self._telecom(c) for c in pid.all_components(13)) if t],
            "gender": self._gender(pid),
            "birthDate": self._date(pid, 7),
            "address": [self._address(c) for c in pid.all_components(11)],
        }
        death = pid.get(29)
        if death:
            resource["deceasedDateTime"] = self._datetime(pid, 29)
        elif pid.get(30) == "Y":
            resource["deceasedBoolean"] = True
        return resource

    def _mrn(self, pid: Segment) -> str:
        """PID-3 can list several ids (MRN, national id...). Use the one typed MR, else the first."""
        ids = pid.all_components(3)
        chosen = next((c for c in ids if len(c) > 4 and c[4] == "MR"), ids[0] if ids else None)
        if not chosen or not chosen[0]:
            raise MappingError("a patient identifier (MRN) is required", "PID-3", REQUIRED_FIELD_MISSING)
        return chosen[0]

    def _gender(self, pid: Segment) -> str | None:
        raw = pid.get(8)
        if not raw:
            return None
        if raw not in _GENDER:
            raise MappingError(f"unknown sex code {raw!r}", "PID-8", TABLE_VALUE_NOT_FOUND)
        return _GENDER[raw]

    @staticmethod
    def _name(c: list[str]) -> dict:
        c = c + [""] * 7
        return {
            "use": _NAME_USE.get(c[6]),
            "family": c[0],
            "given": [g for g in (c[1], c[2]) if g],
            "suffix": [c[3]] if c[3] else [],
            "prefix": [c[4]] if c[4] else [],
        }

    @staticmethod
    def _address(c: list[str]) -> dict:
        c = c + [""] * 7
        return {
            "use": _ADDRESS_USE.get(c[6]),
            "line": [part for part in (c[0], c[1]) if part],
            "city": c[2],
            "state": c[3],
            "postalCode": c[4],
            "country": c[5],
        }

    @staticmethod
    def _telecom(c: list[str]) -> dict | None:
        # XTN: number^use^equipment^email^country^area^local^ext^text^prefix^speed-dial^unformatted
        c = c + [""] * 12
        if c[2] in ("Internet", "X.400") or c[1] == "NET":
            return {"system": "email", "value": c[3]} if c[3] else None
        number = c[0] or c[11] or "".join(p for p in (f"+{c[4]}" if c[4] else "", c[5], c[6]) if p)
        if not number:
            return None
        use = "mobile" if c[2] == "CP" else "work" if c[1] == "WPN" else "home"
        return {"system": "phone", "value": number, "use": use}

    # --- Encounter ---

    def _visit_number(self, pv1: Segment) -> str:
        visit = pv1.get(19)
        if not visit:
            raise MappingError("a visit number is required", "PV1-19", REQUIRED_FIELD_MISSING)
        return visit

    def encounter(self, pv1: Segment, trigger: str, patient_url: str) -> dict:
        patient_class = pv1.get(2)
        if patient_class not in _PATIENT_CLASS:
            raise MappingError(f"unknown patient class {patient_class!r}", "PV1-2", TABLE_VALUE_NOT_FOUND)
        act_code, act_display = _PATIENT_CLASS[patient_class]
        evn = self.msg.first("EVN")
        start = self._datetime(pv1, 44) or (self._datetime(evn, 2) if evn else None) or self._datetime(
            self.msg.msh, 7, required=True
        )
        end = self._datetime(pv1, 45)
        if trigger == "A03" and end is None:
            end = (self._datetime(evn, 2) if evn else None) or self._datetime(self.msg.msh, 7)
        location = " / ".join(part for part in pv1.components(3)[:3] if part)
        attending = self._person_display(pv1, 7)
        return {
            "resourceType": "Encounter",
            "identifier": [{"use": "official", "system": self.cfg.system("visit"), "value": self._visit_number(pv1)}],
            "status": _ENCOUNTER_STATUS[trigger],
            "class": {"system": ACT_CODE, "code": act_code, "display": act_display},
            "serviceType": {"text": pv1.get(10)},
            "subject": {"reference": patient_url},
            "participant": [{"individual": attending}] if attending else [],
            "period": {"start": start, "end": end},
            "location": [{"location": {"display": location}}] if location else [],
        }

    def encounter_reference(self, pv1: Segment | None) -> dict | None:
        """Orders and results point at the visit by its number (a "logical reference").

        The Encounter itself is owned by the ADT feed; a lab message must not create or
        change it, so it isn't in this Bundle.
        """
        if pv1 is None or not pv1.get(19):
            return None
        return {"type": "Encounter", "identifier": {"system": self.cfg.system("visit"), "value": pv1.get(19)}}

    # --- order groups ---

    def _groups(self, starts: set[str], members: set[str]) -> list[list[Segment]]:
        """Split the order segments into groups. Each ORC (or an OBR without an ORC) starts one."""
        groups: list[list[Segment]] = []
        for seg in self.msg.segments:
            if seg.name == "ORC" and "ORC" in starts:
                groups.append([seg])
            elif seg.name == "OBR" and "OBR" in starts:
                current = groups[-1] if groups else None
                if current and current[0].name == "ORC" and not any(s.name == "OBR" for s in current):
                    current.append(seg)  # the OBR that belongs to the ORC just before it
                else:
                    groups.append([seg])
            elif seg.name in members and groups:
                groups[-1].append(seg)
        return groups

    def _order_status(self, orc: Segment | None) -> str:
        if orc is None:
            return "active"
        control = orc.get(1)
        if control == "SC":
            return _ORDER_STATUS.get(orc.get(5), "active")
        if control not in _ORDER_CONTROL:
            raise MappingError(f"unknown order control {control!r}", "ORC-1", TABLE_VALUE_NOT_FOUND)
        return _ORDER_CONTROL[control]

    def _placer(self, orc: Segment | None, obr: Segment | None) -> str:
        value = (orc.get(2) if orc else "") or (obr.get(2) if obr else "")
        if not value:
            raise MappingError("a placer order number is required", "ORC-2", REQUIRED_FIELD_MISSING)
        return value

    def _order_identifiers(self, placer: str, filler: str) -> list[dict]:
        ids = [{"type": {"coding": [{"system": V2_0203, "code": "PLAC"}]}, "system": self.cfg.system("placer-order"), "value": placer}]
        if filler:
            ids.append({"type": {"coding": [{"system": V2_0203, "code": "FILL"}]}, "system": self.cfg.system("filler-order"), "value": filler})
        return ids

    # --- ORM^O01: lab orders -> ServiceRequest ---

    def lab_orders(self, builder: _BundleBuilder, patient_url: str, encounter_ref: dict | None) -> None:
        groups = self._groups({"ORC", "OBR"}, {"OBR", "NTE"})
        if not groups:
            raise MappingError("the order has no ORC/OBR segments", "ORC", REQUIRED_FIELD_MISSING)
        for group in groups:
            orc = group[0] if group[0].name == "ORC" else None
            obr = next((s for s in group if s.name == "OBR"), None)
            if obr is None:
                raise MappingError("each order needs an OBR segment", "OBR", REQUIRED_FIELD_MISSING)
            placer = self._placer(orc, obr)
            filler = (orc.get(3) if orc else "") or obr.get(3)
            if not obr.get(4):
                raise MappingError("the ordered test is required", "OBR-4", REQUIRED_FIELD_MISSING)
            resource = {
                "resourceType": "ServiceRequest",
                "identifier": self._order_identifiers(placer, filler),
                "status": self._order_status(orc),
                "intent": "order",
                "category": [{"coding": [{"system": "http://snomed.info/sct", "code": "108252007", "display": "Laboratory procedure"}]}],
                "priority": _PRIORITY.get(obr.get(27, 6)),
                "code": self.codeable(obr, 4),
                "subject": {"reference": patient_url},
                "encounter": encounter_ref,
                "authoredOn": self._datetime(orc, 9) if orc else None,
                "requester": self._person_display(orc, 12) if orc else self._person_display(obr, 16),
                "note": [{"text": n.get(3)} for n in group if n.name == "NTE" and n.get(3)],
            }
            builder.put(resource, self.cfg.system("placer-order"), placer)

    # --- ORU^R01: results -> DiagnosticReport + Observation ---

    def lab_results(self, builder: _BundleBuilder, patient_url: str, encounter_ref: dict | None) -> None:
        groups = self._groups({"ORC", "OBR"}, {"OBR", "OBX", "NTE"})
        if not groups:
            raise MappingError("the result has no OBR segment", "OBR", REQUIRED_FIELD_MISSING)
        for group in groups:
            orc = group[0] if group[0].name == "ORC" else None
            obr = next((s for s in group if s.name == "OBR"), None)
            if obr is None:
                raise MappingError("each result group needs an OBR segment", "OBR", REQUIRED_FIELD_MISSING)
            filler = obr.get(3) or (orc.get(3) if orc else "")
            if not filler:
                raise MappingError("a filler order number is required", "OBR-3", REQUIRED_FIELD_MISSING)
            if not obr.get(4):
                raise MappingError("the test code is required", "OBR-4", REQUIRED_FIELD_MISSING)
            placer = (orc.get(2) if orc else "") or obr.get(2)
            based_on = (
                [{"type": "ServiceRequest", "identifier": {"system": self.cfg.system("placer-order"), "value": placer}}]
                if placer
                else []
            )
            effective = self._datetime(obr, 7)
            issued = self._datetime(obr, 22, instant=True)
            status_code = obr.get(25)
            if status_code and status_code not in _REPORT_STATUS:
                raise MappingError(f"unknown result status {status_code!r}", "OBR-25", TABLE_VALUE_NOT_FOUND)

            results = []
            for obx in (s for s in group if s.name == "OBX"):
                obs, obs_id = self._observation(obx, filler, patient_url, encounter_ref, based_on, effective, issued)
                results.append({"reference": builder.put(obs, self.cfg.system("observation"), obs_id)})

            report = {
                "resourceType": "DiagnosticReport",
                "identifier": [{"system": self.cfg.system("filler-order"), "value": filler}],
                "basedOn": based_on,
                "status": _REPORT_STATUS.get(status_code, "unknown"),
                "category": [{"coding": [{"system": V2_0074, "code": obr.get(24) or "LAB"}]}],
                "code": self.codeable(obr, 4),
                "subject": {"reference": patient_url},
                "encounter": encounter_ref,
                "effectiveDateTime": effective,
                "issued": issued,
                "result": results,
            }
            builder.put(report, self.cfg.system("filler-order"), filler)

    def _observation(self, obx, filler, patient_url, encounter_ref, based_on, effective, issued) -> tuple[dict, str]:
        set_id = obx.get(1)
        if not set_id:
            raise MappingError("OBX needs a set id to be identified", "OBX-1", REQUIRED_FIELD_MISSING)
        if not obx.get(3):
            raise MappingError("the observation code is required", "OBX-3", REQUIRED_FIELD_MISSING)
        status_code = obx.get(11)
        if status_code not in _RESULT_STATUS:
            raise MappingError(f"unknown result status {status_code!r}", "OBX-11", TABLE_VALUE_NOT_FOUND)
        obs_id = f"{filler}-{set_id}"
        resource = {
            "resourceType": "Observation",
            "identifier": [{"system": self.cfg.system("observation"), "value": obs_id}],
            "basedOn": based_on,
            "status": _RESULT_STATUS[status_code],
            "category": [{"coding": [{"system": OBS_CATEGORY, "code": "laboratory"}]}],
            "code": self.codeable(obx, 3),
            "subject": {"reference": patient_url},
            "encounter": encounter_ref,
            "effectiveDateTime": self._datetime(obx, 14) or effective,
            "issued": issued,
            **self._value(obx),
            "interpretation": self._interpretation(obx),
            "referenceRange": self._reference_range(obx.get(7)),
        }
        return resource, obs_id

    def _quantity(self, obx: Segment, value: float, comparator: str = "") -> dict:
        unit = obx.components(6) + ["", "", ""]
        quantity = {"value": value, "comparator": comparator or None, "unit": unit[1] or unit[0]}
        if unit[2].upper() == "UCUM" and unit[0]:
            quantity.update(system=UCUM, code=unit[0])
        return quantity

    def _value(self, obx: Segment) -> dict:
        value_type = obx.get(2)
        raw = obx.field(5)
        if not raw:
            return {}
        if value_type == "NM":
            return {"valueQuantity": self._quantity(obx, self._decimal(obx.get(5), "OBX-5"))}
        if value_type in ("CE", "CWE"):
            return {"valueCodeableConcept": self.codeable(obx, 5)}
        if value_type == "SN":
            # Structured numeric: comparator^number[^separator^number], e.g. "<^5" or "^10^-^20".
            c = obx.components(5) + ["", "", "", ""]
            if c[2] == "-" and c[1] and c[3]:
                low, high = self._decimal(c[1], "OBX-5.2"), self._decimal(c[3], "OBX-5.4")
                return {"valueRange": {"low": self._quantity(obx, low), "high": self._quantity(obx, high)}}
            if c[1] and not c[2]:
                if c[0] not in ("", "<", ">", "<=", ">="):
                    raise MappingError(f"unknown comparator {c[0]!r}", "OBX-5.1")
                return {"valueQuantity": self._quantity(obx, self._decimal(c[1], "OBX-5.2"), c[0])}
        if value_type in ("ST", "TX", "FT", "SN"):
            # Repetitions of a text value are lines of one text.
            return {"valueString": "\n".join(" ".join(c) for c in obx.all_components(5))}
        raise MappingError(f"value type {value_type!r} is not supported", "OBX-2", TABLE_VALUE_NOT_FOUND)

    @staticmethod
    def _interpretation(obx: Segment) -> list[dict]:
        out = []
        for flag in (c[0] for c in obx.all_components(8) if c and c[0]):
            if flag not in _INTERPRETATIONS:
                raise MappingError(f"unknown abnormal flag {flag!r}", "OBX-8", TABLE_VALUE_NOT_FOUND)
            out.append({"coding": [{"system": INTERPRETATION, "code": flag}]})
        return out

    def _reference_range(self, text: str) -> list[dict]:
        """Ranges like "13.0-17.0", "<5" or ">60". Anything else is kept as text only."""
        text = text.strip()
        if not text:
            return []
        rng: dict = {"text": text}
        low, sep, high = text.partition("-")
        if sep and _DECIMAL.match(low.strip()) and _DECIMAL.match(high.strip()):
            rng["low"] = {"value": float(low)}
            rng["high"] = {"value": float(high)}
        elif text[0] in "<>" and _DECIMAL.match(text[1:].strip()):
            rng["high" if text[0] == "<" else "low"] = {"value": float(text[1:])}
        return [rng]

    # --- RDE^O11: pharmacy orders -> MedicationRequest ---

    def pharmacy_orders(self, builder: _BundleBuilder, patient_url: str, encounter_ref: dict | None) -> None:
        groups = self._groups({"ORC"}, {"RXE", "RXR", "NTE"})
        if not groups:
            raise MappingError("the pharmacy order has no ORC segment", "ORC", REQUIRED_FIELD_MISSING)
        for group in groups:
            orc = group[0]
            rxe = next((s for s in group if s.name == "RXE"), None)
            if rxe is None:
                raise MappingError("each pharmacy order needs an RXE segment", "RXE", REQUIRED_FIELD_MISSING)
            if not rxe.get(2):
                raise MappingError("the medicine is required", "RXE-2", REQUIRED_FIELD_MISSING)
            placer = self._placer(orc, None)
            status = _RX_STATUS[self._order_status(orc)]
            if orc.get(1) in _RX_STOPPED:
                status = "stopped"
            rxr = next((s for s in group if s.name == "RXR"), None)
            timing = rxe.get(1, 2)
            dose = self._decimal(rxe.get(3), "RXE-3")
            dispense = self._decimal(rxe.get(10), "RXE-10")
            repeats = rxe.get(12)
            if repeats and not repeats.isdigit():
                raise MappingError(f"{repeats!r} is not a whole number", "RXE-12")
            resource = {
                "resourceType": "MedicationRequest",
                "identifier": [{"system": self.cfg.system("rx-order"), "value": placer}],
                "status": status,
                "intent": "order",
                "medicationCodeableConcept": self.codeable(rxe, 2),
                "subject": {"reference": patient_url},
                "encounter": encounter_ref,
                "authoredOn": self._datetime(orc, 9),
                "requester": self._person_display(orc, 12),
                "dosageInstruction": [
                    {
                        "text": rxe.get(7, 2) or rxe.get(7, 1),
                        "timing": {
                            "code": {
                                "coding": [{"system": TIMING_ABBREVIATION, "code": timing}] if timing in _TIMING_CODES else [],
                                "text": timing,
                            }
                        },
                        "route": self._route(rxr),
                        "doseAndRate": [{"doseQuantity": {"value": dose, "unit": rxe.get(5, 2) or rxe.get(5)}}] if dose is not None else [],
                    }
                ],
                "dispenseRequest": {
                    "quantity": {"value": dispense, "unit": rxe.get(11, 2) or rxe.get(11)} if dispense is not None else None,
                    "numberOfRepeatsAllowed": int(repeats) if repeats else None,
                },
                "note": [{"text": n.get(3)} for n in group if n.name == "NTE" and n.get(3)],
            }
            builder.put(resource, self.cfg.system("rx-order"), placer)

    def _route(self, rxr: Segment | None) -> dict | None:
        if rxr is None or not rxr.get(1):
            return None
        c = rxr.components(1) + ["", "", ""]
        # Routes are HL7 table 0162 codes unless the sender names another system.
        system = V2_0162 if c[2] in ("", "HL70162") else self.cfg.code_system(c[2])
        return {"coding": [{"system": system, "code": c[0], "display": c[1]}], "text": c[1]}
