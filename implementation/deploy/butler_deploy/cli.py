"""Shared CLI interface for all four production deployment commands."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from . import RELEASE_IDS
from .engine import AuthorizationError, deploy_release, get_status, run_drift
from .git_source import GitSourceError, find_repo_root
from .manifest import ManifestError
from .openclaw_cron import OpenClawCronError
from .runtime_adapters import RuntimeAdapterError
from .templates import TemplateResolutionError


def _format_deploy_human(record: dict[str, Any]) -> str:
    lines = [
        f"release:      {record.get('release')}",
        f"status:       {record.get('status')} (verified={record.get('verified')})",
        f"commit:       {record.get('commit')}",
        f"authorized:   {record.get('authorized_by')}",
        f"verified_at:  {record.get('verified_at')}",
        f"backup_dir:   {record.get('backup_dir')}",
        f"assets:       {len(record.get('assets') or {})}",
        f"cron_jobs:    {len(record.get('cron_jobs') or {})}",
    ]
    runtime = record.get("runtime") or {}
    if runtime.get("running_version"):
        lines.append(f"daemon:       version={runtime.get('running_version')} commit={runtime.get('running_commit')}")
    if runtime.get("policy_config_staged"):
        lines.append("policy_cfg:   staged at ~/.local/share/butler-core/config-generated.json (NOT auto-activated)")
    return "\n".join(lines)


def _format_status_human(info: dict[str, Any]) -> str:
    lines = [
        f"release:      {info.get('release')}",
        f"status:       {info.get('status')} (verified={info.get('verified')})",
        f"commit:       {info.get('commit') or info.get('attempt_commit') or 'none'}",
    ]
    if info.get("verified_at"):
        lines.append(f"verified_at:  {info['verified_at']}")
    if info.get("failed_at"):
        lines.append(f"failed_at:    {info['failed_at']} (stage={info.get('failed_stage')})")
    if info.get("error"):
        lines.append(f"error:        {info['error']}")
    if info.get("authorized_by"):
        lines.append(f"authorized:   {info['authorized_by']}")
    if info.get("installed"):
        lines.append(f"assets:       {info.get('asset_count', 0)}")
        lines.append(f"cron_jobs:    {info.get('cron_job_count', 0)}")
    return "\n".join(lines)


def _format_drift_human(report: dict[str, Any]) -> str:
    lines = [
        f"release:          {report.get('release')}",
        f"status:           {report.get('status')}",
        f"recorded_commit:  {report.get('recorded_commit') or 'none'}",
        f"local_drift:      {report.get('has_local_drift')}",
        f"incomplete:       {report.get('deployment_incomplete')}",
    ]
    if report.get("incomplete_error"):
        lines.append(f"incomplete_error: {report['incomplete_error']}")
    lines.append(f"changed:          {len(report.get('changed') or [])}")
    for item in report.get("changed") or []:
        lines.append(f"  - {item.get('target')} ({item.get('reason')})")
    lines.append(f"missing:          {len(report.get('missing') or [])}")
    for item in report.get("missing") or []:
        lines.append(f"  - {item}")
    lines.append(f"leftover:         {len(report.get('leftover') or [])}")
    for item in report.get("leftover") or []:
        lines.append(f"  - {item.get('target')} ({item.get('reason')})")

    renderer = report.get("renderer_copies")
    if isinstance(renderer, dict):
        lines.append(f"renderer_copies:  identical={renderer.get('copies_identical')}")
        for target, state in (renderer.get("copies") or {}).items():
            lines.append(f"  - {target}: {state.get('status')}")

    cron = report.get("cron_drift") or {}
    if cron.get("checked"):
        lines.append(
            f"cron_jobs:        checked={cron.get('checked')} "
            f"missing={len(cron.get('missing_jobs') or [])} "
            f"mismatches={len(cron.get('message_mismatches') or [])}"
        )
        if cron.get("error"):
            lines.append(f"  cron_error: {cron['error']}")
        for item in cron.get("missing_jobs") or []:
            lines.append(f"  - missing job: {item['agent_id']}/{item['name']}")
        for item in cron.get("message_mismatches") or []:
            lines.append(f"  - message mismatch: {item['agent_id']}/{item['name']}")

    runtime = report.get("runtime_drift") or []
    if runtime:
        lines.append(f"runtime_drift:    {len(runtime)}")
        for item in runtime:
            lines.append(f"  - {item.get('component')}: {item.get('reason')}")

    repo_cmp = report.get("repo_comparison") or {}
    lines.append(
        f"repo_comparison:  ref={repo_cmp.get('ref')} commit={repo_cmp.get('commit')} "
        f"matches_recorded={repo_cmp.get('matches_recorded')} "
        f"newer_than_recorded={repo_cmp.get('newer_than_recorded')} "
        f"changed_in_repo={len(repo_cmp.get('changed_in_repo') or [])}"
    )
    return "\n".join(lines)


def build_parser(release_id: str) -> argparse.ArgumentParser:
    if release_id not in RELEASE_IDS:
        raise ValueError(f"unknown release_id: {release_id!r}")
    prog = f"deploy-{release_id}"
    parser = argparse.ArgumentParser(
        prog=prog,
        description=f"Production deployment, read-only drift check, and status for {release_id}.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # deploy
    p_deploy = sub.add_parser("deploy", help=f"Deploy {release_id} from an exact Git commit.")
    p_deploy.add_argument("--commit", required=True, help="Git commit SHA or ref to export and deploy.")
    p_deploy.add_argument("--authorize", default="", help="Explicit owner authorization reference (required).")
    p_deploy.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_deploy.add_argument("--repo", default=None, help="Path to Git repository root (default: auto-detect).")
    p_deploy.add_argument("--home", default=None, help="Target HOME directory (default: current user HOME).")
    p_deploy.add_argument("--state-dir", default=None, help="Deployment state directory (default: ~/.local/share/butler-deploy).")
    p_deploy.add_argument(
        "--prune-leftovers",
        action="store_true",
        help="Back up and remove unmanaged leftover files (such as legacy .bak-* copies) in managed directories.",
    )
    if release_id == "butler-core":
        p_deploy.add_argument(
            "--install-bridge",
            action="store_true",
            help="One-time: configure Telegram debounce and install the OpenClaw bridge plugin (restarts gateway).",
        )

    # drift (strictly read-only)
    p_drift = sub.add_parser("drift", help=f"Check live {release_id} installation for drift (strictly read-only).")
    p_drift.add_argument("--compare-ref", default="HEAD", help="Git ref to compare against recorded commit (default: HEAD).")
    p_drift.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_drift.add_argument("--repo", default=None, help="Path to Git repository root (default: auto-detect).")
    p_drift.add_argument("--home", default=None, help="Target HOME directory (default: current user HOME).")
    p_drift.add_argument("--state-dir", default=None, help="Deployment state directory (default: ~/.local/share/butler-deploy).")

    # status (strictly read-only)
    p_status = sub.add_parser("status", help=f"Show recorded deployment status for {release_id} (strictly read-only).")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.add_argument("--home", default=None, help="Target HOME directory (default: current user HOME).")
    p_status.add_argument("--state-dir", default=None, help="Deployment state directory (default: ~/.local/share/butler-deploy).")

    return parser


def _emit(payload: dict[str, Any], *, as_json: bool, formatter) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(formatter(payload))


def main(release_id: str, argv: Sequence[str] | None = None) -> int:
    parser = build_parser(release_id)
    args = parser.parse_args(argv)
    home = Path(args.home).expanduser().resolve() if getattr(args, "home", None) else Path.home().resolve()
    state_dir = Path(args.state_dir).expanduser().resolve() if getattr(args, "state_dir", None) else None

    try:
        if args.subcommand == "status":
            info = get_status(release_id, home=home, state_dir=state_dir)
            _emit(info, as_json=args.json, formatter=_format_status_human)
            return 0 if info.get("status") != "incomplete" else 2

        repo_root = find_repo_root(Path(args.repo) if args.repo else None)

        if args.subcommand == "drift":
            report = run_drift(
                release_id,
                repo_root=repo_root,
                home=home,
                state_dir=state_dir,
                compare_ref=args.compare_ref,
            )
            _emit(report, as_json=args.json, formatter=_format_drift_human)
            return 0 if not report.get("has_local_drift") else 2

        if args.subcommand == "deploy":
            record = deploy_release(
                release_id,
                commit_ref=args.commit,
                authorize=args.authorize,
                repo_root=repo_root,
                home=home,
                state_dir=state_dir,
                install_bridge=bool(getattr(args, "install_bridge", False)),
                prune_leftovers=bool(getattr(args, "prune_leftovers", False)),
            )
            _emit(record, as_json=args.json, formatter=_format_deploy_human)
            return 0 if record.get("verified") else 1

        return 1
    except (
        AuthorizationError,
        GitSourceError,
        ManifestError,
        TemplateResolutionError,
        OpenClawCronError,
        RuntimeAdapterError,
        RuntimeError,
    ) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"release": release_id, "ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        else:
            print(f"error ({release_id}): {exc}", file=sys.stderr)
        return 1
    except BaseException as exc:
        if getattr(args, "json", False):
            print(json.dumps({"release": release_id, "ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2), file=sys.stderr)
        else:
            print(f"error ({release_id}): {type(exc).__name__}: {exc}", file=sys.stderr)
        return 130
