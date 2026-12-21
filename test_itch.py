import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from catalog_pipeline import itch, itch_report, itch_feed

URL = 'https://studio.itch.io/example'
GAME = b"""
<meta name="itch:path" content="games/123">
<script type="application/ld+json">{"@type":"BreadcrumbList","itemListElement":[
{"position":1,"item":{"@id":"https://itch.io/games"}}]}</script>
<script type="application/ld+json">{"@type":"Product","name":"One","offers":{"price":"1.50"}}</script>
<div class="formatted_description"><p>First</p><p>Second</p></div>
<div class="game_info_panel_widget"><table>
<tr><td>Tags</td><td><a>Jump</a></td></tr>
<tr><td>Author</td><td><a>Team</a></td></tr></table></div>
<div class="screenshot_list"><a href="https://img.itch.zone/sample.png">View</a></div>
"""


class ItchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)

    def test_classification(self):
        state, game = itch.parse(URL, GAME)
        self.assertEqual(state, 'game')
        self.assertEqual(game['id'], 123)
        self.assertEqual(game['description'], 'First\nSecond')
        self.assertEqual(game['developer'], 'Team')
        self.assertEqual(game['tags'], ['Jump'])
        self.assertEqual(game['screenshots'], ['https://img.itch.zone/sample.png'])
        self.assertIsNone(game['rating'])
        self.assertEqual(itch.parse(URL, GAME.replace(b'io/games', b'io/tools'))[0], 'non_game')
        self.assertEqual(itch.parse(URL, b'<title>restricted</title>')[0], 'unclassified')

    def test_matrix(self):
        maps = ['https://itch.io/sitemaps/games.xml', 'https://itch.io/sitemaps/games_20.xml']
        urls = [URL + str(i) for i in range(600)]
        with patch.object(itch, 'sitemap', side_effect=[
            (maps + ['https://itch.io/sitemaps/blog.xml'], 1, 1),
            (urls[:302], 10, 5), (urls[300:] + ['https://example.org/path'], 15, 10)
        ]):
            info = itch.discover(600, 60, -1)
        self.assertEqual((info['duplicates'], info['invalid_urls']), (2, 1))
        planned = []
        for i in range(60):
            with gzip.open(f'plan/{i}.gz', 'rt') as rows:
                planned.extend(rows.read().splitlines())
        self.assertCountEqual(planned, urls)

    @patch.dict(os.environ, {'ARTIFACT_KEY': 'x' * 48, 'GITHUB_RUN_ID': '999'})
    def test_measured(self):
        with patch.object(itch, 'sitemap', side_effect=[
            (['https://itch.io/sitemaps/games.xml'], 1, 1), ([URL, URL + '2'], 1, 1)
        ]):
            itch.discover(2, 2, -1)
        with patch.object(itch.Collector, 'fetch', return_value=itch.parse(URL, GAME)):
            for slot in range(2):
                itch.work(slot, 1)
                itch_report.envelope(slot)
                Path(f'{slot}.jsonl.gz').unlink()
        report = itch_report.measure()
        self.assertEqual((report['games'], report['duplicates']), (1, 1))
        self.assertGreater(report['bytes']['fts5'], 0)
        self.assertEqual(report['bytes']['sqlite_total'], Path('itch.sqlite').stat().st_size)
        with gzip.open('games.jsonl.gz') as f:
            self.assertEqual(json.loads(f.read())['title'], 'One')

    def test_bad_shard(self):
        with patch.object(itch, 'sitemap', side_effect=[
            (['https://itch.io/sitemaps/games.xml'], 1, 1), ([URL], 1, 1)
        ]):
            itch.discover(1, 1, -1)
        with gzip.open('0.jsonl.gz', 'wb') as f:
            f.write(itch.encode({'source': URL+'wrong'}))
        with self.assertRaisesRegex(ValueError, 'does not match'):
            itch_report.measure(encrypted=False)

    def test_retry_only_unresolved(self):
        with patch.object(itch, 'sitemap', side_effect=[
            (['https://itch.io/sitemaps/games.xml'], 1, 1), ([URL, URL+'2', URL+'3'], 1, 1)
        ]):
            itch.discover(3, 1, -1)
        with gzip.open('plan/0.gz', 'rt') as f:
            urls = f.read().splitlines()
        with gzip.open('prior.gz', 'wb') as rows:
            for url, kind in zip(urls, ['game', 'deferred', 'non_game']):
                rows.write(itch.encode(dict(source=url, state=kind, record={'title':'preserved'})))
        with patch.object(itch.Collector, 'fetch', return_value=('non_game', None)) as fetch:
            itch.work(0, 10, previous='prior.gz')
            fetch.assert_called_once_with(urls[1])
        with gzip.open('0.jsonl.gz') as rows:
            result = [json.loads(line) for line in rows]
        self.assertEqual(result[0]['record']['title'], 'preserved')
        self.assertEqual([r['source'] for r in result], urls)
        self.assertEqual(result[1]['state'], 'non_game')

    @patch('catalog_pipeline.itch_feed.time.sleep')
    def test_rss(self, sleep):
        def rss(*links):
            items = ''.join(f'<item><link>{url}</link><plainTitle>Sky</plainTitle>'
                            '<description>Look up&lt;img/&gt;</description>'
                            '<pubDate>Mon, 21 Dec 2026 14:56:12 GMT</pubDate>'
                            '<platforms><html>yes</html></platforms></item>' for url in links)
            return f'<rss><channel>{items}</channel></rss>'.encode()
        response = itch.requests.Response()
        response.status_code = 429
        calls = [rss(URL, URL+'2'), itch.requests.HTTPError(response=response), rss(URL+'2', URL+'3')]
        with patch.object(itch_feed, 'get', side_effect=calls):
            info = itch_feed.collect(2)
        self.assertEqual((info['rate_limits'], info['requests'], info['overlap']), (1, 3, 1))
        self.assertEqual(itch_report.measure(encrypted=False)['games'], 3)
        with gzip.open('games.jsonl.gz') as rows:
            record = json.loads(next(rows))
            self.assertNotIn('id', record)
            self.assertEqual(record['summary'], 'Look up')
            self.assertEqual(record['platforms'], ['html'])
            self.assertEqual(record['published'], '2026-12-21T14:56:12+00:00')

    def test_throttle(self):
        collector = itch.Collector(1)
        response = itch.requests.Response()
        response.status_code = 429
        response.headers['Retry-After'] = '240'
        with patch.object(itch, 'get', side_effect=itch.requests.HTTPError(response=response)) as request, \
                patch.object(collector.stopped, 'wait', side_effect=lambda _: collector.stopped.is_set()) as wait:
            self.assertEqual(collector.fetch(URL)[0], 'http_429')
            self.assertGreater(wait.call_args.args[0], 239)
            self.assertEqual(collector.fetch(URL)[0], 'deferred')
            self.assertEqual(collector.fetch('https://outside.example/project')[0], 'external_redirect')
            self.assertEqual(request.call_count, 4)

    def test_recovers(self):
        collector = itch.Collector(1)
        response = itch.requests.Response()
        response.status_code = 429
        with patch.object(itch, 'get', side_effect=[itch.requests.HTTPError(response=response), GAME]), \
                patch.object(collector.stopped, 'wait', return_value=False) as wait:
            self.assertEqual(collector.fetch(URL)[0], 'game')
            self.assertGreater(wait.call_args.args[0], 59)
            self.assertFalse(collector.stopped.is_set())
