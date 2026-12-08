"""Git commit resolution and clean commit-archive extraction (never reads dirty working tree)."""
from __future__ import annotations

import io
import re
import subprocess
import tarfile
from pathlib import Path

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class GitSourceError(RuntimeError):
    """Raised when a Git repository or commit reference cannot be resolved or exported."""


def _run_git(repo_root: Path, *args: str, binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=not binary,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitSourceError(f"git {' '.join(args)} failed: {exc}") from exc


def find_repo_root(start: Path | None = None) -> Path:
    probe = Path(start).expanduser().resolve() if start is not None else Path(__file__).resolve().parents[3]
    done = _run_git(probe, "rev-parse", "--show-toplevel")
    if done.returncode != 0:
        raise GitSourceError(f"not a Git repository: {probe} ({done.stderr.strip()})")
    return Path(done.stdout.strip()).resolve()


def resolve_commit(repo_root: Path, ref: str) -> str:
    cleaned = str(ref or "").strip()
    if not cleaned:
        raise GitSourceError("commit reference must not be empty")
    done = _run_git(repo_root, "rev-parse", "--verify", f"{cleaned}^{{commit}}")
    if done.returncode != 0:
        raise GitSourceError(f"cannot resolve Git commit {cleaned!r} in {repo_root}: {done.stderr.strip()}")
    sha = done.stdout.strip().lower()
    if not _COMMIT_SHA_RE.fullmatch(sha):
        raise GitSourceError(f"unexpected commit SHA {sha!r} for reference {cleaned!r}")
    return sha


def export_commit(repo_root: Path, commit_sha: str, dest_dir: Path) -> Path:
    """Export the exact tree of ``commit_sha`` via ``git archive`` into ``dest_dir``."""
    resolved_sha = resolve_commit(repo_root, commit_sha)
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)

    done = _run_git(repo_root, "archive", "--format=tar", resolved_sha, binary=True)
    if done.returncode != 0:
        err = done.stderr.decode("utf-8", errors="replace").strip()
        raise GitSourceError(f"git archive {resolved_sha} failed: {err}")

    with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            if member.name in ("", ".", "pax_global_header"):
                continue
            member_path = (dest / member.name).resolve()
            if dest not in member_path.parents and member_path != dest:
                raise GitSourceError(f"unsafe path in git archive: {member.name!r}")
            if member.isdir():
                member_path.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                member_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise GitSourceError(f"cannot read archived file {member.name!r}")
                with extracted:
                    member_path.write_bytes(extracted.read())
                member_path.chmod(member.mode & 0o777)
            elif member.issym():
                member_path.parent.mkdir(parents=True, exist_ok=True)
                if member_path.exists() or member_path.is_symlink():
                    member_path.unlink()
                member_path.symlink_to(member.linkname)
    return dest


def read_file_at_commit(repo_root: Path, commit_sha: str, rel_path: str) -> bytes | None:
    """Read a tracked file directly from Git object storage at ``commit_sha`` (read-only)."""
    return read_files_at_commit(repo_root, commit_sha, [rel_path]).get(rel_path)


def read_files_at_commit(repo_root: Path, commit_sha: str, rel_paths: list[str]) -> dict[str, bytes | None]:
    """Batch-read multiple tracked files from ``commit_sha`` via a single ``git cat-file --batch`` call."""
    if not rel_paths:
        return {}
    unique_paths = list(dict.fromkeys(rel_paths))
    stdin_payload = "".join(f"{commit_sha}:{p}\n" for p in unique_paths).encode("utf-8")
    try:
        done = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "--batch"],
            input=stdin_payload,
            capture_output=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitSourceError(f"git cat-file --batch failed: {exc}") from exc
    if done.returncode != 0:
        err = done.stderr.decode("utf-8", errors="replace").strip()
        raise GitSourceError(f"git cat-file --batch exited {done.returncode}: {err}")

    stream = io.BytesIO(done.stdout)
    results: dict[str, bytes | None] = {}
    for rel_path in unique_paths:
        header_line = stream.readline()
        if not header_line:
            results[rel_path] = None
            continue
        header = header_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if header.endswith(" missing") or header.endswith(" ambiguous"):
            results[rel_path] = None
            continue
        parts = header.split()
        if len(parts) < 3:
            results[rel_path] = None
            continue
        obj_type, size = parts[1], int(parts[2])
        body = stream.read(size)
        stream.read(1)  # trailing newline after object body
        results[rel_path] = body if obj_type == "blob" else None
    return results


def is_ancestor(repo_root: Path, older_sha: str, newer_sha: str) -> bool:
    done = _run_git(repo_root, "merge-base", "--is-ancestor", older_sha, newer_sha)
    return done.returncode == 0


def diff_names(repo_root: Path, sha_a: str, sha_b: str) -> list[str]:
    done = _run_git(repo_root, "diff", "--name-only", sha_a, sha_b)
    if done.returncode != 0:
        raise GitSourceError(f"git diff {sha_a}..{sha_b} failed: {done.stderr.strip()}")
    return [line.strip() for line in done.stdout.splitlines() if line.strip()]
