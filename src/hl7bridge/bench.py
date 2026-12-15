"""Benchmarks. Each case runs `repeats` times on fresh state; the median is reported.

1. stages     CPU cost of parse, convert and schema validation, per message type
2. intake     messages/s and ACK latency, group commit on/off, 1-64 connections,
              on two disks (see BENCHMARKS.md for why there are two)
3. delivery   drain a backlog through 1-16 worker threads, FHIR server 5 ms per request
4. steady     a steady 100 msg/s: time from receipt to delivery, p50/p99

The bridge and the FHIR server run as separate processes, as they would in use.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

from .convert import convert
from .crashtest import _env, _free_port, _kill_group, _wait_for_file
from .fhirschema import FhirSchema
from .generator import GeneratorConfig, generate
from .hl7 import Message
from .sender import send_parallel


def machine_info() -> dict:
    mem = 0
    try:
        with open("/proc/meminfo") as f:
            mem = int(f.readline().split()[1]) * 1024
    except OSError:
        pass
    cpu = platform.processor()
    try:
        with open("/proc/cpuinfo") as f:
            cpu = next(line.split(":", 1)[1].strip() for line in f if line.startswith("model name"))
    except (OSError, StopIteration):
        pass
    return {"python": platform.python_version(), "os": platform.platform(), "cpu": cpu,
            "logical_cpus": os.cpu_count(), "memory_gib": round(mem / 2**30, 1)}


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p / 100 * len(ordered)))]


# --- processes ---------------------------------------------------------------------------


def start_fhir(workdir: Path, latency_ms: float = 0.0) -> tuple[subprocess.Popen, str]:
    ready = workdir / "fhir.ready"
    ready.unlink(missing_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-m", "hl7bridge", "fhir-server", "--listen", "127.0.0.1:0",
         "--latency-ms", str(latency_ms), "--ready-file", str(ready)],
        env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    return proc, f"http://127.0.0.1:{_wait_for_file(ready, proc)}/fhir"


def start_bridge(workdir: Path, db: Path, *, fhir_url: str | None = None, workers: int = 4,
                 group_commit: bool = True) -> tuple[subprocess.Popen, int]:
    ready = workdir / "bridge.ready"
    ready.unlink(missing_ok=True)
    port = _free_port()
    cmd = [sys.executable, "-m", "hl7bridge", "run", "--listen", f"127.0.0.1:{port}", "--db", str(db),
           "--workers", str(workers), "--ready-file", str(ready)]
    if fhir_url:
        cmd += ["--fhir", fhir_url]
    if not group_commit:
        cmd.append("--no-group-commit")
    proc = subprocess.Popen(cmd, env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    _wait_for_file(ready, proc)
    return proc, port


def query(db: Path, sql: str) -> list[tuple]:
    """Run one query on a short-lived connection that is always closed.

    `with sqlite3.connect(...) as conn:` commits or rolls back at the end of the block but does
    NOT close the connection; it is closed only when the garbage collector frees it. Polling
    that way every 20 ms held about 200 MB of memory after 20,000 polls (learning guide,
    chapter 17).
    """
    conn = sqlite3.connect(db, timeout=30)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def remove_db(db: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)


def split_by_patient(messages: list[str], connections: int) -> list[list[str]]:
    streams: list[list[str]] = [[] for _ in range(connections)]
    for text in messages:
        mrn = Message.parse(text).require("PID").get(3)
        streams[zlib.crc32(mrn.encode()) % connections].append(text)
    return [s for s in streams if s]


# --- 1. stages ---------------------------------------------------------------------------


def bench_stages(messages: list[str], schema: FhirSchema) -> dict:
    by_type: dict[str, list[str]] = {}
    for text in messages:
        by_type.setdefault(Message.parse(text).type_name, []).append(text)
    for texts in by_type.values():  # warm up: each resource type's validator is built on first use
        schema.bundle_errors(convert(Message.parse(texts[0])).bundle)
    out = {}
    for type_name, texts in sorted(by_type.items()):
        texts = texts[:400]
        t0 = time.perf_counter()
        parsed = [Message.parse(t) for t in texts]
        t1 = time.perf_counter()
        bundles = [convert(m).bundle for m in parsed]
        t2 = time.perf_counter()
        for b in bundles:
            schema.bundle_errors(b)
        t3 = time.perf_counter()
        n = len(texts)
        out[type_name] = {
            "messages": n,
            "parse_us": round((t1 - t0) / n * 1e6, 1),
            "convert_us": round((t2 - t1) / n * 1e6, 1),
            "validate_us": round((t3 - t2) / n * 1e6, 1),
            "resources_per_message": round(sum(len(b["entry"]) for b in bundles) / n, 2),
        }
    return out


# --- 2. intake ---------------------------------------------------------------------------


def bench_intake(workdir: Path, disk_dir: Path, messages: list[str], connections: int, group_commit: bool) -> dict:
    db = disk_dir / "intake.db"
    remove_db(db)
    proc, port = start_bridge(workdir, db, group_commit=group_commit)
    try:
        streams = split_by_patient(messages, connections)
        t = time.perf_counter()
        stats = send_parallel("127.0.0.1", port, streams)
        seconds = time.perf_counter() - t
    finally:
        _kill_group(proc)
    stored = query(db, "SELECT COUNT(*) FROM messages")[0][0]
    remove_db(db)
    return {
        "messages_per_second": round(len(messages) / seconds),
        "ack_p50_ms": round(percentile(stats.latencies, 50) * 1e3, 2),
        "ack_p99_ms": round(percentile(stats.latencies, 99) * 1e3, 2),
        "stored": stored,
        "acks": stats.acks,
    }


# --- 3. delivery -------------------------------------------------------------------------


def fill_backlog(workdir: Path, db: Path, messages: list[str]) -> None:
    """Store messages without delivering them (the bridge runs without --fhir)."""
    remove_db(db)
    proc, port = start_bridge(workdir, db)
    try:
        send_parallel("127.0.0.1", port, split_by_patient(messages, 8))
    finally:
        _kill_group(proc)
    query(db, "PRAGMA wal_checkpoint(TRUNCATE)")


def pending(db: Path) -> int:
    return query(db, "SELECT COUNT(*) FROM messages WHERE state = 'pending'")[0][0]


def bench_delivery(workdir: Path, backlog: Path, workers: int, latency_ms: float) -> dict:
    db = workdir / "delivery.db"
    remove_db(db)
    shutil.copy(backlog, db)
    total = pending(db)
    fhir, url = start_fhir(workdir, latency_ms)
    try:
        t = time.perf_counter()
        proc, _ = start_bridge(workdir, db, fhir_url=url, workers=workers)
        started = time.perf_counter()
        try:
            while pending(db):
                time.sleep(0.02)
            seconds = time.perf_counter() - started
        finally:
            _kill_group(proc)
    finally:
        _kill_group(fhir)
    remove_db(db)
    return {"messages": total, "messages_per_second": round(total / seconds), "seconds": round(seconds, 2),
            "startup_seconds": round(started - t, 2)}


# --- 4. steady rate ----------------------------------------------------------------------


def bench_steady(workdir: Path, messages: list[str], rate: float, latency_ms: float) -> dict:
    db = workdir / "steady.db"
    remove_db(db)
    fhir, url = start_fhir(workdir, latency_ms)
    proc, port = start_bridge(workdir, db, fhir_url=url, workers=4)
    try:
        streams = split_by_patient(messages, 4)
        per_stream_interval = len(streams) / rate
        send_parallel("127.0.0.1", port, streams, pace_s=per_stream_interval)
        while pending(db):
            time.sleep(0.05)
        delays = [row[0] for row in query(db, "SELECT delivered_at - received_at FROM messages")]
    finally:
        _kill_group(proc)
        _kill_group(fhir)
    remove_db(db)
    return {
        "rate_per_second": rate,
        "messages": len(delays),
        "receipt_to_delivery_p50_ms": round(percentile(delays, 50) * 1e3, 1),
        "receipt_to_delivery_p99_ms": round(percentile(delays, 99) * 1e3, 1),
    }


# --- the suite ---------------------------------------------------------------------------


def _median_case(fn, repeats: int, key: str = "messages_per_second") -> dict:
    runs = [fn() for _ in range(repeats)]
    runs.sort(key=lambda r: r[key])
    result = dict(runs[len(runs) // 2])
    result["runs"] = [r[key] for r in runs]
    return result


def run_benchmarks(out: Path, patients: int = 1500, repeats: int = 3, disks: dict[str, Path] | None = None,
                   only: str | None = None) -> dict:
    """Run every section, or with `only` one section, updating that section in an existing file."""
    workdir = Path(tempfile.mkdtemp(prefix="hl7bench-"))
    disks = disks or {"wsl-ext4": workdir}
    messages = [e.text for e in generate(GeneratorConfig(patients=patients, seed=21))]
    schema = FhirSchema()
    if only and out.exists():
        results = json.loads(out.read_text())
    else:
        results = {"machine": machine_info(), "messages": len(messages), "repeats": repeats, "cases": {}}
    cases = results["cases"]

    def log(name: str, value: dict) -> None:
        cases[name] = value
        print(f"{name:<34} {json.dumps({k: v for k, v in value.items() if k != 'runs'})}", flush=True)

    def wanted(section: str) -> bool:
        return only is None or only == section

    if wanted("stages"):
        log("stages", bench_stages(messages, schema))

    if wanted("intake"):
        intake_messages = messages[:3000]
        for disk, path in disks.items():
            path.mkdir(parents=True, exist_ok=True)
            for group_commit in (False, True):
                for connections in (1, 8, 64):
                    name = f"intake-{disk}-{'group' if group_commit else 'single'}-{connections}"
                    log(name, _median_case(
                        lambda: bench_intake(workdir, path, intake_messages, connections, group_commit), repeats))

    if wanted("delivery"):
        backlog = workdir / "backlog.db"
        fill_backlog(workdir, backlog, messages)
        for workers in (1, 2, 4, 8, 16):
            log(f"delivery-{workers}-workers",
                _median_case(lambda: bench_delivery(workdir, backlog, workers, 5.0), repeats))

    if wanted("steady"):
        log("steady-100-per-second", _median_case(lambda: bench_steady(workdir, messages[:2000], 100.0, 5.0),
                                                  repeats, key="receipt_to_delivery_p50_ms"))

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2) + "\n")
    shutil.rmtree(workdir, ignore_errors=True)
    return results
