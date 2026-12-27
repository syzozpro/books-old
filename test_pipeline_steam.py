import copy
import io
import json
from unittest.mock import patch
import unittest
from catalog_pipeline.steam import listing_record, fetch_items, query_page, neutral_listing_issue, confirm_listing_identity_fields


def fixture():
    return {'id': 10, 'appid': 10, 'success': 1, 'type': 0, 'item_type': 0,
            'name': 'Renamed game', 'platforms': {'windows': True}, 'is_free': False,
            'basic_info': {'developers': [{'name': 'New developer'}]},
            'assets': {'community_icon': 'a' * 40},
            'release': {'steam_release_date': 1700000000, 'is_coming_soon': False},
            'reviews': {'summary_filtered': {'review_count': 123, 'percent_positive': 80}},
            'best_purchase_option': {'formatted_final_price': '$4.99'},
            'screenshots': {'all_ages_screenshots': [{'filename': 'steam/apps/10/new.jpg'}]},
            'full_description_bbcode': '[b]Full game description[/b]'}


class SteamTests(unittest.TestCase):
    def test_demo_relationship_only_sends_boolean(self):
        game = dict(fixture(), visible=True, name='A game Demo')
        for related, expected in [
            ({'demo_appid': [11]}, True),
            ({'demos': [{'appid': 12, 'label': 'Play'}]}, True),
            ({'demo_appid': [11, 12], 'demos': [{'appid': 11}]}, True),
            ({'demo_appid': [0], 'demos': [{'appid': 12}]}, True),
            ({'provides_engine_appid': [11]}, False),
            ({'demo_appid': [], 'demos': []}, False),
        ]:
            with self.subTest(related=related):
                row, detail = listing_record(10, dict(game, related_items=related), 1800000000, {})
                self.assertIs(detail['has_demo'], expected)
                self.assertNotIn('has_demo', row)
                for field in ('related_items', 'demo_appid', 'demos'):
                    self.assertNotIn(field, row.keys() | detail.keys())
        self.assertIs(listing_record(10, game, 1800000000, {})[1]['has_demo'], False)

    def test_unusable_demo_data_cannot_clear_saved_flag(self):
        for related in (None, [], {'demo_appid': 11}, {'demos': [None]}, {'demos': [{}]},
                        {'demo_appid': [True, '11', 0, 10, -1, 2**32]}):
            game = dict(fixture(), visible=True, related_items=related)
            self.assertNotIn('has_demo', listing_record(10, game, 1800000000, {})[1])
        for game in (fixture(), dict(fixture(), visible=False)):
            self.assertNotIn('has_demo', listing_record(10, game, 1800000000, {})[1])

    def test_identity_alias_requires_matching_requested_id_and_canonical_path(self):
        item={**fixture(),'appid':20,'store_url_path':'app/20/Canonical_game'}
        self.assertEqual(neutral_listing_issue(10,item),{'code':'steam_identity_alias','source_result':1,'canonical_appid':20,'store_url_path':'app/20/Canonical_game'})
        with self.assertRaisesRegex(ValueError,'identity mismatch'):listing_record(10,item,1800000000,{})
        for change in [{'id':30},{'appid':True},{'appid':0},{'item_type':True},{'store_url_path':'app/30/Wrong'},{'store_url_path':None},{'store_url_path':'https://example.com/app/20/'},{'store_url_path':'app/20?appid=10'}]:
            self.assertIsNone(neutral_listing_issue(10,{**item,**change}))

    def test_unconfirmed_platform_requires_verified_game_and_absent_flag(self):
        item=fixture();item['platforms']={}
        self.assertEqual(neutral_listing_issue(10,item),{'code':'steam_platform_unavailable','source_result':1,'windows':None})
        for change in ({'platforms':None},{'platforms':{'windows':'false'}},{'platforms':{'windows':None}},{'appid':11},{'item_type':False}):
            self.assertIsNone(neutral_listing_issue(10,{**item,**change}))

    def test_empty_bulk_title_uses_verified_detail_title(self):
        item=fixture();item['name']=''
        with patch('catalog_pipeline.steam.urlopen',return_value=io.BytesIO(json.dumps({'response':{'store_items':[item]}}).encode())), patch('catalog_pipeline.steam.confirm_listing_identity_fields',return_value={'name':'Summer Feast','windows':True}):
            observed=fetch_items([10])[10]
        self.assertEqual(listing_record(10,observed,1800000000,{})[0]['name'],'Summer Feast')

    def test_empty_title_is_neutral_but_absent_or_mismatched_title_remains_unresolved(self):
        item=fixture();item['name']=''
        self.assertEqual(neutral_listing_issue(10,item),{'code':'steam_title_unavailable','source_result':1,'title':''})
        for change in ({'name':None},{'appid':11},{'item_type':False}):
            self.assertIsNone(neutral_listing_issue(10,{**item,**change}))

    def test_missing_windows_is_confirmed_without_guessing_or_extra_fetch_lanes(self):
        item=fixture();item['platforms']={'mac':True}
        for value in (False,True,None):
            wire={'response':{'store_items':[item]}}
            with patch('catalog_pipeline.steam.urlopen',return_value=io.BytesIO(json.dumps(wire).encode())), patch('catalog_pipeline.steam.confirm_listing_identity_fields',return_value=({'windows':value} if value is not None else {})) as confirm:
                observed=fetch_items([10],timeout=10)[10]
            self.assertEqual(confirm.call_count,1)
            self.assertLessEqual(confirm.call_args.args[1],5)
            if value is None:self.assertNotIn('windows',observed['platforms'])
            else:self.assertIs(observed['platforms']['windows'],value)
            if value is False:self.assertEqual(neutral_listing_issue(10,observed)['windows'],False)
            if value is True:self.assertEqual(listing_record(10,observed,1800000000,{})[0]['appid'],10)

    def test_platform_confirmation_requires_explicit_bool_and_matched_game(self):
        data={'steam_appid':10,'type':'game','platforms':{'windows':False}}
        cases=[(data,False),({**data,'steam_appid':11},None),({**data,'type':'dlc'},None),
               ({**data,'platforms':{}},None),({**data,'platforms':{'windows':0}},None)]
        for observed,expected in cases:
            with patch('catalog_pipeline.steam.urlopen',return_value=io.BytesIO(json.dumps({'10':{'success':True,'data':observed}}).encode())):
                self.assertEqual(confirm_listing_identity_fields(10,2),{'windows':expected} if expected is not None else {})
        with patch('catalog_pipeline.steam.urlopen',side_effect=OSError('unavailable')):
            self.assertEqual(confirm_listing_identity_fields(10,2),{})

    def test_verified_windows_and_expired_budget_do_not_make_supplemental_calls(self):
        for missing in (False,True):
            item=fixture()
            if missing:item['platforms']={}
            with patch('catalog_pipeline.steam.urlopen',return_value=io.BytesIO(json.dumps({'response':{'store_items':[item]}}).encode())), patch('catalog_pipeline.steam.time.monotonic',side_effect=[100,130] if missing else [100]), patch('catalog_pipeline.steam.confirm_listing_identity_fields') as confirm:
                fetch_items([10],timeout=10)
            confirm.assert_not_called()

    def test_real_blank_publisher_placeholder_does_not_poison_listing(self):
        item=fixture();item['basic_info']['publishers']=[{'name':'Rabotiagi games'},{'name':''}]
        row,detail=listing_record(10,item,1800000000,{})
        self.assertEqual(detail['publishers'],['Rabotiagi games'])
        self.assertEqual(item['basic_info']['publishers'][1]['name'],'')

    def test_all_blank_companies_preserve_but_empty_list_clears(self):
        for company in ('publishers','developers'):
            for entries in ([{'name':' \t'}],[]):
                item=fixture();item['basic_info'][company]=entries
                row,detail=listing_record(10,item,1800000000,{})
                if entries:
                    self.assertNotIn(company,detail)
                    if company=='developers':self.assertNotIn('developer',row)
                else:
                    self.assertEqual(detail[company],[])

    def test_malformed_network_envelope_is_bounded_provider_error(self):
        for document in [[],None,{'response':None}]:
            with patch('catalog_pipeline.steam.urlopen',return_value=io.BytesIO(json.dumps(document).encode())):
                with self.assertRaises(ValueError):fetch_items([10])
    def test_duplicate_discovery_identity_rejected(self):
        document={'response':{'metadata':{'total_matching_records':2},'store_items':[{'appid':10,'success':1},{'appid':10,'success':1}]}}
        with patch('catalog_pipeline.steam.urlopen',return_value=io.BytesIO(json.dumps(document).encode())):
            with self.assertRaisesRegex(ValueError,'Duplicate'):query_page(0)
    def test_neutral_unavailable_requires_matched_identity(self):
        self.assertEqual(neutral_listing_issue(10,{'id':10,'success':15}),{'code':'steam_listing_unavailable','source_result':15})
        self.assertIsNone(neutral_listing_issue(10,{'id':11,'success':15}))
        self.assertIsNone(neutral_listing_issue(10,{'id':10,'success':False}))
    def test_neutral_ineligible_has_specific_source_evidence(self):
        self.assertEqual(neutral_listing_issue(10,{'id':10,'success':1,'type':1}),{'code':'steam_ineligible_listing','source_result':1,'type':1})
        self.assertEqual(neutral_listing_issue(10,{'id':10,'success':1,'platforms':{'windows':False}}),{'code':'steam_ineligible_listing','source_result':1,'windows':False})
        self.assertIsNone(neutral_listing_issue(10,{'id':10,'success':1,'platforms':{}}))
    def test_boolean_identity_and_release_timestamp_are_not_numbers(self):
        for field,value in [('appid',True),('item_type',False)]:
            item=fixture();item[field]=value
            with self.subTest(field=field), self.assertRaises(ValueError):listing_record(10,item,1800000000,{})
        item=fixture();item['release']['steam_release_date']=True
        with self.assertRaises(ValueError):listing_record(10,item,1800000000,{})
    def test_complete_observation(self):
        row, detail = listing_record(10, fixture(), 1800000000, {})
        self.assertEqual((row['name'], row['developer'], row['rating_count']), ('Renamed game', 'New developer', 123))
        self.assertEqual(row['rating'], 4)
        self.assertEqual(row['price'], '$4.99')
        self.assertEqual(detail['screenshots'], ['https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/10/new.jpg'])
        self.assertEqual(detail['description'], 'Full game description')
    def test_missing_preserves(self):
        item = fixture()
        for key in ('assets', 'release', 'reviews', 'basic_info', 'screenshots', 'full_description_bbcode'):
            del item[key]
        row, detail = listing_record(10, item, 1800000000, {})
        for key in ('icon', 'developer', 'coming_soon', 'release_ts', 'rating', 'rating_count'):
            self.assertNotIn(key, row)
        for key in ('screenshots', 'trailers', 'description', 'publishers', 'genres', 'header_image', 'release_label', 'categories'):
            self.assertNotIn(key, detail)
    def test_released_protobuf_default_clears_stale_coming_soon(self):
        item=fixture();item['release']={'steam_release_date':1796730529}
        row,_=listing_record(10,item,1796765000,{})
        self.assertIs(row['coming_soon'],False)
    def test_future_release_without_status_does_not_infer_launched(self):
        item=fixture();item['release']={'steam_release_date':1800000000}
        row,_=listing_record(10,item,1796765000,{})
        self.assertNotIn('coming_soon',row)
    def test_explicit_coming_soon_wins_over_elapsed_date(self):
        item=fixture();item['release']={'steam_release_date':1700000000,'is_coming_soon':True}
        row,_=listing_record(10,item,1796765000,{})
        self.assertIs(row['coming_soon'],True)
    def test_malformed_media_cannot_clear_collection(self):
        item = fixture();item['screenshots']['all_ages_screenshots'] = [{'filename': 'steam/apps/11/wrong.jpg'}]
        with self.assertRaisesRegex(ValueError, 'screenshot'):
            listing_record(10, item, 1800000000, {})
    def test_absent_developers_do_not_clear_detail_identity(self):
        item=fixture();item['basic_info']={}
        row,detail=listing_record(10,item,1800000000,{})
        self.assertNotIn('developer',row);self.assertNotIn('developers',detail)
    def test_malformed_optional_data_cannot_clear_saved_data(self):
        for field,value in [('full_description_bbcode',None),('trailers',{'highlights':[None]})]:
            item=fixture();item[field]=value
            with self.subTest(field=field), self.assertRaises(ValueError):listing_record(10,item,1800000000,{})
        item=fixture();item['basic_info']['publishers']=None
        with self.assertRaises(ValueError):listing_record(10,item,1800000000,{})
    def test_unsupported_trailer_encoding_preserves_saved_collection(self):
        item=fixture();item['trailers']={'highlights':[{'trailer_id':1,'adaptive_trailers':[{'encoding':'future_codec','cdn_path':'10/1/movie.bin'}]}]}
        self.assertNotIn('trailers',listing_record(10,item,1800000000,{})[1])
    def test_legacy_trailer_without_adaptive_streams_preserves_collection(self):
        item=fixture();item['trailers']={'highlights':[{'trailer_id':1}]}
        self.assertNotIn('trailers',listing_record(10,item,1800000000,{})[1])
    def test_empty_release_object_preserves_saved_label(self):
        item=fixture();item['release']={}
        self.assertNotIn('release_label',listing_record(10,item,1800000000,{})[1])
    def test_explicit_zero_reviews(self):
        item = fixture();item['reviews']['summary_filtered'] = {'review_count': 0}
        row, _ = listing_record(10, item, 1800000000, {})
        self.assertEqual(row['rating_count'], 0)
        self.assertIsNone(row['rating'])
    def test_free_upgrade_not_base_price(self):
        item = fixture();item['is_free'] = True
        self.assertEqual(listing_record(10, item, 1800000000, {})[0]['price'], '0')
    def test_unavailable_is_not_removed(self):
        item = fixture();item['success'] = 15
        with self.assertRaisesRegex(ValueError, 'not proof of removal'):
            listing_record(10, item, 1800000000, {})
    def test_wrong_identity(self):
        item = fixture();item['appid'] = 11
        with self.assertRaises(ValueError):listing_record(10, item, 1800000000, {})
    def test_explicit_empty_media(self):
        item = fixture();item['screenshots'] = {};item['trailers'] = {}
        _, detail = listing_record(10, item, 1800000000, {})
        self.assertEqual(detail['screenshots'], [])
        self.assertEqual(detail['trailers'], [])


if __name__ == '__main__':unittest.main()
