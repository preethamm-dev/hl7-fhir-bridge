"""Command line: hl7bridge <command> ... (python -m hl7bridge --help)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
import zlib
from pathlib import Path

from .bridge import Bridge, BridgeConfig
from .convert import MappingError, convert
from .delivery import RetryPolicy
from .fhirschema import FhirSchema
from .fhirserver import FhirHttpServer, Faults
from .generator import GeneratorConfig, generate, read, write
from .hl7 import HL7Error, Message
from .intake import IntakeConfig
from .sender import send_parallel
from .store import MessageStore


def _host_port(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    return host or "127.0.0.1", int(port)


def cmd_run(args) -> int:
    host, port = _host_port(args.listen)
    config = BridgeConfig(
        db_path=Path(args.db),
        fhir_url=args.fhir,
        host=host,
        port=port,
        workers=args.workers,
        intake=IntakeConfig(group_commit=not args.no_group_commit),
        retry=RetryPolicy(max_attempts=args.max_attempts, base_delay=args.base_delay, max_delay=args.max_delay),
    )
    asyncio.run(Bridge(config).run_until_signalled(Path(args.ready_file) if args.ready_file else None))
    return 0


def cmd_fhir_server(args) -> int:
    host, port = _host_port(args.listen)
    faults = Faults(args.error_rate, args.lost_response_rate, args.latency_ms, args.seed)
    server = FhirHttpServer((host, port), faults=faults)
    print(f"FHIR server on {server.url}", flush=True)
    if args.ready_file:
        Path(args.ready_file).write_text(f"{server.server_address[1]}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_generate(args) -> int:
    events = generate(GeneratorConfig(patients=args.patients, seed=args.seed))
    write(events, Path(args.out))
    types: dict[str, int] = {}
    for e in events:
        t = Message.parse(e.text).type_name
        types[t] = types.get(t, 0) + 1
    print(json.dumps({"messages": len(events), "patients": args.patients, "types": dict(sorted(types.items()))}))
    return 0


def cmd_send(args) -> int:
    host, port = _host_port(args.to)
    messages = read(Path(args.file))
    streams: list[list[str]] = [[] for _ in range(args.connections)]
    for text in messages:
        # All of one patient's messages go on one connection, so they arrive in order.
        mrn = Message.parse(text).require("PID").get(3)
        streams[zlib.crc32(mrn.encode()) % args.connections].append(text)
    stats = send_parallel(host, port, [s for s in streams if s])
    print(json.dumps({"sent": stats.sent, "acks": stats.acks, "resends": stats.resends}))
    return 0 if set(stats.acks) <= {"AA"} else 1


def cmd_convert(args) -> int:
    schema = FhirSchema()
    text = Path(args.file).read_text(encoding="utf-8")
    try:
        bundle = convert(Message.parse(text)).bundle
    except (HL7Error, MappingError) as exc:
        print(f"cannot convert: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(bundle, indent=2, ensure_ascii=False))
    errors = schema.bundle_errors(bundle)
    for error in errors:
        print(f"schema: {error}", file=sys.stderr)
    return 1 if errors else 0


def cmd_status(args) -> int:
    store = MessageStore(args.db, durable=False)
    print(json.dumps(store.counts()))
    return 0


def cmd_dlq(args) -> int:
    store = MessageStore(args.db, durable=False)
    if args.action == "list":
        for seq, sender, control_id, msg_type, attempts, error in store.dead_letters(args.limit):
            print(f"{seq}\t{sender}\t{control_id}\t{msg_type}\tattempts={attempts}\t{error}")
    else:
        print(f"requeued {store.requeue([int(s) for s in args.seq] or None)}")
    return 0


def cmd_crash_test(args) -> int:
    from .crashtest import CrashTestConfig, run_crash_test

    config = CrashTestConfig(
        workdir=Path(args.workdir),
        patients=args.patients,
        kills=args.kills,
        seed=args.seed,
        workers=tuple(int(w) for w in args.workers.split(",")),
        error_rate=args.error_rate,
        lost_response_rate=args.lost_response_rate,
    )
    report = run_crash_test(config)
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n")
    return 0 if report["ok"] else 1


def cmd_bench(args) -> int:
    from .bench import run_benchmarks

    disks = {"wsl-ext4": Path(tempfile.mkdtemp(prefix="hl7disk-"))}
    for spec in args.disk:
        name, _, path = spec.partition("=")
        disks[name] = Path(path)
    results = run_benchmarks(Path(args.out), patients=args.patients, repeats=args.repeats, disks=disks,
                             only=args.only)
    return 0 if results else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hl7bridge", description="HL7 v2 to FHIR R4 integration engine")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("run", help="run the bridge: MLLP in, FHIR out")
    s.add_argument("--listen", default="127.0.0.1:2575")
    s.add_argument("--fhir", help="FHIR base URL; without it, messages are stored but not delivered")
    s.add_argument("--db", default="data/bridge.db")
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--no-group-commit", action="store_true")
    s.add_argument("--max-attempts", type=int, default=10)
    s.add_argument("--base-delay", type=float, default=0.5)
    s.add_argument("--max-delay", type=float, default=60.0)
    s.add_argument("--ready-file", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("fhir-server", help="run the small in-memory FHIR server")
    s.add_argument("--listen", default="127.0.0.1:8080")
    s.add_argument("--error-rate", type=float, default=0.0)
    s.add_argument("--lost-response-rate", type=float, default=0.0)
    s.add_argument("--latency-ms", type=float, default=0.0)
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--ready-file", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_fhir_server)

    s = sub.add_parser("generate", help="generate synthetic OPD messages")
    s.add_argument("--patients", type=int, default=1000)
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--out", default="data/messages.hl7")
    s.set_defaults(fn=cmd_generate)

    s = sub.add_parser("send", help="send a message file over MLLP")
    s.add_argument("--to", default="127.0.0.1:2575")
    s.add_argument("--file", default="data/messages.hl7")
    s.add_argument("--connections", type=int, default=4)
    s.set_defaults(fn=cmd_send)

    s = sub.add_parser("convert", help="convert one HL7 message file and print the FHIR Bundle")
    s.add_argument("file")
    s.set_defaults(fn=cmd_convert)

    s = sub.add_parser("status", help="message counts by state")
    s.add_argument("--db", default="data/bridge.db")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("dlq", help="list or requeue dead letters")
    s.add_argument("action", choices=["list", "requeue"])
    s.add_argument("seq", nargs="*", help="requeue only these (default: all)")
    s.add_argument("--db", default="data/bridge.db")
    s.add_argument("--limit", type=int, default=100)
    s.set_defaults(fn=cmd_dlq)

    s = sub.add_parser("crash-test", help="kill -9 the bridge repeatedly and verify nothing is lost")
    s.add_argument("--workdir", default="/tmp/hl7bridge-crash")
    s.add_argument("--patients", type=int, default=2000)
    s.add_argument("--kills", type=int, default=10)
    s.add_argument("--seed", type=int, default=11)
    s.add_argument("--workers", default="4,2,3")
    s.add_argument("--error-rate", type=float, default=0.05)
    s.add_argument("--lost-response-rate", type=float, default=0.02)
    s.add_argument("--out")
    s.set_defaults(fn=cmd_crash_test)

    s = sub.add_parser("bench", help="run the benchmark suite")
    s.add_argument("--out", default="results/benchmarks.json")
    s.add_argument("--patients", type=int, default=1500)
    s.add_argument("--repeats", type=int, default=3)
    s.add_argument("--disk", action="append", default=[], metavar="NAME=DIR",
                   help="also measure intake with the database in DIR (repeatable)")
    s.add_argument("--only", choices=["stages", "intake", "delivery", "steady"],
                   help="run one section and update it in the existing results file")
    s.set_defaults(fn=cmd_bench)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return args.fn(args)
