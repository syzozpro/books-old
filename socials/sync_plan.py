"""Validate the encrypted host inventory once and distribute a channel-only plan."""
import gzip
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from catalog_pipeline.artifact_crypto import transform
from socials.collect_channel import channel_path
from socials.inventory import known_ids


def inventory_rows(stream):
    if json.loads(next(stream)) != {"schema": "socials-inventory-v1"}:
        raise ValueError("Wrong snapshot schema")
    steam, channels, owners, inventory = set(), {}, {}, {}
    report = None
    raw_channels = raw_urls = 0
    for line in stream:
        row = json.loads(line)
        if report is not None:
            raise ValueError("Unexpected data after snapshot footer")
        if set(row) == {"id", "name"}:
            if (type(row["id"]) is not int or row["id"] <= 0 or row["id"] in steam or
                    not isinstance(row["name"], str) or not row["name"].strip()):
                raise ValueError("Invalid or duplicate Steam game")
            steam.add(row["id"])
        elif set(row) == {"handle", "video_urls"}:
            raw_channels += 1
            handle, urls = row["handle"], row["video_urls"]
            if not isinstance(handle, str) or not handle.startswith("@") or not isinstance(urls, list):
                raise ValueError("Invalid channel entry")
            path = channel_path(handle)
            if path != "/" + handle:
                raise ValueError("Noncanonical channel")
            path = channels.setdefault(path.lower(), path)
            raw_urls += len(urls)
            ids = inventory.setdefault(path, [])
            for vid in known_ids(urls):
                owner = owners.get(vid)
                if owner is None:
                    owners[vid] = path
                    ids.append(vid)
                elif owner != path:
                    raise ValueError("Conflicting video ownership")
        else:
            report = row
    if not inventory or not steam or report != {"steam": len(steam), "channels": raw_channels, "video_urls": raw_urls}:
        raise ValueError("Empty or incomplete server snapshot")
    return inventory, dict(steam=len(steam), channels=len(inventory), video_urls=len(owners),
                           duplicate_channels=raw_channels-len(inventory), duplicate_urls=raw_urls-len(owners))


def read_plan(source, key, run_id):
    with TemporaryDirectory() as temp:
        path = Path(temp) / "inventory.gz"
        transform(source, path, key, "socials/plan/" + run_id, decrypt=True)
        with gzip.open(path, "rt", encoding="utf8") as stream:
            inventory = json.load(stream)
        if not isinstance(inventory, dict) or not inventory:
            raise ValueError("Empty worker plan")
        return inventory


def prepare(source, tag, key, run_id, target):
    if not re.fullmatch(r"social-input-(?:manual|cycle)-[0-9a-f]{1,32}", tag):
        raise ValueError("Invalid release tag")
    with TemporaryDirectory() as temp:
        path = Path(temp) / "snapshot.gz"
        transform(source, path, key, "socials/input/" + tag, decrypt=True)
        with gzip.open(path, "rt", encoding="utf8") as stream:
            inventory, report = inventory_rows(stream)
        with gzip.open(path, "wt", encoding="utf8") as stream:
            json.dump(inventory, stream, separators=(",", ":"))
        transform(path, target, key, "socials/plan/" + run_id)
        return report


if __name__ == "__main__":
    try:
        totals = prepare("social.enc", os.environ["INPUT_TAG"], os.environ.pop("BENCH_KEY"),
                         os.environ["GITHUB_RUN_ID"], "channels.enc")
    except Exception as exc:
        raise SystemExit("Snapshot validation failed: " + type(exc).__name__) from None
    print(json.dumps(totals))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        print("### Verified host snapshot", file=out)
        for field, count in totals.items():
            print(f"- {field}: {count:,}", file=out)
