"""Deterministic, package-only Google Play sitemaps for discovery workers."""
import gzip
import io
import zlib
from xml.parsers import expat

from play_discovery import PACKAGE, packages

MAX_PACKAGES = 100_000  # Same page limit as discovery registration.
MAX_BYTES = 32 * 1024 * 1024  # Fits 100,000 rows with 250-character IDs.
HEADER = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
          b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n')
ROW = b'<url><loc>https://play.google.com/store/apps/details?id=%s</loc></url>\n'
FOOTER = b'</urlset>\n'


def _xml(ids):
    # PACKAGE permits only ASCII letters, digits, underscores and dots.
    return HEADER + b''.join(ROW % pkg.encode('ascii') for pkg in ids) + FOOTER


def encode_page(packages):
    """Normalize to the same sorted, unique package list used by discovery."""
    ids = set()
    for pkg in packages:
        if not isinstance(pkg, str) or len(pkg) > 250 or not PACKAGE.fullmatch(pkg):
            raise ValueError('Invalid Google Play package')
        ids.add(pkg)
        if len(ids) > MAX_PACKAGES:
            raise ValueError('Too many Google Play packages')
    return gzip.compress(_xml(sorted(ids)), compresslevel=6, mtime=0)


def decode_page(data):
    """Read one prepared .xml.gz, rejecting partial or silently skipped rows."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ValueError('Invalid compressed Google Play page size')
    # Bound inflation before handing the original gzip stream to discovery.
    stream = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        xml = stream.decompress(data, MAX_BYTES + 1)
    except zlib.error as error:
        raise ValueError('Corrupt Google Play gzip stream') from error
    if len(xml) > MAX_BYTES or not stream.eof or stream.unused_data:
        raise ValueError('Oversized, incomplete or trailing Google Play gzip data')
    if (not xml.startswith(HEADER) or not xml.endswith(FOOTER) or
            b'<!' in xml or b'&' in xml or xml.count(b'<loc') > MAX_PACKAGES):
        raise ValueError('Invalid prepared Google Play sitemap')
    try:
        ids = packages(io.BytesIO(data))
    except (EOFError, gzip.BadGzipFile, zlib.error, expat.ExpatError) as error:
        raise ValueError('Unreadable Google Play sitemap') from error
    # The provider parser deliberately ignores unrelated URLs and invalid IDs.
    # In prepared files these indicate corruption, even if no IDs were returned.
    if xml != _xml(ids):
        raise ValueError('Unexpected prepared Google Play sitemap content')
    return ids
