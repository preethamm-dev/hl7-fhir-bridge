"""Hand-written sample messages for one outpatient visit, built by field number."""

from hl7bridge.hl7 import make_segment as seg

PID = seg("PID", {1: "1", 3: "CH0001234^^^CITYHOSP^MR", 5: "Kumar^Ravi^S^^Mr.", 7: "19850312", 8: "M",
                  11: "12 Anna Salai^Teynampet^Chennai^TN^600018^IND^H", 13: "9876543210^PRN^CP"})
PV1 = seg("PV1", {1: "1", 2: "O", 3: "OPD-GEN^R4^^CITYHOSP", 7: "D1001^Iyer^Lakshmi^^^Dr.", 10: "GEN",
                  19: "V000777", 44: "20261215093000"})
DOCTOR = "D1001^Iyer^Lakshmi^^^Dr."


def msh(msg_type: str, control_id: str, app: str = "HIMS", version: str = "2.5") -> str:
    return seg("MSH", {3: app, 4: "CITYHOSP", 5: "BRIDGE", 6: "CITYHOSP", 7: "20261215093000",
                       9: msg_type, 10: control_id, 11: "P", 12: version})


def message(*segments: str) -> str:
    return "\r".join(segments) + "\r"


def adt(trigger: str = "A04", control_id: str = "MSG0001", pid: str = PID, pv1: str = PV1) -> str:
    return message(msh(f"ADT^{trigger}^ADT_A01", control_id), seg("EVN", {1: trigger, 2: "20261215093000"}), pid, pv1)


def orm(control_id: str = "MSG0002") -> str:
    return message(
        msh("ORM^O01^ORM_O01", control_id), PID, PV1,
        seg("ORC", {1: "NW", 2: "ORD000101", 9: "20261215094500", 12: DOCTOR}),
        seg("OBR", {1: "1", 2: "ORD000101", 4: "4548-4^Hemoglobin A1c^LN", 27: "^^^^^S"}),
        seg("ORC", {1: "NW", 2: "ORD000102", 9: "20261215094500", 12: DOCTOR}),
        seg("OBR", {1: "2", 2: "ORD000102", 4: "1558-6^Fasting glucose^LN"}),
    )


def oru(control_id: str = "LAB0001", status: str = "F", a1c: str = "7.8") -> str:
    return message(
        msh("ORU^R01^ORU_R01", control_id, app="LIS"), PID, PV1,
        seg("ORC", {1: "RE", 2: "ORD000101", 3: "LAB778"}),
        seg("OBR", {1: "1", 2: "ORD000101", 3: "LAB778", 4: "4548-4^Hemoglobin A1c^LN", 7: "20261215100000",
                    22: "20261215121000", 25: status}),
        seg("OBX", {1: "1", 2: "NM", 3: "4548-4^Hemoglobin A1c^LN", 5: a1c, 6: "%^%^UCUM", 7: "4.0-5.6", 8: "H",
                    11: status}),
        seg("OBX", {1: "2", 2: "SN", 3: "1558-6^Fasting glucose^LN", 5: ">^400", 6: "mg/dL^mg/dL^UCUM",
                    7: "70-100", 8: "HH", 11: status}),
        seg("OBX", {1: "3", 2: "ST", 3: "8251-1^Comment^LN", 5: "Sample slightly haemolysed", 11: status}),
    )


def rde(control_id: str = "RX0001", order_control: str = "NW") -> str:
    return message(
        msh("RDE^O11^RDE_O11", control_id), PID, PV1,
        seg("ORC", {1: order_control, 2: "RX000501", 9: "20261215123000", 12: DOCTOR}),
        seg("RXE", {1: "1^BID", 2: "MET500^Metformin 500 mg tablet^CITYFORM", 3: "500", 5: "mg^mg", 6: "TAB",
                    7: "^Twice a day after food", 10: "60", 11: "TAB^tablet", 12: "2"}),
        seg("RXR", {1: "PO^Oral^HL70162"}),
    )
