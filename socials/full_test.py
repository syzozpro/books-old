"""Run one partition of the encrypted Socials benchmark, with aggregate-only logs."""
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import requests

from catalog_pipeline.artifact_crypto import transform
from socials.collect_channel import CHANNELS_PER_JOB, JOB_COUNT, MAX_REQUESTS, channel_path, discover, enrich

PER_CHANNEL = MAX_REQUESTS // CHANNELS_PER_JOB


def reason(exc):
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"http_{exc.response.status_code}"
    if isinstance(exc, requests.RequestException):
        return "transport"
    return type(exc).__name__


def channel_sample(path, http):
    try:
        channel, context, rows, source = http.submit(discover, path, 100).result()
    except Exception as exc:
        return {"path": path, "error": reason(exc), "detail": str(exc)[:250]}
    videos, errors, active = {}, {}, {}
    remaining = iter(rows)
    blocked = None
    while True:
        while not blocked and len(active) < PER_CHANNEL:
            row = next(remaining, None)
            if row is None:
                break
            active[http.submit(enrich, row, context, watch_only="title" not in row)] = row["video_id"]
        if not active:
            break
        completed, _ = wait(active, return_when=FIRST_COMPLETED)
        for job in completed:
            vid = active.pop(job)
            try:
                video = job.result()
                if type(video["views"]) is not int or video["views"] < 0 or video["video_id"] != vid:
                    raise ValueError("Invalid reading")
                videos[vid] = video
            except Exception as exc:
                code = reason(exc)
                errors[vid] = code
                if code in ("http_403", "http_429"):
                    blocked = "deferred_" + code
    if blocked:
        errors.update({row["video_id"]: blocked for row in remaining})
    ordered = [videos[row["video_id"]] for row in rows if row["video_id"] in videos]
    return {"path": path, "channel": channel, "source": source, "videos": ordered,
            "collected_at": datetime.now(timezone.utc).isoformat(), "errors": errors}


def run(slot, inputs, dest, key, run_id):
    paths = inputs[slot::JOB_COUNT]
    totals = Counter(assigned=len(paths))
    failures = Counter()
    start = perf_counter()
    print(f"Slot {slot}: {len(paths)} assigned, {CHANNELS_PER_JOB} channels, "
          f"{MAX_REQUESTS} shared HTTP workers, {PER_CHANNEL} per channel", flush=True)
    with gzip.open(dest, "wt", encoding="utf8", compresslevel=3) as out, \
            ThreadPoolExecutor(max_workers=MAX_REQUESTS) as http, \
            ThreadPoolExecutor(max_workers=CHANNELS_PER_JOB) as pool:
        pending = [pool.submit(channel_sample, path, http) for path in paths]
        for job in as_completed(pending):
            result = job.result()
            out.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
            totals["processed"] += 1
            if "error" in result:
                totals["failed"] += 1
                failures["channel_" + result["error"]] += 1
            else:
                n = len(result["videos"])
                missing = len(result["errors"])
                totals[result["source"]] += 1
                totals["exact"] += n
                totals["dated"] += sum(bool(v["release_date"]) for v in result["videos"])
                totals["missing"] += missing
                totals["short"] += int(n + missing < 100)
                totals["partial" if missing else "complete"] += 1
                failures.update(result["errors"].values())
            if totals["processed"] % 50 == 0:
                print(dict(totals), flush=True)
    transform(dest, f"results-{slot}.enc", key, f"socials-{run_id}-{slot}")
    report = dict(slot=slot, seconds=round(perf_counter()-start, 2), totals=totals, failures=failures)
    Path(f"summary-{slot}.json").write_text(json.dumps(report))
    print(json.dumps(report))


def main():
    slot = int(os.environ["SLOT"])
    key = os.environ.pop("BENCH_KEY")
    if not 0 <= slot < JOB_COUNT:
        raise ValueError("Invalid job index")
    with TemporaryDirectory() as temp:
        plan = Path(temp) / "channels.json"
        transform("input/channels.enc", plan, key, "socials-plan-v1", decrypt=True)
        paths = json.loads(plan.read_text())
        if not paths or len(set(paths)) != len(paths) or any(
                channel_path("https://www.youtube.com" + p) != p for p in paths):
            raise ValueError("Invalid channel list")
        run(slot, paths, Path(temp) / "results.jsonl.gz", key, os.environ["GITHUB_RUN_ID"])


if __name__ == "__main__":
    main()
