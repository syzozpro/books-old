import gzip
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from .appsxray_sitemaps import ORIGIN, audit


def index(*paths):
    items = ''.join(f'<sitemap><loc>{ORIGIN}/{p}</loc></sitemap>' for p in paths)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</sitemapindex>'.encode()


class SitemapTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.responses = {
            'robots.txt': f'User-agent: *\nAllow: /\nSitemap: {ORIGIN}/first\n'.encode(),
            'first': index('nested', 'second'),
            'nested': index('second', 'first'),
            'second': gzip.compress(f'<urlset><url><loc>{ORIGIN}/app/test</loc></url></urlset>'.encode()),
        }

    def fetch(self, url):
        self.assertTrue(url.startswith(ORIGIN + '/'))
        path = url[len(ORIGIN) + 1:]
        self.calls.append(path)
        response = self.responses[path]
        if isinstance(response, Exception):
            raise response
        return response

    @patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': ''})
    def run_check(self):
        return audit(self.fetch, lambda _: None)

    def test_new_links_gzip_and_cycles(self):
        self.assertTrue(self.run_check())
        self.assertEqual(self.calls, ['robots.txt', 'first', 'nested', 'second'])
        self.responses['robots.txt'] += f'Sitemap: {ORIGIN}/new-root\n'.encode()
        self.responses['new-root'] = index('new-file')
        self.responses['new-file'] = self.responses['second']
        self.assertTrue(self.run_check())
        self.assertIn('new-file', self.calls)

    def test_denied(self):
        self.responses['robots.txt'] = self.responses['robots.txt'].replace(b'Allow:', b'Disallow:')
        self.assertFalse(self.run_check())
        self.assertEqual(self.calls, ['robots.txt'])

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
