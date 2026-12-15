"""A small FHIR server for tests, benchmarks and the demo.

It implements only what the bridge uses, following the FHIR R4 rules for those
parts:

* ``POST /fhir`` with a transaction Bundle, applied all-or-nothing;
* conditional update (``PUT Patient?identifier=system|value``) and
  conditional create (``POST`` + ``ifNoneExist``);
* ``urn:uuid:`` references between entries of one Bundle, rewritten to the
  server's ids;
* reads: ``GET /fhir/Patient/1``, ``GET /fhir/Patient?identifier=system|value``.

It is a stand-in, not a product: data lives in memory. Any FHIR R4 server that
supports transactions with conditional references can take its place (for
example HAPI FHIR); nothing in the bridge depends on this one.

It can also misbehave on purpose (``Faults``) to exercise the bridge's retries:
answer 503, delay answers, or apply a Bundle and then drop the connection
without answering, which is the case that makes idempotent delivery necessary.
"""

from __future__ import annotations

import itertools
import json
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class FhirError(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status
        self.text = text


def operation_outcome(text: str, code: str = "processing") -> dict:
    return {"resourceType": "OperationOutcome", "issue": [{"severity": "error", "code": code, "diagnostics": text}]}


@dataclass
class Stored:
    id: str
    version: int
    resource: dict


class FhirStore:
    """Resources in memory, with an index from business identifiers to ids. Thread-safe."""

    def __init__(self) -> None:
        self.resources: dict[tuple[str, str], Stored] = {}
        self.by_identifier: dict[tuple[str, str, str], set[str]] = {}
        self.lock = threading.Lock()
        self._ids = itertools.count(1)
        self.transactions = 0
        self.writes = 0

    # --- searching ---

    def find(self, rtype: str, query: str) -> list[str]:
        """Ids matching ``identifier=system|value``, the only search parameter supported."""
        params = parse_qs(query, keep_blank_values=True)
        if set(params) != {"identifier"} or len(params["identifier"]) != 1:
            raise FhirError(400, f"unsupported search {query!r}: only identifier=system|value")
        system, sep, value = params["identifier"][0].partition("|")
        if not sep:
            raise FhirError(400, "identifier searches need system|value")
        return sorted(self.by_identifier.get((rtype, system, value), set()))

    # --- the transaction ---

    def transaction(self, bundle: dict) -> dict:
        if bundle.get("resourceType") != "Bundle" or bundle.get("type") != "transaction":
            raise FhirError(400, "expected a Bundle of type transaction")
        entries = bundle.get("entry", [])
        with self.lock:
            plan = [self._plan(i, e) for i, e in enumerate(entries)]  # nothing is changed yet
            ids = {e.get("fullUrl"): f"{p['type']}/{p['id']}" for e, p in zip(entries, plan) if e.get("fullUrl")}
            resources = [_rewrite_references(e["resource"], ids) for e in entries]
            for i, resource in enumerate(resources):
                dangling = _urn_references(resource)
                if dangling:
                    raise FhirError(400, f"entry {i}: reference {dangling[0]} is not in the Bundle")
            results = [self._apply(step, resource) for step, resource in zip(plan, resources)]
            self.transactions += 1
        return {"resourceType": "Bundle", "type": "transaction-response", "entry": results}

    def _plan(self, i: int, entry: dict) -> dict:
        request = entry.get("request", {})
        resource = entry.get("resource")
        method = request.get("method")
        url = request.get("url", "")
        if not isinstance(resource, dict) or "resourceType" not in resource:
            raise FhirError(400, f"entry {i}: a resource is required")
        rtype = resource["resourceType"]
        path, _, query = url.partition("?")
        if path != rtype:
            raise FhirError(400, f"entry {i}: url {url!r} does not match {rtype}")
        if method == "PUT" and query:  # conditional update
            matches = self.find(rtype, query)
            if len(matches) > 1:
                raise FhirError(412, f"entry {i}: {len(matches)} resources match {query}")
            if matches:
                return {"type": rtype, "id": matches[0], "action": "update"}
            return {"type": rtype, "id": str(next(self._ids)), "action": "create"}
        if method == "POST":
            if_none_exist = request.get("ifNoneExist")
            if if_none_exist:  # conditional create
                matches = self.find(rtype, if_none_exist)
                if len(matches) > 1:
                    raise FhirError(412, f"entry {i}: {len(matches)} resources match {if_none_exist}")
                if matches:
                    return {"type": rtype, "id": matches[0], "action": "none"}
            return {"type": rtype, "id": str(next(self._ids)), "action": "create"}
        raise FhirError(400, f"entry {i}: unsupported request {method} {url}")

    def _apply(self, step: dict, resource: dict) -> dict:
        rtype, rid, action = step["type"], step["id"], step["action"]
        key = (rtype, rid)
        if action == "none":
            current = self.resources[key]
            return {"response": {"status": "200 OK", "location": f"{rtype}/{rid}/_history/{current.version}"}}
        previous = self.resources.get(key)
        if previous is not None:
            self._unindex(rtype, rid, previous.resource)
        version = previous.version + 1 if previous else 1
        stored = dict(resource, id=rid)
        stored["meta"] = {"versionId": str(version), "lastUpdated": datetime.now(UTC).isoformat(timespec="milliseconds")}
        self.resources[key] = Stored(rid, version, stored)
        for ident in resource.get("identifier", []):
            self.by_identifier.setdefault((rtype, ident.get("system", ""), ident.get("value", "")), set()).add(rid)
        self.writes += 1
        status = "200 OK" if previous else "201 Created"
        return {"response": {"status": status, "location": f"{rtype}/{rid}/_history/{version}"}}

    def _unindex(self, rtype: str, rid: str, resource: dict) -> None:
        for ident in resource.get("identifier", []):
            ids = self.by_identifier.get((rtype, ident.get("system", ""), ident.get("value", "")))
            if ids:
                ids.discard(rid)

    # --- checking results ---

    def counts(self) -> dict[str, int]:
        with self.lock:
            out: dict[str, int] = {}
            for rtype, _ in self.resources:
                out[rtype] = out.get(rtype, 0) + 1
            return dict(sorted(out.items()))

    def canonical_state(self) -> dict[str, dict]:
        """Every resource keyed by its first business identifier, with server ids and
        version data removed and references written as identifiers. Two servers that
        received the same data in any interleaving, with any number of duplicate
        deliveries, have equal canonical states."""
        with self.lock:
            keys = {}
            for (rtype, rid), stored in self.resources.items():
                ident = stored.resource.get("identifier", [{}])[0]
                keys[f"{rtype}/{rid}"] = f"{rtype}|{ident.get('system')}|{ident.get('value')}"
            state: dict[str, dict] = {}
            for (rtype, rid), stored in self.resources.items():
                key = keys[f"{rtype}/{rid}"]
                if key in state:
                    raise AssertionError(f"two resources share the identifier {key}")
                body = {k: v for k, v in stored.resource.items() if k not in ("id", "meta")}
                state[key] = _rewrite_references(body, keys)
            return state


def _urn_references(value) -> list[str]:
    if isinstance(value, dict):
        found = [value["reference"]] if str(value.get("reference", "")).startswith("urn:") else []
        return found + [r for v in value.values() if isinstance(v, dict | list) for r in _urn_references(v)]
    if isinstance(value, list):
        return [r for v in value for r in _urn_references(v)]
    return []


def _rewrite_references(value, mapping: dict[str, str]):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k == "reference" and isinstance(v, str) and v in mapping:
                out[k] = mapping[v]
            else:
                out[k] = _rewrite_references(v, mapping)
        return out
    if isinstance(value, list):
        return [_rewrite_references(v, mapping) for v in value]
    return value


# --- HTTP -------------------------------------------------------------------------------


@dataclass
class Faults:
    error_rate: float = 0.0  # answer 503 without applying anything
    lost_response_rate: float = 0.0  # apply the Bundle, then close the connection without answering
    latency_ms: float = 0.0  # added to every transaction
    seed: int = 1
    rng: random.Random = field(init=False, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)

    def roll(self, rate: float) -> bool:
        if rate <= 0:
            return False
        with self.lock:
            return self.rng.random() < rate


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive
    # http.server writes the headers and the body as two small TCP sends. With Nagle's
    # algorithm on, the second send waits until the client acknowledges the first, and
    # the client delays that ACK by up to 40 ms: every response took ~40 ms. TCP_NODELAY
    # sends both immediately. (Measured: one delivery worker went from 23 to
    # about 1,360 messages/s.)
    disable_nagle_algorithm = True
    server: FhirHttpServer

    def log_message(self, format, *args) -> None:  # noqa: A002 - quiet by default
        pass

    def _send(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/fhir+json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _route(self) -> tuple[str, str]:
        parts = urlsplit(self.path)
        base = self.server.base_path
        if not parts.path.startswith(base):
            raise FhirError(404, f"unknown path {parts.path}")
        return parts.path[len(base):].strip("/"), parts.query

    def do_POST(self) -> None:  # noqa: N802 - the name http.server expects
        # Read the body before anything can fail: on a keep-alive connection, unread body
        # bytes would be taken for the start of the next request.
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            path, _ = self._route()
            faults = self.server.faults
            if faults.latency_ms:
                time.sleep(faults.latency_ms / 1000)
            if path != "":
                raise FhirError(404, "only transaction Bundles are accepted, at the base URL")
            if faults.roll(faults.error_rate):
                raise FhirError(503, "injected fault: service unavailable")
            try:
                bundle = json.loads(body)
            except ValueError as exc:
                raise FhirError(400, f"invalid JSON: {exc}") from None
            response = self.server.store.transaction(bundle)
            if faults.roll(faults.lost_response_rate):
                self.close_connection = True  # applied, but the client never hears about it
                return
            self._send(200, response)
        except FhirError as exc:
            self._send(exc.status, operation_outcome(exc.text))

    def do_GET(self) -> None:  # noqa: N802
        store = self.server.store
        try:
            path, query = self._route()
            if path == "metadata":
                self._send(200, {"resourceType": "CapabilityStatement", "status": "active", "kind": "instance",
                                 "fhirVersion": "4.0.1", "format": ["json"]})
            elif path == "_admin/counts":
                self._send(200, {"counts": store.counts(), "transactions": store.transactions, "writes": store.writes})
            elif path == "_admin/state":
                self._send(200, store.canonical_state())
            elif "/" in path:
                rtype, rid = path.split("/", 1)
                with store.lock:
                    stored = store.resources.get((rtype, rid))
                if stored is None:
                    raise FhirError(404, f"{path} not found")
                self._send(200, stored.resource)
            elif path:
                with store.lock:
                    found = [store.resources[(path, rid)].resource for rid in store.find(path, query)]
                self._send(200, {"resourceType": "Bundle", "type": "searchset", "total": len(found),
                                 "entry": [{"resource": r} for r in found]})
            else:
                raise FhirError(404, "nothing here")
        except FhirError as exc:
            self._send(exc.status, operation_outcome(exc.text))


class FhirHttpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], base_path: str = "/fhir", faults: Faults | None = None) -> None:
        super().__init__(address, _Handler)
        self.base_path = "/" + base_path.strip("/")
        self.store = FhirStore()
        self.faults = faults or Faults()

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}{self.base_path}"


def start_in_thread(port: int = 0, faults: Faults | None = None) -> FhirHttpServer:
    server = FhirHttpServer(("127.0.0.1", port), faults=faults)
    threading.Thread(target=server.serve_forever, name="fhir-server", daemon=True).start()
    return server

