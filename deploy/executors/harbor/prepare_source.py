"""Pack one pinned Git tree, including the commit needed by platform preflight."""
import argparse
from pathlib import Path
import subprocess


def archive(repo, revision, output, history=False):
    git = ["git", "-C", str(repo)]
    if history:
        entries = subprocess.check_output([*git, "rev-list", "--objects", "--no-object-names", revision])
        objects = sorted(set(entries.splitlines()))
    else:
        tree = subprocess.check_output([*git, "rev-parse", revision + "^{tree}"]).strip()
        entries = subprocess.check_output([*git, "ls-tree", "-r", "-t", "--format=%(objectname)", revision])
        objects = sorted(set(entries.splitlines()) | {revision.encode("ascii"), tree})
    with output.open("wb") as stream:
        subprocess.run(
            [*git, "pack-objects", "--stdout", "--window=0", "--threads=1",
             "--compression=0", "--no-reuse-object", "--no-reuse-delta"],
            input=b"\n".join(objects) + b"\n", stdout=stream, check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("revision")
    parser.add_argument("output", type=Path)
    parser.add_argument("--history", action="store_true", help="include ancestors for pip VCS installation")
    args = parser.parse_args()
    archive(args.repo, args.revision, args.output, args.history)
