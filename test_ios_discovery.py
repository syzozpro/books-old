import gzip
import json
from pathlib import Path
import tempfile
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from catalog_pipeline import ios_discovery as discovery


def feed(url, *ids):
    country = url.split('/')[3]
    rows = [{'id': {'label': f'https://apps.apple.com/{country}/app/title/id{app}?uo=2',
                    'attributes': {'im:id': app}},
             'category': {'attributes': {'im:id': '6014'}}} for app in ids]
    return json.dumps({'feed': {'id': {'label': url}, 'entry': rows,
                                'updated': {'label': '2026-12-23T01:08:18-07:00'}}}).encode()


def shard_url(kind, index):
    return f'https://apps.apple.com/sitemaps_apps_{kind}_{index}_1.xml.gz'


def index(kind, *numbers):
    entries = ''.join(f'<sitemap><loc>{shard_url(kind, n)}</loc></sitemap>' for n in numbers)
    return ('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + entries + '</sitemapindex>').encode()


def shard(*locations, extra=''):
    entries = ''.join(f'<url><loc>https://apps.apple.com/{cc}/app/title/id{app}?l=th</loc>'
                      f'{extra}</url>' for cc, app in locations)
    return gzip.compress(('<urlset xmlns:xhtml="http://www.w3.org/1999/xhtml">'
                          + entries + '</urlset>').encode())


class DiscoveryTest(TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.directory = Path(work.name)
        self.addCleanup(work.cleanup)
        self.sources = {
            discovery.INDEX.format('app'): index('app', 1, 1, 2),
            discovery.INDEX.format('new-app'): index('new-app', 1),
            shard_url('app', 1): shard(('fr', 12), ('gb', 12), ('jp', 13)),
            shard_url('app', 2): shard(('br', 15), ('us', 12)),
            shard_url('new-app', 1): shard(('ca', 14), ('ma', 13)),
        }
        pause = patch('time.sleep')
        pause.start()
        self.addCleanup(pause.stop)
        download = patch.object(discovery, '_download')
        self.fetch = download.start()
        self.addCleanup(download.stop)
        self.fetch.side_effect = self.sources.__getitem__

    def test_game_charts(self):
        def mock_feed(url):
            if '/gb/' in url:
                return feed(url, '784', '785')
            if 'genre=7001' in url:
                return feed(url, '788')
            if 'ipad' in url:
                return feed(url, '789')
            return feed(url, '785', '3201013001')

        self.fetch.side_effect = mock_feed
        result = discovery.collect_charts(('gb', 'us', 'US'), (6014, 7001), ipad=True)
        self.assertTrue(result['complete'])
        self.assertEqual(result['requests'], 24)
        self.assertEqual(set(result['charts']), {'topfree', 'toppaid', 'topgrossing',
                                                'ipad_topfree', 'ipad_toppaid', 'ipad_topgrossing'})
        self.assertEqual(result['charts']['topfree'],
                         dict(at=1798013298, positions={'785': 1, '3201013001': 2}))
        self.assertEqual(result['charts']['ipad_topfree']['positions'], {'789': 1})
        self.assertEqual(result['seeds'], {'784': 'GB', '785': 'US', '788': 'US',
                                           '789': 'US', '3201013001': 'US'})
        self.assertEqual(discovery.collect_charts(('GB',))['charts'], {})

    def test_invalid_chart(self):
        url = 'https://itunes.apple.com/us/rss/toppaidapplications/limit=100/genre=6014/json'
        valid = feed(url, '3')
        for data in (valid.replace(b'toppaid', b'topfree'), feed(url, '3', '3'), feed(url, '0'),
                     feed(url), valid.replace(b'id3?', b'id4?'), valid.replace(b'"6014"', b'"6001"')):
            with self.assertRaises(ValueError):
                discovery.parse_chart(data, url)
        for countries, genres in [(('US/fr',), (6014,)), (('US',), (6001,)), ((), (6014,))]:
            with self.assertRaises(ValueError):
                discovery.collect_charts(countries, genres)
        self.fetch.assert_not_called()

    def test_chart_partial_and_stop(self):
        for code in (404, 429, 503):
            def mock_feed(url):
                if 'toppaid' in url:
                    raise HTTPError(url, code, 'failed', {}, None)
                return feed(url, '525')

            self.fetch.side_effect = mock_feed
            report = discovery.collect_charts()
            self.assertFalse(report['complete'])
            self.assertEqual(report['stopped'], code != 404)
            self.assertEqual(report['requests'], 3 if code == 404 else 2)
            self.assertEqual(report['seeds'], {'525': 'US'})
            self.assertEqual(list(report['failures'].values()), [code])
            self.assertIn('topfree', report['charts'])

    def test_resume_without_redownloading_and_deduplicate(self):
        partial = discovery.collect_sitemaps(self.directory, limit=1)
        self.assertEqual(partial['processed'], 1)
        self.assertEqual(partial['requests'], 3)
        self.assertFalse(partial['complete'])
        result = discovery.collect_sitemaps(self.directory)
        self.assertTrue(result['complete'])
        self.assertEqual(result['requests'], 2)
        self.assertEqual(result['shards'], 3)
        self.assertEqual(result['seeds'], {'12': 'US', '13': 'JP', '14': 'CA', '15': 'BR'})
        self.assertEqual(discovery.collect_sitemaps(self.directory, limit=0)['requests'], 0)
        self.assertEqual(self.fetch.call_count, 5)

    def test_alternates_and_untrusted_inputs(self):
        extra = ('<xhtml:link rel="alternate" href="https://apps.apple.com/us/app/foo/id1" />'
                 '<xhtml:link rel="alternate" href="https://apps.apple.com/us/app/foo/id2" />')
        self.assertEqual(discovery.parse_shard(shard(('fr', 1), extra=extra)), {'1': 'US'})
        self.assertEqual(discovery.parse_shard(shard(('fr', 1), ('gb', 1))), {'1': 'GB'})
        with self.assertRaises(ValueError):
            discovery.parse_index(index('app', 1).replace(b'apps.apple.com', b'example.com'), 'app')
        with self.assertRaises(ValueError):
            discovery.parse_index(index('app', 1), 'new-app')
        for data in (shard(('us', 'X')), shard(('us', 1))[:-8], gzip.compress(b'<urlset>')):
            with self.assertRaises((ValueError, EOFError)):
                discovery.parse_shard(data)

    def test_corrupt_shard_is_retried_without_erasing_results(self):
        url = shard_url('app', 2)
        valid = self.sources[url]
        self.sources[url] = b'broken'
        partial = discovery.collect_sitemaps(self.directory)
        self.assertEqual(partial['processed'], 2)
        self.assertFalse(partial['complete'])
        self.assertIn(url, partial['failures'])
        self.sources[url] = valid
        report = discovery.collect_sitemaps(self.directory)
        self.assertTrue(report['complete'])
        self.assertEqual(report['requests'], 1)

    def test_parallel_readers_share_stop(self):
        self.sources[discovery.INDEX.format('app')] = index('app', *range(1, 16))
        starts = Barrier(4, timeout=5)

        def mock_download(url):
            if url.endswith('.xml'):
                return self.sources[url]
            if starts.wait() == 0:
                raise HTTPError(url, 429, 'limited', {}, None)
            raise HTTPError(url, 403, 'blocked', {}, None)

        self.fetch.side_effect = mock_download
        result = discovery.collect_sitemaps(self.directory)
        self.assertTrue(result['stopped'])
        self.assertEqual(result['requests'], 6)
        self.assertEqual(set(result['failures'].values()), {429, 403})
        self.assertFalse(result['complete'])

    def test_timeout_and_index_throttle(self):
        result = discovery.collect_sitemaps(self.directory, budget=0)
        self.assertFalse(result['complete'])
        self.assertTrue(result['stopped'])
        self.fetch.assert_not_called()
        self.fetch.side_effect = HTTPError('index', 429, 'limited', {}, None)
        result = discovery.collect_sitemaps(self.directory)
        self.assertFalse(result['complete'])
        self.assertTrue(result['stopped'])
        self.assertEqual(result['requests'], 1)

    def test_cli_saves_partial_and_complete_snapshots(self):
        output = self.directory / 'results.json'
        args = ['ios_discovery', 'sitemaps', '--directory', str(self.directory), '--output', str(output)]
        with patch('sys.argv', args + ['--limit', '1']), patch('builtins.print'):
            self.assertEqual(discovery.main(), 2)
        self.assertFalse(json.loads(output.read_text())['complete'])
        with patch('sys.argv', args), patch('builtins.print'):
            self.assertEqual(discovery.main(), 0)
        self.assertEqual(len(json.loads(output.read_text())['seeds']), 4)
