#!/usr/bin/env python3
"""Keep gateway available but disable WhatsApp if an update removed its guards."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import os


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _is_zero_ms(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def main():
    state_env = os.environ.get("OPENCLAW_STATE_DIR", "").strip()
    state_dir = Path(state_env).expanduser() if state_env else (Path.home() / ".openclaw")
    cfg_env = os.environ.get("OPENCLAW_CONFIG_PATH", "").strip()
    config = Path(cfg_env).expanduser() if cfg_env else (state_dir / "openclaw.json")
    data = json.loads(config.read_text(encoding="utf-8"))
    whatsapp = _as_dict(_as_dict(data.get("channels")).get("whatsapp"))
    if whatsapp.get("enabled") is not True:
        return
    try:
        dist = state_dir / "extensions" / "whatsapp" / "dist"
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("install.py")), "--dist", str(dist), "--check"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        safe_patch = result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        safe_patch = False
    rules = _as_dict(_as_dict(data.get("session")).get("sendPolicy")).get("rules")
    safe_policy = isinstance(rules, list) and any(
        isinstance(rule, dict) and rule.get("action") == "deny" and rule.get("match") == {"channel": "whatsapp"}
        for rule in rules
    )
    by_channel = _as_dict(_as_dict(_as_dict(data.get("messages")).get("inbound")).get("byChannel"))
    debounce_zero = _is_zero_ms(whatsapp.get("debounceMs")) or _is_zero_ms(by_channel.get("whatsapp"))
    bindings = data.get("bindings")
    if bindings is None:
        no_wa_binding = True
    elif isinstance(bindings, list):
        no_wa_binding = not any(
            isinstance(binding, dict) and _as_dict(binding.get("match")).get("channel") == "whatsapp"
            for binding in bindings
        )
    else:
        no_wa_binding = False
    safe_config = whatsapp.get("sendReadReceipts") is False and debounce_zero and no_wa_binding
    if safe_patch and safe_policy and safe_config:
        return
    whatsapp["enabled"] = False
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=config.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        tmp = Path(f.name)
    os.chmod(tmp, 0o600)
    tmp.replace(config)
    print("[whatsapp-ingest-only] WhatsApp disabled: passive guards need repair; other channels may start.",
          file=sys.stderr)


if __name__ == "__main__":
    main()
