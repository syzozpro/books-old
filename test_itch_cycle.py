import unittest
from unittest.mock import patch, Mock
from catalog_pipeline.itch_cycle import plan, collect, merge, SLOTS
from test_itch import URL

class Cycle(unittest.TestCase):
    @patch('catalog_pipeline.itch_cycle.sitemap')
    def test_cursor(self, maps):
        maps.side_effect = [(['https://itch.io/sitemaps/games_2.xml','https://itch.io/sitemaps/games.xml'],0,0),
                            ([URL]*62,0,0)]
        self.assertEqual(plan(1,60,[])['next_cursor'], [2,0])
        maps.side_effect = RuntimeError('unavailable')
        self.assertEqual(plan(2,120,[])['next_cursor'],[2,120])
        with self.assertRaises(ValueError):
            plan(1,0,['https://example.com/'])

    def test_merge(self):
        p = dict(cursor=[1,0], next_cursor=[1,1], urls=[URL], refresh=[])
        c = Mock(throttles=0)
        c.page.side_effect = [f'<div class="game_cell" data-game_id="3"><div class="game_title"><a href="{URL}">Title</a></div><div class="game_author"><a>Dev</a></div></div>'.encode(),
                              f'<rss><channel><item><link>{URL}</link><plainTitle>Title</plainTitle><price>$1</price></item></channel></rss>'.encode()]
        c.fetch.return_value = ('game',dict(id=3,title='Full',url=URL))
        shard = collect(p,0,c)
        empty = [dict(slot=i,records=[],counts={},retry=[]) for i in range(1,SLOTS)]
        r = merge(p,[shard]+empty)['records']
        self.assertEqual(r,[dict(id=3,title='Full',url=URL,developer='Dev',authors=['Dev'],platform='itch',cover=None,summary=None,price_display='$1',genres=[], platforms=[])])
        with self.assertRaises(ValueError):
            merge(p,empty)

    def test_failure(self):
        c = Mock(throttles=1)
        c.page.return_value = None
        c.fetch.return_value = ('deferred',None)
        shard = collect(dict(cursor=[1,0],urls=[URL],refresh=[URL]),0,c)
        self.assertEqual(shard['retry'],[URL])
        self.assertFalse(shard['records'])

    def test_refresh_first_when_listings_throttled(self):
        c = Mock(throttles=1)
        c.page.return_value = None
        refresh = 'https://studio.itch.io/known'
        c.fetch.side_effect = [('game',dict(id=9,title='Known',url=refresh)),('deferred',None)]
        shard = collect(dict(cursor=[1,0],urls=[URL],refresh=[refresh]),0,c)
        self.assertEqual(c.method_calls[0].args,(refresh,))
        self.assertEqual(shard['records'][0]['id'],9)
        self.assertEqual(shard['retry'],[URL])
        self.assertEqual(shard['counts']['pages_missing'],1)
        with self.assertRaises(ValueError):
            plan(1,0,[refresh+'x'*1024])
