import gzip
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from .appsxray_sitemaps import ORIGIN, audit, configured_roots


def sitemap(name):
    return f'{ORIGIN}/sitemaps/apps-{name}.xml'


def index(*paths):
    items = ''.join(f'<sitemap><loc>{sitemap(p)}</loc></sitemap>' for p in paths)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</sitemapindex>'.encode()


class SitemapTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.responses = {
            'first': index('nested', 'second'),
            'nested': index('second', 'first'),
            'second': gzip.compress(f'<urlset><url><loc>{ORIGIN}/app/com.test</loc></url></urlset>'.encode()),
        }

    def fetch(self, url):
        self.assertTrue(url.startswith(ORIGIN + '/'))
        self.assertTrue(url.startswith(ORIGIN + '/sitemaps/apps-'))
        path = url.removeprefix(ORIGIN + '/sitemaps/apps-').removesuffix('.xml')
        self.calls.append(path)
        response = self.responses[path]
        if isinstance(response, Exception):
            raise response
        return response

    @patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': ''})
    def run_check(self, roots=None):
        return audit(roots or [sitemap('first')], self.fetch, lambda _: None)

    def test_new_links_gzip_and_cycles(self):
        self.assertTrue(self.run_check())
        self.assertEqual(self.calls, ['first', 'nested', 'second'])
        self.responses['new-root'] = index('new-file')
        self.responses['new-file'] = self.responses['second']
        with patch.dict('os.environ', {'APPSXRAY_SITEMAP_ROOTS': sitemap('first') + '\n' + sitemap('new-root')}):
            self.assertTrue(self.run_check(configured_roots()))
        self.assertIn('new-file', self.calls)

    def test_denied(self):
        self.responses['first'] = HTTPError('first', 403, 'Forbidden', {}, None)
        self.assertFalse(self.run_check([sitemap('first'), sitemap('second')]))
        self.assertEqual(self.calls, ['first'])

    @patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': ''})
    def test_only_complete_app_xml_written(self):
        with TemporaryDirectory() as tmp:
            self.assertTrue(audit([sitemap('first')], self.fetch, lambda _: None, Path(tmp)))
            self.assertEqual([p.read_bytes() for p in Path(tmp).iterdir()],
                             [gzip.decompress(self.responses['second'])])

    def test_developer_and_static_files_excluded(self):
        self.assertFalse(self.run_check([ORIGIN + '/sitemap-developers.xml', ORIGIN + '/sitemap.xml']))
        self.assertFalse(self.calls)

    def test_package_totals_across_files(self):
        paths = ['com%2Etest', 'com.test/', 'com.Test', 'com.test?x=1', 'bad', 'app/path', 'x.' + 'y'*249]
        entries = ''.join(f'<url><loc>{ORIGIN}/app/{p}</loc></url>' for p in paths)
        self.responses['nested'] = f'<urlset>{entries}</urlset>'.encode()
        with TemporaryDirectory() as tmp:
            summary = Path(tmp) / 'report'
            with patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary)}):
                self.assertTrue(audit([sitemap('first')], self.fetch, lambda _: None))
            result = summary.read_text()
            self.assertIn('App and game URL entries: 8. Valid package entries: 5.', result)
            self.assertIn('Unique package IDs: 2. Duplicate entries: 3. Invalid package IDs: 3.', result)
            self.assertNotIn('com.test', result)

    def test_partial_or_invalid(self):
        for body in (b'<html/>', b'<urlset>', self.responses['second'][:-5],
                     b'<urlset><url/></urlset>', b'<urlset/>'):
            with self.subTest(body=body):
                self.responses['second'] = body
                self.assertFalse(self.run_check())

    def test_rate_limit_stops_requests(self):
        self.responses['nested'] = HTTPError('nested', 429, 'Busy', {}, None)
        self.assertFalse(self.run_check())
        self.assertNotIn('second', self.calls)

    def test_offsite_child(self):
        self.responses['nested'] = index('other').replace(ORIGIN.encode(), b'https://elsewhere.invalid')
        self.assertFalse(self.run_check())
        self.assertNotIn('other', self.calls)
