"""Exercise the full distributed handoff with no GitHub or provider connections."""
from contextlib import chdir, redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
import xml.etree.ElementTree as ET

from catalog_pipeline import artifact_jobs, jobs, play_inputs as inputs, prepared_play
from catalog_pipeline.supplemental_sitemaps import appsxray_tasks

TAG = '2026-12-17_1797566543'


class DownloadMatrices(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, STEAM_SYNC_TOKEN='y'*48, PIPELINE_CYCLE='1',
            PLAY_REQUEST_PARALLELISM='50', GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1', GITHUB_SHA='a'*40))
        self.enterContext(redirect_stdout(io.StringIO()))
        inputs.DIRECTORY.mkdir()

    def test_full_download_and_assignment(self):
        downloaded = []
        def google(snapshot, pages, concurrency, *, start, stop):
            self.assertEqual((snapshot, pages, concurrency), (TAG, 137, 50))
            for number in range(start, stop):
                downloaded.append(number)
                yield number, [f'com.google.g{number}']

        def apps(roots):
            self.assertEqual(downloaded, list(range(137)))
            yield roots[0], ['com.google.g136', 'com.extra.'+roots[0]]

        def third(roots):
            yield roots[0], ['com.extra.app0', 'com.third.new']

        def matrix(stage):
            info = inputs.index(stage)
            os.environ['PLAY_SNAPSHOT'] = json.dumps(info)
            self.assertEqual(info['slots'], list(range(60)))
            for slot in info['slots']:
                inputs.download(stage, slot)
                source = Path(f'{stage}-{slot}.enc')
                source.rename(inputs.DIRECTORY / source)
            return info

        with patch.object(inputs, 'manifest', return_value=(TAG, 137)), \
             patch.object(inputs, 'iter_google', google), \
             patch.dict(inputs.TASKS, {'appsxray': lambda: [f'app{i}' for i in range(91)] + ['app0'],
                                       'third': lambda: ['other']}, clear=True), \
             patch.dict(inputs.SOURCES, {'appsxray': apps, 'third': third}, clear=True):
            matrix('google')
            info = matrix('extra')
            self.assertEqual(len(info['tasks']), 92)
            with patch('play_discovery.manifest', side_effect=AssertionError), \
                 patch.object(prepared_play, 'iter_google', side_effect=AssertionError):
                artifact_jobs.prepare(1, 'google_play')
            plan = jobs.read_plan(1, 'google_play')
            self.assertEqual(plan['discovery']['pages'], 137+91+1)
            self.assertEqual(plan['prepared_play']['sources']['third']['added'], 1)
            all_pages = {}
            for slot in range(60):
                all_pages.update(prepared_play.read_slot(plan, slot, prepared_play.DIRECTORY / f'{slot}.enc'))
            self.assertEqual([all_pages[i] for i in range(137)], [[f'com.google.g{i}'] for i in range(137)])
            self.assertEqual([all_pages[i+137] for i in range(91)], [[f'com.extra.app{i}'] for i in range(91)])
            self.assertEqual(all_pages[228], ['com.third.new'])
            self.assertFalse(list(Path('.').rglob('*.xml*')))
            (inputs.DIRECTORY / 'extra-59.enc').unlink()
            with self.assertRaises(FileNotFoundError):
                list(inputs.read_supplemental())

    def stage_google(self):
        with patch.object(inputs, 'manifest', return_value=(TAG, 1)), \
             patch.object(inputs, 'iter_google', return_value=[(0, ['com.test.google'])]):
            os.environ['PLAY_SNAPSHOT'] = json.dumps(inputs.index('google'))
            self.save_slot('google', 0)

    def save_slot(self, stage, slot, **kwargs):
        inputs.download(stage, slot, **kwargs)
        source = Path(f'{stage}-{slot}.enc')
        source.replace(inputs.DIRECTORY / source)

    def test_offline_before_dispatch(self):
        for error in [URLError('DNS failure'), ConnectionResetError(), TimeoutError(),
                      ET.ParseError('bad XML'), EOFError(), ValueError('not an index'),
                      *(HTTPError('test', code, 'offline', {}, None) for code in (403, 404, 429, 503))]:
            with self.subTest(error=error):
                self.stage_google()
                with patch.dict(os.environ, APPSXRAY_SITEMAP_ROOTS=''), \
                     patch('catalog_pipeline.supplemental_sitemaps._download', side_effect=error) as probe:
                    info = inputs.index('extra')
                    self.assertEqual(probe.call_count, 1)
                    self.assertEqual(probe.call_args.kwargs['timeout'], 10)
                self.assertTrue(info['no_downloads'])
                self.assertEqual(info['tasks'], [])
                self.assertEqual(info['slots'], [0])
                os.environ['PLAY_SNAPSHOT'] = json.dumps(info)
                pages, stats = prepared_play._collect(TAG, 1)
                self.assertEqual(pages, [['com.test.google']])
                self.assertTrue(stats['appsxray']['skipped'])

    def test_partial_outage_keeps_other_sources_and_can_recover(self):
        def apps(roots):
            if roots == ['b']:
                raise HTTPError('test', 503, 'offline', {}, None)
            yield roots[0], ['com.shared.id', 'com.apps.partial']

        def third(roots):
            yield 'third', ['com.shared.id', 'com.other.game']

        self.stage_google()
        with patch.dict(inputs.TASKS, {'appsxray': lambda: ['a','b','c'], 'third': lambda: ['d']}, clear=True), \
             patch.dict(inputs.SOURCES, {'appsxray': apps, 'third': third}, clear=True):
            info = inputs.index('extra')
            os.environ['PLAY_SNAPSHOT'] = json.dumps(info)
            for slot in info['slots']:
                self.save_slot('extra', slot)
            pages, stats = prepared_play._collect(TAG, 1)
            self.assertEqual(pages, [['com.test.google'], ['com.other.game', 'com.shared.id']])
            self.assertTrue(stats['appsxray']['skipped'])
            self.assertEqual(stats['third']['added'], 2)
            with patch.dict(inputs.SOURCES, {'appsxray': lambda roots: [('b', ['com.apps.new'])]}):
                self.save_slot('extra', 1)
            pages, stats = prepared_play._collect(TAG, 1)
            self.assertEqual(stats['appsxray']['added'], 3)
            self.assertEqual(stats['third']['added'], 1)
            self.save_slot('extra', 1, timed_out=True)
            self.assertEqual(prepared_play._collect(TAG, 1)[0],
                             [['com.test.google'], ['com.other.game', 'com.shared.id']])

    def test_timeout_and_google_integrity(self):
        self.stage_google()
        info = inputs.index('extra', timed_out=True)
        os.environ['PLAY_SNAPSHOT'] = json.dumps(info)
        self.assertEqual(prepared_play._collect(TAG, 1)[0], [['com.test.google']])
        (inputs.DIRECTORY / 'google-0.enc').unlink()
        with self.assertRaises(FileNotFoundError):
            prepared_play._collect(TAG, 1)
        with patch.object(inputs, 'manifest', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                inputs.index('google')

    def test_dynamic_roots_and_duplicates(self):
        prefix = 'https://appsxray.com/sitemaps/apps-'
        a, b, c = [prefix + i + '.xml' for i in '123']
        with patch.dict(os.environ, APPSXRAY_SITEMAP_ROOTS=''), \
             patch('catalog_pipeline.supplemental_sitemaps.time.sleep'), \
             patch('catalog_pipeline.supplemental_sitemaps._download',
                   side_effect=[([a, b], []), ([a, b], []), ([b, c], [])]):
            self.assertEqual(appsxray_tasks(), [a, b, c])

    def test_chunk_sizes(self):
        for count in (1, 59, 60, 61, 91, 89372, 100001):
            ranges = [inputs._numbers(dict(pages=count), 'google', slot)
                      for slot in range(min(count, 60))]
            self.assertEqual([i for chunk in ranges for i in chunk], list(range(count)))
            self.assertLessEqual(max(map(len, ranges))-min(map(len, ranges)), 1)
            if count == 91:
                self.assertEqual(sorted(map(len, ranges)), [1]*29 + [2]*31)

    def test_reuse_published_plan_without_indexing(self):
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT='2'), \
             patch('catalog_pipeline.artifact_restore.restore_plan', return_value=True), \
             patch.object(inputs, 'manifest', side_effect=AssertionError), \
             patch.dict(inputs.TASKS, {'appsxray': lambda: self.fail('unexpected index fetch')}):
            info = inputs.index('google')
            self.assertTrue(info['restored'])
            os.environ['PLAY_SNAPSHOT'] = json.dumps(info)
            self.assertEqual(inputs.index('extra'), info)
