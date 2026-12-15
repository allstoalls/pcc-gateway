"""Compare prebuilt Web Frameworks servers on macOS under the PCC tree guard."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from benchmarks.http_compare import free_port
from benchmarks.web_frameworks import ROUTES, UPSTREAM_REV, digest
from benchmarks.web_frameworks_macos import parse_cpu_time
from benchmarks.web_frameworks_probe import verify, verify_concurrent_ids, verify_connection_recycling

LUA = Path(__file__).with_suffix(".lua")
PATHS = dict(zip(("root", "id", "post"), (path for method, path in ROUTES)))
# Unmodified python/aiohttp/server.py at the revision used by web_frameworks.
AIOHTTP_SOURCE = "e2d8c61d16d11a150b59ef2295480c1a6cabbb68533095a27e190cb9a70dbf1c"
REFERENCE_ENV = {"PATH": "/usr/bin:/bin", "PYTHONNOUSERSITE": "1"}


def parse_receipt(text):
    matches = re.findall(r"^RECEIPT (\d+) (\d+) (\d+) (\d+) (\d+) (\d+)$", text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("expected one wrk receipt")
    count, us, verified, errors, p50, p99 = map(int, matches[0])
    if count <= 0 or count != verified or errors or not 0 <= p50 <= p99:
        raise ValueError("HTTP response verification failed")
    return [count, us, verified, errors, p50, p99]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def usage(servers):
    pids = {p.pid for p in servers}
    lines = subprocess.check_output(
        ["ps", "-p", ",".join(map(str, sorted(pids))), "-o", "pid=,time=,rss="],
        timeout=3, text=True,
    )
    rows = {int(pid): (parse_cpu_time(clock), int(kb)) for pid, clock, kb in
            (line.split() for line in lines.splitlines())}
    if rows.keys() != pids:
        raise RuntimeError("server exited during measurement")
    return sum(cpu for cpu, kb in rows.values()), sum(kb for cpu, kb in rows.values())


def activity(host, servers):
    # The clients exit in this window. Persistent servers need their own
    # counters because RUSAGE_CHILDREN cannot account for them yet.
    sample = host.sample()
    cpu, rss = usage(servers)
    if sample is None:
        raise RuntimeError("missing host CPU counters")
    return (*sample[:3], sample[3] + cpu), cpu, rss


def load(wrk, ports, route, seconds):
    clients = []
    with ExitStack() as cleanup:
        start = time.monotonic()
        for i in range(4):
            url = f"http://127.0.0.1:{ports[i % len(ports)]}{PATHS[route]}"
            proc = subprocess.Popen(
                [wrk, "-t1", "-c16", f"-d{seconds}s", "--timeout", "3s", "-s", str(LUA), url, "--", route],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            cleanup.callback(stop, proc)
            clients.append(proc)
        receipts = []
        for proc in clients:
            stdout = proc.communicate(timeout=seconds + 12)[0]
            if proc.returncode:
                raise RuntimeError(f"wrk exited {proc.returncode}")
            receipts.append(parse_receipt(stdout))
        wall = time.monotonic() - start
    count = sum(c[0] for c in receipts)
    return dict(clients=receipts, requests=count, wall_s=wall, qps=count / wall,
                p99_us_max=max(c[-1] for c in receipts))


def server_command(args, arm, port):
    if arm == "reference":
        return [str(args.python.absolute()), str(args.aiohttp.resolve()), str(port)]
    return [str(Path(getattr(args, arm)).resolve()), str(port), str(args.carriers)]


def measure(args, arm, path, host):
    reference = arm == "reference"
    ports, servers = [], []
    path.mkdir()
    with ExitStack() as cleanup:
        for i in range(args.workers):
            port = free_port()
            with (path / f"server-{i}.log").open("wb") as log:
                server = subprocess.Popen(server_command(args, arm, port), cwd=path, stdout=log, stderr=subprocess.STDOUT,
                                          env=REFERENCE_ENV if reference else {"PATH": "/nonexistent"})
            cleanup.callback(stop, server)
            ports.append(port)
            servers.append(server)
            verify(port=port)
            verify_concurrent_ids(port, 64 // args.workers)
            if i == 0:
                verify_connection_recycling(port, 0 if reference else 1000)
        load(args.wrk, ports, args.route, 1)
        before, cpu, _ = activity(host, servers)
        row = load(args.wrk, ports, args.route, args.rounds)
        after, end, rss = activity(host, servers)
        for port in ports:
            verify(port=port)
        row.update(cpu_us=(end - cpu) * 1e6 / row["requests"], rss_kb_at_end=rss)
        return row, host.window(before, after, os.cpu_count())


def sources(root):
    files = [root / "web_frameworks_app.py", *sorted((root / "pcc_gateway").rglob("*.py"))]
    if len(files) == 1:
        raise ValueError("missing gateway package")
    return {str(p.relative_to(root)): digest(p) for p in files}


def identity(args):
    if digest(args.aiohttp) != AIOHTTP_SOURCE:
        raise ValueError("expected pinned upstream aiohttp server")
    roots = [sources(p) for p in (args.base_source, args.trial_source, args.control_source)]
    base, trial, control = roots
    changed = sorted(key for key in base.keys() | trial.keys() if base.get(key) != trial.get(key))
    if base != control or changed != [args.change] or not args.change.startswith("pcc_gateway/"):
        raise ValueError("need one declared gateway change and an unchanged control")
    binaries = [Path(p) for p in (args.base, args.trial, args.control)]
    if len({(p.stat().st_dev, p.stat().st_ino) for p in binaries}) != 3:
        raise ValueError("need three independently supplied binaries")
    versions = subprocess.check_output(
        [args.python, "-c", "import sys,aiohttp; print(sys.version, aiohttp.__version__)"],
        env=REFERENCE_ENV, timeout=10, text=True).strip()
    return dict(arms={name: dict(binary=digest(binary), source=source)
                      for name, binary, source in zip(("base", "trial", "control"), binaries, roots)},
                changed_files=changed, compiler=digest(args.compiler), runtime=digest(args.runtime),
                reference=dict(server=AIOHTTP_SOURCE, upstream=UPSTREAM_REV,
                               python=digest(args.python), versions=versions),
                adapter=digest(__file__), load=digest(LUA), wrk=digest(args.wrk),
                probe=digest(Path(__file__).with_name("web_frameworks_probe.py")),
                route=args.route, connections=64, native_carriers_per_process=args.carriers)


def main():
    from scripts import pcc_optimization_trials as trials

    parser = argparse.ArgumentParser(description=__doc__)
    trials.common(parser)
    for name in ("base-source", "trial-source", "control-source", "compiler", "runtime", "python", "aiohttp"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--change", required=True, help="one changed package file")
    parser.add_argument("--route", choices=PATHS, required=True)
    parser.add_argument("--workers", type=int, choices=(1, 4), required=True)
    parser.add_argument("--carriers", type=int, choices=(1, 4), default=1,
                        help="native carriers per process, with one event loop per aiohttp process")
    parser.add_argument("--seconds", dest="rounds", type=int, default=3)
    parser.set_defaults(case="http")
    args = parser.parse_args()
    if args.carriers > 1 and args.workers > 1:
        parser.error("use --workers 1 for a shared carrier pool")
    args.wrk = shutil.which("wrk")
    if sys.platform != "darwin" or not args.wrk:
        parser.error("requires macOS and wrk")
    try:
        report = trials.run(args, lambda: identity(args),
                            lambda arm, path: measure(args, arm, path, trials.host))
    except (TypeError, KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    print(json.dumps(report["result"], indent=2))


if __name__ == "__main__":
    main()
