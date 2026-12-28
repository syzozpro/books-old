"""Collect public YouTube channels in parallel, saving one JSON file per channel."""
import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import threading
from time import perf_counter, sleep
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


SITE = "https://www.youtube.com"
JOB_COUNT = 60
CHANNELS_PER_JOB = 50
MAX_REQUESTS = 50
PAGE_SIZE = 30
VIDEO_DETAILS = ("/youtubei/v1/player?prettyPrint=false&fields=videoDetails(videoId,title,viewCount,thumbnail),"
                 "microformat/playerMicroformatRenderer/publishDate")
VIDEO_WITH_DESCRIPTION = VIDEO_DETAILS.replace("viewCount,thumbnail", "viewCount,thumbnail,shortDescription")
DESCRIPTION_ROWS = (
    "engagementPanels/engagementPanelSectionListRenderer/content/structuredDescriptionContentRenderer/"
    "items/itemSectionRenderer/contents/linearLayoutViewModel/items/listViewModel/listItems/listItemViewModel"
)
CARD_ROWS = (DESCRIPTION_ROWS.split("/linearLayoutViewModel/")[0] +
             "/cardViewModel/bodyContent/heroCardBodyViewModel/bodyContent/"
             "linearLayoutViewModel/items/contentMetadataViewModel")
VIDEO_METADATA = (
    "/youtubei/v1/next?prettyPrint=false&fields=currentVideoEndpoint/watchEndpoint/videoId,"
    "contents/twoColumnWatchNextResults/results/results/contents("
    "videoPrimaryInfoRenderer(title,viewCount/videoViewCountRenderer/originalViewCount,dateText),"
    "videoSecondaryInfoRenderer/attributedDescription(content,commandRuns("
    "startIndex,length,onTap/innertubeCommand/urlEndpoint/url))),"
    f"{DESCRIPTION_ROWS}(title/content,trailingLabel/content),"
    f"{CARD_ROWS}/metadataRows/metadataParts/text/content"
)
METADATA_QUERY = "/youtubei/v1/updated_metadata?prettyPrint=false&fields="
VIEW_FIELDS = ("frameworkUpdates/entityBatchUpdate/mutations/payload/"
               "viewCountEntity(viewCountNumber,unlabeledViewCountValue)")
VIDEO_DATE = METADATA_QUERY + "actions/updateDateTextAction/dateText"
VIDEO_STATS = VIDEO_DATE + "," + VIEW_FIELDS
VIDEO_VIEWS = METADATA_QUERY + VIEW_FIELDS
VIDEO_COUNTER = (
    "/youtubei/v1/next?prettyPrint=false&fields=currentVideoEndpoint/watchEndpoint/videoId,"
    "contents/twoColumnWatchNextResults/results/results/contents/"
    "videoPrimaryInfoRenderer/viewCount/videoViewCountRenderer/originalViewCount"
)
PAGE_FIELDS = (
    "onResponseReceivedActions/appendContinuationItemsAction/continuationItems("
    "richItemRenderer/content(lockupViewModel/contentId,videoRenderer/videoId),"
    "continuationItemRenderer/continuationEndpoint/continuationCommand/token)"
)
local = threading.local()


def fetch(path, payload=None):
    if not hasattr(local, "session"):
        session = requests.Session()
        session.headers["Accept-Language"] = "en-US,en;q=0.9"
        retry = Retry(total=2, backoff_factor=1, status_forcelist=(502, 503, 504),
                      allowed_methods={"GET", "POST"})
        session.mount("https://", HTTPAdapter(max_retries=0 if getattr(local, "defer_retries", False) else retry))
        local.session = session
    response = local.session.request("POST" if payload else "GET", SITE + path,
                                     json=payload, timeout=(8, 25))
    response.raise_for_status()
    return response.json() if payload else response.content.decode("utf-8")


def channel_path(value):
    value = value.strip()
    if value.startswith("@"):
        value = SITE + "/" + value
    url = urlsplit(value if "://" in value else "https://" + value)
    if url.hostname not in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        raise ValueError("Expected a YouTube channel URL or @handle")
    path = unicodedata.normalize("NFC", unquote(url.path))
    if path.startswith("/@"):
        handle = path.split("/")[1][1:]
        if handle and all(c.isalnum() or c in "._-·" or unicodedata.category(c).startswith("M")
                          for c in handle):
            return "/@" + handle
    match = re.match(r"^/channel/(UC[a-zA-Z0-9_-]{22})(?:/|$)", path)
    if match:
        return "/channel/" + match[1]
    raise ValueError("Use a /@handle or /channel/ID link")


def embedded(html, key):
    marker = re.search(key + r"\s*", html)
    if not marker:
        raise ValueError(f"Missing public page data ({key})")
    return json.JSONDecoder().raw_decode(html, marker.end())[0]


def initial_data(html):
    """YouTube serves both standalone JSON script elements and JS assignments."""
    for marker in (
        r'\bytInitialData\s*=',
        r'''window\s*\[\s*["']ytInitialData["']\s*\]\s*=''',
        r'''<script\b[^>]*\sid=["']yt-initial-data["'][^>]*>''',
    ):
        try:
            return embedded(html, marker)
        except ValueError:
            continue
    raise ValueError("Missing channel or video JSON")


def find(obj, name):
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        obj = obj.values()
    elif not isinstance(obj, list):
        return None
    for child in obj:
        found = find(child, name)
        if found is not None:
            return found
    return None


def count(label):
    match = re.match(r"([\d,.]+)\s*([KMB]?)\b", label.strip(), re.I)
    if not match:
        raise ValueError(f"Unrecognized count {label!r}")
    scale = {"": 1, "K": 1000, "M": 1000000, "B": 1000000000}[match[2].upper()]
    return int(Decimal(match[1].replace(",", "")) * scale)


def browse(context, token, fields=None):
    query = "&fields=" + fields if fields else ""
    return fetch("/youtubei/v1/browse?prettyPrint=false" + query,
                 {"context": context, "continuation": token})


def latest_ids(items, context, limit):
    ids, tokens = set(), set()
    while True:
        token = None
        for item in items:
            if "continuationItemRenderer" in item:
                token = find(item, "continuationCommand")["token"]
                continue
            content = item.get("richItemRenderer", {}).get("content", {})
            video_id = (content.get("lockupViewModel", {}).get("contentId")
                        or content.get("videoRenderer", {}).get("videoId"))
            if video_id and video_id not in ids and re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
                ids.add(video_id)
                yield video_id
                if len(ids) == limit:
                    return
        if not token:
            return
        if token in tokens:
            raise ValueError("Repeated page while loading videos")
        tokens.add(token)
        page = browse(context, token, PAGE_FIELDS)
        items = find(page, "continuationItems")
        if not items:
            raise ValueError("Could not read the next video page")


def playlist_videos(channel_id, limit):
    if not re.fullmatch(r"UC[\w-]{22}", channel_id):
        raise ValueError("Invalid YouTube channel ID")
    playlist = "UULF" + channel_id[2:]
    html = fetch("/playlist?list=" + playlist + "&hl=en&gl=US")
    data = initial_data(html)
    header = data.get("header", {}).get("playlistHeaderRenderer", {})
    if header.get("playlistId") != playlist:
        raise ValueError("Unexpected playlist")
    section = find(data["contents"], "itemSectionRenderer") or {}
    rows = {}
    for item in section.get("contents", []):
        card = item.get("lockupViewModel", {})
        if card.get("contentType") != "LOCKUP_CONTENT_TYPE_VIDEO":
            continue
        vid = card["contentId"]
        title = card["metadata"]["lockupMetadataViewModel"]["title"]["content"].strip()
        images = card["contentImage"]["thumbnailViewModel"]["image"]["sources"]
        image = max(images, key=lambda img: img.get("width", 0))["url"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", vid) or not title or not image.startswith("https://"):
            raise ValueError("Incomplete playlist entry")
        rows[vid] = {"video_id": vid, "title": title, "thumbnail_url": image,
                     "video_url": SITE + "/watch?v=" + vid}
        if len(rows) == limit:
            break
    if len(rows) < limit:
        total = count(header["numVideosText"]["runs"][0]["text"])
        if not rows or len(rows) < total:
            raise ValueError("Incomplete playlist")
    return list(rows.values())


def date_text(value):
    if isinstance(value, dict):
        value = value.get("simpleText") or "".join(r.get("text", "") for r in value.get("runs", []))
    return value.strip() if isinstance(value, str) else ""


def release_date(value):
    """Use the date YouTube displays, never the collection timestamp."""
    value = date_text(value)
    try:
        if re.match(r"^\d{4}-\d\d-\d\d(?:T|$)", value):
            return date.fromisoformat(value[:10]).isoformat()
        match = re.search(r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b", value)
        if match:
            fmt = "%b" if len(match[1]) == 3 else "%B"
            return datetime.strptime(" ".join(match.groups()), fmt + " %d %Y").date().isoformat()
    except ValueError:
        pass
    return None


def relative_release_date(value, now=None):
    """Estimate recent dates only, in the same Pacific calendar as YouTube publishDate."""
    text = re.sub(r"^premiered\s+", "", date_text(value).lower())
    current = now or datetime.now(timezone.utc)
    pacific = ZoneInfo("America/Los_Angeles")
    if text in ("today", "just now", "yesterday"):
        days = 1 if text == "yesterday" else 0
        return (current.astimezone(pacific).date() - timedelta(days=days)).isoformat()
    match = re.fullmatch(r"(\d{1,3}|an?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d)\s+ago", text)
    if not match:
        return None
    n = int(match[1]) if match[1].isdigit() else 1
    seconds = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2][0]]
    if seconds > 7 * 86400:
        return None
    instant = current.astimezone(timezone.utc) - timedelta(seconds=seconds)
    return instant.astimezone(pacific).date().isoformat()


def release_fields(value):
    exact = release_date(value)
    if exact:
        return {"release_date": exact}
    estimate = relative_release_date(value)
    if estimate:
        return {"release_date": estimate, "release_date_estimated": True}
    return {"release_date": None}


def exact_views(data):
    entity = find(data, "viewCountEntity")
    if not isinstance(entity, dict):
        raise ValueError("Missing view count entity")
    value = entity.get("viewCountNumber")
    if value is None:
        label = entity.get("unlabeledViewCountValue")
        text = label.get("simpleText") if isinstance(label, dict) else None
        if isinstance(text, str) and re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+", text):
            value = text.replace(",", "")
    if not re.fullmatch(r"[0-9]+", str(value)):
        raise ValueError("Missing exact views")
    return int(value)


def video_views(video_id, context):
    """The quick counter can be absent even on a public zero-view video."""
    payload = {"context": context, "videoId": video_id}
    data = fetch(VIDEO_VIEWS, payload)
    try:
        return exact_views(data)
    except ValueError:
        # Only a successful response with no exact count reaches this path.
        # Neither request includes titles, descriptions or thumbnail data.
        extra = fetch(VIDEO_COUNTER, payload)
        endpoint = extra.get("currentVideoEndpoint") if isinstance(extra, dict) else None
        watch = endpoint.get("watchEndpoint") if isinstance(endpoint, dict) else None
        if not isinstance(watch, dict) or watch.get("videoId") != video_id:
            raise ValueError("Missing or mismatched video identity") from None
        primary = find(extra.get("contents"), "videoPrimaryInfoRenderer")
        counter = find(primary, "videoViewCountRenderer")
        count = counter.get("originalViewCount") if isinstance(counter, dict) else None
        if not re.fullmatch(r"[0-9]+", str(count)):
            raise ValueError("No confirmed counter for requested video") from None
        return int(count)


def video_date(video_id, context):
    """Repair a publication date without fetching the watch page or replacing the reading."""
    data = fetch(VIDEO_DATE, {"context": context, "videoId": video_id})
    return release_fields((find(data, "updateDateTextAction") or {}).get("dateText"))


def video_stats(video_id, context):
    data = fetch(VIDEO_STATS, {"context": context, "videoId": video_id})
    action = find(data, "updateDateTextAction") or {}
    return {"views": exact_views(data), **release_fields(action.get("dateText"))}


def video_record(video_id, player):
    path = "/watch?v=" + video_id
    details = player.get("videoDetails") or {}
    images = [img for img in details.get("thumbnail", {}).get("thumbnails", []) if img.get("url")]
    if (details.get("videoId") != video_id or not str(details.get("viewCount")).isdigit()
            or not details.get("title") or not images):
        raise ValueError(f"Missing public video data for {SITE}{path}")
    return {
        "video_id": video_id,
        "title": details["title"],
        "views": int(details["viewCount"]),
        "release_date": release_date(find(player.get("microformat"), "publishDate")),
        "thumbnail_url": max(images, key=lambda img: img.get("width", 0))["url"],
        "video_url": SITE + path,
    }


def player_description(video_id, player):
    details = player.get("videoDetails") or {}
    description = details.get("shortDescription")
    return description if details.get("videoId") == video_id and isinstance(description, str) else ""


def description_links(contents):
    # Replace shortened links in the author's text, preserving the order of
    # Steam links and explicit AppIDs. The range offsets count UTF-16 units.
    secondary = find(contents, "videoSecondaryInfoRenderer") or {}
    description = secondary.get("attributedDescription") or {}
    text = (description.get("content") or "").encode("utf-16-le")
    chunks, extra = [], []
    cursor = 0
    for run in description.get("commandRuns", []):
        endpoint = find(run, "urlEndpoint") or {}
        url = endpoint.get("url") or ""
        if not url:
            continue
        try:
            parts = urlsplit(url)
            # Decode the target locally. Never follow the redirect.
            if parts.path == "/redirect" and parts.netloc in ("", "www.youtube.com", "youtube.com"):
                url = parse_qs(parts.query).get("q", [""])[0]
        except ValueError:
            continue
        start, length = run.get("startIndex", 0), run.get("length")
        if (type(start) is int and type(length) is int and length > 0
                and cursor <= 2 * start < 2 * (start + length) <= len(text)):
            chunks.extend((text[cursor:2 * start].decode("utf-16-le", "replace"), url))
            cursor = 2 * (start + length)
        else:
            extra.append(url)
    chunks.append(text[cursor:].decode("utf-16-le", "replace"))
    return "\n".join(chunks + extra)


def description_nodes(data, path):
    rows = [data]
    for key in path.split("/"):
        children = []
        for obj in rows:
            if isinstance(obj, dict):
                child = obj.get(key)
                if isinstance(child, list):
                    children.extend(child)
                elif isinstance(child, dict):
                    children.append(child)
        rows = children
    return rows


def description_details(data):
    """Only use a year on the same card as YouTube's labeled Game."""
    values = {"Game": set(), "Date": set()}
    for row in description_nodes(data, DESCRIPTION_ROWS):
        if not isinstance(row, dict):
            continue
        label, value = row.get("title"), row.get("trailingLabel")
        if not isinstance(label, dict) or not isinstance(value, dict):
            continue
        name, text = label.get("content"), value.get("content")
        if isinstance(name, str) and name in values and isinstance(text, str) and text.strip():
            values[name].add(text.strip())
    result = {key: next(iter(items)) for key, items in values.items() if len(items) == 1}
    if "Game" in result:
        years = set()
        for card in description_nodes(data, CARD_ROWS):
            parts = description_nodes(card, "metadataRows/metadataParts/text")
            text = [p["content"].strip() for p in parts
                    if isinstance(p, dict) and isinstance(p.get("content"), str)]
            if text and unicodedata.normalize("NFKC", text[0]).casefold() == unicodedata.normalize(
                    "NFKC", result["Game"]).casefold():
                years.update(int(value) for value in text[1:] if re.fullmatch(r"(?:19|20)[0-9]{2}", value))
        if len(years) == 1:
            result["GameYear"] = years.pop()
    return result


def new_video_metadata(row, context, matcher):
    """Read public metadata only. Transport errors go directly to the job scheduler."""
    vid = row["video_id"]
    payload = {"context": context, "videoId": vid}
    data = fetch(VIDEO_METADATA, payload)
    current = data.get("currentVideoEndpoint", {}).get("watchEndpoint", {}).get("videoId")
    if current != vid:
        raise ValueError("Missing or mismatched video identity")
    contents = data.get("contents")
    primary = find(contents, "videoPrimaryInfoRenderer") or {}
    title = date_text(primary.get("title")) or row.get("title")
    counter = find(primary, "videoViewCountRenderer") or {}
    views = str(counter.get("originalViewCount", ""))
    description = description_links(contents)
    details = description_details(data)
    dates = release_fields(primary.get("dateText"))
    # During a premiere the main label can be relative or "in progress".
    if not dates["release_date"] or dates.get("release_date_estimated"):
        if exact := release_date(details.get("Date")):
            dates = {"release_date": exact}
    if not title or not re.fullmatch(r"[0-9]+", views):
        # A valid metadata response can lack an exact counter. Never substitute
        # a rounded listing value or issue this fallback on HTTP errors.
        player = fetch(VIDEO_WITH_DESCRIPTION, payload)
        video = video_record(vid, player)
        description = player_description(vid, player) or description
        if not video["release_date"]:
            video.update(dates)
    else:
        video = {"video_id": vid, "title": title, "views": int(views), **dates,
                 "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                 "video_url": f"{SITE}/watch?v={vid}"}
    if row.get("thumbnail_url"):
        video["thumbnail_url"] = row["thumbnail_url"]
    video["steam_appids"] = matcher.match(video["title"], description, game=details.get("Game"),
                                          game_year=details.get("GameYear"))
    return video


def watch_record(video_id, html, *, matcher=None, description=""):
    details = {}
    try:
        player = embedded(html, r"\bytInitialPlayerResponse\s*=")
        # A partial player response can carry the full Steam URL without a counter.
        description = player_description(video_id, player) or description
        video = video_record(video_id, player)
    except ValueError:
        video = None
    if video is None or not video["release_date"] or matcher is not None:
        try:
            data = initial_data(html)
        except ValueError:
            if video is None:
                raise
            data = {}
        current = data.get("currentVideoEndpoint", {}).get("watchEndpoint", {}).get("videoId")
        contents = data.get("contents")
        primary = find(contents, "videoPrimaryInfoRenderer") or {}
        if video is None:
            # The public view counter can be present even without player details.
            counter = find(primary, "videoViewCountRenderer") or {}
            title = "".join(run["text"] for run in primary.get("title", {}).get("runs", []))
            views = str(counter.get("originalViewCount", ""))
            if current != video_id or not title or not views.isdigit():
                raise ValueError(f"Missing exact public metadata for {video_id}")
            video = {"video_id": video_id, "title": title, "views": int(views),
                     "thumbnail_url": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                     "video_url": f"{SITE}/watch?v={video_id}"}
        if current in (None, video_id) and not video.get("release_date"):
            video.update(release_fields(primary.get("dateText")))
        if current == video_id and matcher is not None:
            details = description_details(data)
            description = description or description_links(contents)
    if matcher is not None:
        video["steam_appids"] = matcher.match(video["title"], description, game=details.get("Game"),
                                              game_year=details.get("GameYear"))
    return video


def video_info(video_id, context, watch_only=False, *, matcher=None):
    description = ""
    if not watch_only:
        try:
            query = VIDEO_WITH_DESCRIPTION if matcher is not None else VIDEO_DETAILS
            player = fetch(query, {"context": context, "videoId": video_id})
            description = player_description(video_id, player)
            video = video_record(video_id, player)
        except ValueError:
            pass
        else:
            if matcher is not None:
                video["steam_appids"] = matcher.match(video["title"], description)
            return video
    for attempt in range(3):
        html = fetch("/watch?v=" + video_id + "&hl=en&gl=US")
        try:
            return watch_record(video_id, html, matcher=matcher, description=description)
        except ValueError as exc:
            # A script can mention ytInitialData even if the actual JSON was cut off.
            if getattr(local, "defer_retries", False) or "</html>" in html.lower() or attempt == 2:
                raise ValueError(f"Watch page {video_id} ({len(html):,} chars): {exc}") from exc
            sleep(1 + attempt)


def channel_icon(meta, header):
    thumbnails = (meta.get("avatar") or {}).get("thumbnails") or []
    avatar = find(header, "avatarViewModel") or {}
    sources = (avatar.get("image") or {}).get("sources") or []
    images = [img for img in [*thumbnails, *sources]
              if isinstance(img, dict) and str(img.get("url", "")).startswith(("https://", "//"))]
    if not images:
        return None
    url = max(images, key=lambda img: int(img.get("width") or 0))["url"]
    return "https:" + url if url.startswith("//") else url


def channel_info(path, meta, context, token, header, *, counts_only=False):
    about = find(browse(context, token), "aboutChannelViewModel")
    if not about:
        raise ValueError("Channel About panel unavailable")
    subs = about.get("subscriberCountText")
    counts = {
        "subscriber_count": count(subs) if subs else None,
        "total_videos": count(about["videoCountText"]),
    }
    if counts_only:
        return {"channel_id": meta["externalId"], **counts}
    return {
        "channel_id": meta["externalId"],
        "name": meta["title"],
        "url": SITE + path,
        "icon_url": channel_icon(meta, header),
        **counts,
    }


def channel_header(html):
    try:
        data = initial_data(html)
        context = embedded(html, r'"INNERTUBE_CONTEXT":')
    except ValueError as exc:
        raise ValueError(f"Channel page ({len(html):,} chars): {exc}") from exc
    meta = data.get("metadata", {}).get("channelMetadataRenderer")
    if not meta:
        raise ValueError("Channel metadata unavailable")
    command = find(data.get("header"), "continuationCommand")
    if not command or not command.get("token"):
        raise ValueError("Channel About panel unavailable")
    return data, context, meta, command["token"]


class NoRegularVideos(ValueError):
    """The public channel has no regular Videos tab."""


def is_videos_tab(tab):
    url = tab.get("endpoint", {}).get("commandMetadata", {}).get("webCommandMetadata", {}).get("url", "")
    return tab.get("title") == "Videos" or urlsplit(url).path.rstrip("/").endswith("/videos")


def retry_context(path):
    """A checkpoint already contains the upload list and channel counts."""
    return embedded(fetch(path + "/videos?hl=en&gl=US"), r'"INNERTUBE_CONTEXT":')


def discover(path, limit, *, counts_only=False):
    try:
        data, context, meta, token = channel_header(fetch(path + "/videos?hl=en&gl=US"))
    except ValueError:
        # A partial Videos tab may lack the channel ID. The main page also supplies it.
        data, context, meta, token = channel_header(fetch(path + "?hl=en&gl=US"))
    tabs = data["contents"]["twoColumnBrowseResultsRenderer"]["tabs"]
    selected = next((t["tabRenderer"] for t in tabs if t.get("tabRenderer", {}).get("selected")), {})
    is_videos = is_videos_tab(selected)
    if (selected and not is_videos and not any(is_videos_tab(t.get("tabRenderer", {})) for t in tabs)
            and selected.get("title") in {"Home", "Shorts", "Live", "Playlists", "Posts"}):
        raise NoRegularVideos("No public regular Videos tab")
    items = selected.get("content", {}).get("richGridRenderer", {}).get("contents", [])
    channel = channel_info(path, meta, context, token, data.get("header"), counts_only=counts_only)
    del data
    if PAGE_SIZE < limit <= 100 or not is_videos:
        try:
            rows = playlist_videos(channel["channel_id"], limit)
            return channel, context, rows, "playlist"
        except requests.HTTPError as exc:
            if exc.response.status_code != 404:
                raise
        except (KeyError, ValueError, TypeError, IndexError):
            pass
    if not is_videos:
        raise ValueError("No public Videos tab or readable uploads playlist")
    rows = [{"video_id": vid} for vid in latest_ids(items, context, limit)]
    if not rows:
        raise ValueError("No public video entries found")
    return channel, context, rows, "videos"


def enrich(row, context, watch_only=False, *, date_error=None, matcher=None):
    vid = row["video_id"]
    if matcher is not None:
        return new_video_metadata(row, context, matcher)
    if "title" in row and not watch_only:
        try:
            stats = video_stats(vid, context)
        except ValueError:
            # A rounded listing value is never a substitute for a reading.
            watch_only = True
        else:
            # Recent uploads can show only a relative age in the compact response.
            # Keep the exact counter even if the watch page lacks a publication date.
            if ((not stats["release_date"] or stats.get("release_date_estimated"))
                    and not getattr(local, "date_lookup_unavailable", False)):
                try:
                    info = video_info(vid, context, watch_only=True)
                    if info["release_date"]:
                        stats = {**info, "views": stats["views"]}
                        return {**stats, **row}
                except (ValueError, requests.RequestException) as exc:
                    if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (403, 429):
                        local.date_lookup_unavailable = True
                    if date_error and not stats["release_date"]:
                        date_error(exc)
            return {**row, **stats}
    return video_info(vid, context, watch_only)


def collect_channel(path, limit, pool, window, watch_only=False):
    channel, context, rows, source = pool.submit(discover, path, limit).result()
    print(f"{path} | {source} | {len(rows)} discovered", flush=True)
    pending = deque()
    videos = []
    try:
        for row in rows:
            if len(pending) >= window:
                videos.append(pending.popleft().result())
            pending.append(pool.submit(enrich, row, context, watch_only))
        videos.extend(job.result() for job in pending)
    finally:
        for job in pending:
            job.cancel()
    return {"collected_at": datetime.now(timezone.utc).isoformat(),
            "channel": channel, "videos": videos}


def collect(path, limit, workers=PAGE_SIZE):
    """Single-channel entry point for callers importing this module."""
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return collect_channel(path, limit, pool, workers * 2)


def parse_channels(lines):
    unique = {}
    errors = []
    for line in lines:
        for value in re.split(r"[\s,;]+", line.strip().lstrip("\ufeff")):
            if not value:
                continue
            try:
                path = channel_path(value)
            except ValueError as exc:
                errors.append(f"{value}: {exc}")
                continue
            key = path.casefold() if path.startswith("/@") else path
            unique.setdefault(key, path)
    return list(unique.values()), errors


def save_channel(path, result):
    name = path.rsplit("/", 1)[-1].lstrip("@")
    output = Path(__file__).resolve().with_name(name + ".json")
    # A failed fetch or write must leave the previous complete export intact.
    tmp = None
    try:
        with NamedTemporaryFile(dir=output.parent, encoding="utf-8", mode="w", delete=False) as f:
            tmp = Path(f.name)
            json.dump(result, f, ensure_ascii=False, indent=2)
            f.write("\n")
        tmp.replace(output)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return output


def run_batch(paths, limit, channels, workers, watch_only=False):
    active = min(len(paths), channels, workers)
    if not active:
        return 0
    workers = min(workers, active * min(limit + 1, PAGE_SIZE))
    window = 2 * ((workers + active - 1) // active)
    print(f"{len(paths)} channels | up to {active} at once | {workers} shared request workers", flush=True)
    failures = done = 0
    remaining = iter(paths)
    running = {}
    # Coordinators only schedule work. All HTTP calls use the same bounded pool.
    with ThreadPoolExecutor(max_workers=workers) as pool, ThreadPoolExecutor(max_workers=active) as coordinators:
        while True:
            while len(running) < active:
                path = next(remaining, None)
                if path is None:
                    break
                job = coordinators.submit(collect_channel, path, limit, pool, window, watch_only)
                running[job] = path
            if not running:
                break
            completed, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in completed:
                path = running.pop(future)
                done += 1
                try:
                    result = future.result()
                    output = save_channel(path, result)
                except Exception as exc:
                    failures += 1
                    print(f"[{done}/{len(paths)}] Failed {path}: {exc}", file=sys.stderr, flush=True)
                    continue
                print(f"[{done}/{len(paths)}] {result['channel']['name']} | "
                      f"{len(result['videos'])} videos | {output.name}", flush=True)
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channels", nargs="*", help="YouTube links or @handles")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--paste", action="store_true", help="Paste channels, then enter a blank line")
    source.add_argument("--file", type=Path, help="Text file containing channel links or handles")
    parser.add_argument("--limit", type=int, default=100, help="Videos per channel (default 100)")
    parser.add_argument("--watch-only", action="store_true", help="Read video details from public watch pages")
    parser.add_argument("--parallel", type=int, default=CHANNELS_PER_JOB, help="Concurrent channels (1-50)")
    parser.add_argument("--workers", type=int, default=MAX_REQUESTS, help=f"Shared HTTP workers (1-{MAX_REQUESTS})")
    parser.add_argument("--job", type=int, help="Process just one job (1-60). Omit for a local batch.")
    args = parser.parse_args()
    if args.limit <= 0:
        parser.error("limit must be positive")
    if not 1 <= args.workers <= MAX_REQUESTS or not 1 <= args.parallel <= CHANNELS_PER_JOB:
        parser.error(f"workers must be 1-{MAX_REQUESTS} and parallel must be 1-{CHANNELS_PER_JOB}")
    if args.job is not None and not 1 <= args.job <= JOB_COUNT:
        parser.error(f"job must be between 1 and {JOB_COUNT}")
    lines = list(args.channels)
    if args.file:
        lines.extend(args.file.read_text(encoding="utf-8-sig").splitlines())
    elif args.paste:
        print("Paste channel URLs or @handles. Press Enter on an empty line to start.", flush=True)
        for line in sys.stdin:
            if not line.strip():
                break
            lines.append(line)
    elif not lines:
        if not sys.stdin.isatty():
            lines.extend(sys.stdin)
        if not lines and args.job is None:
            lines.append("@markiplier")
    paths, errors = parse_channels(lines)
    for error in errors:
        print(f"Skipped {error}", file=sys.stderr)
    if not paths:
        parser.error("No valid channels supplied")
    if args.job is not None:
        # Every job receives the same input. Deduplicate before partitioning.
        paths = paths[args.job - 1::JOB_COUNT]
        print(f"Job {args.job}/{JOB_COUNT} | {len(paths)} assigned")
    start = perf_counter()
    failed = run_batch(paths, args.limit, args.parallel, args.workers, args.watch_only)
    print(f"Saved {len(paths)-failed} | failed {failed} | invalid {len(errors)} | {perf_counter()-start:.2f}s")
    return int(bool(failed or errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        sys.exit(f"Collection failed. {exc}")
