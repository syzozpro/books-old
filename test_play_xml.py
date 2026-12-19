import gzip
import io
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from catalog_pipeline.play_xml import decode_page, encode_page
from play_discovery import packages


class PreparedPlayXmlTests(unittest.TestCase):
    def test_deterministic_round_trip_with_existing_discovery_parser(self):
        expected = ['com.A_1.game', 'com.example.app', 'z.' + 'x' * 248]
        data = encode_page(reversed(expected))
        self.assertEqual(data, encode_page(expected + expected))
        self.assertEqual(data[4:8], bytes(4))  # gzip timestamp
        self.assertEqual(packages(io.BytesIO(data)), expected)
        self.assertEqual(decode_page(data), expected)
        root = ET.fromstring(gzip.decompress(data))
        ns = '{http://www.sitemaps.org/schemas/sitemap/0.9}'
        self.assertEqual(root.tag, ns + 'urlset')
        self.assertEqual([loc.text for loc in root.findall(f'{ns}url/{ns}loc')],
                         ['https://play.google.com/store/apps/details?id=' + p for p in expected])

    def test_empty_page_is_a_valid_sitemap(self):
        data = encode_page([])
        self.assertEqual(packages(io.BytesIO(data)), [])
        self.assertEqual(decode_page(data), [])
        self.assertEqual(len(ET.fromstring(gzip.decompress(data))), 0)

    def test_invalid_ids_are_rejected_before_encoding(self):
        for bad in ('', None, 1, 'nodot', 'a..b', 'a.b&c', 'a.<b>', 'a.b\n', 'a.' + 'x' * 249):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                encode_page(['com.example.app', bad])

    def test_corrupt_truncated_and_trailing_data(self):
        data = encode_page(['com.example.app'])
        damaged_crc = data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
        for bad in (b'', b'not gzip', data[:10], data[:-1], damaged_crc, data + b'junk', data + data):
            with self.subTest(size=len(bad)), self.assertRaises(ValueError):
                decode_page(bad)

    def test_bad_xml_or_skipped_row_cannot_pass_as_a_smaller_page(self):
        xml = gzip.decompress(encode_page(['com.a', 'com.b']))
        for bad in (b'<html/>', xml[:-5], xml.replace(b'</loc>', b'</bad>'),
                    xml.replace(b'com.b', b'invalid'), xml.replace(b'com.b', b'com.a'),
                    xml.replace(b'play.google.com', b'example.org')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode_page(gzip.compress(bad))

    def test_page_limits_apply_before_discovery_parsing(self):
        ids = ['com.a', 'com.b']
        data = encode_page(ids)
        with patch('catalog_pipeline.play_xml.packages') as parse:
            with patch('catalog_pipeline.play_xml.MAX_PACKAGES', 1):
                with self.assertRaises(ValueError):
                    encode_page(ids)
                with self.assertRaises(ValueError):
                    decode_page(data)
            for limit in (len(data) - 1, len(gzip.decompress(data)) - 1):
                with patch('catalog_pipeline.play_xml.MAX_BYTES', limit), self.assertRaises(ValueError):
                    decode_page(data)
            parse.assert_not_called()


if __name__ == '__main__':
    unittest.main()
