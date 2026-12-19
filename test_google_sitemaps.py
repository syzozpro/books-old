import gzip
import io
from threading import Event
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from catalog_pipeline.google_sitemaps import iter_google
from play_discovery import sitemap_url


SNAPSHOT = '2026-12-02_1796241521'


class GoogleSitemapsTests(unittest.TestCase):
    def test_parallel_reads_yield_every_page_in_order(self):
        second_read = Event()
        expected = [(i, [f'com.example.game{i}']) for i in range(13)]
        expected[3] = (3, [])
        contents = {sitemap_url(SNAPSHOT, i, len(expected)): ids for i, ids in expected}

        def fetch(url, deadline, opener):
            if url == sitemap_url(SNAPSHOT, 0, len(expected)):
                self.assertTrue(second_read.wait(5), 'Reads did not overlap')
            if url == sitemap_url(SNAPSHOT, 1, len(expected)):
                second_read.set()
            return contents[url], {}

        with patch('catalog_pipeline.google_sitemaps.sitemap', side_effect=fetch) as read:
            self.assertEqual(list(iter_google(SNAPSHOT, len(expected), 2)), expected)
            self.assertEqual(read.call_count, len(expected))

    def test_slow_consumer_bounds_outstanding_work_even_for_large_manifests(self):
        with patch('catalog_pipeline.google_sitemaps.ThreadPoolExecutor') as executor:
            submit = executor.return_value.__enter__.return_value.submit
            submit.return_value.result.return_value = ['com.example.one']
            stream = iter_google(SNAPSHOT, 150000)
            self.assertEqual(next(stream), (0, ['com.example.one']))
            executor.assert_called_once_with(max_workers=50)
            self.assertLessEqual(submit.call_count, 4 * 50)
            stream.close()
            submit.return_value.cancel.assert_called()

    def test_missing_contents_stop_the_stream(self):
        def fetch(url, deadline, opener):
            return (None if '-00001-' in url else ['com.example.one']), {}

        with patch('catalog_pipeline.google_sitemaps.sitemap', side_effect=fetch):
            stream = iter_google(SNAPSHOT, 3)
            self.assertEqual(next(stream), (0, ['com.example.one']))
            with self.assertRaisesRegex(ValueError, 'page 1'):
                next(stream)

    def test_real_provider_parser_and_retry_with_fake_responses(self):
        url = sitemap_url(SNAPSHOT, 0, 1)
        busy = HTTPError(url, 503, 'Busy', {}, None)
        response = io.BytesIO(gzip.compress(
            b'<urlset><url><loc>https://play.google.com/store/apps/details?id=com.example.one</loc>'
            b'</url></urlset>'))
        response.headers = {}
        with patch('catalog_pipeline.google_sitemaps._PlayConnections.open', side_effect=[busy, response]) as request, \
                patch('play_discovery.time.sleep') as sleep:
            self.assertEqual(list(iter_google(SNAPSHOT, 1)), [(0, ['com.example.one'])])
            self.assertEqual([call.args[0].full_url for call in request.call_args_list], [url, url])
            sleep.assert_called_once_with(2)

    def test_missing_file_propagates_provider_failure(self):
        missing = HTTPError(sitemap_url(SNAPSHOT, 0, 1), 404, 'Missing', {}, None)
        with patch('catalog_pipeline.google_sitemaps._PlayConnections.open', side_effect=missing) as request:
            with self.assertRaises(HTTPError):
                list(iter_google(SNAPSHOT, 1))
            request.assert_called_once()

    def test_invalid_inputs_do_not_start_downloads(self):
        with patch('catalog_pipeline.google_sitemaps.sitemap') as read:
            for args in [('bad', 1, 1), (SNAPSHOT, 0, 1), (SNAPSHOT, True, 1),
                         (SNAPSHOT, 1, 0), (SNAPSHOT, 1, 101)]:
                with self.subTest(args=args), self.assertRaises(ValueError):
                    list(iter_google(*args))
            read.assert_not_called()


if __name__ == '__main__':
    unittest.main()
