"""Delete delivery artifacts only after the database retires their provider stage.

Runner disks are ephemeral; this handles persistent GitHub Actions storage.
The caller owns the controller lock and supplies authoritative retirement/run
metadata, including any repair runs. It must keep that metadata until success.
"""
import re
import shutil
from pathlib import Path

from pipeline_scheduler import GitHubRejected


def owned_artifact_name(name, cycle, provider):
    if not isinstance(name, str):
        return False
    stem = re.escape(f'{cycle}-{provider}')
    slot = r'(?:[0-9]|[1-5][0-9])'
    patterns = [rf'catalog-plan-{stem}', rf'catalog-result-{stem}-{slot}',
                rf'catalog-checkpoint-{stem}-{slot}(?:-attempt-[1-9][0-9]*)?']
    if provider == 'steam':
        patterns += [rf'catalog-ranking-part-{stem}-{slot}', rf'catalog-rankings-{stem}']
    if provider == 'google_play':
        patterns.append(rf'play-sitemaps-{cycle}-[1-9][0-9]*-{slot}')
        patterns.append(rf'play-input-{cycle}-[1-9][0-9]*-(?:google|extra)-{slot}')
    return any(re.fullmatch(pattern, name) for pattern in patterns)


def cleanup_stage_artifacts(cycle, provider, authorize_retired, github):
    """Return after deletion; raise on ambiguity/API failure so cleanup retries.

    authorize_retired(cycle, provider) -> {
      'retired': bool,
      'runs': [{'run_id': '123', 'sha': '<40 hex>',
                'path': '.github/workflows/catalog-artifact-steam.yml'}, ...]
    }
    This callback must use saved host ownership, not infer authorization from
    artifact filenames or a successful GitHub run. Terminal failed origin runs
    may be cleaned after a repair completed the retired stage.
    """
    if type(cycle) is not int or cycle < 1 or provider not in ('google_play', 'steam'):
        raise ValueError('Invalid artifact cleanup stage')
    authorization = authorize_retired(cycle, provider)
    if not isinstance(authorization, dict) or authorization.get('retired') is not True:
        return {'state': 'retained_active_stage', 'deleted': 0}
    runs = authorization.get('runs')
    if not isinstance(runs, list) or not runs:
        raise RuntimeError('Retired stage cleanup lacks saved run ownership')
    verified = []
    seen = set()
    # Validate every owner before deleting anything. Never touch a queued or
    # running repair job even if the database has advanced unexpectedly.
    for owner in runs:
        if not isinstance(owner, dict):
            raise RuntimeError('Invalid cleanup run ownership')
        run, sha, path = owner.get('run_id'), owner.get('sha'), owner.get('path')
        if (not isinstance(run, str) or not re.fullmatch(r'[1-9][0-9]*', run)
                or not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{40}', sha)
                or not isinstance(path, str) or not re.fullmatch(r'\.github/workflows/[A-Za-z0-9_-]+\.ya?ml', path)
                or run in seen):
            raise RuntimeError('Invalid or duplicate cleanup run ownership')
        seen.add(run)
        observed = github.call('GET', '/actions/runs/' + run)
        if (str(observed.get('id')) != run or observed.get('head_sha') != sha
                or observed.get('path') != path or observed.get('event') != 'workflow_dispatch'):
            raise RuntimeError('Cleanup run identity does not match host ownership')
        if observed.get('status') != 'completed':
            return {'state': 'retained_running_delivery', 'deleted': 0}
        verified.append(run)
    targets = []
    for run in verified:
        for artifact in github.artifacts(run):
            if not owned_artifact_name(artifact.get('name'), cycle, provider):
                continue
            identity = artifact.get('id')
            if type(identity) is not int or identity < 1:
                raise RuntimeError('Invalid cleanup artifact identity')
            targets.append(identity)
    deleted = 0
    for identity in dict.fromkeys(targets):
        try:
            github.call('DELETE', '/actions/artifacts/' + str(identity))
        except GitHubRejected as error:
            if error.status != 404:
                raise
        deleted += 1
    return {'state': 'cleaned', 'deleted': deleted, 'runs': verified}


def cleanup_orphan_temporaries(stage_directory):
    """Remove only reserved extraction/download temp dirs under the host lock.

    The caller MUST hold pipeline-controller.lock: these names can belong to an
    in-progress extraction in another controller without that singleton lock.
    Generic tmp* paths, inputs, checkpoints and ready payloads are never swept.
    """
    stage = Path(stage_directory)
    if stage.is_symlink() or not stage.is_dir():
        raise ValueError('Cleanup stage must be a real directory')
    parents = [stage]
    queue = stage / 'queue'
    if queue.is_dir() and not queue.is_symlink():
        parents += [path for path in queue.iterdir()
                    if re.fullmatch(r'(?:[0-9]|[1-5][0-9]|60)', path.name)
                    and path.is_dir() and not path.is_symlink()]
    removed = 0
    for parent in parents:
        for candidate in parent.iterdir():
            if (re.fullmatch(r'\.(?:plan-download|extract)-[A-Za-z0-9_-]+', candidate.name)
                    and candidate.is_dir() and not candidate.is_symlink()):
                shutil.rmtree(candidate)
                removed += 1
    return {'removed_temporary_directories': removed}
