"""One-shot sitemap integrity check. No catalog access or listing downloads."""
from collections import deque
import gzip
from io import BytesIO
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit, urldefrag
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

from catalog_pipeline.play import PACKAGE

ORIGIN = 'https://appsxray.com'
AGENT = 'SyzozSitemapCheck'
MAX_BYTES = 52_428_800


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def download(url):
    req = Request(url, headers={
        'User-Agent': AGENT + '/1.0 (+https://github.com/syzozpro/books-old)',
        'Accept-Encoding': 'gzip',
    })
    with build_opener(NoRedirect).open(req, timeout=40) as response:
        if response.status != 200:
            raise ValueError(f'HTTP {response.status}')
        raw = response.read(MAX_BYTES + 1)
        length = response.headers.get('Content-Length')
        if length and len(raw) != int(length):
            raise ValueError('Incomplete response')
    if len(raw) > MAX_BYTES:
        raise ValueError('Download exceeds sitemap size limit')
    return raw


def decode(raw):
    if not raw.startswith(b'\x1f\x8b'):
        return raw
    with gzip.GzipFile(fileobj=BytesIO(raw)) as stream:
        xml = stream.read(MAX_BYTES + 1)
    if len(xml) > MAX_BYTES:
        raise ValueError('Uncompressed sitemap exceeds limit')
    return xml


def inspect(xml):
    root = ET.fromstring(xml)
    kind = root.tag.split('}')[-1]
    if kind not in ('sitemapindex', 'urlset'):
        raise ValueError('Expected sitemap XML')
    entry = 'sitemap' if kind == 'sitemapindex' else 'url'
    children = []
    packages = []
    if not len(root):
        raise ValueError('Empty sitemap')
    for item in root:
        loc = (item.findtext('{*}loc') or '').strip()
        if item.tag.split('}')[-1] != entry or not loc:
            raise ValueError('Invalid sitemap entry')
        if kind == 'sitemapindex':
            children.append(loc)
        elif loc.startswith(ORIGIN + '/app/'):
            package = unquote(urlsplit(loc).path[5:].removesuffix('/'))
            if len(package) <= 250 and PACKAGE.fullmatch(package):
                packages.append(package)
        else:
            raise ValueError('Unexpected non-application URL in app sitemap')
    return children, 0 if children else len(root), packages


def configured_roots():
    """Independent root URLs only. Index contents are read afresh on each run."""
    seeds = os.environ.get('APPSXRAY_SITEMAP_ROOTS', '').strip()
    if not seeds:
        seeds = Path(__file__).with_name('appsxray-roots.txt').read_text(encoding='utf-8')
    return list(dict.fromkeys(seeds.split()))


def audit(roots, fetch=download, sleep=time.sleep, output=None):
    if not roots:
        raise ValueError('No sitemap roots supplied')
    print(f'Configured sitemap roots: {len(roots)}')
    queue = deque(roots)
    seen = set()
    unique = set()
    failed = indexes = files = urls = apps = wire = expanded = 0
    app_bytes = app_wire = 0
    denial = None
    while queue:
        url = urldefrag(queue.popleft()).url
        if url in seen:
            continue
        seen.add(url)
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != 'https' or parsed.netloc != urlsplit(ORIGIN).netloc
                    or not parsed.path.startswith(('/sitemap-apps-', '/sitemaps/apps-'))
                    or not parsed.path.endswith(('.xml', '.xml.gz')) or parsed.query
                    or '..' in parsed.path or '%' in parsed.path):
                raise ValueError('Expected an AppsXray application sitemap URL')
            if len(seen) > 1:
                sleep(1)
            print(f'GET {parsed.path!r}')
            raw = fetch(url)
            xml = decode(raw)
            nested, total, packages = inspect(xml)
            if total:
                if output is not None:
                    (output / f'{files:06}.xml').write_bytes(xml)
                app_bytes += len(xml)
                app_wire += len(raw)
                before = len(unique)
                unique.update(packages)
                added = len(unique) - before
                print(f'File {files + 1}: {total:,} entries, {added:,} new IDs, '
                      f'{len(packages) - added:,} duplicates, {total - len(packages):,} invalid. '
                      f'Running unique packages: {len(unique):,}')
            wire += len(raw)
            expanded += len(xml)
            queue.extend(nested)
            indexes += bool(nested)
            files += not nested
            urls += total
            apps += len(packages)
            print(f'OK {parsed.path!r}: {len(nested)} children, {total} URLs, {len(packages)} valid package IDs')
        except HTTPError as exc:
            failed += 1
            print(f'HTTP {exc.code} for {parsed.path!r}')
            if exc.code in (401, 403, 429):
                denial = exc.code
                break
        except (OSError, EOFError, ValueError, ET.ParseError) as exc:
            failed += 1
            print(f'Invalid sitemap {len(seen)}: {type(exc).__name__} {str(exc)[:120]!r}')
    success = bool(files and apps and not (failed or queue))
    status = 'PASS' if success else f'STOPPED (HTTP {denial})' if denial else 'INCOMPLETE'
    report = (
        f'AppsXray sitemap check — {status}\n\n'
        f'- Configured roots: {len(roots)}. Valid indexes: {indexes}. Valid URL files: {files}.\n'
        f'- Failed: {failed}. Pending links: {len(queue)}.\n'
        f'- Validated XML bytes: {expanded:,}. Transferred payload bytes: {wire:,}.\n'
        f'- App files only: {app_bytes:,} XML bytes ({app_bytes / 1e6:.2f} MB), {app_wire:,} transfer bytes.\n'
        f'- App and game URL entries: {urls:,}. Valid package entries: {apps:,}.\n'
        f'- Unique package IDs: {len(unique):,}. Duplicate entries: {apps - len(unique):,}. '
        f'Invalid package IDs: {urls - apps:,}.\n'
    )
    if not success:
        report += 'Incomplete coverage. These counts are not catalog totals.\n'
    print(report)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
            out.write(report)
    return success


if __name__ == '__main__':
    try:
        with TemporaryDirectory(prefix='app-sitemaps-') as tmp:
            sys.exit(0 if audit(configured_roots(), output=Path(tmp)) else 1)
    except (OSError, ValueError, EOFError) as error:
        sys.exit(f'Cannot verify sitemap coverage: {error}')
