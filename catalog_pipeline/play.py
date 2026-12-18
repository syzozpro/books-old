"""Verified Play listing patches for discovery and catalog refresh."""
import datetime as dt
import html
import json
import ipaddress
import math
import re
from urllib.parse import urlencode, urlsplit

PACKAGE = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+")
GAME = re.compile(r"GAME_[A-Z]+(?:_[A-Z]+)*")
# Field 73 is the full Play listing text, also used by the site detail reader.
FIELDS = (1, 11, 14, 20, 49, 52, 58, 69, 70, 73, 79, 80, 96, 97, 101, 119, 141, 146)
MAX_DESCRIPTION_BYTES = 32_768


def description_text(raw):
    """An absent or unusable optional field must leave the saved text alone."""
    if not isinstance(raw, str) or not raw or len(raw) > 131_072:
        return None
    text = re.sub(r'<br\s*/?>', '\n', raw, flags=re.I)
    text = html.unescape(re.sub(r'</?[a-zA-Z][^<>]*>', '', text)).strip()
    if not text or '\x00' in text or re.search(r'[\ud800-\udfff]', text):
        return None
    if len(text.encode('utf-8')) <= MAX_DESCRIPTION_BYTES:
        return text
    return None


class NonGameListing(ValueError):
    def __init__(self, category):
        super().__init__('Verified non-game category: ' + category)
        self.category = category


class CategoryUnavailable(ValueError):
    """An identified listing explicitly omits both requested category fields."""


def nested(value, *path):
    try:
        for key in path:
            value = value[key]
        return value
    except (IndexError, KeyError, TypeError):
        return None


def https_url(value):
    if not isinstance(value, str) or len(value) > 8192:
        return False
    parsed = urlsplit(value)
    return parsed.scheme == 'https' and bool(parsed.hostname) and not parsed.username and not parsed.password


def release_calendar_timestamp(stamp, label):
    """Play's release label is a calendar date; its raw epoch can cross UTC midnight."""
    if not isinstance(label, str):
        return stamp
    match = re.fullmatch(r'(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) ([1-9]|[12][0-9]|3[01]), ([1-9][0-9]{3})', label)
    if not match:
        return stamp
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    try:
        date = dt.datetime(int(match[3]), months.index(match[1])+1, int(match[2]), tzinfo=dt.timezone.utc)
    except ValueError:
        return stamp
    if date.date() != dt.datetime.fromtimestamp(stamp, dt.timezone.utc).date():
        return int(date.timestamp()) if date.timestamp() > 0 else stamp
    return stamp


def listing_label_flag(value, name):
    """An omitted nullable label in a verified requested projection means no flag."""
    if value is None:
        return 0
    if not isinstance(value, list) or value and value[0] is not None and not isinstance(value[0], str):
        raise ValueError('Invalid ' + name + ' label')
    return int(bool(value and isinstance(value[0], str) and value[0].strip()))


CONTACT_FIELDS = ('website', 'support_email', 'developer_email', 'phone', 'address')


def contact_record(value):
    """A complete recognized contact projection; None means no observation."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError('Invalid contacts structure')

    def slot(*path):
        current = value
        for index in path:
            if current is None:
                return None
            if not isinstance(current, list):
                raise ValueError('Invalid contacts structure')
            current = current[index] if index < len(current) else None
        return current

    raw = {'website': slot(0, 5, 2), 'support_email': slot(1, 0),
           'developer_email': slot(4, 1, 0), 'phone': slot(4, 3),
           'address': slot(4, 2, 0)}
    result = {}
    for name, value in raw.items():
        if value is None:
            result[name] = None
            continue
        if not isinstance(value, str):
            raise ValueError('Invalid contact text')
        value = value.strip()
        if not value:
            result[name] = None
            continue
        maximum = 8192 if name == 'website' else 320 if name.endswith('email') else 2000
        if len(value.encode('utf-8')) > maximum:
            raise ValueError('Contact text too long')
        if name == 'website':
            parsed = urlsplit(value)
            if not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in value) or parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError('Invalid contact website')
            parsed.port  # Reject malformed or out-of-range ports before host validation.
            if ':' in parsed.hostname:
                ipaddress.IPv6Address(parsed.hostname)
            elif any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label) for label in parsed.hostname.rstrip('.').split('.')):
                raise ValueError('Invalid contact website')
        elif name.endswith('email'):
            parts = value.rsplit('@', 1)
            if len(parts) != 2 or len(value) > 254 or len(parts[0]) > 64 or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", parts[0]) or parts[0].startswith('.') or parts[0].endswith('.') or '..' in parts[0] or '.' not in parts[1] or not re.match(r'[A-Za-z]', parts[1].rsplit('.', 1)[-1]) or any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label) for label in parts[1].split('.')):
                raise ValueError('Invalid contact email')
        result[name] = value
    return result


def request_body(packages, *, fields=FIELDS):
    if not packages or len(packages) > 50 or len(set(packages)) != len(packages):
        raise ValueError('Expected 1–50 unique packages')
    if any(not isinstance(p, str) or len(p) > 250 or not PACKAGE.fullmatch(p) for p in packages):
        raise ValueError('Invalid package')
    calls = [['Ws7gDc', json.dumps([None, None, [list(fields)], None, None, [[p, 7]]]), None, p] for p in packages]
    return urlencode({'f.req': json.dumps([calls], separators=(',', ':'))}).encode()


def parse_release_response(body, packages):
    """Identity-checked release-only projection from another Play storefront.

    Some listings omit field 11 in US while publishing it elsewhere. Never
    merge another storefront's price, rating, availability or other fields.
    """
    records, seen = {}, set()
    for line in body.splitlines():
        if not line.startswith(b'[['):
            continue
        for row in json.loads(line):
            if not isinstance(row, list) or len(row)<7 or row[:2]!=['wrb.fr','Ws7gDc']:
                continue
            package=row[6]
            if not isinstance(package,str) or package not in packages:
                continue
            if package in seen:
                raise ValueError('Duplicate release response identity')
            seen.add(package)
            try:
                data=json.loads(row[2])
                if nested(data,1,3,'12',0,0)!=package:
                    continue
                values=nested(data,1,2)
                if not isinstance(values,list):
                    continue
                release=nested(values,10)
                if release is None or isinstance(release,dict):
                    release=nested(values,-1,'11')
                stamp=nested(release,1,0)
                if type(stamp) is not int or not 1<=stamp<=253402300799:
                    continue
                label=nested(release,0)
                result={'release_ts':release_calendar_timestamp(stamp,label)}
                if isinstance(label,str):
                    result['release_date']=label
                records[package]=result
            except (ValueError,TypeError,OverflowError,OSError):
                continue
    return records


def listing_record(data, package, checked_at, *, existing=False):
    if type(checked_at) is not int or checked_at <= 0:
        raise ValueError('Invalid observation time')
    if nested(data, 1, 3, '12', 0, 0) != package:
        raise ValueError('Listing identity mismatch')
    values = nested(data, 1, 2)
    if not isinstance(values, list):
        raise ValueError('Missing listing fields')

    def field(number, *path):
        value = nested(values, number - 1)
        if isinstance(value, dict) and number-1 != len(values)-1:
            raise ValueError('Invalid listing field object')
        if value is None or isinstance(value, dict):
            value = nested(values, -1, str(number))
        return nested(value, *path)

    title = field(1, 0)
    if not isinstance(title, str) or not title.strip():
        raise ValueError('Missing game title')

    def categories(value):
        if isinstance(value, list):
            for child in value:
                yield from categories(child)
        elif isinstance(value, str) and GAME.fullmatch(value):
            yield value

    cats = sorted(set(categories([field(80, 0, 0, 2), field(119)])))
    if not cats:
        category = field(80, 0, 0, 2)
        if isinstance(category, str) and re.fullmatch(r'[A-Z][A-Z_]+', category) and not category.startswith('GAME_'):
            if not existing:
                raise NonGameListing(category)
        elif existing:
            raise CategoryUnavailable('Requested Play categories unavailable')
        projection = nested(data, 1, 3, '40', 0)
        if (field(80) is None and field(119) is None and isinstance(projection, list)
                and 80 in projection and 119 in projection):
            raise CategoryUnavailable('Requested Play categories unavailable')
        if not existing:
            raise ValueError('Listing is not a verified game')
    metadata = {'package_name': package, 'title': title}
    for name, value in [('developer', field(69, 0)), ('version_name', field(141, 0, 0, 0))]:
        if value is not None:
            if not isinstance(value, str):
                raise ValueError('Invalid ' + name)
            # Normalize provider padding before the shared metadata length check.
            metadata[name] = value.strip() if name == 'version_name' else value
    icon = field(96, 0, 3, 2)
    if icon is not None:
        if not https_url(icon):
            raise ValueError('Invalid icon')
        metadata['icon_url'] = icon
    updated = field(146, 0, 1, 0)
    if updated is not None:
        if type(updated) is not int or updated <= 0:
            raise ValueError('Invalid update date')
        metadata['update_date'] = dt.datetime.fromtimestamp(updated, dt.timezone.utc).isoformat()
    play = {'package': package, 'checked_at': checked_at, 'source': 'Google Play · US'}
    try:
        description = description_text(field(73, 0, 1))
    except ValueError:
        description = None
    if description:
        play['description'] = description
    try:
        contacts = contact_record(field(70))
    except ValueError:
        # Optional public contacts must not poison a valid listing or clear saved data.
        print('::warning::Google Play contact fields unavailable for '+package+'; saved contacts preserved.', flush=True)
    else:
        if contacts is not None:
            play['contacts'] = contacts
    installs = field(14)
    if installs is not None:
        if not isinstance(installs, list):
            raise ValueError('Invalid installs')
        floor, count = nested(installs, 1), nested(installs, 2)
        # Low-install listings can supply an exact count without a public bucket.
        # Missing observations stay absent; never invent a count from the bucket.
        for key, value in [('install_floor', floor), ('install_count', count)]:
            if value is not None:
                if type(value) is not int or not 0 <= value <= 9007199254740991:
                    raise ValueError('Invalid installs')
                play[key] = value
        if floor is not None and count is not None and floor > count:
            raise ValueError('Invalid installs')
        display = nested(installs, 0)
        if display is not None:
            if not isinstance(display, str):
                raise ValueError('Invalid installs')
            play['install_display'] = display
        elif count is not None:
            # A verified exact reading with no published bucket clears an old label.
            # Whole-field absence above remains an unknown observation and preserves it.
            play['install_display'] = None
    score, count = field(52, 0, 1), field(52, 2, 1)
    if score is not None:
        if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 5:
            raise ValueError('Invalid rating')
        play['rating'] = score if score > 0 else None
    if count is not None:
        if type(count) is not int or not 0 <= count <= 9007199254740991:
            raise ValueError('Invalid rating count')
        play['rating_count'] = count
    release = field(11)
    if release is not None:
        stamp = nested(release, 1, 0)
        if type(stamp) is not int or not 1 <= stamp <= 253402300799:
            raise ValueError('Invalid release date')
        play['release_ts'] = release_calendar_timestamp(stamp, nested(release, 0))
        if isinstance(nested(release, 0), str):
            play['release_date'] = release[0]
    if release is None and updated is not None:
        play['release_fallback_ts'] = updated
    category = field(80, 0, 0, 0)
    if isinstance(category, str):
        play['category'] = category
    publisher = field(69, 1, 4, 2)
    if isinstance(publisher, str) and re.fullmatch(r'/store/apps/(?:dev|developer)\?id=[A-Za-z0-9%+_.-]+', publisher):
        play['publisher_url'] = 'https://play.google.com' + publisher
    screenshots = field(79)
    if screenshots is not None:
        shots = nested(screenshots, 0)
        if not isinstance(shots, list) or len(shots) > 256:
            raise ValueError('Invalid screenshot collection')
        urls = [nested(shot, 3, 2) for shot in shots]
        if any(not https_url(url) for url in urls):
            raise ValueError('Incomplete screenshot collection')
        play['screenshots'] = list(dict.fromkeys(urls))
    for key, value in [('video', field(101, 0, 0, 3, 2)), ('header_image', field(97, 0, 3, 2))]:
        if value is not None:
            if not https_url(value):
                raise ValueError('Invalid ' + key)
            play[key] = value
    commerce = {}
    price = field(58, 0, 0, 0, 0, 1, 0, 0)
    if price is not None:
        if type(price) not in (int, float) or not math.isfinite(price) or price < 0:
            raise ValueError('Invalid price')
        commerce['is_free'] = int(price == 0)
        label = field(58, 0, 0, 0, 0, 1, 0, 2)
        if isinstance(label, str):
            commerce['price'] = label
    # These requested fields are nullable labels, not missing numeric observations.
    # Full identity/category validation above prevents an incomplete/error response clearing them.
    commerce['ads_supported'] = listing_label_flag(field(49), 'ads')
    iap_label = field(20)
    commerce['iap'] = listing_label_flag(iap_label, 'IAP')
    commerce['iap_range'] = iap_label[0].strip() if commerce['iap'] else None
    record = {'metadata': metadata, 'play': play, 'categories': cats, 'commerce': commerce}
    if not cats:
        record['existing_non_game_category'] = field(80, 0, 0, 2)
    return record


def parse_response(body, packages, checked_at, discovery=False):
    records, errors, seen = {}, {}, set()
    for line in body.splitlines():
        if not line.startswith(b'[['):
            continue
        for row in json.loads(line):
            if not isinstance(row, list) or len(row) < 7 or row[:2] != ['wrb.fr', 'Ws7gDc']:
                continue
            package = row[6]
            if not isinstance(package, str) or package not in packages:
                continue
            if package in seen:
                raise ValueError('Duplicate Play response identity')
            seen.add(package)
            if row[2] is None and row[5] == [5]:
                records[package] = {'availability': 'removed', 'checked_at': checked_at, 'evidence': 'play_rpc_not_found'}
                continue
            try:
                records[package] = listing_record(json.loads(row[2]), package, checked_at, existing=not discovery)
            except NonGameListing as error:
                if discovery:
                    records[package] = {'availability': 'excluded', 'evidence': 'play_non_game_category', 'category': error.category}
                else:
                    errors[package] = {'code':'play_non_game_category','category':error.category}
            except CategoryUnavailable:
                errors[package] = {'code': 'play_category_unavailable', 'checked_at': checked_at}
            except (ValueError, TypeError, IndexError, KeyError, OverflowError, OSError) as error:
                errors[package] = str(error)
    for package in packages:
        if package not in records and package not in errors:
            errors[package] = 'Missing verified Play response'
    return records, errors
