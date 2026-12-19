import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parent / 'host'))
from artifact_cleanup import cleanup_stage_artifacts, owned_artifact_name, cleanup_orphan_temporaries
from pipeline_scheduler import GitHubRejected


class ArtifactCleanupTests(unittest.TestCase):
    def test_prepared_sitemaps_belong_only_to_their_play_cycle(self):
        for stage in ('google', 'extra'):
            name = f'play-input-142-1-{stage}-59'
            self.assertTrue(owned_artifact_name(name, 142, 'google_play'))
            self.assertFalse(owned_artifact_name(name, 143, 'google_play'))
            self.assertFalse(owned_artifact_name(name, 142, 'steam'))
            self.assertFalse(owned_artifact_name(name + '0', 142, 'google_play'))
        self.assertTrue(owned_artifact_name('play-sitemaps-142-3-59', 142, 'google_play'))
        self.assertFalse(owned_artifact_name('play-sitemaps-142-3-59', 142, 'steam'))
        for name in ('play-sitemaps-142-0-0', 'play-sitemaps-142-3-60',
                     'play-sitemaps-143-1-0', 'play-sitemaps-142-1-0-other'):
            self.assertFalse(owned_artifact_name(name, 142, 'google_play'))

    def test_orphan_cleanup_only_removes_reserved_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            remove = ['.plan-download-deadbeef', '.extract-deadbeef', 'queue/0/.extract-deadbeef',
                      'queue/60/.extract-deadbeef']
            retain = ['tmpdeadbeef', 'inputs', 'queue/0/payload', 'queue/0/checkpoint',
                      'queue/61/.extract-deadbeef', 'inputs/.extract-deadbeef', 'queue/0/.extract-']
            for name in remove + retain:
                path = stage / name; path.mkdir(parents=True, exist_ok=True)
                (path / 'data').write_text('saved')
            (stage / '.extract-regular-file').write_text('not a directory')
            result = cleanup_orphan_temporaries(stage)
            self.assertEqual(result['removed_temporary_directories'], len(remove))
            for name in remove: self.assertFalse((stage / name).exists(), name)
            for name in retain: self.assertTrue((stage / name / 'data').exists(), name)
            self.assertTrue((stage / '.extract-regular-file').is_file())

    def test_orphan_cleanup_does_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as outside:
            stage = Path(temporary); target = Path(outside)
            (target / 'data').write_text('keep')
            (target / '.extract-orphan').mkdir()
            (stage / '.extract-link').symlink_to(target, target_is_directory=True)
            (stage / 'queue').mkdir()
            (stage / 'queue/0').symlink_to(target, target_is_directory=True)
            self.assertEqual(cleanup_orphan_temporaries(stage)['removed_temporary_directories'], 0)
            self.assertEqual((target / 'data').read_text(), 'keep')
            self.assertTrue((target / '.extract-orphan').is_dir())
            with self.assertRaises(ValueError): cleanup_orphan_temporaries(stage / '.extract-link')

    def owner(self, run='123', repair=False):
        return {'run_id': run, 'sha': 'a' * 40,
                'path': '.github/workflows/catalog-artifact-steam' + ('-repair' if repair else '') + '.yml'}

    def observed(self, owner, **extra):
        return {'id': int(owner['run_id']), 'head_sha': owner['sha'], 'path': owner['path'],
                'event': 'workflow_dispatch', 'status': 'completed', 'conclusion': 'success', **extra}

    def test_active_stage_never_lists_or_deletes(self):
        github = Mock()
        result = cleanup_stage_artifacts(56, 'steam', lambda *a: {'retired': False}, github)
        self.assertEqual(result['state'], 'retained_active_stage')
        github.call.assert_not_called(); github.artifacts.assert_not_called()

    def test_delete_only_exact_owned_names_and_include_repair_runs(self):
        owner, repair = self.owner(), self.owner('124', True)
        github = Mock()
        github.call.side_effect = [self.observed(owner, conclusion='failure'), self.observed(repair), {}, {}]
        github.artifacts.side_effect = [
            [{'id': 1, 'name': 'catalog-checkpoint-56-steam-59-attempt-3'},
             {'id': 2, 'name': 'catalog-result-55-steam-0'},
             {'id': 3, 'name': 'catalog-result-56-google_play-0'},
             {'id': 4, 'name': 'unrelated'}],
            [{'id': 5, 'name': 'catalog-result-56-steam-0'}]]
        result = cleanup_stage_artifacts(56, 'steam', lambda *a: {'retired': True, 'runs': [owner, repair]}, github)
        self.assertEqual(result['deleted'], 2)
        self.assertEqual([call.args for call in github.call.call_args_list if call.args[0] == 'DELETE'],
                         [('DELETE', '/actions/artifacts/1'), ('DELETE', '/actions/artifacts/5')])

    def test_running_repair_retains_every_artifact(self):
        owner, repair = self.owner(), self.owner('124', True)
        github = Mock(); github.call.side_effect = [self.observed(owner), self.observed(repair, status='in_progress')]
        result = cleanup_stage_artifacts(56, 'steam', lambda *a: {'retired': True, 'runs': [owner, repair]}, github)
        self.assertEqual(result['state'], 'retained_running_delivery')
        github.artifacts.assert_not_called()

    def test_identity_mismatch_rejects_before_any_deletion(self):
        owner = self.owner(); github = Mock(); github.call.return_value = self.observed(owner, head_sha='b' * 40)
        with self.assertRaisesRegex(RuntimeError, 'identity'):
            cleanup_stage_artifacts(56, 'steam', lambda *a: {'retired': True, 'runs': [owner]}, github)
        github.artifacts.assert_not_called()

    def test_expired_or_already_deleted_artifact_is_idempotent(self):
        owner = self.owner(); github = Mock()
        github.call.side_effect = [self.observed(owner), GitHubRejected('gone', 404)]
        github.artifacts.return_value = [{'id': 1, 'name': 'catalog-plan-56-steam', 'expired': True}]
        result = cleanup_stage_artifacts(56, 'steam', lambda *a: {'retired': True, 'runs': [owner]}, github)
        self.assertEqual(result['state'], 'cleaned')

    def test_api_failure_is_not_reported_as_cleaned(self):
        owner = self.owner(); github = Mock()
        github.call.side_effect = [self.observed(owner), GitHubRejected('denied', 403)]
        github.artifacts.return_value = [{'id': 1, 'name': 'catalog-plan-56-steam'}]
        with self.assertRaises(GitHubRejected):
            cleanup_stage_artifacts(56, 'steam', lambda *a: {'retired': True, 'runs': [owner]}, github)

    def test_name_boundaries(self):
        for name in ['catalog-result-56-steam-60', 'catalog-result-156-steam-0',
                     'catalog-result-56-steam-00', 'catalog-checkpoint-56-steam-0-attempt-0',
                     'catalog-plan-56-steam-extra', 'catalog-ranking-part-56-google_play-0']:
            self.assertFalse(owned_artifact_name(name, 56, 'steam'), name)
        for name in ['catalog-result-56-steam-0', 'catalog-ranking-part-56-steam-59',
                     'catalog-rankings-56-steam', 'catalog-checkpoint-56-steam-9',
                     'catalog-checkpoint-56-steam-9-attempt-10']:
            self.assertTrue(owned_artifact_name(name, 56, 'steam'), name)


if __name__ == '__main__':
    unittest.main()
