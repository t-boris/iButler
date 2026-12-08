"""The core daemon (``butler-core daemon``): the only writer of the core databases.

It composes the core with the real adapters and transports, serves the local
socket, accounts cron runs, writes backups and reconciles unfinished work on
start. A first start with no active configuration activates the deployment's
bootstrap configuration; every later change goes through ``config activate``.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .adapters.openclaw import AgentTurnAdapter, TelegramTransport
from .backup import Backup
from .config import ConfigError
from .cron import CronReader
from .server import Server
from .service import Core

ACCOUNT = re.compile(r"^telegram:([a-z0-9][a-z0-9-]{0,40})$")


class Transports:
    """Telegram transports created per bot account on first use (channel ``telegram:<account>``)."""

    def __init__(self, factory=TelegramTransport):
        self.factory, self.cache, self.lock = factory, {}, threading.Lock()

    def get(self, channel, default=None):
        match = ACCOUNT.match(str(channel))
        if not match:
            return default
        with self.lock:
            if channel not in self.cache:
                self.cache[channel] = self.factory(match.group(1))
            return self.cache[channel]

    def __contains__(self, channel):
        return ACCOUNT.match(str(channel)) is not None


def adapters():
    """Adapters available to operations; configuration decides which operation kinds use them."""
    found = {"openclaw": AgentTurnAdapter()}
    try:
        from .adapters import butler
    except ImportError:
        return found
    found.update(butler.adapters())
    return found


def _utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def shadow_model(*, eager=False):
    try:
        from .system1 import lazy_load, load
    except ImportError:
        return None
    return load() if eager else lazy_load()


def _start_shadow_model(core):
    model = getattr(getattr(core, "shadow", None), "model", None)
    start_loading = getattr(model, "start_loading", None)
    if callable(start_loading):
        start_loading()
        return True
    return False


class CronJob:
    def __init__(self, core, reader=None):
        self.core, self.reader = core, reader or CronReader()
        self.lock = threading.Lock()

    def reconcile(self):
        with self.lock:
            return self.core.account_cron(self.reader)


def bootstrap(core, root):
    """Activate the deployment's initial configuration once, when nothing is active yet."""
    version, _ = core.config.active()
    path = Path(root) / "bootstrap-config.json"
    if version or not path.is_file():
        return version
    content = json.loads(path.read_text())
    proposed = core.config.propose(content, "deploy:bootstrap")
    core.config.activate(proposed["version"], "deploy:bootstrap")
    return proposed["version"]


def build(root, *, workers=True):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    core = Core(root, adapters=adapters(), transports=Transports(), model=shadow_model())
    try:
        bootstrap(core, root)
    except (ConfigError, ValueError, OSError) as error:
        core.diagnostics.raise_alarm("config:bootstrap", f"bootstrap configuration rejected: {error}")
    backup = Backup(core, version=__version__)
    cron = CronJob(core)
    server = Server(core, root / "core.sock", backup=backup, cron=cron)
    core.scheduler.every(30, "cron", cron.reconcile, delay=5)
    core.scheduler.every(600, "backup", lambda: core.scheduler.pool("backup").submit("backup", backup.maybe_run),
                         delay=120)
    return core, server


def run(root, *, stop_event=None):
    began = time.monotonic()
    core, server = build(root)
    built = time.monotonic()
    stopping = stop_event if stop_event is not None else threading.Event()
    if stop_event is None and threading.current_thread() is threading.main_thread():
        def stop(*_):
            stopping.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
    server.start()
    served = time.monotonic()
    recovery = core.start()
    recovered = time.monotonic()
    shadow_async = _start_shadow_model(core)
    print(json.dumps({"event": "core.started", "ts": _utc_now(), "version": __version__, "pid": os.getpid(),
                      "recovered": {k: len(v) if isinstance(v, (list, dict)) else v for k, v in recovery.items()},
                      "seconds": round(recovered - began, 2),
                      "phases_ms": {"build": round((built - began) * 1000, 1),
                                    "server": round((served - built) * 1000, 1),
                                    "recovery": round((recovered - served) * 1000, 1)},
                      "shadow_async": shadow_async}), flush=True)
    while not stopping.wait(1):
        pass
    server.stop()
    core.stop()
    print(json.dumps({"event": "core.stopped", "ts": _utc_now(), "pid": os.getpid()}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1])))
