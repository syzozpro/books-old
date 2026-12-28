"""Verify Socials passes and emit a private host import and an aggregate report."""
from collections import Counter
from datetime import date, datetime, timedelta
import gzip
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from catalog_pipeline.artifact_crypto import transform
from socials.full_test import JOB_COUNT, RETRY_PASSES, SKIPPED, Sample
from socials.inventory import split_videos, video_id
from socials.sync_plan import read_worker_plan


METRICS = (
    "assigned", "processed", "complete", "partial", "failed", "skipped", "playlist",
    "videos", "short", "exact", "new", "refreshed", "missing", "dated",
    "estimated_dates", "missing_dates", "matched", "unmatched",
)
NEW_FIELDS = {"video_id", "views", "title", "thumbnail_url", "video_url", "release_date", "steam_appids"}


def count(value):
    return type(value) is int and value >= 0


def check_new(video, games):
    if (set(video) - {"release_date_estimated"} != NEW_FIELDS
            or video_id(video["video_url"]) != video["video_id"]
            or not video["title"].strip() or not video["thumbnail_url"].startswith("https://")):
        raise ValueError("Invalid new video metadata")
    appids = video["steam_appids"]
    if (not isinstance(appids, list)
            or any(type(appid) is not int or appid <= 0 or appid not in games for appid in appids)
            or len(set(appids)) != len(appids)):
        raise ValueError("Invalid Steam matches")
    published = video["release_date"]
    if published is not None and date.fromisoformat(published).isoformat() != published:
        raise ValueError("Invalid publication date")
    if "release_date_estimated" in video and (video["release_date_estimated"] is not True or not published):
        raise ValueError("Invalid estimated date")


def write_row(out, row):
    out.write(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")


class HostImport:
    """Emit one reading per video, even if several handles resolve to one channel."""

    def __init__(self, stream, inventory, expired):
        self.stream = stream
        self.seen = {vid for ids in inventory.values() for vid in ids}
        self.expired = {vid for ids in expired.values() for vid in ids}
        self.counts = Counter(channels=0, new=0, refreshed=0, matched=0, unmatched=0, duplicates=0, expired=0)

    def append(self, record, known):
        videos = []
        for video in record["videos"]:
            vid = video["video_id"]
            if vid in self.expired:
                self.counts["expired"] += 1
                continue
            if vid in known:
                self.counts["refreshed"] += 1
            elif vid in self.seen:
                # Reserve existing IDs for their owner. For new IDs the first
                # successful reading in stable slot and channel order wins.
                self.counts["duplicates"] += 1
                continue
            else:
                self.seen.add(vid)
                self.counts["new"] += 1
                self.counts["matched" if video["steam_appids"] else "unmatched"] += 1
            videos.append(video)
        self.counts["channels"] += 1
        write_row(self.stream, dict(path=record["path"], collected_at=record["collected_at"],
                                    channel=record["channel"], videos=videos))


def verify_record(record, path, known, expired, games, totals, host):
    if record["path"] != path:
        raise ValueError("Channel assignment mismatch")
    # Restore checks the count-only schemas, nonnegative readings and coverage of
    # every known ID, including missing readings recorded explicitly as errors.
    sample = Sample.restore(record, known, expired=expired)
    if sample.record() != record:
        raise ValueError("Unexpected checkpoint fields or order")
    totals["processed"] += 1
    if sample.error:
        if not isinstance(sample.error, str):
            raise ValueError("Invalid error code")
        totals["skipped" if sample.error == SKIPPED else "failed"] += 1
        return sample.needs_retry()

    subs = sample.channel["subscriber_count"]
    if ((subs is not None and not count(subs)) or not count(sample.channel["total_videos"])
            or not count(sample.discovered) or sample.discovered > len(sample.rows) + len(expired)
            or datetime.fromisoformat(sample.collected_at).utcoffset() != timedelta(0)
            or sample.source not in ("playlist", "videos")
            or not isinstance(sample.errors, dict)
            or any(not isinstance(code, str) or not code for code in sample.errors.values())):
        raise ValueError("Invalid channel checkpoint")
    new_rows, refresh = split_videos(sample.rows, known, expired=expired)
    if sample.rows != new_rows + [{"video_id": vid} for vid in refresh]:
        raise ValueError("Invalid video assignment order")
    new = [v for vid, v in sample.videos.items() if vid not in sample.known]
    for video in new:
        check_new(video, games)
    matched = sum(bool(v["steam_appids"]) for v in new)
    missing_dates = sum(v["release_date"] is None for v in new)
    totals.update(exact=len(sample.videos), new=len(new), refreshed=len(sample.videos) - len(new),
                  matched=matched, unmatched=len(new) - matched,
                  missing=len(sample.errors), missing_dates=missing_dates, dated=len(new) - missing_dates,
                  estimated_dates=sum(v.get("release_date_estimated", False) for v in new),
                  short=int(sample.discovered < 100))
    totals[sample.source] += 1
    totals["partial" if sample.errors or missing_dates else "complete"] += 1
    # Keep the host import independent of retry checkpoints and provider errors.
    host.append(record, sample.known)
    return sample.needs_retry()


def pass_totals(report, assigned):
    # Never echo arbitrary strings or keys from a pass summary.
    totals = Counter({key: report["totals"].get(key, 0) for key in METRICS})
    if (not all(map(count, totals.values()))
            or totals["assigned"] != assigned or totals["processed"] != assigned
            or totals["complete"] + totals["partial"] + totals["failed"] + totals["skipped"] != assigned
            or totals["new"] + totals["refreshed"] != totals["exact"]
            or totals["matched"] + totals["unmatched"] != totals["new"]
            or totals["dated"] + totals["missing_dates"] != totals["new"]
            or totals["estimated_dates"] > totals["dated"]):
        raise ValueError("Invalid pass totals")
    return totals


def check_extra_passes(directory, visited):
    # A successful rerun may stop earlier. GitHub retains the old trailing
    # artifacts because only jobs actually rerun overwrite their output.
    attempt = int(os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    for folder in set(directory.glob("socials-pass-*")) - visited:
        match = re.fullmatch(r"socials-pass-([1-9][0-9]*)-slot-(0|[1-9][0-9]*)", folder.name)
        if match:
            number, slot = map(int, match.groups())
            summary = folder / f"summary-{slot}.json"
            if number <= RETRY_PASSES and slot < JOB_COUNT and summary.is_file():
                report = json.loads(summary.read_bytes())
                previous = report.get("run_attempt")
                if (type(previous) is int and 0 < previous < attempt
                        and (report.get("slot"), report.get("round")) == (slot, number)):
                    continue
        raise ValueError("Unexpected slot or retry artifact")


def verify(directory, inventory, key, run_id, *, games, expired, out):
    paths = list(inventory)
    host = HostImport(out, inventory, expired)
    primary, final = Counter(), Counter()
    responses = {"http_403": 0, "http_429": 0}
    passes = [Counter(jobs=0, attempted=0, outstanding=0, deferred=0) for _ in range(RETRY_PASSES + 1)]
    outstanding = 0
    visited = set()
    with TemporaryDirectory() as tmp:
        scratch = Path(tmp) / "results.gz"
        for slot in range(JOB_COUNT):
            assigned = paths[slot::JOB_COUNT]
            pending = len(assigned)
            for number, stats in enumerate(passes):
                folder = directory / f"socials-pass-{number}-slot-{slot}"
                visited.add(folder)
                report = json.loads((folder / f"summary-{slot}.json").read_bytes())
                if (report["slot"], report["round"]) != (slot, number):
                    raise ValueError("Mismatched Socials pass")
                totals = pass_totals(report, len(assigned))
                for code in responses:
                    value = report["responses"][code]
                    if not count(value):
                        raise ValueError("Invalid response count")
                    responses[code] += value
                progress = report["progress"]
                deferred = progress.get("deferred", False)
                held = progress.get("held", 0)
                attempted, remaining = progress["attempted"], progress["outstanding"]
                if (type(deferred) is not bool or not count(attempted) or not count(remaining)
                        or not count(held) or (held and (not number or deferred or not attempted))
                        or attempted != (0 if deferred else pending - held) or not held <= remaining <= pending
                        or (deferred and (not number or remaining != pending))):
                    raise ValueError("Invalid pass progress")
                if not number:
                    primary.update(totals)
                stats.update(jobs=1, attempted=attempted, outstanding=remaining, deferred=int(deferred))
                pending = remaining
                retry = bool(pending and number < RETRY_PASSES and not deferred)
                if report["retry"] is not retry:
                    raise ValueError("Inconsistent retry status")
                if not retry:
                    break

            # Retry artifacts are cumulative. Count each slot's final snapshot once.
            transform(folder / f"results-{slot}.enc", scratch, key,
                      f"socials-{run_id}-{slot}-{number}", decrypt=True)
            actual = Counter(assigned=len(assigned))
            with gzip.open(scratch) as stream:
                retryable = sum(verify_record(json.loads(line), path, inventory[path],
                                              expired[path], games, actual, host)
                                for path, line in zip(assigned, stream, strict=True))
            if actual != totals or retryable != pending:
                raise ValueError("Summary does not match encrypted results")
            final.update(actual)
            outstanding += retryable

    check_extra_passes(directory, visited)
    known = sum(map(len, inventory.values()))
    return dict(slots=JOB_COUNT, primary=primary, totals={k: final[k] for k in METRICS}, exported=host.counts,
                known=known, unrefreshed=known - final["refreshed"], outstanding=outstanding, responses=responses,
                retry_jobs=sum(p["jobs"] for p in passes[1:]), passes=[p for p in passes if p["jobs"]])


def export_sync(key, run_id, attempt, tag):
    inventory, games, expired = read_worker_plan("input/channels.enc", key, run_id)
    with TemporaryDirectory() as tmp:
        payload = Path(tmp) / "sync.jsonl.gz"
        with gzip.open(payload, "wt", encoding="utf8", compresslevel=3) as out:
            write_row(out, dict(schema="socials-output-v1", run_id=run_id, run_attempt=attempt, input_tag=tag))
            result = verify(Path("passes"), inventory, key, run_id, games=games, expired=expired, out=out)
            write_row(out, {k: result["exported"][k] for k in ("channels", "new", "refreshed")})
        # Only publish after every partition and its report have been reconciled.
        transform(payload, "sync.enc", key, "socials/output/" + run_id)
    return result


def main():
    try:
        key, run_id = os.environ["BENCH_KEY"], os.environ["GITHUB_RUN_ID"]
        result = export_sync(key, run_id, int(os.environ["GITHUB_RUN_ATTEMPT"]), os.environ["INPUT_TAG"])
    except Exception:
        # Paths, URLs and provider text in exceptions are private.
        raise SystemExit("Socials sync verification failed. Check the plan and pass artifacts.") from None
    payload = json.dumps(result, sort_keys=True)
    Path("summary.json").write_text(payload + "\n")
    print(payload)
    totals = result["totals"]
    if totals["failed"] or totals["partial"] or result["unrefreshed"] or not totals["exact"]:
        print("::warning::Incomplete Socials readings. See the verified summary.")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(f"### Socials sync · {JOB_COUNT} partitions · {result['retry_jobs']} retry jobs", file=out)
            print(f"HTTP responses across all passes · {result['responses']['http_429']} rate limits (429) · "
                  f"{result['responses']['http_403']} refusals (403) · deferred checks excluded\n", file=out)
            print("|Pass|Complete|Partial|Failed|Skipped|New|Refreshed|Missing counts|Missing dates|", file=out)
            print("|---|---:|---:|---:|---:|---:|---:|---:|---:|", file=out)
            for name, t in (("Initial", result["primary"]), ("Final", totals)):
                print(f"|{name}|{t['complete']}|{t['partial']}|{t['failed']}|{t['skipped']}|"
                      f"{t['new']}|{t['refreshed']}|{t['missing']}|{t['missing_dates']}|", file=out)
            print(f"\n{totals['processed']} channels · {totals['exact']} verified readings · "
                  f"{result['unrefreshed']} of {result['known']} known videos without a refresh · "
                  f"{totals['estimated_dates']} estimated dates · {result['outstanding']} still retryable", file=out)
            exported = result["exported"]
            print(f"\nHost import · {exported['new']} new videos ({exported['matched']} matched to Steam, "
                  f"{exported['unmatched']} unmatched) · {exported['refreshed']} refreshed · "
                  f"{exported['duplicates']} duplicate and {exported['expired']} expired readings excluded", file=out)


if __name__ == "__main__":
    main()
