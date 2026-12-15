"""The crash test: kill -9 the bridge again and again under load, then check nothing went wrong.

Setup:

* a FHIR server process that also misbehaves: it fails some requests with 503
  and, for others, applies the Bundle and then drops the connection without
  answering (so the bridge must retry something that already succeeded);
* the bridge process, killed with SIGKILL at random moments, and restarted
  each time with a different number of delivery workers;
* senders that behave like hospital systems: one message at a time per
  connection, resending until they get an ACK.

At the end, three things must hold:

1. every generated message is in the bridge's store exactly once
   (an acknowledged message was never lost, a resent one never stored twice);
2. every message was delivered, none dead-lettered;
3. the FHIR server's data equals the reference answer (``verify.py``):
   no resource missing, none duplicated, none different.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path

from .generator import GeneratorConfig, generate
from .hl7 import Message
from .sender import send_parallel
from .store import MessageStore
from .verify import compare, expected_state

SRC = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class CrashTestConfig:
    workdir: Path
    patients: int = 2_000
    kills: int = 10
    seed: int = 11
    workers: tuple[int, ...] = (4, 2, 3)
    connections: int = 8
    error_rate: float = 0.05
    lost_response_rate: float = 0.02
    kill_window_s: tuple[float, float] = (0.3, 1.5)
    timeout_s: float = 600.0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _wait_for_file(path: Path, proc: subprocess.Popen, timeout: float = 30.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        if proc.poll() is not None:
            raise RuntimeError(f"process exited with {proc.returncode} before it was ready")
        time.sleep(0.02)
    raise TimeoutError(f"{path} did not appear")


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


class _BridgeProcess:
    def __init__(self, cfg: CrashTestConfig, fhir_url: str, port: int) -> None:
        self.cfg = cfg
        self.fhir_url = fhir_url
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.launches = 0

    def start(self, workers: int) -> None:
        ready = self.cfg.workdir / "bridge.ready"
        ready.unlink(missing_ok=True)
        cmd = [sys.executable, "-m", "hl7bridge", "run", "--listen", f"127.0.0.1:{self.port}",
               "--fhir", self.fhir_url, "--db", str(self.cfg.workdir / "bridge.db"), "--workers", str(workers),
               "--base-delay", "0.05", "--max-delay", "1", "--max-attempts", "50", "--ready-file", str(ready)]
        with open(self.cfg.workdir / "bridge.log", "a") as log:  # the child keeps its own copy
            self.proc = subprocess.Popen(cmd, env=_env(), stdout=log, stderr=subprocess.STDOUT,
                                         start_new_session=True)
        _wait_for_file(ready, self.proc)
        self.launches += 1

    def kill(self) -> bool:
        """SIGKILL the whole process group. Returns whether it was still running."""
        if self.proc is None:
            return False
        alive = self.proc.poll() is None
        _kill_group(self.proc)
        return alive

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                _kill_group(self.proc)


def _get_json(url: str):
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def run_crash_test(cfg: CrashTestConfig) -> dict:
    shutil.rmtree(cfg.workdir, ignore_errors=True)
    cfg.workdir.mkdir(parents=True)
    rng = random.Random(cfg.seed)
    started = time.monotonic()

    events = generate(GeneratorConfig(patients=cfg.patients, seed=cfg.seed))
    messages = [e.text for e in events]
    streams: list[list[str]] = [[] for _ in range(cfg.connections)]
    for e in events:  # one patient's messages share a connection, so they arrive in order
        streams[zlib.crc32(e.mrn.encode()) % cfg.connections].append(e.text)

    fhir_ready = cfg.workdir / "fhir.ready"
    fhir = subprocess.Popen(
        [sys.executable, "-m", "hl7bridge", "fhir-server", "--listen", "127.0.0.1:0",
         "--error-rate", str(cfg.error_rate), "--lost-response-rate", str(cfg.lost_response_rate),
         "--seed", str(cfg.seed), "--ready-file", str(fhir_ready)],
        env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    bridge = _BridgeProcess(cfg, "", _free_port())
    try:
        fhir_url = f"http://127.0.0.1:{_wait_for_file(fhir_ready, fhir)}/fhir"
        bridge.fhir_url = fhir_url
        bridge.start(cfg.workers[0])

        send_error: list[BaseException] = []
        sender_stats = {}

        def send() -> None:
            try:
                sender_stats["stats"] = send_parallel("127.0.0.1", bridge.port, streams, timeout=5.0,
                                                      give_up_after=cfg.timeout_s)
            except BaseException as exc:  # noqa: BLE001
                send_error.append(exc)

        sender = threading.Thread(target=send, daemon=True)
        sender.start()

        landed = 0
        timeline = []
        for k in range(cfg.kills):
            time.sleep(rng.uniform(*cfg.kill_window_s))
            phase = "sending" if sender.is_alive() else "delivering"
            if bridge.kill():
                landed += 1
            workers = cfg.workers[(k + 1) % len(cfg.workers)]
            bridge.start(workers)
            timeline.append({"kill": k + 1, "during": phase, "restarted_with_workers": workers})

        sender.join(cfg.timeout_s)
        if send_error:
            raise send_error[0]
        stats = sender_stats["stats"]

        store = MessageStore(cfg.workdir / "bridge.db", durable=False)
        deadline = time.monotonic() + cfg.timeout_s
        while store.counts()["pending"] and time.monotonic() < deadline:
            time.sleep(0.1)
        counts = store.counts()
        stored_ids = store.control_ids()
        store.close()
        bridge.stop()

        generated_ids = set()
        for text in messages:
            msg = Message.parse(text)
            generated_ids.add((msg.sender, msg.control_id))
        server = _get_json(f"{fhir_url}/_admin/counts")
        comparison = compare(expected_state(messages), _get_json(f"{fhir_url}/_admin/state"))

        ok = (
            landed == cfg.kills
            and stored_ids == generated_ids
            and counts["delivered"] == len(messages)
            and counts["dead"] == 0
            and comparison.ok
        )
        return {
            "ok": ok,
            "patients": cfg.patients,
            "messages": len(messages),
            "kills": landed,
            "kill_timeline": timeline,
            "sender": {"acks": stats.acks, "resends_after_no_ack": stats.resends},
            "store": counts,
            "messages_lost": len(generated_ids - stored_ids),
            "every_message_stored_exactly_once": stored_ids == generated_ids
            and sum(counts[s] for s in ("pending", "delivered", "dead")) == len(messages),
            "fhir_server": {
                "transactions_applied": server["transactions"],
                "repeat_deliveries": server["transactions"] - len(messages),
                "resources": server["counts"],
                "injected_error_rate": cfg.error_rate,
                "injected_lost_response_rate": cfg.lost_response_rate,
            },
            "comparison_with_reference": comparison.as_dict(),
            "seconds": round(time.monotonic() - started, 1),
        }
    finally:
        bridge.kill()
        _kill_group(fhir)
