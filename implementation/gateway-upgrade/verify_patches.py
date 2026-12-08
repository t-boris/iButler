#!/usr/bin/env python3
"""Verify every retained, adapted, and retired patch invariant for OpenClaw v2026.12.4.

Checks:
1. Consolidated OpenClaw package version matches --expected-version
2. Single OpenClaw installation, rebound plugin-skills, bridge symlink, synced whatsapp-ingest, durable wrapper
3. WhatsApp passive & ghost patches verified via whatsapp-ingest/install.py --check
4. @openclaw/codex bundled @openai/codex version >= 0.162.1 (retires manual codex hand-upgrade)
5. Post-migration config invariants & webhook transform verified via apply_config_patches.py --check
6. Gateway config Git VCS & zero-leak check verified via version_config.py --check
7. Deployed ngrok-policy.yml matches repository implementation/gateway-hardening/ngrok-policy.yml
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import apply_config_patches
import consolidate_and_rebind
import version_config


DEFAULT_EXPECTED_VERSION = "2026.12.4"
MIN_CODEX_VERSION = (0, 162, 1)
_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_semver_tuple(raw: str) -> tuple[int, int, int] | None:
    match = _SEMVER_RE.search(str(raw or ""))
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def check_openclaw_version(openclaw_root: Path, expected_version: str) -> dict[str, Any]:
    pkg_path = openclaw_root / "package.json"
    if not pkg_path.is_file():
        return {
            "name": "openclaw_version",
            "passed": False,
            "detail": f"package.json missing at {pkg_path}",
        }
    try:
        actual = str(json.loads(pkg_path.read_text(encoding="utf-8")).get("version", ""))
    except (OSError, ValueError) as exc:
        return {
            "name": "openclaw_version",
            "passed": False,
            "detail": f"failed reading {pkg_path}: {exc}",
        }
    ok = actual == expected_version
    return {
        "name": "openclaw_version",
        "passed": ok,
        "detail": f"installed={actual!r}, expected={expected_version!r}",
    }


def check_codex_version(openclaw_dir: Path, *, min_version: tuple[int, int, int] = MIN_CODEX_VERSION) -> dict[str, Any]:
    codex_root = openclaw_dir / "npm" / "node_modules" / "@openclaw" / "codex"
    pkg_candidates = [
        codex_root / "node_modules" / "@openai" / "codex" / "package.json",
        openclaw_dir / "npm" / "node_modules" / "@openai" / "codex" / "package.json",
    ]
    pkg_version: str | None = None
    for cand in pkg_candidates:
        if cand.is_file():
            try:
                pkg_version = str(json.loads(cand.read_text(encoding="utf-8")).get("version", ""))
                break
            except (OSError, ValueError):
                pass
    if pkg_version is None and (codex_root / "package.json").is_file():
        try:
            deps = json.loads((codex_root / "package.json").read_text(encoding="utf-8")).get("dependencies", {})
            if isinstance(deps, dict) and deps.get("@openai/codex"):
                pkg_version = str(deps["@openai/codex"])
        except (OSError, ValueError):
            pass

    parsed = parse_semver_tuple(pkg_version or "")
    if parsed is None:
        return {
            "name": "codex_plugin_version",
            "passed": False,
            "detail": f"@openai/codex version not found under {codex_root}",
        }

    # Also check vendor binary output when present on darwin-arm64.
    bin_candidates = [
        codex_root / "node_modules" / "@openai" / "codex-darwin-arm64" / "vendor" / "aarch64-apple-darwin" / "bin" / "codex",
        openclaw_dir / "npm" / "node_modules" / "@openai" / "codex-darwin-arm64" / "vendor" / "aarch64-apple-darwin" / "bin" / "codex",
    ]
    bin_version: str | None = None
    for bin_path in bin_candidates:
        if bin_path.is_file():
            try:
                proc = subprocess.run([str(bin_path), "--version"], capture_output=True, text=True, timeout=10, check=False)
                if proc.returncode == 0:
                    bin_version = (proc.stdout or proc.stderr).strip()
                    bin_parsed = parse_semver_tuple(bin_version)
                    if bin_parsed is not None:
                        parsed = bin_parsed
                    break
            except (OSError, subprocess.TimeoutExpired):
                pass

    ok = parsed >= min_version
    min_str = ".".join(str(x) for x in min_version)
    detail = f"@openai/codex={pkg_version}"
    if bin_version:
        detail += f" (binary: {bin_version})"
    detail += f", required>={min_str}"
    return {
        "name": "codex_plugin_version",
        "passed": ok,
        "detail": detail,
    }


def check_whatsapp_patch(whatsapp_ingest_src: Path, whatsapp_dist: Path) -> dict[str, Any]:
    installer = whatsapp_ingest_src / "install.py"
    if not installer.is_file():
        return {
            "name": "whatsapp_passive_and_ghost_patch",
            "passed": False,
            "detail": f"installer missing at {installer}",
        }
    try:
        proc = subprocess.run(
            [sys.executable, str(installer), "--dist", str(whatsapp_dist), "--check"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "name": "whatsapp_passive_and_ghost_patch",
            "passed": False,
            "detail": f"check execution failed: {exc}",
        }
    output = ((proc.stdout or "") + " " + (proc.stderr or "")).strip()
    return {
        "name": "whatsapp_passive_and_ghost_patch",
        "passed": proc.returncode == 0,
        "detail": output or f"exit {proc.returncode}",
    }


def check_ngrok_policy(openclaw_dir: Path, repo_policy: Path) -> dict[str, Any]:
    live_policy = openclaw_dir / "ngrok-policy.yml"
    if not repo_policy.is_file():
        return {
            "name": "ngrok_policy_synced",
            "passed": False,
            "detail": f"repo policy missing at {repo_policy}",
        }
    if not live_policy.is_file():
        return {
            "name": "ngrok_policy_synced",
            "passed": False,
            "detail": f"live policy missing at {live_policy}",
        }
    same = live_policy.read_bytes() == repo_policy.read_bytes()
    return {
        "name": "ngrok_policy_synced",
        "passed": same,
        "detail": f"matches {repo_policy.name}" if same else f"differs from {repo_policy}",
    }


def run_verify(
    *,
    openclaw_dir: Path,
    openclaw_root: Path,
    expected_version: str = DEFAULT_EXPECTED_VERSION,
    whatsapp_dist: Path | None = None,
    whatsapp_ingest_src: Path | None = None,
    bridge_dir: Path | None = None,
    nvm_root: Path | None = None,
    node_bin: Path | None = None,
    repo_ngrok_policy: Path | None = None,
    scan_bin_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    state_dir = openclaw_dir.expanduser().resolve()
    root_dir = openclaw_root.expanduser().resolve()
    wa_dist = (whatsapp_dist.expanduser().resolve() if whatsapp_dist else (state_dir / "extensions" / "whatsapp" / "dist"))
    wa_src = (whatsapp_ingest_src.expanduser().resolve() if whatsapp_ingest_src else (HERE.parent / "whatsapp-ingest"))
    resolved_nvm = (nvm_root.expanduser().resolve() if nvm_root else (Path.home() / ".nvm" / "versions" / "node"))
    ngrok_src = (
        repo_ngrok_policy.expanduser().resolve()
        if repo_ngrok_policy
        else (HERE.parent / "gateway-hardening" / "ngrok-policy.yml")
    )

    checks: list[dict[str, Any]] = []
    checks.append(check_openclaw_version(root_dir, expected_version))

    try:
        consolidate_res = consolidate_and_rebind.run_consolidate(
            openclaw_dir=state_dir,
            openclaw_root=root_dir,
            whatsapp_ingest_src=wa_src,
            bridge_dir=bridge_dir,
            nvm_root=resolved_nvm,
            node_bin=node_bin,
            apply_changes=False,
            scan_bin_dirs=scan_bin_dirs,
        )
        checks.extend(consolidate_res.get("checks", []))
    except ValueError as exc:
        checks.append({"name": "consolidate_and_rebind", "passed": False, "detail": str(exc)})

    checks.append(check_whatsapp_patch(wa_src, wa_dist))
    checks.append(check_codex_version(state_dir))

    cfg_res = apply_config_patches.run_check(state_dir / "openclaw.json", openclaw_dir=state_dir)
    if cfg_res.get("error"):
        checks.append({"name": "config_patches", "passed": False, "detail": cfg_res["error"]})
    else:
        checks.extend(cfg_res.get("checks", []))

    vcs_res = version_config.run_check(state_dir)
    checks.append({
        "name": "config_version_control",
        "passed": bool(vcs_res.get("passed")),
        "detail": (
            f"commit={vcs_res.get('commit', '')[:12]}, tracked={len(vcs_res.get('tracked_files', []))}, leaks=0"
            if vcs_res.get("passed")
            else "; ".join(vcs_res.get("errors", ["vcs check failed"]))
        ),
    })

    checks.append(check_ngrok_policy(state_dir, ngrok_src))

    return {
        "passed": all(chk["passed"] for chk in checks),
        "expected_version": expected_version,
        "openclaw_dir": str(state_dir),
        "openclaw_root": str(root_dir),
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openclaw-dir", type=Path, default=Path.home() / ".openclaw")
    parser.add_argument("--openclaw-root", type=Path, default=consolidate_and_rebind.DEFAULT_OPENCLAW_ROOT)
    parser.add_argument("--expected-version", default=DEFAULT_EXPECTED_VERSION)
    parser.add_argument("--whatsapp-dist", type=Path, default=None)
    parser.add_argument("--whatsapp-ingest-src", type=Path, default=None)
    parser.add_argument("--bridge-dir", type=Path, default=None)
    parser.add_argument("--nvm-root", type=Path, default=None)
    parser.add_argument("--node-bin", type=Path, default=None)
    parser.add_argument("--repo-ngrok-policy", type=Path, default=None)
    parser.add_argument("--scan-bin-dir", action="append", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run_verify(
        openclaw_dir=args.openclaw_dir,
        openclaw_root=args.openclaw_root,
        expected_version=args.expected_version,
        whatsapp_dist=args.whatsapp_dist,
        whatsapp_ingest_src=args.whatsapp_ingest_src,
        bridge_dir=args.bridge_dir,
        nvm_root=args.nvm_root,
        node_bin=args.node_bin,
        repo_ngrok_policy=args.repo_ngrok_policy,
        scan_bin_dirs=args.scan_bin_dir,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if result["passed"] else "FAIL"
        print(f"[verify_patches] {status} (expected {result['expected_version']})")
        for chk in result["checks"]:
            marker = "ok  " if chk["passed"] else "FAIL"
            print(f"  {marker} {chk['name']}: {chk['detail']}")

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
