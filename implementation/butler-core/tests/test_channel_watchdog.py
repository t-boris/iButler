"""BUG-016: a Telegram channel that stays `stopped` is noticed within minutes, reported, and healed by a gateway restart.

On 2026-11-09 the account tetyana-dyck sat in `stopped` for 14 h 40 min: the gateway's own health monitor logged
"restarting (reason: stopped)" 76 times without starting it, and only a manual `openclaw gateway restart` healed it.
The owner's rule (2026-11-10): after 10 minutes tell the owner and restart the gateway, but only while no cron job runs
and at most once per hour.
"""
import json

from butler_core.adapters import gateway
from butler_core.channels import ChannelWatchdog
from support import CoreCase


def account(channel, ident, running=True, enabled=True, configured=True, **extra):
    return {"channel": channel, "accountId": ident, "enabled": enabled, "configured": configured, "running": running,
            **extra}


def snapshot(*accounts):
    grouped = {}
    for item in accounts:
        row = {k: v for k, v in item.items() if k != "channel"}
        grouped.setdefault(item["channel"], []).append(row)
    return {"channelAccounts": grouped}


class FakeGateway:
    def __init__(self):
        self.accounts = [account("telegram", "butler"), account("telegram", "tetyana-dyck"), account("whatsapp", "default")]
        self.down = False
        self.jobs = []
        self.restarts = 0
        self.heals = True
        self.restart_ok = True

    def status(self):
        if self.down:
            raise gateway.GatewayUnavailable("gateway closed before ready")
        return snapshot(*self.accounts)

    def running_jobs(self):
        if isinstance(self.jobs, Exception):
            raise self.jobs
        return list(self.jobs)

    def restart(self):
        self.restarts += 1
        if self.restart_ok and self.heals:
            for item in self.accounts:
                item["running"] = True
        return {"ok": self.restart_ok, "detail": "restarted" if self.restart_ok else "openclaw exit 1"}

    def stop(self, ident):
        for item in self.accounts:
            if item["accountId"] == ident:
                item["running"] = False


class WatchdogCase(CoreCase):
    def setUp(self):
        super().setUp()
        self.clock.now = 1_800_000_000.0
        self.gateway = FakeGateway()
        self.dog = ChannelWatchdog(self.core, control=self.gateway)

    def tick(self, seconds=0):
        self.clock.now += seconds
        return self.dog.tick()

    def alerts(self):
        return self.core.store.query("SELECT * FROM deliveries WHERE idempotency_key LIKE 'channel-watchdog:%'"
                                     " ORDER BY created_at, idempotency_key")

    def configure(self, **watchdog):
        content = json.loads(json.dumps(self.core.config.active()[1]))
        content["channel_watchdog"] = watchdog
        self.activate(content)

    def diagnostics(self, kind):
        rows = self.core.store.query("SELECT detail FROM diagnostics WHERE kind=? ORDER BY id", (kind,))
        return [json.loads(row["detail"]) for row in rows]


class DetectionTest(WatchdogCase):
    def test_healthy_channels_cause_no_message_and_no_restart(self):
        for _ in range(5):
            self.tick(120)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.gateway.restarts, 0)

    def test_a_blip_shorter_than_ten_minutes_is_ignored(self):
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(300)
        self.gateway.accounts[1]["running"] = True
        self.tick(120)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.gateway.restarts, 0)

    def test_disabled_or_unconfigured_accounts_are_not_failures(self):
        self.gateway.accounts.append(account("telegram", "spare", running=False, enabled=False))
        self.gateway.accounts.append(account("telegram", "new", running=False, configured=False))
        self.tick()
        self.tick(1200)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.gateway.restarts, 0)

    def test_a_channel_stopped_for_ten_minutes_is_reported_and_the_gateway_restarted(self):
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(540)
        self.assertEqual((self.alerts(), self.gateway.restarts), ([], 0))      # 9 minutes: still waiting
        outcome = self.tick(60)
        (alert,) = self.alerts()
        self.assertEqual(alert["kind"], "alert")
        self.assertIn("telegram:tetyana-dyck", alert["content"])
        self.assertIn("10 мин", alert["content"])
        self.assertIn("Перезапускаю gateway", alert["content"])
        self.assertEqual(self.gateway.restarts, 1)
        self.assertEqual(outcome["restarted"], True)

    def test_whatsapp_counts_too(self):
        self.gateway.accounts[2]["running"] = False
        self.tick()
        self.tick(600)
        self.assertIn("whatsapp:default", self.alerts()[0]["content"])


class RestartRuleTest(WatchdogCase):
    def stuck(self):
        self.gateway.heals = False
        self.gateway.stop("tetyana-dyck")
        self.tick()
        return self.tick(600)

    def test_no_restart_while_a_cron_job_is_running_but_the_owner_is_told_why(self):
        self.gateway.jobs = ["bamberg-news"]
        outcome = self.stuck()
        self.assertEqual(self.gateway.restarts, 0)
        self.assertEqual(outcome["restarted"], False)
        (alert,) = self.alerts()
        self.assertIn("cron-задача", alert["content"])
        self.assertNotIn("Перезапускаю", alert["content"])

    def test_the_restart_happens_on_the_first_tick_after_the_job_ends(self):
        self.gateway.jobs = ["bamberg-news"]
        self.stuck()
        self.gateway.jobs = []
        self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)
        self.assertEqual(len(self.alerts()), 2)                  # the alert, then the restart notice

    def test_an_unreadable_cron_state_blocks_the_restart(self):
        self.gateway.jobs = gateway.GatewayUnavailable("cron state unreadable")
        self.stuck()
        self.assertEqual(self.gateway.restarts, 0)

    def test_at_most_one_restart_per_hour(self):
        self.configure(max_restarts=3)                            # the hourly spacing still holds when retries are allowed
        self.stuck()
        self.assertEqual(self.gateway.restarts, 1)
        for _ in range(20):                                       # 40 minutes of ticks, the channel never heals
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)
        self.tick(1200)
        self.assertEqual(self.gateway.restarts, 2)

    def test_a_failed_restart_command_counts_as_an_attempt(self):
        self.gateway.restart_ok = False
        self.stuck()
        self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)

    def test_the_restart_can_be_switched_off_in_the_config(self):
        content = json.loads(json.dumps(self.core.config.active()[1]))
        content["channel_watchdog"] = {"restart": False}
        self.activate(content)
        self.stuck()
        self.assertEqual(self.gateway.restarts, 0)
        (alert,) = self.alerts()
        self.assertIn("автоматический перезапуск выключен", alert["content"])


class IncidentCapTest(WatchdogCase):
    """BUG-033: a restart that did not heal a channel is not repeated for the same incident."""

    def stuck(self, ident="tetyana-dyck"):
        self.gateway.heals = False
        self.gateway.stop(ident)
        self.tick()
        return self.tick(600)

    def test_a_restart_that_did_not_help_is_not_repeated_across_many_cooldowns(self):
        self.stuck()
        for _ in range(3 * 30):                                   # three hours of two-minute polls
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)

    def test_the_capped_incident_sends_exactly_one_message_that_says_so(self):
        self.stuck()
        for _ in range(3 * 30):
            self.tick(120)
        texts = [row["content"] for row in self.alerts()]
        self.assertEqual(len(texts), 2)                           # alert + restart notice, then the one "did not help"
        self.assertIn("Перезапускаю gateway", texts[0])
        self.assertIn("не помог", texts[1])
        self.assertIn("остановлен", texts[1])
        self.assertIn("max_restarts", texts[1])
        keys = [row["idempotency_key"] for row in self.alerts()]
        self.assertEqual(len(keys), len(set(keys)))

    def test_another_channel_that_fails_later_is_still_restarted_once(self):
        self.stuck()
        for _ in range(35):                                       # past the cooldown, tetyana-dyck is capped
            self.tick(120)
        self.gateway.stop("default")
        self.tick()
        self.tick(600)
        self.assertEqual(self.gateway.restarts, 2)
        for _ in range(60):
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 2)                # both channels are capped now

    def test_a_recovered_channel_that_fails_again_is_a_new_incident(self):
        self.stuck()
        self.gateway.accounts[1]["running"] = True
        self.tick(120)                                            # healthy window starts
        self.tick(600)                                            # sustained healthy for grace_minutes confirms recovery
        self.gateway.stop("tetyana-dyck")
        self.tick(3700)                                           # past the cooldown, the new failure starts its clock
        self.tick(600)
        self.assertEqual(self.gateway.restarts, 2)

    def test_the_cap_survives_a_restart_of_the_core(self):
        self.stuck()
        again = ChannelWatchdog(self.core, control=self.gateway)
        for _ in range(60):
            self.clock.now += 120
            again.tick()
        self.assertEqual(self.gateway.restarts, 1)

    def test_the_owner_can_raise_the_cap(self):
        self.stuck()
        for _ in range(35):
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)
        self.configure(max_restarts=2)
        self.tick(120)
        self.assertEqual(self.gateway.restarts, 2)
        for _ in range(60):
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 2)

    def test_a_postponed_restart_does_not_use_up_the_cap(self):
        self.gateway.jobs = ["bamberg-news"]
        self.stuck()
        for _ in range(10):
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 0)
        self.gateway.jobs = []
        self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)

    def test_a_failed_restart_command_uses_up_the_cap(self):
        self.gateway.restart_ok = False
        self.stuck()
        for _ in range(60):
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)


class FailureReasonTest(WatchdogCase):
    """BUG-032: the reason the gateway reports for a stopped channel is kept and shown, not reduced to its name."""

    def fail_whatsapp(self, **extra):
        item = self.gateway.accounts[2]
        item["running"] = False
        item.update(extra)

    def test_the_last_disconnect_reason_is_in_the_alert_and_the_diagnostics(self):
        self.gateway.heals = False
        self.fail_whatsapp(lastDisconnect={"at": 1_799_999_000_000, "status": 405, "loggedOut": False,
                                           "error": "status=405 Method Not Allowed"})
        self.tick()
        self.tick(600)
        self.assertIn("status=405 Method Not Allowed", self.alerts()[0]["content"])
        (event,) = self.diagnostics("watchdog.channel.reason")
        self.assertEqual(event["key"], "whatsapp:default")
        self.assertIn("405", event["reason"])
        stuck = self.diagnostics("watchdog.channel.stuck")[0]
        self.assertIn("405", stuck["reasons"]["whatsapp:default"])

    def test_last_error_wins_and_is_masked(self):
        self.fail_whatsapp(lastError="connect failed for +15551234567", lastDisconnect={"status": 428, "error": "status=428"})
        self.tick()
        self.tick(600)
        content = self.alerts()[0]["content"]
        self.assertIn("connect failed", content)
        self.assertNotIn("15551234567", content)

    def test_a_logged_out_account_says_so(self):
        self.fail_whatsapp(lastDisconnect={"status": 401, "error": "status=401 Unauthorized", "loggedOut": True})
        self.tick()
        self.tick(600)
        self.assertIn("вышел из системы", self.alerts()[0]["content"])

    def test_a_missing_reason_is_not_invented(self):
        self.fail_whatsapp()
        self.tick()
        self.tick(600)
        self.assertNotIn("причина", self.alerts()[0]["content"])
        self.assertEqual(self.diagnostics("watchdog.channel.reason"), [])

    def test_a_changed_reason_is_recorded_once_per_change_without_a_new_message(self):
        self.gateway.heals = False
        self.fail_whatsapp(lastDisconnect={"status": 405, "error": "status=405 Method Not Allowed"})
        self.tick()
        self.tick(600)
        for _ in range(5):
            self.tick(120)
        self.gateway.accounts[2]["lastDisconnect"] = {"status": 515, "error": "status=515 Restart Required"}
        for _ in range(5):
            self.tick(120)
        reasons = [event["reason"] for event in self.diagnostics("watchdog.channel.reason")]
        self.assertEqual(len(reasons), 2)
        self.assertIn("405", reasons[0])
        self.assertIn("515", reasons[1])


class FlapRecoveryTest(WatchdogCase):
    """BUG-033: crash-loop flaps (running=True/connected=False or brief healthy polls) must not reset the restart cap."""

    def state(self):
        return json.loads(self.core.store.meta("channel_watchdog", "{}"))

    def test_running_but_disconnected_channel_is_treated_as_unhealthy(self):
        self.gateway.heals = False
        wa = self.gateway.accounts[2]
        wa["running"] = True
        wa["connected"] = False
        wa["lastDisconnect"] = {"status": 405, "error": "status=405 Method Not Allowed", "loggedOut": False}
        self.tick()
        self.tick(600)
        self.assertEqual(self.gateway.restarts, 1)
        self.assertIn("whatsapp:default", self.alerts()[0]["content"])
        self.assertIn("405", self.alerts()[0]["content"])
        # Connected=True starts sustained recovery; omitted/None connected on other accounts stays healthy.
        wa["connected"] = True
        self.tick(120)
        self.assertFalse(any("снова работает" in row["content"] for row in self.alerts()))
        self.tick(600)
        self.assertTrue(any("снова работает" in row["content"] for row in self.alerts()))
        self.assertEqual(self.state()["since"], {})

    def test_connected_none_or_omitted_stays_backwards_compatible(self):
        self.gateway.accounts[0]["connected"] = None
        for _ in range(6):
            self.tick(120)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.gateway.restarts, 0)

    def test_brief_healthy_flaps_do_not_reset_attempts_or_send_false_recovery(self):
        self.gateway.heals = False
        self.gateway.stop("default")
        self.tick()
        self.tick(600)
        self.assertEqual(self.gateway.restarts, 1)
        # Repeat brief healthy windows (2 min and 8 min, both < 10 min grace) across four hours.
        for cycle in range(4):
            self.gateway.accounts[2]["running"] = True
            self.tick(120)
            if cycle % 2 == 1:
                for _ in range(3):                                # 8 minutes healthy, still under grace_minutes (10)
                    self.tick(120)
            self.gateway.accounts[2]["running"] = False
            for _ in range(25):                                   # 50 minutes down across cooldowns
                self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)
        texts = [row["content"] for row in self.alerts()]
        self.assertEqual(len(texts), 2)                           # initial restart + one "did not help / stopped"
        self.assertFalse(any("снова работает" in t for t in texts))
        self.assertEqual(self.state()["attempts"].get("whatsapp:default"), 1)
        self.assertNotIn("whatsapp:default", self.state()["healthy_since"])

    def test_sustained_healthy_window_sends_one_recovery_and_clears_state(self):
        self.gateway.heals = False
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(600)                                            # stuck & restarted (t=600)
        self.gateway.accounts[1]["running"] = True
        self.tick(120)                                            # healthy_since = 720 (downtime = 12 min)
        for _ in range(4):                                        # +480s = 8 min healthy (< 10 min)
            self.tick(120)
        self.assertFalse(any("снова работает" in row["content"] for row in self.alerts()))
        self.assertIn("telegram:tetyana-dyck", self.state()["healthy_since"])
        self.tick(120)                                            # +600s = 10 min healthy -> confirmed recovery
        recoveries = [row["content"] for row in self.alerts() if "снова работает" in row["content"]]
        self.assertEqual(len(recoveries), 1)
        self.assertIn("12 мин", recoveries[0])
        state = self.state()
        for bucket in ("since", "alerted", "attempts", "reasons", "healthy_since"):
            self.assertNotIn("telegram:tetyana-dyck", state[bucket])
        # Further healthy ticks remain silent.
        for _ in range(5):
            self.tick(120)
        self.assertEqual(sum("снова работает" in row["content"] for row in self.alerts()), 1)

    def test_healthy_since_persists_across_watchdog_reloads(self):
        self.gateway.heals = False
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(600)
        self.gateway.accounts[1]["running"] = True
        self.tick(120)                                            # healthy_since persisted
        reloaded = ChannelWatchdog(self.core, control=self.gateway)
        self.clock.now += 300                                     # 5 min healthy: not yet recovered
        reloaded.tick()
        self.assertFalse(any("снова работает" in row["content"] for row in self.alerts()))
        self.assertIn("telegram:tetyana-dyck", self.state()["healthy_since"])
        reloaded_again = ChannelWatchdog(self.core, control=self.gateway)
        self.clock.now += 300                                     # 10 min healthy: confirms recovery
        reloaded_again.tick()
        self.assertEqual(sum("снова работает" in row["content"] for row in self.alerts()), 1)
        self.assertEqual(self.state()["healthy_since"], {})

    def test_gateway_silence_clears_pending_healthy_window(self):
        self.gateway.heals = False
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(600)
        self.gateway.accounts[1]["running"] = True
        self.tick(120)                                            # healthy_since starts
        self.gateway.down = True
        self.tick(600)                                            # gateway silent -> healthy_since cleared
        self.assertEqual(self.state()["healthy_since"], {})
        self.gateway.down = False
        self.tick(120)                                            # fresh healthy window starts now
        self.assertFalse(any("снова работает" in row["content"] for row in self.alerts()))
        self.tick(600)                                            # now sustained for 10 min -> recovered
        self.assertEqual(sum("снова работает" in row["content"] for row in self.alerts()), 1)

    def test_restart_for_second_channel_does_not_charge_a_recovering_channel(self):
        self.gateway.heals = False
        self.gateway.stop("default")
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(480)
        self.gateway.accounts[2]["running"] = True
        self.tick(120)                                            # A is healthy (in healthy_since), B hits 10m -> restarts for B
        self.assertEqual(self.gateway.restarts, 1)
        self.assertEqual(self.state()["attempts"].get("telegram:tetyana-dyck"), 1)
        self.assertEqual(self.state()["attempts"].get("whatsapp:default", 0), 0)
        self.assertIn("whatsapp:default", self.state()["healthy_since"])

    def test_synthetic_whatsapp_405_flapping_episode_stays_capped(self):
        """Replay a 20-hour WhatsApp 405 crash loop with mid-handshake and 1-2 poll flaps (BUG-032/BUG-033)."""
        self.gateway.heals = False
        wa = self.gateway.accounts[2]
        wa["lastDisconnect"] = {"at": 1_799_999_000_000, "status": 405, "loggedOut": False,
                                "error": "status=405 Method Not Allowed"}
        for poll in range(600):                                   # 20 hours of 2-minute polls
            mod = poll % 30
            if mod in (10, 11):                                   # brief 2-poll healthy flap (< 10 min)
                wa["running"], wa["connected"] = True, True
            elif mod % 5 == 0:                                    # mid-handshake starting provider (running, not connected)
                wa["running"], wa["connected"] = True, False
            else:
                wa["running"], wa["connected"] = False, False
            self.tick(120)
        self.assertEqual(self.gateway.restarts, 1)
        texts = [row["content"] for row in self.alerts()]
        self.assertEqual(len(texts), 2)                           # restart notice + single "did not help / stopped"
        self.assertIn("405", texts[0])
        self.assertIn("остановлен", texts[1])
        self.assertFalse(any("снова работает" in t for t in texts))
        # Outage finally ends: continuous running+connected for 10+ min confirms recovery once.
        wa["running"], wa["connected"] = True, True
        for _ in range(6):
            self.tick(120)
        texts = [row["content"] for row in self.alerts()]
        self.assertEqual(len(texts), 3)
        self.assertIn("снова работает", texts[2])
        self.assertEqual(self.state()["attempts"], {})
        self.assertEqual(self.state()["healthy_since"], {})


class ReportingTest(WatchdogCase):
    def test_each_incident_is_announced_once_not_every_two_minutes(self):
        self.gateway.heals = False
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(600)
        for _ in range(10):
            self.tick(120)
        keys = [row["idempotency_key"] for row in self.alerts()]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(sum("не помог" in row["content"] for row in self.alerts()), 1)    # one follow-up per restart

    def test_recovery_after_the_restart_is_reported_with_the_downtime(self):
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(600)
        self.tick(120)                                            # healthy window starts (12 min downtime)
        self.assertEqual(len(self.alerts()), 1)                   # not confirmed after a single poll
        self.tick(480)                                            # 8 min healthy: still confirming
        self.assertEqual(len(self.alerts()), 1)
        self.tick(120)                                            # 10 min healthy: recovery confirmed
        texts = [row["content"] for row in self.alerts()]
        self.assertEqual(len(texts), 2)
        self.assertIn("снова работает", texts[1])
        self.assertIn("12 мин", texts[1])

    def test_recovery_without_an_alert_is_silent(self):
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(120)
        self.gateway.accounts[1]["running"] = True
        self.tick(120)
        self.tick(600)
        self.assertEqual(self.alerts(), [])

    def test_a_dead_gateway_is_reported_after_ten_minutes_without_a_restart_attempt(self):
        self.gateway.down = True
        self.tick()
        self.tick(600)
        (alert,) = self.alerts()
        self.assertIn("Gateway не отвечает", alert["content"])
        self.assertEqual(self.gateway.restarts, 0)
        self.tick(600)
        self.assertEqual(len(self.alerts()), 1)                   # not repeated
        self.gateway.down = False
        self.tick(120)
        self.assertIn("Gateway снова отвечает", self.alerts()[-1]["content"])

    def test_an_alarm_is_raised_while_the_channel_is_stuck_and_cleared_after(self):
        self.gateway.heals = False
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(600)
        row = self.core.store.one("SELECT cleared_at FROM alarms WHERE key=?", ("channel:telegram:tetyana-dyck",))
        self.assertIsNotNone(row)
        self.assertIsNone(row[0])
        self.gateway.accounts[1]["running"] = True
        self.tick(120)
        row = self.core.store.one("SELECT cleared_at FROM alarms WHERE key=?", ("channel:telegram:tetyana-dyck",))
        self.assertIsNone(row[0])                                 # alarm stays active until recovery is sustained
        self.tick(600)
        row = self.core.store.one("SELECT cleared_at FROM alarms WHERE key=?", ("channel:telegram:tetyana-dyck",))
        self.assertIsNotNone(row[0])

    def test_the_state_survives_a_core_restart(self):
        self.gateway.heals = False
        self.gateway.stop("tetyana-dyck")
        self.tick()
        self.tick(400)
        again = ChannelWatchdog(self.core, control=self.gateway)          # a new instance reads the stored state
        self.clock.now += 200
        again.tick()
        self.assertEqual(self.gateway.restarts, 1)


class ConfigTest(CoreCase):
    def test_the_section_is_validated(self):
        from butler_core.config import ConfigError, validate_content
        from support import base_config
        good = base_config()
        good["channel_watchdog"] = {"restart": True, "grace_minutes": 5, "cooldown_minutes": 30, "max_restarts": 2}
        validate_content(good)
        for bad in ({"restart": "yes"}, {"grace_minutes": 0}, {"cooldown_minutes": 5000}, {"max_restarts": 0},
                    {"max_restarts": 11}, "off"):
            broken = base_config()
            broken["channel_watchdog"] = bad
            with self.assertRaises(ConfigError):
                validate_content(broken)


class GatewayControlTest(CoreCase):
    class Result:
        def __init__(self, code=0, out="", err=""):
            self.returncode, self.stdout, self.stderr = code, out, err

    def control(self, result=None, error=None, state=None):
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            if error:
                raise error
            return result
        path = self.tmp / "jobs-state.json"
        if state is not None:
            path.write_text(state)
        return gateway.GatewayControl(executable="openclaw", runner=runner, cron_state=path), calls

    def test_status_parses_json_that_follows_progress_lines(self):
        control, calls = self.control(self.Result(out="Checking channel status…\n" + json.dumps(snapshot(account("telegram", "a")))))
        self.assertEqual(control.status()["channelAccounts"]["telegram"][0]["accountId"], "a")
        self.assertEqual(calls[0], ["openclaw", "channels", "status", "--json"])

    def test_status_failures_are_one_exception(self):
        for result, error in ((self.Result(code=1, err="gateway closed"), None), (self.Result(out="not json"), None),
                              (None, FileNotFoundError())):
            control, _ = self.control(result, error)
            with self.assertRaises(gateway.GatewayUnavailable):
                control.status()

    def test_restart_reports_instead_of_raising(self):
        control, calls = self.control(self.Result())
        self.assertEqual(control.restart()["ok"], True)
        self.assertEqual(calls[0], ["openclaw", "gateway", "restart"])
        control, _ = self.control(self.Result(code=1))
        self.assertEqual(control.restart()["ok"], False)

    def test_running_jobs_reads_runningAtMs_wherever_it_is(self):
        state = json.dumps({"jobs": {"a1": {"state": {"runningAtMs": 5}}, "b2": {"state": {"runningAtMs": None}}}})
        control, _ = self.control(state=state)
        self.assertEqual(control.running_jobs(), ["a1"])            # the job id, not the `state` key
        control, _ = self.control(state=json.dumps({"a1": {"runningAtMs": 5}, "b2": {"lastRunAtMs": 4}}))
        self.assertEqual(control.running_jobs(), ["a1"])

    def test_missing_state_means_nothing_runs_and_broken_state_is_an_error(self):
        control, _ = self.control()
        self.assertEqual(control.running_jobs(), [])
        control, _ = self.control(state="{broken")
        with self.assertRaises(gateway.GatewayUnavailable):
            control.running_jobs()

    def test_running_jobs_falls_back_to_openclaw_sqlite_on_2026_12(self):
        import sqlite3
        db_path = self.tmp / "state" / "openclaw.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE cron_jobs (job_id TEXT PRIMARY KEY, state_json TEXT NOT NULL)")
        conn.execute("INSERT INTO cron_jobs VALUES (?, ?)", ("job-running", json.dumps({"runningAtMs": 1796698800004})))
        conn.execute("INSERT INTO cron_jobs VALUES (?, ?)", ("job-idle", json.dumps({"lastStatus": "ok"})))
        conn.commit()
        conn.close()
        control = gateway.GatewayControl(
            executable="openclaw",
            cron_state=self.tmp / "cron" / "jobs-state.json",
            openclaw_db=db_path,
        )
        self.assertEqual(control.running_jobs(), ["job-running"])

        # Corrupt JSON inside sqlite fails closed with GatewayUnavailable.
        conn = sqlite3.connect(str(db_path))
        conn.execute("UPDATE cron_jobs SET state_json = '{bad' WHERE job_id = 'job-idle'")
        conn.commit()
        conn.close()
        with self.assertRaises(gateway.GatewayUnavailable):
            control.running_jobs()


if __name__ == "__main__":
    import unittest
    unittest.main()
