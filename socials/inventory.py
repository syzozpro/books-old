"""Separate newly discovered regular videos from the full refresh inventory."""
import re
from urllib.parse import parse_qs, urlsplit


def checked_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        raise ValueError("Invalid YouTube video ID")
    return value


def video_id(url):
    """Extract a single ID from a YouTube watch or share link without fetching it."""
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f]", url):
        raise ValueError("Invalid YouTube video URL")
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if parts.scheme != "https":
        raise ValueError("Expected an HTTPS YouTube video URL")
    ids = parse_qs(parts.query, keep_blank_values=True).get("v", [])
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com") and parts.path == "/watch":
        if len(ids) == 1:
            return checked_id(ids[0])
    elif host == "youtu.be" and not ids:
        return checked_id(parts.path.removeprefix("/"))
    raise ValueError("Expected a single YouTube watch or share link")


def known_ids(urls):
    """Deduplicate stored links in first-seen order, preserving ID case."""
    return list(dict.fromkeys(video_id(url) for url in urls))


def split_videos(rows, known, expired=()):
    """Refresh all live IDs. Never rediscover expired IDs still in the latest uploads."""
    refresh_ids = list(dict.fromkeys(checked_id(vid) for vid in known))
    seen = {checked_id(vid) for vid in expired}
    if not seen.isdisjoint(refresh_ids):
        raise ValueError("Video is both active and expired")
    seen.update(refresh_ids)
    new_rows = []
    for row in rows:
        vid = checked_id(row.get("video_id") if isinstance(row, dict) else None)
        if vid not in seen:
            seen.add(vid)
            new_rows.append(row)
    return new_rows, refresh_ids
