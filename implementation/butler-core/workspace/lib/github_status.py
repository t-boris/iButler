"""GitHub status snapshots for Butler-managed project manifests."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

from lib import manifests


@dataclass
class RepoSnapshot:
    project_id: str
    repo: str
    open_issues: int
    open_prs: int
    failing_ci_runs: int
    last_commit_date: Optional[str]
    default_branch: str
    behind_main: int


def _gh(args: list[str]) -> dict | list:
    if not shutil.which("gh"):
        raise RuntimeError("`gh` CLI not on PATH")
    proc = subprocess.run(["gh", *args, "--jq", "."], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"gh failed: {' '.join(args)}\n{proc.stderr}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def snapshot(project_id: str) -> RepoSnapshot:
    m = manifests.load(project_id)
    repo = (m.get("github") or {}).get("repo")
    if not repo:
        raise ValueError(f"project {project_id} has no github.repo configured")
    default = (m.get("github") or {}).get("default_branch", "main")

    issue_search = _gh(["api", f"search/issues?q=repo:{repo}+is:issue+is:open&per_page=1"])
    pr_search = _gh(["api", f"search/issues?q=repo:{repo}+is:pr+is:open&per_page=1"])
    commits = _gh(["api", f"repos/{repo}/commits?per_page=1"])
    runs = _gh(["api", f"repos/{repo}/actions/runs?per_page=10"])

    last_date = None
    if isinstance(commits, list) and commits:
        last_date = commits[0]["commit"]["committer"]["date"][:10]

    failing = 0
    if isinstance(runs, dict):
        for r in runs.get("workflow_runs", []):
            if r.get("conclusion") in ("failure", "timed_out"):
                failing += 1

    return RepoSnapshot(
        project_id=project_id,
        repo=repo,
        open_issues=issue_search.get("total_count", 0) if isinstance(issue_search, dict) else 0,
        open_prs=pr_search.get("total_count", 0) if isinstance(pr_search, dict) else 0,
        failing_ci_runs=failing,
        last_commit_date=last_date,
        default_branch=default,
        behind_main=0,
    )


def all_snapshots() -> list[RepoSnapshot]:
    out = []
    for pid, m in manifests.load_all().items():
        if not (m.get("github") or {}).get("repo"):
            continue
        try:
            out.append(snapshot(pid))
        except Exception as e:
            sys.stderr.write(f"WARN: {pid}: {e}\n")
    return out


def render_status(snaps: list[RepoSnapshot]) -> str:
    if not snaps:
        return "(no GitHub-backed projects configured)"
    lines = [
        f"{'project':<24}  {'iss':>4}  {'pr':>4}  {'ci-fail':>7}  last-commit",
        "-" * 70,
    ]
    for s in snaps:
        lines.append(
            f"{s.project_id:<24}  {s.open_issues:>4}  {s.open_prs:>4}  "
            f"{s.failing_ci_runs:>7}  {s.last_commit_date or '?'}"
        )
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if argv and argv[0] == "all":
        print(render_status(all_snapshots()))
        return 0
    if argv:
        print(json.dumps(snapshot(argv[0]).__dict__, indent=2))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
