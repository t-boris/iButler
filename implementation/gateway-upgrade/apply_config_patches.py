#!/usr/bin/env python3
"""Apply and verify post-doctor OpenClaw v2026.12.4 configuration invariants.

Ensures:
- WhatsApp and wildcard Telegram fallback bindings injected by doctor are stripped
- agents.defaults.systemAgent / authInheritance, talk.agentId, and telegram.defaultAccount point to butler
- WhatsApp passive invariants (sendPolicy deny, sendReadReceipts=false, messages.inbound.byChannel.whatsapp=0)
- plugins.allow keeps explicit pin without retired phone-control/webhooks or unrequested skill-workshop
- Native Gateway HTTP hooks configured at /plugins/webhooks with tetyana-dyck-ci.mjs transform
- gateway.bind == "loopback"
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any


HERE = Path(__file__).resolve().parent
DEFAULT_TRANSFORM_SRC = HERE / "hooks" / "tetyana-dyck-ci.mjs"
TRANSFORM_REL_DEST = Path("hooks") / "transforms" / "tetyana-dyck-ci.mjs"

RETIRED_OR_UNWANTED_PLUGINS = frozenset({"phone-control", "webhooks", "skill-workshop"})
RETIRED_PLUGIN_ENTRIES = ("webhooks", "phone-control")

WHATSAPP_DENY_RULE = {"action": "deny", "match": {"channel": "whatsapp"}}

TETYANA_HOOK_MAPPING: dict[str, Any] = {
    "id": "tetyana-dyck-ci",
    "match": {"path": "tetyana-dyck-ci"},
    "action": "wake",
    "agentId": "tetyana-dyck",
    "wakeMode": "now",
    "transform": {"module": "tetyana-dyck-ci.mjs"},
}


def _is_unwanted_binding(binding: Any) -> bool:
    if not isinstance(binding, dict):
        return False
    match = binding.get("match")
    if not isinstance(match, dict):
        return False
    channel = match.get("channel")
    if channel == "whatsapp":
        return True
    if channel == "telegram" and match.get("accountId") == "*":
        return True
    return False


def _has_butler_agent(cfg: dict[str, Any]) -> bool:
    agents = cfg.get("agents")
    if not isinstance(agents, dict):
        return False
    entries = agents.get("entries")
    return isinstance(entries, dict) and "butler" in entries


def _has_butler_telegram(cfg: dict[str, Any]) -> bool:
    channels = cfg.get("channels")
    if not isinstance(channels, dict):
        return False
    telegram = channels.get("telegram")
    if not isinstance(telegram, dict):
        return False
    accounts = telegram.get("accounts")
    return isinstance(accounts, dict) and "butler" in accounts


def patch_config_dict(raw_cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a new config dict with all v2026.12.4 post-doctor invariants applied."""
    cfg = copy.deepcopy(raw_cfg)

    # 1. Strip WhatsApp bindings and wildcard Telegram bindings.
    if isinstance(cfg.get("bindings"), list):
        cfg["bindings"] = [b for b in cfg["bindings"] if not _is_unwanted_binding(b)]

    # 2. Ensure butler owns systemAgent & authInheritance when butler exists in agents.entries.
    if _has_butler_agent(cfg):
        defaults = cfg["agents"].setdefault("defaults", {})
        if isinstance(defaults, dict):
            defaults["systemAgent"] = {"agentId": "butler"}
            defaults["authInheritance"] = {"agentId": "butler"}

    # 3. Ensure talk.agentId == "butler" if talk dict exists.
    if isinstance(cfg.get("talk"), dict):
        cfg["talk"]["agentId"] = "butler"

    # 4. Ensure channels.telegram.defaultAccount == "butler" when butler exists in accounts.
    if _has_butler_telegram(cfg):
        cfg["channels"]["telegram"]["defaultAccount"] = "butler"

    # 5. Ensure session.sendPolicy.rules denies outbound whatsapp.
    session = cfg.setdefault("session", {})
    if isinstance(session, dict):
        send_policy = session.setdefault("sendPolicy", {})
        if isinstance(send_policy, dict):
            rules = send_policy.setdefault("rules", [])
            if isinstance(rules, list) and WHATSAPP_DENY_RULE not in rules:
                rules.append(copy.deepcopy(WHATSAPP_DENY_RULE))

    # 6. WhatsApp passive settings and retired debounceMs cleanup.
    channels = cfg.setdefault("channels", {})
    if isinstance(channels, dict):
        whatsapp = channels.setdefault("whatsapp", {})
        if isinstance(whatsapp, dict):
            whatsapp["sendReadReceipts"] = False
            whatsapp.pop("debounceMs", None)

    messages = cfg.setdefault("messages", {})
    if isinstance(messages, dict):
        inbound = messages.setdefault("inbound", {})
        if isinstance(inbound, dict):
            by_channel = inbound.setdefault("byChannel", {})
            if isinstance(by_channel, dict):
                by_channel["whatsapp"] = 0

    # 7. Pinned plugins.allow & retired plugin entries cleanup.
    plugins = cfg.get("plugins")
    if isinstance(plugins, dict):
        allow = plugins.get("allow")
        if isinstance(allow, list):
            cleaned = sorted({
                item for item in allow
                if isinstance(item, str) and item not in RETIRED_OR_UNWANTED_PLUGINS
            })
            plugins["allow"] = cleaned
        entries = plugins.get("entries")
        if isinstance(entries, dict):
            for retired in RETIRED_PLUGIN_ENTRIES:
                entries.pop(retired, None)

    # 8. Native Gateway HTTP hooks (preserving hooks.internal).
    hooks = cfg.setdefault("hooks", {})
    if isinstance(hooks, dict):
        hooks["enabled"] = True
        hooks["path"] = "/plugins/webhooks"
        hooks["token"] = "${TETYANA_DYCK_CI_SECRET}"
        hooks["allowedAgentIds"] = ["tetyana-dyck"]
        hooks["allowRequestSessionKey"] = False
        existing_mappings = hooks.get("mappings")
        if not isinstance(existing_mappings, list):
            existing_mappings = []
        filtered_mappings = [
            m for m in existing_mappings
            if not (
                isinstance(m, dict)
                and (
                    m.get("id") == "tetyana-dyck-ci"
                    or (isinstance(m.get("match"), dict) and m["match"].get("path") == "tetyana-dyck-ci")
                )
            )
        ]
        filtered_mappings.append(copy.deepcopy(TETYANA_HOOK_MAPPING))
        hooks["mappings"] = filtered_mappings

    # 9. Narrowly trust local loopback proxy (ngrok on 127.0.0.1 / ::1) so 2026.12.4
    # Gateway-authenticated HTTP hooks (/plugins/webhooks/tetyana-dyck-ci) accept
    # X-Forwarded-For from ngrok instead of rejecting with HTTP 403.
    gateway = cfg.setdefault("gateway", {})
    if isinstance(gateway, dict):
        existing_proxies = gateway.get("trustedProxies")
        proxies = [p for p in existing_proxies if isinstance(p, str)] if isinstance(existing_proxies, list) else []
        for loopback_proxy in ("127.0.0.1", "::1"):
            if loopback_proxy not in proxies:
                proxies.append(loopback_proxy)
        gateway["trustedProxies"] = proxies

    return cfg


def evaluate_invariants(
    cfg: dict[str, Any],
    *,
    openclaw_dir: Path,
    transform_src: Path = DEFAULT_TRANSFORM_SRC,
) -> list[dict[str, Any]]:
    """Evaluate every config + transform invariant and return a list of check dicts."""
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "passed": ok, "detail": detail})

    # 1. Bindings
    bindings = cfg.get("bindings", [])
    bad_bindings = [b for b in bindings if _is_unwanted_binding(b)] if isinstance(bindings, list) else []
    add(
        "bindings_clean",
        len(bad_bindings) == 0,
        "no whatsapp or wildcard telegram bindings" if not bad_bindings else f"unwanted bindings present: {bad_bindings}",
    )

    # 2. Butler defaults
    if _has_butler_agent(cfg):
        defaults = cfg.get("agents", {}).get("defaults", {})
        sys_ok = isinstance(defaults, dict) and defaults.get("systemAgent") == {"agentId": "butler"}
        auth_ok = isinstance(defaults, dict) and defaults.get("authInheritance") == {"agentId": "butler"}
        add("system_agent_butler", sys_ok, f"systemAgent={defaults.get('systemAgent') if isinstance(defaults, dict) else None}")
        add("auth_inheritance_butler", auth_ok, f"authInheritance={defaults.get('authInheritance') if isinstance(defaults, dict) else None}")

    # 3. Talk
    if isinstance(cfg.get("talk"), dict):
        talk_ok = cfg["talk"].get("agentId") == "butler"
        add("talk_agent_butler", talk_ok, f"talk.agentId={cfg['talk'].get('agentId')}")

    # 4. Telegram defaultAccount
    if _has_butler_telegram(cfg):
        tg_default = cfg.get("channels", {}).get("telegram", {}).get("defaultAccount")
        add("telegram_default_account_butler", tg_default == "butler", f"defaultAccount={tg_default}")

    # 5. WhatsApp sendPolicy
    rules = cfg.get("session", {}).get("sendPolicy", {}).get("rules", [])
    deny_ok = isinstance(rules, list) and WHATSAPP_DENY_RULE in rules
    add("whatsapp_send_policy_deny", deny_ok, "whatsapp deny rule present" if deny_ok else "missing whatsapp deny rule")

    # 6. WhatsApp passive config
    wa = cfg.get("channels", {}).get("whatsapp", {})
    read_receipts_ok = isinstance(wa, dict) and wa.get("sendReadReceipts") is False
    debounce_removed = isinstance(wa, dict) and "debounceMs" not in wa
    inbound_wa = cfg.get("messages", {}).get("inbound", {}).get("byChannel", {}).get("whatsapp")
    add("whatsapp_send_read_receipts_false", read_receipts_ok, f"sendReadReceipts={wa.get('sendReadReceipts') if isinstance(wa, dict) else None}")
    add("whatsapp_debounce_ms_removed", debounce_removed, "debounceMs absent" if debounce_removed else "deprecated debounceMs still present")
    add("whatsapp_inbound_debounce_zero", inbound_wa == 0, f"messages.inbound.byChannel.whatsapp={inbound_wa}")

    # 7. Plugins allowlist & retired entries
    plugins = cfg.get("plugins", {})
    allow = plugins.get("allow") if isinstance(plugins, dict) else None
    if isinstance(allow, list):
        forbidden_present = [p for p in allow if p in RETIRED_OR_UNWANTED_PLUGINS]
        sorted_deduped = allow == sorted(set(allow))
        add(
            "plugins_allow_pinned_clean",
            not forbidden_present and sorted_deduped,
            "pinned allowlist clean & sorted"
            if (not forbidden_present and sorted_deduped)
            else f"forbidden={forbidden_present}, sorted_deduped={sorted_deduped}",
        )
    else:
        add("plugins_allow_pinned_clean", False, "plugins.allow missing or not a list")

    entries = plugins.get("entries", {}) if isinstance(plugins, dict) else {}
    retired_entries = [k for k in RETIRED_PLUGIN_ENTRIES if isinstance(entries, dict) and k in entries]
    add(
        "retired_plugin_entries_removed",
        not retired_entries,
        "retired plugin entries absent" if not retired_entries else f"still present: {retired_entries}",
    )

    # 8. Native Gateway HTTP hooks
    hooks = cfg.get("hooks", {})
    mappings = hooks.get("mappings", []) if isinstance(hooks, dict) else []
    hooks_ok = (
        isinstance(hooks, dict)
        and hooks.get("enabled") is True
        and hooks.get("path") == "/plugins/webhooks"
        and hooks.get("token") == "${TETYANA_DYCK_CI_SECRET}"
        and hooks.get("allowedAgentIds") == ["tetyana-dyck"]
        and hooks.get("allowRequestSessionKey") is False
        and isinstance(mappings, list)
        and TETYANA_HOOK_MAPPING in mappings
    )
    add(
        "native_hooks_tetyana_dyck_ci",
        hooks_ok,
        "hooks configured at /plugins/webhooks -> tetyana-dyck-ci.mjs" if hooks_ok else "hooks configuration incomplete or mismatched",
    )

    # 9. Transform file installed & byte-identical
    dest_transform = openclaw_dir / TRANSFORM_REL_DEST
    if not transform_src.is_file():
        add("webhook_transform_installed", False, f"source transform missing: {transform_src}")
    elif not dest_transform.is_file():
        add("webhook_transform_installed", False, f"transform not installed at {dest_transform}")
    else:
        same = transform_src.read_bytes() == dest_transform.read_bytes()
        add(
            "webhook_transform_installed",
            same,
            f"byte-identical at {dest_transform}" if same else f"content mismatch at {dest_transform}",
        )

    # 10. Gateway bind loopback & trustedProxies for local ngrok ingress
    gw = cfg.get("gateway", {}) if isinstance(cfg.get("gateway"), dict) else {}
    bind = gw.get("bind")
    add("gateway_bind_loopback", bind == "loopback", f"gateway.bind={bind!r}")
    trusted = gw.get("trustedProxies")
    trusted_ok = isinstance(trusted, list) and "127.0.0.1" in trusted and "::1" in trusted
    add("gateway_trusted_proxies_loopback", trusted_ok, f"gateway.trustedProxies={trusted!r}")

    return checks


def _atomic_write_json(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_copy(src: Path, dest: Path, mode: int = 0o644) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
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


def run_apply(
    config_path: Path,
    *,
    openclaw_dir: Path | None = None,
    transform_src: Path = DEFAULT_TRANSFORM_SRC,
) -> dict[str, Any]:
    config_path = config_path.expanduser().resolve()
    state_dir = (openclaw_dir.expanduser().resolve() if openclaw_dir else config_path.parent)
    if not config_path.is_file():
        return {"passed": False, "error": f"Config file not found: {config_path}", "checks": []}
    if not transform_src.is_file():
        return {"passed": False, "error": f"Transform source not found: {transform_src}", "checks": []}

    original = json.loads(config_path.read_text(encoding="utf-8"))
    patched = patch_config_dict(original)

    config_changed = patched != original
    backup_path = config_path.with_name(config_path.name + ".pre-gateway-upgrade-patch.bak")
    backup_created = False
    if config_changed:
        if not backup_path.exists():
            shutil.copy2(config_path, backup_path)
            os.chmod(backup_path, 0o600)
            backup_created = True
        _atomic_write_json(config_path, patched, mode=0o600)

    dest_transform = state_dir / TRANSFORM_REL_DEST
    transform_changed = (not dest_transform.is_file()) or (dest_transform.read_bytes() != transform_src.read_bytes())
    if transform_changed:
        _atomic_copy(transform_src, dest_transform, mode=0o644)

    checks = evaluate_invariants(patched, openclaw_dir=state_dir, transform_src=transform_src)
    passed = all(c["passed"] for c in checks)
    return {
        "passed": passed,
        "config_path": str(config_path),
        "config_changed": config_changed,
        "backup_path": str(backup_path) if backup_path.exists() else None,
        "backup_created": backup_created,
        "transform_path": str(dest_transform),
        "transform_changed": transform_changed,
        "checks": checks,
    }


def run_check(
    config_path: Path,
    *,
    openclaw_dir: Path | None = None,
    transform_src: Path = DEFAULT_TRANSFORM_SRC,
) -> dict[str, Any]:
    config_path = config_path.expanduser().resolve()
    state_dir = (openclaw_dir.expanduser().resolve() if openclaw_dir else config_path.parent)
    if not config_path.is_file():
        return {"passed": False, "error": f"Config file not found: {config_path}", "checks": []}

    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    checks = evaluate_invariants(cfg, openclaw_dir=state_dir, transform_src=transform_src)
    return {
        "passed": all(c["passed"] for c in checks),
        "config_path": str(config_path),
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path.home() / ".openclaw" / "openclaw.json",
        help="Path to openclaw.json (default: ~/.openclaw/openclaw.json)",
    )
    parser.add_argument(
        "--openclaw-dir",
        type=Path,
        default=None,
        help="Path to OpenClaw state directory (default: parent of --config)",
    )
    parser.add_argument(
        "--transform-src",
        type=Path,
        default=DEFAULT_TRANSFORM_SRC,
        help="Source path for tetyana-dyck-ci.mjs webhook transform",
    )
    parser.add_argument("--check", action="store_true", help="Verify invariants without writing")
    parser.add_argument("--apply", action="store_true", help="Apply invariants atomically with backup")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    if args.apply:
        result = run_apply(args.config, openclaw_dir=args.openclaw_dir, transform_src=args.transform_src)
    else:
        result = run_check(args.config, openclaw_dir=args.openclaw_dir, transform_src=args.transform_src)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if result.get("passed") else "FAIL"
        print(f"[apply_config_patches] {status}")
        if result.get("error"):
            print(f"  error: {result['error']}", file=sys.stderr)
        for chk in result.get("checks", []):
            marker = "ok  " if chk["passed"] else "FAIL"
            print(f"  {marker} {chk['name']}: {chk['detail']}")

    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
