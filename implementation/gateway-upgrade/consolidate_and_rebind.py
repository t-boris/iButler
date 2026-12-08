#!/usr/bin/env python3
"""Consolidate OpenClaw to a single installation, rebind symlinks, sync tools, and manage the gateway wrapper.

Checks / applies:
1. Single OpenClaw installation (no duplicate binaries under NVM or standard bin dirs outside --openclaw-root)
2. Plugin skill symlinks (browser-automation and acp-router) pointing to valid SKILL.md targets
3. butler-core-bridge node_modules/openclaw symlink pointing to --openclaw-root (when bridge exists)
4. Synced whatsapp-ingest tools inside <openclaw-dir>/tools/whatsapp-ingest/
5. Durable executable <openclaw-dir>/wrappers/gateway-preflight-wrapper.sh (0700) for --wrapper
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
import tempfile
from typing import Any


HERE = Path(__file__).resolve().parent
DEFAULT_OPENCLAW_ROOT = Path("/opt/homebrew/lib/node_modules/openclaw")
DEFAULT_WHATSAPP_INGEST_SRC = HERE.parent / "whatsapp-ingest"

WHATSAPP_INGEST_FILES: tuple[str, ...] = (
    "install.py",
    "preflight.py",
    "lib/ingest-only.mjs",
    "lib/write-inbox.py",
)

_SUPPORTED_NVM_RE = re.compile(r"^v(24|26)\.(\d+)\.(\d+)$")
_MAX_RUNTIME_BYTES = 65536


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _normalize_node_exe(raw: Any) -> Path | None:
    if not isinstance(raw, (str, Path)):
        return None
    text = str(raw).strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        return None
    if path.name == "node" or path.is_file():
        return path
    return path / "node"


def _parse_supported_nvm_version(name: str) -> tuple[int, int, int] | None:
    match = _SUPPORTED_NVM_RE.fullmatch(name)
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if major == 24 and minor >= 16:
        return (major, minor, patch)
    if major == 26 and minor >= 1:
        return (major, minor, patch)
    return None


def _path_looks_supported_node(node_exe: Path) -> bool:
    for part in node_exe.parts:
        if _parse_supported_nvm_version(part) is not None:
            return True
    return False


def resolve_upgrade_node_bin(
    *,
    node_bin: Path | None = None,
    nvm_root: Path | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the Node 24.16+ / 26.1+ executable for OpenClaw v2026.12.4."""
    base_home = home.expanduser() if home is not None else Path.home()
    resolved_nvm = nvm_root.expanduser() if nvm_root is not None else (base_home / ".nvm" / "versions" / "node")

    if node_bin is not None:
        explicit = _normalize_node_exe(node_bin)
        if explicit is None:
            raise ValueError(f"--node-bin must be an absolute path: {node_bin}")
        return explicit

    env_override = _normalize_node_exe(os.environ.get("BUTLER_NODE_BIN"))
    if env_override is not None and _is_executable(env_override):
        return env_override

    # Check runtime.json if it already points to a supported 24.16+ / 26.1+ Node.
    cfg_override = os.environ.get("BUTLER_RUNTIME_CONFIG", "").strip()
    runtime_path = Path(cfg_override).expanduser() if cfg_override else (base_home / ".local/share/butler-core/runtime.json")
    runtime_candidate: Path | None = None
    try:
        if not runtime_path.is_symlink() and runtime_path.is_file() and runtime_path.stat().st_size <= _MAX_RUNTIME_BYTES:
            data = json.loads(runtime_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cand = _normalize_node_exe(data.get("node_bin"))
                if cand is not None and _is_executable(cand):
                    runtime_candidate = cand
                    if _path_looks_supported_node(cand):
                        return cand
    except (OSError, ValueError):
        pass

    # Prefer NVM Node 24.x (>=24.16.0) first, then NVM Node 26.x (>=26.1.0).
    v24: list[tuple[tuple[int, int, int], Path]] = []
    v26: list[tuple[tuple[int, int, int], Path]] = []
    if resolved_nvm.is_dir():
        for entry in resolved_nvm.iterdir():
            ver = _parse_supported_nvm_version(entry.name)
            candidate = entry / "bin" / "node"
            if ver is not None and _is_executable(candidate):
                if ver[0] == 24:
                    v24.append((ver, candidate))
                else:
                    v26.append((ver, candidate))
    if v24:
        v24.sort(key=lambda item: item[0], reverse=True)
        return v24[0][1]
    if v26:
        v26.sort(key=lambda item: item[0], reverse=True)
        return v26[0][1]

    if runtime_candidate is not None:
        return runtime_candidate

    located = shutil.which("node")
    if located:
        return Path(located)

    for fallback in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
        if _is_executable(fallback):
            return fallback

    raise ValueError("Unable to resolve a Node executable (pass --node-bin or install NVM Node 24.16+)")


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def find_duplicate_openclaw_installs(
    *,
    openclaw_root: Path,
    nvm_root: Path,
    scan_bin_dirs: list[Path] | None = None,
) -> dict[str, list[Path]]:
    """Return duplicate openclaw binaries/packages outside openclaw_root."""
    canonical = openclaw_root.resolve()
    nvm_bins: list[Path] = []
    nvm_pkgs: list[Path] = []
    other_bins: list[Path] = []

    if nvm_root.is_dir():
        for entry in sorted(nvm_root.iterdir()):
            if not entry.is_dir():
                continue
            bin_path = entry / "bin" / "openclaw"
            if bin_path.exists() or bin_path.is_symlink():
                if not _is_within(bin_path, canonical):
                    nvm_bins.append(bin_path)
            pkg_path = entry / "lib" / "node_modules" / "openclaw"
            if pkg_path.exists() or pkg_path.is_symlink():
                if pkg_path.resolve() != canonical:
                    nvm_pkgs.append(pkg_path)

    bin_dirs = scan_bin_dirs if scan_bin_dirs is not None else [
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path.home() / ".local" / "bin",
    ]
    seen_other: set[Path] = set()
    for bin_dir in bin_dirs:
        candidate = bin_dir / "openclaw"
        if candidate in seen_other:
            continue
        seen_other.add(candidate)
        if candidate.exists() or candidate.is_symlink():
            if not _is_within(candidate, canonical):
                other_bins.append(candidate)

    return {
        "nvm_bins": nvm_bins,
        "nvm_pkgs": nvm_pkgs,
        "other_bins": other_bins,
    }


def check_single_installation(
    *,
    openclaw_root: Path,
    nvm_root: Path,
    scan_bin_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    if not (openclaw_root / "package.json").is_file():
        return {
            "name": "single_openclaw_installation",
            "passed": False,
            "detail": f"canonical openclaw_root missing package.json: {openclaw_root}",
            "duplicates": [],
        }
    dups = find_duplicate_openclaw_installs(
        openclaw_root=openclaw_root,
        nvm_root=nvm_root,
        scan_bin_dirs=scan_bin_dirs,
    )
    all_dups = [str(p) for p in (*dups["nvm_bins"], *dups["nvm_pkgs"], *dups["other_bins"])]
    return {
        "name": "single_openclaw_installation",
        "passed": len(all_dups) == 0,
        "detail": (
            f"single installation at {openclaw_root.resolve()}"
            if not all_dups
            else f"duplicate openclaw installations found: {', '.join(all_dups)}"
        ),
        "duplicates": all_dups,
    }


def remove_nvm_duplicates(
    *,
    openclaw_root: Path,
    nvm_root: Path,
) -> list[str]:
    """Remove duplicate openclaw binaries and packages strictly inside nvm_root."""
    canonical = openclaw_root.resolve()
    nvm_resolved = nvm_root.resolve()
    dups = find_duplicate_openclaw_installs(
        openclaw_root=openclaw_root,
        nvm_root=nvm_root,
        scan_bin_dirs=[],
    )
    removed: list[str] = []
    for bin_path in dups["nvm_bins"]:
        if _is_within(bin_path.parent, nvm_resolved):
            bin_path.unlink()
            removed.append(str(bin_path))
    for pkg_path in dups["nvm_pkgs"]:
        if _is_within(pkg_path.parent, nvm_resolved) and pkg_path.resolve() != canonical:
            if pkg_path.is_symlink() or pkg_path.is_file():
                pkg_path.unlink()
            elif pkg_path.is_dir():
                shutil.rmtree(pkg_path)
            removed.append(str(pkg_path))
    return removed


def expected_plugin_skill_targets(openclaw_dir: Path, openclaw_root: Path) -> dict[str, Path]:
    return {
        "browser-automation": openclaw_root / "dist" / "extensions" / "browser" / "skills" / "browser-automation",
        "acp-router": openclaw_dir / "npm" / "node_modules" / "@openclaw" / "acpx" / "skills" / "acp-router",
    }


def _rebind_symlink(link_path: Path, target: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if link_path.exists() and not link_path.is_symlink():
        raise ValueError(f"Refusing to overwrite non-symlink path: {link_path}")
    tmp_link = link_path.with_name(f".{link_path.name}.rebind.tmp.{os.getpid()}")
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(target), str(tmp_link))
    os.replace(tmp_link, link_path)


def _is_valid_acp_router_generation_target(openclaw_dir: Path, resolved: Path) -> bool:
    """OpenClaw 2026.12+ manages external plugin generations under ~/.openclaw/npm/projects/."""
    projects_root = (openclaw_dir / "npm" / "projects").resolve()
    return (
        _is_within(resolved, projects_root)
        and resolved.parts[-4:] == ("@openclaw", "acpx", "skills", "acp-router")
        and (resolved / "SKILL.md").is_file()
    )


def check_plugin_skills(openclaw_dir: Path, openclaw_root: Path) -> dict[str, Any]:
    skills_dir = openclaw_dir / "plugin-skills"
    targets = expected_plugin_skill_targets(openclaw_dir, openclaw_root)
    problems: list[str] = []
    bound: dict[str, str] = {}
    for name, expected_target in targets.items():
        link = skills_dir / name
        skill_md = expected_target / "SKILL.md"
        if not link.is_symlink():
            problems.append(f"{name}: symlink missing at {link}")
            continue
        resolved = link.resolve()
        if name == "acp-router" and _is_valid_acp_router_generation_target(openclaw_dir, resolved):
            bound[name] = str(resolved)
            continue
        if not expected_target.is_dir() or not skill_md.is_file():
            problems.append(f"{name}: target missing SKILL.md ({expected_target})")
            continue
        if resolved != expected_target.resolve():
            problems.append(f"{name}: points to {resolved}, expected {expected_target.resolve()}")
            continue
        bound[name] = str(resolved)

    return {
        "name": "plugin_skills_rebound",
        "passed": len(problems) == 0,
        "detail": (
            f"rebound {', '.join(sorted(bound))}"
            if not problems
            else "; ".join(problems)
        ),
        "bindings": bound,
    }


def apply_plugin_skills(openclaw_dir: Path, openclaw_root: Path) -> dict[str, Any]:
    skills_dir = openclaw_dir / "plugin-skills"
    skills_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    targets = expected_plugin_skill_targets(openclaw_dir, openclaw_root)
    for name, expected_target in targets.items():
        if not expected_target.is_dir() or not (expected_target / "SKILL.md").is_file():
            continue
        _rebind_symlink(skills_dir / name, expected_target.resolve())
    return check_plugin_skills(openclaw_dir, openclaw_root)


def check_bridge_rebind(bridge_dir: Path, openclaw_root: Path) -> dict[str, Any]:
    if not bridge_dir.is_dir():
        return {
            "name": "bridge_openclaw_rebound",
            "passed": True,
            "detail": f"skipped (bridge directory absent: {bridge_dir})",
        }
    link = bridge_dir / "node_modules" / "openclaw"
    if not link.is_symlink():
        return {
            "name": "bridge_openclaw_rebound",
            "passed": False,
            "detail": f"symlink missing at {link}",
        }
    if link.resolve() != openclaw_root.resolve():
        return {
            "name": "bridge_openclaw_rebound",
            "passed": False,
            "detail": f"points to {link.resolve()}, expected {openclaw_root.resolve()}",
        }
    return {
        "name": "bridge_openclaw_rebound",
        "passed": True,
        "detail": f"{link} -> {openclaw_root.resolve()}",
    }


def apply_bridge_rebind(bridge_dir: Path, openclaw_root: Path) -> dict[str, Any]:
    if not bridge_dir.is_dir():
        return check_bridge_rebind(bridge_dir, openclaw_root)
    link = bridge_dir / "node_modules" / "openclaw"
    _rebind_symlink(link, openclaw_root.resolve())
    return check_bridge_rebind(bridge_dir, openclaw_root)


def check_whatsapp_ingest_sync(openclaw_dir: Path, whatsapp_ingest_src: Path) -> dict[str, Any]:
    dest_root = openclaw_dir / "tools" / "whatsapp-ingest"
    problems: list[str] = []
    for rel in WHATSAPP_INGEST_FILES:
        src = whatsapp_ingest_src / rel
        dest = dest_root / rel
        if not src.is_file():
            problems.append(f"source missing: {src}")
            continue
        if not dest.is_file():
            problems.append(f"dest missing: {dest}")
            continue
        if src.read_bytes() != dest.read_bytes():
            problems.append(f"out of sync: {rel}")
    return {
        "name": "whatsapp_ingest_synced",
        "passed": len(problems) == 0,
        "detail": f"all {len(WHATSAPP_INGEST_FILES)} files synced at {dest_root}" if not problems else "; ".join(problems),
    }


def apply_whatsapp_ingest_sync(openclaw_dir: Path, whatsapp_ingest_src: Path) -> dict[str, Any]:
    dest_root = openclaw_dir / "tools" / "whatsapp-ingest"
    for rel in WHATSAPP_INGEST_FILES:
        src = whatsapp_ingest_src / rel
        if not src.is_file():
            continue
        dest = dest_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IMODE(src.stat().st_mode)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(src.read_bytes())
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, dest)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return check_whatsapp_ingest_sync(openclaw_dir, whatsapp_ingest_src)


def render_gateway_wrapper(
    *,
    openclaw_dir: Path,
    openclaw_root: Path,
    node_bin: Path,
) -> str:
    preflight = openclaw_dir / "tools" / "whatsapp-ingest" / "preflight.py"
    node_bin_dir = node_bin.parent
    entrypoint = openclaw_root / "dist" / "index.js"
    return (
        "#!/bin/sh\n"
        "# Managed by implementation/gateway-upgrade/consolidate_and_rebind.py\n"
        "# Register with: openclaw gateway install --wrapper <this-file>\n"
        "set -eu\n"
        f"PREFLIGHT_SCRIPT={shlex.quote(str(preflight))}\n"
        'if [ -x /opt/miniconda3/bin/python3 ]; then\n'
        '  PYTHON_BIN="/opt/miniconda3/bin/python3"\n'
        "else\n"
        '  PYTHON_BIN="$(command -v python3 || true)"\n'
        "fi\n"
        'if [ -n "${PYTHON_BIN}" ] && [ -f "${PREFLIGHT_SCRIPT}" ]; then\n'
        '  "${PYTHON_BIN}" "${PREFLIGHT_SCRIPT}"\n'
        "fi\n"
        f'export PATH={shlex.quote(str(node_bin_dir))}:"${{HOME}}/.local/bin:${{PATH:-/opt/homebrew/bin:/usr/bin:/bin}}"\n'
        f'exec {shlex.quote(str(node_bin))} {shlex.quote(str(entrypoint))} "$@"\n'
    )


def check_gateway_wrapper(
    *,
    openclaw_dir: Path,
    openclaw_root: Path,
    node_bin: Path,
) -> dict[str, Any]:
    wrapper_path = openclaw_dir / "wrappers" / "gateway-preflight-wrapper.sh"
    if not wrapper_path.is_file():
        return {
            "name": "gateway_preflight_wrapper",
            "passed": False,
            "detail": f"wrapper missing at {wrapper_path}",
        }
    mode = stat.S_IMODE(wrapper_path.stat().st_mode)
    if mode != 0o700:
        return {
            "name": "gateway_preflight_wrapper",
            "passed": False,
            "detail": f"wrapper permissions {oct(mode)} != 0o700",
        }
    expected = render_gateway_wrapper(
        openclaw_dir=openclaw_dir,
        openclaw_root=openclaw_root,
        node_bin=node_bin,
    )
    actual = wrapper_path.read_text(encoding="utf-8")
    if actual != expected:
        return {
            "name": "gateway_preflight_wrapper",
            "passed": False,
            "detail": f"wrapper content differs from expected template at {wrapper_path}",
        }
    return {
        "name": "gateway_preflight_wrapper",
        "passed": True,
        "detail": f"verified {wrapper_path} (0700, node={node_bin})",
    }


def apply_gateway_wrapper(
    *,
    openclaw_dir: Path,
    openclaw_root: Path,
    node_bin: Path,
) -> dict[str, Any]:
    wrapper_path = openclaw_dir / "wrappers" / "gateway-preflight-wrapper.sh"
    wrapper_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    content = render_gateway_wrapper(
        openclaw_dir=openclaw_dir,
        openclaw_root=openclaw_root,
        node_bin=node_bin,
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".gateway-preflight-wrapper.", suffix=".tmp", dir=str(wrapper_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_name, 0o700)
        os.replace(tmp_name, wrapper_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return check_gateway_wrapper(
        openclaw_dir=openclaw_dir,
        openclaw_root=openclaw_root,
        node_bin=node_bin,
    )


def run_consolidate(
    *,
    openclaw_dir: Path,
    openclaw_root: Path,
    whatsapp_ingest_src: Path,
    bridge_dir: Path | None,
    nvm_root: Path,
    node_bin: Path | None,
    apply_changes: bool,
    remove_nvm_dups: bool = False,
    scan_bin_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    state_dir = openclaw_dir.expanduser().resolve()
    root_dir = openclaw_root.expanduser().resolve()
    src_dir = whatsapp_ingest_src.expanduser().resolve()
    resolved_bridge = (bridge_dir.expanduser().resolve() if bridge_dir else (state_dir / "tools" / "butler-core" / "bridge"))
    resolved_nvm = nvm_root.expanduser().resolve()

    resolved_node = resolve_upgrade_node_bin(node_bin=node_bin, nvm_root=resolved_nvm)
    removed_duplicates: list[str] = []

    if apply_changes and remove_nvm_dups:
        removed_duplicates = remove_nvm_duplicates(openclaw_root=root_dir, nvm_root=resolved_nvm)

    single_chk = check_single_installation(
        openclaw_root=root_dir,
        nvm_root=resolved_nvm,
        scan_bin_dirs=scan_bin_dirs,
    )

    if apply_changes:
        skills_chk = apply_plugin_skills(state_dir, root_dir)
        bridge_chk = apply_bridge_rebind(resolved_bridge, root_dir)
        wa_chk = apply_whatsapp_ingest_sync(state_dir, src_dir)
        wrapper_chk = apply_gateway_wrapper(openclaw_dir=state_dir, openclaw_root=root_dir, node_bin=resolved_node)
    else:
        skills_chk = check_plugin_skills(state_dir, root_dir)
        bridge_chk = check_bridge_rebind(resolved_bridge, root_dir)
        wa_chk = check_whatsapp_ingest_sync(state_dir, src_dir)
        wrapper_chk = check_gateway_wrapper(openclaw_dir=state_dir, openclaw_root=root_dir, node_bin=resolved_node)

    checks = [single_chk, skills_chk, bridge_chk, wa_chk, wrapper_chk]
    return {
        "passed": all(c["passed"] for c in checks),
        "openclaw_dir": str(state_dir),
        "openclaw_root": str(root_dir),
        "node_bin": str(resolved_node),
        "removed_duplicates": removed_duplicates,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openclaw-dir", type=Path, default=Path.home() / ".openclaw")
    parser.add_argument("--openclaw-root", type=Path, default=DEFAULT_OPENCLAW_ROOT)
    parser.add_argument("--node-bin", type=Path, default=None)
    parser.add_argument("--whatsapp-ingest-src", type=Path, default=DEFAULT_WHATSAPP_INGEST_SRC)
    parser.add_argument("--bridge-dir", type=Path, default=None)
    parser.add_argument("--nvm-root", type=Path, default=Path.home() / ".nvm" / "versions" / "node")
    parser.add_argument(
        "--scan-bin-dir",
        action="append",
        type=Path,
        default=None,
        help="Override standard bin directories scanned for duplicate openclaw binaries",
    )
    parser.add_argument("--remove-nvm-duplicates", action="store_true", help="With --apply, remove duplicate NVM openclaw binaries/packages")
    parser.add_argument("--check", action="store_true", help="Verify consolidation, bindings, tools, and wrapper")
    parser.add_argument("--apply", action="store_true", help="Apply rebindings, tool sync, and wrapper generation")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    try:
        result = run_consolidate(
            openclaw_dir=args.openclaw_dir,
            openclaw_root=args.openclaw_root,
            whatsapp_ingest_src=args.whatsapp_ingest_src,
            bridge_dir=args.bridge_dir,
            nvm_root=args.nvm_root,
            node_bin=args.node_bin,
            apply_changes=args.apply,
            remove_nvm_dups=args.remove_nvm_duplicates,
            scan_bin_dirs=args.scan_bin_dir,
        )
    except ValueError as exc:
        result = {"passed": False, "error": str(exc), "checks": []}

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if result.get("passed") else "FAIL"
        print(f"[consolidate_and_rebind] {status}")
        if result.get("error"):
            print(f"  error: {result['error']}", file=sys.stderr)
        for chk in result.get("checks", []):
            marker = "ok  " if chk["passed"] else "FAIL"
            print(f"  {marker} {chk['name']}: {chk['detail']}")

    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
