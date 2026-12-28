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
_MARKS = str.maketrans("│┃║∣", "||||", "®™©'’")
_COMPOUND = re.compile(r"(?<=[^\W\d_]{2})[-‐](?=[^\W\d_]{2})")
_BREAK = re.compile(r"[-–—|:;,/+&!?()\[\]{}【】「」]")
_SUBTITLE = re.compile(r"[:–—]|\s-\s")
# Preserve a boundary where video metadata appeared. A timestamp or rating
# after a title must not turn the game into its numbered sequel.
_METADATA = re.compile(
    r"\b(?:\d{3,4}[pi](?:\d{2,3})?|\d{2,3}\s*(?:fps|hz)|[48]k(?:\d{2,3})?"
    r"|ps[345]|v(?:ersion)?\s*\d+(?:\.\d+)+|\d+(?:\.\d+){2,}"
    r"|\d{1,2}:[0-5]\d(?::[0-5]\d)?|(?:10|\d)(?:\.\d+)?\s*/\s*10"
    r"|(?:gameplay|reveal|launch|story|cinematic|announcement)\s+trailer"
    r"|(?:with|without)\s+mods?|speed\s+run)\b")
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
    "what happened end over beginning early access release time day one "
    "benchmark finale boss".split())
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
          "viii": "8", "ix": "9", "x": "10"}


def _normalize(text):
    return unicodedata.normalize("NFKC", text.translate(_MARKS)).casefold()


def _key(words):
    # An explicit sequel number is part of the identity, regardless of notation.
    if len(words) > 1 and words[-1] in _ROMAN:
        words[-1] = _ROMAN[words[-1]]
    return " ".join(words)


def _evidence(title, tokens, words, start, end):
    """Rank a direct gameplay cue above a distinctive name above a bare label."""
    phrase = words[start:end]
    length = sum(map(len, phrase))
    if length < 4 or all(word in _LABELS or word.isdecimal() for word in phrase):
        return 0
    before = words[start - 1] if start else ""
    after = words[end] if end < len(words) else ""
    left = title[tokens[start - 1].end():tokens[start].start()] if before else ""
    right = title[tokens[end - 1].end():tokens[end].start()] if after else ""
    if _NEXT_VERSION.fullmatch(after) and not _BREAK.search(right) and "#" not in right:
        return 0
    left_break, right_break = _BREAK.search(left), _BREAK.search(right)
    cue = ((before in _BEFORE and not left_break) or (after in _AFTER and not right_break)
           or "+" in left + right or "&" in left + right)
    isolated = ((not before or left_break or before in _BEFORE)
                and (not after or right_break or after in _AFTER or "#" in right))
    if len(phrase) == 1 and (not isolated or (before and length < 6 and not cue)):
        return 0
    # In "Game - Chapter" or "Game: Mode" the heading is stronger evidence
    # than a mode or chapter name, even if the heading isn't in the catalog.
    if not before and _SUBTITLE.search(right):
        return 3
    if _SUBTITLE.search(left):
        if start == 1 and before not in _LABELS and before not in _BEFORE and not cue:
            return 0
        if len(phrase) == 1:
            return 2 if cue else 1
    # Long phrases such as "lost in the forest" are game names too. In the
    # middle of an ordinary sentence require an adjacent gameplay cue.
    if cue:
        return 3
    if not isolated:
        return 0
    return 2 if "#" not in right and sum(w not in _LABELS for w in phrase) >= 2 else 1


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
            normalized = _normalize(name)
            # Join only catalog hyphens inside words (Middle-earth → MiddleEarth).
            # Never join arbitrary neighboring words or split arbitrary compounds.
            joined = _COMPOUND.sub("", normalized) if "-" in normalized or "‐" in normalized else normalized
            variants = (normalized, joined) if joined != normalized and len(joined) >= 7 else (normalized,)
            for variant in variants:
                words = _WORDS.findall(variant)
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
        title = _METADATA.sub(" | ", _normalize(title or ""))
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
                if size > 1 and "|" in title[tokens[start].start():tokens[end - 1].end()]:
                    continue
                # "Portal #2" is an episode of Portal, not Portal 2.
                if (size > 1 and words[end - 1].isdigit()
                        and "#" in title[tokens[end - 2].end():tokens[end - 1].start()]):
                    continue
                claimed.update(range(start, end))
                appid = self._names[key]
                evidence = _evidence(title, tokens, words, start, end)
                if appid and evidence:
                    hits.append((start, appid, evidence))
        # Keep comparisons and independently cued games in mention order.
        # A weaker subtitle must not add a second game to a clear match.
        strongest = max((value for _, _, value in hits), default=0)
        return list(dict.fromkeys(appid for _, appid, value in sorted(hits) if value == strongest))
