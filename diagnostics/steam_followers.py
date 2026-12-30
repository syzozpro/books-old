"""Read only the game group's aggregate member count. Never save member IDs."""
import json
import os
import time
from collections import Counter
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import steam_rankings


def sample():
    ids = dict.fromkeys([5547240, 1177980, 2852140])
    for start in (0, 100):
        page = steam_rankings.fetch("popularwishlistfile", start, deadline=time.monotonic()+90)
        for row in page["rows"]:
            if row["appid"]:
                ids[int(row["appid"])] = None
            if len(ids) == 100:
                return list(ids)
    raise ValueError("Insufficient distinct Steam apps")


def read_count(stream):
    # Stop at the metadata, before the members list.
    parser = ET.XMLPullParser(["start", "end"])
    path = []
    for _ in range(64):
        chunk = stream.read(1024)
        if not chunk:
            break
        parser.feed(chunk)
        for event, element in parser.read_events():
            if event == "start":
                path.append(element.tag)
                if path[0] != "memberList" or element.tag == "members":
                    raise ValueError("missing_count")
            else:
                if path in (["memberList", "memberCount"], ["memberList", "groupDetails", "memberCount"]):
                    value = (element.text or "").strip()
                    if not value.isascii() or not value.isdecimal():
                        raise ValueError("invalid_count")
                    return int(value)
                path.pop()
    raise ValueError("missing_count")


def followers(appid):
    url = f"https://steamcommunity.com/games/{int(appid)}/memberslistxml/?xml=1"
    with urlopen(Request(url, headers={"User-Agent":"SyzozCatalog/2.0"}), timeout=12) as response:
        target = urlsplit(response.url)
        if target.hostname != "steamcommunity.com" or target.scheme != "https" or "memberslistxml" not in target.path:
            raise ValueError("unexpected_redirect")
        return read_count(response)


def cooldown(header):
    if not header:
        return 30
    if header.isdigit():
        return max(30, int(header))
    try:
        return max(30, parsedate_to_datetime(header).timestamp() - time.time() + 1)
    except (ValueError, TypeError, OverflowError):
        return 30


def collect(ids):
    rows, events = [], Counter()
    started = time.monotonic()
    stop = False
    for appid in ids:
        if stop or time.monotonic()-started > 420:
            break
        if rows:
            time.sleep(1)
        for attempt in range(2):
            try:
                count = followers(appid)
                rows.append({"appid":appid, "followers":count})
                events["ok"] += 1
                break
            except HTTPError as error:
                reason = f"http_{error.code}"
                events[reason] += 1
                delay = cooldown(error.headers.get("Retry-After"))
                error.close()
                if error.code == 429:
                    if attempt == 0 and delay <= 120 and time.monotonic()-started+delay < 420:
                        print(f"Steam Community returned 429. Waiting {delay:.1f}s before retry.")
                        time.sleep(delay)
                        continue
                    stop = True
                elif error.code == 403:
                    stop = True
            except (ValueError, ET.ParseError, OSError, HTTPException) as error:
                reason = type(error).__name__
                events[reason] += 1
            rows.append({"appid":appid, "followers":None, "error":reason})
            break
        if len(rows) <= 3 or len(rows)%10 == 0 or stop:
            print(f"{len(rows)}/{len(ids)} games", dict(events))
    return {"requested":len(ids), "attempted":len(rows), "readings":events["ok"],
            "unattempted":len(ids)-len(rows), "responses":dict(events),
            "seconds":round(time.monotonic()-started, 2)}, rows


def main():
    summary, rows = collect(sample())
    print(json.dumps(summary))
    Path("steam-followers.json").write_text(json.dumps({"summary":summary, "games":rows}, indent=2))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as report:
            print("### Steam follower counts", json.dumps(summary), "", "Steam App ID | Followers", "---|---:", sep="\n", file=report)
            for row in rows:
                print(row["appid"], "|", row.get("error", row["followers"]), file=report)
    if summary["readings"] != summary["requested"]:
        raise SystemExit("Incomplete sample. Missing counts were not saved as zero.")


if __name__ == "__main__":
    main()
