"""Gateway log copy-truncate rotation and >=7-day detailed log archiving (REQ-002).

OpenClaw's ``gateway.log`` is held open by launchd with ``O_APPEND``, so renaming
the live file would leave the gateway writing to the renamed path. Rotation
therefore copies the live file to a private (``0o600``) temporary file, shifts
bounded numbered generations atomically, and only then truncates ``gateway.log``
in place via ``os.truncate(path, 0)``. Because launchd appends, the next write
lands cleanly at offset 0 with no NUL gap.

Detailed daily gateway logs (``openclaw-YYYY-MM-DD.log`` in legacy
``/tmp/openclaw`` and OpenClaw v2026.12.4 ``~/.openclaw/logs``) expire from
their source after roughly two days. This module incrementally archives them
into an owner-only (``0o700``) local directory as ``0o600`` files and retains
them for at least seven days (default 14) to cover the full weekly reporting
window.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import shutil
import stat
import threading
import time
import uuid
from pathlib import Path

from .store import dumps, loads

DEFAULT_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_KEEP_GENERATIONS = 5
DEFAULT_RETAIN_DAYS = 14
MIN_RETAIN_DAYS = 7
DEFAULT_CHECK_INTERVAL_SECONDS = 600
COPY_CHUNK_BYTES = 1024 * 1024

DETAIL_LOG_PATTERN = re.compile(r"^openclaw-(\d{4}-\d{2}-\d{2})\.log$")
ARCHIVED_LOG_PATTERN = re.compile(r"^openclaw-(\d{4}-\d{2}-\d{2})(?:\.[A-Za-z0-9._-]+)?\.log$")

META_LAST = "gateway_logs_last"
META_STATUS = "gateway_logs_status"


def default_config(home=None) -> dict:
    """Return the default configuration for gateway log rotation and archiving."""
    base = Path.home() if home is None else Path(home)
    return {
        "gateway_log": str(base / "Library/Logs/openclaw/gateway.log"),
        "max_bytes": DEFAULT_MAX_BYTES,
        "keep_generations": DEFAULT_KEEP_GENERATIONS,
        "detail_sources": [
            "/tmp/openclaw",
            str(base / ".openclaw/logs"),
        ],
        "archive_dir": str(base / ".local/share/butler-core/gateway-logs"),
        "retain_days": DEFAULT_RETAIN_DAYS,
        "check_interval_seconds": DEFAULT_CHECK_INTERVAL_SECONDS,
    }


def _merge_config(raw: dict | None) -> dict:
    merged = default_config()
    if raw:
        for key, value in raw.items():
            if value is not None:
                merged[key] = value
    return merged


def _today(now=None) -> dt.date:
    if now is None:
        return dt.datetime.now(dt.timezone.utc).date()
    if isinstance(now, dt.datetime):
        return now.date()
    if isinstance(now, dt.date):
        return now
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return dt.datetime.fromtimestamp(now, dt.timezone.utc).date()
    raise TypeError(f"unsupported now value: {now!r}")


def _copy_fd_to_private(src_fd: int, dst: Path, *, exclusive: bool = False) -> int:
    """Copy bytes from an already-open ``src_fd`` into ``dst`` created with mode 0o600.

    Does NOT close ``src_fd``. Returns the number of bytes written.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dst_flags = os.O_WRONLY | os.O_CREAT | nofollow | (os.O_EXCL if exclusive else os.O_TRUNC)
    dst_fd = os.open(dst, dst_flags, 0o600)
    try:
        os.fchmod(dst_fd, 0o600)
    except BaseException:
        os.close(dst_fd)
        raise

    try:
        dst_file = os.fdopen(dst_fd, "wb")
    except BaseException:
        os.close(dst_fd)
        raise

    with dst_file:
        os.lseek(src_fd, 0, os.SEEK_SET)
        dup_fd = os.dup(src_fd)
        try:
            src_file = os.fdopen(dup_fd, "rb")
        except BaseException:
            os.close(dup_fd)
            raise
        with src_file:
            shutil.copyfileobj(src_file, dst_file, length=COPY_CHUNK_BYTES)
        dst_file.flush()
        os.fsync(dst_file.fileno())
        return os.fstat(dst_file.fileno()).st_size


def _copy_to_private(src: Path, dst: Path, *, exclusive: bool = False) -> tuple[int, os.stat_result]:
    """Copy a regular non-symlink file to ``dst`` with mode 0o600 from creation."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    src_fd = os.open(src, os.O_RDONLY | nofollow)
    try:
        src_st = os.fstat(src_fd)
        if not stat.S_ISREG(src_st.st_mode):
            raise ValueError(f"not a regular file: {src}")
        copied = _copy_fd_to_private(src_fd, dst, exclusive=exclusive)
    finally:
        os.close(src_fd)
    return copied, src_st


def _generation_entries(path: Path) -> list[tuple[int, Path]]:
    """Return existing ``<name>.<n>`` generation paths sorted numerically by ``n``."""
    parent = path.parent
    if not parent.is_dir():
        return []
    pattern = re.compile(rf"^{re.escape(path.name)}\.([1-9]\d*)$")
    found: list[tuple[int, Path]] = []
    for entry in parent.iterdir():
        match = pattern.fullmatch(entry.name)
        if match:
            found.append((int(match.group(1)), entry))
    found.sort(key=lambda item: item[0])
    return found


def _remove_surplus_generations(path: Path, keep_generations: int) -> None:
    for number, entry in _generation_entries(path):
        if number > keep_generations and not entry.is_dir():
            entry.unlink(missing_ok=True)


def rotate_gateway_log(
    path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    keep_generations: int = DEFAULT_KEEP_GENERATIONS,
) -> dict:
    """Copy-truncate ``gateway.log`` when it exceeds ``max_bytes``.

    Refuses symlinks, creates rotated files with mode ``0o600`` from the start,
    shifts generations ``keep_generations .. 2`` atomically, removes any surplus
    generations ``> keep_generations``, and only truncates the live log after
    generation ``.1`` is atomically in place.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    if isinstance(keep_generations, bool) or not isinstance(keep_generations, int) or keep_generations < 1:
        raise ValueError("keep_generations must be an integer >= 1")

    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"refusing to rotate symlink: {target}")
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return {"rotated": False, "bytes": 0}
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"refusing to rotate symlink: {target}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"refusing to rotate non-regular file: {target}")

    size = st.st_size
    if size <= max_bytes:
        return {"rotated": False, "bytes": size}

    generation = lambda n: target.with_name(f"{target.name}.{n}")
    partial = target.with_name(f"{target.name}.partial")
    if partial.is_symlink():
        raise ValueError(f"refusing to write through symlink partial path: {partial}")

    try:
        rotated_bytes, _ = _copy_to_private(target, partial)
        for n in range(keep_generations, 1, -1):
            older = generation(n - 1)
            if older.is_symlink():
                raise ValueError(f"refusing to rotate symlink generation: {older}")
            if older.exists():
                newer = generation(n)
                os.replace(older, newer)
                os.chmod(newer, 0o600)
        _remove_surplus_generations(target, keep_generations)
        os.replace(partial, generation(1))
    except BaseException:
        partial.unlink(missing_ok=True)
        raise

    os.truncate(target, 0)
    count = sum(
        1
        for n in range(1, keep_generations + 1)
        if not generation(n).is_symlink() and generation(n).is_file()
    )
    return {"rotated": True, "rotated_bytes": rotated_bytes, "generations": count}


def _clean_tag(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", text.strip().lstrip(".")).strip("-_").lower()
    return cleaned[:24] or "src"


def _base_source_tag(source: Path) -> str:
    parts = source.parts
    if len(parts) >= 2 and parts[-2] == "tmp" and parts[-1] == "openclaw":
        return "tmp"
    if len(parts) >= 2 and parts[-2] == ".openclaw" and parts[-1] == "logs":
        return "openclaw"
    name = _clean_tag(source.name)
    if name in {"log", "logs", "openclaw"} and source.parent.name:
        parent = _clean_tag(source.parent.name)
        if parent and parent != name:
            return f"{parent}-{name}"[:32]
    return name


def _prepare_sources(sources, errors: list[str]) -> list[tuple[Path, str]]:
    if isinstance(sources, (str, os.PathLike)):
        raw_items = [Path(sources)]
    else:
        raw_items = [Path(item) for item in sources]

    unique: list[tuple[Path, Path, str]] = []
    seen: set[Path] = set()
    for raw in raw_items:
        if raw.is_symlink():
            continue
        norm = raw.resolve(strict=False)
        if norm in seen:
            continue
        seen.add(norm)
        unique.append((raw, norm, _base_source_tag(raw)))

    tag_counts: dict[str, int] = {}
    for _, _, base in unique:
        tag_counts[base] = tag_counts.get(base, 0) + 1

    active: list[tuple[Path, str]] = []
    for raw, norm, base in unique:
        if tag_counts[base] > 1:
            suffix = hashlib.sha256(str(norm).encode("utf-8")).hexdigest()[:8]
            tag = f"{base}-{suffix}"
        else:
            tag = base
        try:
            st = os.lstat(raw)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{raw}: {exc}")
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            resolved = raw.resolve(strict=True)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{raw}: {exc}")
            continue
        active.append((resolved, tag))
    return active


def _next_prev_path(archive_dir: Path, date_str: str, tag: str) -> Path:
    candidate = archive_dir / f"openclaw-{date_str}.{tag}.prev.log"
    if not candidate.exists() and not candidate.is_symlink():
        return candidate
    idx = 2
    while True:
        candidate = archive_dir / f"openclaw-{date_str}.{tag}.prev.{idx}.log"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        idx += 1


def _archive_one_file(
    src: Path,
    dest: Path,
    archive_dir: Path,
    date_str: str,
    tag: str,
) -> str:
    """Archive ``src`` into ``dest`` atomically with mode 0o600.

    Returns ``"archived"`` or ``"unchanged"``.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    src_fd = os.open(src, os.O_RDONLY | nofollow)
    try:
        src_st = os.fstat(src_fd)
        if not stat.S_ISREG(src_st.st_mode):
            raise ValueError(f"not a regular file: {src}")

        preserve_existing = False
        if dest.is_symlink():
            raise ValueError(f"refusing symlink archive target: {dest}")
        try:
            dst_st = os.lstat(dest)
        except FileNotFoundError:
            dst_st = None

        if dst_st is not None:
            if stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISREG(dst_st.st_mode):
                raise ValueError(f"archive target is not a regular file: {dest}")
            if stat.S_IMODE(dst_st.st_mode) != 0o600:
                os.chmod(dest, 0o600)
            if src_st.st_size == dst_st.st_size and src_st.st_mtime_ns == dst_st.st_mtime_ns:
                return "unchanged"
            if src_st.st_size == 0 and dst_st.st_size > 0:
                # Never overwrite a populated archive with a truncated empty file.
                return "unchanged"
            if src_st.st_size < dst_st.st_size:
                if src_st.st_mtime_ns < dst_st.st_mtime_ns:
                    return "unchanged"
                # Source shrank with a newer/same timestamp: preserve the larger copy first.
                preserve_existing = True

        tmp_path = archive_dir / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            _copy_fd_to_private(src_fd, tmp_path, exclusive=True)
            os.utime(tmp_path, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
            if preserve_existing:
                prev_path = _next_prev_path(archive_dir, date_str, tag)
                try:
                    os.link(dest, prev_path)
                except OSError:
                    os.replace(dest, prev_path)
                os.chmod(prev_path, 0o600)
            os.replace(tmp_path, dest)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return "archived"
    finally:
        os.close(src_fd)


def archive_detailed_logs(
    sources,
    archive_dir,
    *,
    retain_days: int = DEFAULT_RETAIN_DAYS,
    now=None,
) -> dict:
    """Incrementally archive daily OpenClaw logs and prune entries older than ``retain_days``.

    Enforces ``retain_days >= 7`` so archived logs always cover at least a full
    seven-day reporting window, keeps ``archive_dir`` at mode ``0o700``, and
    keeps every archived log file at mode ``0o600``.
    """
    if isinstance(retain_days, bool) or not isinstance(retain_days, int) or retain_days < MIN_RETAIN_DAYS:
        raise ValueError(f"retain_days must be an integer >= {MIN_RETAIN_DAYS}")

    today = _today(now)
    archive_path = Path(archive_dir)
    if archive_path.is_symlink():
        raise ValueError(f"archive_dir must not be a symlink: {archive_path}")
    archive_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(archive_path, 0o700)

    archived: list[str] = []
    unchanged = 0
    pruned: list[str] = []
    errors: list[str] = []

    for resolved_source, tag in _prepare_sources(sources, errors):
        try:
            entries = sorted(resolved_source.iterdir())
        except OSError as exc:
            errors.append(f"{resolved_source}: {exc}")
            continue

        for entry in entries:
            match = DETAIL_LOG_PATTERN.fullmatch(entry.name)
            if not match:
                continue
            date_str = match.group(1)
            try:
                file_date = dt.date.fromisoformat(date_str)
            except ValueError:
                continue

            if entry.is_symlink():
                continue
            try:
                resolved_entry = entry.resolve(strict=True)
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"{entry}: {exc}")
                continue
            if not resolved_entry.is_relative_to(resolved_source) or resolved_entry.parent != resolved_source:
                continue

            try:
                lstat_res = os.lstat(entry)
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"{entry}: {exc}")
                continue
            if stat.S_ISLNK(lstat_res.st_mode) or not stat.S_ISREG(lstat_res.st_mode):
                continue

            if (today - file_date).days > retain_days:
                continue

            dest = archive_path / f"openclaw-{date_str}.{tag}.log"
            try:
                outcome = _archive_one_file(entry, dest, archive_path, date_str, tag)
            except (OSError, ValueError) as exc:
                errors.append(f"{entry}: {exc}")
                continue

            if outcome == "archived":
                archived.append(dest.name)
            else:
                unchanged += 1

    retained_count = 0
    coverage_set: set[str] = set()
    for entry in sorted(archive_path.iterdir()):
        if entry.is_symlink():
            continue
        match = ARCHIVED_LOG_PATTERN.fullmatch(entry.name)
        if not match:
            continue
        date_str = match.group(1)
        try:
            file_date = dt.date.fromisoformat(date_str)
        except ValueError:
            continue
        try:
            st = os.lstat(entry)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{entry}: {exc}")
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue

        if (today - file_date).days > retain_days:
            try:
                entry.unlink()
                pruned.append(entry.name)
            except OSError as exc:
                errors.append(f"{entry}: {exc}")
            continue

        try:
            if stat.S_IMODE(st.st_mode) != 0o600:
                os.chmod(entry, 0o600)
        except OSError as exc:
            errors.append(f"{entry}: {exc}")
        retained_count += 1
        coverage_set.add(date_str)

    return {
        "archived": archived,
        "unchanged": unchanged,
        "pruned": pruned,
        "retained_count": retained_count,
        "coverage_days": sorted(coverage_set),
        "errors": errors,
    }


class GatewayLogManager:
    """Periodic coordinator for gateway.log rotation and detailed log archiving."""

    def __init__(self, store, diagnostics, config_provider, *, clock=time.time):
        self.store = store
        self.diagnostics = diagnostics
        self.config_provider = config_provider
        self.clock = clock
        self._lock = threading.RLock()

    def _record(self, kind: str, detail: dict) -> None:
        if self.diagnostics is not None:
            self.diagnostics.record(kind, detail)

    def _read_config(self) -> tuple[bool, dict]:
        enabled, raw = self.config_provider()
        return bool(enabled), _merge_config(raw)

    def run(self) -> dict:
        """Run both gateway.log rotation and detailed log archiving."""
        with self._lock:
            now = float(self.clock())
            _, cfg = self._read_config()
            errors: list[str] = []

            try:
                rotation = rotate_gateway_log(
                    cfg["gateway_log"],
                    max_bytes=cfg["max_bytes"],
                    keep_generations=cfg["keep_generations"],
                )
                if rotation.get("rotated"):
                    self._record(
                        "gateway_logs.rotated",
                        {
                            "path": str(cfg["gateway_log"]),
                            "rotated_bytes": rotation["rotated_bytes"],
                            "generations": rotation["generations"],
                        },
                    )
            except Exception as exc:
                errors.append(f"rotate: {exc}")
                rotation = {"rotated": False, "error": str(exc)}
                self._record(
                    "gateway_logs.error",
                    {
                        "stage": "rotate",
                        "path": str(cfg["gateway_log"]),
                        "error": str(exc),
                    },
                )

            try:
                archive = archive_detailed_logs(
                    cfg["detail_sources"],
                    cfg["archive_dir"],
                    retain_days=cfg["retain_days"],
                    now=now,
                )
                if archive.get("archived") or archive.get("pruned"):
                    self._record(
                        "gateway_logs.archived",
                        {
                            "archived_count": len(archive["archived"]),
                            "pruned_count": len(archive["pruned"]),
                            "retained_count": archive["retained_count"],
                            "coverage_days": len(archive["coverage_days"]),
                            "archived": archive["archived"],
                            "pruned": archive["pruned"],
                        },
                    )
                for err in archive.get("errors", []):
                    errors.append(f"archive: {err}")
                    self._record(
                        "gateway_logs.error",
                        {"stage": "archive", "error": str(err)},
                    )
            except Exception as exc:
                errors.append(f"archive: {exc}")
                archive = {
                    "archived": [],
                    "unchanged": 0,
                    "pruned": [],
                    "retained_count": 0,
                    "coverage_days": [],
                    "errors": [str(exc)],
                }
                self._record(
                    "gateway_logs.error",
                    {
                        "stage": "archive",
                        "archive_dir": str(cfg["archive_dir"]),
                        "error": str(exc),
                    },
                )

            result = {
                "at": now,
                "rotation": rotation,
                "archive": archive,
                "errors": errors,
                "ok": not errors,
            }
            self.store.set_meta(META_LAST, now)
            self.store.set_meta(META_STATUS, dumps(result))
            return result

    def maybe_run(self) -> dict | None:
        """Run if enabled and ``check_interval_seconds`` has elapsed since the last run."""
        with self._lock:
            enabled, cfg = self._read_config()
            if not enabled:
                return None
            interval = cfg["check_interval_seconds"]
            last_raw = self.store.meta(META_LAST)
            if last_raw is not None:
                try:
                    last_run = float(last_raw)
                except (TypeError, ValueError):
                    last_run = None
                if last_run is not None and (float(self.clock()) - last_run) < interval:
                    return None
            return self.run()

    def status(self) -> dict:
        """Return current gateway.log state, archive directory mode, retained files, and coverage."""
        enabled, cfg = self._read_config()
        gw_path = Path(cfg["gateway_log"])
        gw_is_symlink = gw_path.is_symlink()
        gw_exists = False
        gw_bytes = 0
        if not gw_is_symlink:
            try:
                st = os.lstat(gw_path)
                if stat.S_ISREG(st.st_mode):
                    gw_exists = True
                    gw_bytes = st.st_size
            except OSError:
                pass

        gen_files: list[dict] = []
        for number, entry in _generation_entries(gw_path):
            if entry.is_symlink():
                continue
            try:
                st = os.lstat(entry)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                gen_files.append({
                    "generation": number,
                    "name": entry.name,
                    "bytes": st.st_size,
                    "mode": oct(stat.S_IMODE(st.st_mode)),
                })

        archive_path = Path(cfg["archive_dir"])
        archive_mode: str | None = None
        retained_files: list[str] = []
        coverage_set: set[str] = set()
        if not archive_path.is_symlink():
            try:
                arc_st = os.lstat(archive_path)
                if stat.S_ISDIR(arc_st.st_mode):
                    archive_mode = oct(stat.S_IMODE(arc_st.st_mode))
                    for entry in sorted(archive_path.iterdir()):
                        if entry.is_symlink():
                            continue
                        match = ARCHIVED_LOG_PATTERN.fullmatch(entry.name)
                        if not match:
                            continue
                        try:
                            dt.date.fromisoformat(match.group(1))
                            est = os.lstat(entry)
                        except (ValueError, OSError):
                            continue
                        if stat.S_ISREG(est.st_mode):
                            retained_files.append(entry.name)
                            coverage_set.add(match.group(1))
            except OSError:
                pass

        last_raw = self.store.meta(META_LAST)
        last_run = None if last_raw is None else float(last_raw)
        last_status = loads(self.store.meta(META_STATUS))

        return {
            "enabled": enabled,
            "gateway_log": {
                "path": str(gw_path),
                "exists": gw_exists,
                "is_symlink": gw_is_symlink,
                "bytes": gw_bytes,
                "max_bytes": cfg["max_bytes"],
                "keep_generations": cfg["keep_generations"],
                "generations": len(gen_files),
                "generation_files": gen_files,
            },
            "archive_dir": str(archive_path),
            "archive_dir_mode": archive_mode,
            "retain_days": cfg["retain_days"],
            "retained_files": retained_files,
            "retained_count": len(retained_files),
            "coverage_days": sorted(coverage_set),
            "last_run": last_run,
            "last_status": last_status,
        }


__all__ = [
    "ARCHIVED_LOG_PATTERN",
    "DEFAULT_CHECK_INTERVAL_SECONDS",
    "DEFAULT_KEEP_GENERATIONS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_RETAIN_DAYS",
    "DETAIL_LOG_PATTERN",
    "GatewayLogManager",
    "MIN_RETAIN_DAYS",
    "archive_detailed_logs",
    "default_config",
    "rotate_gateway_log",
]
