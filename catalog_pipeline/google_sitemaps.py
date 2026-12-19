"""Stream a complete Google Play sitemap snapshot in page order."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
import re
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import __version__ as urllib_version

from play_discovery import sitemap, sitemap_url


class _PlayConnections:
    """Reuse a verified connection per thread for the duration of this snapshot."""
    def __init__(self):
        self.context = ssl.create_default_context()
        self.local = threading.local()
        self.connections = []

    @contextmanager
    def open(self, request, timeout):
        if request.type != 'https' or request.host != 'play.google.com' or not request.selector.startswith('/sitemaps/'):
            raise ValueError('Unexpected Google Play sitemap URL')
        connection = getattr(self.local, 'connection', None)
        if connection is None:
            connection = HTTPSConnection(request.host, timeout=timeout, context=self.context)
            self.local.connection = connection
            self.connections.append(connection)
        connection.timeout = timeout
        try:
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            headers = {'User-Agent': 'Python-urllib/' + urllib_version, **dict(request.header_items())}
            connection.request('GET', request.selector, headers=headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise HTTPError(request.full_url, response.status, response.reason, response.headers, None)
                yield response
        except HTTPError:
            connection.close()
            raise
        except OSError as error:
            connection.close()
            raise URLError(error) from error
        except Exception:
            connection.close()
            raise

    def close(self):
        for connection in self.connections:
            connection.close()


def iter_google(snapshot, pages, parallelism=50):
    """Yield (zero-based page number, package IDs) or raise on an unreadable page."""
    if not isinstance(snapshot, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d{8,12}', snapshot):
        raise ValueError('Invalid Google sitemap snapshot')
    if type(pages) is not int or pages < 1:
        raise ValueError('Invalid Google sitemap page count')
    if type(parallelism) is not int or not 1 <= parallelism <= 100:
        raise ValueError('Invalid Google sitemap concurrency')

    connections = _PlayConnections()

    def read(number):
        url = sitemap_url(snapshot, number, pages)
        packages, _ = sitemap(url, deadline=time.monotonic() + 90, opener=connections.open)
        if not isinstance(packages, list):
            raise ValueError(f'Missing full contents of Google sitemap page {number}')
        return packages

    # Read ahead past slow pages without buffering the entire snapshot.
    pending = deque()
    next_page = 0
    with closing(connections), ThreadPoolExecutor(max_workers=parallelism) as pool:
        try:
            for number in range(pages):
                while next_page < pages and len(pending) < 4 * parallelism:
                    pending.append(pool.submit(read, next_page))
                    next_page += 1
                yield number, pending.popleft().result()
        finally:
            for future in pending:
                future.cancel()
