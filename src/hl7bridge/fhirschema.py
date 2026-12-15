"""Validate FHIR resources against the official FHIR R4 JSON Schema.

The schema (``schema/fhir.schema.json.zip``) is published by HL7 with the R4
specification, unmodified here. It is the independent judge of the converter's
output: a typo in a field name, a code outside its value set (``"gender":
"man"``), a malformed date or an id with a space all fail.

JSON Schema can't express everything in the FHIR specification. It does not
check FHIRPath invariants (rules such as "a reference range needs low, high or
text"), terminology beyond fixed enums, or most cardinality. Tests in this
project cover the rules the converter relies on; the full HL7 validator (a Java
tool) is out of scope. See ADR 0004.

Two changes make validation fast enough to run on every message, without
changing what is checked:

* The root schema validates "any resource" with a ``oneOf`` over all 145
  resource types, which means trying every one of them. Each resource is
  validated against its own definition instead.
* Every field refers to its type with ``$ref`` (``"#/definitions/string"``),
  and resolving a ``$ref`` costs more than the check it leads to. Primitive
  types (string, code, dateTime...) contain no references of their own, so
  their definitions are copied in place of the ``$ref``. Complex types stay
  references, because some are recursive (an Extension can contain Extensions).
"""

from __future__ import annotations

import json
import zipfile
from functools import cached_property
from pathlib import Path
from typing import Any

import jsonschema

DEFAULT_SCHEMA = Path(__file__).resolve().parents[2] / "schema" / "fhir.schema.json.zip"


class FhirSchema:
    def __init__(self, path: Path | str = DEFAULT_SCHEMA) -> None:
        self.path = Path(path)
        self._validators: dict[str, jsonschema.Draft6Validator] = {}

    @cached_property
    def _root(self) -> dict:
        with zipfile.ZipFile(self.path) as zf:
            doc = json.loads(zf.read("fhir.schema.json"))
        # Keep the definitions; drop the "any resource" oneOf, which is replaced by a $ref per type.
        root = {k: v for k, v in doc.items() if k not in ("oneOf", "discriminator")}
        definitions = root["definitions"]
        leaves = {name: d for name, d in definitions.items() if not _has_ref(d)}
        root["definitions"] = {name: _inline(d, leaves) for name, d in definitions.items()}
        return root

    @cached_property
    def resource_types(self) -> frozenset[str]:
        definitions = self._root["definitions"]
        return frozenset(name for name, d in definitions.items() if "resourceType" in d.get("properties", {}))

    def _validator(self, resource_type: str) -> jsonschema.Draft6Validator:
        validator = self._validators.get(resource_type)
        if validator is None:
            if resource_type not in self._root["definitions"]:
                raise KeyError(f"unknown resource type {resource_type!r}")
            schema = dict(self._root, **{"$ref": f"#/definitions/{resource_type}"})
            validator = self._validators[resource_type] = jsonschema.Draft6Validator(schema)
        return validator

    def resource_errors(self, resource: dict, where: str = "") -> list[str]:
        rtype = resource.get("resourceType")
        if not isinstance(rtype, str) or rtype not in self.resource_types:
            return [f"{where or '/'}: unknown resourceType {rtype!r}"]
        errors = []
        for err in self._validator(rtype).iter_errors(resource):
            path = "/".join(str(p) for p in err.absolute_path)
            errors.append(f"{where}{rtype}/{path}: {err.message}")
        return sorted(errors)

    def bundle_errors(self, bundle: dict) -> list[str]:
        """Errors in a Bundle: its own structure, then each entry's resource on its own."""
        shell = dict(bundle, entry=[{k: v for k, v in e.items() if k != "resource"} for e in bundle.get("entry", [])])
        errors = self.resource_errors(shell)
        for i, entry in enumerate(bundle.get("entry", [])):
            if "resource" in entry:
                errors += self.resource_errors(entry["resource"], f"entry[{i}].")
        return errors


def _has_ref(node: Any) -> bool:
    if isinstance(node, dict):
        return "$ref" in node or any(_has_ref(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_ref(v) for v in node)
    return False


def _inline(node: Any, leaves: dict[str, dict]) -> Any:
    """Replace each {"$ref": "#/definitions/<primitive>"} with the primitive's own schema."""
    if isinstance(node, dict):
        ref = node.get("$ref", "")
        name = ref.removeprefix("#/definitions/")
        if name in leaves:
            return {**leaves[name], **{k: v for k, v in node.items() if k != "$ref"}}
        return {k: _inline(v, leaves) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline(v, leaves) for v in node]
    return node
