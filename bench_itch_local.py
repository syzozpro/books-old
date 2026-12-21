"""Offline ingestion benchmark. No network addresses, live queues or API keys."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import gzip
import json
import multiprocessing
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from catalog_pipeline import itch, itch_backfill as bf
from test_itch import GAME, URL


JOBS, BATCH = 20, 50


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def fixture(key):
    return GAME.replace(b"games/123", f"games/{key}".encode()) + b" " * 24000


async def local_wave(faults, width, *, jobs=JOBS, offset=0, barrier=None):
    """One connected Unix socket pair per call. No listener or remote client."""
    loop = asyncio.get_running_loop()
    total = jobs * width
    ready = asyncio.Event()
    arrived = set()
    peak = 0

    async def serve(server):
        nonlocal peak
        raw = await loop.sock_recv(server, 256)
        key = int(raw.split()[1].lstrip(b"/"))
        arrived.add(key)
        peak = max(peak, len(arrived))
        if len(arrived) == total:
            if barrier is not None:
                barrier.wait(timeout=30)
            ready.set()
        # Force real overlap at the local service, even on a fast machine.
        await ready.wait()
        if barrier is None and key % 50 == 0:
            await asyncio.sleep(0.05)
        status = faults.get(key, 200)
        body = fixture(key) if status == 200 else b""
        header = f"HTTP/1.1 {status} Mock\r\nContent-Length: {len(body)}\r\n"
        if status == 429:
            header += "Retry-After: 1200\r\n"
        await loop.sock_sendall(server, (header + "\r\n").encode() + body)
        server.shutdown(socket.SHUT_WR)
        arrived.remove(key)

    async def call(key):
        pair = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with pair[0] as client, pair[1] as server:
            client.setblocking(False)
            server.setblocking(False)
            await loop.sock_sendall(client, f"GET /{key} HTTP/1.1\r\n\r\n".encode())
            data = bytearray()
            async with asyncio.TaskGroup() as group:
                group.create_task(serve(server))
                while chunk := await loop.sock_recv(client, 65536):
                    data.extend(chunk)
            head, body = bytes(data).split(b"\r\n\r\n", 1)
            status = int(head.split()[1])
            check(len(body) == int(head.splitlines()[1].split()[1]), "short reply")
            if status == 429:
                check(b"Retry-After: 1200" in head, "missing cooldown")
            return key, status, body

    async def job(slot):
        return await asyncio.gather(*(call(offset+slot*width+i+1) for i in range(width)))

    start = perf_counter()
    async with asyncio.timeout(30):
        groups = await asyncio.gather(*(job(i) for i in range(jobs)))
    elapsed = perf_counter() - start
    results = [item for group in groups for item in group]
    counts = Counter(status for _, status, _ in results)
    check(peak == total and not arrived, "incomplete overlap")
    check({k for k, _, _ in results} == set(range(offset+1, offset+total+1)), "wrong identities")
    check(all(status == faults.get(k, 200) for k, status, _ in results), "bad status")
    return results, dict(peak=peak, http=dict(counts), seconds=round(elapsed, 3))


def verify_writes(folder, rows):
    start = perf_counter()
    records = []
    for key, status, body in rows:
        if status != 200:
            continue
        state, game = itch.parse(URL+str(key), body)
        check(state == "game" and game["id"] == key, "parser lost identity")
        check(game["description"] == "First\nSecond" and len(game["screenshots"]) == 1,
              "missing detail fields")
        records.append((key, gzip.compress(itch.encode(game), 3), 1))
    report = {"parsed": len(records), "parse_and_pack_s": round(perf_counter()-start, 3)}
    for size in (1, BATCH):
        path = folder / f"fixture-{size}.db"
        with closing(bf.connect(path)) as db:
            start = perf_counter()
            for i in range(0, len(records), size):
                with db:
                    db.executemany("INSERT INTO games VALUES(?,?,?)", records[i:i+size])
            report[f"write_{size}_per_commit_s"] = round(perf_counter()-start, 3)
        with closing(bf.connect(path)) as db:
            check(list(db.execute("SELECT * FROM games ORDER BY id")) == records,
                  "durability check failed")
            output = folder / f"fixture-{size}.gz"
            bf.export(db, output, 0, len(records))
            with gzip.open(output) as f:
                check([json.loads(line)["id"] for line in f] == [r[0] for r in records],
                      "export mismatch")
    return report


def verify_pause(folder, status, total):
    # Test the actual single-lane collector separately from the all-in-flight wave.
    path = folder / f"pause-{status}.db"
    response = bf.requests.Response()
    response.status_code = status
    response.headers["Retry-After"] = "1200"
    with patch.object(bf, "get", side_effect=bf.requests.HTTPError(response=response)) as mock:
        with closing(bf.connect(path)) as db, db:
            db.executemany("INSERT INTO projects(url) VALUES(?)", [(URL+str(k),) for k in range(total)])
            check(bf.collect(db, total) == {f"http_{status}": 1}, "collector failed to stop")
        with closing(bf.connect(path)) as db:
            check("paused_until" in bf.collect(db, total), "restart discarded cooldown")
            pending = db.execute("SELECT count(*) FROM projects WHERE attempts=0").fetchone()[0]
            check(mock.call_count == 1 and pending == total-1, "unexpected extra requests")
            return dict(requests=mock.call_count, untouched=pending, restart_paused=True)


def offline_worker(slot, startup, barrier, out):
    with patch.object(itch.requests.sessions.Session, "request", side_effect=AssertionError("offline only")):
        startup.wait(timeout=30)
        for wave in range(5):
            rows, stats = asyncio.run(local_wave({}, BATCH, jobs=1,
                offset=(wave*JOBS+slot)*BATCH, barrier=barrier))
            packed = []
            for key, status, body in rows:
                state, game = itch.parse(URL+str(key), body)
                check(status == 200 and state == "game" and game["id"] == key, "invalid reply")
                packed.append((key, gzip.compress(itch.encode(game), 3), 1))
            out.put((wave, os.getpid(), stats["peak"], packed))


def five_rounds(folder):
    ctx = multiprocessing.get_context("spawn")
    startup = ctx.Barrier(JOBS+1)
    barrier = ctx.Barrier(JOBS)
    out = ctx.Queue()
    path = folder / "offline.db"
    workers = [ctx.Process(target=offline_worker, args=(slot, startup, barrier, out)) for slot in range(JOBS)]
    peaks = [0]*5
    pids = [set() for _ in peaks]
    start = perf_counter()
    try:
        with closing(bf.connect(path)) as db:
            for worker in workers:
                worker.start()
            startup.wait(timeout=30)
            ready = perf_counter()
            for _ in range(5*JOBS):
                wave, pid, peak, packed = out.get(timeout=30)
                check(pid not in pids[wave] and len(packed) == BATCH, "worker mismatch")
                pids[wave].add(pid)
                peaks[wave] += peak
                with db:
                    db.executemany("INSERT INTO games VALUES(?,?,?)", packed)
            done = perf_counter()
        for worker in workers:
            worker.join(timeout=10)
            check(worker.exitcode == 0, "worker failed")
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        out.close()
    with closing(bf.connect(path)) as db:
        check(db.execute("PRAGMA quick_check").fetchone() == ("ok",), "integrity failure")
        report = bf.export(db, folder/"verified.gz", 0, 5000)
    check(report["games"] == 5000 and peaks == [1000]*5, "missing rows or overlap")
    with gzip.open(folder/"verified.gz") as f:
        for expected, line in enumerate(f, 1):
            game = json.loads(line)
            check(game["id"] == expected and game["description"] == "First\nSecond"
                  and len(game["screenshots"]) == 1, "export mismatch")
    return dict(processes=len(set.union(*pids)), peaks=peaks, verified=report["games"],
                startup_s=round(ready-start,3), processing_s=round(done-ready,3),
                rows_per_second=round(5000/(done-ready)), total_s=round(perf_counter()-start,3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls-per-job", type=int, choices=(50, 100, 150, 200, 250), default=50)
    parser.add_argument("--five-rounds", action="store_true",
                        help="20 local processes, 50 simultaneous fixtures each, five rounds")
    args = parser.parse_args()
    if args.five_rounds:
        with TemporaryDirectory() as tmp:
            print(json.dumps(five_rounds(Path(tmp))))
        return
    width = args.calls_per_job
    summary = dict(jobs=JOBS, calls_per_job=width)
    with TemporaryDirectory() as tmp, patch.object(
            itch.requests.sessions.Session, "request", side_effect=AssertionError("offline only")):
        folder = Path(tmp)
        rows, summary["clean"] = asyncio.run(local_wave({}, width))
        summary["storage"] = verify_writes(folder, rows)
        del rows
        faults = {1: 429, 2: 403, 3: 404, 4: 503}
        _, summary["mixed"] = asyncio.run(local_wave(faults, width))
        for status in (429, 403):
            summary[str(status)] = verify_pause(folder, status, JOBS * width)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
