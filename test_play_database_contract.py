import copy
import json
import unittest
from urllib.parse import parse_qs
from unittest.mock import patch
from catalog_pipeline.play import FIELDS, listing_record, parse_response, request_body

PACKAGE = 'com.example.game'
NOW = 1796300000


def fixture():
    fields = [None] * 146
    fields[0] = ['Original game']
    fields[10] = ['Jan 1, 2020', [1577836800]]
    fields[13] = ['100+', 100, 123]
    fields[51] = [[None, 4.5], None, [None, 47]]
    fields[68] = ['Original developer']
    fields[78] = [[[None, None, None, [None, None, 'https://example.com/old.png']]]]
    fields[79] = [[['Puzzle', None, 'GAME_PUZZLE']]]
    fields[95] = [[None, None, None, [None, None, 'https://example.com/icon.png']]]
    fields[140] = [[['1.0']]]
    fields[145] = [[None, [NOW - 100]]]
    return [None, [None, None, fields, {'12': [[PACKAGE]]}]]


def response(data, package=PACKAGE):
    return json.dumps([['wrb.fr', 'Ws7gDc', json.dumps(data), None, None, None, package]]).encode()


class PlayDatabaseContractTests(unittest.TestCase):
    def test_provider_padded_version_regression(self):
        data = fixture()
        data[1][2][140] = [[['1.9' + ' ' * 205]]]
        self.assertEqual(listing_record(data, PACKAGE, NOW)['metadata']['version_name'], '1.9')

    def test_version_normalization_keeps_meaningful_text(self):
        data = fixture()
        data[1][2][140] = [[['  Release 1.9 beta  ']]]
        self.assertEqual(listing_record(data, PACKAGE, NOW)['metadata']['version_name'], 'Release 1.9 beta')

    def test_contact_email_terminal_label_matches_php_contract(self):
        from catalog_pipeline.play import contact_record
        for email in ('a@example.123', 'a@example.1ab'):
            with self.assertRaises(ValueError):
                contact_record([None, [email]])
        self.assertEqual(contact_record([None, ['a@example.a12']])['support_email'], 'a@example.a12')

    def test_contacts_projection_and_explicit_clear(self):
        data = fixture()
        data[1][2][69] = [[None, None, None, None, None, [None, None, 'https://example.com']], ['support@example.com'], None, None,
                          [None, ['legal@example.com'], ['United Kingdom'], '+44 123']]
        record = listing_record(data, PACKAGE, NOW)
        self.assertIn(70, FIELDS)
        self.assertEqual(record['play']['contacts'], {'website': 'https://example.com', 'support_email': 'support@example.com',
                          'developer_email': 'legal@example.com', 'phone': '+44 123', 'address': 'United Kingdom'})
        # A sparse projection uses the same verified mapping.
        data[1][2] = [{str(i+1): v for i, v in enumerate(data[1][2]) if v is not None}]
        self.assertEqual(listing_record(data, PACKAGE, NOW)['play']['contacts'], record['play']['contacts'])
        for empty in ([], [None, None, None, None, []]):
            data = fixture();data[1][2][69] = empty
            self.assertEqual(listing_record(data, PACKAGE, NOW)['play']['contacts'], dict.fromkeys(record['play']['contacts']))
        self.assertNotIn('contacts', listing_record(fixture(), PACKAGE, NOW)['play'])

    def test_malformed_optional_contacts_preserve_valid_listing(self):
        for contact in ({'bad': 'shape'}, ['unexpected text'], [None, [123]],
                        [None, ['bad@example..com']], [[None, None, None, None, None, [None, None, 'javascript:alert(1)']]]):
            data = fixture();data[1][2][69] = contact
            with patch('builtins.print') as warning:
                record = listing_record(data, PACKAGE, NOW)
            self.assertEqual(record['metadata']['title'], 'Original game')
            self.assertNotIn('contacts', record['play'])
            warning.assert_called_once()
            self.assertNotIn('bad@example', warning.call_args.args[0])

    def test_identity_metadata_metrics_media_and_dates(self):
        record = listing_record(fixture(), PACKAGE, NOW)
        self.assertEqual(record['metadata']['title'], 'Original game')
        self.assertEqual(record['metadata']['developer'], 'Original developer')
        self.assertEqual(record['play']['rating_count'], 47)
        self.assertEqual(record['play']['install_count'], 123)
        self.assertEqual(record['play']['release_ts'], 1577836800)
        self.assertEqual(record['play']['screenshots'], ['https://example.com/old.png'])
        self.assertNotIn('description', record['play'])
        self.assertNotIn('description_short', record['metadata'])

    def test_missing_release_uses_explicit_update_fallback(self):
        data = fixture();data[1][2][10] = None
        record = listing_record(data, PACKAGE, NOW)
        self.assertIn('update_date', record['metadata'])
        self.assertNotIn('release_ts', record['play'])
        self.assertNotIn('release_date', record['play'])
        self.assertEqual(record['play']['release_fallback_ts'], NOW-100)

    def test_release_calendar_label_corrects_epoch_timezone_day(self):
        data = fixture();data[1][2][10] = ['Aug 15, 2011', [1313475441]]
        record = listing_record(data, PACKAGE, NOW)
        self.assertEqual(record['play']['release_ts'], 1313366400)
        self.assertEqual(record['play']['release_date'], 'Aug 15, 2011')
        # Observation/update clocks remain untouched.
        self.assertEqual(record['play']['checked_at'], NOW)
        self.assertEqual(record['metadata']['update_date'], listing_record(fixture(), PACKAGE, NOW)['metadata']['update_date'])

    def test_invalid_or_unrecognized_release_label_retains_epoch(self):
        for label in ('15 août 2011', 'Feb 30, 2011', 'Aug 15, 2011 extra', None):
            data=fixture();data[1][2][10]=[label,[1313475441]]
            self.assertEqual(listing_record(data,PACKAGE,NOW)['play']['release_ts'],1313475441)

    def test_flags_can_clear_on_verified_full_listing(self):
        data=fixture();data[1][2][48]=['Contains ads'];data[1][2][19]=['$0.99 - $49.99 per item',[False]]
        first=listing_record(data,PACKAGE,NOW)
        self.assertEqual(first['commerce']['ads_supported'],1)
        self.assertEqual(first['commerce']['iap'],1)
        data[1][2][48]=None;data[1][2][19]=None
        after=listing_record(data,PACKAGE,NOW)
        self.assertEqual(after['commerce']['ads_supported'],0)
        self.assertEqual(after['commerce']['iap'],0)
        # The sparse dictionary format omits absent nullable labels too.
        data[1][2]=[{str(i+1):v for i,v in enumerate(data[1][2]) if v is not None}]
        after=listing_record(data,PACKAGE,NOW)
        self.assertEqual(after['commerce']['ads_supported'],0)
        self.assertEqual(after['commerce']['iap'],0)

    def test_malformed_flag_labels_reject_instead_of_clear(self):
        for field in (19,48):
            for bad in (True, False, 'Contains ads', {'unexpected':1}, [False], [123]):
                data=fixture();data[1][2][field]=bad
                with self.assertRaises(ValueError):
                    listing_record(data,PACKAGE,NOW)

    def test_renames_and_replaced_media_are_returned(self):
        data = fixture(); fields = data[1][2]
        fields[0] = ['Renamed']; fields[68] = ['New developer']
        fields[78][0][0][3][2] = 'https://example.com/new.png'
        result = listing_record(data, PACKAGE, NOW)
        self.assertEqual(result['metadata']['title'], 'Renamed')
        self.assertEqual(result['metadata']['developer'], 'New developer')
        self.assertEqual(result['play']['screenshots'], ['https://example.com/new.png'])

    def test_absent_values_are_not_zero_or_empty_collections(self):
        data = fixture(); fields = data[1][2]
        for n in (11, 14, 52, 79, 96): fields[n - 1] = None
        result = listing_record(data, PACKAGE, NOW)
        for key in ('install_count', 'rating', 'rating_count', 'screenshots', 'release_ts'):
            self.assertNotIn(key, result['play'])
        self.assertNotIn('icon_url', result['metadata'])

    def test_explicit_empty_screenshots_replace(self):
        data = fixture(); data[1][2][78] = [[]]
        self.assertEqual(listing_record(data, PACKAGE, NOW)['play']['screenshots'], [])

    def test_invalid_media_rejects_collection_without_partial_replacement(self):
        data = fixture(); data[1][2][78][0].append([None])
        with self.assertRaisesRegex(ValueError, 'Incomplete screenshot'):
            listing_record(data, PACKAGE, NOW)

    def test_explicit_zero_counts(self):
        data = fixture(); data[1][2][13] = ['0+', 0, 0]; data[1][2][51] = [[None, 0], None, [None, 0]]
        result = listing_record(data, PACKAGE, NOW)
        self.assertEqual(result['play']['install_count'], 0)
        self.assertEqual(result['play']['rating_count'], 0)
        self.assertIsNone(result['play']['rating'])

    def test_nullable_install_bucket_preserves_exact_observation(self):
        # Real RPC variants from miside/sheru (0) and bazv2 (3).
        for count in (0, 3):
            for sparse in (False, True):
                with self.subTest(count=count, sparse=sparse):
                    data = fixture(); data[1][2][13] = [None, None, count]
                    if sparse:
                        data[1][2] = [{str(i+1): v for i, v in enumerate(data[1][2]) if v is not None}]
                    records, errors = parse_response(response(data), [PACKAGE], NOW, discovery=True)
                    self.assertFalse(errors)
                    self.assertEqual(records[PACKAGE]['play']['install_count'], count)
                    self.assertNotIn('install_floor', records[PACKAGE]['play'])
                    self.assertIn('install_display', records[PACKAGE]['play'])
                    self.assertIsNone(records[PACKAGE]['play']['install_display'])

    def test_missing_install_observation_preserves_old_display(self):
        for installs in (None, [], [None, None, None]):
            data = fixture(); data[1][2][13] = installs
            observed = listing_record(data, PACKAGE, NOW)['play']
            self.assertNotIn('install_count', observed)
            self.assertNotIn('install_display', observed)

    def test_install_bucket_does_not_invent_exact_count(self):
        for value in (['100+', 100, None], [None, None, None], []):
            data = fixture(); data[1][2][13] = value
            result = listing_record(data, PACKAGE, NOW)['play']
            self.assertNotIn('install_count', result)
            if value[0:1] == ['100+']:
                self.assertEqual(result['install_floor'], 100)
                self.assertEqual(result['install_display'], '100+')
            else:
                self.assertNotIn('install_floor', result)

    def test_invalid_install_observations_still_reject(self):
        for value in (True, '100+', [None, None, True], [None, -1, None],
                      [None, None, 1.5], [None, None, 9007199254740992],
                      ['100+', 100, 99], [123, None, 3]):
            with self.subTest(value=value):
                data = fixture(); data[1][2][13] = value
                with self.assertRaisesRegex(ValueError, 'Invalid installs'):
                    listing_record(data, PACKAGE, NOW)

    def test_iap_range_pair_and_verified_absence(self):
        data = fixture(); data[1][2][19] = ['$0.99 - $19.99 per item']
        commerce = listing_record(data, PACKAGE, NOW)['commerce']
        self.assertEqual((commerce['iap'], commerce['iap_range']), (1, '$0.99 - $19.99 per item'))
        data[1][2][19] = None
        commerce = listing_record(data, PACKAGE, NOW)['commerce']
        self.assertEqual((commerce['iap'], commerce['iap_range']), (0, None))

    def test_invalid_count_is_not_accepted(self):
        data = fixture(); data[1][2][51][2][1] = True
        with self.assertRaisesRegex(ValueError, 'rating count'): listing_record(data, PACKAGE, NOW)

    def test_identity_mismatch_is_failure_not_removal(self):
        data = fixture(); data[1][3]['12'][0][0] = 'com.wrong.game'
        records, errors = parse_response(response(data), [PACKAGE], NOW)
        self.assertFalse(records); self.assertIn('identity mismatch', errors[PACKAGE])

    def test_discovery_non_game_requires_explicit_category(self):
        data = fixture();data[1][2][79] = [[['Tools', None, 'TOOLS']]]
        records, errors = parse_response(response(data), [PACKAGE], NOW, discovery=True)
        self.assertEqual(records[PACKAGE]['evidence'], 'play_non_game_category')
        self.assertFalse(errors)
        records, errors = parse_response(response(data), [PACKAGE], NOW)
        self.assertFalse(errors)
        self.assertEqual(records[PACKAGE]['play']['install_count'], 123)
        self.assertEqual(records[PACKAGE]['categories'], [])
        self.assertEqual(records[PACKAGE]['play']['category'], 'Tools')
        data[1][2][79] = None
        records, errors = parse_response(response(data), [PACKAGE], NOW, discovery=True)
        self.assertFalse(records);self.assertIn(PACKAGE, errors)

    def test_explicit_not_found_only(self):
        body = json.dumps([['wrb.fr', 'Ws7gDc', None, None, None, [5], PACKAGE]]).encode()
        records, errors = parse_response(body, [PACKAGE], NOW)
        self.assertEqual(records[PACKAGE], {'availability': 'removed', 'checked_at': NOW, 'evidence': 'play_rpc_not_found'})
        self.assertFalse(errors)
        records, errors = parse_response(b'network challenge', [PACKAGE], NOW)
        self.assertFalse(records); self.assertIn(PACKAGE, errors)

    def test_missing_requested_categories_are_unresolved_not_excluded(self):
        data = fixture();data[1][2][79] = None
        data[1][3]['40'] = [list(FIELDS)]
        for sparse in (False, True):
            if sparse:
                data[1][2] = [{str(i+1): v for i,v in enumerate(data[1][2]) if v is not None}]
            for discovery in (False, True):
                records, errors = parse_response(response(data), [PACKAGE], NOW, discovery=discovery)
                self.assertEqual(records, {})
                self.assertEqual(errors, {PACKAGE: {'code': 'play_category_unavailable', 'checked_at': NOW}})

    def test_unknown_category_shape_or_unconfirmed_projection_stays_failure(self):
        for category in (None, [], {'unexpected': 'value'}):
            data = fixture();data[1][2][79] = category
            for projection in (None, [[80]], [[119]], [[80,119]]):
                data[1][3]['40'] = projection
                records, errors = parse_response(response(data), [PACKAGE], NOW, discovery=True)
                if category is None and projection == [[80,119]]:
                    self.assertEqual(errors[PACKAGE]['code'], 'play_category_unavailable')
                else:
                    self.assertIsInstance(errors[PACKAGE], str)
                self.assertFalse(records)

    def test_duplicate_and_unsolicited_identity(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            parse_response(response(fixture()) + b'\n' + response(fixture()), [PACKAGE], NOW)
        records, errors = parse_response(response(fixture(), 'com.other.game'), [PACKAGE], NOW)
        self.assertFalse(records); self.assertIn(PACKAGE, errors)

    def test_dictionary_field_layout(self):
        data = fixture(); values = data[1][2]
        data[1][2] = [{str(i + 1): v for i, v in enumerate(values) if v is not None}]
        self.assertEqual(listing_record(data, PACKAGE, NOW)['play']['rating_count'], 47)

    def test_full_description_on_discovery_and_refresh(self):
        for discovery in (True, False):
            for compact in (True, False):
                with self.subTest(discovery=discovery, compact=compact):
                    data = fixture()
                    values = data[1][2]
                    values[72] = [[None, ' <b>Play &amp; win</b><BR />🎯 Puzzle<br>مرحبا ']]
                    if compact:
                        data[1][2] = [{str(i+1): v for i, v in enumerate(values) if v is not None}]
                    records, errors = parse_response(response(data), [PACKAGE], NOW, discovery=discovery)
                    self.assertFalse(errors)
                    self.assertEqual(records[PACKAGE]['play']['description'], 'Play & win\n🎯 Puzzle\nمرحبا')
                    self.assertNotIn('description_short', records[PACKAGE]['metadata'])

    def test_optional_description_never_erases_or_blocks_other_fields(self):
        for value in (None, '', '<br> &nbsp; ', 42, {'bad': 1}, '\0', '\ud800', '🎲' * 8193):
            data = fixture()
            data[1][2][72] = [[None, value]]
            records, errors = parse_response(response(data), [PACKAGE], NOW)
            self.assertFalse(errors)
            self.assertNotIn('description', records[PACKAGE]['play'])
            self.assertEqual(records[PACKAGE]['play']['install_count'], 123)

    def test_request_includes_full_description_and_checks_bounds(self):
        wire = json.loads(parse_qs(request_body([PACKAGE]).decode())['f.req'][0])
        args = json.loads(wire[0][0][1])
        self.assertEqual(args[2][0], list(FIELDS))
        self.assertIn(73, FIELDS)
        self.assertNotIn(74, FIELDS)
        for packages in ([], [PACKAGE, PACKAGE], ['invalid'], ['com.game.'+str(i) for i in range(51)]):
            with self.assertRaises(ValueError): request_body(packages)


if __name__ == '__main__': unittest.main()
