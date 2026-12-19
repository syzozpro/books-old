"""Offline checks and synthetic inputs for the Actions delivery smoke test."""
from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from catalog_pipeline import artifact_jobs, jobs, prepared_play, supplemental_sitemaps
from catalog_pipeline.discovery import PlayDiscovery

TAG = '2026-12-17_1797566543'


def prepare_fixture():
    events = []

    def google(*args):
        for i in range(60):
            yield i, [f'com.game.g{i}']
        events.append('google')

    def apps():
        assert events == ['google']
        yield 'leaf12', ['com.game.g59'] + [f'com.test.x{i}' for i in range(20)]
        yield 'leaf13', ['com.test.x1', 'com.game.g0']
        events.append('apps')

    def third():
        assert events == ['google', 'apps']
        yield 'leaf3', ['com.game.g0', 'com.test.x1', 'com.other.new', 'com.other.new']

    with patch('play_discovery.manifest', return_value=(TAG, 60)), \
         patch.object(prepared_play, 'iter_google', google), \
         patch.dict(supplemental_sitemaps.SOURCES, {'appsxray': apps, 'third': third}, clear=True):
        artifact_jobs.prepare(1, 'google_play')
    plan = jobs.read_plan(1, 'google_play')
    assert plan['discovery']['pages'] == 62
    stats = plan['prepared_play']['sources']
    assert stats['appsxray'] == dict(files=2, entries=23, added=20, duplicate=1, on_google=2)
    assert stats['third'] == dict(files=1, entries=4, added=1, duplicate=2, on_google=1)
    return plan


def run_fixture(slot):
    expected = {slot: [f'com.game.g{slot}']}
    if slot == 0:
        expected[60] = sorted(f'com.test.x{i}' for i in range(20))
    if slot == 1:
        expected[61] = ['com.other.new']
    Path('known.jsonl').write_text(''.join(json.dumps(pkg)+'\n' for row in expected.values() for pkg in row))
    Path('assignment.json').write_text(json.dumps(dict(cycle=1, provider='google_play', slot=slot,
          known_sha256=artifact_jobs.digest('known.jsonl'), claims=[], retries=[])))
    with patch.object(jobs, 'rpc'), \
         patch('catalog_pipeline.discovery.sitemap', side_effect=AssertionError), \
         patch('catalog_pipeline.discovery.sitemap_url', side_effect=AssertionError), \
         patch('catalog_pipeline.discovery.fetch_play', side_effect=AssertionError):
        artifact_jobs.work(1, 'google_play', slot, 300)
    artifact_jobs.unpack('result.enc', 'decoded', f'results/1/google_play/{slot}', {'manifest.json','commands.jsonl'})
    commands = [json.loads(line)['request'] for line in Path('decoded/commands.jsonl').read_text().splitlines()]
    for action in ['discovery-page', 'discovery-submit']:
        rows = [r for r in commands if r['action'] == action]
        assert len(rows) == len(expected)
        assert {r['page']: r['packages'] for r in rows} == expected


class PreparedTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, STEAM_SYNC_TOKEN='x'*40,
            GITHUB_RUN_ID='123', GITHUB_SHA='a'*40, GITHUB_RUN_ATTEMPT='1'))

    def test_delivery(self):
        plan = prepare_fixture()
        for slot in range(60):
            prepared_play.read_slot(plan, slot, Path(f'prepared-play/{slot}.enc'))
        for slot, lanes in [(0, 50), (1, 1), (59, 50)]:
            with self.subTest(slot=slot), TemporaryDirectory() as tmp:
                part = Path(f'prepared-play/{slot}.enc').resolve()
                shutil.copy(jobs.PLAN, tmp)
                def download(repo, artifact, path, member):
                    self.assertEqual((repo, artifact, member), ('repo', 2, part.name))
                    shutil.copy(part, path)
                listing = ('repo', [dict(id=2, name=f'play-sitemaps-1-1-{slot}')])
                with chdir(tmp), patch.dict(os.environ, PLAY_REQUEST_PARALLELISM=str(lanes)), \
                     patch('catalog_pipeline.artifact_restore.list_artifacts', return_value=listing) as ls, \
                     patch('catalog_pipeline.artifact_restore.download_artifact', download):
                    run_fixture(slot)
                    ls.assert_called_once_with('123')

    def test_prepared_candidates_still_require_listing_checks(self):
        known = 'com.example.known'
        game = 'com.example.game'
        app = 'com.example.app'
        ids = sorted([known, game, app])
        submissions = []
        def rpc(request, timeout):
            action = request['action']
            if action == 'discovery-pages-current':
                return {'pages': []}
            if action == 'discovery-page':
                return {'processed': 0}
            if action == 'discovery-known':
                return {'packages': [known]}
            self.assertEqual(action, 'discovery-submit')
            submissions.append(request)
            return {'processed': len(ids)}

        def listing(needed, timeout, discovery):
            self.assertTrue(discovery)
            self.assertEqual(needed, sorted([game, app]))
            return {game: {'title': 'Game'}, app: {'availability': 'excluded',
                    'evidence': 'play_non_game_category', 'category': 'TOOLS'}}, {}

        worker = PlayDiscovery(1, rpc, clock=lambda: 0, prepared={100000: ids}, fetch=listing)
        with patch('catalog_pipeline.discovery.sitemap', side_effect=AssertionError):
            worker.run_page({'snapshot': TAG, 'pages': 100001}, 100000, 200)
            with self.assertRaises(ValueError):
                worker.run_page({'snapshot': TAG, 'pages': 100001}, 99999, 200)
        self.assertEqual(len(submissions), 1)
        self.assertEqual(list(submissions[0]['records']), [game])
        self.assertEqual(list(submissions[0]['excluded']), [app])

    def test_incomplete_source(self):
        with patch('play_discovery.manifest', return_value=(TAG, 2)), \
             patch.object(prepared_play, 'iter_google', return_value=[(0, ['com.test.id'])]), \
             patch.object(prepared_play, 'iter_supplemental') as secondary:
            with self.assertRaises(ValueError):
                artifact_jobs.prepare(1, 'google_play')
            secondary.assert_not_called()
        self.assertFalse(jobs.PLAN.exists())

    def test_optional_timeout_drops_partial_results_in_direct_prepare(self):
        def offline():
            yield 'first', ['com.test.partial']
            raise TimeoutError

        with patch('play_discovery.manifest', return_value=(TAG, 1)), \
             patch.object(prepared_play, 'iter_google', return_value=[(0, ['com.test.id'])]), \
             patch.dict(supplemental_sitemaps.SOURCES, {'appsxray': offline}, clear=True):
            artifact_jobs.prepare(1, 'google_play')
        plan = jobs.read_plan(1, 'google_play')
        self.assertEqual(plan['discovery']['pages'], 1)
        self.assertTrue(plan['prepared_play']['sources']['appsxray']['skipped'])
        self.assertEqual(prepared_play.read_slot(plan, 0, Path('prepared-play/0.enc')), {0: ['com.test.id']})

    def test_reject_partition(self):
        plan = prepare_fixture()
        with patch('catalog_pipeline.artifact_restore.list_artifacts', return_value=('repo', [])):
            with self.assertRaises(RuntimeError):
                prepared_play.fetch_slot(plan, 0)
        with self.assertRaises(ValueError):
            prepared_play.read_slot(plan, 0, Path('prepared-play/1.enc'))
        plan['discovery']['pages'] += 1
        with self.assertRaises(ValueError):
            prepared_play.read_slot(plan, 0, Path('prepared-play/0.enc'))

    def test_beyond_old_file_count(self):
        google = ((i, ['com.test.id']) for i in range(100000))
        with patch.object(prepared_play, 'iter_google', return_value=google), \
             patch.object(prepared_play, 'iter_supplemental', return_value=[('third', 'a', ['com.new.id'])]):
            pages, _ = prepared_play._collect(TAG, 100000)
            self.assertEqual(pages[100000], ['com.new.id'])
