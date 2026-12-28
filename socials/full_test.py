"""Run one partition of the encrypted Socials benchmark, with aggregate-only logs."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, sleep

import requests
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from catalog_pipeline.artifact_crypto import transform
from socials.collect_channel import (
    CHANNELS_PER_JOB, JOB_COUNT, MAX_REQUESTS, channel_path, discover, enrich, local, video_info,
)

RETRY_PASSES = 3
RETRY_SECONDS = 5
BLOCKED = {"http_403", "http_429"}
PERMANENT = {"http_404", "http_410"}


def reason(exc):
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"http_{exc.response.status_code}"
    if isinstance(exc, requests.RequestException):
        return "transport"
    return type(exc).__name__


def defer_retries():
    # The full test schedules retries after the pass, rather than in the HTTP adapter.
    local.defer_retries = True


class Sample:
    """Keep successful readings and playlist order across passes, in this job only."""

    def __init__(self, path):
        self.path = path
        self.channel = None
        self.videos = {}
        self.errors = {}
        self.error = self.blocked = None
        self.retry_after = 0

    def failure(self, exc):
        code = reason(exc)
        if code in BLOCKED:
            self.blocked = code
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            try:
                delay = Retry().get_retry_after(exc.response)
            except InvalidHeader:
                delay = None
            if delay:
                self.retry_after = max(self.retry_after, perf_counter() + delay)
        return code

    def collect(self):
        self.blocked = self.error = None
        if self.channel is None:
            try:
                self.channel, self.context, self.rows, self.source = discover(self.path, 100)
            except Exception as exc:
                self.error = self.failure(exc)
                self.detail = str(exc)[:250]
                return
        for row in self.rows:
            vid = row["video_id"]
            previous = self.videos.get(vid)
            if (previous and previous["release_date"]) or self.errors.get(vid) in PERMANENT:
                continue
            if self.blocked:
                if previous is None:
                    self.errors.setdefault(vid, "deferred_" + self.blocked)
                continue
            try:
                if previous:
                    # A missing date never invalidates or replaces a verified count.
                    info = video_info(vid, self.context, watch_only=True)
                    previous["release_date"] = info["release_date"]
                else:
                    video = enrich(row, self.context, watch_only="title" not in row, date_error=self.failure)
                    if type(video["views"]) is not int or video["views"] < 0 or video["video_id"] != vid:
                        raise ValueError("Invalid reading")
                    self.videos[vid] = video
                    self.errors.pop(vid, None)
            except Exception as exc:
                code = self.failure(exc)
                if previous is None:
                    self.errors[vid] = code
        self.collected_at = datetime.now(timezone.utc).isoformat()

    def needs_retry(self):
        if self.error:
            return self.error not in PERMANENT
        return (any(code not in PERMANENT for code in self.errors.values())
                or any(not v["release_date"] for v in self.videos.values()))

    def record(self):
        if self.error:
            return {"path": self.path, "error": self.error, "detail": self.detail}
        ordered = [self.videos[row["video_id"]] for row in self.rows if row["video_id"] in self.videos]
        return {"path": self.path, "channel": self.channel, "source": self.source,
                "videos": ordered, "collected_at": self.collected_at, "errors": self.errors}


def collect_passes(samples, start):
    pending = samples
    passes = []
    with ThreadPoolExecutor(max_workers=min(MAX_REQUESTS, CHANNELS_PER_JOB),
                            initializer=defer_retries) as pool:
        for number in range(RETRY_PASSES + 1):
            if not pending:
                break
            wait_for = max(RETRY_SECONDS if number else 0,
                           max(s.retry_after for s in pending) - perf_counter())
            if wait_for:
                # Reserve time for encryption and artifact upload under the 90 minute job timeout.
                if perf_counter() + wait_for > start + 80 * 60:
                    print("Retry delay exceeds job budget. Saving outstanding items.", flush=True)
                    break
                print(f"Retry {number}: {len(pending)} outstanding, waiting {wait_for:.1f}s", flush=True)
                sleep(wait_for)
            ready = [s for s in pending if not s.blocked]
            attempted = 0
            # If a whole job was refused, check one affected channel before resuming the rest.
            blocked = [s for s in pending if s.blocked]
            if blocked:
                probe = blocked[0]
                pool.submit(probe.collect).result()
                attempted += 1
                if not probe.blocked:
                    ready.extend(blocked[1:])
            jobs = {pool.submit(s.collect): s for s in ready}
            failed = sum(bool(s.error) for s in blocked[:1])
            for job in as_completed(jobs):
                job.result()
                attempted += 1
                failed += int(bool(jobs[job].error))
                if attempted % 50 == 0:
                    print(f"Pass {number}: {attempted}/{len(pending)} checked, {failed} failed", flush=True)
            pending = [s for s in pending if s.needs_retry()]
            passes.append(dict(attempted=attempted, outstanding=len(pending)))
            print(f"Pass {number}: {passes[-1]}", flush=True)
    return passes


def run(slot, inputs, dest, key, run_id):
    samples = [Sample(path) for path in inputs[slot::JOB_COUNT]]
    totals = Counter(assigned=len(samples))
    failures = Counter()
    start = perf_counter()
    print(f"Slot {slot}: {len(samples)} assigned, up to {min(MAX_REQUESTS, CHANNELS_PER_JOB)} "
          "concurrent requests, one per channel", flush=True)
    passes = collect_passes(samples, start)
    with gzip.open(dest, "wt", encoding="utf8", compresslevel=3) as out:
        for sample in samples:
            result = sample.record()
            out.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
            totals["processed"] += 1
            if sample.error:
                totals["failed"] += 1
                failures["channel_" + sample.error] += 1
                continue
            n = len(sample.videos)
            missing = len(sample.errors)
            dated = sum(bool(v["release_date"]) for v in sample.videos.values())
            totals[sample.source] += 1
            totals["icons"] += int(bool(sample.channel.get("icon_url")))
            totals["exact"] += n
            totals["dated"] += dated
            totals["missing"] += missing
            totals["short"] += int(n + missing < 100)
            totals["partial" if missing or n != dated else "complete"] += 1
            failures.update(sample.errors.values())
    transform(dest, f"results-{slot}.enc", key, f"socials-{run_id}-{slot}")
    report = dict(slot=slot, seconds=round(perf_counter()-start, 2), totals=totals,
                  failures=failures, passes=passes)
    Path(f"summary-{slot}.json").write_text(json.dumps(report))
    print(json.dumps(report))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(f"### Job {slot} · {totals['complete']}/{totals['assigned']} complete", file=out)
            print(f"{totals['failed']} failed · {totals['partial']} partial · "
                  f"{totals['icons']} channel icons · {totals['exact']} exact counts · "
                  f"{totals['dated']} publication dates\n", file=out)
            print("|Pass|Channels attempted|Still retryable|\n|---|---:|---:|", file=out)
            for number, entry in enumerate(passes):
                print(f"|{number or 'Initial'}|{entry['attempted']}|{entry['outstanding']}|", file=out)
    if totals["failed"] or totals["partial"]:
        print(f"::warning::{totals['failed']} failed channels, {totals['partial']} partial. "
              f"{totals['exact'] - totals['dated']} missing dates. See summary artifact.")
    if samples and not totals["exact"]:
        raise SystemExit("No confirmed video counts in this partition. Results saved.")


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
