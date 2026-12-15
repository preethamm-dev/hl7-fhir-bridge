"""Send a FHIR transaction Bundle to a FHIR server, and classify what happened.

The classification decides the message's fate:

    ok          2xx                                   -> delivered
    transient   timeout, connection error, 408, 425,  -> retry later
                429, 500, 502, 503, 504
    permanent   any other 4xx or 5xx                  -> dead-letter queue

A timeout is the tricky case: the server may have applied the Bundle and only
the response was lost. Retrying is still right, because every entry in the
Bundle is a conditional request keyed by a business identifier, so applying it
twice gives the same result as applying it once.
"""

from __future__ import annotations

import http.client
import json
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}


@dataclass(frozen=True)
class SendResult:
    ok: bool
    permanent: bool = False
    status: int | None = None
    error: str = ""
    retry_after: float | None = None  # seconds, when the server said how long to wait


class FhirClient:
    """One keep-alive HTTP connection. Not thread-safe: each delivery worker has its own."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https"):
            raise ValueError(f"unsupported FHIR base URL {base_url!r}")
        self.scheme = parts.scheme
        self.host = parts.hostname or "localhost"
        self.port = parts.port
        self.path = parts.path.rstrip("/") or "/"
        self.timeout = timeout
        self._conn: http.client.HTTPConnection | None = None

    def _connection(self) -> http.client.HTTPConnection:
        if self._conn is None:
            cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
            self._conn = cls(self.host, self.port, timeout=self.timeout)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def send_transaction(self, bundle_json: str) -> SendResult:
        body = bundle_json.encode("utf-8")
        headers = {"Content-Type": "application/fhir+json", "Accept": "application/fhir+json"}
        try:
            conn = self._connection()
            conn.request("POST", self.path, body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
        except (OSError, http.client.HTTPException) as exc:
            # Includes timeouts, refused and reset connections, and a server that closed
            # the connection without answering. Start a fresh connection next time.
            self.close()
            kind = "timeout" if isinstance(exc, socket.timeout | TimeoutError) else type(exc).__name__
            return SendResult(ok=False, error=f"{kind}: {exc}".rstrip(": "))

        status = response.status
        if response.will_close:
            self.close()
        if 200 <= status < 300:
            return SendResult(ok=True, status=status)
        detail = _outcome_text(payload) or response.reason
        error = f"HTTP {status}: {detail}"[:500]
        if status in TRANSIENT_STATUS:
            return SendResult(ok=False, status=status, error=error, retry_after=_retry_after(response))
        return SendResult(ok=False, permanent=True, status=status, error=error)


def _retry_after(response: http.client.HTTPResponse) -> float | None:
    value = response.getheader("Retry-After")
    if value and value.strip().isdigit():
        return float(value)
    return None  # the HTTP-date form is rare for APIs; the normal backoff applies


def _outcome_text(payload: bytes) -> str:
    """The first issue of an OperationOutcome, which is how FHIR servers explain errors."""
    try:
        doc = json.loads(payload)
        issue = doc["issue"][0]
        return issue.get("diagnostics") or issue.get("details", {}).get("text", "")
    except (ValueError, KeyError, IndexError, TypeError):
        return " ".join(payload[:300].decode("utf-8", "replace").split())
