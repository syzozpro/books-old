"""Follow only the creator links attached to StoreBrowse developer credits."""
from contextlib import contextmanager
from .steam_followers import FollowerSource


def valid_clan_id(value):
    return type(value) is int and 0 < value < 2**32


def developer_rows(item):
    """Extract linked developers from a verified game, keeping StoreBrowse credit order."""
    basic = item.get('basic_info') if isinstance(item, dict) else None
    entries = basic.get('developers') if isinstance(basic, dict) else None
    if not isinstance(entries, list) or len(entries) > 100:
        return []
    linked = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        clan_id, name = entry.get('creator_clan_account_id'), entry.get('name')
        if not valid_clan_id(clan_id) or not isinstance(name, str):
            continue
        name = name.strip()
        try:
            size = len(name.encode('utf-8'))
        except UnicodeEncodeError:
            continue
        if not 1 <= size <= 255 or any(ord(c) < 32 or ord(c) == 127 for c in name):
            continue
        linked.setdefault(clan_id, {'name':name, 'clan_id':clan_id})
    return list(linked.values())


def creator_count(clan_id, data):
    if (not isinstance(data, dict) or type(data.get('success')) is not int or data['success'] != 1
            or not valid_clan_id(data.get('creator_clan_id')) or data['creator_clan_id'] != clan_id
            or not isinstance(data.get('name'), str) or not data['name'].strip()):
        return None
    count = data.get('followers')
    return count if type(count) is int and 0 <= count < 2**32 else None


class GameDevelopers(FollowerSource):
    workers = 2
    phase = 'steam_developer_followers'
    host = 'store.steampowered.com'
    path = '/curator/{}/ajaxgetcreatorhomeinfo/'
    parse = staticmethod(creator_count)

    def __init__(self):
        super().__init__()
        self.cache = {}

    @contextmanager
    def observations(self, clan_ids, timeout):
        """Cache successful counts and original read times for this worker's lifetime."""
        ids = dict.fromkeys(i for i in clan_ids if valid_clan_id(i))
        missing = (i for i in ids if i not in self.cache)
        observations = {}
        with self.batch(missing, timeout) as results:
            yield observations
        self.cache.update(results)
        for i in ids:
            if i in self.cache:
                count, at = self.cache[i]
                observations[i] = {'followers':count, 'checked_at':at}

    def fetch(self, clan_ids, timeout=15):
        """Collect one standalone batch of up to 100 linked creator IDs."""
        with self.observations(clan_ids, timeout) as results:
            pass
        return results


@contextmanager
def observe_developers(source, rows, timeout):
    if source is None:
        yield
        return
    credits = [entry for row in rows for entry in row.get('steam_developers', ())]
    with source.observations((entry['clan_id'] for entry in credits), timeout) as results:
        yield
    for entry in credits:
        entry.update(results.get(entry['clan_id'], {}))
