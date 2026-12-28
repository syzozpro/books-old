"""Prepare the encrypted, run-scoped channel inventory and Steam title index."""
import gzip
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from catalog_pipeline.artifact_crypto import transform
from socials.collect_channel import channel_path
from socials.description_match import DescriptionProfiles
from socials.inventory import checked_id, known_ids


class SteamGames(dict):
    """Keep the AppID-to-title interface while exposing optional matcher terms."""

    def __init__(self):
        super().__init__()
        self.profiles = {}
        self.years = {}
        self.common_terms = frozenset()


def checked_common_terms(terms):
    if (not isinstance(terms, list) or len(terms) > 100_000
            or any(not isinstance(t, str) or not 1 <= len(t) <= 64 or t != t.lower() for t in terms)):
        raise ValueError("Invalid common Steam terms")
    unique = frozenset(terms)
    if len(unique) != len(terms):
        raise ValueError("Duplicate common Steam term")
    return unique


def checked_profiles(pairs, catalog):
    profiles = {}
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Invalid Steam profile record")
        appid, terms = pair
        if (type(appid) is not int or appid not in catalog or appid in profiles
                or not isinstance(terms, list) or len(terms) > 16
                or any(not isinstance(term, str) or not 4 <= len(term) <= 40
                       or not term.isalpha() or term.casefold() != term for term in terms)
                or len(set(terms)) != len(terms)):
            raise ValueError("Invalid Steam description profile")
        profiles[appid] = terms
    return profiles


def add_game(games, appid, title, year=None):
    if (type(appid) is not int or not 1 <= appid <= 4294967295 or appid in games or
            not isinstance(title, str) or not title.strip()):
        raise ValueError("Invalid or duplicate Steam game")
    games[appid] = title
    if year is not None:
        if type(year) is not int or not 1900 <= year <= 2099:
            raise ValueError("Invalid Steam release year")
        games.years[appid] = year


def snapshot(stream, *, descriptions=None):
    if json.loads(next(stream, "null")) != {"schema": "socials-inventory-v1"}:
        raise ValueError("Wrong snapshot schema")
    steam, channels, owners, inventory, expired = SteamGames(), {}, {}, {}, {}
    report = None
    raw_channels = raw_urls = raw_expired = 0
    for number, line in enumerate(stream, 2):
        row = json.loads(line)
        if not isinstance(row, dict) or report is not None:
            raise ValueError("Unexpected snapshot data")
        if set(row) == {"common_terms"}:
            if number != 2:
                raise ValueError("Common Steam terms must immediately follow the schema")
            steam.common_terms = checked_common_terms(row["common_terms"])
        elif set(row) - {"description", "year"} == {"id", "name"}:
            add_game(steam, row["id"], row["name"], row.get("year"))
            description = row.get("description", "")
            if not isinstance(description, str):
                raise ValueError("Invalid Steam description")
            if descriptions is not None and description.strip():
                descriptions[row["id"]] = description
        elif set(row) - {"expired_video_ids"} == {"handle", "video_urls"}:
            raw_channels += 1
            handle, urls, retired = row["handle"], row["video_urls"], row.get("expired_video_ids", [])
            if (not isinstance(handle, str) or not handle.startswith("@") or
                    not isinstance(urls, list) or not isinstance(retired, list)):
                raise ValueError("Invalid channel entry")
            path = channel_path(handle)
            if path != "/" + handle:
                raise ValueError("Noncanonical channel")
            path = channels.setdefault(path.lower(), path)
            raw_urls += len(urls)
            raw_expired += len(retired)
            for is_expired, target, videos in ((False, inventory, known_ids(urls)),
                                               (True, expired, map(checked_id, retired))):
                ids = target.setdefault(path, [])
                for vid in videos:
                    owner = owners.get(vid)
                    if owner is None:
                        owners[vid] = (path, is_expired)
                        ids.append(vid)
                    elif owner != (path, is_expired):
                        raise ValueError("Conflicting video ownership or expiration")
        else:
            report = row
    expected = dict(steam=len(steam), channels=raw_channels, video_urls=raw_urls)
    if raw_expired or (report and "expired_video_ids" in report):
        expected["expired_video_ids"] = raw_expired
    if not inventory or not steam or report != expected or any(type(n) is not int for n in report.values()):
        raise ValueError("Empty or incomplete server snapshot")
    live = sum(map(len, inventory.values()))
    totals = dict(steam=len(steam), channels=len(inventory), video_urls=live,
                  duplicate_channels=raw_channels-len(inventory), duplicate_urls=raw_urls-live)
    if "expired_video_ids" in expected:
        totals["expired_video_ids"] = len(owners) - live
    return inventory, steam, expired, totals


def inventory_rows(stream):
    inventory, _, _, report = snapshot(stream)
    return inventory, report


def _load(source, key, run_id):
    with TemporaryDirectory() as temp:
        path = Path(temp) / "inventory.gz"
        transform(source, path, key, "socials/plan/" + run_id, decrypt=True)
        with gzip.open(path, "rt", encoding="utf8") as stream:
            plan = json.load(stream)
    if not isinstance(plan, dict) or not plan:
        raise ValueError("Empty worker plan")
    return plan


def read_plan(source, key, run_id):
    """Inventory-only readers also accept historical channel-only artifacts."""
    plan = _load(source, key, run_id)
    if "schema" not in plan:
        return plan
    return _worker_data(plan)[0]


def read_worker_plan(source, key, run_id):
    return _worker_data(_load(source, key, run_id))


def _worker_data(plan):
    if (set(plan) - {"profiles", "profile_anchors", "common_terms"} != {"schema", "games", "inventory", "expired"}
            or plan["schema"] != "socials-plan-v2"
            or not isinstance(plan["games"], list) or not plan["games"]):
        raise ValueError("Missing worker catalog")
    games = SteamGames()
    if "common_terms" in plan:
        games.common_terms = checked_common_terms(plan["common_terms"])
    for pair in plan["games"]:
        if not isinstance(pair, list) or len(pair) not in (2, 3):
            raise ValueError("Invalid Steam title record")
        add_game(games, *pair)
    if "profiles" in plan:
        if not isinstance(plan["profiles"], list):
            raise ValueError("Invalid Steam profiles")
        games.profiles = checked_profiles(plan["profiles"], games)
    if "profile_anchors" in plan:
        if "profiles" not in plan:
            raise ValueError("Missing Steam profiles for anchor counts")
        games.profiles = DescriptionProfiles(games.profiles, plan["profile_anchors"])
    inventory, expired = plan["inventory"], plan["expired"]
    if (not isinstance(inventory, dict) or not inventory or not isinstance(expired, dict)
            or inventory.keys() != expired.keys()
            or any(not isinstance(ids, list) for group in (inventory, expired) for ids in group.values())):
        raise ValueError("Incomplete channel assignments")
    return inventory, games, expired


def prepare(source, tag, key, run_id, target):
    if not re.fullmatch(r"social-input-(?:manual|cycle)-[0-9a-f]{1,32}", tag):
        raise ValueError("Invalid release tag")
    with TemporaryDirectory() as temp:
        path = Path(temp) / "snapshot.gz"
        transform(source, path, key, "socials/input/" + tag, decrypt=True)
        descriptions = {}
        with gzip.open(path, "rt", encoding="utf8") as stream:
            inventory, games, expired, report = snapshot(stream, descriptions=descriptions)
        # Workers only need years to break ties between identical normalized names.
        from collections import Counter
        from socials.steam_match import title_key
        keys = {appid: title_key(name) for appid, name in games.items()}
        counts = Counter(keys.values())
        rows = [(i, name, games.years[i]) if i in games.years and counts[keys[i]] > 1
                else (i, name) for i, name in games.items()]
        del keys, counts
        plan = dict(schema="socials-plan-v2", games=rows, inventory=inventory, expired=expired)
        if games.common_terms:
            plan["common_terms"] = sorted(games.common_terms)
        if descriptions:
            from socials.description_match import compact_profiles
            profiles = compact_profiles(descriptions)
            if not isinstance(profiles, dict):
                raise ValueError("Invalid Steam profiles")
            plan["profiles"] = list(checked_profiles(profiles.items(), descriptions).items())
            if isinstance(profiles, DescriptionProfiles):
                plan["profile_anchors"] = [profiles.anchor_counts[i] for i in profiles]
            del descriptions, profiles
        with gzip.open(path, "wt", encoding="utf8") as stream:
            json.dump(plan, stream, separators=(",", ":"), ensure_ascii=False)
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
