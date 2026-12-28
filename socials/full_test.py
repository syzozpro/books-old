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
    CHANNELS_PER_JOB, JOB_COUNT, MAX_REQUESTS, NoRegularVideos, channel_path, discover, enrich, local,
    retry_context, video_date, video_info, video_views,
)
from socials.inventory import split_videos

RETRY_PASSES = 3
RETRY_SECONDS = 5
# Stop this channel immediately. Public 403 and 429 responses can be retried
# only by the remaining follow-up jobs, after any server-requested delay.
REFUSED = {"http_401"}
BLOCKED = REFUSED | {"http_403", "http_429"}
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

    def __init__(self, path, known=None, *, expired=(), matcher=None):
        self.path = path
        # The inventory identifies refreshes. Only readings from this run go into videos.
        self.incremental = known is not None
        self.known = dict.fromkeys(known or ())
        self.expired = frozenset(expired)
        self.matcher = matcher
        self.channel = None
        self.collected_at = None
        self.videos = {}
        self.errors = {}
        self.error = self.blocked = None
        self.refused = None
        self.retry_after = 0
        # One counter per worker pass. Restored errors and deferred IDs are not HTTP responses.
        self.responses = Counter()

    def failure(self, exc):
        code = reason(exc)
        if code in ("http_403", "http_429"):
            self.responses[code] += 1
        if code in BLOCKED:
            self.blocked = code
        if code in REFUSED:
            self.refused = code
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            try:
                delay = Retry().get_retry_after(exc.response)
            except InvalidHeader:
                delay = None
            if delay:
                self.retry_after = max(self.retry_after, time() + delay)
        return code

    def check_reading(self, vid, video):
        if type(video["views"]) is not int or video["views"] < 0 or video["video_id"] != vid:
            raise ValueError("Invalid reading")
        if vid in self.known:
            if set(video) != {"video_id", "views"}:
                raise ValueError("Unexpected metadata for known video")
        elif "release_date" not in video:
            raise ValueError("Incomplete video reading")
        elif self.matcher is not None:
            appids = video.get("steam_appids")
            if (not isinstance(appids, list) or any(type(i) is not int or i <= 0 for i in appids)
                    or len(set(appids)) != len(appids)
                    or video.keys() - {"video_id", "title", "views", "thumbnail_url", "video_url",
                                       "release_date", "release_date_estimated", "steam_appids"}):
                raise ValueError("Invalid Steam video reading")

    @classmethod
    def restore(cls, record, known=None, *, expired=(), matcher=None):
        item = cls(record["path"], known, expired=expired, matcher=matcher)
        item.refused = record.get("refused")
        if item.refused is not None and item.refused not in REFUSED:
            raise ValueError("Invalid refusal checkpoint")
        item.retry_after = record.get("retry_after", 0)
        item.error = record.get("error") or record.get("skipped")
        if item.error:
            item.detail = record.get("detail", "")
            return item
        item.channel = record["channel"]
        if item.incremental and set(item.channel) != {"subscriber_count", "total_videos"}:
            raise ValueError("Unexpected channel metadata")
        item.source = record["source"]
        item.collected_at = record["collected_at"]
        for video in record["videos"]:
            vid = video["video_id"]
            item.check_reading(vid, video)
            if vid in item.videos:
                raise ValueError("Duplicate video checkpoint")
            item.videos[vid] = video
        item.errors = record["errors"]
        # Use IDs only for missing entries. Never persist browser context or tokens.
        ids = record.get("video_order", list(item.videos))
        item.discovered = record["discovered"] if item.incremental else len(ids)
        unique = set(ids)
        if (not 0 < item.discovered <= 100 or len(unique) != len(ids)
                or not item.expired.isdisjoint(unique)
                or not item.known.keys() <= unique or len(ids) - len(item.known) > item.discovered
                or unique != set(item.videos) | set(item.errors)
                or item.videos.keys() & item.errors.keys()):
            raise ValueError("Inconsistent video checkpoint")
        item.rows = [{"video_id": vid} for vid in ids]
        item.context = None
        return item

    def collect(self):
        if self.refused:
            return
        self.blocked = self.error = None
        if self.channel is None:
            try:
                if self.incremental:
                    channel, self.context, rows, self.source = discover(self.path, 100, counts_only=True)
                    self.discovered = len(rows)
                    new, refresh = split_videos(rows, self.known, self.expired)
                    self.rows = new + [{"video_id": vid} for vid in refresh]
                    self.channel = {k: channel[k] for k in ("subscriber_count", "total_videos")}
                else:
                    self.channel, self.context, self.rows, self.source = discover(self.path, 100)
                    self.discovered = len(self.rows)
            except Exception as exc:
                self.error = self.failure(exc)
                if not self.incremental:
                    self.detail = str(exc)[:250]
                return
        # Checkpoints contain IDs only. Renew the context once for pending counts,
        # without changing the batch if the latest uploads have moved since discovery.
        context_error = None
        for row in self.rows:
            vid = row["video_id"]
            previous = self.videos.get(vid)
            if (previous and (vid in self.known or previous["release_date"])) or self.errors.get(vid) in PERMANENT:
                continue
            if self.blocked:
                if previous is None:
                    self.errors.setdefault(vid, "deferred_" + self.blocked)
                continue
            if self.context is None and (vid in self.known or self.matcher is not None):
                if context_error is None:
                    try:
                        self.context = retry_context(self.path)
                    except Exception as exc:
                        context_error = self.failure(exc)
                if context_error:
                    if previous is None:
                        # A missing channel page says nothing about this video.
                        self.errors.setdefault(vid, "context_" + context_error)
                    continue
            try:
                if previous:
                    # A missing date never invalidates or replaces a verified count.
                    info = (video_date(vid, self.context) if self.matcher is not None
                            else video_info(vid, self.context, watch_only=True))
                    previous["release_date"] = info["release_date"]
                    if info.get("release_date_estimated"):
                        previous["release_date_estimated"] = True
                else:
                    if vid in self.known:
                        video = {"video_id": vid, "views": video_views(vid, self.context)}
                    else:
                        video = enrich(row, self.context, watch_only="title" not in row,
                                       date_error=self.failure, matcher=self.matcher)
                    self.check_reading(vid, video)
                    self.videos[vid] = video
                    self.errors.pop(vid, None)
            except Exception as exc:
                code = self.failure(exc)
                if previous is None:
                    self.errors[vid] = code
        # The chart uses one UTC point per channel batch. Retrying missing
        # fields after midnight must not move the batch into the next day.
        if self.collected_at is None:
            self.collected_at = datetime.now(timezone.utc).isoformat()

    def needs_retry(self):
        if self.refused:
            return False
        if self.error:
            return self.error not in PERMANENT
        return (any(code not in PERMANENT for code in self.errors.values())
                or any(not v["release_date"] for vid, v in self.videos.items() if vid not in self.known))

    def record(self):
        out = self._record()
        if self.refused:
            out["refused"] = self.refused
        if self.retry_after:
            out["retry_after"] = self.retry_after
        if self.errors:
            out["video_order"] = [row["video_id"] for row in self.rows]
        if self.incremental and not self.error:
            out["discovered"] = self.discovered
        return out

    def _record(self):
        if self.error == SKIPPED:
            return {"path": self.path, "skipped": SKIPPED}
        if self.error:
            if self.incremental:
                return {"path": self.path, "error": self.error}
            return {"path": self.path, "error": self.error, "detail": self.detail}
        ordered = [self.videos[row["video_id"]] for row in self.rows if row["video_id"] in self.videos]
        return {"path": self.path, "channel": self.channel, "source": self.source,
                "videos": ordered, "collected_at": self.collected_at, "errors": self.errors}


def collect_pass(samples, number):
    pending = [s for s in samples if not number or s.needs_retry()]
    held = 0
    if number and pending:
        now = time()
        ready = [s for s in pending if s.retry_after <= now + 80 * 60]
        if not ready:
            print("Retry delay exceeds job budget. Preserving outstanding items.", flush=True)
            return dict(attempted=0, outstanding=len(pending), deferred=True)
        held = len(pending) - len(ready)
        pending = ready
        wait_for = max(RETRY_SECONDS, max(s.retry_after for s in pending) - now)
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
    return dict(attempted=len(pending), outstanding=sum(s.needs_retry() for s in samples),
                **({"held": held} if held else {}))


def restore(slot, dest, key, run_id, number, paths, inventory=None, *, expired=None, matcher=None):
    transform(Path("previous") / f"results-{slot}.enc", dest, key,
              f"socials-{run_id}-{slot}-{number - 1}", decrypt=True)
    with gzip.open(dest, "rt", encoding="utf8") as saved:
        samples = []
        for index, line in enumerate(saved):
            record = json.loads(line)
            if index >= len(paths) or record.get("path") != paths[index]:
                raise ValueError("The checkpoint does not match this partition")
            known = inventory[record["path"]] if inventory is not None else None
            retired = expired[record["path"]] if expired is not None else ()
            samples.append(Sample.restore(record, known, expired=retired, matcher=matcher))
    if len(samples) != len(paths):
        raise ValueError("The checkpoint does not match this partition")
    return samples


def run(slot, inputs, dest, key, run_id, number=0, *, inventory=None, expired=None, matcher=None):
    if not 0 <= number <= RETRY_PASSES:
        raise ValueError("Invalid retry number")
    paths = inputs[slot::JOB_COUNT]
    if inventory is not None and any(not isinstance(inventory.get(path), list) for path in paths):
        raise ValueError("Missing or invalid channel inventory")
    if number:
        samples = restore(slot, dest, key, run_id, number, paths, inventory, expired=expired, matcher=matcher)
    else:
        samples = [Sample(path, inventory[path] if inventory is not None else None,
                          expired=expired[path] if expired is not None else (), matcher=matcher)
                   for path in paths]
    totals = Counter(assigned=len(samples), new=0, refreshed=0, dated=0, estimated_dates=0,
                     missing_dates=0, exact=0, missing=0)
    if matcher is not None:
        totals.update(matched=0, unmatched=0)
    failures = Counter()
    start = perf_counter()
    print(f"Slot {slot}: {len(samples)} assigned, up to {min(MAX_REQUESTS, CHANNELS_PER_JOB)} "
          "concurrent requests, one per channel", flush=True)
    progress = collect_pass(samples, number)
    responses = {code: sum(s.responses[code] for s in samples) for code in ("http_403", "http_429")}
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
            new = [v for vid, v in sample.videos.items() if vid not in sample.known]
            dated = sum(bool(v["release_date"]) for v in new)
            totals[sample.source] += 1
            totals["icons"] += int(bool(sample.channel.get("icon_url")))
            totals["exact"] += n
            totals["new"] += len(new)
            if matcher is not None:
                matched = sum(bool(v["steam_appids"]) for v in new)
                totals.update(matched=matched, unmatched=len(new) - matched)
            totals["refreshed"] += n - len(new)
            totals["dated"] += dated
            totals["missing_dates"] += len(new) - dated
            totals["estimated_dates"] += sum(bool(v.get("release_date_estimated")) for v in new)
            totals["missing"] += missing
            totals["short"] += int(sample.discovered < 100)
            totals["partial" if missing or len(new) != dated else "complete"] += 1
            failures.update(sample.errors.values())
    transform(dest, f"results-{slot}.enc", key, f"socials-{run_id}-{slot}-{number}")
    report = dict(slot=slot, seconds=round(perf_counter()-start, 2), totals=totals,
                  zero_readings=not totals["exact"],
                  failures=failures, responses=responses, round=number, progress=progress, retry=retry)
    if inventory is not None:
        report["run_attempt"] = int(os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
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
                  f"{totals['exact']} exact counts ({totals['new']} new, {totals['refreshed']} refreshed) · "
                  f"{totals['dated']} publication dates ({totals['estimated_dates']} estimated) · "
                  f"{totals['missing_dates']} missing dates\n", file=out)
            print("|Pass|Channels attempted|Still retryable|\n|---|---:|---:|", file=out)
            print(f"|{number or 'Initial'}|{progress['attempted']}|{remaining}|", file=out)
    if totals["failed"] or totals["partial"]:
        print(f"::warning::{totals['failed']} failed channels, {totals['partial']} partial. "
              f"{totals['missing_dates']} missing dates. See summary artifact.")
    if samples and not totals["exact"]:
        print("::warning::No confirmed video counts. Saved the report without inventing any view counts.")


def main():
    slot = int(os.environ["SLOT"])
    key = os.environ.pop("BENCH_KEY")
    if not 0 <= slot < JOB_COUNT:
        raise ValueError("Invalid job index")
    with TemporaryDirectory() as temp:
        if os.environ.get("SOCIALS_SYNC") == "true":
            from socials.steam_match import SteamMatcher
            from socials.sync_plan import read_worker_plan
            run_id = os.environ["GITHUB_RUN_ID"]
            inventory, games, expired = read_worker_plan("input/channels.enc", key, run_id)
            matcher = SteamMatcher(games)
            del games
            run(slot, list(inventory), Path(temp) / "results.jsonl.gz", key, run_id,
                int(os.environ.get("ROUND", "0")), inventory=inventory, expired=expired, matcher=matcher)
            return
        plan = Path(temp) / "channels.json"
        transform("input/channels.enc", plan, key, "socials-plan-v1", decrypt=True)
        paths = json.loads(plan.read_text())
        if not paths or len(set(paths)) != len(paths) or any(
                channel_path("https://www.youtube.com" + p) != p for p in paths):
            raise ValueError("Invalid channel list")
        run(slot, paths, Path(temp) / "results.jsonl.gz", key, os.environ["GITHUB_RUN_ID"],
            int(os.environ.get("ROUND", "0")))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        if os.environ.get("SOCIALS_SYNC") == "true":
            raise SystemExit("Socials collection failed: " + type(exc).__name__) from None
        raise
