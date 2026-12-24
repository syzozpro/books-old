"""Regression check. Supply the Board compiler directory as the first argument."""
import json,sqlite3,sys,unittest
from pathlib import Path
from automatic import graph

class LiveTest(unittest.TestCase):
    def test_native_selection(self):
        from trends_database_compiler import compile_plan
        cases=[('pair','wishlist','jump','runner'),('tag','reviews','jump',''),
               ('title','installs','jump','')]
        for kind,metric,label,second in cases:
            with self.subTest(metric=metric):
                rule=dict(label=label,second=second,kind=kind,support=400,metric=metric,days=3)
                body=graph([rule],[],None,([(0,[('momentum',metric,3,1)])],'balanced',[]))['graph']
                frozen=json.dumps(body)
                self.assertFalse(any(n['type']=='custom' or 'ports' in n['options'] for n in body['nodes']))
                prefix=[]
                for n in body['nodes']:
                    if n['type']=='momentum':break
                    prefix.append(n)
                prefix.append(dict(id='out',type='output',options={'view':'games'},x=0,y=0))
                edges=[[a['id'],b['id']] for a,b in zip(prefix,prefix[1:])]
                sql,args,out,_=compile_plan(dict(version=3,nodes=prefix,edges=edges),0)
                db=sqlite3.connect(':memory:')
                db.create_function('translate',3,lambda v,a,b:v.translate(str.maketrans(a,b)))
                db.executescript("""
                    CREATE TABLE games(id INTEGER PRIMARY KEY,package TEXT,title_search TEXT,
                                       category_search TEXT,source_wishlists INTEGER);
                    CREATE TABLE tags(package TEXT,name_search TEXT);
                    CREATE VIEW catalog_p0_source AS SELECT id,id AS position FROM games;
                    INSERT INTO games VALUES(7,'a','different','other',1);
                """)
                def selected():return [r[0] for r in db.execute(sql+' SELECT id FROM '+out,args)]
                self.assertEqual(selected(),[])
                db.execute("INSERT INTO games VALUES(901,'new','jump now','jump',2)")
                if kind=='pair':
                    self.assertEqual(selected(),[])
                    db.execute("INSERT INTO tags VALUES('new','runner')")
                self.assertEqual(selected(),[901])
                db.execute("DELETE FROM games WHERE id=901")
                self.assertEqual(selected(),[])
                self.assertEqual(frozen,json.dumps(body))
                db.close()

if __name__=='__main__':
    sys.path.insert(0,str(Path(sys.argv.pop(1)).resolve()))
    unittest.main()
