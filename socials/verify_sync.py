"""Verify the encrypted Socials sync in Actions. Only aggregate counts leave the runner."""
from collections import Counter
from datetime import date
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog_pipeline.artifact_crypto import transform
from socials.full_test import JOB_COUNT, RETRY_PASSES, SKIPPED, Sample
from socials.inventory import split_videos, video_id
from socials.sync_plan import read_plan


METRICS = (
    "assigned", "processed", "complete", "partial", "failed", "skipped", "playlist",
    "videos", "short", "exact", "new", "refreshed", "missing", "dated",
    "estimated_dates", "missing_dates",
)
NEW_FIELDS = {"video_id", "views", "title", "thumbnail_url", "video_url", "release_date"}


def count(value):
    return type(value) is int and value >= 0


def check_new(video):
    if (set(video) - {"release_date_estimated"} != NEW_FIELDS
            or video_id(video["video_url"]) != video["video_id"]
            or not video["title"].strip() or not video["thumbnail_url"].startswith("https://")):
        raise ValueError("Invalid new video metadata")
    published = video["release_date"]
    if published is not None and date.fromisoformat(published).isoformat() != published:
        raise ValueError("Invalid publication date")
    if "release_date_estimated" in video and (video["release_date_estimated"] is not True or not published):
        raise ValueError("Invalid estimated date")


def verify_record(record, path, known, totals):
    if record["path"] != path:
        raise ValueError("Channel assignment mismatch")
    # Restore checks the count-only schemas, nonnegative readings and coverage of
    # every known ID, including missing readings recorded explicitly as errors.
    sample = Sample.restore(record, known)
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
            or not count(sample.discovered) or sample.discovered > len(sample.rows)
            or sample.source not in ("playlist", "videos")
            or not isinstance(sample.errors, dict)
            or any(not isinstance(code, str) or not code for code in sample.errors.values())):
        raise ValueError("Invalid channel checkpoint")
    new_rows, refresh = split_videos(sample.rows, known)
    if sample.rows != new_rows + [{"video_id": vid} for vid in refresh]:
        raise ValueError("Invalid video assignment order")
    new = [v for vid, v in sample.videos.items() if vid not in sample.known]
    for video in new:
        check_new(video)
    missing_dates = sum(v["release_date"] is None for v in new)
    totals.update(exact=len(sample.videos), new=len(new), refreshed=len(sample.videos) - len(new),
                  missing=len(sample.errors), missing_dates=missing_dates, dated=len(new) - missing_dates,
                  estimated_dates=sum(v.get("release_date_estimated", False) for v in new),
                  short=int(sample.discovered < 100))
    totals[sample.source] += 1
    totals["partial" if sample.errors or missing_dates else "complete"] += 1
    return sample.needs_retry()


def pass_totals(report, assigned):
    # Never echo arbitrary strings or keys from a pass summary.
    totals = Counter({key: report["totals"].get(key, 0) for key in METRICS})
    if (not all(map(count, totals.values()))
            or totals["assigned"] != assigned or totals["processed"] != assigned
            or totals["complete"] + totals["partial"] + totals["failed"] + totals["skipped"] != assigned
            or totals["new"] + totals["refreshed"] != totals["exact"]
            or totals["dated"] + totals["missing_dates"] != totals["new"]
            or totals["estimated_dates"] > totals["dated"]):
        raise ValueError("Invalid pass totals")
    return totals


def verify(directory, inventory, key, run_id):
    paths = list(inventory)
    primary, final = Counter(), Counter()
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
                progress = report["progress"]
                deferred = progress.get("deferred", False)
                attempted, remaining = progress["attempted"], progress["outstanding"]
                if (type(deferred) is not bool or not count(attempted) or not count(remaining)
                        or attempted != (0 if deferred else pending) or remaining > pending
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
                retryable = sum(verify_record(json.loads(line), path, inventory[path], actual)
                                for path, line in zip(assigned, stream, strict=True))
            if actual != totals or retryable != pending:
                raise ValueError("Summary does not match encrypted results")
            final.update(actual)
            outstanding += retryable

    if set(directory.glob("socials-pass-*")) != visited:
        raise ValueError("Unexpected slot or retry artifact")
    known = sum(map(len, inventory.values()))
    return dict(slots=JOB_COUNT, primary=primary, totals={k: final[k] for k in METRICS},
                known=known, unrefreshed=known - final["refreshed"], outstanding=outstanding,
                retry_jobs=sum(p["jobs"] for p in passes[1:]), passes=[p for p in passes if p["jobs"]])


def main():
    try:
        key, run_id = os.environ["BENCH_KEY"], os.environ["GITHUB_RUN_ID"]
        inventory = read_plan("input/channels.enc", key, run_id)
        result = verify(Path("passes"), inventory, key, run_id)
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
            print("|Pass|Complete|Partial|Failed|Skipped|New|Refreshed|Missing counts|Missing dates|", file=out)
            print("|---|---:|---:|---:|---:|---:|---:|---:|---:|", file=out)
            for name, t in (("Initial", result["primary"]), ("Final", totals)):
                print(f"|{name}|{t['complete']}|{t['partial']}|{t['failed']}|{t['skipped']}|"
                      f"{t['new']}|{t['refreshed']}|{t['missing']}|{t['missing_dates']}|", file=out)
            print(f"\n{totals['processed']} channels · {totals['exact']} verified readings · "
                  f"{result['unrefreshed']} of {result['known']} known videos without a refresh · "
                  f"{totals['estimated_dates']} estimated dates · {result['outstanding']} still retryable", file=out)


if __name__ == "__main__":
    main()
