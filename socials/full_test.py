"""Run one partition of the encrypted Socials benchmark, with aggregate-only logs."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, sleep, time

import requests
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from catalog_pipeline.artifact_crypto import transform
from socials.collect_channel import (
    CHANNELS_PER_JOB, JOB_COUNT, MAX_REQUESTS, NoRegularVideos, channel_path, discover, enrich, local, video_info,
)

RETRY_PASSES = 3
RETRY_SECONDS = 5
BLOCKED = {"http_403", "http_429"}
SKIPPED = "no_regular_videos"
PERMANENT = {"http_404", "http_410", SKIPPED}


def reason(exc):
    if isinstance(exc, NoRegularVideos):
        return SKIPPED
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"http_{exc.response.status_code}"
    if isinstance(exc, requests.RequestException):
        return "transport"
    return type(exc).__name__


def defer_retries():
    # The full test schedules retries after the pass, rather than in the HTTP adapter.
    local.defer_retries = True


class Sample:
    """Keep successful readings and playlist order across encrypted job artifacts."""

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
                self.retry_after = max(self.retry_after, time() + delay)
        return code

    @classmethod
    def restore(cls, record):
        item = cls(record["path"])
        item.retry_after = record.get("retry_after", 0)
        item.error = record.get("error") or record.get("skipped")
        if item.error:
            item.detail = record.get("detail", "")
            return item
        item.channel = record["channel"]
        item.source = record["source"]
        item.collected_at = record["collected_at"]
        item.videos = {v["video_id"]: v for v in record["videos"]}
        item.errors = record["errors"]
        # Use IDs only for missing entries. Never persist browser context or tokens.
        ids = record.get("video_order", list(item.videos))
        if (not 0 < len(ids) <= 100 or len(set(ids)) != len(ids)
                or set(ids) != set(item.videos) | set(item.errors)
                or item.videos.keys() & item.errors.keys()):
            raise ValueError("Inconsistent video checkpoint")
        item.rows = [{"video_id": vid} for vid in ids]
        item.context = None
        return item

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
                    if info.get("release_date_estimated"):
                        previous["release_date_estimated"] = True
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
        out = self._record()
        if self.retry_after:
            out["retry_after"] = self.retry_after
        if self.errors:
            out["video_order"] = [row["video_id"] for row in self.rows]
        return out

    def _record(self):
        if self.error == SKIPPED:
            return {"path": self.path, "skipped": SKIPPED}
        if self.error:
            return {"path": self.path, "error": self.error, "detail": self.detail}
        ordered = [self.videos[row["video_id"]] for row in self.rows if row["video_id"] in self.videos]
        return {"path": self.path, "channel": self.channel, "source": self.source,
                "videos": ordered, "collected_at": self.collected_at, "errors": self.errors}


def collect_pass(samples, number):
    pending = [s for s in samples if not number or s.needs_retry()]
    if number and pending:
        wait_for = max(RETRY_SECONDS, max(s.retry_after for s in pending) - time())
        if wait_for > 80 * 60:
            print("Retry delay exceeds job budget. Preserving outstanding items.", flush=True)
            return dict(attempted=0, outstanding=len(pending), deferred=True)
        print(f"Follow-up job {number}: {len(pending)} channels, waiting {wait_for:.1f}s", flush=True)
        sleep(wait_for)
    with ThreadPoolExecutor(max_workers=min(MAX_REQUESTS, CHANNELS_PER_JOB),
                            initializer=defer_retries) as pool:
        jobs = {pool.submit(s.collect): s for s in pending}
        failed = 0
        for attempted, job in enumerate(as_completed(jobs), 1):
            job.result()
            failed += int(jobs[job].error not in (None, SKIPPED))
            if attempted % 50 == 0:
                print(f"Job {number}: {attempted}/{len(pending)} checked, {failed} failed", flush=True)
    return dict(attempted=len(pending), outstanding=sum(s.needs_retry() for s in samples))


def restore(slot, dest, key, run_id, number, paths):
    transform(Path("previous") / f"results-{slot}.enc", dest, key,
              f"socials-{run_id}-{slot}-{number - 1}", decrypt=True)
    with gzip.open(dest, "rt", encoding="utf8") as saved:
        samples = [Sample.restore(json.loads(line)) for line in saved]
    if [s.path for s in samples] != paths:
        raise ValueError("The checkpoint does not match this partition")
    return samples


def run(slot, inputs, dest, key, run_id, number=0):
    if not 0 <= number <= RETRY_PASSES:
        raise ValueError("Invalid retry number")
    paths = inputs[slot::JOB_COUNT]
    samples = (restore(slot, dest, key, run_id, number, paths) if number else
               [Sample(path) for path in paths])
    totals = Counter(assigned=len(samples))
    failures = Counter()
    start = perf_counter()
    print(f"Slot {slot}: {len(samples)} assigned, up to {min(MAX_REQUESTS, CHANNELS_PER_JOB)} "
          "concurrent requests, one per channel", flush=True)
    progress = collect_pass(samples, number)
    remaining = progress['outstanding']
    retry = bool(remaining and number < RETRY_PASSES and not progress.get('deferred'))
    with gzip.open(dest, "wt", encoding="utf8", compresslevel=3) as out:
        for sample in samples:
            result = sample.record()
            out.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
            totals["processed"] += 1
            if sample.error == SKIPPED:
                totals["skipped"] += 1
                continue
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
            totals["estimated_dates"] += sum(bool(v.get("release_date_estimated")) for v in sample.videos.values())
            totals["missing"] += missing
            totals["short"] += int(n + missing < 100)
            totals["partial" if missing or n != dated else "complete"] += 1
            failures.update(sample.errors.values())
    transform(dest, f"results-{slot}.enc", key, f"socials-{run_id}-{slot}-{number}")
    report = dict(slot=slot, seconds=round(perf_counter()-start, 2), totals=totals,
                  zero_readings=not totals["exact"],
                  failures=failures, round=number, progress=progress, retry=retry)
    Path(f"summary-{slot}.json").write_text(json.dumps(report))
    print(json.dumps(report))
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            print(f'retry={str(retry).lower()}', file=out)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(f"### Job {slot} · {totals['complete']}/{totals['assigned']} complete", file=out)
            print(f"{totals['failed']} failed · {totals['partial']} partial · "
                  f"{totals['skipped']} without regular videos · "
                  f"{totals['icons']} channel icons · {totals['exact']} exact counts · "
                  f"{totals['dated']} publication dates ({totals['estimated_dates']} estimated)\n", file=out)
            print("|Pass|Channels attempted|Still retryable|\n|---|---:|---:|", file=out)
            print(f"|{number or 'Initial'}|{progress['attempted']}|{remaining}|", file=out)
    if totals["failed"] or totals["partial"]:
        print(f"::warning::{totals['failed']} failed channels, {totals['partial']} partial. "
              f"{totals['exact'] - totals['dated']} missing dates. See summary artifact.")
    if samples and not totals["exact"]:
        print("::warning::No confirmed video counts. Saved the report without inventing any view counts.")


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
        run(slot, paths, Path(temp) / "results.jsonl.gz", key, os.environ["GITHUB_RUN_ID"],
            int(os.environ.get("ROUND", "0")))


if __name__ == "__main__":
    main()
