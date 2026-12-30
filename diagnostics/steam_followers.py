"""Test game followers from the official game group's public JSON response."""
import json
import os
import time
from collections import Counter
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import steam_rankings
from catalog_pipeline.steam import fetch_items


def sample():
    ids = dict.fromkeys([5547240, 1177980, 2852140])
    games = []
    checked = set()
    for start in (0, 100):
        page = steam_rankings.fetch("popularwishlistfile", start, deadline=time.monotonic()+90)
        for row in page["rows"]:
            if row["appid"]:
                ids[int(row["appid"])] = None
        pending = [i for i in ids if i not in checked]
        for offset in range(0, len(pending), 50):
            batch = pending[offset:offset+50]
            items = fetch_items(batch)
            checked.update(batch)
            for appid in batch:
                item = items.get(appid, {})
                if (item.get("success") == 1 and item.get("appid") == appid
                        and item.get("item_type") == 0 and item.get("type") == 0):
                    games.append(appid)
                    if len(games) == 100:
                        return games
                else:
                    print("Excluded non-game or unverified app", appid, item.get("type"))
    raise ValueError("Insufficient distinct Steam apps")


class MissingCount(ValueError):
    pass


def read_count(data, appid):
    if not isinstance(data, dict) or data.get("success") != 1:
        raise MissingCount("invalid_response")
    if data.get("appid") != appid or data.get("is_ogg") is not True:
        raise MissingCount("wrong_game_group")
    count = data.get("member_count")
    if type(count) is not int or count < 0:
        raise MissingCount("invalid_count")
    return count


def followers(appid):
    url = f"https://steamcommunity.com/ogg/{appid}/ajaxgetvanityandclanid/"
    headers = {"User-Agent": "SyzozCatalog/2.0", "X-Requested-With": "XMLHttpRequest"}
    with urlopen(Request(url, headers=headers), timeout=12) as response:
        return read_count(json.loads(response.read(100_000)), appid)


def collect(ids):
    rows, events = [], Counter()
    started = time.monotonic()
    for appid in ids:
        reason = None
        try:
            count = followers(appid)
        except HTTPError as error:
            reason = f"http_{error.code}"
            if error.code == 429:
                print("Steam Community returned 429. Retry-After:", error.headers.get("Retry-After"))
            error.close()
        except MissingCount as error:
            reason = str(error)
        except (ValueError, OSError, HTTPException) as error:
            reason = type(error).__name__
        events[reason or "ok"] += 1
        if reason:
            rows.append({"appid":appid, "followers":None, "error":reason})
            print("No confirmed count", appid, reason)
        else:
            rows.append({"appid":appid, "followers":count})
        if len(rows) <= 3 or len(rows)%10 == 0 or reason:
            print(f"{len(rows)}/{len(ids)} games", dict(events))
        if reason in ("http_429", "http_403"):
            break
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
