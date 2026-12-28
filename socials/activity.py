"""Evaluate publication dates from a completed regular-video collection."""
import calendar
from datetime import date
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog_pipeline.artifact_crypto import transform


def cutoff(today):
    year, month = divmod(today.year * 12 + today.month - 4, 12)
    month += 1
    return date(year, month, min(today.day, calendar.monthrange(year, month)[1]))


def classify(dates, today):
    # Missing/estimated readings cannot establish inactivity. A scheduled
    # premiere does not change the date of the last published video.
    published = [date.fromisoformat(d) for d in dates if d]
    latest = max((d for d in published if d <= today), default=None)
    if latest and latest > cutoff(today):
        return "active", latest.isoformat()
    if latest is None or len(published) != len(dates):
        return "unknown", None
    return "inactive", latest.isoformat()


def observations(record):
    dates = [None if v.get("release_date_estimated") else v.get("release_date")
             for v in record["videos"]]
    if record.get("errors") or not dates:
        dates.append(None)
    return dates


def main():
    key = os.environ["ACTIVITY_KEY"]
    source = os.environ["SOURCE_RUN"]
    with TemporaryDirectory() as tmp:
        payload = Path(tmp) / "activity.gz"
        transform("input/activity.enc", payload, key, "socials/activity/" + source, decrypt=True)
        with gzip.open(payload) as stream:
            plan = json.load(stream)
        today = date.fromisoformat(plan["as_of"])
        if plan["source"] != source or len(plan["dates"]) != plan["total"] or not plan["total"]:
            raise ValueError("Incomplete channel activity input")
        report = dict(source=source, as_of=today.isoformat(), cutoff=cutoff(today).isoformat(),
                      active={}, inactive={}, unknown={})
        for handle, dates in plan["dates"].items():
            state, last = classify(dates, today)
            report[state][handle] = last
        if not report["active"]:
            raise ValueError("No active channels confirmed")
        with gzip.open(payload, "wt") as stream:
            json.dump(report, stream, sort_keys=True)
        transform(payload, "activity-result.enc", key, "socials/decisions/" + os.environ["GITHUB_RUN_ID"])
        print("Cutoff", report["cutoff"], {k: len(report[k]) for k in ("active", "inactive", "unknown")})


if __name__ == "__main__":
    main()
