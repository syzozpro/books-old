"""Optional game follower counts from Steam Community's official game groups."""
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from email.utils import parsedate_to_datetime
from http.client import HTTPSConnection, HTTPException
import json
import threading
import time


def game_count(appid, data):
    if (not isinstance(data, dict) or data.get('success') != 1
            or type(data.get('appid')) is not int or data['appid'] != appid
            or data.get('is_ogg') is not True):
        return None
    count = data.get('member_count')
    return count if type(count) is int and 0 <= count < 2**32 else None


class GameFollowers:
    """Refresh and discovery share one pool and one cooldown per GitHub worker."""
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='steam-followers')
        self.lock = threading.Lock()
        self.retry_at = 0

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)

    def paused(self):
        with self.lock:
            return time.monotonic() < self.retry_at

    def pause(self, status, retry_after):
        delay = 60
        if retry_after:
            try:
                delay = max(delay, float(retry_after) if retry_after.isdigit() else
                            parsedate_to_datetime(retry_after).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError, OSError):
                pass
        with self.lock:
            self.retry_at = max(self.retry_at, time.monotonic() + delay)
        print(json.dumps({'phase':'steam_followers', 'http_status':status, 'status':'paused'}), flush=True)

    def read(self, appid, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or self.paused():
            return None
        # Make one direct request. Redirects and HTML cannot prove group ownership.
        path = f'/ogg/{appid}/ajaxgetvanityandclanid/'
        with closing(HTTPSConnection('steamcommunity.com', timeout=min(6, remaining))) as connection:
            connection.request('GET', path, headers={'User-Agent':'SyzozCatalog/2.0',
                                                     'X-Requested-With':'XMLHttpRequest'})
            with connection.getresponse() as response:
                if response.status in (403, 429, 503):
                    self.pause(response.status, response.getheader('Retry-After'))
                if response.status != 200:
                    return None
                raw = response.read(100_001)
                # A size-limited read can return early without raising IncompleteRead.
                if response.length:
                    return None
        if len(raw) > 100_000 or time.monotonic() > deadline:
            return None
        count = game_count(appid, json.loads(raw))
        if count is not None:
            return count, int(time.time())


@contextmanager
def observe_followers(source, rows, timeout):
    """Overlap existing listing work. Only the submitting thread can update rows."""
    if source is None or timeout <= 0 or source.paused():
        yield
        return
    deadline = time.monotonic() + min(15, timeout)
    pending = {}
    try:
        for row in rows:
            if source.paused():
                break
            try:
                future = source.pool.submit(source.read, row['appid'], deadline)
            except (RuntimeError, OSError):
                # Thread exhaustion must not prevent the primary listing submission.
                break
            pending[future] = row
        yield
        completed, _ = wait(pending, timeout=max(0, deadline - time.monotonic()))
        observed = 0
        for future in completed:
            try:
                result = future.result()
            except (OSError, HTTPException, ValueError, RuntimeError):
                continue
            if result is not None:
                count, checked_at = result
                pending[future].update(followers=count, followers_checked_at=checked_at)
                observed += 1
        if pending:
            print(json.dumps({'phase':'steam_followers', 'requested':len(pending),
                              'observed':observed, 'missing_values':'preserved'}), flush=True)
    finally:
        for future in pending:
            future.cancel()
