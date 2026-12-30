"""Read only the game group's aggregate member count. Never save member IDs."""
import json
import os
import re
import time
from collections import Counter
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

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


SEARCH = "https://steamcommunity.com/search/groups/"
HEADERS = {"User-Agent": "SyzozCatalog/2.0", "Accept-Language": "en-US,en;q=0.9"}


class MissingCount(ValueError):
    pass


def read_count(data, appid):
    if data.get("success") != 1 or data.get("search_filter") != "groups":
        raise MissingCount("search_error")
    if str(data.get("search_text")) != str(appid):
        raise MissingCount("wrong_query")
    matches = []
    for row in data.get("html", "").split('class="search_row group">')[1:]:
        if "search_gamegroup_avatar_holder" not in row:
            continue
        link = re.search(r'<a class="searchPersonaName" href="https://steamcommunity\.com/app/(\d+)/?"', row)
        if not link or link[1] != str(appid):
            continue
        count = re.search(r'>([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)</span>\s+members? in this group\b', row)
        if not count:
            raise MissingCount("missing_count")
        matches.append(int(count[1].replace(",", "")))
    if len(matches) != 1:
        raise MissingCount("ambiguous" if matches else "no_exact_hub")
    return matches[0]


def game_search():
    browser = build_opener(HTTPCookieProcessor(CookieJar()))
    with browser.open(Request(SEARCH, headers=HEADERS), timeout=12) as response:
        match = re.search(rb'g_sessionID\s*=\s*"([a-zA-Z0-9]+)"', response.read(500_000))
    if not match:
        raise MissingCount("no_anonymous_session")

    def followers(appid):
        params = urlencode({"text": str(appid), "filter": "groups", "sessionid": match[1],
                            "steamid_user": "", "page": 1})
        request = Request("https://steamcommunity.com/search/SearchCommunityAjax?" + params,
                          headers={**HEADERS, "Referer": SEARCH, "X-Requested-With": "XMLHttpRequest"})
        with browser.open(request, timeout=12) as response:
            return read_count(json.loads(response.read(1_000_000)), appid)
    return followers


def cooldown(header):
    if not header:
        return 30
    if header.isdigit():
        return max(30, int(header))
    try:
        return max(30, parsedate_to_datetime(header).timestamp() - time.time() + 1)
    except (ValueError, TypeError, OverflowError):
        return 30


def collect(ids, previous=None):
    previous = previous or {}
    rows, events = [], Counter()
    started = time.monotonic()
    followers = game_search()
    stop = False
    reused = 0
    last = None
    for appid in ids:
        if appid in previous:
            rows.append({"appid":appid, "followers":previous[appid]})
            reused += 1
            continue
        if stop or time.monotonic()-started > 850:
            break
        if last is not None:
            time.sleep(max(0, last + 4 - time.monotonic()))
        for attempt in range(2):
            last = time.monotonic()
            try:
                count = followers(appid)
                rows.append({"appid":appid, "followers":count})
                events["ok"] += 1
                break
            except HTTPError as error:
                reason = f"http_{error.code}"
                events[reason] += 1
                delay = max(90, cooldown(error.headers.get("Retry-After")))
                error.close()
                if error.code == 429:
                    if attempt == 0 and delay <= 300 and time.monotonic()-started+delay < 850:
                        print(f"Steam Community returned 429. Waiting {delay:.1f}s before retry.")
                        time.sleep(delay)
                        continue
                    stop = True
                elif error.code == 403:
                    stop = True
            except MissingCount as error:
                reason = str(error)
                events[reason] += 1
            except (ValueError, OSError, HTTPException) as error:
                reason = type(error).__name__
                events[reason] += 1
            rows.append({"appid":appid, "followers":None, "error":reason})
            print("No confirmed count", appid, reason)
            break
        if len(rows) <= 3 or len(rows)%10 == 0 or stop:
            print(f"{len(rows)}/{len(ids)} games", dict(events))
    return {"requested":len(ids), "attempted":len(rows)-reused, "reused":reused, "readings":events["ok"]+reused,
            "unattempted":len(ids)-len(rows), "responses":dict(events),
            "seconds":round(time.monotonic()-started, 2)}, rows


def main():
    previous = {}
    source = Path("previous/steam-followers.json")
    if source.exists():
        for row in json.loads(source.read_text())["games"]:
            if type(row.get("followers")) is int and row["followers"] >= 0:
                previous[row["appid"]] = row["followers"]
    summary, rows = collect(sample(), previous)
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
