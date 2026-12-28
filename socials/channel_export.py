"""Reduce a complete set of encrypted collection passes to website defaults."""
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog_pipeline.artifact_crypto import transform
from socials.full_test import JOB_COUNT, RETRY_PASSES, channel_path


def final_records(directory, scratch, source, key):
    for slot in range(JOB_COUNT):
        for number in range(RETRY_PASSES + 1):
            folder = directory / f"socials-pass-{number}-slot-{slot}"
            report = json.loads((folder / f"summary-{slot}.json").read_bytes())
            if (report["slot"], report["round"]) != (slot, number):
                raise ValueError("Mismatched Socials pass")
            if report["retry"] is False:
                break
        else:
            raise ValueError("Unfinished Socials collection")
        transform(folder / f"results-{slot}.enc", scratch, key,
                  f"socials-{source}-{slot}-{number}", decrypt=True)
        count = 0
        with gzip.open(scratch) as stream:
            for line in stream:
                count += 1
                yield json.loads(line)
        totals = report["totals"]
        if count != totals["assigned"] or count != totals["processed"]:
            raise ValueError("Incomplete Socials pass")


def channel_rows(records):
    seen = set()
    unique = {}
    for record in records:
        path = record["path"]
        if path in seen or channel_path("https://www.youtube.com" + path) != path:
            raise ValueError("Duplicate or invalid channel path")
        seen.add(path)
        if record.get("error") or record.get("skipped"):
            continue
        channel = record["channel"]
        # Source identity resolves aliases inside the runner only.
        identity = channel["channel_id"]
        if not identity:
            raise ValueError("Missing source identity")
        handle = path.removeprefix("/@").removeprefix("/channel/")
        row = dict(id=handle, name=channel["name"].strip() or handle,
                   subscriber_count=channel["subscriber_count"],
                   total_videos=channel["total_videos"], icon_url=channel["icon_url"])
        candidate = (path.startswith("/@"), record["collected_at"], handle)
        if identity not in unique or candidate > unique[identity][0]:
            unique[identity] = (candidate, row)
    rows = sorted((row for _, row in unique.values()), key=lambda row: row["id"])
    if not rows or len({r["id"].casefold() for r in rows}) != len(rows):
        raise ValueError("Empty or ambiguous channel catalog")
    return rows


def main():
    source = os.environ["SOURCE_RUN"]
    with TemporaryDirectory() as tmp:
        records = final_records(Path("passes"), Path(tmp) / "pass.gz", source, os.environ["BENCH_KEY"])
        rows = channel_rows(records)
        payload = Path(tmp) / "channels.jsonl.gz"
        with gzip.open(payload, "wt", encoding="utf-8") as output:
            print(json.dumps(dict(version=1, platform="youtube", source=source, count=len(rows))), file=output)
            for row in rows:
                print(json.dumps(row, ensure_ascii=False, separators=(",", ":")), file=output)
        transform(payload, "channels.enc", os.environ["STEAM_SYNC_TOKEN"],
                  "socials/channels/" + os.environ["GITHUB_RUN_ID"])
        print(f"Exported {len(rows)} unique YouTube channels")


if __name__ == "__main__":
    main()
