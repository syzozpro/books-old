"""Compact Steam description profiles and conservative, stateless video scoring."""
from collections import Counter, defaultdict
import re
import unicodedata


_NOISE = re.compile(
    r"(?im)^[^\w\n]*(?:subscribe|follow me|join (?:my|our) discord|support (?:me|the channel)"
    r"|sponsored by|my socials|affiliate links)\b[^\n]*"
    r"|(?:https?://|www\.|[@#])\S+|\b[\w-]+\.[a-z]{2,}(?:[/?#]\S*)?"
    r"|<[^>\n]{1,256}>|\[/?(?:url|img|video|previewyoutube)[^\]\n]*\]")
_WORD = re.compile(r"\b[^\W\d_]{4,40}\b")
_STOP = frozenset("""
    about after again against also before between could does from have here into just more most
    must only other over some than that their them then there these they this through under
    what when where which while will with your yourself
    action adventure battle build character characters combat discover enemies experience
    explore features fight friends game games gameplay gaming immersive journey level levels
    multiplayer online play player players playing puzzle simulator single story strategy
    survival ultimate unique world
    affiliate amazon channel check click community content creator description discord download
    early facebook follow free guide instagram join like link links live patreon purchase
    review share social sponsor steam store stream streaming subscribe support thanks tiktok
    trailer twitch twitter video videos walkthrough watch wishlist youtube
""".split())


def _terms(text):
    # dict order is the tie-breaker for equally rare terms in the store copy.
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return dict.fromkeys(w for w in _WORD.findall(_NOISE.sub(" ", text))
                         if w.isalpha() and w not in _STOP).keys()


def compact_profiles(descriptions):
    """Prepare once. Count games containing a word, never occurrences in one game."""
    frequency = Counter()
    for text in descriptions.values():
        frequency.update(_terms(text))
    # Two passes avoid retaining hundreds of thousands of full token lists.
    limit = min(256, max(3, len(descriptions) // 500))
    profiles = {}
    for appid, text in descriptions.items():
        words = [w for w in _terms(text) if frequency[w] <= limit]
        if words:
            words.sort(key=frequency.__getitem__)
            profiles[appid] = words[:16]
    return profiles


class DescriptionMatcher:
    def __init__(self, profiles):
        postings = defaultdict(list)
        for appid, terms in profiles.items():
            appid = int(appid)  # Also accept keys after a JSON round trip.
            for word in dict.fromkeys(terms):
                postings[word].append(appid)
        self._postings = dict(postings)
        self._rare = min(16, max(1, len(profiles) // 5000))

    def match(self, title, description, candidates=None):
        """Return zero or one Steam ID. Nothing from the video is cached."""
        if not description or (candidates is not None and not candidates):
            return []
        terms = _terms(description)
        anchors = Counter()
        supporting = []
        for word in terms:
            ids = self._postings.get(word)
            if not ids:
                continue
            if len(ids) <= self._rare:
                for appid in ids:
                    if candidates is None or appid in candidates:
                        anchors[appid] += 1
            else:
                supporting.append(ids)
        # Most videos exit here without expanding any longer posting lists.
        if max(anchors.values(), default=0) < 2:
            return []
        overlap = anchors.copy()
        for ids in supporting:
            for appid in ids:
                if appid in anchors:
                    overlap[appid] += 1
        # Each rare description hit weighs three. A distinct title word can
        # reinforce a match but can't replace description evidence.
        scores = {i: overlap[i] + 2 * n for i, n in anchors.items()}
        for word in _terms(title) - terms:
            for appid in self._postings.get(word, ()):
                if appid in scores:
                    scores[appid] += 1
        best = max(scores, key=scores.get)
        runner = max((v for i, v in scores.items() if i != best), default=0)
        minimum = 3 if candidates is not None else 4
        if (anchors[best] < 2 or overlap[best] < minimum
                or scores[best] < 2 * minimum or scores[best] * 2 < runner * 3):
            return []
        return [best]
