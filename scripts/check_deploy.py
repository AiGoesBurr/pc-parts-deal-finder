"""Verify that the running origin started from the current HEAD commit.

Usage:
    python scripts/check_deploy.py --base-url http://127.0.0.1:5000
    python scripts/check_deploy.py --base-url https://pc-parts-an-deals.foo
"""
import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone

import requests


def _parse_started(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _git(repo_dir, *args):
    try:
        output = subprocess.check_output(
            ["git", "-C", str(repo_dir), *args],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return output.strip()


def head_commit_time(repo_dir):
    value = _git(repo_dir, "log", "-1", "--format=%ct")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def head_commit(repo_dir):
    return _git(repo_dir, "rev-parse", "HEAD")


def check_version(version, commit_time=None, head_sha=None):
    """Return a list of deploy problems for a /version response."""
    failures = []
    if not isinstance(version, dict):
        return ["/version response is not a JSON object"]
    started_at = version.get("started_at")
    started = _parse_started(started_at)
    if started is None:
        failures.append("/version response is missing a valid started_at")
    elif commit_time is None:
        failures.append("could not determine the HEAD commit time")
    elif started.timestamp() < float(commit_time):
        failures.append(
            "running process started before the HEAD commit "
            f"({started_at} < {datetime.fromtimestamp(float(commit_time), tz=timezone.utc).isoformat()})"
        )
    commit = str(version.get("commit") or "").strip()
    if not head_sha:
        failures.append("could not determine the HEAD commit")
    elif not commit:
        failures.append("/version response is missing a commit")
    elif not str(head_sha).lower().startswith(commit.lower()):
        failures.append(
            f"running commit {commit} does not match HEAD {str(head_sha)[:12]}"
        )
    return failures


DATA_ONLY_PREFIXES = ("data/", "datasets/", "docs/")


def _only_data_changed_since(repo_dir, running_commit, head_sha):
    running = str(running_commit or "").strip()
    if not running or not head_sha:
        return False
    try:
        subprocess.check_output(
            ["git", "-C", str(repo_dir), "merge-base", "--is-ancestor", running, head_sha],
            stderr=subprocess.DEVNULL, timeout=10,
        )
        changed = subprocess.check_output(
            ["git", "-C", str(repo_dir), "diff", "--name-only", f"{running}..{head_sha}"],
            stderr=subprocess.DEVNULL, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    paths = [line.strip() for line in changed.splitlines() if line.strip()]
    return bool(paths) and all(path.startswith(DATA_ONLY_PREFIXES) for path in paths)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.environ.get("SITE_URL") or "https://pc-parts-an-deals.foo",
    )
    parser.add_argument(
        "--repo-dir",
        default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument(
        "--allow-data-only",
        action="store_true",
        help="Allow running commit to lag HEAD across data/docs-only commits",
    )
    args = parser.parse_args(argv)
    base = args.base_url.rstrip("/")
    try:
        response = requests.get(base + "/version", timeout=args.timeout)
        response.raise_for_status()
        version = response.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"deploy check failed: could not read /version: {exc}")
        return 1
    head_sha = head_commit(args.repo_dir)
    failures = check_version(
        version,
        commit_time=head_commit_time(args.repo_dir),
        head_sha=head_sha,
    )
    if failures and args.allow_data_only:
        running = str(version.get("commit") or "").strip()
        if (len(failures) == 1
                and failures[0].startswith("running commit ")
                and _only_data_changed_since(args.repo_dir, running, head_sha)):
            failures = []
    if failures:
        for failure in failures:
            print(f"deploy check failed: {failure}")
        return 1
    print(
        f"deploy check passed: running commit {version.get('commit')} "
        f"started at {version.get('started_at')}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
