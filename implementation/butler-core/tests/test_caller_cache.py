"""BUG-031: the gateway's bridge calls are not slowed or refused by a /bin/ps lookup on every connection.

The core's own rpc.slow diagnostics (2026-11-13..12-07) show where the time went: of 194 slow ``bridge.config`` calls from the
gateway 68 spent 1.2 s or more in the caller lookup (up to 6.5 s) and 8 in handling; of 678 slow ``config.active`` calls from
the ambient service 241 were slow in the lookup (up to 10.6 s). A lookup that stalls past its 2 s limit returns nothing and the
caller is classified ``local``: 12 gateway calls were refused that way. The gateway and the ambient service are long-lived and
are recognised by their own command line, so their classification is now remembered per process incarnation, the pair (pid,
pidversion) of the peer's audit token. A reused pid has a new version and is looked up again; callers recognised by their
terminal or their ancestors (``terminal``, ``local``) are never remembered.
"""
import os
import shutil
import sys
import threading
import time
import unittest

from butler_core.client import Client, CoreError
from butler_core.server import Server, peer_identity
from support import CoreCase
from test_runtime import short_dir


class Lookup:
    """A counting classifier whose answer the test can change."""

    def __init__(self, answer="gateway"):
        self.answer, self.calls, self.delay = answer, 0, 0.0

    def __call__(self, pid):
        self.calls += 1
        time.sleep(self.delay)
        return self.answer


class CallerCacheTest(CoreCase):
    def serve(self, lookup, version=1, cache=True):
        """``version``: the pidversion of the audit token the test's one process presents; None: the token is unavailable."""
        sockdir = short_dir()
        self.addCleanup(shutil.rmtree, sockdir, ignore_errors=True)
        self.version = version
        server = Server(self.core, sockdir / "core.sock", classify=lookup, cache_classes=cache,
                        identify=lambda connection: None if self.version is None else (os.getpid(), self.version))
        server.slow = 0.1
        server.start()
        self.addCleanup(server.stop)
        return server, Client(sockdir / "core.sock", timeout=10)

    def slow_events(self):
        return self.core.store.query("SELECT detail FROM diagnostics WHERE kind='rpc.slow'")

    def test_a_long_lived_gateway_is_looked_up_once_not_on_every_connection(self):
        lookup = Lookup("gateway")
        _, client = self.serve(lookup)
        for _ in range(6):
            self.assertTrue(client.call("bridge.config"))
        self.assertEqual(lookup.calls, 1)

    def test_the_ambient_service_is_remembered_too(self):
        lookup = Lookup("ambient")
        _, client = self.serve(lookup)
        for _ in range(4):
            client.call("ping")
        self.assertEqual(lookup.calls, 1)

    def test_a_reused_pid_has_a_new_version_and_is_looked_up_again(self):
        lookup = Lookup("gateway")
        _, client = self.serve(lookup, version=1)
        client.call("ping")
        self.version = 2                         # the gateway died and another process got its pid
        lookup.answer = "terminal"
        client.call("ping")
        self.assertEqual(lookup.calls, 2)

    def test_a_reused_pid_is_not_trusted_as_the_gateway_from_the_cache(self):
        lookup = Lookup("gateway")
        _, client = self.serve(lookup, version=1)
        self.assertTrue(client.call("bridge.config"))
        self.version = 2                         # another process now has the pid
        lookup.answer = "local"
        with self.assertRaises(CoreError) as refused:      # the gateway-only method is refused for it
            client.call("bridge.config")
        self.assertEqual(refused.exception.code, "forbidden")
        self.assertEqual(lookup.calls, 2)

    def test_other_callers_are_never_remembered(self):
        for answer in ("terminal", "local"):
            lookup = Lookup(answer)
            _, client = self.serve(lookup)
            for _ in range(3):
                client.call("ping")
            self.assertEqual(lookup.calls, 3, answer)

    def test_without_an_identity_nothing_is_remembered(self):
        lookup = Lookup("gateway")
        _, client = self.serve(lookup, version=None)
        for _ in range(3):
            client.call("ping")
        self.assertEqual(lookup.calls, 3)

    def test_a_remembered_gateway_survives_a_stalled_lookup_later(self):
        lookup = Lookup("gateway")
        _, client = self.serve(lookup)
        client.call("bridge.config")
        lookup.answer = "local"                           # what a /bin/ps that times out would have said
        self.assertTrue(client.call("bridge.config"))     # the gateway-only method is still allowed
        self.assertEqual(lookup.calls, 1)

    def test_an_entry_expires(self):
        lookup = Lookup("gateway")
        server, client = self.serve(lookup)
        self.assertEqual(server.class_ttl, 3600.0)
        now = [1000.0]
        server.clock = lambda: now[0]
        client.call("ping")
        now[0] += 1800.0                                          # still remembered past the old 10-minute window
        client.call("ping")
        self.assertEqual(lookup.calls, 1)
        now[0] += server.class_ttl - 1801.0
        client.call("ping")
        self.assertEqual(lookup.calls, 1)
        now[0] += 2
        client.call("ping")
        self.assertEqual(lookup.calls, 2)

    def test_the_cache_is_bounded(self):
        lookup = Lookup("gateway")
        server, client = self.serve(lookup)
        for version in range(server.class_limit + 20):
            self.version = version
            client.call("ping")
        self.assertLessEqual(len(server.classes), server.class_limit)

    def test_the_slow_first_lookup_is_recorded_once_and_later_calls_are_fast(self):
        lookup = Lookup("gateway")
        lookup.delay = 0.3
        _, client = self.serve(lookup)
        for _ in range(4):
            client.call("ping")
        self.assertEqual(len(self.slow_events()), 1)

    def test_an_injected_classifier_is_not_cached_unless_asked(self):
        lookup = Lookup("gateway")
        sockdir = short_dir()
        self.addCleanup(shutil.rmtree, sockdir, ignore_errors=True)
        server = Server(self.core, sockdir / "core.sock", classify=lookup)
        server.start()
        self.addCleanup(server.stop)
        client = Client(sockdir / "core.sock", timeout=10)
        for _ in range(3):
            client.call("ping")
        self.assertEqual(lookup.calls, 3)


@unittest.skipUnless(sys.platform == "darwin", "the audit token is a macOS socket option")
class RealPeerIdentityTest(CoreCase):
    def test_the_audit_token_gives_this_process_and_a_version(self):
        import os
        import socket
        sockdir = short_dir()
        self.addCleanup(shutil.rmtree, sockdir, ignore_errors=True)
        path = sockdir / "t.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        listener.listen(1)
        self.addCleanup(listener.close)
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(client.close)
        client.connect(str(path))
        connection, _ = listener.accept()
        self.addCleanup(connection.close)
        pid, version = peer_identity(connection)
        self.assertEqual(pid, os.getpid())
        self.assertIsInstance(version, int)
        self.assertEqual(peer_identity(connection), (pid, version))      # stable for one process

    def test_a_connection_that_is_not_a_unix_socket_has_no_identity(self):
        import socket
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(tcp.close)
        self.assertIsNone(peer_identity(tcp))


if __name__ == "__main__":
    unittest.main()
