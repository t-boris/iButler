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
_NVM_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)(?:\.(\d+))?$")

_HANDLER_PATCHES = (
    # @openclaw/whatsapp@2026.12.4 (dist/.setup/monitor-*.mjs)
    (
        '\treturn async (normalizedMsg) => {\n'
        '\t\tconst canRunDirectEarlyAudioPreflight = normalizedMsg.admission.ingress.decision === "allow";\n'
        '\t\tconst cfg = params.loadConfig?.() ?? params.cfg;',
        '\treturn async (normalizedMsg) => {\n'
        '\t\t' + MARKER + '\n'
        '\t\tawait bufferWhatsAppInboxMessage(normalizedMsg);\n'
        '\t\treturn; // Never route personal chats to a conversational agent.\n'
        '\t\tconst canRunDirectEarlyAudioPreflight = normalizedMsg.admission.ingress.decision === "allow";\n'
        '\t\tconst cfg = params.loadConfig?.() ?? params.cfg;',
    ),
    # Legacy @openclaw/whatsapp@2026.5.27 (dist/monitor-*.js)
    (
        '\treturn async (msg) => {\n\t\tconst cfg = params.loadConfig?.() ?? params.cfg;',
        '\treturn async (msg) => {\n\t\t' + MARKER + '\n'
        '\t\tawait bufferWhatsAppInboxMessage(msg);\n'
        '\t\treturn; // Never route personal chats to a conversational agent.\n'
        '\t\tconst cfg = params.loadConfig?.() ?? params.cfg;',
    ),
)


def resolve_node_executable() -> str:
    """Resolve Node via BUTLER_NODE_BIN, runtime.json, NVM v24.16+/v26.1+, NVM v22.*, or PATH."""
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
    preferred = []
    v22 = []
    for entry in entries:
        match = _NVM_VERSION_RE.fullmatch(entry.name)
        candidate = entry / "bin/node"
        if not match or not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        version = (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
        major, minor, _ = version
        if (major == 24 and minor >= 16) or (major == 26 and minor >= 1):
            preferred.append((version, candidate))
        elif major == 22:
            v22.append((version, candidate))
    if preferred:
        preferred.sort(key=lambda item: item[0], reverse=True)
        return str(preferred[0][1])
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


def replace_one_of(text, candidates):
    already = [new for _, new in candidates if new in text]
    if already:
        if len(already) == 1 and text.count(already[0]) == 1:
            return text
        raise ValueError("Unexpected duplicate WhatsApp ingest-only patch state")
    matches = [(old, new) for old, new in candidates if old in text]
    if len(matches) != 1 or text.count(matches[0][0]) != 1:
        raise ValueError(f"Unexpected WhatsApp extension layout: {candidates[0][0][:70]!r}")
    old, new = matches[0]
    return text.replace(old, new, 1)


def _find_chunks(dist):
    monitor_candidates = list(dist.glob("monitor-*.js"))
    session_candidates = list(dist.glob("session-*.js"))
    setup_dir = dist / ".setup"
    if setup_dir.is_dir():
        monitor_candidates.extend(setup_dir.glob("monitor-*.mjs"))
        session_candidates.extend(
            p for p in setup_dir.glob("*.mjs") if p.name != "butler-ingest-only.mjs"
        )
    monitors = [
        p for p in monitor_candidates
        if p.is_file() and "function createWebOnMessageHandler(params)" in p.read_text(encoding="utf-8")
    ]
    sessions = [
        p for p in session_candidates
        if p.is_file() and "async function createWaSocket(" in p.read_text(encoding="utf-8")
    ]
    if len(monitors) != 1 or len(sessions) != 1:
        raise ValueError("Expected one WhatsApp monitor and socket factory")
    monitor, session = monitors[0], sessions[0]
    if monitor == session:
        raise ValueError("Unexpected merged WhatsApp monitor and socket factory")
    if session.parent != monitor.parent:
        raise ValueError("WhatsApp monitor and socket factory must share a directory")
    return monitor, session


def prepare_patch(dist):
    monitor, session = _find_chunks(dist)
    text = monitor.read_text(encoding="utf-8")
    text = replace_one_of(text, _HANDLER_PATCHES)
    # Preserve the existing ghost patch while also handling a fresh extension.
    old = '\tconst presence = options.selfChatMode ? "unavailable" : "available";'
    ghost = '\tconst presence = "unavailable"; /* wa-ghost: never broadcast online presence (Boris 2026-06-04) */'
    text = replace_once(text, old, ghost)
    if not text.startswith(IMPORT):
        text = IMPORT + text
    socket = session.read_text(encoding="utf-8")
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
    helper_dirs = {path.parent for path in patches}
    if len(helper_dirs) != 1:
        raise ValueError("WhatsApp monitor and socket factory must share a directory")
    helper_dir = next(iter(helper_dirs))
    helpers = [
        (HERE / "lib/ingest-only.mjs", helper_dir / "butler-ingest-only.mjs"),
        (HERE / "lib/write-inbox.py", helper_dir / "write-inbox.py"),
    ]
    if args.check:
        if any(p.read_text(encoding="utf-8") != text for p, text in patches.items()):
            raise ValueError("WhatsApp ingest-only patch is missing; leave channel disabled")
        for source, dest in helpers:
            if not dest.exists() or source.read_bytes() != dest.read_bytes():
                raise ValueError("WhatsApp inbox helper is missing or outdated")
        print("WhatsApp ingest-only patch verified")
        return
    node = resolve_node_executable()
    for text in patches.values():
        subprocess.run([node, "--input-type=module", "--check"],
                       input=text, text=True, check=True)
    for source, dest in helpers:
        shutil.copy2(source, dest)
    for path, text in patches.items():
        if path.read_text(encoding="utf-8") == text:
            continue
        backup = path.with_suffix(path.suffix + ".pre-ingest-only-2026-10-14.bak")
        if not backup.exists():
            shutil.copy2(path, backup)
        tmp = path.with_suffix(path.suffix + ".ingest-only.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    print("WhatsApp ingest-only patch installed; restart gateway after config validation")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
