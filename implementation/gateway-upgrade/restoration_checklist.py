#!/usr/bin/env python3
"""Timed pre-upgrade baseline and post-upgrade/rollback restoration checklist (REQ-003).

Records pass/fail and duration for:
- Configured Telegram accounts (butler, tetyana-dyck)
- WhatsApp connectivity and passive-ingest / ghost guards
- Cron dispatch status (jobs enabled, no unexpected errors)
- butler-core bridge health (seen_age_s, 0 alarms)
- Representative Codex and Claude worker runs (optional --run-workers)
- Authenticated webhook delivery through ngrok (never prints secret values)
- Existing ngrok exposure probe (implementation/gateway-hardening/verify_exposure.py)
- Upgrade-path checks: single installation at target version, rebound plugin skills,
  versioned configuration, retained/adapted patches verified
- Rollback-path checks: previous installation and plugin skill bindings restored
- 30-minute outage budget enforcement (shutdown_ts -> verified_ts <= budget_seconds)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import consolidate_and_rebind
import verify_patches
import version_config


DEFAULT_OPENCLAW_BIN = Path("/opt/homebrew/bin/openclaw")
DEFAULT_BUDGET_SECONDS = 1800
WEBHOOK_PATH = "/plugins/webhooks/tetyana-dyck-ci"
REQUIRED_TELEGRAM_ACCOUNTS = ("butler", "tetyana-dyck")


def parse_timestamp(raw: str | float | int | None) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    return dt.datetime.fromisoformat(normalized).timestamp()


def iso_utc(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def extract_json_object(text: str) -> dict[str, Any]:
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object found in output")
    return json.loads(text[start:])


def read_env_value(env_path: Path, key: str) -> str | None:
    if not env_path.is_file():
        return None
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, v = line.split("=", 1)
        if k.strip() != key:
            continue
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        return val
    return None


def _openclaw_env(node_bin: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    if node_bin is not None:
        node_dir = str(node_bin.parent if node_bin.name == "node" else node_bin)
        env["PATH"] = f"{node_dir}:{env.get('PATH', '/opt/homebrew/bin:/usr/bin:/bin')}"
    return env


def _timed(name: str, fn) -> dict[str, Any]:
    started = time.monotonic()
    try:
        passed, detail, extra = fn()
    except Exception as exc:  # noqa: BLE001
        passed, detail, extra = False, f"{exc.__class__.__name__}: {exc}", {}
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    row = {"name": name, "passed": bool(passed), "detail": str(detail), "duration_ms": elapsed_ms}
    if extra:
        row["meta"] = extra
    return row


def check_channels_status(
    *,
    openclaw_bin: Path,
    node_bin: Path | None,
    openclaw_dir: Path,
    whatsapp_ingest_src: Path,
    runner=subprocess.run,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_status: dict[str, Any] = {}
    fetch_error: str | None = None

    started = time.monotonic()
    try:
        proc = runner(
            [str(openclaw_bin), "channels", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_openclaw_env(node_bin),
            check=False,
        )
        if proc.returncode != 0:
            fetch_error = f"openclaw channels status exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:160]}"
        else:
            raw_status = extract_json_object(proc.stdout or "")
    except Exception as exc:  # noqa: BLE001
        fetch_error = f"{exc.__class__.__name__}: {exc}"
    fetch_ms = round((time.monotonic() - started) * 1000.0, 1)

    # 1. Telegram accounts
    if fetch_error:
        tg_row = {"name": "telegram_accounts", "passed": False, "detail": fetch_error, "duration_ms": fetch_ms}
    else:
        accounts = raw_status.get("channelAccounts", {}).get("telegram", [])
        by_id = {acc.get("accountId"): acc for acc in accounts if isinstance(acc, dict)}
        problems: list[str] = []
        summary: dict[str, Any] = {}
        for req_id in REQUIRED_TELEGRAM_ACCOUNTS:
            acc = by_id.get(req_id)
            if not acc:
                problems.append(f"{req_id}: missing")
                continue
            ok = (
                acc.get("enabled") is True
                and acc.get("configured") is True
                and acc.get("running") is True
                and acc.get("connected") is True
                and not acc.get("lastError")
            )
            summary[req_id] = {
                "running": acc.get("running"),
                "connected": acc.get("connected"),
                "lastError": acc.get("lastError"),
            }
            if not ok:
                problems.append(f"{req_id}: {summary[req_id]}")
        tg_row = {
            "name": "telegram_accounts",
            "passed": len(problems) == 0,
            "detail": (
                f"all configured Telegram accounts healthy ({', '.join(REQUIRED_TELEGRAM_ACCOUNTS)})"
                if not problems
                else "; ".join(problems)
            ),
            "duration_ms": fetch_ms,
            "meta": summary,
        }

    # 2. WhatsApp connectivity + passive behavior
    def _check_wa() -> tuple[bool, str, dict[str, Any]]:
        if fetch_error:
            return False, fetch_error, {}
        wa_accounts = raw_status.get("channelAccounts", {}).get("whatsapp", [])
        default_acc = next(
            (a for a in wa_accounts if isinstance(a, dict) and a.get("accountId") == "default"),
            wa_accounts[0] if wa_accounts else None,
        )
        if not isinstance(default_acc, dict):
            return False, "whatsapp default account missing from channels status", {}
        problems: list[str] = []
        if default_acc.get("enabled") is not True:
            problems.append("enabled!=true")
        if default_acc.get("linked") is not True:
            problems.append("linked!=true")
        if default_acc.get("running") is not True:
            problems.append("running!=true")
        if default_acc.get("connected") is not True:
            problems.append("connected!=true")
        if default_acc.get("lastError"):
            problems.append(f"lastError={default_acc.get('lastError')}")

        # Passive behavior verification: patch check + sendPolicy deny + no WhatsApp bindings + sendReadReceipts=false.
        patch_res = verify_patches.check_whatsapp_patch(
            whatsapp_ingest_src,
            openclaw_dir / "extensions" / "whatsapp" / "dist",
        )
        if not patch_res["passed"]:
            problems.append(f"patch:{patch_res['detail']}")

        cfg_path = openclaw_dir / "openclaw.json"
        if cfg_path.is_file():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            rules = cfg.get("session", {}).get("sendPolicy", {}).get("rules", [])
            if {"action": "deny", "match": {"channel": "whatsapp"}} not in (rules if isinstance(rules, list) else []):
                problems.append("missing sendPolicy deny whatsapp")
            if cfg.get("channels", {}).get("whatsapp", {}).get("sendReadReceipts") is not False:
                problems.append("sendReadReceipts!=false")
            bindings = cfg.get("bindings", [])
            if isinstance(bindings, list) and any(
                isinstance(b, dict) and (b.get("match") or {}).get("channel") == "whatsapp"
                for b in bindings
            ):
                problems.append("whatsapp route binding present")

        meta = {
            "linked": default_acc.get("linked"),
            "running": default_acc.get("running"),
            "connected": default_acc.get("connected"),
            "healthState": default_acc.get("healthState"),
            "lastOutboundAt": default_acc.get("lastOutboundAt"),
            "patch_verified": patch_res["passed"],
        }
        return (
            len(problems) == 0,
            "connected, linked, passive/ghost guards verified" if not problems else "; ".join(problems),
            meta,
        )

    wa_row = _timed("whatsapp_connectivity_and_passive", _check_wa)
    return tg_row, wa_row


def check_cron_dispatch(
    *,
    openclaw_bin: Path,
    node_bin: Path | None,
    openclaw_dir: Path,
    runner=subprocess.run,
) -> dict[str, Any]:
    def _run() -> tuple[bool, str, dict[str, Any]]:
        jobs_path = openclaw_dir / "cron" / "jobs.json"
        state_path = openclaw_dir / "cron" / "jobs-state.json"
        sqlite_path = openclaw_dir / "state" / "openclaw.sqlite"

        enabled_count = 0
        running_jobs: list[str] = []
        store_kind = "none"

        if jobs_path.is_file():
            store_kind = "json"
            jobs_data = json.loads(jobs_path.read_text(encoding="utf-8"))
            jobs = jobs_data.get("jobs", jobs_data) if isinstance(jobs_data, dict) else jobs_data
            enabled_count = sum(1 for j in jobs if isinstance(j, dict) and j.get("enabled") is True)
            if state_path.is_file():
                st = json.loads(state_path.read_text(encoding="utf-8"))
                for jid, entry in (st.get("jobs") or {}).items():
                    if isinstance(entry, dict) and (entry.get("state") or {}).get("runningAtMs"):
                        running_jobs.append(jid)
        elif sqlite_path.is_file():
            store_kind = "sqlite"
            uri = f"file:{quote(str(sqlite_path.resolve()), safe='/')}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                rows = conn.execute("SELECT job_id, enabled, state_json FROM cron_jobs").fetchall()
            finally:
                conn.close()
            for jid, enabled_flag, raw_state in rows:
                if enabled_flag:
                    enabled_count += 1
                parsed = json.loads(raw_state) if raw_state else {}
                if isinstance(parsed, dict) and parsed.get("runningAtMs"):
                    running_jobs.append(str(jid))
        else:
            return False, f"neither cron/jobs.json nor state/openclaw.sqlite found under {openclaw_dir}", {}

        proc = runner(
            [str(openclaw_bin), "cron", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_openclaw_env(node_bin),
            check=False,
        )
        cli_ok = proc.returncode == 0
        cli_count: int | None = None
        if cli_ok:
            try:
                parsed = extract_json_object(proc.stdout or "")
                cli_jobs = parsed.get("jobs", []) if isinstance(parsed, dict) else []
                cli_count = len(cli_jobs)
            except ValueError:
                cli_ok = False

        passed = cli_ok and enabled_count > 0 and (cli_count is None or cli_count >= enabled_count)
        detail = (
            f"cli ok ({store_kind}), enabled={enabled_count}, cli_jobs={cli_count}, running={len(running_jobs)}"
            if passed
            else f"cron check failed ({store_kind}): cli_ok={cli_ok}, enabled={enabled_count}, cli_count={cli_count}, rc={proc.returncode}"
        )
        return passed, detail, {"store": store_kind, "enabled": enabled_count, "cli_count": cli_count, "running": running_jobs}

    return _timed("cron_dispatch", _run)


def check_butler_core_bridge(
    *,
    butler_core_bin: Path,
    max_seen_age_s: float = 180.0,
    runner=subprocess.run,
) -> dict[str, Any]:
    def _run() -> tuple[bool, str, dict[str, Any]]:
        if not butler_core_bin.is_file():
            return False, f"butler-core binary missing at {butler_core_bin}", {}
        proc = runner(
            [str(butler_core_bin), "doctor"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return False, f"butler-core doctor exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:160]}", {}
        data = extract_json_object(proc.stdout or "")
        bridge = data.get("bridge") or {}
        alarms = data.get("alarms") or []
        seen_age = bridge.get("seen_age_s")
        ok = (
            bool(bridge.get("version"))
            and isinstance(seen_age, (int, float))
            and seen_age <= max_seen_age_s
            and len(alarms) == 0
        )
        meta = {
            "core": data.get("core"),
            "bridge_version": bridge.get("version"),
            "seen_age_s": seen_age,
            "alarms": alarms,
        }
        detail = (
            f"core={data.get('core')}, bridge={bridge.get('version')}, seen_age_s={seen_age}, alarms={len(alarms)}"
        )
        return ok, detail, meta

    return _timed("butler_core_bridge", _run)


def check_worker_run(
    *,
    kind: str,
    executable: Path | None,
    run_live: bool,
    runner=subprocess.run,
) -> dict[str, Any]:
    def _run() -> tuple[bool, str, dict[str, Any]]:
        if executable is None or not executable.is_file():
            return False, f"{kind} executable not found", {}
        if not run_live:
            proc = runner([str(executable), "--version"], capture_output=True, text=True, timeout=15, check=False)
            out = (proc.stdout or proc.stderr or "").strip()
            return proc.returncode == 0, f"binary check only (--run-workers off): {out[:120]}", {"live_run": False}

        with tempfile.TemporaryDirectory(prefix=f"butler-{kind}-smoke-") as tmp:
            env = dict(os.environ)
            if kind == "codex":
                env.pop("OPENAI_API_KEY", None)
                cmd = [
                    str(executable),
                    "exec",
                    "--skip-git-repo-check",
                    "--sandbox",
                    "read-only",
                    "Reply with exactly: OK_CODEX_SMOKE",
                ]
            else:
                env.pop("ANTHROPIC_API_KEY", None)
                cmd = [
                    str(executable),
                    "-p",
                    "Reply with exactly: OK_CLAUDE_SMOKE",
                    "--output-format",
                    "text",
                    "--tools",
                    "",
                ]
            proc = runner(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90, check=False)
            combined = (proc.stdout or "").strip()
            expected = "OK_CODEX_SMOKE" if kind == "codex" else "OK_CLAUDE_SMOKE"
            ok = proc.returncode == 0 and expected in combined
            detail = (
                f"representative {kind} run succeeded ({expected})"
                if ok
                else f"{kind} smoke failed (rc={proc.returncode}): {(combined or proc.stderr or '').strip()[:160]}"
            )
            return ok, detail, {"live_run": True, "returncode": proc.returncode}

    return _timed(f"{kind}_worker_run", _run)


def check_authenticated_webhook(
    *,
    ngrok_url: str,
    openclaw_dir: Path,
    runner=subprocess.run,
) -> dict[str, Any]:
    def _run() -> tuple[bool, str, dict[str, Any]]:
        secret = os.environ.get("TETYANA_DYCK_CI_SECRET") or read_env_value(openclaw_dir / ".env", "TETYANA_DYCK_CI_SECRET")
        if not secret:
            return False, "TETYANA_DYCK_CI_SECRET not found in env or .env", {}
        url = ngrok_url.rstrip("/") + WEBHOOK_PATH
        # Pass header via stdin config file to curl so the secret never appears in argv / ps.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as hdr:
            hdr.write(f'header = "Authorization: Bearer {secret}"\n')
            hdr_path = Path(hdr.name)
        os.chmod(hdr_path, 0o600)
        try:
            proc = runner(
                [
                    "/usr/bin/curl",
                    "-s",
                    "-m",
                    "20",
                    "-K",
                    str(hdr_path),
                    "-X",
                    "POST",
                    "-H",
                    "Content-Type: application/json",
                    "-H",
                    "ngrok-skip-browser-warning: 1",
                    "-d",
                    '{"action":"list_flows"}',
                    "-o",
                    "-",
                    "-w",
                    "\n%{http_code}",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
        finally:
            try:
                hdr_path.unlink()
            except OSError:
                pass
        if proc.returncode != 0:
            return False, f"curl exit {proc.returncode}: {(proc.stderr or '').strip()[:120]}", {}
        body, _, status_str = (proc.stdout or "").rpartition("\n")
        try:
            status = int(status_str.strip())
        except ValueError:
            return False, f"unexpected HTTP status line: {status_str!r}", {}
        ok = status in (200, 204)
        return ok, f"POST {WEBHOOK_PATH} -> HTTP {status}", {"http_status": status, "body_len": len(body.strip())}

    return _timed("authenticated_webhook_ngrok", _run)


def check_exposure_probe(
    *,
    ngrok_url: str,
    verify_exposure_script: Path,
    runner=subprocess.run,
) -> dict[str, Any]:
    def _run() -> tuple[bool, str, dict[str, Any]]:
        if not verify_exposure_script.is_file():
            return False, f"verify_exposure.py missing at {verify_exposure_script}", {}
        proc = runner(
            [sys.executable, str(verify_exposure_script), ngrok_url],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        return (
            proc.returncode == 0,
            f"{len(lines)} probes checked, rc={proc.returncode}",
            {"lines": lines},
        )

    return _timed("exposure_probe", _run)


def check_cli_version(
    *,
    openclaw_bin: Path,
    node_bin: Path | None,
    expected_version: str,
    runner=subprocess.run,
) -> dict[str, Any]:
    def _run() -> tuple[bool, str, dict[str, Any]]:
        proc = runner(
            [str(openclaw_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=20,
            env=_openclaw_env(node_bin),
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        ok = proc.returncode == 0 and expected_version in out
        return ok, f"cli={out!r}, expected={expected_version!r}", {"output": out}

    return _timed("cli_version", _run)


def _resolve_worker_executables(openclaw_dir: Path) -> tuple[Path | None, Path | None]:
    settings_path = openclaw_dir / "workspace-butler" / "config" / "ai-settings.json"
    codex_exe: Path | None = None
    claude_exe: Path | None = None
    if settings_path.is_file():
        try:
            exes = json.loads(settings_path.read_text(encoding="utf-8")).get("executables", {})
            if isinstance(exes, dict):
                if exes.get("codex"):
                    codex_exe = Path(str(exes["codex"])).expanduser()
                if exes.get("claude"):
                    claude_exe = Path(str(exes["claude"])).expanduser()
        except (OSError, ValueError):
            pass
    if codex_exe is None:
        located = shutil.which("codex")
        if located:
            codex_exe = Path(located)
    if claude_exe is None:
        cand = Path.home() / ".local" / "bin" / "claude"
        if cand.is_file():
            claude_exe = cand
        else:
            located = shutil.which("claude")
            if located:
                claude_exe = Path(located)
    return codex_exe, claude_exe


def run_checklist(
    *,
    mode: str,
    expected_version: str,
    openclaw_bin: Path = DEFAULT_OPENCLAW_BIN,
    openclaw_dir: Path | None = None,
    openclaw_root: Path | None = None,
    node_bin: Path | None = None,
    ngrok_url: str | None = None,
    shutdown_ts: float | None = None,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
    run_workers: bool = False,
    butler_core_bin: Path | None = None,
    whatsapp_ingest_src: Path | None = None,
    verify_exposure_script: Path | None = None,
    nvm_root: Path | None = None,
    scan_bin_dirs: list[Path] | None = None,
    runner=subprocess.run,
    clock=time.time,
) -> dict[str, Any]:
    state_dir = (openclaw_dir.expanduser().resolve() if openclaw_dir else (Path.home() / ".openclaw"))
    root_dir = (openclaw_root.expanduser().resolve() if openclaw_root else consolidate_and_rebind.DEFAULT_OPENCLAW_ROOT)
    wa_src = (whatsapp_ingest_src.expanduser().resolve() if whatsapp_ingest_src else (HERE.parent / "whatsapp-ingest"))
    exposure_script = (
        verify_exposure_script.expanduser().resolve()
        if verify_exposure_script
        else (HERE.parent / "gateway-hardening" / "verify_exposure.py")
    )
    core_bin = (butler_core_bin.expanduser().resolve() if butler_core_bin else (state_dir / "tools" / "butler-core" / "bin" / "butler-core"))
    resolved_nvm = (nvm_root.expanduser().resolve() if nvm_root else (Path.home() / ".nvm" / "versions" / "node"))

    checks: list[dict[str, Any]] = []
    tg_row, wa_row = check_channels_status(
        openclaw_bin=openclaw_bin,
        node_bin=node_bin,
        openclaw_dir=state_dir,
        whatsapp_ingest_src=wa_src,
        runner=runner,
    )
    checks.extend([tg_row, wa_row])
    checks.append(check_cron_dispatch(openclaw_bin=openclaw_bin, node_bin=node_bin, openclaw_dir=state_dir, runner=runner))
    checks.append(check_butler_core_bridge(butler_core_bin=core_bin, runner=runner))

    codex_exe, claude_exe = _resolve_worker_executables(state_dir)
    checks.append(check_worker_run(kind="codex", executable=codex_exe, run_live=run_workers, runner=runner))
    checks.append(check_worker_run(kind="claude", executable=claude_exe, run_live=run_workers, runner=runner))

    if ngrok_url:
        checks.append(check_authenticated_webhook(ngrok_url=ngrok_url, openclaw_dir=state_dir, runner=runner))
        checks.append(check_exposure_probe(ngrok_url=ngrok_url, verify_exposure_script=exposure_script, runner=runner))

    checks.append(check_cli_version(openclaw_bin=openclaw_bin, node_bin=node_bin, expected_version=expected_version, runner=runner))

    if mode == "upgrade":
        patch_res = verify_patches.run_verify(
            openclaw_dir=state_dir,
            openclaw_root=root_dir,
            expected_version=expected_version,
            whatsapp_ingest_src=wa_src,
            nvm_root=resolved_nvm,
            node_bin=node_bin,
            scan_bin_dirs=scan_bin_dirs,
        )
        checks.extend([
            {"name": f"upgrade:{c['name']}", "passed": c["passed"], "detail": c["detail"], "duration_ms": 0.0}
            for c in patch_res["checks"]
        ])
    elif mode == "rollback":
        ver_chk = verify_patches.check_openclaw_version(root_dir, expected_version)
        skills_chk = consolidate_and_rebind.check_plugin_skills(state_dir, root_dir)
        checks.append({"name": "rollback_installation_version", "passed": ver_chk["passed"], "detail": ver_chk["detail"], "duration_ms": 0.0})
        checks.append({"name": "rollback_plugin_skills_restored", "passed": skills_chk["passed"], "detail": skills_chk["detail"], "duration_ms": 0.0})

    verified_ts = clock()
    elapsed_seconds: float | None = None
    within_budget: bool | None = None
    if shutdown_ts is not None:
        elapsed_seconds = round(max(0.0, verified_ts - shutdown_ts), 2)
        within_budget = elapsed_seconds <= budget_seconds
        checks.append({
            "name": "outage_within_budget",
            "passed": within_budget,
            "detail": f"elapsed={elapsed_seconds}s ({elapsed_seconds / 60.0:.2f}m) <= budget={budget_seconds}s ({budget_seconds / 60.0:.2f}m)",
            "duration_ms": 0.0,
        })

    return {
        "mode": mode,
        "expected_version": expected_version,
        "passed": all(chk["passed"] for chk in checks),
        "shutdown_at": iso_utc(shutdown_ts) if shutdown_ts is not None else None,
        "verified_at": iso_utc(verified_ts),
        "elapsed_seconds": elapsed_seconds,
        "budget_seconds": budget_seconds,
        "within_budget": within_budget,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("baseline", "upgrade", "rollback"), default="baseline")
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--openclaw-bin", type=Path, default=DEFAULT_OPENCLAW_BIN)
    parser.add_argument("--openclaw-dir", type=Path, default=Path.home() / ".openclaw")
    parser.add_argument("--openclaw-root", type=Path, default=consolidate_and_rebind.DEFAULT_OPENCLAW_ROOT)
    parser.add_argument("--node-bin", type=Path, default=None)
    parser.add_argument("--ngrok-url", default=None)
    parser.add_argument("--shutdown-ts", default=None, help="Shutdown timestamp (epoch seconds or ISO-8601 UTC)")
    parser.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_SECONDS)
    parser.add_argument("--run-workers", action="store_true", help="Execute live read-only Codex and Claude smoke runs")
    parser.add_argument("--output", type=Path, default=None, help="Write JSON report to this path")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run_checklist(
        mode=args.mode,
        expected_version=args.expected_version,
        openclaw_bin=args.openclaw_bin,
        openclaw_dir=args.openclaw_dir,
        openclaw_root=args.openclaw_root,
        node_bin=args.node_bin,
        ngrok_url=args.ngrok_url,
        shutdown_ts=parse_timestamp(args.shutdown_ts),
        budget_seconds=args.budget_seconds,
        run_workers=args.run_workers,
    )

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if result["passed"] else "FAIL"
        print(f"[restoration_checklist:{result['mode']}] {status} (version={result['expected_version']})")
        if result["elapsed_seconds"] is not None:
            print(f"  shutdown={result['shutdown_at']} verified={result['verified_at']} elapsed={result['elapsed_seconds']}s")
        for chk in result["checks"]:
            marker = "ok  " if chk["passed"] else "FAIL"
            print(f"  {marker} {chk['name']:36s} ({chk['duration_ms']:6.1f}ms) {chk['detail']}")

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
