import json
from unittest import TestCase
from catalog_pipeline.microsoft_charts import positions
from catalog_pipeline.microsoft_products import convert


class ChartTest(TestCase):
    def test_positions(self):
        def page(pos=2,name='Top Free games',pid='9bbbbbbbbbbb',n=2):
            data = dict(name=name, numberOfItems=n,itemListElement=[
                dict(url='https://apps.microsoft.com/detail/9aaaaaaaaaaa',position=1),
                dict(url='https://apps.microsoft.com/detail/'+pid,position=pos)])
            data['@type']='ItemList'
            return '<script type="application/ld+json">'+json.dumps(data)+'</script>'
        self.assertEqual(positions(page(),'topfree'),{'9aaaaaaaaaaa':1,'9bbbbbbbbbbb':2})
        for body in [page(1),page(3),page(pid='9aaaaaaaaaaa'),page(n=3),page(name='Top Paid games')]:
            with self.assertRaises(ValueError):
                positions(body,'topfree')

    def test_rolling(self):
        product = dict(ProductId='9aaaaaaaaaaa',ProductKind='Game',
            LocalizedProperties=[dict(Markets=['US'],ProductTitle='Example')],
            MarketProperties=[dict(Markets=['US'],UsageData=[
                dict(AggregateTimeSpan='7Days', RatingCount=0),
                dict(AggregateTimeSpan='30Days', RatingCount=5),
                dict(AggregateTimeSpan='AllTime', RatingCount=80,AverageRating=4.1)])])
        r = convert(product)['record']
        self.assertEqual([r['ratings7'],r['ratings30'],r['ratingCount']],[0,5,80])
        product['MarketProperties'][0]['UsageData'].pop(0)
        self.assertNotIn('ratings7',convert(product)['record'])
