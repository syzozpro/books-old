"""Offline Steam attribution. Build one read-only name index per worker."""
from collections import Counter, defaultdict
from collections.abc import Mapping
import re
import unicodedata

from socials.description_match import before_recommendations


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
# These are frequent video labels even when an identically named game exists.
_LABELS = frozenset(
    "a an the of on in is this it you me my to we all and game games gaming new first last "
    "best live video stream full play lets playing played part funny moments top final no commentary "
    "official teaser trailer gameplay review walkthrough playthrough speedrun tutorial guide "
    "episode update highlights ending look reaction reactions clips shorts challenge demo "
    "multiplayer online survival horror simulator battle royale chapter season "
    "what happened end over beginning early access release time day one "
    "benchmark finale boss coming soon return controller legendary inside control without "
    "unboxing impressions days difficulty everything need if know dont minutes hours".split())
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
          "viii": "8", "ix": "9", "x": "10"}


def _normalize(text):
    return unicodedata.normalize("NFKC", text.translate(_MARKS)).casefold()


def title_key(name):
    return _key(_WORDS.findall(_normalize(name)))


def _key(words):
    # An explicit sequel number is part of the identity, regardless of notation.
    if len(words) > 1 and words[-1] in _ROMAN:
        words[-1] = _ROMAN[words[-1]]
    return " ".join(words)


_EXCESS = re.compile(r"([^\W\d_])\1{2,}")
_SEQUEL_POSSESSIVE = re.compile(r"\b(\d+|[ivx]{1,5})['’]s\b", re.I)


_EDITION = re.compile(
    r" (?:enhanced(?: edition)?|definitive edition|game of the year edition|"
    r"anniversary edition|special edition|(?:the )?complete edition|deluxe edition|"
    r"ultimate edition|remastered(?: edition)?|directors cut)$"
)

# YouTube identifies the individual games, Steam sells the original and
# expansion together. Never use an alias if the corresponding listing changes.
_RED_ALERT = (
    (2229840, "command conquer red alert counterstrike and the aftermath"),
    (2229850, "command conquer red alert 2 and yuris revenge"),
    (17480, "command conquer red alert 3"),
    (24800, "command conquer red alert 3 uprising"),
)
_RA_PREFIX = r"(?:(?:command (?:and )?conquer|c c|cnc) )?red alert"
_RA_CARD = re.compile(_RA_PREFIX + r" ?(1|2|3|ii|iii)?(?: (?:and )?(yuris revenge|uprising))?$")
_RA_TITLE = re.compile(r"\bred[\s-]+alert[\s-]*(\d+|[ivx]+)\b(?:[\s:|–—-]+(uprising))?")


def _red_alert(title, label):
    card = _RA_CARD.fullmatch(label)
    if label == "yuris revenge":
        return 2229850
    if card and card[1]:
        number = _ROMAN.get(card[1], card[1])
        if card[2] and (number, card[2]) not in {("2", "yuris revenge"), ("3", "uprising")}:
            return None
        return {"1": 2229840, "2": 2229850, "3": 24800 if card[2] else 17480}[number]
    # The generic franchise card is used even on RA2 and Uprising videos.
    # Prefer an explicit installment over that label, never infer one from
    # "red alert" by itself in a video title.
    if card and card[2]:
        return 2229850 if card[2] == "yuris revenge" else 24800
    if "red" not in title and "yuris revenge" not in title:
        return None
    versions = {(_ROMAN.get(m[1], m[1]), m[2]) for m in _RA_TITLE.finditer(title)}
    if len(versions) == 1:
        version, expansion = versions.pop()
        return {"1": 2229840, "2": 2229850, "3": 24800 if expansion else 17480}.get(version)
    if versions:
        return None
    if re.search(r"\byuris revenge\b", title):
        return 2229850
    if card and re.search(r"\bred[\s-]+alert\b", title):
        return 2229840
    return None


class SteamMatcher:
    def __init__(self, games):
        """Accept {appid: name} or an iterable of game records."""
        items = games.items() if isinstance(games, Mapping) else (
            (row["appid"], row["name"]) for row in games)
        self._ids = set()
        self._names = {}
        self._titles = {}
        self._editions = {}
        self._literal = {}
        self._ambiguous = {}
        self._descriptions = None
        self._years = getattr(games, "years", {})
        if getattr(games, "profiles", None):
            from socials.description_match import DescriptionMatcher
            self._descriptions = DescriptionMatcher(games.profiles)
        frequency = Counter()
        self._starts = defaultdict(set)
        for appid, name in items:
            if type(appid) is not int or not 1 <= appid < 2**32 or not isinstance(name, str):
                raise ValueError("Invalid Steam game")
            self._ids.add(appid)
            self._titles[appid] = name
            normalized = _normalize(name)
            # Only strip a known edition suffix. Never truncate a subtitle or sequel.
            words = _WORDS.findall(normalized)
            if len(words) >= 4 and (suffix := _EDITION.search(" ".join(words))):
                base = words[:-suffix[0].count(" ")]
                if len(base) >= 3:
                    key = _key(base)
                    self._editions.setdefault(key, set()).add(appid)
                    suffix_key = key + suffix[0]
                    self._editions.setdefault(suffix_key, set()).add(appid)
            if "|" in normalized or _METADATA.search(normalized) or _SEQUEL_POSSESSIVE.search(name):
                self._literal[normalized] = _key(_WORDS.findall(normalized))
            frequency.update(set(_WORDS.findall(normalized)))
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
                existing = self._names.setdefault(key, appid)
                if existing != appid:
                    self._ambiguous.setdefault(key, {existing}).add(appid)
                self._starts[words[0]].add(len(words))
        self._red_alert_ids = {i for i, key in _RED_ALERT
                               if self._names.get(key) == i and key not in self._ambiguous}
        for key, candidates in self._editions.items():
            if key not in self._names:
                self._names[key] = min(candidates)
                if len(candidates) > 1:
                    self._ambiguous[key] = candidates
                self._starts[key.split()[0]].add(len(key.split()))
        # A standalone word shared by many catalog titles ("From", "Iron")
        # is ambiguous without corroboration. Never test the surrounding words.
        self._common = set(getattr(games, "common_terms", ()))
        self._common.update(w for w, count in frequency.items() if count > 5 and w in self._names)

    def _tagged_game(self, game, year):
        # YouTube labels identify a whole game. Never reduce a console-exclusive
        # sequel to its Steam predecessor or pick one of two same-name games.
        key = title_key(game)
        if not key:
            return None
        if key in self._ambiguous:
            candidates = self._ambiguous[key]
            # Keep punctuation intact for exact names before trying looser aliases.
            label = _normalize(game).strip()
            exact = [i for i in candidates if _normalize(self._titles[i]).strip() == label]
            if len(exact) == 1:
                return exact[0]
            if type(year) is int:
                dated = [i for i in exact or candidates if self._years.get(i) == year]
                if len(dated) == 1:
                    return dated[0]
            return None
        if key in self._names:
            return self._names[key]
        if (self._red_alert_ids and not re.search(r"[#|│┃║∣]", game)
                and (alias := _red_alert("", key)) in self._red_alert_ids):
            return alias
        # The PC edition on Steam includes INTERGRADE in its store title.
        if key == "final fantasy vii remake":
            edition = "final fantasy vii remake intergrade"
            if edition not in self._ambiguous and self._names.get(edition) == 1462040:
                return 1462040
        return None

    def match(self, title, description="", *, game=None, game_year=None):
        """Try YouTube's Game label, then Steam links, title and description evidence."""
        if isinstance(game, str) and (tagged := self._tagged_game(game, game_year)):
            return [tagged]
        linked = dict.fromkeys(appid for m in _APP.finditer(before_recommendations(description or ""))
                               if (appid := int(m[1])) in self._ids)
        if linked:
            return list(linked)
        if isinstance(game, str) and (candidates := self._ambiguous.get(title_key(game))):
            # Only accept corroboration for a tied card, never a different title
            # formed by adding a leading article ("The Exodus" vs "Exodus").
            if self._descriptions and description:
                return self._descriptions.match(title or "", description, candidates)
            return []
        normalized = _normalize(title or "").strip()
        if self._red_alert_ids and ("alert" in normalized or "yuris revenge" in normalized):
            alias = _red_alert(normalized, title_key(game or ""))
            if alias in self._red_alert_ids:
                return [alias]
        literal = self._literal.get(normalized)
        if literal and literal not in self._ambiguous and " " in literal:
            return [self._names[literal]]
        # Keep "3's" as sequel 3. Leave internal apostrophes such as
        # Garry's Mod to the same normalization as the catalog title.
        if _SEQUEL_POSSESSIVE.search(title or ""):
            normalized = _normalize(_SEQUEL_POSSESSIVE.sub(r"\1", title))
        text = _METADATA.sub(" | ", normalized)
        rejected = set()
        names = self._mentions(text, rejected)
        # Limit spelling tolerance to accidental key repeats in a multi-word
        # name. Never let a correction displace a literal name of equal length.
        if _EXCESS.search(text) and not any(" " in name for name in names):
            corrected = self._mentions(_WORDS.sub(
                lambda m: m[0] if m[0] in _ROMAN else _EXCESS.sub(r"\1\1", m[0]), text), rejected,
                repeated={_EXCESS.sub(r"\1\1", w) for w in _WORDS.findall(text)
                          if w not in _ROMAN and _EXCESS.search(w)})
            if any(" " in name for name in corrected):
                names = corrected
        # "The EXODUS demo" may refer to one of many games called Exodus.
        # An article alone cannot disambiguate them from a game called The Exodus.
        ids = [self._names[name] for name in names if name not in self._ambiguous
               and name not in self._common and not (
                   name.partition(" ")[0] in {"the", "a", "an"}
                   and name.partition(" ")[2] in self._ambiguous
                   and name != title_key(title or ""))]
        if ids:
            return list(dict.fromkeys(ids))
        if self._descriptions and description:
            choices = set().union(*(self._ambiguous[name] for name in names if name in self._ambiguous))
            result = self._descriptions.match(title or "", description, choices or None)
            return [appid for appid in result if appid not in rejected]
        return []

    def _mentions(self, text, rejected, repeated=()):
        tokens = list(_WORDS.finditer(text))
        words = [t[0] for t in tokens]
        # Consider only lengths of names that start with the current word.
        hits = []
        for start, word in enumerate(words):
            for size in self._starts.get(word, ()):
                end = start + size
                if end > len(words):
                    continue
                phrase = words[start:end]
                key = _key(phrase)
                # Only on a repaired repeated letter, allow a missing plural
                # ending on the same word, never replace a real singular title.
                if (repeated and key not in self._names and size > 1 and
                        phrase[-1] in repeated and len(phrase[-1]) >= 6 and not key.endswith("s")):
                    key += "s"
                if key not in self._names:
                    continue
                if (sum(map(len, phrase)) < 4 or
                        all(w in _LABELS or w.isdecimal() for w in phrase)):
                    continue
                if size > 1:
                    if "|" in text[tokens[start].start():tokens[end - 1].end()]:
                        continue
                    if words[end - 1].isdigit() and "#" in text[tokens[end - 2].end():tokens[end - 1].start()]:
                        continue
                if end < len(words) and _NEXT_VERSION.fullmatch(words[end]):
                    gap = text[tokens[end - 1].end():tokens[end].start()]
                    if not _BREAK.search(gap) and "#" not in gap:
                        rejected.update(self._ambiguous.get(key, (self._names[key],)))
                        continue
                hits.append((-size, start, key))
        claimed = set()
        mentions = []
        for neg_size, start, key in sorted(hits):
            span = range(start, start - neg_size)
            if claimed.isdisjoint(span):
                claimed.update(span)
                mentions.append((start, key))
        return [name for _, name in sorted(mentions)]
