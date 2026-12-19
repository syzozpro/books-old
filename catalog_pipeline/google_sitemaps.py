"""Stream a complete Google Play sitemap snapshot in page order."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import re
import time

from play_discovery import sitemap, sitemap_url


def iter_google(snapshot, pages, parallelism=50, *, start=0, stop=None):
    """Yield (zero-based page number, package IDs) or raise on an unreadable page."""
    if not isinstance(snapshot, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d{8,12}', snapshot):
        raise ValueError('Invalid Google sitemap snapshot')
    if type(pages) is not int or pages < 1:
        raise ValueError('Invalid Google sitemap page count')
    if type(parallelism) is not int or not 1 <= parallelism <= 100:
        raise ValueError('Invalid Google sitemap concurrency')
    stop = pages if stop is None else stop
    if not 0 <= start <= stop <= pages:
        raise ValueError('Invalid Google sitemap range')

    def read(number):
        url = sitemap_url(snapshot, number, pages)
        packages, _ = sitemap(url, deadline=time.monotonic() + 90)
        if not isinstance(packages, list):
            raise ValueError(f'Missing full contents of Google sitemap page {number}')
        return packages

    # Read ahead past slow pages without buffering the entire snapshot.
    pending = deque()
    next_page = start
    with ThreadPoolExecutor(max_workers=parallelism) as pool:
        try:
            for number in range(start, stop):
                while next_page < stop and len(pending) < 4 * parallelism:
                    pending.append(pool.submit(read, next_page))
                    next_page += 1
                yield number, pending.popleft().result()
        finally:
            for future in pending:
                future.cancel()
