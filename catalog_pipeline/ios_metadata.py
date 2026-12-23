"""One storefront per public Lookup batch. The caller owns pacing and global stops."""
import datetime as dt
from email.utils import parsedate_to_datetime
import gzip
import json
import math
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


MAX_BATCH = 200
_STOP = (401, 403, 429, 503)
_ID = re.compile(r'[1-9][0-9]{0,18}')
_ENGLISH = ('us', 'gb', 'ca', 'au', 'ie', 'nz', 'sg', 'in', 'za')


def _country(value):
    if not isinstance(value, str) or not re.fullmatch('[a-zA-Z]{2}', value):
        raise ValueError('Invalid Apple storefront')
    return value.lower()


def select_storefront(countries, preferred='us'):
    """Prefer a covered market. Only fall back to the default if coverage is absent."""
    preferred = _country(preferred)
    covered = {_country(c) for c in countries}
    for code in (preferred, *_ENGLISH):
        if code in covered:
            return code
    return min(covered, default=preferred)


class Throttled(RuntimeError):
    """The worker must signal the scheduler to stop issuing further requests."""
    def __init__(self, status, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f'Apple HTTP {status}, retry-after seconds={retry_after}')


def _retry_seconds(header):
    value = (header or '').strip()
    if re.fullmatch('[0-9]{1,12}', value):
        return int(value)
    try:
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _read(url, timeout, limit):
    request = Request(url, headers={'Accept-Encoding': 'gzip', 'Accept-Language': 'en-US',
                                    'User-Agent': 'SyzozCatalog/1.0 (+https://syzoz.com)'})
    try:
        response = urlopen(request, timeout=timeout)
    except HTTPError as exc:
        if exc.code not in (404, 410, *_STOP):
            raise
        response = exc
    with response:
        status = response.code if isinstance(response, HTTPError) else response.status
        if status in _STOP:
            raise Throttled(status, _retry_seconds((response.headers or {}).get('Retry-After')))
        if status in (404, 410):
            return None
        final = urlsplit(response.url)
        if status != 200 or final.scheme != 'https' or final.netloc != urlsplit(url).netloc:
            raise ValueError('Unexpected Apple response')
        stream = gzip.GzipFile(fileobj=response) if response.headers.get('Content-Encoding') == 'gzip' else response
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Oversized Apple response')
        return raw


def _batch(ids):
    if isinstance(ids, (str, bytes)):
        raise ValueError('Pass a sequence of Apple IDs')
    group = [str(i) for i in ids]
    if (not 1 <= len(group) <= MAX_BATCH or len(set(group)) != len(group)
            or any(not _ID.fullmatch(i) for i in group)):
        raise ValueError(f'Expected 1–{MAX_BATCH} distinct positive Apple IDs')
    return group


def _text(value):
    if isinstance(value, str) and not re.search(r'[\x00\ud800-\udfff]', value):
        return value.strip() or None


def _list(values):
    return values if isinstance(values, list) else []


def _url(value, *, media=False):
    value = _text(value)
    if not value or len(value) > 8192 or re.search(r'[\x00-\x20\\\x7f]', value):
        return None
    try:
        parsed = urlsplit(value)
        if not parsed.hostname or '@' in parsed.netloc or parsed.scheme not in ('https', 'http'):
            return None
        if media and (parsed.scheme != 'https' or parsed.port is not None or not (
                parsed.hostname.endswith('.mzstatic.com') or parsed.hostname == 'apptrailers.itunes.apple.com')):
            return None
        return value
    except ValueError:
        return None


def _epoch(value):
    if isinstance(value, str):
        try:
            date = dt.datetime.fromisoformat(value)
            if date.tzinfo:
                return int(date.timestamp())
        except (ValueError, OverflowError, OSError):
            pass


def _number(value, maximum):
    if type(value) in (float, int) and 0 <= value <= maximum:
        return float(value)


def _app_url(app_id, country):
    if not _ID.fullmatch(app_id):
        raise ValueError('Invalid Apple ID')
    return f'https://apps.apple.com/{_country(country)}/app/id{app_id}'


def _fields(row):
    return {key: value for key, value in row.items() if value not in (None, '', [])}


def _game(item, app_id, country, observed_at):
    genre_ids = [str(i) for i in _list(item.get('genreIds'))]
    genres = _list(item.get('genres'))
    category = next((_text(name) for gid, name in zip(genre_ids, genres)
                     if re.fullmatch('70[0-9]{2}', gid) and _text(name)), 'Games')
    icon = next((url for size in (512, 100, 60)
                 if (url := _url(item.get(f'artworkUrl{size}'), media=True))), None)
    shots = [url for field in ('screenshotUrls', 'ipadScreenshotUrls')
             for link in _list(item.get(field)) if (url := _url(link, media=True))]
    count = item.get('userRatingCount')
    size = str(item.get('fileSizeBytes'))
    artist = str(item.get('artistId'))
    seller = _text(item.get('sellerName'))
    return _fields(dict(
        platform='ios', id=app_id, country=country, observed_at=observed_at,
        title=_text(item['trackName']), bundle_id=_text(item.get('bundleId')),
        url=_app_url(app_id, country), developer=_text(item.get('artistName')) or seller,
        developer_id=artist if _ID.fullmatch(artist) else None,
        developer_url=_url(item.get('artistViewUrl')), seller=seller, website=_url(item.get('sellerUrl')),
        released=_epoch(item.get('releaseDate')), updated=_epoch(item.get('currentVersionReleaseDate')),
        version=_text(item.get('version')), release_notes=_text(item.get('releaseNotes')),
        rating=_number(item.get('averageUserRating'), 5),
        ratings=count if type(count) is int and 0 <= count < 2**63 else None,
        icon=icon, screenshots=list(dict.fromkeys(shots)), description=_text(item.get('description')),
        price=_number(item.get('price'), 1e12), currency=_text(item.get('currency')),
        formatted_price=_text(item.get('formattedPrice')), category=category,
        genres=[name for g in genres if (name := _text(g))],
        genre_ids=list(dict.fromkeys(['6014'] + [g for g in genre_ids if _ID.fullmatch(g)])),
        languages=[lang for code in _list(item.get('languageCodesISO2A')) if (lang := _text(code))],
        min_os=_text(item.get('minimumOsVersion')), file_size=int(size) if _ID.fullmatch(size) else None,
        content_rating=_text(item.get('trackContentRating')) or _text(item.get('contentAdvisoryRating'))))


def parse_lookup(ids, payload, country='us', observed_at=None, *, known=()):
    """Key results by requested trackId. Unrelated media, missing and conflicting rows stay unknown."""
    country = _country(country)
    rows = {i: {'state': 'unknown'} for i in _batch(ids)}
    if (not isinstance(payload, dict) or not isinstance(payload.get('results'), list)
            or payload.get('resultCount') != len(payload['results'])):
        raise ValueError('Invalid Apple lookup payload')
    observed_at = int(time.time()) if observed_at is None else observed_at
    seen = set()
    for item in payload['results']:
        if not isinstance(item, dict) or item.get('kind') != 'software' or item.get('wrapperType') != 'software':
            continue
        app_id = str(item.get('trackId'))
        if app_id not in rows:
            continue
        if app_id in seen:
            rows[app_id] = {'state': 'unknown'}
            continue
        seen.add(app_id)
        # Never label a fallback storefront's price or rating as the requested market.
        view = item.get('trackViewUrl')
        if view is not None and not re.fullmatch(
                rf'https://apps\.apple\.com/{country}/app/(?:[^/?#]+/)?id{app_id}/?(?:[?#].*)?',
                _text(view) or '', re.I):
            continue
        primary = str(item.get('primaryGenreId'))
        if not _text(item.get('trackName')):
            continue
        if app_id in known:
            # Refresh the verified game directly. Never replace it with a
            # conflicting listing or classify it as a rejected candidate.
            if primary == '6014':
                rows[app_id] = {'state': 'game', 'record': _game(item, app_id, country, observed_at)}
            continue
        if not _ID.fullmatch(primary):
            continue
        if primary != '6014':
            rows[app_id] = {'state': 'non_game'}
            continue
        rows[app_id] = {'state': 'game', 'record': _game(item, app_id, country, observed_at)}
    return rows


def lookup(ids, country='us', timeout=30, *, known=()):
    group = _batch(ids)
    url = f'https://itunes.apple.com/lookup?country={_country(country)}&limit={MAX_BATCH}&id={",".join(group)}'
    raw = _read(url, timeout, 32 * 1024 * 1024)
    payload = json.loads(raw) if raw is not None else {'resultCount': 0, 'results': []}
    return parse_lookup(group, payload, country, known=known)


def _script(html, name):
    match = re.search(r'''<script\b[^>]*\sid\s*=\s*["']?''' + name +
                      r'''["']?(?=\s|>)[^>]*>(.*?)</script>''', html, re.I | re.S)
    if not match:
        return {}
    value = json.loads(match[1])
    return value if isinstance(value, dict) else {}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _items(shelf):
    return [item for item in _list(_dict(shelf).get('items')) if isinstance(item, dict)]


def _annotations(shelves):
    fields = {}
    contacts = {'**Email**': 'developer_email', '**Phone Number**': 'phone', '**Address**': 'address'}
    for info in _items(shelves.get('information')):
        title, summary = info.get('title'), _text(info.get('summary'))
        if title == 'Category' and summary:
            fields['category'] = summary
        if title == 'In-App Purchases' and summary in ('Yes', 'No'):
            fields['iap'] = int(summary == 'Yes')
        for detail in _items(info):
            styled = _dict(_dict(detail.get('linkableText')).get('styledText'))
            raw = _text(styled.get('rawText'))
            if not raw:
                continue
            lines = [line.strip() for line in raw.splitlines()]
            # Privacy disclosures about marketing do not establish in-game ads.
            if title == 'Age Rating' and '**Contains**' in lines:
                labels = lines[lines.index('**Contains**') + 1:]
                if labels:
                    fields['ads'] = int('Advertising' in labels)
            if title in ('Provider', 'Seller') and lines[0] in contacts:
                key = contacts[lines[0]]
                value = '\n'.join(lines[1:]).strip()
                if key == 'developer_email' and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', value):
                    continue
                if value and len(value) <= 2000:
                    fields[key] = value
    return fields


def _links(shelves):
    names = {'Developer Website': 'website', 'Website': 'website', 'Support': 'support_url',
             'App Support': 'support_url', 'Privacy Policy': 'privacy_url'}
    links = _items(shelves.get('notPurchasedLinks')) + _items(shelves.get('purchasedLinks'))
    for description in _items(shelves.get('description')):
        links.extend(_list(description.get('developerLinks')))
    fields = {}
    for item in links:
        label = _text(_dict(item).get('text'))
        if label in names:
            url = _url(_dict(item.get('clickAction')).get('url'))
            if url:
                fields[names[label]] = url
    return fields


def parse_listing(record, html):
    """Supplement only a matching product and market. Ignore all recommended app shelves."""
    if isinstance(html, bytes):
        html = html.decode('utf-8')
    data = _script(html, 'serialized-server-data')
    entries = _list(data.get('data'))
    entry = _dict(entries[0]) if entries else {}
    intent, page = _dict(entry.get('intent')), _dict(entry.get('data'))
    lockup = _dict(page.get('lockup'))
    if (intent.get('$kind') != 'ProductPageIntent' or str(intent.get('id')) != record['id']
            or _country(intent.get('storefront')) != record['country']
            or str(lockup.get('adamId')) != record['id']
            or (record.get('bundle_id') and lockup.get('bundleId') != record['bundle_id'])):
        raise ValueError('Unexpected or missing Apple product identity')
    shelves = _dict(page.get('shelfMapping'))
    fields = _annotations(shelves)
    fields.update(_links(shelves))
    fields['subtitle'] = _text(lockup.get('subtitle'))
    offer = _dict(page.get('titleOfferDisplayProperties'))
    if str(offer.get('adamId')) == record['id'] and type(offer.get('hasInAppPurchases')) is bool:
        fields['iap'] = int(offer['hasInAppPurchases'])
    previews = []
    for name, shelf in shelves.items():
        if name.startswith(('product_media_phone_', 'product_media_pad_')):
            for item in _items(shelf):
                video = _url(_dict(item.get('video')).get('videoUrl'), media=True)
                if video:
                    previews.append(video)
    fields['previews'] = list(dict.fromkeys(previews))
    schema = _script(html, 'software-application')
    if schema.get('@type') == 'SoftwareApplication' and schema.get('name') == lockup.get('title'):
        fields['keywords'] = [tag for k in _list(schema.get('keywords')) if (tag := _text(k))]
    return {**record, **_fields(fields)}


def enrich(record, timeout=30):
    url = _app_url(record['id'], record['country'])
    raw = _read(url, timeout, 8 * 1024 * 1024)
    return record if raw is None else parse_listing(record, raw)
