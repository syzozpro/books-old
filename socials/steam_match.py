"""Offline Steam attribution. Build one read-only name index per worker."""
from collections.abc import Mapping
import re
import unicodedata


_APP = re.compile(
    r"""(?<![\w./@=-])
    (?:
        (?:https?://)?(?:store\.steampowered\.com/(?:agecheck/)?|steamcommunity\.com/|steamdb\.info/)app/
        |steam://(?:run|rungameid|install)/
        |steam[ _-]*app[ _-]*id[ \t]*[:=#-]?[ \t]*
    )
    ([1-9][0-9]{0,9})(?=$|[\s/?#)\]>"']|[.,;:!](?:\s|$))""", re.I | re.X)
_WORDS = re.compile(r"[^\W_]+")
_MARKS = str.maketrans("", "", "®™©'’")
_BREAK = re.compile(r"[-–—|:;,/+!?()\[\]{}【】「」]")
_NEXT_VERSION = re.compile(
    r"(?:[0-9]+|ii|iii|iv|v|vi|vii|viii|ix|x|remaster(?:ed)?|remake|redux|"
    r"definitive|deluxe|ultimate|enhanced|anniversary|vr)")
_BEFORE = frozenset(
    "play playing played beat beating tried testing gameplay walkthrough review trailer stream vs versus".split())
_AFTER = frozenset(
    "game gameplay walkthrough playthrough speedrun run review trailer demo guide episode ep part "
    "stream livestream update highlights mods boss vs versus".split())
# These are frequent video labels even when an identically named game exists.
_LABELS = frozenset(
    "a an the of on in is this it you me my to we all and game games gaming new first last "
    "best live video stream full play lets playing played part funny moments top final no commentary "
    "official teaser trailer gameplay review walkthrough playthrough speedrun tutorial guide "
    "episode update highlights ending look reaction reactions clips shorts challenge demo "
    "multiplayer online survival horror simulator battle royale chapter season "
    "what happened end over beginning early access release time day one".split())
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
          "viii": "8", "ix": "9", "x": "10"}


def _normalize(text):
    return unicodedata.normalize("NFKC", text.translate(_MARKS)).casefold()


def _key(words):
    # An explicit sequel number is part of the identity, regardless of notation.
    if len(words) > 1 and words[-1] in _ROMAN:
        words[-1] = _ROMAN[words[-1]]
    return " ".join(words)


def _plausible(title, tokens, words, start, end):
    """Require stronger boundaries for short names and ordinary single words."""
    phrase = words[start:end]
    length = sum(map(len, phrase))
    if length < 4 or all(word in _LABELS or word.isdecimal() for word in phrase):
        return False
    before = words[start - 1] if start else ""
    after = words[end] if end < len(words) else ""
    left = title[tokens[start - 1].end():tokens[start].start()] if before else ""
    right = title[tokens[end - 1].end():tokens[end].start()] if after else ""
    if _NEXT_VERSION.fullmatch(after) and not _BREAK.search(right) and "#" not in right:
        return False
    cue = before in _BEFORE or after in _AFTER or "#" in right
    isolated = ((not before or _BREAK.search(left) or before in _BEFORE)
                and (not after or _BREAK.search(right) or after in _AFTER or "#" in right))
    if len(phrase) == 1:
        return isolated and (cue or length >= 6 or not before)
    # Long phrases such as "lost in the forest" are game names too. In the
    # middle of an ordinary sentence require an adjacent gameplay cue.
    return isolated or cue


class SteamMatcher:
    def __init__(self, games):
        """Accept {appid: name} or an iterable of game records."""
        items = games.items() if isinstance(games, Mapping) else (
            (row["appid"], row["name"]) for row in games)
        self._ids = set()
        self._names = {}
        lengths = set()
        for appid, name in items:
            if type(appid) is not int or not 1 <= appid < 2**32 or not isinstance(name, str):
                raise ValueError("Invalid Steam game")
            self._ids.add(appid)
            words = _WORDS.findall(_normalize(name))
            if not words:
                continue
            key = _key(words)
            # Retain ambiguous names as blockers for shorter overlapping titles.
            if self._names.setdefault(key, appid) != appid:
                self._names[key] = None
            lengths.add(len(words))
        self._lengths = sorted(lengths, reverse=True)

    def match(self, title, description=""):
        """Return unique catalog IDs in mention order. Never infer by description text."""
        linked = dict.fromkeys(appid for m in _APP.finditer(description or "")
                               if (appid := int(m[1])) in self._ids)
        if linked:
            return list(linked)
        title = _normalize(title or "")
        tokens = list(_WORDS.finditer(title))
        words = [t[0] for t in tokens]
        claimed = set()
        hits = []
        # Scan only title n-grams, longest first. No loop over the game inventory.
        for size in self._lengths:
            for start in range(len(words) - size + 1):
                end = start + size
                key = _key(words[start:end])
                if key not in self._names or not claimed.isdisjoint(range(start, end)):
                    continue
                # "Portal #2" is an episode of Portal, not Portal 2.
                if (size > 1 and words[end - 1].isdigit()
                        and "#" in title[tokens[end - 2].end():tokens[end - 1].start()]):
                    continue
                claimed.update(range(start, end))
                appid = self._names[key]
                if appid and _plausible(title, tokens, words, start, end):
                    hits.append((start, appid))
        return list(dict.fromkeys(appid for _, appid in sorted(hits)))
