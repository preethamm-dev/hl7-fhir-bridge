# FHIR R4 JSON Schema

`fhir.schema.json.zip` is the official JSON Schema for FHIR R4 (4.0.1), published by HL7 with the
specification, stored here unmodified.

| | |
|---|---|
| Source | https://hl7.org/fhir/R4/fhir.schema.json.zip |
| SHA-256 | `75e5560da3cf503895a44c8ca7af17a83b4cca6c2cb5ba1883d2aec0d1cb5ac6` |
| Licence | The FHIR specification is published under Creative Commons "No Rights Reserved" (CC0): https://hl7.org/fhir/R4/license.html |

It is kept in the repository, rather than downloaded at run time, so tests and CI never depend on
hl7.org being reachable, and so the exact version that validated the output is on record.
`src/hl7bridge/fhirschema.py` loads it straight from the zip.
