"""Manual host pull, independent of the scheduled game catalog cycle."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from catalog_pipeline.artifact_crypto import transform
from catalog_pipeline.artifact_jobs import digest
from pipeline_artifact_scheduler import ArtifactGitHub, unpack_zip


def completed(github, run, workflow):
    info = github.call("GET", f"/actions/runs/{run}")
    if (info["path"] != f".github/workflows/{workflow}.yml"
            or info["head_branch"] != "main" or info["conclusion"] != "success"):
        raise ValueError("Expected successful main-branch workflow")
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collection", type=int)
    parser.add_argument("export", type=int)
    parser.add_argument("--apply", action="store_true", help="Commit the import (default rolls back)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    private = json.loads((root.parent / "apkpure-catalog/play-history-control-private.json").read_bytes())
    sync = json.loads((root.parent / "steam-catalog/private.json").read_bytes())
    settings = json.loads((root / "pipeline-settings.json").read_bytes())
    github = ArtifactGitHub(private["dispatch_token"], settings["repository"])
    source = completed(github, args.collection, "socials-full-test")
    observed = datetime.fromisoformat(source["created_at"]).astimezone(timezone.utc)
    completed(github, args.export, "socials-channel-export")
    artifacts = [a for a in github.artifacts(args.export)
                 if a["name"] == "socials-youtube-channels" and not a["expired"]]
    if len(artifacts) != 1:
        raise ValueError("Expected one available channel artifact")
    artifact = artifacts[0]
    with TemporaryDirectory(dir=root) as temp:
        folder = Path(temp)
        archive = folder / "export.zip"
        github.download(f"/actions/artifacts/{artifact['id']}/zip", archive)
        if artifact["digest"] != "sha256:" + digest(archive):
            raise ValueError("Unexpected artifact checksum")
        unpack_zip(archive, folder, {"channels.enc"})
        payload = folder / "channels.jsonl.gz"
        transform(folder / "channels.enc", payload, sync["upload_token"],
                  f"socials/channels/{args.export}", decrypt=True)
        subprocess.run(["/usr/local/bin/php", str(root / "social-channel-import.php"),
                        str(payload), str(args.collection), observed.strftime("%Y-%m-%d %H:%M:%S"),
                        "--apply" if args.apply else "--check"], check=True)


if __name__ == "__main__":
    main()
