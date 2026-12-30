"""Strict StoreBrowse observation adapter using the shared Steam parsers."""
import json
import re
import time
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from .steam_fields import normalize, timestamp, store_json_fields, store_detail_json
from .steam_developers import developer_rows
from steam_releases import review_fields

DATA_REQUEST = {'include_release': True, 'include_basic_info': True,
                'include_assets': True, 'include_platforms': True, 'include_reviews': True,
                'include_tag_count': 20, 'include_screenshots': True, 'include_trailers': True,
                'include_full_description': True, 'include_best_purchase_option': True}


def valid_identity_alias(appid, canonical_appid, store_path):
    return (type(appid) is int and 1 <= appid <= 2**32-1
            and type(canonical_appid) is int and 1 <= canonical_appid <= 2**32-1
            and canonical_appid != appid and isinstance(store_path, str) and len(store_path) <= 512
            and re.fullmatch(r'app/' + str(canonical_appid) + r'(?:/[^?#]*)?', store_path) is not None)


def neutral_listing_issue(appid, item):
    """An identified unavailable/ineligible listing is evidence to defer, never removal."""
    if not isinstance(item, dict) or type(item.get('id', item.get('appid'))) is not int or item.get('id', item.get('appid')) != appid:
        return None
    result = item.get('success')
    if type(result) is not int:
        return None
    observed_appid = item.get('appid', appid)
    if type(observed_appid) is not int:
        return None
    if result != 1:
        # Real StoreBrowse unavailable objects retain the requested id but use appid=0.
        if observed_appid not in (0, appid):
            return None
        return {'code': 'steam_listing_unavailable', 'source_result': result}
    if observed_appid != appid:
        if (type(item.get('item_type')) is int and item['item_type']==0
                and valid_identity_alias(appid, observed_appid, item.get('store_url_path'))):
            return {'code':'steam_identity_alias','source_result':1,'canonical_appid':observed_appid,'store_url_path':item['store_url_path']}
        return None
    kind = item.get('type')
    platforms = item.get('platforms', {})
    windows = platforms.get('windows') if isinstance(platforms, dict) else None
    if (type(kind) is int and kind != 0) or windows is False:
        issue = {'code': 'steam_ineligible_listing', 'source_result': 1}
        if type(kind) is int:
            issue['type'] = kind
        if type(windows) is bool:
            issue['windows'] = windows
        return issue
    if (type(kind) is int and kind == 0 and type(item.get('item_type')) is int
            and item['item_type'] == 0 and isinstance(platforms, dict) and 'windows' not in platforms):
        return {'code': 'steam_platform_unavailable', 'source_result': 1, 'windows': None}
    if (type(kind) is int and kind == 0 and type(item.get('item_type')) is int
            and item['item_type'] == 0 and windows is True
            and isinstance(item.get('name'), str) and not item['name'].strip()):
        return {'code': 'steam_title_unavailable', 'source_result': 1, 'title': ''}
    return None


def _has_demo(appid, item):
    """Read the demo relationship on a verified StoreBrowse game, never its title."""
    related = item.get('related_items', {})
    if not isinstance(related, dict):
        return None
    malformed = False
    for key in ('demo_appid', 'demos'):
        entries = related.get(key, [])
        if not isinstance(entries, list):
            malformed = True
            continue
        for entry in entries:
            demo = entry if key == 'demo_appid' else (entry.get('appid') if isinstance(entry, dict) else None)
            if type(demo) is int and 0 < demo < 2**32 and demo != appid:
                return True
            malformed = True
    # StoreBrowse omits empty repeated fields, sometimes the entire related_items
    # object. Only a visible listing can remove a previously observed demo.
    if not malformed and item.get('visible') is True:
        return False
    return None


def verified_game_name(appid, item, checked_at):
    if type(appid) is not int or not 1 <= appid <= 2**32-1 or type(checked_at) is not int or checked_at < 1:
        raise ValueError('Invalid identity/time')
    if not isinstance(item, dict) or type(item.get('success')) is not int or item['success'] != 1:
        raise ValueError('Listing unavailable; not proof of removal')
    if type(item.get('id', item.get('appid'))) is not int or item.get('id', item.get('appid')) != appid or ('appid' in item and type(item['appid']) is not int) or item.get('appid', appid) != appid:
        raise ValueError('Listing identity mismatch')
    if type(item.get('type')) is not int or item['type'] != 0 or type(item.get('item_type')) is not int or item['item_type'] != 0:
        raise ValueError('Not a verified Steam game')
    name = item.get('name')
    if not isinstance(name, str) or not name.strip():
        raise ValueError('Missing title')
    platforms = item.get('platforms')
    if not isinstance(platforms, dict) or platforms.get('windows') is not True:
        raise ValueError('Windows support not verified')
    return name


def listing_record(appid, item, checked_at, tag_names):
    name = verified_game_name(appid, item, checked_at)
    row = normalize(appid, {'common': {'name': name, 'type': 'game', 'oslist': 'windows'}})
    # normalize has legacy defaults; missing provider fields must not erase values.
    row = {k: v for k, v in row.items() if v is not None and k not in ('icon', 'developer', 'coming_soon')}
    basic = item.get('basic_info', {})
    if not isinstance(basic, dict):
        raise ValueError('Invalid basic info')
    for company in ('developers', 'publishers'):
        if company in basic and (not isinstance(basic[company], list) or len(basic[company]) > 100 or any(not isinstance(d, dict) or not isinstance(d.get('name'), str) for d in basic[company])):
            raise ValueError('Invalid ' + company)
    # StoreBrowse can append empty company-name placeholders. Keep valid names;
    # an all-placeholder list is unavailable, not an explicit collection clear.
    basic = dict(basic)
    for company in ('developers', 'publishers'):
        if company not in basic:
            continue
        entries = basic[company]
        cleaned = [{**entry, 'name': entry['name'].strip()} for entry in entries if entry['name'].strip()]
        if entries and not cleaned:
            basic.pop(company)
        else:
            basic[company] = cleaned
    if 'full_description_bbcode' in item and not isinstance(item['full_description_bbcode'], str):
        raise ValueError('Invalid description')
    if 'developers' in basic:
        developers = basic['developers']
        if not isinstance(developers, list) or any(not isinstance(d, dict) or not isinstance(d.get('name'), str) for d in developers):
            raise ValueError('Invalid developers')
        row['developer'] = ', '.join(d['name'] for d in developers)[:500]
    if 'is_free' in item:
        if type(item['is_free']) is not bool:
            raise ValueError('Invalid free flag')
        row['is_free'] = item['is_free']
    purchase = item.get('best_purchase_option')
    if row.get('is_free') is True:
        row['price'] = '0'
    elif isinstance(purchase, dict) and isinstance(purchase.get('formatted_final_price'), str):
        row['price'] = purchase['formatted_final_price']
    categories = item.get('categories')
    if isinstance(categories, dict) and 'feature_categoryids' in categories:
        features = categories['feature_categoryids']
        if not isinstance(features, list) or any(type(i) is not int or i < 0 for i in features):
            raise ValueError('Invalid feature categories')
        row['iap'] = 35 in features
    release = item.get('release', {})
    if not isinstance(release, dict):
        raise ValueError('Invalid release')
    if type(release.get('is_coming_soon')) is bool:
        row['coming_soon'] = release['is_coming_soon']
    for source, target in [('steam_release_date', 'release_ts'), ('original_release_date', 'original_release_ts')]:
        if source in release:
            if type(release[source]) is bool:
                raise ValueError('Invalid release timestamp')
            value = timestamp(release[source])
            if value is not None:
                row[target] = value
    # StoreBrowse serializes protobuf false flags by omission. A verified
    # release block with an elapsed Steam launch timestamp must clear a stale
    # prerelease flag even when the optional appdetails request is unavailable.
    # Do not infer a release from reviews, an absent block, or a future date.
    if ('is_coming_soon' not in release and 'release_ts' in row
            and row['release_ts'] <= checked_at
            and not release.get('coming_soon_display')):
        row['coming_soon'] = False
    assets = item.get('assets', {})
    if not isinstance(assets, dict):
        raise ValueError('Invalid assets')
    icon = assets.get('community_icon')
    if icon is not None:
        if not isinstance(icon, str) or len(icon) != 40 or any(c not in '0123456789abcdefABCDEF' for c in icon):
            raise ValueError('Invalid icon hash')
        row['icon'] = f'https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps/{appid}/{icon.lower()}.jpg'
    row.update(store_json_fields(item, tag_names, checked_at))
    reviews = review_fields(appid, item, checked_at)
    if reviews is not None:
        row.update({k: v for k, v in reviews.items() if k != 'appid'})
    if 'screenshots' in item:
        shots = item['screenshots']
        if not isinstance(shots, dict):
            raise ValueError('Invalid screenshot collection')
        for kind in ('all_ages_screenshots', 'mature_content_screenshots'):
            entries = shots.get(kind, [])
            if not isinstance(entries, list) or any(not isinstance(e, dict) or not isinstance(e.get('filename'), str) or not e['filename'].startswith(f'steam/apps/{appid}/') or '..' in e['filename'] or '://' in e['filename'] for e in entries):
                raise ValueError('Invalid screenshot entry')
    if 'trailers' in item:
        trailers = item['trailers']
        if not isinstance(trailers, dict):
            raise ValueError('Invalid trailer collection')
        for kind in ('highlights', 'other_trailers'):
            entries = trailers.get(kind, [])
            if not isinstance(entries, list) or len(entries) > 256:
                raise ValueError('Invalid trailer collection')
            for trailer in entries:
                if not isinstance(trailer, dict):
                    raise ValueError('Invalid trailer entry')
                if 'adaptive_trailers' not in trailer:
                    continue
                if not isinstance(trailer['adaptive_trailers'], list):
                    raise ValueError('Invalid trailer streams')
                for video in trailer['adaptive_trailers']:
                    if not isinstance(video, dict) or not isinstance(video.get('encoding'), str) or not isinstance(video.get('cdn_path'), str) or not video['cdn_path'].startswith(str(appid)+'/') or '..' in video['cdn_path'] or '://' in video['cdn_path']:
                        raise ValueError('Invalid trailer stream')
    detail = store_detail_json(row, {**item, 'basic_info': basic}, checked_at)
    has_demo = _has_demo(appid, item)
    if has_demo is not None:
        detail['has_demo'] = has_demo
    detail.pop('genres', None)  # StoreBrowse tags are not a complete genre list.
    for company in ('publishers', 'developers'):
        if company not in basic:
            detail.pop(company, None)
    if 'iap' not in row:
        detail.pop('categories', None)
    # Existing Steam cards use the landscape header. Refresh both the preferred
    # card image and its fallback; absent/malformed assets are not removals.
    if detail.get('header_image'):
        detail['card_image'] = detail['header_image']
    else:
        detail.pop('header_image', None)
    if 'release' not in item or detail.get('release_label') is None:
        detail.pop('release_label', None)
    # Partial responses cannot authorize clearing a whole media collection.
    for source, target in [('screenshots', 'screenshots'), ('trailers', 'trailers')]:
        if source not in item:
            detail.pop(target, None)
    if 'full_description_bbcode' not in item:
        detail.pop('description', None)
    # A future/unsupported encoding is not evidence that existing trailers disappeared.
    if 'trailers' in item:
        supplied = sum(len(item['trailers'].get(kind, [])) for kind in ('highlights', 'other_trailers'))
        if len(detail['trailers']) != supplied:
            detail.pop('trailers', None)
    linked = developer_rows(item)
    if linked:
        row['steam_developers'] = linked
    return row, detail


def confirm_listing_identity_fields(appid, timeout):
    """Supplement only explicit fields from an identity-matched appdetails game."""
    url = 'https://store.steampowered.com/api/appdetails?' + urlencode({'appids': appid, 'cc': 'us', 'l': 'english'})
    try:
        with urlopen(Request(url, headers={'User-Agent': 'SyzozCatalog/2.0'}), timeout=timeout) as response:
            raw = response.read(1_000_001)
        if len(raw) > 1_000_000:
            return {}
        document = json.loads(raw)
        entry = document.get(str(appid)) if isinstance(document, dict) else None
        data = entry.get('data') if isinstance(entry, dict) and entry.get('success') is True else None
        if not isinstance(data, dict) or type(data.get('steam_appid')) is not int or data['steam_appid'] != appid or data.get('type') != 'game':
            return {}
        platforms = data.get('platforms')
        value = platforms.get('windows') if isinstance(platforms, dict) else None
        fields = {'windows': value} if type(value) is bool else {}
        name = data.get('name')
        if isinstance(name, str) and 0 < len(name.strip()) <= 1024:
            fields['name'] = name.strip()
        return fields
    except (OSError, ValueError, HTTPException):
        return {}


def fetch_items(appids, timeout=30, *, data_request=DATA_REQUEST):
    if not appids or len(appids) > 50 or len(set(appids)) != len(appids) or any(type(i) is not int or not 1 <= i <= 2**32-1 for i in appids):
        raise ValueError('Expected 1–50 unique AppIDs')
    deadline = time.monotonic() + timeout
    payload = {'ids': [{'appid': i} for i in appids], 'context': {'language': 'english', 'country_code': 'US'}, 'data_request': data_request}
    url = 'https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?' + urlencode({'input_json': json.dumps(payload)})
    with urlopen(Request(url, headers={'User-Agent': 'SyzozCatalog/2.0'}), timeout=timeout) as response:
        raw = response.read(12_000_001)
    if len(raw) > 12_000_000:
        raise ValueError('Steam response too large')
    document = json.loads(raw)
    envelope = document.get('response') if isinstance(document, dict) else None
    items = envelope.get('store_items') if isinstance(envelope, dict) else None
    if not isinstance(items, list):
        raise ValueError('Missing Steam items')
    by_id = {}
    for item in items:
        appid = item.get('id', item.get('appid')) if isinstance(item, dict) else None
        if type(appid) is not int or appid not in appids or appid in by_id:
            raise ValueError('Unexpected or duplicate Steam identity')
        by_id[appid] = item
    for appid, item in by_id.items():
        platforms = item.get('platforms', {})
        if (type(item.get('success')) is not int or item['success'] != 1
                or type(item.get('appid')) is not int or item['appid'] != appid
                or type(item.get('type')) is not int or item['type'] != 0
                or type(item.get('item_type')) is not int or item['item_type'] != 0
                or not isinstance(platforms, dict)):
            continue
        missing_windows = 'windows' not in platforms
        missing_name = isinstance(item.get('name'), str) and not item['name'].strip()
        if not missing_windows and not missing_name:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        fields = confirm_listing_identity_fields(appid, min(5, remaining))
        if missing_windows and 'windows' in fields:
            item = {**item, 'platforms': {**platforms, 'windows': fields['windows']}}
        if missing_name and 'name' in fields:
            item = {**item, 'name': fields['name']}
        by_id[appid] = item
    return by_id


def query_page(start, timeout=30):
    if type(start) is not int or start < 0:
        raise ValueError('Invalid Steam offset')
    payload = {'query_name': 'syzoz_database_discovery_v2',
               'query': {'start': start, 'count': 100, 'sort': 2, 'filters': {'type_filters': {'include_games': True}}},
               'context': {'language': 'english', 'country_code': 'US'},
               'data_request': {'include_basic_info': True}}
    url = 'https://api.steampowered.com/IStoreQueryService/Query/v1/?' + urlencode({'input_json': json.dumps(payload)})
    with urlopen(Request(url, headers={'User-Agent': 'SyzozCatalog/2.0'}), timeout=timeout) as response:
        raw = response.read(4_000_001)
    if len(raw) > 4_000_000:
        raise ValueError('Steam discovery page exceeds limit')
    document = json.loads(raw)
    result = document.get('response') if isinstance(document, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get('metadata'), dict):
        raise ValueError('Invalid Steam discovery envelope')
    items, total = result.get('store_items'), result['metadata'].get('total_matching_records')
    if isinstance(total, str) and total.isascii() and total.isdecimal():
        total = int(total)
    # Protobuf JSON omits an empty repeated field at the end of a live result set.
    metadata = result['metadata']
    if items is None and type(total) is int and total >= 0 and start >= total and type(metadata.get('count')) is int and metadata['count'] == 0 and metadata.get('start') == start:
        items = []
    if not isinstance(items, list) or len(items) > 100 or type(total) is not int or total < 0 or not items and start < total:
        raise ValueError('Incomplete Steam discovery page')
    appids = set()
    for item in items:
        appid = item.get('appid', item.get('id')) if isinstance(item, dict) else None
        if type(appid) is not int or not 1 <= appid <= 2**32-1 or type(item.get('success')) is not int or item['success'] != 1:
            raise ValueError('Invalid Steam discovery identity')
        if appid in appids:
            raise ValueError('Duplicate Steam discovery identity')
        appids.add(appid)
    return sorted('steam:' + str(i) for i in appids), total
