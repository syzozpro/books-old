import unittest
from catalog_pipeline.sitemap_audit import audit, combine


class MembershipAuditTests(unittest.TestCase):
    def test_disjoint_slots_and_evidence(self):
        args=('2026-12-17_1797566543',127,['com.example.target','com.example.missing'])
        def fetch(url,**kwargs):
            return (['com.example.target'] if '-00060-' in url else []),{}
        parts=[audit(*args,workers=60,slot=i,fetch=fetch) for i in range(60)]
        self.assertEqual(set(parts[0]['hashes']),{'0','60','120'})
        result=combine(*args,60,parts)
        self.assertEqual(result['checked_pages'],127)
        self.assertEqual(result['found']['com.example.target']['page'],60)
        self.assertEqual(result['absent'],['com.example.missing'])
        self.assertTrue(result['page_set_sha256'])
        with self.assertRaises(ValueError):combine(*args,60,parts[:-1])
        with self.assertRaises(ValueError):combine(*args,60,parts[::-1])
        parts[0]['hashes'].pop('120')
        with self.assertRaises(ValueError):combine(*args,60,parts)

    def test_incomplete_worker_prevents_absence(self):
        args=('2026-12-17_1797566543',5,['com.example.missing'])
        def fetch(url,**kwargs):
            if '-00003-' in url:raise OSError()
            return [],{}
        parts=[audit(*args,workers=2,slot=i,fetch=fetch) for i in range(2)]
        result=combine(*args,2,parts)
        self.assertEqual(result['absent'],[])
        self.assertEqual(result['unresolved'],args[2])
        self.assertIsNone(result['page_set_sha256'])

    def test_absence_requires_every_page_successfully_checked(self):
        result=audit('2026-12-02_1796241521',3,['com.example.target'],2,fetch=lambda *a,**k:(['com.example.other'],{}))
        self.assertTrue(result['all_pages_checked']);self.assertEqual(result['absent'],['com.example.target'])
        self.assertEqual(result['checked_pages'],3);self.assertEqual(result['unresolved'],[])

    def test_unreadable_file_never_proves_absence(self):
        def fetch(url,**kwargs):
            if '-00001-' in url:raise OSError('unavailable')
            return [],{}
        result=audit('2026-12-02_1796241521',3,['com.example.target'],2,fetch=fetch)
        self.assertFalse(result['all_pages_checked']);self.assertEqual(result['absent'],[])
        self.assertEqual(result['unresolved'],['com.example.target']);self.assertEqual(len(result['failures']),1)

    def test_exact_match_keeps_source_evidence_and_stops(self):
        def fetch(url,**kwargs):
            return ['com.example.target.android'] if '-00000-' in url else ['com.example.target'],{}
        result=audit('2026-12-02_1796241521',10,['com.example.target'],1,fetch=fetch)
        self.assertEqual(result['checked_pages'],2);self.assertEqual(result['found']['com.example.target']['page'],1)
        self.assertEqual(result['absent'],[]);self.assertEqual(result['unresolved'],[])

    def test_invalid_target_cannot_be_used_as_a_url(self):
        with self.assertRaises(ValueError):audit('2026-12-02_1796241521',3,['https://example.com'],1)


if __name__=='__main__':unittest.main()
