import gzip
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from catalog_pipeline import ios_metadata as apple

IMAGE = 'https://is1-ssl.mzstatic.com/image/thumb/icon.jpg'
VIDEO = 'https://apptrailers.itunes.apple.com/itunes-assets/preview.m3u8'
GAME = dict(trackId=17, wrapperType='software', kind='software', primaryGenreId=6014,
            trackName='Racer', bundleId='test.racer', artistId=37, artistName='Test Studio',
            sellerName='Example Ltd', artistViewUrl='https://apps.apple.com/us/developer/id37',
            sellerUrl='https://example.org', description='A race.\nOn ice.', version='2.0',
            releaseDate='2020-01-01T00:00:00Z', currentVersionReleaseDate='2020-01-02T01:00:00+01:00',
            price=0, formattedPrice='Free', currency='USD', averageUserRating=4.7, userRatingCount=123,
            genres=['Games', 'Entertainment', 'Racing'], genreIds=['6014', '6016', '7013'],
            languageCodesISO2A=['EN', 'FR'], minimumOsVersion='12.0', fileSizeBytes='456',
            artworkUrl512=IMAGE, screenshotUrls=[IMAGE, 'javascript:x'], ipadScreenshotUrls=[IMAGE, IMAGE+'2'])


def parsed(*items):
    return apple.parse_lookup(['17', '18', '19', '20'], dict(resultCount=len(items), results=list(items)),
                              country='US', observed_at=1700000000)


def listing(contains='Advertising', storefront='us', app_id='17', bundle='test.racer'):
    def text(value):
        return {'linkableText': {'styledText': {'rawText': value}}}

    def link(label, url):
        return dict(text=label, clickAction=dict(url=url))

    info = [dict(title='Category', summary='Sports'),
            dict(title='Age Rating', items=[text('**Contains**\n' + contains)] if contains else []),
            dict(title='Provider', items=[text('**Email**\ntest@example.org'), text('**Phone Number**\n123'),
                                         text('**Address**\nStreet\nCity')])]
    shelves = dict(information=dict(items=info),
                   privacyTypes=dict(items=[dict(identifier='THIRD_PARTY_ADVERTISING')]),
                   description=dict(items=[dict(developerLinks=[link('Support', 'https://example.org/help')])]),
                   notPurchasedLinks=dict(items=[link('Privacy Policy', 'https://example.org/privacy')]),
                   product_media_phone_=dict(items=[dict(video=dict(videoUrl=VIDEO))]),
                   similarItems=dict(items=[dict(video=dict(videoUrl=VIDEO+'2'))]))
    page = dict(lockup=dict(adamId=app_id, bundleId=bundle, title='Racer', subtitle='Race on ice'),
                titleOfferDisplayProperties=dict(adamId=app_id, hasInAppPurchases=False),
                shelfMapping=shelves)
    intent = {'$kind': 'ProductPageIntent', 'id': app_id, 'storefront': storefront}
    state = json.dumps(dict(data=[dict(intent=intent, data=page)]))
    schema = json.dumps({'@type': 'SoftwareApplication', 'name': 'Racer', 'keywords': ['Snow', 'Arcade']})
    return (f'<script id=software-application type="application/ld+json">{schema}</script>\n'
            f'<script type="application/json" id="serialized-server-data">{state}</script>').encode()


class MetadataTest(unittest.TestCase):
    def test_coverage_and_fallback(self):
        self.assertEqual(apple.select_storefront(['jp', 'CA', 'US']), 'us')
        self.assertEqual(apple.select_storefront(['FR', 'CA']), 'ca')
        self.assertEqual(apple.select_storefront(['jp', 'US'], 'jp'), 'jp')
        self.assertEqual(apple.select_storefront(['jp', 'fr']), 'fr')
        self.assertEqual(apple.select_storefront([]), 'us')

    def test_fallback_storefront_or_mismatched_product_is_unknown(self):
        for uri in ('ie/app/racer/id17', 'us/app/id18'):
            result = parsed(dict(GAME, trackViewUrl='https://apps.apple.com/' + uri))
            self.assertEqual(result['17'], {'state': 'unknown'})
        result = parsed(dict(GAME, trackViewUrl='https://apps.apple.com/us/app/racer/id17?uo=4'))
        self.assertEqual(result['17']['state'], 'game')

    def test_software_primary_genre_and_missing_results(self):
        rows = parsed(dict(GAME, trackId=18, primaryGenreId=6005),
                      dict(GAME, trackId=19, kind='mac-software'),
                      dict(collectionId=20, wrapperType='collection'), dict(GAME, trackId=33), GAME)
        self.assertEqual([r['state'] for r in rows.values()], ['game', 'non_game', 'unknown', 'unknown'])
        self.assertEqual(parsed(GAME, GAME)['17'], {'state': 'unknown'})
        self.assertEqual(parsed(dict(GAME, primaryGenreId=None))['17'], {'state': 'unknown'})
        self.assertEqual(parsed(dict(GAME, trackName='  '))['17'], {'state': 'unknown'})
        with self.assertRaises(ValueError):
            apple.parse_lookup([17], {'results': [], 'resultCount': 1})

    def test_mapping_and_missing_data(self):
        row = parsed(GAME)['17']['record']
        expected = dict(id='17', platform='ios', observed_at=1700000000, country='us', title='Racer',
                        url='https://apps.apple.com/us/app/id17', developer_id='37', developer='Test Studio',
                        released=1577836800, updated=1577923200, price=0.0, ratings=123, rating=4.7,
                        version='2.0', currency='USD', languages=['EN', 'FR'], category='Racing',
                        min_os='12.0', file_size=456, description='A race.\nOn ice.', icon=IMAGE,
                        screenshots=[IMAGE, IMAGE+'2'], genre_ids=['6014', '6016', '7013'])
        self.assertEqual({k: row[k] for k in expected}, expected)
        damaged = dict(GAME, price=-1, averageUserRating=float('nan'), userRatingCount=False,
                       releaseDate='yesterday', artworkUrl512='https://mzstatic.com.example.com/icon',
                       sellerUrl='javascript:bad', genreIds=None)
        row = parsed(damaged)['17']['record']
        self.assertEqual(row['genre_ids'], ['6014'])
        self.assertFalse(row.keys() & {'rating', 'ratings', 'price', 'released', 'icon', 'website',
                                      'installs', 'ads', 'iap', 'previews'})

    def test_listing_and_explicit_flags(self):
        record = parsed(GAME)['17']['record']
        row = apple.parse_listing(record, listing())
        self.assertEqual((row['ads'], row['iap']), (1, 0))
        self.assertEqual(row['previews'], [VIDEO])
        self.assertEqual(row['category'], 'Sports')
        self.assertEqual(row['subtitle'], 'Race on ice')
        self.assertEqual(row['keywords'], ['Snow', 'Arcade'])
        self.assertEqual(row['developer_email'], 'test@example.org')
        self.assertEqual(row['address'], 'Street\nCity')
        self.assertEqual(row['phone'], '123')
        self.assertEqual(row['support_url'], 'https://example.org/help')
        self.assertEqual(row['privacy_url'], 'https://example.org/privacy')
        self.assertEqual(apple.parse_listing(record, listing('Messaging and Chat'))['ads'], 0)
        self.assertNotIn('ads', apple.parse_listing(record, listing(None)))
        self.assertNotIn('ads', record)

    def test_listing_identity(self):
        for page in (listing(storefront='ie'), listing(bundle='wrong'), listing(app_id='18'), b''):
            with self.assertRaises(ValueError):
                apple.parse_listing(parsed(GAME)['17']['record'], page)

    @patch.object(apple, 'urlopen')
    def test_batch_limits_before_network_and_one_gzip_request(self, opened):
        for ids in ([], '123', ['0'], ['09'], ['3&country=ie'], ['1', 1], range(1, 202)):
            with self.assertRaises(ValueError):
                apple.lookup(ids)
        with self.assertRaises(ValueError):
            apple.lookup(['1'], 'bad')
        opened.assert_not_called()
        reply = io.BytesIO(gzip.compress(json.dumps(dict(resultCount=1, results=[GAME])).encode()))
        reply.status, reply.url, reply.headers = 200, 'https://itunes.apple.com/lookup', {'Content-Encoding': 'gzip'}
        opened.return_value = reply
        rows = apple.lookup(range(1, 201), 'GB')
        opened.assert_called_once()
        query = parse_qs(urlsplit(opened.call_args.args[0].full_url).query)
        self.assertEqual(query['country'], ['gb'])
        self.assertEqual(query['limit'], ['200'])
        self.assertEqual(query['id'][0].split(','), list(rows))
        self.assertEqual(rows['17']['record']['country'], 'gb')
        self.assertEqual(rows['18']['state'], 'unknown')

    def test_stop_without_retry(self):
        for status in (401, 403, 429, 503):
            for fn, arg in ((apple.lookup, [17]), (apple.enrich, parsed(GAME)['17']['record'])):
                error = HTTPError('https://itunes.apple.com/', status, 'Stop', {'Retry-After': '45'}, None)
                with patch.object(apple, 'urlopen', side_effect=error) as opened:
                    with self.assertRaises(apple.Throttled) as caught:
                        fn(arg)
                    self.assertEqual((caught.exception.status, caught.exception.retry_after), (status, 45))
                    opened.assert_called_once()
        with patch.object(apple.time, 'time', return_value=1577836790):
            self.assertEqual(apple._retry_seconds('Wed, 01 Jan 2020 00:00:00 GMT'), 10)
            self.assertIsNone(apple._retry_seconds('invalid'))

    def test_missing_does_not_remove(self):
        record = parsed(GAME)['17']['record']
        for code in (404, 410):
            errors = [HTTPError('', code, 'Missing', {}, None) for _ in range(2)]
            with patch.object(apple, 'urlopen', side_effect=errors):
                self.assertEqual(apple.lookup([17]), {'17': {'state': 'unknown'}})
                self.assertIs(apple.enrich(record), record)


if __name__ == '__main__':
    unittest.main()
