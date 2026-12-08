"""Injectable runtime build, activation, and read-only probe adapters for production releases."""
from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping

from .openclaw_cron import build_clean_path, resolve_node_bin_dir
from .state import atomic_write_bytes, atomic_write_json, backup_target, sha256_file

CORE_LABEL = "com.boris.butler-core"
AMBIENT_LABEL = "com.boris.butler-awareness"
USERBOT_LABEL = "ai.openclaw.tg-userbot"
UI_BUNDLE_ID = "com.boris.butler-ui"

AMBIENT_NATIVE_HELPERS = (
    "butler-screen",
    "butler-panel",
    "butler-audio",
    "butler-system-audio",
    "butler-camera",
    "butler-owner-auth",
)

SENSING_PINNED_DEPS = (
    "opencv-python-headless==4.11.0.86",
    "resemblyzer==0.1.4",
    "webrtcvad-wheels==2.0.14",
    "typing==3.7.4.3",
)


class RuntimeAdapterError(RuntimeError):
    """Raised when build, activation, or runtime verification fails."""


def read_package_version(init_path: Path) -> str:
    text = Path(init_path).read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if match is None:
        raise RuntimeAdapterError(f"__version__ not found in {init_path}")
    return match.group(1)


def read_venv_release_info(venv_dir: Path, package_name: str) -> dict[str, Any] | None:
    """Read ``<package>/_release.json`` from a runtime venv strictly read-only."""
    lib_dir = Path(venv_dir) / "lib"
    if not lib_dir.is_dir():
        return None
    for candidate in sorted(lib_dir.glob(f"python*/site-packages/{package_name}/_release.json")):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
            except (OSError, ValueError):
                return None
    return None


def read_app_bundle_info(app_dir: Path) -> dict[str, Any]:
    plist_path = Path(app_dir) / "Contents/Info.plist"
    binary_path = Path(app_dir) / "Contents/MacOS/Butler"
    result: dict[str, Any] = {
        "exists": plist_path.is_file() and binary_path.is_file(),
        "bundle_id": None,
        "version": None,
        "commit": None,
        "binary_sha256": None,
    }
    if plist_path.is_file():
        try:
            plist = plistlib.loads(plist_path.read_bytes())
            result["bundle_id"] = plist.get("CFBundleIdentifier")
            result["version"] = plist.get("CFBundleShortVersionString")
            result["commit"] = plist.get("ButlerGitCommit")
        except (OSError, ValueError, plistlib.InvalidFileException):
            pass
    if binary_path.is_file():
        try:
            result["binary_sha256"] = sha256_file(binary_path)
        except OSError:
            pass
    return result


def call_core_socket(sock_path: Path, method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(sock_path))
        payload = {"id": "deploy", "method": method, "params": params or {}}
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        line = sock.makefile("rb").readline()
    if not line:
        raise RuntimeAdapterError(f"empty response from {sock_path} for {method}")
    data = json.loads(line.decode("utf-8"))
    if "error" in data and data["error"] is not None:
        raise RuntimeAdapterError(f"core {method} error: {data['error']}")
    result = data.get("result")
    if not isinstance(result, dict):
        raise RuntimeAdapterError(f"unexpected core {method} result shape")
    return result


def call_ambient_socket(sock_path: Path, command: str, *, timeout: float = 5.0) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(sock_path))
        sock.sendall((json.dumps({"command": command}) + "\n").encode("utf-8"))
        line = sock.makefile("rb").readline()
    if not line:
        raise RuntimeAdapterError(f"empty response from {sock_path} for {command}")
    data = json.loads(line.decode("utf-8"))
    if "error" in data and data["error"] is not None:
        raise RuntimeAdapterError(f"ambient {command} error: {data['error']}")
    result = data.get("result")
    if not isinstance(result, dict):
        raise RuntimeAdapterError(f"unexpected ambient {command} result shape")
    return result


def _load_module_from_file(module_name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise RuntimeAdapterError(f"cannot load module from {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resolve_python_binary(env: Mapping[str, str]) -> str:
    override = env.get("BUTLER_DEPLOY_PYTHON", "").strip()
    if override:
        return override
    conda = Path("/opt/miniconda3/bin/python")
    if conda.is_file() and os.access(conda, os.X_OK):
        return str(conda)
    return sys.executable


class SystemRuntimeAdapter:
    """Default production runtime adapter for macOS services, builds, and verification."""

    def __init__(self, *, env: Mapping[str, str] | None = None) -> None:
        self.env = dict(os.environ if env is None else env)

    def _run(self, *args: str | Path, check: bool = True, cwd: Path | None = None,
             extra_env: Mapping[str, str] | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
        cmd = [str(a) for a in args]
        run_env = dict(self.env)
        if extra_env:
            run_env.update(extra_env)
        try:
            done = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=run_env,
                                  capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeAdapterError(f"command failed ({' '.join(cmd[:4])}): {exc}") from exc
        if check and done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip()[-400:]
            raise RuntimeAdapterError(f"command exited {done.returncode} ({' '.join(cmd[:4])}): {detail}")
        return done

    def _stop_launch_agent(self, label: str) -> None:
        domain = f"gui/{os.getuid()}"
        self._run("launchctl", "bootout", f"{domain}/{label}", check=False)
        for _ in range(100):
            if self._run("launchctl", "print", f"{domain}/{label}", check=False).returncode != 0:
                return
            time.sleep(0.2)
        raise RuntimeAdapterError(f"launch agent did not stop: {label}")

    def _start_launch_agent(self, label: str, plist_path: Path) -> None:
        domain = f"gui/{os.getuid()}"
        for delay in (0.3, 1.0, 2.0, 3.0):
            result = self._run("launchctl", "bootstrap", domain, plist_path, check=False)
            if result.returncode == 0:
                self._run("launchctl", "kickstart", f"{domain}/{label}", check=False)
                return
            time.sleep(delay)
        raise RuntimeAdapterError(f"launch agent did not start: {label}")

    def _wait_core_doctor(self, sock_path: Path, expected_version: str, expected_commit: str, timeout: float = 60.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_doctor: dict[str, Any] | None = None
        last_error: str | None = None
        while time.monotonic() < deadline:
            try:
                doctor = call_core_socket(sock_path, "doctor", timeout=5.0)
                last_doctor = doctor
                if doctor.get("core") == expected_version and doctor.get("commit") == expected_commit:
                    return doctor
            except (OSError, ValueError, RuntimeAdapterError) as exc:
                last_error = str(exc)
            time.sleep(0.5)
        raise RuntimeAdapterError(
            f"butler-core daemon did not reach version={expected_version} commit={expected_commit} within {int(timeout)}s "
            f"(last_doctor={last_doctor!r}, last_error={last_error!r})"
        )

    def _wait_ambient_status(self, sock_path: Path, expected_version: str, expected_commit: str, timeout: float = 60.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_status: dict[str, Any] | None = None
        last_error: str | None = None
        while time.monotonic() < deadline:
            try:
                status = call_ambient_socket(sock_path, "status", timeout=5.0)
                last_status = status
                if status.get("version") == expected_version and status.get("commit") == expected_commit:
                    return status
            except (OSError, ValueError, RuntimeAdapterError) as exc:
                last_error = str(exc)
            time.sleep(0.5)
        raise RuntimeAdapterError(
            f"ambient-awareness daemon did not reach version={expected_version} commit={expected_commit} within {int(timeout)}s "
            f"(last_status={last_status!r}, last_error={last_error!r})"
        )

    # ---- butler-core ----

    def build_and_install_core(
        self,
        *,
        exported_root: Path,
        home: Path,
        commit_sha: str,
        backup_dir: Path,
        previous_runtime: dict[str, Any] | None,
        install_bridge: bool = False,
    ) -> dict[str, Any]:
        os.umask(0o077)
        core_src = exported_root / "implementation/butler-core"
        expected_version = read_package_version(core_src / "butler_core/__init__.py")
        launcher_src = core_src / "native/launcher.swift"
        launcher_source_sha = sha256_file(launcher_src)

        runtime_dir = home / ".openclaw/tools/butler-core"
        state_dir = home / ".local/share/butler-core"
        app_dir = runtime_dir / "ButlerCore.app"
        plist_path = home / "Library/LaunchAgents" / f"{CORE_LABEL}.plist"
        openclaw_config = home / ".openclaw/openclaw.json"
        runtime_config_path = state_dir / "runtime.json"
        sock_path = state_dir / "core.sock"

        python_base = _resolve_python_binary(self.env)

        # Build wheel + launcher inside isolated exported_root with embedded BUILD_COMMIT.
        self._run("make", "-C", core_src, "build", f"PYTHON={python_base}", f"BUILD_COMMIT={commit_sha}", timeout=300)
        wheels = sorted((core_src / "build/wheels").glob("butler_core-*.whl"), key=lambda p: p.stat().st_mtime)
        if not wheels:
            raise RuntimeAdapterError("butler-core build produced no wheel")
        wheel = wheels[-1]
        wheel_sha = sha256_file(wheel)

        # Capture pre-deploy active policy config version before touching anything (falling back to read-only SQLite
        # when the daemon is stopped during a recovery deploy).
        pre_active_config = None
        try:
            pre_active_config = call_core_socket(sock_path, "doctor", timeout=5.0).get("config")
        except (OSError, ValueError, RuntimeAdapterError):
            db_path = state_dir / "core.sqlite3"
            if db_path.is_file():
                import sqlite3
                try:
                    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                    try:
                        row = con.execute("SELECT value FROM meta WHERE key='active_config'").fetchone()
                        if row and row[0] is not None:
                            pre_active_config = int(row[0])
                    finally:
                        con.close()
                except (OSError, ValueError, sqlite3.Error):
                    pass

        runtime_dir.mkdir(parents=True, exist_ok=True)
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (state_dir / "logs").mkdir(exist_ok=True)

        # Back up generated targets before overwriting.
        for rel in (
            ".openclaw/tools/butler-core/bin/butler-core",
            ".openclaw/workspace-butler/bin/butler-core",
            f"Library/LaunchAgents/{CORE_LABEL}.plist",
            ".local/share/butler-core/runtime.json",
            ".local/share/butler-core/config-generated.json",
        ):
            backup_target(home, rel, backup_dir)

        # Ensure venv and install wheel built from commit_sha.
        self._run("uv", "venv", "--allow-existing", "--system-site-packages", "--python", python_base, runtime_dir / ".venv")
        venv_python = runtime_dir / ".venv/bin/python"
        self._run("uv", "pip", "install", "--python", venv_python, "--no-deps", "--reinstall", wheel)

        # Preserve ButlerCore.app TCC identity unless missing or launcher.swift hash changed from previous deploy.
        prev_launcher_sha = (previous_runtime or {}).get("launcher_source_sha256")
        launcher_bin = app_dir / "Contents/MacOS/ButlerCore"
        need_rebuild_app = (not launcher_bin.is_file()) or (
            isinstance(prev_launcher_sha, str) and prev_launcher_sha != launcher_source_sha
        )
        if need_rebuild_app:
            backup_target(home, ".openclaw/tools/butler-core/ButlerCore.app", backup_dir)
            contents = app_dir / "Contents"
            (contents / "MacOS").mkdir(parents=True, exist_ok=True)
            info = {
                "CFBundleIdentifier": CORE_LABEL,
                "CFBundleName": "Butler Core",
                "CFBundleExecutable": "ButlerCore",
                "CFBundlePackageType": "APPL",
                "LSUIElement": True,
                "LSBackgroundOnly": True,
            }
            (contents / "Info.plist").write_bytes(plistlib.dumps(info))
            shutil.copy2(core_src / "build/ButlerCore", launcher_bin)
            self._run("codesign", "--force", "--sign", "-", "--identifier", CORE_LABEL, app_dir)

        # CLI wrappers.
        wrapper_bytes = f'#!/bin/sh\nexec "{venv_python}" -m butler_core.cli "$@"\n'.encode("utf-8")
        atomic_write_bytes(runtime_dir / "bin/butler-core", wrapper_bytes, mode=0o755)
        atomic_write_bytes(home / ".openclaw/workspace-butler/bin/butler-core", wrapper_bytes, mode=0o755)

        # Bridge node_modules symlink.
        bridge_modules = runtime_dir / "bridge/node_modules"
        bridge_modules.mkdir(parents=True, exist_ok=True)
        oc_link = bridge_modules / "openclaw"
        if not oc_link.is_symlink() and not oc_link.exists():
            oc_link.symlink_to("/opt/homebrew/lib/node_modules/openclaw")

        # Load runtime.py and deploy.py helpers from exported commit (never from dirty working tree!).
        rt_mod = _load_module_from_file("_deploy_exported_core_runtime", core_src / "butler_core/runtime.py")
        rt_mod.write_config(runtime_config_path, home=home, env=self.env, openclaw=openclaw_config)

        # Stage policy config ONLY (NEVER auto-activate on existing state!).
        if str(core_src) not in sys.path:
            sys.path.insert(0, str(core_src))
        deploy_mod = _load_module_from_file("_deploy_exported_core_deploy", core_src / "deploy.py")
        deploy_mod.HOME = home
        deploy_mod.STATE = state_dir
        deploy_mod.OPENCLAW_CONFIG = openclaw_config

        has_state = (state_dir / "core.sqlite3").is_file()
        policy_config_staged = False
        if openclaw_config.is_file():
            content = deploy_mod.desired_config(openclaw=openclaw_config) if has_state else deploy_mod.initial_config(openclaw=openclaw_config)
            if has_state:
                deploy_mod._preserve_owner_overrides(content, deploy_mod._read_active_config(state_dir))
            encoded = (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            atomic_write_bytes(state_dir / "config-generated.json", encoded, mode=0o600)
            if not has_state:
                atomic_write_bytes(state_dir / "bootstrap-config.json", encoded, mode=0o600)
            policy_config_staged = True

        bridge_install_result = None
        if install_bridge:
            bridge_install_result = self._install_bridge(home=home, bridge_dir=runtime_dir / "bridge", openclaw_config=openclaw_config)

        # Write launch agent plist & restart daemon.
        plist = {
            "Label": CORE_LABEL,
            "ProgramArguments": [str(launcher_bin)],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "ExitTimeOut": 30,
            "WorkingDirectory": str(runtime_dir),
            "ProcessType": "Background",
            "StandardOutPath": str(state_dir / "logs/launcher.log"),
            "StandardErrorPath": str(state_dir / "logs/launcher-error.log"),
        }
        atomic_write_bytes(plist_path, plistlib.dumps(plist), mode=0o600)
        self._stop_launch_agent(CORE_LABEL)

        # Read-only offline import of stuck gateway failed-queue metadata if present.
        failed_dir = home / ".openclaw/delivery-queue/failed"
        imported = {"imported": 0, "entries": 0}
        if failed_dir.is_dir():
            entries = deploy_mod.failed_queue_entries(directory=failed_dir)
            if entries:
                listing = state_dir / "failed-queue-import.json"
                atomic_write_json(listing, entries, mode=0o600)
                done = self._run(runtime_dir / "bin/butler-core", "admin", "import-deliveries", listing, "--state", state_dir, check=False)
                if done.returncode != 0:
                    raise RuntimeAdapterError(f"offline delivery import failed: {done.stderr.strip()[-300:]}")
                imported = json.loads(done.stdout) | {"entries": len(entries)}

        self._start_launch_agent(CORE_LABEL, plist_path)
        doctor = self._wait_core_doctor(sock_path, expected_version, commit_sha, timeout=60.0)

        if pre_active_config is not None and doctor.get("config") != pre_active_config:
            raise RuntimeAdapterError(
                f"active policy config changed unexpectedly during deploy ({pre_active_config!r} -> {doctor.get('config')!r}); "
                "policy config activation must be a separate owner action"
            )

        installed_rel = read_venv_release_info(runtime_dir / ".venv", "butler_core") or {}
        if installed_rel.get("commit") != commit_sha or installed_rel.get("version") != expected_version:
            raise RuntimeAdapterError(
                f"installed venv butler_core release info mismatch: got {installed_rel!r}, "
                f"expected version={expected_version!r} commit={commit_sha!r}"
            )

        return {
            "version": expected_version,
            "commit": commit_sha,
            "running_version": doctor.get("core"),
            "running_commit": doctor.get("commit"),
            "active_config": doctor.get("config"),
            "policy_config_staged": policy_config_staged,
            "policy_config_auto_activated": False,
            "wheel_name": wheel.name,
            "wheel_sha256": wheel_sha,
            "launcher_source_sha256": launcher_source_sha,
            "launcher_rebuilt": need_rebuild_app,
            "bridge_install": bridge_install_result,
            "failed_queue_import": imported,
        }

    def _install_bridge(self, *, home: Path, bridge_dir: Path, openclaw_config: Path) -> dict[str, Any]:
        config = json.loads(openclaw_config.read_text(encoding="utf-8"))
        if "butler-core-bridge" in config.get("plugins", {}).get("entries", {}):
            return {"installed": "already"}
        backup = openclaw_config.with_name("openclaw.json.pre-butler-core-bridge")
        if not backup.exists():
            shutil.copy2(openclaw_config, backup)
        node_bin = resolve_node_bin_dir(home, env=self.env)
        env = dict(self.env, HOME=str(home), PATH=build_clean_path(node_bin, self.env.get("PATH", "")))
        openclaw_bin = self.env.get("BUTLER_OPENCLAW_BIN") or shutil.which("openclaw", path=env["PATH"]) or "/opt/homebrew/bin/openclaw"
        if config.get("messages", {}).get("inbound", {}).get("byChannel", {}).get("telegram") != 500:
            self._run(openclaw_bin, "config", "set", "messages.inbound.byChannel.telegram", "500", "--strict-json", extra_env=env)
        done = self._run(openclaw_bin, "plugins", "install", "--link", bridge_dir, extra_env=env)
        return {"installed": True, "output": done.stdout.strip().splitlines()[-3:]}

    def probe_core_runtime(self, *, home: Path) -> dict[str, Any]:
        runtime_dir = home / ".openclaw/tools/butler-core"
        state_dir = home / ".local/share/butler-core"
        sock_path = state_dir / "core.sock"
        doctor = None
        daemon_error = None
        try:
            doctor = call_core_socket(sock_path, "doctor", timeout=5.0)
        except (OSError, ValueError, RuntimeAdapterError) as exc:
            daemon_error = str(exc)

        venv_info = read_venv_release_info(runtime_dir / ".venv", "butler_core")
        return {
            "daemon_reachable": doctor is not None,
            "daemon_error": daemon_error,
            "running_version": doctor.get("core") if doctor else None,
            "running_commit": doctor.get("commit") if doctor else None,
            "active_config": doctor.get("config") if doctor else None,
            "venv_version": venv_info.get("version") if venv_info else None,
            "venv_commit": venv_info.get("commit") if venv_info else None,
            "launcher_app_exists": (runtime_dir / "ButlerCore.app/Contents/MacOS/ButlerCore").is_file(),
            "runtime_cli_exists": (runtime_dir / "bin/butler-core").is_file(),
            "workspace_cli_exists": (home / ".openclaw/workspace-butler/bin/butler-core").is_file(),
            "launch_agent_exists": (home / "Library/LaunchAgents" / f"{CORE_LABEL}.plist").is_file(),
            "runtime_config_exists": (state_dir / "runtime.json").is_file(),
        }

    # ---- ambient-awareness ----

    def preflight_ambient(self, *, home: Path) -> None:
        """Refuse ambient deployment while owner enrollment is active, before touching disk or state."""
        sock_path = home / ".local/share/butler-ambient/ambient.sock"
        try:
            ui_state = call_ambient_socket(sock_path, "ui-state", timeout=5.0)
        except (OSError, ValueError, RuntimeAdapterError):
            return
        stage = ui_state.get("voice", {}).get("owner_setup", {}).get("stage")
        if stage in {"authenticating", "recording", "validating"}:
            raise RuntimeAdapterError(f"owner enrollment in progress (stage={stage!r}); refusing deployment")

    def build_and_install_ambient(
        self,
        *,
        exported_root: Path,
        home: Path,
        commit_sha: str,
        backup_dir: Path,
        previous_runtime: dict[str, Any] | None,
    ) -> dict[str, Any]:
        os.umask(0o077)
        core_src = exported_root / "implementation/butler-core"
        ambient_src = exported_root / "implementation/ambient-awareness"
        expected_core_version = read_package_version(core_src / "butler_core/__init__.py")
        expected_ambient_version = read_package_version(ambient_src / "butler_ambient/__init__.py")
        launcher_src = ambient_src / "butler_ambient/native/launcher.swift"
        launcher_source_sha = sha256_file(launcher_src)

        runtime_dir = home / ".openclaw/tools/ambient-awareness"
        state_dir = home / ".local/share/butler-ambient"
        app_dir = runtime_dir / "ButlerAwareness.app"
        ui_dest = home / "Applications/Butler.app"
        plist_path = home / "Library/LaunchAgents" / f"{AMBIENT_LABEL}.plist"
        sock_path = state_dir / "ambient.sock"
        config_path = state_dir / "config.json"

        # Pre-flight: refuse deployment during active owner enrollment; capture attention override handoff.
        attention_handoff = None
        try:
            ui_state = call_ambient_socket(sock_path, "ui-state", timeout=5.0)
            stage = ui_state.get("voice", {}).get("owner_setup", {}).get("stage")
            if stage in {"authenticating", "recording", "validating"}:
                raise RuntimeAdapterError(f"owner enrollment in progress (stage={stage!r}); refusing deployment")
            prev_attention = ui_state.get("voice", {}).get("attention", {})
            selected_mode = prev_attention.get("override")
            if selected_mode in {"busy", "free"}:
                meeting = ui_state.get("voice", {}).get("meeting", {})
                baseline: dict[str, Any] = {"mic-app": meeting.get("apps") or False}
                for key, flag in (("phone-at-ear", "phone_at_ear"), ("talking-to-person", "talking_to_person")):
                    if (prev_attention.get("vision") or {}).get(flag):
                        baseline[key] = True
                attention_handoff = {"mode": selected_mode, "baseline": baseline}
        except RuntimeAdapterError:
            raise
        except (OSError, ValueError):
            pass

        python_base = _resolve_python_binary(self.env)

        # Build BOTH butler_core and butler_ambient wheels + native helpers + Butler.app in exported_root.
        self._run("make", "-C", core_src, "build", f"PYTHON={python_base}", f"BUILD_COMMIT={commit_sha}", timeout=300)
        self._run("make", "-C", ambient_src, "build", f"PYTHON={python_base}", f"BUILD_COMMIT={commit_sha}", timeout=300)

        core_wheels = sorted((core_src / "build/wheels").glob("butler_core-*.whl"), key=lambda p: p.stat().st_mtime)
        ambient_wheels = sorted((ambient_src / "build/wheels").glob("butler_ambient-*.whl"), key=lambda p: p.stat().st_mtime)
        if not core_wheels or not ambient_wheels:
            raise RuntimeAdapterError("ambient-awareness build did not produce both butler_core and butler_ambient wheels")
        core_wheel = core_wheels[-1]
        ambient_wheel = ambient_wheels[-1]

        built_ui_app = ambient_src / "build/Butler.app"
        built_ui_binary_sha = sha256_file(built_ui_app / "Contents/MacOS/Butler")

        # Locate speexdsp dylib.
        aec_library = next(
            (p for p in (Path("/opt/homebrew/lib/libspeexdsp.1.dylib"), Path("/usr/local/lib/libspeexdsp.1.dylib")) if p.is_file()),
            None,
        )
        if aec_library is None:
            raise RuntimeAdapterError("Local echo processing requires speexdsp 1.2.1 (brew install speexdsp)")

        # Back up targets before modification.
        for rel in (
            "Applications/Butler.app",
            ".openclaw/tools/ambient-awareness/bin/butler-ambient",
            ".openclaw/workspace-butler/bin/butler-ambient",
            ".openclaw/workspace-butler/config/mcporter.json",
            f"Library/LaunchAgents/{AMBIENT_LABEL}.plist",
            ".local/share/butler-ambient/config.json",
        ):
            backup_target(home, rel, backup_dir)

        runtime_dir.mkdir(parents=True, exist_ok=True)
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (state_dir / "logs").mkdir(exist_ok=True)
        (runtime_dir / "native").mkdir(exist_ok=True)

        # Stop running daemon and stray UI process owned by current user.
        self._stop_launch_agent(AMBIENT_LABEL)
        ui_executable_path = str(ui_dest / "Contents/MacOS/Butler")
        ps_out = self._run("ps", "-axo", "pid=,uid=,comm=", check=False).stdout
        for line in ps_out.splitlines():
            fields = line.strip().split(None, 2)
            if len(fields) == 3 and fields[1] == str(os.getuid()) and fields[2] == ui_executable_path:
                try:
                    os.kill(int(fields[0]), signal.SIGTERM)
                except OSError:
                    pass

        # Update runtime venv with BOTH wheels built from commit_sha (+ sensing deps if missing).
        self._run("uv", "venv", "--allow-existing", "--system-site-packages", "--python", python_base, runtime_dir / ".venv")
        venv_python = runtime_dir / ".venv/bin/python"
        pip_args: list[str | Path] = ["uv", "pip", "install", "--python", venv_python, "--no-deps", "--reinstall", core_wheel, ambient_wheel]
        sensing_check = self._run(venv_python, "-I", "-c", "import cv2, resemblyzer, webrtcvad", check=False)
        if sensing_check.returncode != 0:
            pip_args.extend(SENSING_PINNED_DEPS)
        self._run(*pip_args, timeout=300)

        # Ensure turn-env exists if not already present.
        turn_env = runtime_dir / "turn-env"
        if not (turn_env / "bin/python").is_file():
            self._run("uv", "venv", "--allow-existing", "--python", python_base, turn_env)
            self._run("uv", "pip", "install", "--python", turn_env / "bin/python", "pipecat-ai[local-smart-turn,silero]==1.14.0", timeout=600)

        # Atomically install all 6 native Swift helpers + libspeexdsp.
        native_hashes: dict[str, str] = {}
        for helper in AMBIENT_NATIVE_HELPERS:
            src_bin = ambient_src / "build" / helper
            dest_bin = runtime_dir / "native" / helper
            native_hashes[helper] = atomic_write_bytes(dest_bin, src_bin.read_bytes(), mode=0o755)
        atomic_write_bytes(runtime_dir / "native/libspeexdsp.1.dylib", aec_library.read_bytes(), mode=0o755)

        # Preserve ButlerAwareness.app TCC identity unless missing or launcher.swift hash changed.
        prev_launcher_sha = (previous_runtime or {}).get("launcher_source_sha256")
        launcher_bin = app_dir / "Contents/MacOS/ButlerAwareness"
        need_rebuild_app = (not launcher_bin.is_file()) or (
            isinstance(prev_launcher_sha, str) and prev_launcher_sha != launcher_source_sha
        )
        if need_rebuild_app:
            backup_target(home, ".openclaw/tools/ambient-awareness/ButlerAwareness.app", backup_dir)
            contents = app_dir / "Contents"
            (contents / "MacOS").mkdir(parents=True, exist_ok=True)
            info = {
                "CFBundleIdentifier": AMBIENT_LABEL,
                "CFBundleName": "Butler Awareness",
                "CFBundleExecutable": "ButlerAwareness",
                "CFBundlePackageType": "APPL",
                "LSUIElement": True,
                "NSCameraUsageDescription": "Butler проверяет согласованных участников и записывает окружение только при разрешении.",
                "NSMicrophoneUsageDescription": "Butler проверяет участников по голосу и анализирует звук только локально.",
            }
            (contents / "Info.plist").write_bytes(plistlib.dumps(info))
            shutil.copy2(ambient_src / "build/ButlerAwareness", launcher_bin)
            self._run("codesign", "--force", "--sign", "-", "--identifier", AMBIENT_LABEL, app_dir)

        # Install Butler.app UI via exported build_app.install().
        build_app_mod = _load_module_from_file("_deploy_exported_build_app", ambient_src / "build_app.py")
        ui_executable = build_app_mod.install(built_ui_app, ui_dest)

        # CLI wrappers.
        wrapper_bytes = (
            f'#!/bin/sh\nexec "{venv_python}" -m butler_ambient.cli --state "{state_dir}" --config "{config_path}" "$@"\n'
        ).encode("utf-8")
        cli_cmd = runtime_dir / "bin/butler-ambient"
        atomic_write_bytes(cli_cmd, wrapper_bytes, mode=0o700)
        atomic_write_bytes(home / ".openclaw/workspace-butler/bin/butler-ambient", wrapper_bytes, mode=0o700)

        # Update mcporter.json butler-ambient entry ONLY (preserving other MCP servers!).
        mcporter_path = home / ".openclaw/workspace-butler/config/mcporter.json"
        if mcporter_path.is_file():
            mcporter_cfg = json.loads(mcporter_path.read_text(encoding="utf-8"))
        else:
            mcporter_cfg = {"mcpServers": {}}
        if not isinstance(mcporter_cfg, dict):
            mcporter_cfg = {"mcpServers": {}}
        mcporter_cfg.setdefault("mcpServers", {})["butler-ambient"] = {"command": str(cli_cmd), "args": ["mcp"]}
        atomic_write_json(mcporter_path, mcporter_cfg, mode=0o600)

        # Preserve config.json owner settings & quiet restart hidden flag.
        hidden_present = False
        old_hidden = None
        if config_path.is_file():
            cfg_values = json.loads(config_path.read_text(encoding="utf-8"))
            hidden_present = "panel_start_hidden" in cfg_values
            old_hidden = cfg_values.get("panel_start_hidden")
            cfg_values["panel_helper"] = str(ui_executable)
            cfg_values.setdefault("owner_cli", str(cli_cmd))
            cfg_values.setdefault("audio_helper", str(runtime_dir / "native/butler-audio"))
            cfg_values.setdefault("turn_python", str(turn_env / "bin/python"))
            cfg_values.setdefault("vault", str(home / "Documents/KnowledgeDB"))
            cfg_values.setdefault("workspace", str(home / ".openclaw/workspace-butler"))
            cfg_values.setdefault("butler_workspace", str(home / ".openclaw/workspace-butler"))
            cfg_values.setdefault("feedback_metadata", str(home / ".local/share/butler-core/conversation.sqlite3"))
            cfg_values.setdefault("require_rule_authorization", True)
            cfg_values["panel_start_hidden"] = True
            if attention_handoff is not None:
                cfg_values["attention_override_handoff"] = attention_handoff
            atomic_write_json(config_path, cfg_values, mode=0o600)

        # Dialogue Ollama launch agent.
        dialogue_mod = _load_module_from_file("_deploy_exported_dialogue_server", ambient_src / "dialogue_server.py")
        dialogue_bg = dialogue_mod.configure_background(home)
        dialogue_install = dialogue_mod.install(home)

        # LaunchAgent plist & restart.
        plist = {
            "Label": AMBIENT_LABEL,
            "ProgramArguments": [str(launcher_bin)],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "ExitTimeOut": 30,
            "WorkingDirectory": str(runtime_dir),
            "ProcessType": "Interactive",
            "StandardOutPath": str(state_dir / "logs/launcher.log"),
            "StandardErrorPath": str(state_dir / "logs/launcher-error.log"),
        }
        atomic_write_bytes(plist_path, plistlib.dumps(plist), mode=0o600)
        try:
            self._start_launch_agent(AMBIENT_LABEL, plist_path)
            status = self._wait_ambient_status(sock_path, expected_ambient_version, commit_sha, timeout=60.0)
        finally:
            # Always restore panel_start_hidden and clear one-shot attention_override_handoff even if startup fails.
            if config_path.is_file():
                cfg_values = json.loads(config_path.read_text(encoding="utf-8"))
                if hidden_present:
                    cfg_values["panel_start_hidden"] = old_hidden
                else:
                    cfg_values.pop("panel_start_hidden", None)
                cfg_values.pop("attention_override_handoff", None)
                atomic_write_json(config_path, cfg_values, mode=0o600)

        # Verify Butler.app Info.plist & binary SHA + installed venv _release.json files.
        ui_info = read_app_bundle_info(ui_dest)
        if ui_info["version"] != expected_ambient_version or ui_info["commit"] != commit_sha:
            raise RuntimeAdapterError(
                f"Butler.app Info.plist mismatch: got version={ui_info['version']!r} commit={ui_info['commit']!r}, "
                f"expected version={expected_ambient_version!r} commit={commit_sha!r}"
            )
        if ui_info["binary_sha256"] != built_ui_binary_sha:
            raise RuntimeAdapterError("installed Butler.app binary SHA-256 differs from built UI binary")

        ambient_rel = read_venv_release_info(runtime_dir / ".venv", "butler_ambient") or {}
        core_rel = read_venv_release_info(runtime_dir / ".venv", "butler_core") or {}
        if ambient_rel.get("commit") != commit_sha or ambient_rel.get("version") != expected_ambient_version:
            raise RuntimeAdapterError(f"installed venv butler_ambient release info mismatch: {ambient_rel!r}")
        if core_rel.get("commit") != commit_sha or core_rel.get("version") != expected_core_version:
            raise RuntimeAdapterError(f"installed venv butler_core release info mismatch: {core_rel!r}")

        return {
            "version": expected_ambient_version,
            "core_version": expected_core_version,
            "commit": commit_sha,
            "running_version": status.get("version"),
            "running_commit": status.get("commit"),
            "wheel_name": ambient_wheel.name,
            "wheel_sha256": sha256_file(ambient_wheel),
            "core_wheel_name": core_wheel.name,
            "core_wheel_sha256": sha256_file(core_wheel),
            "launcher_source_sha256": launcher_source_sha,
            "launcher_rebuilt": need_rebuild_app,
            "ui_app_version": ui_info["version"],
            "ui_app_commit": ui_info["commit"],
            "ui_binary_sha256": ui_info["binary_sha256"],
            "native_helpers_sha256": native_hashes,
            "dialogue_background": dialogue_bg,
            "dialogue_install": dialogue_install,
        }

    def probe_ambient_runtime(self, *, home: Path) -> dict[str, Any]:
        runtime_dir = home / ".openclaw/tools/ambient-awareness"
        state_dir = home / ".local/share/butler-ambient"
        sock_path = state_dir / "ambient.sock"
        status = None
        daemon_error = None
        try:
            status = call_ambient_socket(sock_path, "status", timeout=5.0)
        except (OSError, ValueError, RuntimeAdapterError) as exc:
            daemon_error = str(exc)

        ambient_rel = read_venv_release_info(runtime_dir / ".venv", "butler_ambient")
        core_rel = read_venv_release_info(runtime_dir / ".venv", "butler_core")
        ui_info = read_app_bundle_info(home / "Applications/Butler.app")

        native_hashes: dict[str, str | None] = {}
        for helper in AMBIENT_NATIVE_HELPERS:
            path = runtime_dir / "native" / helper
            native_hashes[helper] = sha256_file(path) if path.is_file() else None

        mcporter_ok = False
        mcporter_path = home / ".openclaw/workspace-butler/config/mcporter.json"
        if mcporter_path.is_file():
            try:
                cfg = json.loads(mcporter_path.read_text(encoding="utf-8"))
                entry = (cfg.get("mcpServers") or {}).get("butler-ambient")
                mcporter_ok = (
                    isinstance(entry, dict)
                    and entry.get("command") == str(runtime_dir / "bin/butler-ambient")
                    and entry.get("args") == ["mcp"]
                )
            except (OSError, ValueError):
                mcporter_ok = False

        return {
            "daemon_reachable": status is not None,
            "daemon_error": daemon_error,
            "running_version": status.get("version") if status else None,
            "running_commit": status.get("commit") if status else None,
            "venv_ambient_version": ambient_rel.get("version") if ambient_rel else None,
            "venv_ambient_commit": ambient_rel.get("commit") if ambient_rel else None,
            "venv_core_version": core_rel.get("version") if core_rel else None,
            "venv_core_commit": core_rel.get("commit") if core_rel else None,
            "ui_app": ui_info,
            "native_helpers_sha256": native_hashes,
            "libspeexdsp_exists": (runtime_dir / "native/libspeexdsp.1.dylib").is_file(),
            "launcher_app_exists": (runtime_dir / "ButlerAwareness.app/Contents/MacOS/ButlerAwareness").is_file(),
            "runtime_cli_exists": (runtime_dir / "bin/butler-ambient").is_file(),
            "workspace_cli_exists": (home / ".openclaw/workspace-butler/bin/butler-ambient").is_file(),
            "mcporter_entry_ok": mcporter_ok,
            "launch_agent_exists": (home / "Library/LaunchAgents" / f"{AMBIENT_LABEL}.plist").is_file(),
        }

    # ---- shared-assets ----

    def kick_userbot_if_loaded(self, *, home: Path) -> dict[str, Any]:
        if self.env.get("BUTLER_DEPLOY_SKIP_LAUNCHCTL") == "1":
            return {"kicked": False, "reason": "skipped_by_env"}
        service = f"gui/{os.getuid()}/{USERBOT_LABEL}"
        probe = self._run("launchctl", "print", service, check=False)
        if probe.returncode != 0:
            return {"kicked": False, "reason": "not_loaded"}
        self._run("launchctl", "kickstart", "-k", service, check=True)
        return {"kicked": True, "service": service}

    # ---- bamberg-edition ----

    def verify_bamberg_edition(self, *, home: Path, expected_edition: dict[str, Any]) -> dict[str, Any]:
        workspace = home / ".openclaw/workspace-bamberg-news"
        script = (
            "import json, sys; "
            "from pathlib import Path; "
            "ws = Path(sys.argv[1]); "
            "sys.path.insert(0, str(ws)); "
            "from lib import bamberg_news; "
            "print(json.dumps(bamberg_news.load_edition_settings(workspace=ws)))"
        )
        python_bin = _resolve_python_binary(self.env)
        done = self._run(python_bin, "-I", "-c", script, workspace, check=False, timeout=30)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip()[-300:]
            raise RuntimeAdapterError(f"bamberg_news.load_edition_settings() failed: {detail}")
        loaded = json.loads(done.stdout)
        for field in ("edition_id", "persona", "default_profile", "branding", "notify_label", "timezone", "paths", "tts", "output_routing"):
            if loaded.get(field) != expected_edition.get(field):
                raise RuntimeAdapterError(
                    f"loaded Bamberg edition.json field {field!r} mismatch: got {loaded.get(field)!r}, expected {expected_edition.get(field)!r}"
                )
        return {"edition_id": loaded.get("edition_id"), "timezone": loaded.get("timezone"), "verified": True}
