import gzip
import io
import os
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError
import xml.etree.ElementTree as ET

from catalog_pipeline import supplemental_sitemaps as sources


ROOT = 'https://appsxray.com/sitemap-apps-0.xml'
NESTED = 'https://appsxray.com/sitemaps/apps-index-9.xml'
FIRST = 'https://appsxray.com/sitemaps/apps-41.xml'
SECOND = 'https://appsxray.com/sitemaps/apps-new.xml.gz'


def index(*urls):
    entries = ''.join(f'<sitemap><loc>{url}</loc></sitemap>' for url in urls)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</sitemapindex>'.encode()


def apps(*paths):
    entries = ''.join(f'<url><loc>https://appsxray.com/app/{path}</loc></url>' for path in paths)
    return f'<urlset>{entries}</urlset>'.encode()


class Response(io.BytesIO):
    def __init__(self, data, url=ROOT, status=200):
        super().__init__(data)
        self.url = url
        self.status = status
        self.headers = {'Content-Length': str(len(data))}

    def geturl(self):
        return self.url


class SupplementalTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, APPSXRAY_SITEMAP_ROOTS=ROOT))
        self.sleep = self.enterContext(patch.object(sources.time, 'sleep'))
        self.builder = self.enterContext(patch.object(sources, 'build_opener'))
        self.fetch = self.builder.return_value.open
        self.fetch.side_effect = self.download
        self.pages = {ROOT: apps('org.test')}
        self.urls = []

    def download(self, request, timeout):
        self.assertEqual(timeout, 40)
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(dict(request.header_items()), {
            'User-agent': 'SyzozSitemapCheck/1.0 (+https://github.com/syzozpro/books-old)',
            'Accept-encoding': 'gzip',
        })
        url = request.full_url
        self.urls.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return Response(page, url) if isinstance(page, bytes) else page

    def test_defaults_and_configured_roots(self):
        os.environ['APPSXRAY_SITEMAP_ROOTS'] = ' '
        defaults = [f'https://appsxray.com/sitemap-apps-{i}.xml' for i in range(3)]
        self.pages = dict.fromkeys(defaults, apps('org.first'))
        self.assertEqual(len(list(sources.iter_supplemental())), 3)
        self.assertEqual(self.urls, defaults)
        os.environ['APPSXRAY_SITEMAP_ROOTS'] = f'{FIRST}\n{FIRST} {ROOT}'
        self.pages[FIRST] = apps('org.second')
        self.assertEqual(len(list(sources.iter_supplemental())), 2)
        self.assertEqual(self.urls, defaults + [FIRST, ROOT])

    def test_lazy_traversal_gzip_cycles_and_package_validation(self):
        first = Response(gzip.compress(apps('com%2Etest', 'com.test/', 'com.Test?x=1',
                                            'bad', 'abc/def', 'x.' + 'a' * 249)), FIRST)
        self.pages = {
            ROOT: index(NESTED, FIRST),
            NESTED: gzip.compress(index(FIRST, ROOT, SECOND)),
            FIRST: first,
            SECOND: gzip.compress(apps('org.new')),
        }
        pages = sources.iter_supplemental()
        self.assertEqual(next(pages), ('appsxray', '/sitemaps/apps-41.xml',
                                       ['com.test', 'com.test', 'com.Test']))
        self.assertTrue(first.closed)
        self.assertEqual(self.urls, [ROOT, NESTED, FIRST])
        self.assertEqual(list(pages), [('appsxray', '/sitemaps/apps-new.xml.gz', ['org.new'])])
        self.assertEqual(self.urls, [ROOT, NESTED, FIRST, SECOND])
        self.assertEqual(self.sleep.call_args_list, [call(1)] * 3)

    def test_no_other_urls_or_redirects(self):
        for path in ('http://appsxray.com/sitemap-apps-1.xml', ROOT + '?x=1', ROOT + '#tag',
                     ROOT.replace('appsxray.com', 'appsxray.com.evil.test'),
                     ROOT.replace('appsxray.com', 'user:password@appsxray.com'),
                     ROOT.replace('apps-0', 'developers-0'), ROOT.replace('0.xml', '../file.xml'),
                     ROOT.replace('0.xml', '%2e%2e.xml'), 'https://appsxray.com/app/com.test'):
            with self.subTest(path=path):
                self.urls.clear()
                self.pages[ROOT] = index(FIRST, path)
                with self.assertRaises(ValueError):
                    list(sources.iter_supplemental())
                self.assertEqual(self.urls, [ROOT])
                with patch.dict(os.environ, APPSXRAY_SITEMAP_ROOTS=path):
                    with self.assertRaises(ValueError):
                        list(sources.iter_supplemental())
                self.assertEqual(self.urls, [ROOT])
        redirect = self.builder.call_args.args[0]()
        self.assertIsNone(redirect.redirect_request(None, None, 302, '', {}, FIRST))

    def test_http_errors_abort_without_retry_or_fallback(self):
        for code in (301, 401, 403, 404, 429, 503):
            with self.subTest(code=code):
                self.urls.clear()
                self.pages = {ROOT: index(FIRST, SECOND), FIRST: HTTPError(FIRST, code, '', {}, None)}
                with self.assertRaises(HTTPError):
                    list(sources.iter_supplemental())
                self.assertEqual(self.urls, [ROOT, FIRST])

    def test_incomplete_or_unexpected_response_yields_no_page(self):
        valid = apps('org.test')
        incomplete = Response(valid)
        incomplete.headers['Content-Length'] = str(len(valid) + 1)
        for body in (b'<html/>', b'<urlset/>', valid[:-3], gzip.compress(valid)[:-4],
                     valid.replace(b'/app/', b'/developer/'), b'<urlset><url/></urlset>',
                     index(ROOT), apps('invalid'), incomplete, Response(valid, FIRST),
                     Response(valid, status=206)):
            with self.subTest(body=body):
                self.pages[ROOT] = body
                with self.assertRaises((ValueError, ET.ParseError, EOFError)):
                    next(sources.iter_supplemental())

    def test_transfer_and_expansion_limits(self):
        data = apps(*(['org.test'] * 200))
        with patch.object(sources, 'MAX_BYTES', len(data) - 1):
            for body in (data, gzip.compress(data)):
                self.pages[ROOT] = body
                with self.assertRaisesRegex(ValueError, 'size limit'):
                    next(sources.iter_supplemental())

    def test_multichunk_xml_and_gzip(self):
        packages = [f'com.test{i}' for i in range(2_000)]
        xml = apps(*packages)
        for body in (xml, gzip.compress(xml)):
            self.pages[ROOT] = Response(body)
            self.assertEqual(list(sources.iter_supplemental()), [
                ('appsxray', '/sitemap-apps-0.xml', packages),
            ])
            self.assertTrue(self.pages[ROOT].closed)

    def test_multiple_sources(self):
        with patch.dict(sources.SOURCES, {'other': lambda: iter([('new-page', ['com.other'])])}):
            self.assertEqual(list(sources.iter_supplemental()), [
                ('appsxray', '/sitemap-apps-0.xml', ['org.test']),
                ('other', 'new-page', ['com.other']),
            ])


if __name__ == '__main__':
    unittest.main()
