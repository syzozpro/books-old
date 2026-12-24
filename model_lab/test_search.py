import json,sqlite3,unittest
from automatic import graph,exclusions
from programs import FIELDS,objective,proposals,signal
from search import score

class SearchTests(unittest.TestCase):
    def test_missing_and_gain(self):
        self.assertEqual(signal([100,-1,80],-1,'momentum',2,1),10)
        self.assertIsNone(signal([1,-1,3],1,'acceleration',1,1))
        self.assertEqual(signal([0,2,7],1,'acceleration',1,1),3)
        self.assertIsNone(signal([0,2,3],1,'breakout',1,2))
        self.assertEqual(signal([0,2,7],1,'breakout',1,2),1)
    def test_targets(self):
        records={0:(7,),1:(7,),2:(9,)}
        self.assertEqual(objective([0,1,2],records,{0:1,1:0,2:float('nan')}),.75)
        self.assertIsNone(objective([0],records,{0:float('nan')}))
    def test_literal_collisions(self):
        db=sqlite3.connect(':memory:')
        db.execute('create table game(title,topics,available)')
        db.executemany('insert into game values(?,?,1)',[('Shop','[5]'),('Workshop','[]')])
        self.assertEqual(exclusions(db,dict(label='shop',topic=5)),['kshop'])
        db.close()
    def test_graphs(self):
        r={i:(i//2,.6,[1,3,4,6+i],'installs') for i in range(12)}
        sources=[list(range(8)),list(range(4,12))]
        choices=[dict(label=t,second='',kind='title',metric='installs') for t in ('lemon','lime')]
        endings=set()
        for plan,ids,f in proposals(sources,r,180,aliases={}):
            self.assertEqual(len(f),len(FIELDS))
            self.assertEqual(len(ids),len(set(ids)))
            g=graph(choices,[],None,plan)['graph']
            self.assertEqual(g['nodes'][-1]['type'],'output')
            self.assertFalse(any(n['type']=='custom' for n in g['nodes']))
            endings.add(g['nodes'][-2]['type'])
        self.assertIn('limit',endings)
        self.assertGreater(len(endings),3)
    def test_predict(self):
        m={'bias':.5,'trees':[[[0,1,0,1,2],[-1,.2,0,0,0],[-1,-.2,0,0,0]]]}
        self.assertAlmostEqual(score([m],[0]),.7)
        self.assertAlmostEqual(score([m],[2]),.3)
if __name__=='__main__':unittest.main()
