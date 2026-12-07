#!/usr/bin/env python3
"""Reapply the reviewed ingest-only patch to the installed WhatsApp extension.

Validate every target before writes. An unfamiliar extension layout is an error;
the caller must leave WhatsApp disabled until reviewed. No gateway restart here.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


HERE = Path(__file__).resolve().parent
MARKER = "/* butler-ingest-only: 2026-10-14 */"
IMPORT = 'import { bufferWhatsAppInboxMessage, guardIngestOnlySocket } from "./butler-ingest-only.mjs";\n'
_NVM_V22_RE = re.compile(r"^v22\.(\d+)(?:\.(\d+))?$")


def resolve_node_executable() -> str:
    """Resolve the Node executable via BUTLER_NODE_BIN, runtime.json, NVM v22.*, or PATH (BUG-043)."""
    def _normalize(raw):
        if not raw or not isinstance(raw, str) or not raw.strip():
            return None
        path = Path(raw.strip()).expanduser()
        if not path.is_absolute():
            return None
        return path if (path.name == "node" or path.is_file()) else (path / "node")

    override = _normalize(os.environ.get("BUTLER_NODE_BIN"))
    if override is not None:
        return str(override)

    cfg_override = os.environ.get("BUTLER_RUNTIME_CONFIG", "").strip()
    cfg_path = Path(cfg_override).expanduser() if cfg_override else (Path.home() / ".local/share/butler-core/runtime.json")
    try:
        if not cfg_path.is_symlink() and cfg_path.is_file() and cfg_path.stat().st_size <= 65536:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            schema = data.get("schema") if isinstance(data, dict) else False
            if isinstance(data, dict) and (schema is None or (type(schema) is int and schema == 1)):
                configured = _normalize(data.get("node_bin"))
                if configured is not None and configured.is_file() and os.access(configured, os.X_OK):
                    return str(configured)
    except (OSError, ValueError):
        pass

    home = Path.home()
    nvm_root = home / ".nvm/versions/node"
    try:
        entries = list(nvm_root.iterdir())
    except OSError:
        entries = []
    v22 = []
    for entry in entries:
        match = _NVM_V22_RE.fullmatch(entry.name)
        candidate = entry / "bin/node"
        if match and candidate.is_file() and os.access(candidate, os.X_OK):
            v22.append(((int(match.group(1)), int(match.group(2) or 0)), candidate))
    if v22:
        v22.sort(key=lambda item: item[0], reverse=True)
        return str(v22[0][1])

    for candidate in (home / ".openclaw/tools/node/bin/node", home / ".nvm/current/bin/node"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    located = shutil.which("node")
    if located:
        return located
    for candidate in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise ValueError("Node executable not found; set BUTLER_NODE_BIN or publish runtime.json")


def replace_once(text, old, new):
    if new in text:
        return text
    if text.count(old) != 1:
        raise ValueError(f"Unexpected WhatsApp extension layout: {old[:70]!r}")
    return text.replace(old, new, 1)


def prepare_patch(dist):
    monitors = [p for p in dist.glob("monitor-*.js")
                if "function createWebOnMessageHandler(params)" in p.read_text()]
    sessions = [p for p in dist.glob("session-*.js")
                if "async function createWaSocket(" in p.read_text()]
    if len(monitors) != 1 or len(sessions) != 1:
        raise ValueError("Expected one WhatsApp monitor and socket factory")
    monitor, session = monitors[0], sessions[0]
    text = monitor.read_text()
    text = replace_once(text, '\treturn async (msg) => {\n\t\tconst cfg = params.loadConfig?.() ?? params.cfg;',
                        '\treturn async (msg) => {\n\t\t' + MARKER + '\n'
                        '\t\tawait bufferWhatsAppInboxMessage(msg);\n'
                        '\t\treturn; // Never route personal chats to a conversational agent.\n'
                        '\t\tconst cfg = params.loadConfig?.() ?? params.cfg;')
    # Preserve the existing ghost patch while also handling a fresh extension.
    old = '\tconst presence = options.selfChatMode ? "unavailable" : "available";'
    ghost = '\tconst presence = "unavailable"; /* wa-ghost: never broadcast online presence (Boris 2026-06-04) */'
    text = replace_once(text, old, ghost)
    if not text.startswith(IMPORT):
        text = IMPORT + text
    socket = session.read_text()
    if '\t\tmarkOnlineOnConnect: false,' not in socket:
        raise ValueError("WhatsApp socket must not mark the account online")
    socket = replace_once(socket, '\tsock.ev.on("creds.update",',
                          '\t' + MARKER + '\n\tguardIngestOnlySocket(sock);\n\tsock.ev.on("creds.update",')
    if not socket.startswith(IMPORT):
        socket = IMPORT + socket
    return {monitor: text, session: socket}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", type=Path, default=Path.home() / ".openclaw/extensions/whatsapp/dist")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    patches = prepare_patch(args.dist)
    if args.check:
        if any(p.read_text() != text for p, text in patches.items()):
            raise ValueError("WhatsApp ingest-only patch is missing; leave channel disabled")
        for source, dest in [(HERE / "lib/ingest-only.mjs", args.dist / "butler-ingest-only.mjs"),
                             (HERE / "lib/write-inbox.py", args.dist / "write-inbox.py")]:
            if not dest.exists() or source.read_bytes() != dest.read_bytes():
                raise ValueError("WhatsApp inbox helper is missing or outdated")
        print("WhatsApp ingest-only patch verified")
        return
    node = resolve_node_executable()
    for text in patches.values():
        subprocess.run([node, "--input-type=module", "--check"],
                       input=text, text=True, check=True)
    for source, dest in [(HERE / "lib/ingest-only.mjs", args.dist / "butler-ingest-only.mjs"),
                         (HERE / "lib/write-inbox.py", args.dist / "write-inbox.py")]:
        shutil.copy2(source, dest)
    for path, text in patches.items():
        if path.read_text() == text:
            continue
        backup = path.with_suffix(path.suffix + ".pre-ingest-only-2026-10-14.bak")
        if not backup.exists():
            shutil.copy2(path, backup)
        tmp = path.with_suffix(path.suffix + ".ingest-only.tmp")
        tmp.write_text(text)
        tmp.replace(path)
    print("WhatsApp ingest-only patch installed; restart gateway after config validation")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
