"""Offline integration checks. All writes go to temporary databases and accounts."""
import asyncio
import hashlib
import hmac
import inspect
import io
import json
import os
import sys
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from contextlib import ExitStack, closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_root = tempfile.TemporaryDirectory()
os.environ.update(TRADES_SOURCE="store", TELEGRAM_BOT_TOKEN="test-token",
                  STATE_DB=str(Path(_root.name) / "state.db"),
                  TRADES_DB=str(Path(_root.name) / "trades.db"),
                  ACCOUNTS_FILE=str(Path(_root.name) / "accounts.json"),
                  ALLOWED_USERS="", FOUNDER_ID="1")
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
import accounts
import agent
import fx
import bot
import coordination
import miniapp
import activity
import banks
import insights
import spend
import income
import goals
import friends
import backup
import devices
import live
import lists
import projects
import partner
import push
import store
import trades
import webhook_server


def signed(uid=1, timestamp=None, **extra):
    data = {"auth_date": str(int(time.time() if timestamp is None else timestamp)),
            "user": json.dumps({"id": uid, "first_name": "Тест"}), **extra}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", b"test-token", hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.db = partner.open_db(":memory:")

    def tearDown(self):
        self.db.close()


    def test_recovered_primary_preempts_healthy_standby(self):
        # Primary always takes the lease back, even from a standby whose
        # lease has not expired yet — reserve only fills in while primary is
        # genuinely offline, it never keeps holding once primary is back.
        self.assertTrue(coordination.claim(self.db, "reserve", "r", "standby", 100)["granted"])
        coordination.renew(self.db, "reserve", "r", 250)
        self.assertTrue(coordination.claim(self.db, "main", "m", "primary", 110)["granted"])
        self.assertTrue(coordination.permits(self.db, "main", "m", 110))
        self.assertFalse(coordination.permits(self.db, "reserve", "r", 110))
        # a second primary claim (e.g. retry) is just a renewal, not a fresh preempt
        self.assertTrue(coordination.claim(self.db, "main", "m", "primary", 200)["granted"])

    def test_failover_and_fencing(self):
        coordination.claim(self.db, "main", "m", "primary", 0)
        self.assertFalse(coordination.claim(self.db, "reserve", "r", "standby", 179)["granted"])
        self.assertTrue(coordination.claim(self.db, "reserve", "r", "standby", 181)["granted"])
        self.assertFalse(coordination.permits(self.db, "main", "m", 182))
        self.assertFalse(coordination.permits(self.db, "main", None, 182))
        self.assertTrue(coordination.permits(self.db, "reserve", "r", 182))

    def test_claims_without_data_do_not_keep_dead_terminal_active(self):
        coordination.claim(self.db, "main", "m", "primary", 0)
        self.assertTrue(coordination.claim(self.db, "main", "m", "primary", 170)["granted"])
        self.assertFalse(coordination.claim(self.db, "main", "m", "primary", 181)["granted"])
        self.assertTrue(coordination.claim(self.db, "reserve", "r", "standby", 182)["granted"])

    def test_stale_session_and_wrong_host_cannot_extend_lease(self):
        coordination.claim(self.db, "main", "new", "primary", 0)
        coordination.renew(self.db, "main", "old", 175)
        self.assertEqual(coordination.read(self.db)["expires"], 180)
        self.assertFalse(coordination.claim(self.db, "main", "old", "primary", 179)["granted"])

    def test_disabled_agent_waits_without_maintenance_and_resumes(self):
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(agent, TOKEN="agent-test", AUTO_UPDATE=True))
            claim = stack.enter_context(patch.object(agent, "claim_terminal",
                                                     side_effect=("disabled", "unavailable", "granted")))
            sleep = stack.enter_context(patch.object(agent.time, "sleep"))
            beat = stack.enter_context(patch.object(agent, "_touch_beat"))
            for name in ("only_one_copy", "_run_quietly", "_install_shutdown_handlers", "release_terminal"):
                stack.enter_context(patch.object(agent, name))
            maintenance = {name: stack.enter_context(patch.object(agent, name)) for name in (
                "_check_and_rollback_bad_update", "_local_commit", "_remote_commit_host",
                "sync_env", "check_for_update", "report_canary", "send_heartbeat", "fetch_accounts")}

            def check_sleep(seconds):
                self.assertEqual(seconds, agent.DISABLED_CHECK_INTERVAL)
                for name, operation in maintenance.items():
                    if name == "check_for_update":
                        continue
                    operation.assert_not_called()

            sleep.side_effect = check_sleep
            maintenance["_check_and_rollback_bad_update"].return_value = True
            agent.main()
            self.assertEqual(claim.call_count, 3)
            self.assertTrue(all(call.kwargs == {"discover_adapters": False} for call in claim.call_args_list))
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(beat.call_count, 3)
            maintenance["check_for_update"].assert_called_once()
            maintenance["_check_and_rollback_bad_update"].assert_called_once()

    def test_disabled_agent_confirms_pending_update_without_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            good_file = os.path.join(tmp, "last_good_commit")
            pending_file = os.path.join(tmp, "pending_commit")
            bad_file = os.path.join(tmp, "bad_commit")
            agent._write_marker(good_file, "old1111")
            agent._write_marker(pending_file, f"new2222|{agent.utcnow().isoformat()}")
            with ExitStack() as stack:
                stack.enter_context(patch.multiple(
                    agent, TOKEN="agent-test", AUTO_UPDATE=True, _running_commit=None,
                    LAST_GOOD_COMMIT_FILE=good_file, PENDING_COMMIT_FILE=pending_file,
                    BAD_COMMIT_FILE=bad_file))
                stack.enter_context(patch.object(agent, "claim_terminal", side_effect=("disabled", "granted")))
                stack.enter_context(patch.object(agent.time, "sleep"))
                stack.enter_context(patch.object(agent, "_touch_beat"))
                for name in ("only_one_copy", "_run_quietly", "_install_shutdown_handlers", "release_terminal",
                             "_remote_commit_host", "sync_env", "check_for_update", "report_canary", "send_heartbeat"):
                    stack.enter_context(patch.object(agent, name))
                run_git = stack.enter_context(patch.object(agent, "_run_git", return_value="new2222"))
                stack.enter_context(patch.object(agent, "fetch_accounts", side_effect=StopIteration))
                with self.assertRaises(StopIteration):
                    agent.main()
            self.assertEqual(agent._read_marker(good_file), "new2222")
            self.assertIsNone(agent._read_marker(pending_file))
            # While disabled, git was not invoked; only _local_commit ran after enabling.
            self.assertEqual(run_git.call_args_list, [(("rev-parse", "HEAD"),)])

    def test_unavailable_agent_enables_adapter_discovery_and_keeps_start_grace(self):
        with tempfile.TemporaryDirectory() as tmp:
            good_file = os.path.join(tmp, "last_good_commit")
            pending_file = os.path.join(tmp, "pending_commit")
            bad_file = os.path.join(tmp, "bad_commit")
            agent._write_marker(good_file, "old1111")
            t0 = agent.utcnow()
            agent._write_marker(pending_file, f"new2222|{(t0 - timedelta(seconds=2)).isoformat()}")
            with ExitStack() as stack:
                stack.enter_context(patch.multiple(
                    agent, TOKEN="agent-test", AUTO_UPDATE=True, MIN_CONFIRM_GRACE=30.0, _running_commit=None,
                    LAST_GOOD_COMMIT_FILE=good_file, PENDING_COMMIT_FILE=pending_file,
                    BAD_COMMIT_FILE=bad_file))
                stack.enter_context(patch.object(agent, "utcnow", side_effect=[t0, t0 + timedelta(seconds=120)]))
                claim = stack.enter_context(patch.object(agent, "claim_terminal",
                                                         side_effect=("unavailable", "standby")))
                stack.enter_context(patch.object(agent.time, "sleep"))
                stack.enter_context(patch.object(agent, "_touch_beat"))
                for name in ("only_one_copy", "_run_quietly", "_install_shutdown_handlers", "release_terminal",
                             "_remote_commit_host", "sync_env", "check_for_update", "report_canary"):
                    stack.enter_context(patch.object(agent, name))
                run_git = stack.enter_context(patch.object(agent, "_run_git", return_value="new2222"))
                stack.enter_context(patch.object(agent, "send_heartbeat", side_effect=StopIteration))
                with self.assertRaises(StopIteration):
                    agent.main()
            self.assertEqual([c.kwargs for c in claim.call_args_list],
                             [{"discover_adapters": False}, {"discover_adapters": True}])
            # Must not roll back just because the agent waited > MIN_CONFIRM_GRACE while unavailable.
            self.assertEqual(agent._read_marker(good_file), "old1111")
            self.assertEqual(run_git.call_args_list, [(("rev-parse", "HEAD"),)])

    def test_physical_ips_does_not_spawn_subprocess(self):
        with patch.object(agent, "_quiet_run", side_effect=AssertionError("subprocess should not run")):
            ips = agent._physical_ips()
        self.assertIsInstance(ips, list)
        self.assertTrue(all(not ip.startswith(("169.254.", "127.")) for ip in ips))

    def test_release_frees_own_lease_immediately_and_ignores_others(self):
        coordination.claim(self.db, "main", "session-1", "primary", 100)
        coordination.release(self.db, "main", "wrong-session")
        coordination.release(self.db, "other", "session-1")
        self.assertFalse(coordination.claim(self.db, "main", "session-2", "primary", 105)["granted"])
        coordination.release(self.db, "main", "session-1")
        self.assertTrue(coordination.claim(self.db, "main", "session-2", "primary", 105)["granted"])

    def test_empty_candles_logs_info_on_weekend_and_warning_on_weekday(self):
        sat = datetime(2026, 11, 28, 12, 0)
        mon = datetime(2026, 11, 30, 12, 0)
        with patch.object(agent.trades, "candles", return_value=[]):
            with self.assertLogs("agent", level="INFO") as weekend_logs:
                self.assertEqual(agent.push_candles(sat - timedelta(hours=2), sat), 0)
            self.assertEqual(weekend_logs.records[0].levelname, "INFO")
            with self.assertLogs("agent", level="INFO") as weekday_logs:
                self.assertEqual(agent.push_candles(mon - timedelta(hours=2), mon), 0)
            self.assertEqual(weekday_logs.records[0].levelname, "WARNING")

    def test_legacy_standby_cannot_take_over_while_owner_is_alive(self):
        coordination.claim(self.db, "main", "m", "primary", 0)
        self.assertFalse(coordination.may_poll_anonymously(self.db, 100))
        self.assertFalse(coordination.authorize(self.db, "old-reserve", None, 100))
        self.assertTrue(coordination.permits(self.db, "main", "m", 100))

    def test_legacy_standby_replaces_offline_primary_until_it_returns(self):
        # Production failure: reserve on pre-lease code was fenced forever
        # after the primary went offline, so nobody polled MT5.
        coordination.claim(self.db, "main", "m", "primary", 0)
        self.assertTrue(coordination.may_poll_anonymously(self.db, 181))
        self.assertTrue(coordination.authorize(self.db, "old-reserve", None, 181))
        coordination.renew(self.db, "old-reserve", None, 200)
        self.assertEqual(coordination.read(self.db)["expires"], 380)
        # A recovered new-code primary preempts it right away — legacy reserve
        # only ever filled in for an offline primary, never holds it back.
        self.assertTrue(coordination.claim(self.db, "main", "m2", "primary", 300)["granted"])
        self.assertFalse(coordination.authorize(self.db, "old-reserve", None, 300))
        self.assertTrue(coordination.permits(self.db, "main", "m2", 300))

    def test_retry_after_counts_the_takeover_window_of_own_expired_lease(self):
        coordination.claim(self.db, "main", "m", "primary", 0)
        result = coordination.claim(self.db, "main", "m", "primary", 200)
        self.assertFalse(result["granted"])
        # аренда истекла на 180-й секунде, своё окно перехвата — ещё 180
        self.assertEqual(result["retry_after"], 160)
        self.assertEqual(coordination.claim(self.db, "reserve", "r", "standby", 10)["retry_after"], 170)

    def test_malformed_lease_is_treated_as_absent(self):
        for broken in ('{"host": 1}', "[]", '"lease"', '{"host": "a", "session": "s", "expires": true}'):
            with self.subTest(value=broken):
                partner.kv_set(self.db, coordination.KEY, broken)
                self.assertIsNone(coordination.read(self.db))
                self.assertTrue(coordination.permits(self.db, "main", "m", 0))
                self.assertTrue(coordination.claim(self.db, "main", "m", "primary", 0)["granted"])


class AgentCommandTests(unittest.TestCase):
    def test_restart_is_not_reported_done_while_terminal_still_runs(self):
        taskkill = type("Result", (), {"returncode": 128, "stdout": ""})()
        tasklist = type("Result", (), {"returncode": 0,
                                        "stdout": '"terminal64.exe","123","Console"'})()
        with patch.object(agent, "_quiet_run", side_effect=(taskkill, tasklist)):
            with self.assertRaises(RuntimeError):
                agent._restart_terminal()

    def test_restart_accepts_terminal_already_stopped(self):
        taskkill = type("Result", (), {"returncode": 128, "stdout": ""})()
        tasklist = type("Result", (), {"returncode": 0,
                                        "stdout": '"INFO: No tasks are running"'})()
        agent.trades._current = "previous"
        with patch.object(agent, "_quiet_run", side_effect=(taskkill, tasklist)):
            agent._restart_terminal()
        self.assertEqual(agent.trades._current, "")

    def test_restart_verifies_termination_after_successful_taskkill(self):
        taskkill = type("Result", (), {"returncode": 0, "stdout": ""})()
        tasklist = type("Result", (), {"returncode": 0, "stdout": '"terminal64.exe"'})()
        with patch.object(agent, "_quiet_run", side_effect=(taskkill, tasklist)), \
             patch.object(agent.time, "sleep"):
            with self.assertRaises(RuntimeError):
                agent._restart_terminal()

    def test_restart_propagates_taskkill_failure(self):
        with patch.object(agent, "_quiet_run", side_effect=OSError("access denied")):
            with self.assertRaises(OSError):
                agent._restart_terminal()

    def test_failed_restart_is_not_acknowledged_in_agent_sync_payload(self):
        info = type("Info", (), {"login": 123, "balance": 10.0, "equity": 10.0,
                                 "currency": "USD", "server": "Demo", "name": ""})()
        with patch.object(agent, "_restart_terminal", side_effect=RuntimeError("still running")), \
             patch.object(agent.trades, "use"), \
             patch.object(agent.trades, "account", return_value=info), \
             patch.object(agent.trades, "fetch", return_value=[]), \
             patch.object(agent.trades, "_capital_moves", return_value=10.0):
            payload = agent.collect({"login":123, "name":"test", "command":"restart_terminal",
                                     "command_id":"a" * 32, "since":0})
        self.assertFalse(payload["command_done"])
        self.assertIsNone(payload["command_id"])


class AgentSelfUpdateTests(unittest.TestCase):
    def update(self, head):
        calls = []

        def git(*args, **kwargs):
            calls.append(args)
            return head if args[:2] == ("rev-parse", "HEAD") else ""

        marks = []
        with patch.object(agent, "_run_git", git), \
             patch.object(agent, "_local_commit", return_value="old"), \
             patch.object(agent, "_write_marker"), \
             patch.object(agent, "_write_pending", side_effect=marks.append), \
             patch.object(agent, "release_terminal"), \
             patch.object(agent, "notify_update"), \
             patch.object(agent, "_quiet_popen", side_effect=OSError("stop")):
            agent._self_update_and_restart(None, "canary1")
        return calls, marks

    def test_update_resets_to_the_canary_commit_not_origin_branch(self):
        calls, marks = self.update("canary1")
        resets = [c for c in calls if c[0] == "reset"]
        self.assertEqual(resets, [("reset", "--hard", "canary1")])
        self.assertEqual(marks, ["canary1"])

    def test_pending_is_not_written_when_head_differs_from_target(self):
        _calls, marks = self.update("newer")
        self.assertEqual(marks, [])

    def test_rolled_back_commit_is_not_installed_until_origin_moves(self):
        with patch.object(agent, "_remote_commit", return_value="bad1"), \
             patch.object(agent, "_local_commit", return_value="good"), \
             patch.object(agent, "_remote_commit_host", return_value=agent.socket.gethostname()), \
             patch.object(agent, "_read_marker", return_value="bad1"), \
             patch.object(agent, "_self_update_and_restart") as restart:
            agent.check_for_update(None)
            restart.assert_not_called()
        with patch.object(agent, "_remote_commit", return_value="bad2"), \
             patch.object(agent, "_local_commit", return_value="good"), \
             patch.object(agent, "_remote_commit_host", return_value=agent.socket.gethostname()), \
             patch.object(agent, "_read_marker", return_value="bad1"), \
             patch.object(agent, "_self_update_and_restart") as restart:
            agent.check_for_update(None)
            restart.assert_called_once()

    def test_primary_updates_without_canary_when_no_standby_is_alive(self):
        with patch.object(agent, "_remote_commit", return_value="new1"), \
             patch.object(agent, "_local_commit", return_value="old1"), \
             patch.object(agent, "_remote_commit_host", return_value="other-host"), \
             patch.object(agent, "_read_marker", return_value=None), \
             patch.object(agent, "_update_status", return_value=(None, False)), \
             patch.object(agent, "_self_update_and_restart") as restart:
            agent.check_for_update(None)
            restart.assert_called_once_with(None, "new1")

    def test_rollback_remembers_the_bad_commit(self):
        written = {}
        markers = {agent.LAST_GOOD_COMMIT_FILE: "good1"}
        with patch.object(agent, "_read_pending", return_value=("bad1", 999.0)), \
             patch.object(agent, "_local_commit", return_value="bad1"), \
             patch.object(agent, "_read_marker", side_effect=markers.get), \
             patch.object(agent, "_run_git"), \
             patch.object(agent, "_write_marker", side_effect=written.__setitem__), \
             patch.object(agent, "_quiet_popen"), \
             patch.object(agent, "release_terminal"), \
             patch.object(agent, "_report_rollback"):
            with self.assertRaises(SystemExit):
                agent._check_and_rollback_bad_update(type("L", (), {"close": lambda s: None})())
        self.assertEqual(written[agent.BAD_COMMIT_FILE], "bad1")

    def test_update_is_confirmed_only_after_real_work_or_timeout(self):
        now = agent.time.monotonic()
        self.assertFalse(agent._confirm_due(now, False))
        self.assertTrue(agent._confirm_due(now, True))
        self.assertTrue(agent._confirm_due(now - agent.CONFIRM_TIMEOUT - 1, False))

    def test_env_file_is_replaced_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / ".env")
            Path(path).write_text("TOKEN=old\n", encoding="utf-8")
            with patch.object(agent.os, "replace", side_effect=OSError("crash")):
                with self.assertRaises(OSError):
                    agent._write_env_atomic(path, "TOKEN=new\n")
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "TOKEN=old\n")
            agent._write_env_atomic(path, "TOKEN=new\n")
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "TOKEN=new\n")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [".env"])


class AgentQuietnessTests(unittest.TestCase):
    def test_update_check_every_default_is_15_minutes(self):
        self.assertEqual(agent.UPDATE_CHECK_EVERY, 900)

    def test_pythonw_executable_resolves_case_insensitively_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            py_upper = Path(tmp) / "Python.exe"
            py_upper.write_text("", encoding="utf-8")
            self.assertEqual(agent._pythonw_executable(str(py_upper)), str(py_upper))
            pyw = Path(tmp) / "pythonw.exe"
            pyw.write_text("", encoding="utf-8")
            self.assertEqual(agent._pythonw_executable(str(py_upper)), str(pyw))
            self.assertEqual(agent._pythonw_executable(str(pyw)), str(pyw))

    def test_find_legacy_scheduled_tasks_detects_powershell_and_ignores_wscript(self):
        ns = "http://schemas.microsoft.com/windows/2004/02/mit/task"
        ps_xml = (
            f'<?xml version="1.0" encoding="UTF-16"?>'
            f'<Task xmlns="{ns}"><Actions><Exec>'
            f'<Command>powershell.exe</Command></Exec></Actions></Task>'
        )
        ws_xml = (
            f'<?xml version="1.0" encoding="UTF-16"?>'
            f'<Task xmlns="{ns}"><Actions><Exec>'
            f'<Command>C:\\WINDOWS\\System32\\wscript.exe</Command></Exec></Actions></Task>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "TagMarketsKeeper").write_text(ps_xml, encoding="utf-16")
            (Path(tmp) / "TagMarketsAgent").write_text(ws_xml, encoding="utf-16")
            self.assertEqual(agent._find_legacy_scheduled_tasks(tmp), ["TagMarketsKeeper"])

    def test_is_terminal_window_rejects_foreign_terminal_class(self):
        self.assertFalse(trades._is_terminal_window("SomeTerminalClass", r"C:\Apps\MyTerminal.exe"))
        self.assertTrue(trades._is_terminal_window("AnyClass", r"D:\MetaTrader5\terminal64.exe"))
        self.assertFalse(trades._is_terminal_window("Terminal", None))
        self.assertTrue(trades._is_terminal_window("MetaQuotes::MetaTrader::4.00", None))

    def test_trades_use_does_not_relaunch_when_terminal_already_running(self):
        fake_mt5 = type("MT5", (), {
            "account_info": staticmethod(lambda: None),
            "shutdown": staticmethod(lambda: None),
            "initialize": staticmethod(lambda **kw: False),
            "last_error": staticmethod(lambda: (-6, "Terminal: Authorization failed")),
        })()
        acc = {"name": "bad", "login": 111, "password": "pw", "server": "Srv"}
        with patch.multiple(trades, HAS_MT5=True, mt5=fake_mt5, _current=""), \
             patch.object(trades, "_terminal_running", return_value=True), \
             patch.object(trades, "_launch") as launch, \
             patch.object(trades, "hide_terminal"):
            with self.assertRaises(RuntimeError):
                trades.use(acc)
        launch.assert_not_called()

    def test_auth_backoff_skips_failing_account_until_delay_expires(self):
        self.assertTrue(agent._is_auth_error(RuntimeError("acc: не удалось войти в счёт — (-6, 'Terminal: Authorization failed')")))
        self.assertFalse(agent._is_auth_error(RuntimeError("network timeout")))
        self.assertEqual([agent._auth_backoff_delay(i) for i in (1, 2, 3, 4, 5)],
                         [60.0, 120.0, 240.0, 480.0, 600.0])

        calls = []
        clock = [100.0]

        def fake_collect(acc):
            calls.append(acc["login"])
            if acc["login"] == 1:
                raise RuntimeError("(-6, 'Terminal: Authorization failed')")
            return {"login": 2, "deals": [], "balance": 10.0}

        with ExitStack() as stack:
            stack.enter_context(patch.multiple(agent, TOKEN="agent-test", AUTO_UPDATE=False, _holding_lease=False))
            stack.enter_context(patch.object(agent, "only_one_copy"))
            stack.enter_context(patch.object(agent, "_install_shutdown_handlers"))
            stack.enter_context(patch.object(agent, "_run_quietly"))
            stack.enter_context(patch.object(agent, "_touch_beat"))
            stack.enter_context(patch.object(agent, "sync_env"))
            stack.enter_context(patch.object(agent, "claim_terminal", return_value="granted"))
            stack.enter_context(patch.object(agent, "fetch_accounts", return_value=[
                {"name": "bad", "login": 1, "server": "S"},
                {"name": "good", "login": 2, "server": "S"},
            ]))
            stack.enter_context(patch.object(agent.trades, "hide_terminal"))
            stack.enter_context(patch.object(agent, "collect", side_effect=fake_collect))
            stack.enter_context(patch.object(agent, "push", return_value=0))
            stack.enter_context(patch.object(agent, "push_candles", return_value=0))
            stack.enter_context(patch.object(agent.trades, "clock", return_value=datetime(2026, 12, 4, 3, 0)))
            stack.enter_context(patch.object(agent.time, "monotonic", side_effect=lambda: clock[0]))
            sleeps = [0]

            def advance(_secs):
                sleeps[0] += 1
                if sleeps[0] == 1:
                    clock[0] = 115.0     # still inside 60s backoff
                elif sleeps[0] == 2:
                    clock[0] = 170.0     # past 60s backoff
                else:
                    raise StopIteration

            stack.enter_context(patch.object(agent.time, "sleep", side_effect=advance))
            with self.assertRaises(StopIteration):
                agent.main()
        # Round 1: tries 1 (fails) & 2; Round 2 (t=115): skips 1, tries 2; Round 3 (t=170): retries 1 & 2.
        self.assertEqual(calls, [1, 2, 2, 1, 2])

    def test_poll_pause_extends_interval_in_fullscreen(self):
        with patch.multiple(agent, INTERVAL=15, GAME_INTERVAL=75):
            with patch.object(agent, "_is_fullscreen_active", return_value=False):
                self.assertEqual(agent._poll_pause(), 15)
            with patch.object(agent, "_is_fullscreen_active", return_value=True):
                self.assertEqual(agent._poll_pause(), 75)

    def test_release_on_exit_releases_only_when_holding_lease(self):
        with patch.object(agent, "release_terminal") as rel:
            agent._holding_lease = False
            agent._release_on_exit()
            rel.assert_not_called()
            agent._holding_lease = True
            agent._release_on_exit()
            rel.assert_called_once()
            self.assertFalse(agent._holding_lease)


class BuildAllCurrencyTests(unittest.TestCase):
    def test_archived_months_are_kept_separate_by_currency(self):
        accs = [
            {"owner":"1", "name":"USD", "strategy":"USD", "login":101, "multiplier":1},
            {"owner":"1", "name":"RUB", "strategy":"RUB", "login":202, "multiplier":1},
        ]
        current = {"login":None}

        def connect(acc):
            current["login"] = acc["login"]
            return True

        summaries = {
            101: [{"month":"2026-01", "gross":100, "platform":0, "trades":2}],
            202: [{"month":"2026-01", "gross":200, "platform":0, "trades":3}],
        }
        with patch.object(accounts, "in_cabinet", return_value=accs), \
             patch.object(accounts, "dedup", side_effect=lambda rows: rows), \
             patch.object(accounts, "label", return_value="CU1"), \
             patch.object(bot, "connect", side_effect=connect), \
             patch.object(trades, "currency", side_effect=lambda: "USD" if current["login"] == 101 else "RUB"), \
             patch.object(trades, "capital", return_value=100), \
             patch.object(trades, "retained", return_value=0), \
             patch.object(trades, "summary", return_value={"total":0}), \
             patch.object(trades, "fetch", return_value=[]), \
             patch.object(trades, "mine", side_effect=lambda value: value), \
             patch.object(trades, "net_of_fee", side_effect=lambda value: value), \
             patch.object(trades, "archived_before_now", return_value=(0, 0)), \
             patch.object(trades, "monthly", side_effect=lambda **_: summaries[current["login"]]), \
             patch.object(trades, "clock", return_value=datetime(2026, 10, 1)):
            text = bot.build_all("all", owner=1, cabinet="CU1")

        self.assertIn("+100.00" + trades.NBSP + "$", text)
        self.assertIn("+200.00" + trades.NBSP + "₽", text)
        self.assertIn("Январь · USD", text)
        self.assertIn("Январь · RUB", text)
        self.assertIn("<b>100" + trades.NBSP + "$</b> баланс · <i>USD</i>", text)
        self.assertIn("<b>100" + trades.NBSP + "₽</b> баланс · <i>RUB</i>", text)
        self.assertIn("+0.00" + trades.NBSP + "$", text)
        self.assertIn("+0.00" + trades.NBSP + "₽", text)


def SNAP(rates, provider="myfin", stale=False):
    return {"rates": rates, "provider": provider, "stale": stale, "rate_date": None,
            "updated_at": "2026-10-02T11:20:00+00:00"}


MYFIN_HTML = ("<table><tbody><tr><td>Доллар США</td><td>3.0000</td><td>3.0</td><td>USD</td><td>1</td></tr>"
              "<tr><td>Российский рубль</td><td>3.6000</td><td>3.6</td><td>RUB</td><td>100</td></tr></tbody></table>")
# дата курса — сегодняшняя: validate_rates отвергает слишком старые курсы
_RATE_DAY = datetime.now(timezone.utc).date().isoformat() + "T00:00:00"
NBRB_JSON = [{"Cur_Abbreviation": "USD", "Cur_Scale": 1, "Cur_OfficialRate": 3.0,
              "Date": _RATE_DAY},
             {"Cur_Abbreviation": "RUB", "Cur_Scale": 100, "Cur_OfficialRate": 3.6,
              "Date": _RATE_DAY}, {"Cur_Abbreviation": "EUR", "Cur_Scale": 1,
              "Cur_OfficialRate": 3.5, "Date": _RATE_DAY}]
GOOD = {"BYN": 1.0, "USD": 3.0, "RUB": 0.036}


def make_fx(myfin, nbrb, clock=None):
    calls = {"myfin": 0, "nbrb": 0}
    def wrap(name, behaviour):
        async def fetch(session):
            calls[name] += 1
            if isinstance(behaviour, Exception): raise behaviour
            if callable(behaviour): return await behaviour()
            return behaviour
        return fetch
    service = fx.FxService(providers=(("myfin", wrap("myfin", myfin)), ("nbrb", wrap("nbrb", nbrb))),
                           timeout=0.05, clock=clock or time.monotonic)
    return service, calls


class FxServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_myfin_works_and_is_cached(self):
        service, calls = make_fx((GOOD, None), (GOOD, None))
        snap = await service.get()
        self.assertEqual((snap["provider"], snap["stale"]), ("myfin", False))
        await service.get()
        self.assertEqual(calls, {"myfin": 1, "nbrb": 0})

    async def test_myfin_failures_switch_to_fallback(self):
        import aiohttp
        async def hang(): await asyncio.sleep(5)
        broken = {"timeout": hang, "http error": aiohttp.ClientResponseError(None, (), status=503),
                  "bad json": ValueError("not json"), "nan": ({**GOOD, "USD": float("nan")}, None),
                  "zero": ({**GOOD, "RUB": 0}, None), "missing": ({"BYN": 1.0, "USD": 3.0}, None),
                  "inf": ({**GOOD, "USD": float("inf")}, None), "old date": (GOOD, "2020-01-01")}
        for name, behaviour in broken.items():
            with self.subTest(name):
                service, calls = make_fx(behaviour, (GOOD, None))
                started = time.monotonic()
                snap = await service.get()
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual((snap["provider"], snap["stale"]), ("nbrb", False))
                self.assertEqual(snap["rates"], GOOD)

    async def test_both_down_uses_last_known_good_marked_stale_then_recovers(self):
        now = [0.0]
        state = {"myfin": (GOOD, None)}
        async def myfin(): return state["myfin"] if not isinstance(state["myfin"], Exception) else (_ for _ in ()).throw(state["myfin"])
        service, calls = make_fx(myfin, ValueError("down"), clock=lambda: now[0])
        first = await service.get()
        self.assertEqual(first["provider"], "myfin")
        state["myfin"] = ValueError("down")
        now[0] += fx.FRESH_TTL + 1
        stale = await service.get()
        self.assertEqual((stale["provider"], stale["stale"]), ("cache", True))
        self.assertEqual(stale["rates"], GOOD)
        self.assertEqual(stale["updated_at"], first["updated_at"])  # не выдаётся за свежий
        before = dict(calls)
        await service.get()                                          # не долбим упавшие источники
        self.assertEqual(calls, before)
        state["myfin"] = ({**GOOD, "USD": 3.1}, None)
        now[0] += fx.FAILURE_TTL + 1
        back = await service.get()                                   # авто-возврат на MYFIN
        self.assertEqual((back["provider"], back["stale"], back["rates"]["USD"]), ("myfin", False, 3.1))

    async def test_stale_ok_returns_immediately_and_refreshes_in_background(self):
        now = [0.0]
        async def slow_myfin():
            await asyncio.sleep(0.3)
            return ({**GOOD, "USD": 3.2}, None)
        service, calls = make_fx((GOOD, None), ValueError("down"), clock=lambda: now[0])
        first = await service.get()
        self.assertEqual(first["rates"]["USD"], GOOD["USD"])
        service.providers = (("myfin", lambda s: slow_myfin()), ("nbrb", lambda s: slow_myfin()))
        service.timeout = 1.0
        now[0] += fx.FRESH_TTL + 1
        t0 = time.monotonic()
        stale = await service.get(stale_ok=True)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.1)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["rates"]["USD"], GOOD["USD"])
        await asyncio.sleep(0.45)
        fresh = await service.get(stale_ok=True)
        self.assertFalse(fresh["stale"])
        self.assertEqual(fresh["rates"]["USD"], 3.2)

    async def test_fallback_is_retried_on_myfin_soon(self):
        now = [0.0]
        state = {"ok": False}
        async def myfin():
            if not state["ok"]: raise ValueError("down")
            return GOOD, None
        service, calls = make_fx(myfin, (GOOD, None), clock=lambda: now[0])
        self.assertEqual((await service.get())["provider"], "nbrb")
        state["ok"] = True
        now[0] += fx.FALLBACK_TTL + 1
        self.assertEqual((await service.get())["provider"], "myfin")

    async def test_last_good_survives_restart_and_without_it_service_raises(self):
        db = partner.open_db(":memory:")
        self.addCleanup(db.close)
        service, _ = make_fx((GOOD, None), (GOOD, None))
        first = await service.get(db)
        restarted, _ = make_fx(ValueError("x"), ValueError("y"))
        snap = await restarted.get(db)
        self.assertEqual((snap["provider"], snap["stale"], snap["updated_at"]), ("cache", True, first["updated_at"]))
        empty, _ = make_fx(ValueError("x"), ValueError("y"))
        with closing(partner.open_db(":memory:")) as empty_db:
            with self.assertRaises(fx.FxUnavailable):
                await empty.get(empty_db)
        partner.kv_set(db, fx.STORE_KEY, '{"rates": {"USD": 0, "RUB": 1}, "updated_at": "2026-10-02T00:00:00+00:00"}')
        with self.assertRaises(fx.FxUnavailable):                    # повреждённый кеш не принимаем
            await make_fx(ValueError("x"), ValueError("y"))[0].get(db)

    def test_usd_byn_rub_convert_the_same_through_both_providers(self):
        a = fx.parse_myfin_nbrb_rates(MYFIN_HTML)
        b = fx.parse_nbrb_json(NBRB_JSON)
        for code in ("USD", "BYN", "RUB"):
            self.assertAlmostEqual(miniapp.usd_factor(code, a), miniapp.usd_factor(code, b))
        self.assertAlmostEqual(miniapp.usd_factor("RUB", b) * 1000, 0.036 / 3.0 * 1000)
        for bad in ("<html>captcha</html>", "", MYFIN_HTML.replace("RUB", "XXX")):
            with self.assertRaises(ValueError): fx.parse_myfin_nbrb_rates(bad)
        for bad in ("oops", [], [{"Cur_Abbreviation": "USD", "Cur_Scale": 1, "Cur_OfficialRate": 0}], NBRB_JSON[:1]):
            with self.assertRaises(ValueError): fx.parse_nbrb_json(bad)


class MyfinRateTests(unittest.TestCase):
    def test_parses_official_rates_with_non_unit_scales(self):
        html = ("<table><tbody><tr><td>Доллар США</td><td>3.0207</td><td>3.0051</td>"
                "<td>USD</td><td>1</td></tr><tr><td>Российский рубль</td><td>3.5962</td>"
                "<td>3.6121</td><td>RUB</td><td>100</td></tr></tbody></table>")
        rates = fx.parse_myfin_nbrb_rates(html)
        self.assertAlmostEqual(miniapp.usd_factor("RUB", rates), (3.5962 / 100) / 3.0207)
        self.assertEqual(miniapp.usd_factor("BYN", rates), 1 / 3.0207)
        self.assertIsNone(miniapp.usd_factor("EUR", rates))


class MachineStateTests(unittest.TestCase):
    def test_service_panel_tells_polling_waiting_legacy_and_offline_apart(self):
        from datetime import timezone
        db = partner.open_db(":memory:")
        self.addCleanup(db.close)
        now = 1_000_000.0
        iso = lambda ago: datetime.fromtimestamp(now - ago, timezone.utc).replace(tzinfo=None).isoformat()
        coordination.claim(db, "main", "m" * 16, "primary", now - 10)
        partner.kv_set(db, "machine_claim:main", iso(3))
        partner.kv_set(db, "machine_role:main", "primary")
        partner.kv_set(db, "machine_commit:main", "abcdef1234")
        partner.kv_set(db, "machine_claim:reserve", iso(5))
        partner.kv_set(db, "machine_role:reserve", "standby")
        # standby on pre-lease code: alive (canary reports) but never claims
        partner.kv_set(db, "canary_latest_seen:old", iso(20))
        partner.kv_set(db, "machine_blocked:old", f"{iso(60)}|dirty tree")
        partner.kv_set(db, "machine_seen:gone", iso(3000))
        got = {m["host"]: m for m in miniapp.machine_states(db, now)}
        self.assertEqual({h: m["state"] for h, m in got.items()},
                         {"main": "polling", "reserve": "waiting", "old": "legacy", "gone": "offline"})
        self.assertEqual(got["main"]["commit"], "abcdef1")
        self.assertEqual(got["old"]["blocked"], "dirty tree")
        self.assertEqual(got["main"]["blocked"], "")
        # блокировку записали 60 с назад, проверка раз в 15 минут — осталось 840 с
        self.assertEqual(got["old"]["next_check"], 840)
        self.assertIsNone(got["main"]["next_check"])
        # вторая половина получасового окна: до следующей проверки не «0 секунд»,
        # а остаток текущего 15-минутного цикла
        partner.kv_set(db, "machine_blocked:old", f"{iso(1000)}|dirty tree")
        later = {m["host"]: m for m in miniapp.machine_states(db, now)}
        self.assertEqual(later["old"]["next_check"], 800)
        # a stale block reason must not stay on screen forever
        partner.kv_set(db, "machine_blocked:old", f"{iso(4000)}|dirty tree")
        stale = {m["host"]: m for m in miniapp.machine_states(db, now)}
        self.assertEqual(stale["old"]["blocked"], "")

    def test_owner_moves_priority_and_switches_a_standby_off(self):
        from datetime import timezone
        db = partner.open_db(":memory:")
        self.addCleanup(db.close)
        now = 1_000_000.0
        iso = lambda ago: datetime.fromtimestamp(now - ago, timezone.utc).replace(tzinfo=None).isoformat()
        coordination.claim(db, "lancaster", "l" * 16, "primary", now - 10)
        for host in ("lancaster", "DESKTOP-K8QLLI2"):
            partner.kv_set(db, f"machine_claim:{host}", iso(3))
        # неприоритетную можно выключить, приоритетную — нет
        with self.assertRaises(ValueError):
            coordination.set_disabled(db, "lancaster", True)
        coordination.set_disabled(db, "DESKTOP-K8QLLI2", True)
        got = {m["host"]: m for m in miniapp.machine_states(db, now)}
        self.assertEqual(got["DESKTOP-K8QLLI2"]["state"], "disabled")
        self.assertTrue(got["DESKTOP-K8QLLI2"]["disabled"])
        self.assertEqual(got["lancaster"]["state"], "polling")
        coordination.set_disabled(db, "DESKTOP-K8QLLI2", False)
        # хозяин назначает ноутбук приоритетным: роли меняются, держатель разжалован
        coordination.set_primary(db, "DESKTOP-K8QLLI2")
        self.assertEqual(coordination.effective_role(db, "DESKTOP-K8QLLI2", "standby"), "primary")
        self.assertEqual(coordination.effective_role(db, "lancaster", "primary"), "standby")
        self.assertEqual(coordination.read(db)["role"], "standby")
        self.assertTrue(coordination.claim(db, "DESKTOP-K8QLLI2", "d" * 16, "primary", now)["granted"])
        # прежняя основная теперь выключается, а при выключении теряет аренду, если держала её
        coordination.set_disabled(db, "lancaster", True)
        self.assertTrue(coordination.is_disabled(db, "lancaster"))
        coordination.set_primary(db, "lancaster")      # назначение заодно включает машину
        self.assertFalse(coordination.is_disabled(db, "lancaster"))


class FormattingTests(unittest.TestCase):
    def test_russian_plural_forms(self):
        words = ("сделка", "сделки", "сделок")
        for n, want in ((0, "сделок"), (1, "сделка"), (2, "сделки"), (5, "сделок"), (11, "сделок"),
                        (12, "сделок"), (21, "сделка"), (22, "сделки"), (25, "сделок"), (101, "сделка"),
                        (111, "сделок")):
            with self.subTest(n=n):
                self.assertEqual(trades.plural(n, *words), want)

    def test_ticker_is_escaped_for_telegram_html(self):
        self.assertEqual(trades.short("S&P500.cash", 6), "S&amp;P500")
        self.assertEqual(trades.short(None), "")

    def test_reinvest_halves_pair_within_a_few_seconds_only(self):
        moment = datetime(2026, 9, 1, 12, 0, 0)
        self.assertTrue(trades.same_moment(moment, moment + timedelta(seconds=1)))
        self.assertFalse(trades.same_moment(moment, moment + timedelta(minutes=1)))

    def test_withdrawal_formatter_names_the_cabinet(self):
        text = partner.fmt_withdrawal({"customer_no": "CU404", "amount": "5<b>"})
        self.assertIn("Кабинет CU404", text)
        self.assertIn("5&lt;b&gt;", text)

    def test_long_message_is_clipped_without_breaking_markup(self):
        rows = [f"<b>{i:02d}.09</b> · +1.00 · <i>S&amp;P</i>" for i in range(400)]
        text = "📊 <b>Отчёт</b>\n" + trades.quote(rows)
        clipped = miniapp.logic.clip(text, 1000)
        self.assertLessEqual(len(clipped), 1000)
        self.assertTrue(clipped.endswith(miniapp.logic.CLIPPED))
        body = clipped[:-len(miniapp.logic.CLIPPED)]
        for tag in ("b", "i", "blockquote"):
            with self.subTest(tag=tag):
                self.assertEqual(body.count(f"<{tag}>") + body.count(f"<{tag} "), body.count(f"</{tag}>"))
        self.assertEqual(miniapp.logic.clip("короткий <b>текст</b>", 1000), "короткий <b>текст</b>")
        # одна длинная строка: обрывок тега или сущности в конце не остаётся
        one_line = miniapp.logic.clip("<b>" + "x&amp;" * 400 + "</b>", 300)
        self.assertNotRegex(one_line[:-len(miniapp.logic.CLIPPED)], r"&[a-z]*$|<[^>]*$")

    def test_terminal_warning_without_terminal_path_and_with_markup_in_name(self):
        text = miniapp.logic.no_mt5({"name": "SONIC <1>", "login": 42})
        self.assertIn("SONIC &lt;1&gt;", text)
        self.assertIn("42", text)

    def test_cabinet_numbers_are_latin_and_short(self):
        self.assertEqual(accounts.normalize_cabinet(" cu 228816 "), "CU228816")
        for bad in ("СU228816", "CU:1", "", "C" * 25, None, "CU 2&8"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                accounts.normalize_cabinet(bad)

    def test_same_second_site_deposits_are_both_kept(self):
        db = partner.open_db(":memory:")
        self.addCleanup(db.close)
        with patch.object(trades, "clock", return_value=datetime(2026, 9, 1, 12, 0, 0)):
            partner.site_move_add(db, "CU1", "deposit", 100.0)
            partner.site_move_add(db, "CU1", "deposit", 100.0)
        self.assertEqual([m["amount"] for m in partner.site_moves(db, "CU1")], [100.0, 100.0])


class PortalTests(unittest.IsolatedAsyncioTestCase):
    """ibportal против подставного API кабинета — без сети и без настоящих токенов."""

    async def asyncSetUp(self):
        import aiohttp
        import ibportal
        self.portal = ibportal
        self.tmp = tempfile.TemporaryDirectory()
        base = ibportal.BASE
        app = web.Application()

        async def refresh(request):
            # метка срока без зоны — так её отдаёт .NET
            return web.json_response({"accessToken": "a1", "refreshToken": "r2",
                                      "expiresAt": "2099-01-01T00:00:00"})

        async def notifications(request):
            if request.headers.get("Authorization") != "Bearer a1":
                return web.json_response({"message": "unauthorized"}, status=401)
            return web.json_response({"items": [{"id": 1, "title": "t"}]})

        async def gateway_error(request):
            return web.Response(text="<html>502 Bad Gateway</html>", status=502, content_type="text/html")

        app.router.add_post(f"{base}/Auth/refresh", refresh)
        app.router.add_get(f"{base}/Notifications", notifications)
        app.router.add_get(f"{base}/Distributor/Status", gateway_error)
        self.server = TestServer(app)
        await self.server.start_server()
        self.session = aiohttp.ClientSession()
        self.token_file = str(Path(self.tmp.name) / "ib_token")
        self.patches = [patch.object(ibportal, "API", str(self.server.make_url("")).rstrip("/")),
                        patch.object(ibportal, "TOKEN_FILE", self.token_file),
                        patch.object(ibportal, "_token", ""), patch.object(ibportal, "_refresh", ""),
                        patch.dict(os.environ, {"IB_REFRESH_TOKEN": "r1"})]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in reversed(self.patches):
            p.stop()
        await self.session.close()
        await self.server.close()
        self.tmp.cleanup()

    async def test_token_without_timezone_does_not_break_the_next_request(self):
        self.assertEqual(await self.portal.notifications(self.session), [{"id": 1, "title": "t"}])
        # второй запрос сравнивает «сейчас» со сроком токена — раньше TypeError
        self.assertEqual(len(await self.portal.notifications(self.session)), 1)

    async def test_refresh_token_is_saved_atomically_and_privately(self):
        await self.portal.notifications(self.session)
        with open(self.token_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "r2")
        self.assertFalse(os.path.exists(self.token_file + ".tmp"))
        if os.name == "posix":
            self.assertEqual(os.stat(self.token_file).st_mode & 0o777, 0o600)

    async def test_html_error_page_becomes_portal_error(self):
        with self.assertRaises(self.portal.PortalError) as caught:
            await self.portal.status(self.session)
        self.assertIn("502", str(caught.exception))


class OneEventOneMessageTests(unittest.IsolatedAsyncioTestCase):
    """Одно событие видно из двух источников — в чат приходит одно сообщение.

    Вывод со стратегии на баланс Tag Markets (и заведение с баланса на
    стратегию) сообщают и вебхук портала, и история MT5; реинвест приходит
    двумя строками. Кто узнал первым, тот и пишет, а текст — всегда как у MT5.
    """

    async def asyncSetUp(self):
        import bot
        self.bot = bot
        self.tmp = tempfile.TemporaryDirectory()
        self.saved_path, accounts.PATH = accounts.PATH, str(Path(self.tmp.name) / "accounts.json")
        self.db = partner.open_db(str(Path(self.tmp.name) / "state.db"))
        self.tdb = store.open_db(str(Path(self.tmp.name) / "trades.db"))
        trades._db = self.tdb
        self.patches = [patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "1"}),
                        patch.object(webhook_server, "TOKEN", "hook-test"),
                        patch.object(webhook_server, "notify", self.hook_send),
                        patch.object(webhook_server, "edit_notification", self.hook_edit)]
        for p in self.patches:
            p.start()
        self.acc = {"owner": "1", "name": "SONIC", "strategy": "SONIC", "login": 123,
                    "password": "x", "server": "Demo", "multiplier": 24,
                    "cabinet": "CU1", "holder": "DZMITRY"}
        accounts.add(self.acc)
        store.save_state(self.tdb, 123, 60000, 60000, "USD", "Demo")
        partner.kv_set(self.db, "mt5_last_ticket:1:123", 1)
        partner.kv_set(self.db, "mt5_last_ticket:2:123", 1)
        partner.unseen(self.db, "deposit", [{"tx_id": "old"}])     # не первый запуск
        self.app = web.Application()
        self.app[push.DB_KEY] = self.db
        webhook_server.setup_webhook_outbox(self.app)
        self.app.router.add_route("*", "/hook/deposit", webhook_server.on_deposit)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.chat = []          # [кому, текст] — индекс + 1 и есть id сообщения
        self.edits = 0
        test = self

        class Bot:
            async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
                test.chat.append([str(chat_id), text])
                return type("Msg", (), {"message_id": len(test.chat)})()

            async def edit_message_text(self, text, chat_id=None, message_id=None, **kwargs):
                await test.hook_edit(None, chat_id, message_id, text)

        self.fake_bot = Bot()

    async def asyncTearDown(self):
        for p in reversed(self.patches):
            p.stop()
        await self.client.close()
        trades._db = None
        accounts.PATH = self.saved_path
        self.db.close()
        self.tdb.close()
        self.tmp.cleanup()

    async def hook_send(self, _app, text, markup=None):
        self.chat.append(["1", text])
        return len(self.chat)

    async def hook_edit(self, _app, chat_id, message_id, text):
        self.chat[int(message_id) - 1] = [str(chat_id), text]
        self.edits += 1
        return True

    def deal(self, ticket, net, comment, moment=None):
        store.save_deals(self.tdb, 123, [{
            "ticket": ticket, "time": moment or trades.clock(), "symbol": "", "side": "",
            "volume": 0, "price": 0, "profit": net, "swap": 0, "commission": 0, "net": net,
            "is_balance": True, "is_closing": False, "is_opening": False, "comment": comment}])

    async def hook(self, amount="12.74", tx="tx1"):
        r = await self.client.get(f"/hook/deposit?token=hook-test&customer_no=CU1"
                                  f"&amount={amount}&currency=USD&tx_id={tx}")
        self.assertEqual(r.status, 200, await r.text())
        await asyncio.gather(*list(webhook_server._background))

    def feed(self, user="1"):
        return partner.notifications_for(self.db, user)["items"]

    async def test_profit_to_wallet_counts_as_withdrawn_before_mt5_row(self):
        """Профит ушёл на баланс Tag Markets, а строки MT5 ещё нет (агенты офлайн):
        деньги уже выведены и заработаны полностью, на стратегии остаётся капитал —
        а не «2 009 + 13.29 профит», как будто вывода не было."""
        day = trades.clock().replace(microsecond=0) - timedelta(hours=2)
        store.save_deals(self.tdb, 123, [
            {"ticket": 1, "time": day - timedelta(days=3), "symbol": "", "side": "", "volume": 0, "price": 0,
             "profit": 1999.0, "swap": 0, "commission": 0, "net": 1999.0, "is_balance": True,
             "is_closing": False, "is_opening": False, "comment": "Deposit"},
            {"ticket": 2, "time": day, "symbol": "XAUUSD", "side": "SELL", "volume": 0.1, "price": 0,
             "profit": 22.03, "swap": 0, "commission": 0, "net": 22.03, "is_balance": False,
             "is_closing": True, "is_opening": False, "comment": "", "position": 2}])
        leverage = trades._multiplier or 1
        store.save_state(self.tdb, 123, 1999.0 * leverage + 22.03, 1999.0 * leverage + 22.03, "USD", "Demo", 5)
        self.assertGreater(partner.cabinet_profit("CU1"), 1)
        await self.hook("15.42", "tx-profit")
        text = self.chat[0][1].replace("\u202f", " ").replace("\xa0", " ")
        self.assertIn("Профит выведен на баланс Tag Markets", text)
        self.assertIn("заработано полностью", text)
        trades.use(accounts.load(1)[0])
        self.assertIn(trades.amount(trades.capital(), "USD").replace("\u202f", " ").replace("\xa0", " "), text)
        self.assertIn("работает дальше", text)
        self.assertNotIn("профит</", text.split("💎")[-1])
        # пришла строка MT5 о том же выводе — на стратегии ровно капитал, остаток работает дальше
        self.deal(3, -15.42, "Profit Withdrawal", day + timedelta(minutes=30))
        trades.use(accounts.load(1)[0])
        self.assertEqual(trades.retained(), 0.0)
        self.assertAlmostEqual(trades.invested(), trades.capital(), places=6)

    async def test_hook_first_then_mt5_edits_the_same_message(self):
        await self.hook()
        self.assertEqual(len(self.chat), 1)
        self.assertIn("Пополнение баланса Tag Markets", self.chat[0][1])
        self.assertIn("+12.74$", self.chat[0][1])
        self.assertIn("🏷 <b>SONIC</b>", self.chat[0][1], "шапка как у уведомлений MT5")

        self.deal(10, -12.74, "Profit Withdrawal")
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(len(self.chat), 1, "второго сообщения нет")
        self.assertEqual(self.edits, 1)
        self.assertIn("Профит списан со стратегии", self.chat[0][1])
        self.assertIn("-12.74$", self.chat[0][1])
        self.assertIn("DZMITRY · <code>123</code>", self.chat[0][1])
        items = self.feed()
        self.assertEqual(len(items), 1, "и в ленте Mini App одно событие")
        self.assertEqual((items[0]["title"], items[0]["kind"]), ("SONIC · Вывод профита", "withdrawals"))
        self.assertNotIn("🕒", items[0]["body"], "дата в ленте не нужна — время показывает сама лента")
        self.assertEqual(partner.kv_get(self.db, "mt5_last_ticket:1:123"), "10")

    async def test_poll_restores_account_context_after_await(self):
        # общий контекст trades уводит на чужой счёт любой другой корутин
        # во время await; расчёт следующей сделки должен идти по своему счёту
        for ticket in (10, 11):
            store.save_deals(self.tdb, 123, [{
                "ticket": ticket, "time": trades.clock(), "symbol": "EURUSD", "side": "buy",
                "volume": 1, "price": 1, "profit": 5, "swap": 0, "commission": 0, "net": 5,
                "is_balance": False, "is_closing": True, "is_opening": False, "comment": ""}])
        seen = []
        real = trades.fmt_account_event

        def spy(*args, **kwargs):
            seen.append((trades._login, trades._multiplier))
            return real(*args, **kwargs)

        send = self.fake_bot.send_message

        async def hijack(*args, **kwargs):
            trades._login, trades._multiplier = 999, 1.0      # «чужой» счёт
            return await send(*args, **kwargs)

        self.fake_bot.send_message = hijack
        with patch.object(trades, "fmt_account_event", spy):
            await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(seen, [(123, 24.0)] * 2)

    async def test_mt5_first_then_hook_stays_silent(self):
        self.deal(10, -12.74, "Profit Withdrawal")
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(len(self.chat), 1)
        self.assertIn("Профит списан со стратегии", self.chat[0][1])
        await self.hook()
        self.assertEqual(len(self.chat), 1)
        self.assertEqual(self.edits, 0)
        self.assertEqual(len(self.feed()), 1)
        # кошелёк считает приход по-прежнему — меняется только уведомление
        self.assertEqual(partner.kv_get(self.db, "wallet_in:CU1"), "12.74")

    async def test_hook_after_agent_synced_row_sends_exact_mt5_text(self):
        self.deal(10, -12.74, "Profit Withdrawal")     # агент успел, бот ещё нет
        await self.hook()
        self.assertEqual(len(self.chat), 1)
        first = self.chat[0][1]
        self.assertIn("Профит списан со стратегии", first)
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(self.chat, [["1", first]], "бот не шлёт и не правит")
        self.assertEqual([i["event_key"] for i in self.feed()], ["trade:123:10"])

    async def test_webhook_notification_retries_from_durable_outbox(self):
        fail = AsyncMock(return_value=None)
        with patch.object(webhook_server, "notify", fail):
            response = await self.client.get(
                "/hook/deposit?token=hook-test&customer_no=CU9&amount=5&currency=USD&tx_id=retry1")
            self.assertEqual(response.status, 200, await response.text())
            await asyncio.gather(*list(webhook_server._background))

        rows = self.db.execute("SELECT event_key,attempts,delivered_at FROM webhook_outbox").fetchall()
        self.assertEqual(len(rows), 1)
        event_key, attempts, delivered_at = rows[0]
        self.assertEqual(attempts, 1)
        self.assertIsNone(delivered_at)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM seen WHERE kind='deposit' AND id='retry1'").fetchone()[0], 1)

        # Reopen the state DB to verify the pending event survives a restart.
        self.db.close()
        self.db = partner.open_db(str(Path(self.tmp.name) / "state.db"))
        restarted_app = {push.DB_KEY: self.db}
        # Make the persisted backoff due without waiting in a test.
        self.db.execute("UPDATE webhook_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00'")
        self.db.commit()
        succeed = AsyncMock(return_value=42)
        with patch.object(webhook_server, "notify", succeed):
            await webhook_server.deliver_webhook_outbox(restarted_app)
            await webhook_server.deliver_webhook_outbox(restarted_app)
        succeed.assert_awaited_once()
        final = self.db.execute("SELECT attempts,delivered_at FROM webhook_outbox WHERE event_key=?",
                                (event_key,)).fetchone()
        self.assertEqual(final[0], 2)
        self.assertIsNotNone(final[1])

    async def test_capital_to_strategy_is_the_same_event_as_hook(self):
        await self.hook(amount="100", tx="tx2")
        self.deal(11, 2400.0, "Deposit")       # 2400 ÷ 24 = 100 своих денег
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(len(self.chat), 1)
        self.assertIn("Заведено на стратегию", self.chat[0][1])

    async def test_same_amount_with_different_tx_are_both_processed(self):
        # MONEY-04: повторное пополнение на ту же сумму с другим tx_id не отсекается
        await self.hook(amount="100", tx="tx_deposit_1")
        await self.hook(amount="100", tx="tx_deposit_2")
        self.assertEqual(len(self.chat), 2)
        self.assertEqual(len(self.feed()), 2)

    def test_stored_capital_prefers_local_history_after_withdrawal(self):
        # MONEY-03: вывод капитала не должен перебиваться старым capital_hist
        db = store.open_db(":memory:")
        self.addCleanup(db.close)
        store.save_state(db, 1001, balance=5000.0, equity=5000.0, currency="USD",
                         server="Tag-Live", capital_hist=10000.0)
        with patch.object(trades, "_store_db", return_value=db),              patch.object(trades, "_login", 1001),              patch.object(trades, "HAS_MT5", False),              patch.object(trades, "_multiplier", 1),              patch.object(trades, "_capital_moves", return_value=7000.0),              patch.object(trades, "archive", return_value=[]):
            self.assertEqual(trades._stored_capital(), 7000.0)

    async def test_different_amounts_are_different_events(self):
        await self.hook()
        self.deal(10, -20.0, "Profit Withdrawal")
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(len(self.chat), 2)
        self.assertIn("Пополнение баланса Tag Markets", self.chat[0][1])
        self.assertEqual(self.edits, 0)

    async def test_guest_copy_still_gets_its_own_message(self):
        accounts.add({**self.acc, "owner": "2"})
        await self.hook()
        self.deal(10, -12.74, "Profit Withdrawal")
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual([who for who, _ in self.chat], ["1", "2"])
        self.assertIn("Профит списан со стратегии", self.chat[0][1])
        self.assertIn("Профит списан со стратегии", self.chat[1][1])
        self.assertIn("Вывод профита", self.chat[0][1])

    async def test_mt5_during_hook_send_is_applied_after_it(self):
        # строка MT5 заявлена, пока вебхук ещё ждёт ответа Telegram
        when = trades.clock()

        async def slow_send(text):
            status = await partner.announce_once(
                self.db, "CU1", 1274, when, "mt5", True, "ТОЧНЫЙ ТЕКСТ",
                ("withdrawals", "trade:123:10", "SONIC · Вывод", "точный"), "1",
                self.fail_send, self.edit_cb, ref="123:10")
            self.assertEqual(status, "merged")
            return await self.hook_send(None, text)

        status = await partner.announce_once(
            self.db, "CU1", 1274, when, "hook", False, "нейтральный",
            ("deposit", "wallet:CU1:tx1", "SONIC · Пополнение", "нейтральный"), "1",
            slow_send, self.edit_cb)
        self.assertEqual(status, "sent")
        self.assertEqual(self.chat, [["1", "ТОЧНЫЙ ТЕКСТ"]])
        self.assertEqual(self.feed()[0]["body"], "точный")

    async def test_failed_mt5_send_is_retried_by_the_same_ticket(self):
        when = trades.clock()
        args = (self.db, "CU1", 1274, when, "mt5", True, "текст",
                ("withdrawals", "trade:123:10", "SONIC · Вывод", "текст"), "1")
        self.assertEqual(await partner.announce_once(*args, self.none_send, self.edit_cb,
                                                     ref="123:10"), "failed")
        self.assertEqual(await partner.announce_once(*args, self.ok_send, self.edit_cb,
                                                     ref="123:10"), "sent")
        self.assertEqual(len(self.chat), 1)

    async def fail_send(self, text):
        raise AssertionError("второе сообщение не должно уходить")

    async def none_send(self, text):
        return None

    async def ok_send(self, text):
        return await self.hook_send(None, text)

    async def edit_cb(self, chat, msg, text):
        return await self.hook_edit(None, chat, msg, text)

    async def test_reinvest_halves_from_different_rounds_become_one_message(self):
        moment = trades.clock()
        self.deal(20, -6.0, "Adjust-6.00", moment)
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(len(self.chat), 1)
        self.assertIn("уйдёт в капитал", self.chat[0][1])
        self.assertIn("шаг 1 из 2", self.chat[0][1])
        self.deal(21, 144.0, "Upgrade-144.00", moment)
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(len(self.chat), 1, "вторая половина не пишет отдельно")
        self.assertIn("Профит добавлен в капитал", self.chat[0][1])
        self.assertEqual(len(self.feed()), 1)
        self.assertEqual(partner.kv_get(self.db, "mt5_last_ticket:1:123"), "21")

    async def test_reinvest_with_upgrade_ticket_first_is_one_message(self):
        moment = trades.clock()
        self.deal(30, 144.0, "Upgrade-144.00", moment)
        self.deal(31, -6.0, "Adjust-6.00", moment)
        await self.bot.poll_mt5(self.fake_bot, self.db)
        self.assertEqual(len(self.chat), 1)
        self.assertIn("Профит добавлен в капитал", self.chat[0][1])
        self.assertIn("6.00", self.chat[0][1])
        self.assertNotIn("-6.00", self.chat[0][1], "реинвест — не вывод: сумма без минуса")
        self.assertEqual(partner.kv_get(self.db, "mt5_last_ticket:1:123"), "31")


class RollupCarryTests(unittest.TestCase):
    """Свёртка месяцев не должна терять пополнения и выводы в капитале и кошельке."""

    def setUp(self):
        import bot
        self.bot = bot
        self.tmp = tempfile.TemporaryDirectory()
        self.saved_path, accounts.PATH = accounts.PATH, str(Path(self.tmp.name) / "accounts.json")
        self.db = partner.open_db(str(Path(self.tmp.name) / "state.db"))
        self.tdb = store.open_db(str(Path(self.tmp.name) / "trades.db"))
        trades._db = self.tdb
        self.acc = {"owner": "1", "name": "SONIC", "strategy": "SONIC", "login": 123,
                    "password": "x", "server": "Demo", "multiplier": 24, "cabinet": "CU1",
                    "base": 100.0, "base_at": "2026-07-05T00:00:00"}
        accounts.add(self.acc)
        store.save_state(self.tdb, 123, 60000, 60000, "USD", "Demo")

    def tearDown(self):
        trades._db = None
        accounts.PATH = self.saved_path
        self.db.close()
        self.tdb.close()
        self.tmp.cleanup()

    def deal(self, ticket, net, comment, moment):
        store.save_deals(self.tdb, 123, [{
            "ticket": ticket, "time": moment, "symbol": "", "side": "", "volume": 0,
            "price": 0, "profit": net, "swap": 0, "commission": 0, "net": net,
            "is_balance": True, "is_closing": False, "is_opening": False, "comment": comment}])

    def roll(self, keep="2026-09-01"):
        self.bot.carry_before_rollup(self.db, keep)
        store.rollup(self.tdb, keep, trades.is_transfer, trades.is_perf_fee, None,
                     trades.is_profit_side, trades.REPORT_FROM.isoformat())

    def capital(self):
        trades.use(accounts.load()[0])
        return trades.capital()

    def closing(self, ticket, net, when):
        store.save_deals(self.tdb, 123, [{
            "ticket": ticket, "time": when, "symbol": "X", "side": "buy", "volume": 1, "price": 1,
            "profit": net, "swap": 0, "commission": 0, "net": net,
            "is_balance": False, "is_closing": True, "is_opening": False, "comment": ""}])

    def test_rollup_preserves_unavailable_return(self):
        store.save_state(self.tdb, 123, 0, 0, "USD", "Demo")
        self.closing(1, 0.07, "2026-08-12T10:00:00")
        store.rollup(self.tdb, "2026-09-01", trades.is_transfer, trades.is_perf_fee,
                     self.bot.month_growth, trades.is_profit_side, trades.REPORT_FROM.isoformat())
        month, = store.months(self.tdb, 123)
        self.assertEqual(month["growth_unavailable"], 1)
        self.assertIsNone(month["growth"])
        self.assertIsNone(trades.TradeReturns([], current=100).period([], [month]))

    def test_release_announcements_are_sent_once_with_quotes_and_push(self):
        import asyncio, types
        class FakeBot:
            def __init__(self):
                self.sent = []
            async def send_message(self, chat_id, text, reply_markup=None, **kw):
                self.sent.append((chat_id, text))
                return types.SimpleNamespace(message_id=len(self.sent))
        def entry(v, **kw):
            return {"v": v, "date": "2026-11-13", "title": f"Запись {v[-2:]}", "added": [], "changed": [], "removed": [], **kw}
        entries = [entry("20261113-01", added=["a"]), entry("20261113-02", added=["x & y"], changed=["y"], removed=["z"])]
        text = self.bot.release_text(entries[1])
        self.assertIn("🆕 <b>Обновление Platformer</b> · сборка 02", text)
        self.assertIn("13 ноября 2026", text)
        for label in ("➕ <b>Добавлено</b>", "🔧 <b>Изменено</b>", "➖ <b>Убрано</b>"):
            self.assertIn(label, text)
        self.assertEqual(text.count("<blockquote>"), 3)
        self.assertIn("x &amp; y", text)                          # пункты экранируются
        self.assertNotIn("Убрано", self.bot.release_text(entries[0]))      # пустые группы не показываем
        with patch.object(self.bot, "release_entries", return_value=entries):
            fb = FakeBot()
            self.assertEqual(asyncio.run(self.bot.announce_release(fb, self.db)), 1)     # первый запуск — только свежая запись
            self.assertEqual([c for c, _ in fb.sent], [1])
            row = self.db.execute("SELECT title, body FROM notifications WHERE event_key='release:20261113-02'").fetchone()
            self.assertEqual(row[0], "Обновление: Запись 02")
            self.assertIn("Добавлено: x & y", row[1])
            self.assertEqual(asyncio.run(self.bot.announce_release(fb, self.db)), 0)     # повторно не шлём
        newer = entries + [entry("20261113-03", changed=["c"]), entry("20261113-04", added=["d"])]
        with patch.object(self.bot, "release_entries", return_value=newer):
            fb2 = FakeBot()
            self.assertEqual(asyncio.run(self.bot.announce_release(fb2, self.db)), 2)    # каждое улучшение — отдельным сообщением
            self.assertIn("сборка 03", fb2.sent[0][1])
            self.assertIn("сборка 04", fb2.sent[1][1])

    def test_capital_moves_index_matches_brute_force_and_is_built_once(self):
        # индекс «движения капитала после даты» даёт те же суммы, что и прямой перебор, и строится один раз на список
        import random
        trades.use(accounts.load()[0])
        rnd = random.Random(7)
        t0 = datetime(2026, 1, 1)
        rows = []
        for i in range(400):
            comment = rnd.choice(["Deposit", "Withdraw", "Adjust-6.92", "Upgrade-166.08", "Transfer", ""])
            rows.append({"ticket": i, "time": t0 + timedelta(hours=rnd.randint(0, 3000)), "is_balance": bool(comment),
                         "is_closing": not comment, "comment": comment, "net": rnd.uniform(-500, 500)})
        rnd.shuffle(rows)                      # порядок строк не должен иметь значения

        def brute(when, source):
            return sum(trades.own_amount(r) for r in source if r["is_balance"] and trades.is_transfer(r)
                       and r["time"] > when and not trades.is_profit_side(r))
        for _ in range(80):
            when = t0 + timedelta(hours=rnd.randint(-50, 3100))
            self.assertAlmostEqual(trades.capital_moves_after(rows, when), brute(when, rows), places=6)
        self.assertAlmostEqual(trades.capital_moves_after(rows, rows[0]["time"]), brute(rows[0]["time"], rows), places=6)  # строго «после»
        calls = []
        real = trades.own_amount
        probe = list(rows)
        with patch.object(trades, "own_amount", side_effect=lambda r: calls.append(1) or real(r)):
            for _ in range(300):
                trades.capital_moves_after(probe, t0)
        self.assertLessEqual(len(calls), len(probe))            # не 300 × строк, как раньше
        probe.append({"ticket": 999, "time": t0 + timedelta(hours=4000), "is_balance": True, "is_closing": False,
                      "comment": "Deposit", "net": 2400.0})
        self.assertAlmostEqual(trades.capital_moves_after(probe, t0), brute(t0, probe), places=6)   # список изменился — индекс пересобран

    def test_term_status_and_stats(self):
        # срок счёта: идёт → вышел; «продолжить» оставляет счёт, без него контракт аннулируется
        self.deal(1, 2400.0, "Deposit", datetime(2026, 8, 10, 12))
        self.closing(10, 100.0, datetime(2026, 9, 5, 12))
        self.closing(11, 50.0, datetime(2026, 9, 20, 12))
        self.closing(12, 200.0, datetime(2026, 10, 15, 12))      # уже после срока — в итоги не входит
        acc = {**accounts.load()[0], "term_start": "2026-09-01", "term_end": "2026-09-30", "term_continue": False}
        running = self.bot.term_state(acc, today=date(2026, 9, 15))
        self.assertEqual((running["status"], running["days_left"], running["stats"]), ("active", 15, None))
        self.assertEqual(self.bot.term_state(acc, today=date(2026, 9, 30))["status"], "active")   # последний день — ещё срок
        ended = self.bot.term_state(acc, today=date(2026, 10, 1))
        self.assertEqual(ended["status"], "annulled")
        stats = ended["stats"]
        self.assertAlmostEqual(stats["income"], (100.0 + 50.0) * 0.7, places=2)
        self.assertGreater(stats["was"], 0)
        self.assertAlmostEqual(stats["total"], stats["capital_end"] + stats["income"], places=6)
        self.assertEqual((stats["start"], stats["end"], stats["days"]), ("2026-09-01", "2026-09-30", 29))
        keep = self.bot.term_state({**acc, "term_continue": True}, today=date(2026, 10, 1))
        self.assertEqual(keep["status"], "ended")
        self.assertIsNone(self.bot.term_state({**acc, "term_end": None}))

    def test_account_term_reminders_are_sent_once(self):
        import miniapp
        self.closing(10, 100.0, datetime(2026, 9, 5, 12))
        miniapp._change_account("1", 123, "PATCH", {"term_start": "2026-09-01", "term_end": "2026-09-30", "term_continue": False})
        def run(day):
            with patch.object(trades, "clock", return_value=datetime(2026, 9, day, 10)):
                return miniapp.check_account_terms(self.db)
        self.assertEqual(run(1), ["tagterm:123:2026-09-30:30"])   # осталось 29 дней ≤ 30 → первое напоминание
        self.assertEqual(run(1), [])                       # повторно не шлём
        self.assertEqual(len(run(24)), 1)                  # осталось 6 дней → порог 7
        self.assertEqual(run(24), [])
        self.assertEqual(len(run(29)), 1)                  # остался 1 день → порог 1
        with patch.object(trades, "clock", return_value=datetime(2026, 10, 1, 10)):
            done = miniapp.check_account_terms(self.db)    # срок вышел → итоги
        self.assertEqual(len(done), 1)
        row = self.db.execute("SELECT title, body FROM notifications WHERE event_key LIKE ?", ("tagterm:123:2026-09-30:0",)).fetchone()
        self.assertIn("Срок вышел", row[0])
        self.assertIn("аннулирован", row[1])
        self.assertIn("+70.00", row[1])                     # 100 × 0.7 дохода за срок

    def test_account_term_fields_are_validated_and_saved(self):
        import miniapp
        miniapp._change_account("1", 123, "PATCH", {"term_start": "2026-09-01", "term_end": "2027-01-15", "term_continue": True})
        saved = accounts.load()[0]
        self.assertEqual((saved["term_start"], saved["term_end"], saved["term_continue"]), ("2026-09-01", "2027-01-15", True))
        for bad in ({"term_end": "2026-08-01"}, {"term_end": "15.01.2027"}, {"term_continue": "yes"}, {"term_end": "2099-01-01"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                miniapp._change_account("1", 123, "PATCH", bad)
        miniapp._change_account("1", 123, "PATCH", {"term_end": None})
        cleared = accounts.load()[0]
        self.assertIsNone(cleared["term_end"])
        self.assertFalse(cleared["term_continue"])

    def test_base_capital_survives_rollup(self):
        self.deal(1, 2400.0, "Deposit", datetime(2026, 8, 10, 12))      # +100 своих денег
        self.deal(2, -1200.0, "Withdraw", datetime(2026, 8, 20, 12))    # −50
        self.deal(3, 480.0, "Deposit", datetime(2026, 9, 5, 12))        # +20, живая
        self.assertAlmostEqual(self.capital(), 170.0)
        self.roll()
        self.assertEqual(len(store.fetch(self.tdb, 123, datetime(2000, 1, 1),
                                         datetime(2100, 1, 1))), 1, "август свёрнут")
        self.assertAlmostEqual(self.capital(), 170.0)
        self.roll()                                                       # повтор безвреден
        self.assertAlmostEqual(self.capital(), 170.0)

    def test_wallet_balance_survives_rollup(self):
        partner.wallet_add(self.db, "CU1", 200.0)
        partner.kv_set(self.db, "wallet_since:CU1", "2026-07-05T00:00:00")
        self.deal(1, 2400.0, "Deposit", datetime(2026, 8, 10, 12))      # 100 вернулось в стратегию
        self.deal(2, 480.0, "Deposit", datetime(2026, 9, 5, 12))        # ещё 20
        self.assertAlmostEqual(partner.wallet_balance(self.db, "CU1")[0], 80.0)
        self.roll()
        self.assertAlmostEqual(partner.wallet_balance(self.db, "CU1")[0], 80.0)
        self.roll()
        self.assertAlmostEqual(partner.wallet_balance(self.db, "CU1")[0], 80.0)


class GrowthAndRollupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "trades.db")
        self.db = store.open_db(self.path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    @staticmethod
    def closing(ticket, moment, net=10.0):
        return {"ticket": ticket, "time": moment, "symbol": "X", "side": "buy", "volume": 1,
                "price": 1, "profit": net, "swap": 0, "commission": 0, "net": net,
                "is_balance": False, "is_closing": True, "is_opening": False, "comment": ""}

    def test_growth_compounds_months_and_adds_within_a_month(self):
        one = trades.growth_pct([self.closing(1, datetime(2026, 8, 3))], current=100.0)
        same = trades.growth_pct([self.closing(1, datetime(2026, 8, 3)),
                                  self.closing(2, datetime(2026, 8, 9))], current=100.0)
        two = trades.growth_pct([self.closing(1, datetime(2026, 8, 3)),
                                 self.closing(2, datetime(2026, 9, 9))], current=100.0)
        self.assertAlmostEqual(same, 2 * one)
        self.assertAlmostEqual(two, ((1 + one / 100) ** 2 - 1) * 100)
        self.assertGreater(two, 2 * one)

    def test_archive_percent_uses_stored_month_growth_not_current_capital(self):
        month = {"month": "2026-08", "trades": 3, "gross": 50.0, "platform": 0.0, "growth": 5.0}
        with patch.object(trades, "monthly", return_value=[month]), \
             patch.object(trades, "fetch", return_value=[]), \
             patch.object(trades, "capital", return_value=100000.0):
            text = trades.fmt_archive("USD")
        self.assertIn("+5%", text)
        self.assertNotIn("+0.0", text)      # 35 ÷ 100000 — от сегодняшнего капитала

    def test_client_deposit_counter_commits_atomically_with_seen(self):
        with closing(partner.open_db(str(Path(self.tmp.name) / "state.db"))) as db:
            row = {"amount": "10", "currency": "USD", "customer_no": "CU9", "tx_id": "t1"}

            def boom(fresh, first_run):
                partner.fmt_deposit(db, row)
                raise RuntimeError("очередь не записалась")

            with self.assertRaises(RuntimeError):
                partner.unseen(db, "deposit", [row], on_fresh=boom)
            self.assertIsNone(partner.kv_get(db, "client_deposits:CU9"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM seen").fetchone()[0], 0)
            partner.unseen(db, "deposit", [row],
                           on_fresh=lambda fresh, first_run: partner.fmt_deposit(db, row))
            self.assertEqual(partner.kv_get(db, "client_deposits:CU9"), "10.00")

    def test_rollup_locks_before_reading_and_deletes_only_what_it_read(self):
        store.save_state(self.db, 5, 100, 100, "USD", "Demo")
        store.save_deals(self.db, 5, [self.closing(1, datetime(2026, 7, 3))])
        seen = {}

        def growth_of(login, rows):
            # агент досылает старую сделку уже после чтения: её не должно удалить
            self.db.execute(
                "INSERT INTO deals (login, ticket, time, net, is_balance, is_closing, "
                "is_opening, comment) VALUES (5, 99, '2026-07-04T00:00:00', 1, 0, 1, 0, '')")
            other = sqlite3.connect(self.path, timeout=0)
            try:
                other.execute("INSERT INTO deals (login, ticket, time) VALUES (5, 100, 'x')")
            except sqlite3.OperationalError as e:
                seen["locked"] = str(e)
            finally:
                other.close()
            return 1.0

        removed = store.rollup(self.db, "2026-09-01", trades.is_transfer, trades.is_perf_fee,
                               growth_of, trades.is_profit_side)
        self.assertEqual(removed, 1)
        self.assertIn("locked", seen.get("locked", ""), "запись заблокирована до чтения")
        left = [r["ticket"] for r in self.db.execute("SELECT ticket FROM deals")]
        self.assertEqual(left, [99], "досланная сделка не удалена вслепую")


class AuthTests(unittest.TestCase):
    def test_authentication_and_tamper(self):
        self.assertEqual(miniapp.validate_init_data(signed(42), "test-token")["id"], 42)
        for raw in ("", signed().replace("hash=", "hash=0"), signed(timestamp=time.time()-90000),
                    signed(timestamp=time.time()+1000), signed()+"&auth_date=10", signed(uid="1")):
            with self.subTest(raw=raw[:20]), self.assertRaises((ValueError, TypeError)):
                miniapp.validate_init_data(raw, "test-token")


class BroadcastFormatTests(unittest.TestCase):
    def test_trade_notification_has_mini_app_then_dashboard(self):
        with patch.dict(os.environ, {"MINI_APP_URL": "https://crownfail.shop/tagmarkets/app/"}):
            buttons = miniapp.logic.trade_notification_buttons().inline_keyboard
        self.assertEqual(len(buttons), 2)
        self.assertEqual(buttons[0][0].web_app.url, "https://crownfail.shop/tagmarkets/app/")
        self.assertEqual(buttons[1][0].callback_data, "dash")

    def test_dashboard_opens_miniapp_first_with_or_without_accounts(self):
        with patch.dict(os.environ, {"MINI_APP_URL": "https://crownfail.shop/tagmarkets/app/"}):
            with patch.object(accounts, "cabinets", return_value={}):
                _, markup = miniapp.logic.dashboard(1)
                self.assertEqual(markup.inline_keyboard[0][0].web_app.url,
                                 "https://crownfail.shop/tagmarkets/app/")
            with patch.object(accounts, "cabinets", return_value={"CU1": {
                "holder": "Test", "accounts": [{}]
            }}), patch.object(miniapp.logic, "account_totals", return_value=None):
                _, markup = miniapp.logic.dashboard(1)
                self.assertEqual(markup.inline_keyboard[0][0].web_app.url,
                                 "https://crownfail.shop/tagmarkets/app/")

    def test_editor_html_is_canonical_and_untrusted_markup_is_escaped(self):
        self.assertEqual(miniapp.sanitize_broadcast_html(
            '<b>Заголовок <i>текст</b> после</i><script>alert(1)</script>'),
            '<b>Заголовок <i>текст</i></b> послеalert(1)')
        self.assertEqual(miniapp.sanitize_broadcast_html('<a href="https://bad.example">текст</a>'),
                         'текст')
        self.assertEqual(miniapp.sanitize_broadcast_html('<b>открыто'), '<b>открыто</b>')

    def test_previous_month_is_complete_calendar_month(self):
        title, first, last, _ = miniapp.logic.period('lastmonth')
        self.assertEqual(title, 'Прошлый месяц')
        self.assertEqual(first.day, 1)
        self.assertEqual((last + timedelta(microseconds=1)).day, 1)
        self.assertLess(first, last)

    def test_previous_week_includes_weekend(self):
        _, first, last, _ = miniapp.logic.period('lastweek')
        self.assertEqual(first.weekday(), 0)
        self.assertEqual(last.weekday(), 6)

    def test_trade_pairs_like_terminal(self):
        # вход связывается со своим выходом: по номеру позиции, а у старых
        # сделок без него — по порядку, как закрывает MT5
        t = datetime(2026, 9, 1, 10)
        deal = lambda ticket, mins, side, price, opening, pos=None, net=0: {
            "ticket": ticket, "time": t + timedelta(minutes=mins), "side": side, "price": price,
            "is_opening": opening, "is_closing": not opening, "position": pos, "net": net, "volume": .02}
        # side у входа и выхода — направление позиции (BUY-позицию закрывает BUY-строка)
        # по номеру позиции: вторая BUY закрыта раньше первой
        pairs = miniapp.trade_pairs([deal(1, 0, "BUY", 100, True, 7), deal(2, 1, "BUY", 101, True, 8),
                                     deal(3, 2, "BUY", 105, False, 8, 4), deal(4, 3, "BUY", 99, False, 7, -1)])
        self.assertEqual([(p["in_price"], p["out_price"]) for p in pairs], [(101, 105), (100, 99)])
        # без номеров: закрытие забирает самую раннюю открытую BUY
        pairs = miniapp.trade_pairs([deal(1, 0, "BUY", 100, True), deal(2, 1, "SELL", 103, True),
                                     deal(3, 2, "BUY", 102, False, net=2), deal(4, 3, "SELL", 101, False, net=2)])
        self.assertEqual([(p["side"], p["in_price"], p["out_price"]) for p in pairs],
                         [("BUY", 100, 102), ("SELL", 103, 101)])
        # вход до начала периода — выход без пары, направление по закрытию
        lone = miniapp.trade_pairs([deal(5, 0, "BUY", 110, False, 9, 3)])
        self.assertEqual((lone[0]["side"], lone[0]["in_price"]), ("BUY", None))

    def test_entry_deal_side_is_taken_as_is_and_exit_is_flipped(self):
        mt5 = type("Mt5", (), {"DEAL_TYPE_BUY": 0, "DEAL_TYPE_SELL": 1, "DEAL_ENTRY_IN": 0,
                               "DEAL_ENTRY_OUT": 1})
        deal = lambda kind, entry: type("Deal", (), {"type": kind, "entry": entry})()
        with patch.object(trades, "mt5", mt5):
            self.assertEqual(trades._position_side(deal(0, 0)), "BUY")      # вход покупкой
            self.assertEqual(trades._position_side(deal(1, 0)), "SELL")     # вход продажей
            self.assertEqual(trades._position_side(deal(1, 1)), "BUY")      # выход из BUY-позиции
            self.assertEqual(trades._position_side(deal(0, 1)), "SELL")

    def test_agent_position_reaches_database(self):
        # номер позиции от агента сохраняется — по нему график связывает
        # вход с выходом; старый агент его не шлёт, мусор отклоняется
        base = {"login": 777, "balance": 1, "equity": 1, "currency": "USD", "server": "S",
                "capital_hist": 1}
        row = {"ticket": 5, "time": "2026-09-01T10:00:00", "symbol": "XAUUSD", "side": "BUY",
               "volume": 0.02, "price": 2400, "profit": 0, "swap": 0, "commission": 0, "net": 0,
               "is_balance": False, "is_closing": False, "is_opening": True, "comment": ""}
        _, _, deals, _, _ = webhook_server._sync_payload({**base, "deals": [{**row, "position": 42}]})
        self.assertEqual(deals[0]["position"], 42)
        _, _, deals, _, _ = webhook_server._sync_payload({**base, "deals": [row]})
        self.assertIsNone(deals[0]["position"])
        for bad in (-1, "42", 1.5, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                webhook_server._sync_payload({**base, "deals": [{**row, "position": bad}]})
        db = store.open_db(":memory:")
        self.addCleanup(db.close)
        store.save_deals(db, 777, [{**row, "position": 42}])
        self.assertEqual(db.execute("SELECT position FROM deals").fetchone()[0], 42)

    def test_telegram_counts_emoji_as_two_caption_units(self):
        self.assertEqual(miniapp.telegram_length("😀" * 600), 1200)

    def test_same_login_on_another_server_is_rejected(self):
        """DATA-02: не смешивать данные при изменении server у login."""
        db = store.open_db(":memory:")
        self.addCleanup(db.close)
        store.save_state(db, 500, 10.0, 10.0, "USD", "Broker-A")
        with self.assertRaises(store.ServerMismatchError):
            store.save_state(db, 500, 20.0, 20.0, "USD", "Broker-B")
        self.assertEqual(store.get_state(db, 500)["balance"], 10.0)
        # Тот же сервер продолжает обновляться штатно.
        store.save_state(db, 500, 30.0, 30.0, "USD", "Broker-A")
        self.assertEqual(store.get_state(db, 500)["balance"], 30.0)

    def test_undelivered_portal_event_comes_back_next_round(self):
        """Сбой Telegram не должен съедать событие кабинета.

        unseen() отмечает событие до отправки (иначе повторный опрос
        продублировал бы сообщение), поэтому упавшая отправка означала
        потерю насовсем: ретраев в poll_portal нет.
        """
        db = partner.open_db(":memory:")
        self.addCleanup(db.close)
        rows = [{"id": "e1", "eventType": "DEPOSIT", "title": "Пополнение", "body": "+5"},
                {"id": "e2", "eventType": "TRADE_CLOSED", "title": "Сделка",
                 "templateVariables": {"amount": "0.25"}},
                {"id": "e3", "eventType": "DEPOSIT", "title": "Вывод", "body": "-7"}]
        partner.unseen(db, "portal", rows)          # первый запуск — только запоминаем

        async def dead_telegram(*a, **kw):
            raise RuntimeError("Telegram недоступен")

        partner.forget_seen(db, "portal", rows)     # событий никто не видел
        partner.unseen(db, "portal", [{"id": "seed"}])   # снимаем first_run
        asyncio.run(self._poll(db, rows, dead_telegram))

        # падение было на первом же событии: весь хвост вернулся в очередь,
        # доход из него не зачтён — иначе следующий круг прибавил бы его снова
        still = {r[0] for r in db.execute("SELECT id FROM seen WHERE kind='portal'")}
        self.assertEqual(still & {"e1", "e2", "e3"}, set())
        day = str(trades.clock().date())
        self.assertEqual(float(partner.kv_get(db, f"net_income:{day}", 0) or 0), 0.0)

        # а доход, посчитанный ДО падения, назад не возвращается: событие
        # дохода идёт первым, падаем на следующем за ним. Нужна чистая база:
        # _repeat_of_recent помнит отпечатки текстов от прошлого прогона
        db2 = partner.open_db(":memory:")
        self.addCleanup(db2.close)
        partner.unseen(db2, "portal", [{"id": "seed"}])
        asyncio.run(self._poll(db2, [rows[1], rows[0]], dead_telegram))
        still = {r[0] for r in db2.execute("SELECT id FROM seen WHERE kind='portal'")}
        self.assertIn("e2", still)          # зачтён — второй раз не придёт
        self.assertNotIn("e1", still)       # не доставлен — вернётся
        self.assertEqual(float(partner.kv_get(db2, f"net_income:{day}", 0) or 0), 0.25)

    @staticmethod
    async def _poll(db, rows, sender):
        with patch.object(bot.ibportal, "notifications", return_value=rows), \
                patch.object(bot, "send", sender), patch.object(bot, "FOUNDER", "1"):
            return await bot.poll_portal(None, None, db, "1")

    def test_daily_digest_goes_only_to_the_founder(self):
        """Сводка про агентские машины — личное дело основателя.

        Раньше она рассылалась по всем владельцам счетов, и клиент не мог
        её выключить: ручка update_alerts — не его. Функция вложена в
        замыкание с бесконечным циклом, поэтому проверяем её исходник.
        """
        body = inspect.getsource(bot).split("async def daily_digest(")[1]
        body = body.split("\n        async def ")[0].split("\n        asyncio.")[0]
        self.assertIn("update_alerts_on(db)", body)      # уважает ручку
        self.assertIn("send(bot, chat_id,", body)        # шлём основателю
        self.assertNotIn('a["owner"]', body)             # и никому больше
        # знаменатель — все счета: иначе молчащий агент даёт «0 из 0»
        self.assertIn("total = len(all_accs)", body)


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        accounts.PATH = str(Path(self.tmp.name) / "accounts.json")
        self.db = partner.open_db(str(Path(self.tmp.name) / "state.db"))
        partner.kv_set(self.db, "partner_link:1", "https://exfusion.ibportal.io/auth/register?e=test-link&a=1")
        self.tdb = store.open_db(str(Path(self.tmp.name) / "trades.db"))
        trades._db = self.tdb
        miniapp._rates.clear()
        self.acc = {"owner":"1", "name":"SONIC", "strategy":"SONIC", "login":123,
                    "password":"never-in-api", "server":"Demo", "multiplier":24,
                    "cabinet":"CU1", "holder":"Test"}
        accounts.add(self.acc)
        store.save_state(self.tdb, 123, 2400, 2400, "USD", "Demo", 100)
        self.app = web.Application(client_max_size=22 * 1024 * 1024)
        self.app[push.DB_KEY], self.app[push.TRADES_KEY] = self.db, self.tdb
        self._bg_stack = ExitStack()
        self._bg_stack.enter_context(patch.object(miniapp.push, "start", new=AsyncMock(return_value=None)))
        self._bg_stack.enter_context(patch.object(miniapp.push, "stop", new=AsyncMock(return_value=None)))
        miniapp.setup(self.app)
        self.app.router.add_post("/agent/sync", webhook_server.agent_sync)
        self.app.router.add_post("/agent/candles", webhook_server.agent_candles)
        self.app.router.add_post("/agent/claim", webhook_server.agent_claim)
        self.app.router.add_post("/agent/release", webhook_server.agent_release)
        self.app.router.add_post("/agent/role_change", webhook_server.agent_role_change)
        self.app.router.add_get("/agent/accounts", webhook_server.agent_accounts)
        self.app.router.add_post("/agent/heartbeat", webhook_server.agent_heartbeat)
        self.app.router.add_post("/agent/update_report", webhook_server.agent_update_report)
        self.app.router.add_get("/agent/update_status", webhook_server.agent_update_status)
        self.app.router.add_post("/agent/update_notify", webhook_server.agent_update_notify)
        self.app.router.add_get("/agent/machines_status", webhook_server.agent_machines_status)
        self.app.router.add_get("/status", webhook_server.status)
        self.app.router.add_route("*", "/hook/registration", webhook_server.on_registration)
        self.app.router.add_route("*", "/hook/deposit", webhook_server.on_deposit)
        webhook_server.TOKEN = "agent-test"
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self._bg_stack.close()
        trades._db = None
        self.db.close()
        self.tdb.close()
        self.tmp.cleanup()

    async def call(self, method, path, uid=1, **kwargs):
        return await self.client.request(method, path, headers={"X-Telegram-Init-Data":signed(uid)}, **kwargs)

    async def test_projects_single_persistence_and_ownership(self):
        before = await (await self.call("GET", "/api/bootstrap")).json()
        payload = {"name": "Project", "currency": "USD", "rate_percent": 2.5,
                   "period": "month", "multi": False, "accounts": [{"amount": 10000}],
                   "owner_id": "2", "user_id": 2, "total": 999999}
        response = await self.call("POST", "/api/projects", json=payload)
        self.assertEqual(response.status, 201, await response.text())
        project = await response.json()
        self.assertEqual((project["total"], project["expected_income"]), (10000, 250))
        self.assertEqual(len(project["accounts"]), 1)
        path = "/api/projects/" + project["id"]
        self.assertEqual((await self.call("GET", path)).status, 200)
        self.assertEqual(await (await self.call("GET", "/api/projects", uid=2)).json(), {"projects": []})
        for method in ("GET", "PATCH", "DELETE"):
            kwargs = {"json": {"name": "Stolen"}} if method == "PATCH" else {}
            self.assertEqual((await self.call(method, path, uid=2, **kwargs)).status, 404)
        for method, suffix, data in (("POST", "/accounts", {"amount": 1}),
                                     ("PATCH", "/accounts/" + project["accounts"][0]["id"], {"amount": 1}),
                                     ("DELETE", "/accounts/" + project["accounts"][0]["id"], None)):
            kwargs = {"json": data} if data else {}
            self.assertEqual((await self.call(method, path + suffix, uid=2, **kwargs)).status, 404)
        self.assertEqual((await self.client.get("/api/projects")).status, 401)
        import sqlite3
        with closing(sqlite3.connect(str(Path(self.tmp.name) / "state.db"))) as reopened:
            self.assertEqual(miniapp.projects.get(reopened, "1", project["id"])["total"], 10000)
        after = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual(before["accounts"], after["accounts"])
        self.assertEqual(before["totals"], after["totals"])

    async def test_projects_multi_account_lifecycle_and_recalculation(self):
        response = await self.call("POST", "/api/projects", json={"name": "Multi", "currency": "BYN",
                                  "rate_percent": 1.5, "period": "week", "multi": True,
                                  "accounts": [{"name": "Main", "amount": 5000}, {"amount": 3000}]})
        self.assertEqual(response.status, 201, await response.text())
        project = await response.json()
        path = "/api/projects/" + project["id"]
        first_id, second_id = [a["id"] for a in project["accounts"]]
        project = await (await self.call("POST", path + "/accounts", json={"name": "Reserve", "amount": 2000})).json()
        self.assertEqual((project["total"], project["expected_income"]), (10000, 150))
        project = await (await self.call("PATCH", path + "/accounts/" + second_id,
                                        json={"name": "Updated", "amount": 4000})).json()
        self.assertEqual((project["total"], project["expected_income"]), (11000, 165))
        self.assertEqual(project["accounts"][1]["id"], second_id)
        project = await (await self.call("PATCH", path, json={"rate_percent": 2, "period": "day"})).json()
        self.assertEqual((project["expected_income"], project["period"]), (220, "day"))
        self.assertEqual((await self.call("PATCH", path, json={"multi": False})).status, 400)
        self.assertEqual((await self.call("PATCH", path, json={"currency": "RUB"})).status, 400)
        for account_id in (second_id, project["accounts"][2]["id"]):
            response = await self.call("DELETE", path + "/accounts/" + account_id)
            self.assertEqual(response.status, 200, await response.text())
        project = await (await self.call("GET", path)).json()
        self.assertEqual((project["total"], project["multi"], project["accounts"][0]["id"]), (5000, True, first_id))
        self.assertEqual((await self.call("DELETE", path + "/accounts/" + first_id)).status, 400)
        self.assertEqual((await self.call("DELETE", path)).status, 200)
        self.assertEqual((await self.call("GET", path)).status, 404)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM project_accounts WHERE project_id=?", (project["id"],)).fetchone()[0], 0)

    async def test_adding_an_account_to_a_single_account_project_enables_multi_itself(self):
        created = await (await self.call("POST", "/api/projects", json={"name": "Solo", "currency": "USD",
            "rate_percent": 1, "period": "month", "multi": False, "accounts": [{"amount": 1000}]})).json()
        self.assertFalse(created["multi"])
        path = "/api/projects/" + created["id"]
        response = await self.call("POST", path + "/accounts", json={"name": "Second", "amount": 500})
        self.assertEqual(response.status, 201, await response.text())
        project = await response.json()
        self.assertTrue(project["multi"])
        self.assertEqual([a["amount"] for a in project["accounts"]], [1000, 500])
        self.assertEqual(project["accounts"][0]["id"], created["accounts"][0]["id"])

    async def test_projects_single_to_multi_preserves_ids_and_amount(self):
        payload = {"name": "Single", "currency": "RUB", "rate_percent": 0,
                   "period": "month", "multi": False, "accounts": [{"amount": 5000}]}
        first = await (await self.call("POST", "/api/projects", json=payload)).json()
        other = await (await self.call("POST", "/api/projects", json=payload, uid=2)).json()
        path = "/api/projects/" + first["id"]
        converted = await (await self.call("PATCH", path, json={"multi": True})).json()
        self.assertEqual(converted["id"], first["id"])
        self.assertEqual(converted["accounts"], first["accounts"])
        converted = await (await self.call("POST", path + "/accounts", json={"amount": 3000})).json()
        self.assertEqual(converted["total"], 8000)
        foreign_id = other["accounts"][0]["id"]
        self.assertEqual((await self.call("PATCH", path + "/accounts/" + foreign_id, json={"amount": 1})).status, 404)
        self.assertEqual((await self.call("DELETE", path + "/accounts/" + foreign_id)).status, 404)
        self.assertEqual((await self.call("PATCH", path, json={"accounts": [{"id": foreign_id, "amount": 1}]})).status, 404)
        self.assertEqual((await (await self.call("GET", path)).json())["total"], 8000)

    async def test_project_accounts_can_move_to_position_and_keep_records(self):
        created = await (await self.call("POST", "/api/projects", json={
            "name": "Ordered", "currency": "USD", "rate_percent": 1,
            "period": "month", "multi": True,
            "accounts": [{"name": f"A{i}", "amount": i * 100} for i in range(1, 6)]})).json()
        path = f"/api/projects/{created['id']}/accounts/reorder"
        moved = await self.call("POST", path, json={"account_id": created["accounts"][4]["id"], "position": 1})
        self.assertEqual(moved.status, 200, await moved.text())
        result = await moved.json()
        self.assertEqual([a["id"] for a in result["accounts"]],
                         [created["accounts"][i]["id"] for i in (4, 0, 1, 2, 3)])
        self.assertEqual([a["position"] for a in result["accounts"]], [1, 2, 3, 4, 5])
        self.assertEqual([a["amount"] for a in result["accounts"]], [500, 100, 200, 300, 400])
        self.assertEqual(result["total"], 1500)
        self.assertEqual((await self.call("POST", path, json={"account_id": "missing", "position": 1})).status, 404)
        self.assertEqual((await self.call("POST", path, json={"account_id": created["accounts"][4]["id"], "position": 6})).status, 400)
        self.assertEqual((await self.call("POST", path, json={"account_id": created["accounts"][4]["id"], "position": "1"})).status, 400)

    async def test_account_contract_end_stops_accrual_and_notifies_once(self):
        base = {"name": "Term", "currency": "USD", "rate_percent": 1, "period": "day", "multi": True, "capitalization": True,
                "capitalization_from": "2026-10-01"}
        with patch.object(projects, "today", return_value=date(2026, 10, 11)):
            saved = projects.save(self.db, "1", {**base, "accounts": [
                {"name": "A", "amount": 1000, "income_to": "2026-10-21"}, {"name": "B", "amount": 1000}]})
            a, b = saved["accounts"]
            self.assertEqual((a["contract_status"], a["days_left"]), ("active", 10))
            self.assertIsNone(b["contract_status"])
            self.assertTrue(a["contract_capitalization"])
            self.assertAlmostEqual(a["contract_final_alt"], 1000 + 1000 * 0.01 * 20, places=2)   # без капитализации: простой процент
            self.assertAlmostEqual(a["contract_difference"], a["contract_final"] - a["contract_final_alt"], places=2)
            self.assertAlmostEqual(a["contract_final"], 1000 * 1.01 ** 20, places=2)   # 20 дней с 1 по 21 октября
            with self.assertRaises(ValueError):
                projects.save(self.db, "1", {**base, "accounts": [{"amount": 1, "income_from": "2026-10-10", "income_to": "2026-10-10"}]}, saved["id"])
        with patch.object(projects, "today", return_value=date(2026, 11, 30)):
            done = projects.get(self.db, "1", saved["id"])["accounts"][0]
            self.assertEqual((done["contract_status"], done["days_left"], done["earning"]), ("completed", 0, False))
            self.assertAlmostEqual(done["current_amount"], 1000 * 1.01 ** 20, places=2)  # баланс заморожен
            self.assertEqual(done["expected_income"], 0)
        with patch.object(projects, "today", return_value=date(2026, 10, 14)):    # 7 дней до конца
            first = projects.check_contract_terms(self.db)
            self.assertEqual(len(first), 1)
            self.assertEqual(projects.check_contract_terms(self.db), [])         # повторно не шлём
        with patch.object(projects, "today", return_value=date(2026, 10, 21)):
            self.assertEqual(len(projects.check_contract_terms(self.db)), 1)     # день завершения
            self.assertEqual(projects.announce_contract_term(self.db), ["1"])       # анонс — один раз на владельца
            self.assertEqual(projects.announce_contract_term(self.db), [])

    async def test_project_term_is_inherited_by_accounts_without_their_own(self):
        base = {"name": "Term", "currency": "USD", "rate_percent": 1, "period": "day", "multi": True,
                "capitalization": True, "capitalization_from": "2026-10-01", "income_to": "2026-10-21"}
        with patch.object(projects, "today", return_value=date(2026, 10, 11)):
            saved = projects.save(self.db, "1", {**base, "accounts": [
                {"name": "A", "amount": 1000}, {"name": "B", "amount": 1000, "income_to": "2026-11-10"}]})
            a, b = saved["accounts"]
            self.assertEqual(saved["income_to"], "2026-10-21")
            self.assertEqual((a["term_end"], a["term_inherited"], a["income_to"]), ("2026-10-21", True, None))
            self.assertEqual((b["term_end"], b["term_inherited"]), ("2026-11-10", False))     # свой срок главнее
            self.assertEqual((a["contract_status"], a["days_left"]), ("active", 10))
            self.assertAlmostEqual(a["contract_final"], 1000 * 1.01 ** 20, places=2)
            self.assertEqual(b["days_left"], 30)
            # срок проекта поменяли — аккаунт без своего срока едет за ним, редактирование формы не «прилипает»
            moved = projects.save(self.db, "1", {"income_to": "2026-10-31"}, saved["id"])
            self.assertEqual(moved["accounts"][0]["term_end"], "2026-10-31")
            self.assertIsNone(moved["accounts"][0]["income_to"])
            # проверки: срок не раньше начала начислений
            with self.assertRaises(ValueError):
                projects.save(self.db, "1", {"income_from": "2026-10-10", "income_to": "2026-10-10"}, saved["id"])
            with self.assertRaises(ValueError):
                projects.save(self.db, "1", {"accounts": [{"name": "A", "amount": 1, "income_from": "2026-11-01"}]}, saved["id"])
            # напоминания приходят и аккаунтам, которые наследуют срок проекта
        with patch.object(projects, "today", return_value=date(2026, 10, 24)):
            self.assertEqual(len(projects.check_contract_terms(self.db)), 2)   # A: 7 дней (наследует), B: 17 дней → порог 30
        # срок проекта убрали: аккаунт без своего срока снова бессрочный, свой срок остался
        with patch.object(projects, "today", return_value=date(2026, 10, 11)):
            cleared = projects.save(self.db, "1", {"income_to": None}, saved["id"])
            a2, b2 = cleared["accounts"]
            self.assertIsNone(a2["term_end"])
            self.assertIsNone(a2["contract_status"])
            self.assertEqual(b2["term_end"], "2026-11-10")

    async def test_account_fixed_income_is_paid_on_top_of_the_percent_rate(self):
        with patch.object(projects, "today", return_value=date(2026, 10, 2)):
            saved = projects.save(self.db, "1", {"name": "Mixed", "currency": "USD", "rate_percent": 2,
                "period": "month", "multi": True,
                "accounts": [{"name": "A", "amount": 1000, "fixed_income": 50}, {"name": "B", "amount": 1000}]})
            first, second = saved["accounts"]
            self.assertEqual(first["fixed_income"], 50)
            self.assertIsNone(second["fixed_income"])
            self.assertAlmostEqual(first["expected_income"], 70)       # 2% от 1000 + 50
            self.assertAlmostEqual(second["expected_income"], 20)
            self.assertAlmostEqual(saved["expected_income"], 90)
            self.assertEqual(saved["fixed_extra_total"], 50)
            self.assertAlmostEqual(first["daily_income"], 70 / projects.period_days("month"))
            # правка другого поля аккаунта не сбрасывает доплату, а явный 0/пусто её убирает
            edited = projects.account_change(self.db, "1", saved["id"], {"rate_percent": 3}, first["id"])
            self.assertEqual(edited["accounts"][0]["fixed_income"], 50)
            self.assertAlmostEqual(edited["accounts"][0]["expected_income"], 80)
            cleared = projects.account_change(self.db, "1", saved["id"], {"fixed_income": ""}, first["id"])
            self.assertIsNone(cleared["accounts"][0]["fixed_income"])
            added = projects.account_change(self.db, "1", saved["id"], {"name": "C", "amount": 500, "fixed_income": 12.5})
            self.assertEqual(added["accounts"][2]["fixed_income"], 12.5)

    async def test_account_fixed_income_validation(self):
        base = {"name": "Bad", "currency": "USD", "rate_percent": 1, "period": "month", "multi": False}
        for bad in (-1, 1.234, "5", True, float("inf"), 10 ** 13):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                projects.save(self.db, "1", {**base, "accounts": [{"amount": 100, "fixed_income": bad}]})
        for empty in (None, "", 0):
            with self.subTest(value=empty):
                saved = projects.save(self.db, "1", {**base, "accounts": [{"amount": 100, "fixed_income": empty}]})
                self.assertIsNone(saved["accounts"][0]["fixed_income"])
        response = await self.call("POST", "/api/projects", json={**base, "accounts": [{"amount": 100, "fixed_income": -5}]})
        self.assertEqual(response.status, 400)

    async def test_account_fixed_income_accrues_linearly_in_forecast_without_compounding(self):
        today = date(2026, 10, 2)
        with patch.object(projects, "today", return_value=today):
            project = projects.save(self.db, "1", {"name": "Plan", "currency": "USD", "rate_percent": 1,
                "period": "month", "multi": False, "capitalization": True, "capitalization_from": "2026-10-02",
                "accounts": [{"amount": 1000, "fixed_income": 30}]})
            one = projects.forecast(self.db, "1", project["id"], "2026-11-02", False)
            two = projects.forecast(self.db, "1", project["id"], "2026-12-02", False)
        self.assertAlmostEqual(one["checkpoints"]["selected"]["fixed"], 30)
        self.assertAlmostEqual(one["total"], 1000 * 1.01 + 30)             # процент капитализируется, доплата — нет
        self.assertAlmostEqual(one["income"], 1000 * 0.01 + 30)
        self.assertAlmostEqual(two["checkpoints"]["selected"]["fixed"], 60)
        self.assertAlmostEqual(two["total"], 1000 * 1.01 ** 2 + 60)
        self.assertEqual(one["checkpoints"]["now"]["fixed"], 0)

    async def test_account_fixed_income_adds_to_project_level_fixed_income(self):
        with patch.object(projects, "today", return_value=date(2026, 10, 2)):
            saved = projects.save(self.db, "1", {"name": "Both", "currency": "USD", "income_mode": "fixed",
                "fixed_income": 100, "period": "month", "multi": True,
                "accounts": [{"amount": 1000, "fixed_income": 20}, {"amount": 1000}]})
        self.assertAlmostEqual(saved["expected_income"], 120)
        self.assertEqual(saved["accounts"][0]["fixed_income"], 20)

    async def test_project_account_rate_override_and_inheritance(self):
        created = await (await self.call("POST", "/api/projects", json={"name":"Mixed rates", "currency":"USD", "rate_percent":2, "period":"month", "multi":True, "accounts":[{"amount":1000},{"amount":1000,"rate_percent":5}]})).json()
        pid = created["id"]
        aid = created["accounts"][1]["id"]
        self.assertEqual(created["expected_income"], 70)
        self.assertIsNone(created["accounts"][0]["rate_percent"])
        updated = await (await self.call("PATCH", f"/api/projects/{pid}", json={"rate_percent":3})).json()
        self.assertEqual(updated["expected_income"], 80)
        self.assertEqual(updated["accounts"][1]["id"], aid)
        updated = await (await self.call("PATCH", f"/api/projects/{pid}/accounts/{aid}", json={"rate_percent":0})).json()
        self.assertEqual(updated["expected_income"], 30)
        updated = await (await self.call("PATCH", f"/api/projects/{pid}/accounts/{aid}", json={"rate_percent":None})).json()
        self.assertEqual(updated["expected_income"], 60)
        for rate in (-1, True, "3", 1001, float("inf"), float("nan"), .00001):
            response = await self.call("PATCH", f"/api/projects/{pid}/accounts/{aid}", json={"rate_percent":rate})
            self.assertEqual(response.status, 400)
        # Old tables migrate in place and preserve the existing accounts.
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE project_accounts (id TEXT PRIMARY KEY,project_id TEXT,name TEXT,amount_cents INTEGER,position INTEGER)")
            db.execute("INSERT INTO project_accounts VALUES ('legacy','legacy-project','',100000,0)")
            projects.setup(db)
            self.assertEqual(db.execute("SELECT id,rate_percent FROM project_accounts").fetchone(), ('legacy', None))

    async def test_project_capitalization_compounds_only_complete_periods(self):
        self.assertEqual(projects.periods_since("2026-10-01", "week", date(2026, 10, 7)), 0)
        self.assertEqual(projects.periods_since("2026-10-01", "week", date(2026, 10, 8)), 1)
        self.assertEqual(projects.periods_since("2026-01-31", "month", date(2026, 2, 27)), 0)
        self.assertEqual(projects.periods_since("2026-01-31", "month", date(2026, 2, 28)), 1)
        fixed_today = date(2026, 10, 3)
        with patch.object(projects, "today", return_value=fixed_today):
            daily = projects.save(self.db, "1", {"name":"Daily", "currency":"USD", "rate_percent":2,
                "period":"day", "multi":False, "capitalization":True, "capitalization_from":"2026-10-01",
                "accounts":[{"amount":500}]})
        self.assertEqual(daily["total"], 500)
        self.assertEqual(daily["current_total"], 520.2)
        self.assertEqual(daily["accounts"][0]["current_amount"], 520.2)
        self.assertEqual(daily["expected_income"], 10.404)
        # Account override can turn compounding off even when enabled on project.
        with patch.object(projects, "today", return_value=fixed_today):
            changed = projects.account_change(self.db, "1", daily["id"],
                {"capitalization":False, "capitalization_from":None}, daily["accounts"][0]["id"])
        self.assertEqual(changed["current_total"], 520)     # без капитализации — простой процент каждый день
        with patch.object(projects, "today", return_value=fixed_today):
            changed = projects.account_change(self.db, "1", daily["id"],
                {"capitalization":None, "capitalization_from":None}, daily["accounts"][0]["id"])
        self.assertEqual(changed["current_total"], 520.2)

    async def test_project_income_can_start_on_a_future_date(self):
        start = date(2026, 10, 3)
        with patch.object(projects, "today", return_value=start):
            later = projects.save(self.db, "1", {"name":"Later", "currency":"USD", "rate_percent":1,
                "period":"day", "multi":False, "capitalization":True, "capitalization_from":"2026-10-01",
                "income_from":"2026-10-10", "accounts":[{"amount":1000}]})
            forecast = projects.forecast(self.db, "1", later["id"], "2026-10-12", False)
        self.assertEqual(later["income_from"], "2026-10-10")
        self.assertEqual(later["income_starts"], "2026-10-10")
        self.assertEqual(later["current_total"], 1000)       # капитализация ещё не началась
        self.assertEqual(later["expected_income"], 0)
        self.assertEqual(forecast["checkpoints"]["week"]["total"], 1000)
        self.assertAlmostEqual(forecast["total"], 1020.1)    # два дня с 10-го числа (проект создан до 12 ноября — прежнее правило)
        with patch.object(projects, "today", return_value=date(2026, 10, 12)):
            started = projects.get(self.db, "1", later["id"])
        self.assertAlmostEqual(started["current_total"], 1020.1)
        self.assertIsNone(started["income_starts"])
        # своя дата у аккаунта сильнее даты проекта; формат проверяется
        with patch.object(projects, "today", return_value=start):
            mixed = projects.account_change(self.db, "1", later["id"], {"amount":500, "income_from":"2026-10-01"})
            self.assertEqual(mixed["expected_income"], 5)  # первый ещё ждёт, второй уже работает
            for bad in ("10.10.2026", "2046-01-01", 5):
                with self.assertRaises(ValueError):
                    projects.save(self.db, "1", {"income_from": bad}, later["id"])

    async def test_backdated_income_start_counts_the_start_day_and_today(self):
        # вклад открыт 10 ноября, внесён в приложение 13-го с началом поступлений 11-го:
        # доход за 11, 12 и 13 число (три дня) ложится в баланс сразу
        with patch.object(projects, "today", return_value=date(2026, 11, 13)):
            saved = projects.save(self.db, "1", {"name": "Back", "currency": "USD", "rate_percent": 1, "period": "day",
                "multi": True, "capitalization": False, "income_from": "2026-11-11",
                "accounts": [{"name": "plain", "amount": 1000}, {"name": "cap", "amount": 1000, "capitalization": True,
                                                                 "capitalization_from": "2026-11-01"}]})
            plain, cap = saved["accounts"]
            self.assertAlmostEqual(plain["current_amount"], 1030)               # 3 × 1% простым
            self.assertAlmostEqual(cap["current_amount"], 1000 * 1.01 ** 3, places=3)
            self.assertAlmostEqual(plain["accrued_income"], 30)
            # завтра — четвёртый день; прогноз «на завтра» согласован с текущим балансом
            forecast = projects.forecast(self.db, "1", saved["id"], "2026-11-14", False)
            self.assertAlmostEqual(forecast["checkpoints"]["now"]["accounts"][0]["working"], 1030)
            self.assertAlmostEqual(forecast["checkpoints"]["day"]["accounts"][0]["working"], 1040)
        with patch.object(projects, "today", return_value=date(2026, 11, 14)):
            self.assertAlmostEqual(projects.get(self.db, "1", saved["id"])["accounts"][0]["current_amount"], 1040)
        with patch.object(projects, "today", return_value=date(2026, 11, 10)):   # день до начала — ещё ничего
            self.assertAlmostEqual(projects.get(self.db, "1", saved["id"])["accounts"][0]["current_amount"], 1000)
        with patch.object(projects, "today", return_value=date(2026, 11, 11)):   # день начала — первый день дохода
            self.assertAlmostEqual(projects.get(self.db, "1", saved["id"])["accounts"][0]["current_amount"], 1010)

    async def test_old_projects_keep_the_previous_accrual_rule(self):
        # проекты, созданные до 12 ноября, считаются по прежнему правилу: день начала и сегодня в счёт не идут
        def make(day):
            with patch.object(projects, "today", return_value=day):
                return projects.save(self.db, "1", {"name": "P", "currency": "USD", "rate_percent": 1, "period": "day",
                    "multi": False, "capitalization": False, "capitalization_from": "2026-11-01", "income_from": "2026-11-11",
                    "accounts": [{"amount": 1000}]})
        old, new = make(date(2026, 11, 11)), make(date(2026, 11, 13))
        self.assertEqual((old["created_on"], new["created_on"]), ("2026-11-11", "2026-11-13"))
        with patch.object(projects, "today", return_value=date(2026, 11, 13)):
            self.assertAlmostEqual(projects.get(self.db, "1", old["id"])["accounts"][0]["current_amount"], 1020)   # 11→13: два дня
            self.assertAlmostEqual(projects.get(self.db, "1", new["id"])["accounts"][0]["current_amount"], 1030)   # 11, 12 и 13: три дня

    async def test_projects_without_creation_date_are_migrated_by_capitalization_date(self):
        # при добавлении колонки: капитализация с 12 ноября — новый проект, раньше — прежнее правило
        self.db.execute("DROP TABLE IF EXISTS project_accounts")
        self.db.execute("DROP TABLE IF EXISTS projects")
        self.db.execute("""CREATE TABLE projects (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, name TEXT NOT NULL, currency TEXT NOT NULL,
            rate_percent REAL NOT NULL, period TEXT NOT NULL, multi INTEGER NOT NULL, capitalization_from TEXT)""")
        self.db.executemany("INSERT INTO projects VALUES (?,?,?,?,?,?,?,?)", [
            ("a", "1", "old", "USD", 1, "day", 0, "2026-10-01"), ("b", "1", "new", "USD", 1, "day", 0, "2026-11-12")])
        projects.setup(self.db)
        rows = dict(self.db.execute("SELECT id, created_on FROM projects").fetchall())
        self.assertEqual(rows, {"a": "2000-01-01", "b": "2026-11-12"})

    async def test_project_income_is_added_to_balance_every_day(self):
        # 3% в месяц, октябрь — 31 день: через 10 дней к балансу прибавилось 10/31 месячного дохода
        with patch.object(projects, "today", return_value=date(2026, 10, 1)):
            p = projects.save(self.db, "1", {"name":"Daily", "currency":"USD", "rate_percent":3,
                "period":"month", "multi":True, "accounts":[{"amount":1000}, {"amount":1000, "capitalization":True,
                "capitalization_from":"2026-10-01"}]})
        with patch.object(projects, "today", return_value=date(2026, 10, 11)):
            now = projects.get(self.db, "1", p["id"])
        simple, compound = now["accounts"]
        self.assertAlmostEqual(simple["current_amount"], 1000 + 30 * 10 / 31)
        self.assertAlmostEqual(compound["current_amount"], 1000 * 1.03 ** (10 / 31))
        self.assertAlmostEqual(now["accrued_income"], simple["accrued_income"] + compound["accrued_income"])
        self.assertAlmostEqual(simple["expected_income"], 30)      # простой процент — на вложенное

    async def test_paused_account_and_project_are_excluded_and_do_not_accrue(self):
        def at(day, fn, *args, **kwargs):
            with patch.object(projects, "today", return_value=day):
                return fn(*args, **kwargs)
        d = lambda n: date(2026, 10, n)  # noqa: E731
        p = at(d(1), projects.save, self.db, "1", {"name":"Pause", "currency":"USD", "rate_percent":1,
               "period":"day", "multi":True, "capitalization":True, "capitalization_from":"2026-10-01",
               "accounts":[{"amount":1000}, {"amount":1000}]})
        pid, first = p["id"], p["accounts"][0]["id"]
        paused = at(d(3), projects.set_paused, self.db, "1", pid, True, first)
        self.assertTrue(paused["accounts"][0]["paused"])
        self.assertEqual(paused["paused_accounts"], 1)
        self.assertAlmostEqual(paused["current_total"], 1020.1)   # только второй аккаунт
        self.assertAlmostEqual(paused["paused_total"], 1020.1)
        self.assertAlmostEqual(paused["expected_income"], 10.201)
        forecast = at(d(3), projects.forecast, self.db, "1", pid, "2026-10-04", False)
        self.assertEqual(len(forecast["accounts"]), 1)
        # пять дней паузы не начисляются: на 10-е у первого 7 − 5 = 2 периода
        later = at(d(8), projects.set_paused, self.db, "1", pid, False, first)
        self.assertFalse(later["accounts"][0]["paused"])
        self.assertEqual(later["accounts"][0]["paused_days"], 5)
        self.assertAlmostEqual(at(d(10), projects.get, self.db, "1", pid)["accounts"][0]["current_amount"], 1040.60401)
        # пауза проекта: доход 0, пересечение с паузой аккаунта не считается дважды
        at(d(10), projects.set_paused, self.db, "1", pid, True)
        at(d(11), projects.set_paused, self.db, "1", pid, True, first)
        whole = at(d(12), projects.get, self.db, "1", pid)
        self.assertTrue(whole["paused"])
        self.assertEqual(whole["expected_income"], 0)
        self.assertEqual(at(d(12), projects.forecast, self.db, "1", pid, "2026-10-20", False)["total"], 0)
        at(d(14), projects.set_paused, self.db, "1", pid, False)
        resumed = at(d(15), projects.set_paused, self.db, "1", pid, False, first)
        self.assertEqual(resumed["accounts"][0]["paused_days"], 5 + 5)   # 10 → 15 одной паузой
        self.assertEqual(resumed["accounts"][1]["paused_days"], 4)       # 10 → 14
        with self.assertRaises(ValueError):
            projects.set_paused(self.db, "1", pid, "yes")
        with self.assertRaises(LookupError):
            projects.set_paused(self.db, "2", pid, True)
        # через API: пауза аккаунта и проекта, чужой проект — 404
        api = await (await self.call("POST", f"/api/projects/{pid}/accounts/{first}/pause", json={"paused": True})).json()
        self.assertTrue(api["accounts"][0]["paused"])
        api = await (await self.call("POST", f"/api/projects/{pid}/pause", json={"paused": True})).json()
        self.assertTrue(api["paused"])
        self.assertEqual((await self.call("POST", f"/api/projects/{pid}/pause", json={"paused": "1"})).status, 400)

    async def test_hidden_account_keeps_accruing_but_leaves_totals(self):
        def at(day, fn, *args, **kwargs):
            with patch.object(projects, "today", return_value=day):
                return fn(*args, **kwargs)
        d = lambda n: date(2026, 10, n)  # noqa: E731
        p = at(d(1), projects.save, self.db, "1", {"name":"Hide", "currency":"USD", "rate_percent":1,
               "period":"day", "multi":True, "capitalization":True, "capitalization_from":"2026-10-01",
               "accounts":[{"amount":1000}, {"amount":1000}]})
        pid, first = p["id"], p["accounts"][0]["id"]
        hidden = at(d(3), projects.set_mode, self.db, "1", pid, "hidden", first)
        self.assertTrue(hidden["accounts"][0]["hidden"])
        self.assertFalse(hidden["accounts"][0]["paused"])
        self.assertEqual(hidden["hidden_accounts"], 1)
        self.assertAlmostEqual(hidden["current_total"], 1020.1)    # в итогах только второй аккаунт
        self.assertAlmostEqual(hidden["hidden_total"], 1020.1)
        self.assertAlmostEqual(hidden["total"], 1000)
        self.assertAlmostEqual(hidden["expected_income"], 10.201)
        self.assertEqual(len(at(d(3), projects.forecast, self.db, "1", pid, "2026-10-04", False)["accounts"]), 1)
        # доход идёт: на 10-е 9 периодов без вычета дней простоя, paused_days не копится
        later = at(d(10), projects.get, self.db, "1", pid)
        self.assertAlmostEqual(later["accounts"][0]["current_amount"], 1000 * 1.01 ** 9, places=2)
        self.assertGreater(later["accounts"][0]["expected_income"], 0)
        self.assertEqual(later["accounts"][0]["paused_days"], 0)
        # правка проекта не сбрасывает скрытие
        saved = at(d(10), projects.save, self.db, "1", {"name":"Hide 2"}, pid)
        self.assertTrue(saved["accounts"][0]["hidden"])
        # скрытый → заморожен: скрытие снимается, начисления встают
        frozen = at(d(11), projects.set_mode, self.db, "1", pid, "frozen", first)
        self.assertFalse(frozen["accounts"][0]["hidden"])
        self.assertTrue(frozen["accounts"][0]["paused"])
        # заморожен → скрыт: пауза снимается, её дни ложатся в paused_days
        back = at(d(13), projects.set_mode, self.db, "1", pid, "hidden", first)
        self.assertTrue(back["accounts"][0]["hidden"])
        self.assertFalse(back["accounts"][0]["paused"])
        self.assertEqual(back["accounts"][0]["paused_days"], 2)
        active = at(d(13), projects.set_mode, self.db, "1", pid, "active", first)
        self.assertFalse(active["accounts"][0]["hidden"])
        self.assertEqual(active["hidden_accounts"], 0)
        # проект целиком
        whole = at(d(13), projects.set_mode, self.db, "1", pid, "hidden")
        self.assertTrue(whole["hidden"])
        self.assertFalse(whole["paused"])
        self.assertGreater(whole["expected_income"], 0)      # доход проекта идёт
        with self.assertRaises(ValueError):
            projects.set_mode(self.db, "1", pid, "sleep")
        with self.assertRaises(LookupError):
            projects.set_mode(self.db, "2", pid, "hidden")
        with self.assertRaises(LookupError):
            projects.set_mode(self.db, "1", pid, "hidden", "nope")
        api = await (await self.call("POST", f"/api/projects/{pid}/accounts/{first}/pause", json={"mode": "hidden"})).json()
        self.assertTrue(api["accounts"][0]["hidden"])
        listed = await (await self.call("GET", "/api/projects")).json()
        self.assertTrue(listed["projects"][0]["accounts"][0]["hidden"])
        self.assertEqual((await self.call("POST", f"/api/projects/{pid}/pause", json={"mode": "sleep"})).status, 400)

    async def test_activity_daily_values_replace_and_workouts_add_up(self):
        day = activity.today().isoformat()
        first = await self.call("POST", "/api/activity", json={"kind": "steps", "value": 4000})
        self.assertEqual(first.status, 201, await first.text())
        await self.call("POST", "/api/activity", json={"kind": "steps", "value": 8200, "day": day})
        await self.call("POST", "/api/activity", json={"kind": "weight", "value": 72.46})
        for minutes in (30, 45):
            response = await self.call("POST", "/api/activity", json={"kind": "workout", "minutes": minutes, "title": "Бег"})
            self.assertEqual(response.status, 201, await response.text())
        data = await (await self.call("GET", "/api/activity?days=7")).json()
        steps = data["summary"]["steps"]
        self.assertEqual(steps["today"], 8200)          # второе значение за день заменило первое
        self.assertEqual(len([e for e in data["entries"] if e["kind"] == "steps"]), 1)
        self.assertEqual(data["summary"]["weight"]["last"], 72.5)
        self.assertEqual(data["summary"]["workout"]["today"], 75)
        self.assertEqual(data["summary"]["workout"]["week_count"], 2)
        self.assertEqual(data["goals"]["steps"], 10000)
        goals = await (await self.call("PUT", "/api/activity/goals", json={"steps": 12000, "weight": 70})).json()
        self.assertEqual(goals["goals"]["steps"], 12000)
        # чужие записи не видны и не удаляются; неверные данные — 400
        other = await (await self.call("GET", "/api/activity", uid=2)).json()
        self.assertEqual(other["entries"], [])
        entry = data["entries"][0]["id"]
        self.assertEqual((await self.call("DELETE", f"/api/activity/{entry}", uid=2)).status, 404)
        self.assertEqual((await self.call("DELETE", f"/api/activity/{entry}")).status, 200)
        for bad in ({"kind": "steps", "value": -1}, {"kind": "mood", "value": 1},
                    {"kind": "workout", "minutes": 0}, {"kind": "steps", "value": 1, "day": "2999-01-01"},
                    {"kind": "weight", "value": True}):
            self.assertEqual((await self.call("POST", "/api/activity", json=bad)).status, 400, bad)
        self.assertEqual((await self.call("GET", "/api/activity?days=0")).status, 400)

    async def test_activity_entries_can_be_corrected(self):
        workout = await (await self.call("POST", "/api/activity", json={"kind": "workout", "minutes": 30, "title": "Бег"})).json()
        fixed = await self.call("PATCH", f"/api/activity/{workout['id']}", json={"minutes": 45, "title": "Зал"})
        self.assertEqual(fixed.status, 200, await fixed.text())
        data = await (await self.call("GET", "/api/activity?days=7")).json()
        workouts = [e for e in data["entries"] if e["kind"] == "workout"]
        self.assertEqual([(e["minutes"], e["title"]) for e in workouts], [(45, "Зал")])
        steps = await (await self.call("POST", "/api/activity", json={"kind": "steps", "value": 1000})).json()
        yesterday = (activity.today() - timedelta(days=1)).isoformat()
        moved = await (await self.call("PATCH", f"/api/activity/{steps['id']}", json={"value": 7000, "day": yesterday})).json()
        self.assertEqual((moved["day"], moved["value"]), (yesterday, 7000))
        data = await (await self.call("GET", "/api/activity?days=7")).json()
        self.assertEqual([e["value"] for e in data["entries"] if e["kind"] == "steps"], [7000])
        # неверная правка ничего не теряет; чужую запись не исправить
        self.assertEqual((await self.call("PATCH", f"/api/activity/{moved['id']}", json={"value": -5})).status, 400)
        self.assertEqual((await self.call("PATCH", f"/api/activity/{moved['id']}", json={"kind": "weight"})).status, 400)
        self.assertEqual((await self.call("PATCH", f"/api/activity/{moved['id']}", json={"value": 9}, uid=2)).status, 404)
        data = await (await self.call("GET", "/api/activity?days=7")).json()
        self.assertEqual([e["value"] for e in data["entries"] if e["kind"] == "steps"], [7000])

    async def test_health_connect_webhook_steps_add_up_per_day(self):
        """HC Webhook шлёт не итог дня, а новые отрезки шагов с прошлой отправки: их надо
        хранить и складывать. Повтор отрезка (правка) заменяет его, удалённый — вычитается,
        два источника за один день не задваивают шаги."""
        created = await (await self.call("POST", "/api/activity/sync/key")).json()
        url = f"/api/activity/sync?key={created['key']}"
        today = activity.today()
        at = lambda h, m=0, d=today: f"{d.isoformat()}T{h:02d}:{m:02d}:00+03:00"

        def payload(*steps, deleted=None):
            body = {"timestamp": at(12), "app_version": "2.4.0", "timezone": "Europe/Minsk"}
            if steps:
                body["steps"] = list(steps)
            if deleted:
                body["deleted"] = deleted
            return body

        def rec(rid, start, end, count, origin="com.google.android.apps.healthdata"):
            return {"count": count, "start_time": start, "end_time": end,
                    "metadata": {"id": rid, "data_origin": origin, "recording_method": "automatically_recorded"}}

        async def steps_today():
            data = await (await self.call("GET", "/api/activity?days=7")).json()
            return data["summary"]["steps"]["today"]

        first = await self.client.post(url, json=payload(rec("a", at(8), at(9), 1200), rec("b", at(9), at(10), 800)))
        self.assertEqual(first.status, 200, await first.text())
        self.assertEqual((await first.json())["saved"][today.isoformat()]["steps"], 2000)
        self.assertEqual(await steps_today(), 2000)
        # следующая отправка — только новые отрезки: итог дня растёт, а не заменяется ими
        await self.client.post(url, json=payload(rec("c", at(10), at(11), 500)))
        self.assertEqual(await steps_today(), 2500)
        # тот же отрезок пришёл повторно с правкой — заменяет, а не прибавляется
        await self.client.post(url, json=payload(rec("b", at(9), at(10), 900)))
        self.assertEqual(await steps_today(), 2600)
        # удалённая в Health Connect запись вычитается
        await self.client.post(url, json=payload(deleted=[{"type": "steps", "id": "a"}]))
        self.assertEqual(await steps_today(), 1400)
        # второй источник (например, Google Fit) пишет те же шаги — берём больший итог, не сумму
        await self.client.post(url, json=payload(rec("g1", at(8), at(11), 1500, origin="com.google.android.apps.fitness")))
        self.assertEqual(await steps_today(), 1500)
        # время в UTC («Z») раскладывается по дню пользователя, вчерашние шаги — во вчера
        yesterday = today - timedelta(days=1)
        await self.client.post(url, json=payload(rec("y", f"{yesterday.isoformat()}T10:00:00Z", f"{yesterday.isoformat()}T11:00:00Z", 4321)))
        data = await (await self.call("GET", "/api/activity?days=7")).json()
        self.assertIn({"day": yesterday.isoformat(), "value": 4321}, data["summary"]["steps"]["series"])
        self.assertEqual([e["source"] for e in data["entries"] if e["kind"] == "steps"], ["auto", "auto"])
        # чужой ключ не пишет в мои шаги, мусор не роняет приём
        self.assertEqual((await self.client.post("/api/activity/sync?key=" + "x" * 32, json=payload(rec("z", at(8), at(9), 1)))).status, 401)
        bad = await self.client.post(url, json=payload({"count": "много", "start_time": "вчера"}, rec("ok", at(11), at(12), 100)))
        self.assertEqual(bad.status, 200, await bad.text())
        self.assertEqual(await steps_today(), 1500)       # «ok» — от первого источника, его итог 1500 → max не меняется
        status = await (await self.call("GET", "/api/activity/sync/key")).json()
        self.assertIsNotNone(status["last_sync"])

    async def test_phone_sync_saves_health_data_without_telegram(self):
        # без ключа — отказ; ключ выдаётся только своему владельцу через Mini App
        self.assertEqual((await self.client.post("/api/activity/sync", json={"steps": 1})).status, 401)
        status = await (await self.call("GET", "/api/activity/sync/key")).json()
        self.assertFalse(status["connected"])
        with patch.dict(os.environ, {"MINI_APP_URL": "https://crownfail.shop/tagmarkets/app/"}):
            created = await (await self.call("POST", "/api/activity/sync/key")).json()
        self.assertEqual(created["url"], "https://crownfail.shop/tagmarkets/api/activity/sync")
        key = created["key"]
        self.assertNotIn(key, json.dumps(await (await self.call("GET", "/api/activity/sync/key")).json()))
        # «Команды» присылают числа как придётся: строкой с пробелами, с запятой, с единицами
        today = activity.today().isoformat()
        sent = await self.client.post("/api/activity/sync", headers={"Authorization": f"Bearer {key}"},
                                      json={"steps": "8 123", "weight": "72,4 кг", "sleep": 450, "pulse": "",
                                            "workouts": [{"type": "Бег", "duration": "31.5", "calories": "280"}]})
        self.assertEqual(sent.status, 200, await sent.text())
        result = await sent.json()
        self.assertEqual(result["saved"][today]["steps"], 8123)
        # та же отправка ещё раз (автоматизация срабатывает несколько раз в день) — без дублей
        again = await self.client.post(f"/api/activity/sync?key={key}", data={"steps": "9001"})
        self.assertEqual(again.status, 200, await again.text())
        await self.client.post("/api/activity/sync", headers={"X-Sync-Key": key},
                               json={"workouts": [{"type": "Бег", "duration": 31.5}]})
        data = await (await self.call("GET", "/api/activity?days=7")).json()
        mine = {e["kind"]: e for e in data["entries"]}
        self.assertEqual((mine["steps"]["value"], mine["steps"]["source"]), (9001, "auto"))
        self.assertEqual(mine["weight"]["value"], 72.4)
        self.assertEqual(mine["sleep"]["value"], 7.5)       # 450 минут
        self.assertNotIn("pulse", mine)
        self.assertEqual(len([e for e in data["entries"] if e["kind"] == "workout"]), 1)
        self.assertTrue(data["sync"]["connected"] and data["sync"]["last_sync"])
        # история за несколько дней разом; чужие данные не задеты
        yesterday = (activity.today() - timedelta(days=1)).isoformat()
        backfill = await self.client.post("/api/activity/sync", headers={"Authorization": f"Bearer {key}"},
                                          json={"days": [{"date": yesterday + "T23:00:00+03:00", "steps": 5000}]})
        self.assertEqual((await backfill.json())["saved"][yesterday]["steps"], 5000)
        self.assertEqual((await (await self.call("GET", "/api/activity", uid=2)).json())["entries"], [])
        # новый ключ отменяет старый, отключение — тоже
        await self.call("POST", "/api/activity/sync/key")
        self.assertEqual((await self.client.post("/api/activity/sync", headers={"Authorization": f"Bearer {key}"}, json={"steps": 1})).status, 401)
        await self.call("DELETE", "/api/activity/sync/key")
        self.assertFalse((await (await self.call("GET", "/api/activity/sync/key")).json())["connected"])
        self.assertEqual((await self.client.post("/api/activity/sync?key=" + "x" * 32, json={"steps": 1})).status, 401)

    async def test_tasks_with_due_dates_areas_and_done(self):
        today = lists.today().isoformat()
        made = await self.call("POST", "/api/tasks", json={"title": "Отчёт", "due": today, "area": "work"})
        self.assertEqual(made.status, 201, await made.text())
        task = await made.json()
        self.assertEqual((task["area"], task["done"]), ("work", False))
        await self.call("POST", "/api/tasks", json={"title": "Купить лампу"})
        done = await (await self.call("PATCH", f"/api/tasks/{task['id']}", json={"done": True})).json()
        self.assertTrue(done["done"] and done["done_at"])
        listed = (await (await self.call("GET", "/api/lists")).json())["tasks"]
        self.assertEqual([t["title"] for t in listed], ["Купить лампу", "Отчёт"])   # открытые раньше выполненных
        for bad in ({"title": ""}, {"title": "x", "area": "casino"}, {"title": "x", "due": "31.12.2026"}, {"title": "x", "done": "yes"}):
            self.assertEqual((await self.call("POST", "/api/tasks", json=bad)).status, 400, bad)
        self.assertEqual((await self.call("PATCH", f"/api/tasks/{task['id']}", json={"done": False}, uid=2)).status, 404)
        self.assertEqual((await self.call("DELETE", f"/api/tasks/{task['id']}")).status, 200)

    async def test_life_circle_follows_the_users_data(self):
        empty = (await (await self.call("GET", "/api/insights", uid=3)).json())
        self.assertEqual({s["id"]: s["score"] for s in empty["spheres"]}["tasks"], None)
        yesterday = (lists.today() - timedelta(days=1)).isoformat()
        await self.call("POST", "/api/tasks", json={"title": "Сдать отчёт", "due": yesterday, "area": "work"})
        await self.call("POST", "/api/projects", json={"name": "Вклад", "currency": "USD", "rate_percent": 3,
                                                       "period": "month", "multi": False, "accounts": [{"amount": 3000}]})
        await self.call("POST", "/api/events", json={"day": lists.today().isoformat(), "title": "Встреча", "time": "18:00"})
        home = await (await self.call("GET", "/api/bootstrap")).json()
        circle = home["insights"]
        texts = [i["text"] for i in circle["insights"]]
        self.assertTrue(any("Просрочено: 1 задача" in t and "Сдать отчёт" in t for t in texts), texts)
        self.assertTrue(any("Проекты приносят" in t for t in texts), texts)
        self.assertTrue(any(t.startswith("Сегодня в 18:00: Встреча") for t in texts), texts)
        scores = {s["id"]: s for s in circle["spheres"]}
        self.assertEqual(list(scores), ["finance", "tasks", "plans", "dreams"])   # здоровье и люди убраны
        self.assertIsNotNone(scores["finance"]["score"])
        self.assertLess(scores["tasks"]["score"], 100)
        self.assertEqual(scores["tasks"]["status"], "просрочено 1")
        # банки и счета — главное в финансах: в статусе сферы и в выводах они идут раньше проектов
        await self.call("POST", "/api/banks", json={"bank": "Альфа-Банк", "kind": "card", "currency": "USD", "balance": 1200})
        circle = (await (await self.call("GET", "/api/bootstrap")).json())["insights"]
        finance = next(s for s in circle["spheres"] if s["id"] == "finance")
        self.assertTrue(finance["status"].startswith("на счетах " + insights.money(1200, "USD")), finance["status"])
        order = [i["text"] for i in circle["insights"] if i["sphere"] == "finance"]
        self.assertTrue(order[0].startswith("На банковских счетах"), order)
        # после правки круг обновляется без полной перезагрузки; чужие данные не видны
        tasks = (await (await self.call("GET", "/api/lists")).json())["tasks"]
        await self.call("PATCH", f"/api/tasks/{tasks[0]['id']}", json={"done": True})
        fresh = await (await self.call("GET", "/api/insights")).json()
        self.assertFalse(any("Просрочено" in i["text"] for i in fresh["insights"]))
        other = await (await self.call("GET", "/api/insights", uid=2)).json()
        self.assertFalse(any("Сдать отчёт" in i["text"] for i in other["insights"]))

    async def test_alfa_bank_sms_updates_card_and_codes_are_dropped(self):
        key = (await (await self.call("POST", "/api/activity/sync/key")).json())["key"]
        card = await (await self.call("POST", "/api/banks", json={"bank": "Альфа-Банк", "kind": "card", "currency": "BYN",
                                                                  "balance": 0, "last4": "2774"})).json()
        send = lambda text: self.client.post(f"/api/banks/sync?key={key}", json={"text": text})
        minsk = datetime.now(timezone(timedelta(hours=3)))
        stamp = lambda t: t.strftime("%d.%m.%Y %H:%M:%S")
        later = await (await send(f"Karta 5.2774\nPostuplenie\nUspeshno\nSumma:171.27 BYN\nOstatok:291.27 BYN\n{stamp(minsk + timedelta(minutes=1))}")).json()
        self.assertEqual((later["status"], later["balance"]), ("applied", 291.27))
        # более раннее SMS пришло позже (телефон переслал историю) — в истории есть, баланс не откатывает
        earlier = await (await send(f"Karta 5.2774\nPostuplenie\nUspeshno\nSumma:350.00 BYN\nOstatok:389.82 BYN\n{stamp(minsk - timedelta(minutes=27))}")).json()
        self.assertEqual(earlier["status"], "applied")
        acc = await (await self.call("GET", f"/api/banks/{card['id']}")).json()
        self.assertEqual(acc["balance"], 291.27)
        ops = (await (await self.call("GET", f"/api/banks/{card['id']}/ops")).json())["operations"]
        self.assertEqual(len([o for o in ops if o["source"] == "sms"]), 2)     # плюс запись о создании карты
        # коды подтверждения и пароли: не разбираются, не хранятся, во «входящие» не попадают
        for text in ("Код: 0537. Подтвердите перевод на сумму 16.19 RUR получатель 792*2877",
                     "Никому не сообщайте временный пароль: 492253. Вход в Мобильный банк"):
            result = await (await send(text)).json()
            self.assertEqual(result["status"], "ignored", text)
        data = await (await self.call("GET", "/api/banks")).json()
        self.assertEqual(data["inbox"], [])
        self.assertNotIn("0537", json.dumps(data))
        self.assertNotIn("492253", json.dumps(await (await self.call("GET", f"/api/banks/{card['id']}/ops")).json()))

    async def test_bank_accounts_manual_and_updated_from_sms(self):
        card = await self.call("POST", "/api/banks", json={"bank": "Альфа-Банк", "title": "Зарплатная", "kind": "card",
                                                           "currency": "BYN", "balance": 1500.5, "last4": "1234"})
        self.assertEqual(card.status, 201, await card.text())
        card = await card.json()
        self.assertEqual((card["balance"], card["last4"], card["counted"]), (1500.5, "1234", True))
        deposit = await (await self.call("POST", "/api/banks", json={"bank": "БНБ-Банк", "kind": "deposit", "currency": "USD", "balance": 2000})).json()
        listed = await (await self.call("GET", "/api/banks")).json()
        self.assertEqual(listed["totals"], {"BYN": 1500.5, "USD": 2000})
        # валюту менять нельзя, лишние поля и странные суммы — отказ; чужой счёт — 404
        self.assertEqual((await self.call("PATCH", f"/api/banks/{card['id']}", json={"currency": "USD"})).status, 400)
        self.assertEqual((await self.call("PATCH", f"/api/banks/{card['id']}", json={"owner_id": "2"})).status, 400)
        self.assertEqual((await self.call("POST", "/api/banks", json={"bank": "X", "currency": "USD", "balance": 1.234, "kind": "card"})).status, 400)
        self.assertEqual((await self.call("POST", "/api/banks", json={"bank": "X", "currency": "EUR", "balance": 1, "kind": "card"})).status, 400)
        self.assertEqual((await self.call("GET", f"/api/banks/{card['id']}", uid=2)).status, 404)
        # ключ синхронизации — тот же, что у шагов; SMS обновляет баланс сам, без дублей по тексту
        self.assertEqual((await self.client.post("/api/banks/sync", json={"text": "x"})).status, 401)
        key = (await (await self.call("POST", "/api/activity/sync/key")).json())["key"]
        sms = await self.client.post("/api/banks/sync", headers={"Authorization": f"Bearer {key}"},
                                     json={"text": "Карта *1234: Покупка 25,40 BYN, остаток 1 340,10 BYN. MAGAZIN"})
        result = await sms.json()
        self.assertEqual((sms.status, result["status"], result["balance"], result["amount"]), (200, "applied", 1340.1, -25.4))
        self.assertEqual((await (await self.call("GET", f"/api/banks/{card['id']}")).json())["source"], "sms")
        # без остатка — по сумме и знаку операции
        topup = await (await self.client.post(f"/api/banks/sync?key={key}", data={"text": "Зачисление 100,00 BYN на карту *1234"})).json()
        self.assertEqual(topup["balance"], 1440.1)
        ops = (await (await self.call("GET", f"/api/banks/{card['id']}/ops")).json())["operations"]
        self.assertEqual([o["amount"] for o in ops][:2], [100, -25.4])
        # незнакомая карта и сообщения без денег: во входящие / игнор; код из SMS баланс не трогает
        unknown = await (await self.client.post("/api/banks/sync", headers={"X-Sync-Key": key},
                                                json={"text": "Покупка 12,00 USD *7777, остаток 88,00 USD"})).json()
        self.assertEqual(unknown["status"], "inbox")
        ignored = await (await self.client.post("/api/banks/sync", headers={"X-Sync-Key": key}, json={"text": "Ваш код 123456"})).json()
        self.assertEqual(ignored["status"], "ignored")
        wrong_currency = await self.client.post("/api/banks/sync", headers={"X-Sync-Key": key}, json={"text": "Покупка 5 USD *1234, остаток 10 USD"})
        self.assertEqual(wrong_currency.status, 400)
        inbox = (await (await self.call("GET", "/api/banks")).json())["inbox"]
        self.assertEqual(len(inbox), 1)
        # подтверждение одним тапом: создать счёт под сообщение — следующие SMS привяжутся сами
        made = await (await self.call("POST", f"/api/banks/inbox/{inbox[0]['id']}", json={"create": {"bank": "Приор", "kind": "card"}})).json()
        self.assertEqual((made["currency"], made["last4"], made["balance"]), ("USD", "7777", 88))
        again = await (await self.client.post("/api/banks/sync", headers={"X-Sync-Key": key}, json={"text": "Покупка 8,00 USD *7777, остаток 80,00 USD"})).json()
        self.assertEqual((again["status"], again["balance"]), ("applied", 80))
        self.assertEqual((await (await self.call("GET", "/api/banks")).json())["inbox"], [])
        # «не считать в общем балансе», чужие данные не видны, удаление
        await self.call("PATCH", f"/api/banks/{deposit['id']}", json={"counted": False})
        self.assertEqual((await (await self.call("GET", "/api/banks")).json())["totals"], {"BYN": 1440.1, "USD": 80})
        self.assertEqual((await (await self.call("GET", "/api/banks", uid=2)).json())["accounts"], [])
        # валюта банковского счёта нужна курсу, даже если остальное — в долларах
        await self.call("POST", "/api/banks", json={"bank": "Беларусбанк", "kind": "current", "currency": "RUB", "balance": 100})
        with patch.object(miniapp, "fx_snapshot", return_value={"rates": {"BYN": 1.0, "USD": 3.0, "RUB": 0.036}, "provider": "myfin",
                                                                 "stale": False, "updated_at": "2026-10-21T10:00:00Z"}):
            home = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertIsNotNone(home["fx"])
        self.assertEqual((await self.call("DELETE", f"/api/banks/{deposit['id']}")).status, 200)
        self.assertEqual((await self.call("GET", f"/api/banks/{deposit['id']}/ops")).status, 404)

    async def test_station_preferences_are_per_user_and_validated(self):
        home = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual(home["station"]["home"], ["circle", "finance", "activity", "tasks", "events", "notes"])
        saved = await (await self.call("PUT", "/api/preferences/station",
                                       json={"home": ["events", "finance"], "metrics": ["steps"]})).json()
        self.assertEqual(saved["home"], ["events", "finance"])
        self.assertIn("note", saved["quick"])          # неизменённое остаётся как было
        self.assertEqual((await (await self.call("GET", "/api/bootstrap")).json())["station"]["metrics"], ["steps"])
        self.assertEqual((await (await self.call("GET", "/api/preferences/station", uid=2)).json())["home"],
                         ["circle", "finance", "activity", "tasks", "events", "notes"])
        # сохранённая раньше карточка «вишлисты» (wish) теперь — «заметки»
        partner.kv_set(self.db, "station_prefs:3", json.dumps({"home": ["finance", "wish"]}))
        self.assertEqual((await (await self.call("GET", "/api/preferences/station", uid=3)).json())["home"], ["finance", "notes"])
        for bad in ({"home": ["casino"]}, {"home": ["finance", "finance"]}, {"theme": []}, {"quick": "steps"},
                    {"metrics": ["sleep"]}, {"metrics": ["weight"]}, {"quick": ["sleep"]}):    # сон и пульс убраны; шаги — только с телефона
            self.assertEqual((await self.call("PUT", "/api/preferences/station", json=bad)).status, 400, bad)

    async def test_notes_import_from_phone_skips_duplicates(self):
        await self.call("POST", "/api/notes", json={"title": "Идеи", "body": "Поход в горы"})
        batch = [{"title": "Идеи", "body": "Поход в горы"}, {"title": "  Покупки  ", "body": "молоко\nхлеб"},
                 {"title": "", "body": "без заголовка"}, {"title": "", "body": "   "}, {"title": "x" * 300, "body": ""}]
        result = await (await self.call("POST", "/api/notes/import", json={"notes": batch})).json()
        self.assertEqual((result["imported"], result["skipped"]), (3, 2))
        titles = sorted(n["title"] for n in result["notes"])
        self.assertIn("Покупки", titles)
        self.assertIn("x" * 120, titles)                # длинный заголовок обрезан
        again = await (await self.call("POST", "/api/notes/import", json={"notes": batch})).json()
        self.assertEqual(again["imported"], 0)          # повторный импорт ничего не дублирует
        self.assertEqual(len((await (await self.call("GET", "/api/lists", uid=2)).json())["notes"]), 0)
        for bad in ({"notes": []}, {"notes": "текст"}, {"notes": ["строка"]}, {"notes": [{"title": "a"}] * 501}):
            self.assertEqual((await self.call("POST", "/api/notes/import", json=bad)).status, 400, str(bad)[:40])

    async def test_spend_subscriptions_and_purchases(self):
        """Траты: регулярные (подписки) сами считают следующее списание и сумму в месяц,
        разовые покупки идут в «этот месяц»; ближайшие списания попадают в баланс жизни."""
        today = spend.today()
        tomorrow = today + timedelta(days=1)
        netflix = await (await self.call("POST", "/api/spend", json={
            "title": "Netflix", "amount": "12,99", "currency": "EUR", "category": "subs",
            "kind": "recurring", "period": "month", "day": (tomorrow - timedelta(days=62)).isoformat()})).json()
        self.assertEqual(netflix["amount"], 12.99)
        self.assertGreaterEqual(netflix["next"], today.isoformat())       # якорь в прошлом — дата сдвинулась вперёд
        await self.call("POST", "/api/spend", json={"title": "Спортзал", "amount": 30, "currency": "USD",
                                                    "category": "health", "kind": "recurring", "period": "week",
                                                    "day": today.isoformat()})
        await self.call("POST", "/api/spend", json={"title": "Год облака", "amount": 120, "currency": "USD",
                                                    "category": "subs", "kind": "recurring", "period": "year",
                                                    "day": (today + timedelta(days=200)).isoformat()})
        await self.call("POST", "/api/spend", json={"title": "Кроссовки", "amount": 89.5, "currency": "USD",
                                                    "category": "shopping", "kind": "once", "day": today.isoformat()})
        data = await (await self.call("GET", "/api/spend")).json()
        self.assertEqual(len(data["items"]), 4)
        self.assertAlmostEqual(data["monthly"]["USD"], round(30 * 52 / 12 + 120 / 12, 2), places=2)
        self.assertAlmostEqual(data["monthly"]["EUR"], 12.99, places=2)
        self.assertIn("USD", data["this_month"])
        self.assertTrue(any(c["category"] == "shopping" for c in data["by_category"]))
        titles = [u["title"] for u in data["upcoming"]]
        self.assertIn("Спортзал", titles)                                  # сегодня — в ближайших
        self.assertNotIn("Кроссовки", titles)                              # разовая покупка не «спишется»
        # пауза подписки убирает её из «в месяц» и из ближайших, правка — частичная
        gym = next(i for i in data["items"] if i["title"] == "Спортзал")
        paused = await (await self.call("PATCH", f"/api/spend/{gym['id']}", json={"active": False})).json()
        self.assertFalse(paused["active"])
        self.assertIsNone(paused["next"])
        data = await (await self.call("GET", "/api/spend")).json()
        self.assertNotIn("Спортзал", [u["title"] for u in data["upcoming"]])
        self.assertAlmostEqual(data["monthly"]["USD"], 10.0, places=2)
        # ближайшее списание — в балансе жизни, со ссылкой на траты
        circle = (await (await self.call("GET", "/api/bootstrap")).json())["insights"]
        self.assertTrue(any("спишется «Netflix»" in i["text"] and i["href"] == "#spend" for i in circle["insights"]), circle["insights"])
        # проверка ввода и чужие траты
        for bad in ({"title": "", "amount": 1, "currency": "USD", "kind": "once"},
                    {"title": "x", "amount": 0, "currency": "USD", "kind": "once"},
                    {"title": "x", "amount": "nan", "currency": "USD", "kind": "once"},
                    {"title": "x", "amount": 1, "currency": "JPY", "kind": "once"},
                    {"title": "x", "amount": 1, "currency": "USD", "kind": "recurring", "period": "day"},
                    {"title": "x", "amount": 1, "currency": "USD", "kind": "once", "category": "casino"},
                    {"title": "x", "amount": 1, "currency": "USD", "kind": "once", "day": "22.10.2026"}):
            self.assertEqual((await self.call("POST", "/api/spend", json=bad)).status, 400, bad)
        self.assertEqual((await self.call("PATCH", f"/api/spend/{netflix['id']}", json={"title": "Чужое"}, uid=2)).status, 404)
        self.assertEqual(len((await (await self.call("GET", "/api/spend", uid=2)).json())["items"]), 0)
        self.assertEqual((await self.call("DELETE", f"/api/spend/{netflix['id']}")).status, 200)
        self.assertEqual(len((await (await self.call("GET", "/api/spend")).json())["items"]), 3)

    async def test_salary_credits_the_card_once_per_pay_day(self):
        """Зарплата: до трёх зачислений (аванс, зарплата, премия) на любое число; в день выплаты
        сумма сама приходит на выбранную карту — один раз — и считается в доходе."""
        today = income.today()
        card = await (await self.call("POST", "/api/banks", json={"bank": "Альфа-Банк", "kind": "card", "currency": "BYN",
                                                                  "balance": 100, "last4": "9490"})).json()
        salary = await (await self.call("POST", "/api/income", json={"kind": "salary", "amount": "1 400,50", "day": today.day,
                                                                     "account_id": card["id"]})).json()
        self.assertEqual(salary["currency"], "BYN")                     # валюта — карты
        self.assertEqual(salary["next"], today.isoformat())
        self.assertEqual(salary["credited"], today.isoformat())         # сегодня день выплаты — уже на карте
        banks_now = await (await self.call("GET", "/api/banks")).json()  # повторный запрос не зачисляет второй раз
        self.assertAlmostEqual(banks_now["accounts"][0]["balance"], 1500.5, places=2)
        ops = await (await self.call("GET", f"/api/banks/{card['id']}/ops")).json()
        self.assertEqual([(o["amount"], o["source"]) for o in ops["operations"] if o["source"] == "salary"], [(1400.5, "salary")])
        # аванс в другое число, без карты — только учёт дохода; вторую «зарплату» добавить нельзя
        other = today.day % 28 + 1
        advance = await (await self.call("POST", "/api/income", json={"kind": "advance", "amount": 600, "day": other,
                                                                      "currency": "USD"})).json()
        self.assertIsNone(advance["account_id"])
        self.assertIsNone(advance["credited"])
        self.assertEqual((await self.call("POST", "/api/income", json={"kind": "salary", "amount": 1, "day": 3,
                                                                       "currency": "USD"})).status, 400)
        data = await (await self.call("GET", "/api/income")).json()
        self.assertEqual(data["monthly"], {"BYN": 1400.5, "USD": 600.0})
        self.assertEqual(data["received"]["BYN"], 1400.5)
        self.assertEqual(data["limit"], 3)
        # доход — в балансе жизни
        circle = (await (await self.call("GET", "/api/bootstrap")).json())["insights"]
        self.assertTrue(any(i["text"].startswith("Зарплата:") and i["href"] == "#income" for i in circle["insights"]),
                        circle["insights"])
        # проверка ввода, чужая карта и чужие зачисления
        for bad in ({"kind": "bonus", "amount": 1, "day": 0, "currency": "USD"},
                    {"kind": "bonus", "amount": 1, "day": 32, "currency": "USD"},
                    {"kind": "bonus", "amount": 0, "day": 5, "currency": "USD"},
                    {"kind": "tips", "amount": 1, "day": 5, "currency": "USD"},
                    {"kind": "bonus", "amount": 1, "day": 5, "currency": "JPY"},
                    {"kind": "bonus", "amount": 1, "day": 5, "currency": "USD", "owner_id": "2"}):
            self.assertEqual((await self.call("POST", "/api/income", json=bad)).status, 400, bad)
        self.assertEqual((await self.call("POST", "/api/income", uid=2, json={"kind": "bonus", "amount": 1, "day": 5,
                                                                              "account_id": card["id"]})).status, 404)
        self.assertEqual((await self.call("PATCH", f"/api/income/{salary['id']}", uid=2, json={"amount": 1})).status, 404)
        # пауза убирает из дохода; удаление не трогает уже зачисленное
        paused = await (await self.call("PATCH", f"/api/income/{advance['id']}", json={"active": False})).json()
        self.assertFalse(paused["active"])
        self.assertEqual((await (await self.call("GET", "/api/income")).json())["monthly"], {"BYN": 1400.5})
        self.assertEqual((await self.call("DELETE", f"/api/income/{salary['id']}")).status, 200)
        self.assertAlmostEqual((await (await self.call("GET", "/api/banks")).json())["accounts"][0]["balance"], 1500.5, places=2)

    async def test_savings_goals_plan_per_month_and_contributions(self):
        on = goals.today()
        deadline = date(on.year + 1, on.month, min(on.day, 28)).isoformat()
        car = await (await self.call("POST", "/api/goals", json={"title": "Машина", "emoji": "🚗", "target": "6000",
                                                                 "saved": 600, "currency": "USD", "deadline": deadline})).json()
        self.assertEqual((car["left"], car["months_left"]), (5400, 13 if on.day <= 28 else 12))
        self.assertAlmostEqual(car["per_month"], round(5400 / car["months_left"], 2))
        added = await (await self.call("POST", f"/api/goals/{car['id']}/add", json={"amount": "400,50"})).json()
        self.assertEqual(added["saved"], 1000.5)
        taken = await (await self.call("POST", f"/api/goals/{car['id']}/add", json={"amount": "-0.5"})).json()
        self.assertEqual(taken["saved"], 1000)
        self.assertEqual((await self.call("POST", f"/api/goals/{car['id']}/add", json={"amount": -5000})).status, 400)
        await self.call("POST", "/api/goals", json={"title": "Наушники", "target": 100, "saved": 100, "currency": "USD"})
        data = await (await self.call("GET", "/api/goals")).json()
        self.assertEqual([g["title"] for g in data["items"]], ["Машина", "Наушники"])     # выполненные — в конце
        self.assertTrue(data["items"][1]["done"])
        self.assertEqual(data["per_month"], {"USD": data["items"][0]["per_month"]})
        for bad in ({"title": "", "target": 1, "currency": "USD"}, {"title": "x", "target": 0, "currency": "USD"},
                    {"title": "x", "target": 1, "currency": "XYZ"}, {"title": "x", "target": 1, "currency": "USD", "deadline": "завтра"}):
            self.assertEqual((await self.call("POST", "/api/goals", json=bad)).status, 400, bad)
        self.assertEqual((await self.call("POST", f"/api/goals/{car['id']}/add", uid=2, json={"amount": 1})).status, 404)
        self.assertEqual((await self.call("DELETE", f"/api/goals/{car['id']}")).status, 200)
        self.assertEqual(goals.months_left(date(2026, 12, 25), date(2026, 10, 22)), 3)
        self.assertEqual(goals.months_left(date(2026, 10, 10), date(2026, 10, 22)), 1)

    async def test_spend_overview_for_a_year(self):
        db = self.app[push.DB_KEY]
        on = date(2026, 10, 22)
        spend.save(db, 1, {"title": "Netflix", "amount": 10, "currency": "EUR", "kind": "recurring", "period": "month",
                           "category": "subs", "day": "2026-01-05"})
        spend.save(db, 1, {"title": "Кроссовки", "amount": 90, "currency": "USD", "kind": "once", "category": "shopping",
                           "day": "2026-10-03"})
        year = spend.overview(db, 1, on, span="year")
        self.assertEqual(year["this_month"], {"EUR": 120.0, "USD": 90.0})       # весь год: 12 списаний Netflix
        self.assertEqual((await self.call("GET", "/api/spend?span=week")).status, 400)

    async def test_public_profile_shows_only_what_the_friend_opened(self):
        for g in ("2", "3"):
            partner.kv_set(self.db, f"guest:{g}", "1")
            partner.kv_set(self.db, f"guest_by:{g}", "1")
        partner.kv_set(self.db, "guest:4", "1")
        partner.kv_set(self.db, "guest_by:4", "99")
        partner.kv_set(self.db, "user_name:2", "Лена")
        goals.save(self.db, 2, {"title": "Отпуск", "target": 1000, "saved": 250, "currency": "USD"})
        spend.save(self.db, 2, {"title": "Netflix", "amount": 10, "currency": "USD", "kind": "recurring",
                                "period": "month", "category": "subs", "day": "2026-01-05"})
        # по умолчанию профиль закрыт: друг его не видит и в списке отмечен закрытым
        self.assertEqual((await self.call("GET", "/api/friends/2/profile")).status, 403)
        lena = lambda d: next(f for f in d["friends"] if f["id"] == "2")
        self.assertFalse(lena(await (await self.call("GET", "/api/friends")).json())["public"])
        own = await (await self.call("GET", "/api/profile", uid=2)).json()
        self.assertEqual((own["public"], own["sections"]), (False, {"projects": False, "goals": False, "spend": False}))
        # открыт, но разделов нет: видно имя и описание, данных нет
        r = await self.call("PATCH", "/api/profile", uid=2, json={"public": True, "about": "  Коплю   на отпуск "})
        self.assertEqual(r.status, 200, await r.text())
        card = await (await self.call("GET", "/api/friends/2/profile")).json()
        self.assertEqual((card["name"], card["about"], card["sections"], card["shown"]), ("Лена", "Коплю на отпуск", {}, []))
        self.assertTrue(lena(await (await self.call("GET", "/api/friends")).json())["public"])
        # открыт один раздел — остальные не утекают
        await self.call("PATCH", "/api/profile", uid=2, json={"sections": {"goals": True}})
        card = await (await self.call("GET", "/api/friends/2/profile")).json()
        self.assertEqual(card["shown"], ["goals"])
        self.assertEqual(card["sections"]["goals"][0]["title"], "Отпуск")
        self.assertAlmostEqual(card["sections"]["goals"][0]["progress"], 0.25)
        self.assertNotIn("spend", card["sections"])
        await self.call("PATCH", "/api/profile", uid=2, json={"sections": {"spend": True}})
        card = await (await self.call("GET", "/api/friends/2/profile")).json()
        self.assertEqual(card["sections"]["spend"]["monthly"], {"USD": 10.0})
        # не друг — 404; закрытие профиля снова прячет всё; плохие значения — 400
        self.assertEqual((await self.call("GET", "/api/friends/2/profile", uid=4)).status, 404)
        self.assertEqual((await self.call("PATCH", "/api/profile", uid=2, json={"sections": {"bank": True}})).status, 400)
        self.assertEqual((await self.call("PATCH", "/api/profile", uid=2, json={"public": "yes"})).status, 400)
        self.assertEqual((await self.call("PATCH", "/api/profile", uid=2, json={"about": "я" * 141})).status, 400)
        await self.call("PATCH", "/api/profile", uid=2, json={"public": False})
        self.assertEqual((await self.call("GET", "/api/friends/2/profile")).status, 403)

    async def test_friends_split_expenses(self):
        # 1 пригласил 2 и 3; 4 — чужой
        for g in ("2", "3"):
            partner.kv_set(self.db, f"guest:{g}", "1")
            partner.kv_set(self.db, f"guest_by:{g}", "1")
        partner.kv_set(self.db, "user_name:2", "Лена")
        partner.kv_set(self.db, "guest:4", "1")
        partner.kv_set(self.db, "guest_by:4", "99")
        self.assertEqual(friends.circle(self.db, "2"), ["1", "3"])
        self.assertEqual(friends.circle(self.db, "1"), ["2", "3"])
        self.assertEqual(friends.circle(self.db, "4"), ["99"])
        lena = lambda d: next(f for f in d["friends"] if f["id"] == "2")
        self.assertNotIn("wishlists", lena(await (await self.call("GET", "/api/friends")).json()))
        self.assertEqual((await self.call("POST", "/api/friends/wish/x")).status, 404)
        # общие траты: я заплатил 90 за троих, Лена вернула 20
        r = await self.call("POST", "/api/friends/split", json={"title": "Пицца", "amount": 90, "currency": "BYN",
                                                                "members": ["1", "2", "3"]})
        self.assertEqual(r.status, 201, await r.text())
        await self.call("POST", "/api/friends/split", json={"kind": "settle", "from": "2", "to": "1", "amount": 20, "currency": "BYN"})
        data = await (await self.call("GET", "/api/friends")).json()
        self.assertEqual(lena(data)["balance"], {"BYN": 10.0})                   # Лена ещё должна 10
        self.assertEqual(next(f for f in data["friends"] if f["id"] == "3")["balance"], {"BYN": 30.0})
        self.assertEqual(lena(await (await self.call("GET", "/api/friends", uid=3)).json())["balance"], {})
        me3 = await (await self.call("GET", "/api/friends", uid=3)).json()
        self.assertEqual(next(f for f in me3["friends"] if f["id"] == "1")["balance"], {"BYN": -30.0})
        self.assertEqual(len(me3["split"]), 1)                                  # возврат Лены третьему не виден
        for bad in ({"title": "x", "amount": 5, "currency": "BYN", "members": ["1", "4"]},
                    {"title": "x", "amount": 5, "currency": "BYN", "members": ["1"]},
                    {"title": "x", "amount": 5, "currency": "BYN", "payer": "2", "members": ["2", "3"]},
                    {"kind": "settle", "from": "2", "to": "3", "amount": 5, "currency": "BYN"}):
            self.assertEqual((await self.call("POST", "/api/friends/split", json=bad)).status, 400, bad)
        pizza = next(x for x in data["split"] if x["title"] == "Пицца")
        self.assertEqual((await self.call("DELETE", f"/api/friends/split/{pizza['id']}", uid=2)).status, 404)
        self.assertEqual((await self.call("DELETE", f"/api/friends/split/{pizza['id']}")).status, 200)

    async def test_android_app_signs_in_with_a_code_from_the_bot(self):
        """Приложение для Android: код из бота → токен устройства; он открывает те же разделы и принимает шаги."""
        db = self.app[push.DB_KEY]
        code = devices.new_code(db, 1)
        self.assertRegex(code, r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")
        r = await self.client.post("/api/device/pair", json={"code": code.lower().replace("-", " "), "name": "Realme"})
        self.assertEqual(r.status, 201, await r.text())
        token = (await r.json())["token"]
        self.assertTrue(token.startswith("pld_"))
        self.assertNotIn(token, str(db.execute("SELECT * FROM app_devices").fetchall()))      # в базе только хэш
        # код одноразовый
        self.assertEqual((await self.client.post("/api/device/pair", json={"code": code})).status, 400)
        auth = {"Authorization": f"Bearer {token}"}
        boot = await self.client.get("/api/bootstrap", headers=auth)
        self.assertEqual(boot.status, 200, await boot.text())
        self.assertEqual((await boot.json())["user"]["id"], 1)
        # шаги из Health Connect — тем же токеном
        sync = await self.client.post("/api/activity/sync", headers=auth, json={"steps": 4321})
        self.assertEqual(sync.status, 200, await sync.text())
        act = await (await self.call("GET", "/api/activity?days=7")).json()
        self.assertEqual(act["summary"]["steps"]["today"], 4321)
        # «Здоровье»: сон (часы) и пульс за день из Health Connect — тем же токеном
        today = (await (await self.call("GET", "/api/activity?days=1")).json())["to"]
        r = await self.client.post("/api/activity/sync", headers=auth, json={"days": [
            {"day": today, "steps": 5000, "sleep": 7.5, "pulse": 58, "hr_avg": 74, "hr_max": 151}]})
        self.assertEqual(r.status, 200, await r.text())
        act = (await (await self.call("GET", "/api/activity?days=7")).json())["summary"]
        self.assertEqual((act["sleep"]["today"], act["pulse"]["today"], act["hr_avg"]["today"], act["hr_max"]["today"]),
                         (7.5, 58, 74, 151))
        self.assertEqual(act["hr_max"]["label"], "Максимальный пульс")
        # список устройств и отвязка
        listed = await (await self.client.get("/api/devices", headers=auth)).json()
        self.assertEqual([d["name"] for d in listed["devices"]], ["Realme"])
        self.assertEqual((await self.client.delete(f"/api/devices/{listed['devices'][0]['id']}", headers=auth)).status, 200)
        self.assertEqual((await self.client.get("/api/bootstrap", headers=auth)).status, 401)
        # неверный, просроченный код и чужой токен
        self.assertEqual((await self.client.post("/api/device/pair", json={"code": "ABCD-EFGH"})).status, 400)
        old = devices.new_code(db, 1)
        db.execute("UPDATE app_pairing SET expires_at='2000-01-01T00:00:00+00:00'")
        db.commit()
        self.assertEqual((await self.client.post("/api/device/pair", json={"code": old})).status, 400)
        self.assertEqual((await self.client.get("/api/bootstrap", headers={"Authorization": "Bearer pld_nope"})).status, 401)
        # код для входа можно получить и из Mini App
        made = await (await self.call("POST", "/api/devices/code")).json()
        self.assertEqual(made["minutes"], 10)
        # «Выйти» в приложении: токен этого телефона перестаёт работать сразу
        token = (await (await self.client.post("/api/device/pair", json={"code": made["code"]})).json())["token"]
        auth = {"Authorization": f"Bearer {token}"}
        self.assertEqual((await self.client.get("/api/bootstrap", headers=auth)).status, 200)
        self.assertEqual((await self.client.post("/api/device/logout", headers=auth)).status, 200)
        self.assertEqual((await self.client.get("/api/bootstrap", headers=auth)).status, 401)
        self.assertEqual((await self.client.post("/api/device/logout")).status, 400)
        # политика конфиденциальности для Google Play открывается без входа
        page = await self.client.get("/app/privacy.html")
        self.assertEqual(page.status, 200)
        self.assertIn("Health Connect", await page.text())

    async def test_push_sends_new_events_to_registered_phones(self):
        """FCM: приложение регистрирует токен, новые события уходят на телефон владельца, история — нет."""
        import push
        db = self.app[push.DB_KEY]
        code = devices.new_code(db, 1)
        token = (await (await self.client.post("/api/device/pair", json={"code": code})).json())["token"]
        auth = {"Authorization": f"Bearer {token}"}
        self.assertEqual((await self.client.post("/api/device/push", json={"token": "fcm-1"})).status, 400)
        r = await self.client.post("/api/device/push", headers=auth, json={"token": "fcm-1"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await self.client.post("/api/device/push", headers=auth, json={"token": ""})).status, 400)
        db.execute("DELETE FROM kv WHERE key=?", (push.KEY_LAST,))
        db.commit()
        partner.record_notification(db, 1, "push:old", "deposits", "Старое событие", "до включения")
        sent = []
        acc = {"project_id": "p"}
        with patch.object(push, "account", return_value=acc), \
                patch.object(push, "send", side_effect=lambda a, t, e: sent.append((t, e["title"])) or "ok"):
            self.assertEqual(await push.deliver(db), 0)          # первый проход: историю не шлём
            partner.record_notification(db, 1, "push:dep", "deposits", "Пополнение", "+100 $")
            partner.record_notification(db, 2, "push:other", "deposits", "Чужое", "не нам")
            self.assertEqual(await push.deliver(db), 1)
            self.assertEqual(sent, [("fcm-1", "Пополнение")])
            self.assertEqual(await push.deliver(db), 0)          # повторно то же не уходит
        # токен больше не действует — снимаем его с устройства
        partner.record_notification(db, 1, "push:wd", "withdrawals", "Вывод", "-5 $")
        with patch.object(push, "account", return_value=acc), \
                patch.object(push, "send", return_value="gone"):
            await push.deliver(db)
        self.assertIsNone(db.execute("SELECT push_token FROM app_devices").fetchone()[0])

    async def test_push_announces_new_app_release_once(self):
        """«Мы обновились»: новая версия в релизе — сообщение на все телефоны, один раз; старый релиз не шлём."""
        import push
        db = self.app[push.DB_KEY]
        code = devices.new_code(db, 1)
        token = (await (await self.client.post("/api/device/pair", json={"code": code})).json())["token"]
        await self.client.post("/api/device/push", headers={"Authorization": f"Bearer {token}"}, json={"token": "fcm-u"})
        db.execute("DELETE FROM kv WHERE key=?", (push.KEY_RELEASE,))
        db.commit()
        sent = []
        release = {"code": 126, "name": "0.3.26", "notes": ["Новый дизайн"]}
        with patch.object(push, "account", return_value={"project_id": "p"}), \
                patch.object(push, "fetch_release", side_effect=lambda: dict(release)), \
                patch.object(push, "send_data", side_effect=lambda a, t, d: sent.append((t, d)) or "ok"):
            self.assertEqual(await push.announce_release(db), 0)     # первый проход: только запоминаем
            self.assertEqual(await push.announce_release(db), 0)     # та же версия — тишина
            release.update(code=127, name="0.3.27")
            self.assertEqual(await push.announce_release(db), 1)
            self.assertEqual(await push.announce_release(db), 0)     # повторно не шлём
        self.assertEqual(sent[0][0], "fcm-u")
        self.assertEqual(sent[0][1]["kind"], "app_update")
        self.assertEqual((sent[0][1]["code"], sent[0][1]["version"], sent[0][1]["notes"]), ("127", "0.3.27", "Новый дизайн"))

    def test_push_signs_google_token_request_with_service_key(self):
        """Ключ сервисного аккаунта → JWT RS256 для Google; подпись проверяется открытым ключом."""
        import base64, json as _json, io
        import push
        from urllib.parse import parse_qs
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        acc = {"type": "service_account", "project_id": "p", "client_email": "bot@p.iam.gserviceaccount.com",
               "private_key": pem, "token_uri": "https://oauth2.googleapis.com/token"}
        seen = {}

        def fake_urlopen(req, timeout=0):
            seen["url"], seen["body"] = req.full_url, req.data
            return io.BytesIO(_json.dumps({"access_token": "ya29.x", "expires_in": 3600}).encode())

        push._cache.update(token=None, exp=0.0)
        with patch.object(push, "urlopen", side_effect=fake_urlopen):
            self.assertEqual(push._access_token(acc), "ya29.x")
            self.assertEqual(push._access_token(acc), "ya29.x")      # второй раз — из кэша
        assertion = parse_qs(seen["body"].decode())["assertion"][0]
        head, claims, sig = assertion.split(".")
        pad = lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
        key.public_key().verify(pad(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        body = _json.loads(pad(claims))
        self.assertEqual((body["iss"], body["aud"], body["scope"]),
                         (acc["client_email"], acc["token_uri"], push.SCOPE))
        push._cache.update(token=None, exp=0.0)

    async def test_live_sync_answers_as_soon_as_data_changes(self):
        """/api/live: изменение в любом окне, с телефона или у друга — сразу виден новый номер версии."""
        start = await (await self.call("GET", "/api/live")).json()          # без rev — текущий номер сразу
        self.assertEqual(start["changed"], [])
        rev = start["rev"]
        # изменение через API — у этого же пользователя в другой копии приложения
        await self.call("POST", "/api/goals", json={"title": "Отпуск", "target": 100, "currency": "USD"})
        got = await (await self.call("GET", f"/api/live?rev={rev}")).json()
        self.assertGreater(got["rev"], rev)
        self.assertIn("goals", got["changed"])
        # ничего не поменялось — ждём (здесь 1 секунду вместо 25) и отдаём тот же номер
        with patch.object(miniapp, "LIVE_WAIT", 1):
            same = await (await self.call("GET", f"/api/live?rev={got['rev']}")).json()
        self.assertEqual((same["rev"], same["changed"]), (got["rev"], []))
        # чтение ничего не отмечает
        await self.call("GET", "/api/goals")
        with patch.object(miniapp, "LIVE_WAIT", 1):
            self.assertEqual((await (await self.call("GET", f"/api/live?rev={got['rev']}")).json())["changed"], [])
        # общая трата: у друга экран обновится сам
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest_by:2", "1")
        friend_rev = (await (await self.call("GET", "/api/live", uid=2)).json())["rev"]
        r = await self.call("POST", "/api/friends/split", json={"title": "Пицца", "amount": 20, "currency": "BYN",
                                                                "members": ["1", "2"]})
        self.assertEqual(r.status, 201, await r.text())
        friend = await (await self.call("GET", f"/api/live?rev={friend_rev}", uid=2)).json()
        self.assertIn("friends", friend["changed"])
        # шаги с телефона (без Telegram) — тоже
        key = (await (await self.call("POST", "/api/activity/sync/key")).json())["key"]
        before = (await (await self.call("GET", "/api/live")).json())["rev"]
        await self.client.post("/api/activity/sync", headers={"Authorization": f"Bearer {key}"}, json={"steps": 1200})
        steps = await (await self.call("GET", f"/api/live?rev={before}")).json()
        self.assertIn("activity", steps["changed"])
        # уведомление бота о сделке TagMarket (другой процесс, та же база)
        before = steps["rev"]
        partner.record_notification(self.db, "1", "trade:123:9", "trades", "SONIC · Сделка", "+1 $")
        trade = await (await self.call("GET", f"/api/live?rev={before}")).json()
        self.assertIn("tagmarket", trade["changed"])
        self.assertEqual(live.section_for("/api/banks/x"), "banks")

    async def test_live_wait_wakes_immediately_and_cleans_up(self):
        waiter = asyncio.create_task(live.wait("1", 5.0))
        await asyncio.sleep(0.02)
        t0 = time.monotonic()
        live.bump(self.db, "1", "spend")
        self.assertTrue(await waiter)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertNotIn("1", live._waiters)
        # Таймаут также освобождает подписчика без утечки памяти
        self.assertFalse(await live.wait("999", 0.03))
        self.assertNotIn("999", live._waiters)

    def test_backup_snapshot_is_consistent_and_keeps_last_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "state.db"
            db = sqlite3.connect(src)
            db.execute("CREATE TABLE t (v TEXT)")
            db.execute("INSERT INTO t VALUES ('карта')")
            db.commit()
            out = Path(tmp) / "backups"
            for d in range(1, 10):
                path = backup.snapshot(str(src), out, date(2026, 10, d))
            db.close()
            self.assertEqual(sorted(p.name for p in out.glob("*.gz"))[0], "state-2026-10-03.db.gz")
            self.assertEqual(len(list(out.glob("*.gz"))), backup.KEEP)
            self.assertTrue(backup.restore_check(path))
            if os.name != "nt":
                self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            self.assertIsNone(backup.snapshot(str(Path(tmp) / "нет.db"), out))

    async def test_changing_the_kind_changes_the_title_too(self):
        """Зарплату переделали в премию — название «Зарплата» не прилипает к премии."""
        item = await (await self.call("POST", "/api/income", json={"kind": "salary", "amount": 100, "day": 5,
                                                                   "currency": "USD"})).json()
        self.assertEqual(item["title"], "Зарплата")
        fixed = await (await self.call("PATCH", f"/api/income/{item['id']}", json={"kind": "bonus", "amount": 100,
                                                                                   "day": 5})).json()
        self.assertEqual((fixed["kind"], fixed["title"]), ("bonus", "Премия"))
        # уже испорченная запись (тип премия, название «Зарплата») чинится при запуске
        self.app[push.DB_KEY].execute("UPDATE income_items SET title='Зарплата' WHERE id=?", (item["id"],))
        income.setup(self.app[push.DB_KEY])
        self.assertEqual((await (await self.call("GET", "/api/income")).json())["items"][0]["title"], "Премия")

    def test_salary_pay_days_clamp_to_month_end_and_never_backfill(self):
        d = date
        self.assertEqual(income.pay_dates(31, d(2026, 1, 10), d(2026, 3, 5)), [d(2026, 1, 31), d(2026, 2, 28)])
        self.assertEqual(income.next_pay(31, d(2026, 2, 1)), d(2026, 2, 28))
        self.assertEqual(income.next_pay(5, d(2026, 12, 6)), d(2027, 1, 5))
        db = self.app[push.DB_KEY]
        acc = banks.save_account(db, 7, {"bank": "Приорбанк", "currency": "BYN", "balance": 0})
        item = income.save(db, 7, {"kind": "bonus", "amount": 50, "day": 31, "account_id": acc["id"]})
        db.execute("UPDATE income_items SET since='2026-01-10', credited=NULL WHERE id=?", (item["id"],))
        db.commit()
        self.assertEqual(income.credit_due(db, 7, d(2026, 3, 5)), 2)    # 31 января и 28 февраля
        self.assertEqual(income.credit_due(db, 7, d(2026, 3, 5)), 0)    # второй раз — ничего
        self.assertAlmostEqual(banks.account(db, 7, acc["id"])["balance"], 100.0)
        # сменили число — прошедшие даты задним числом не зачисляются
        moved = income.save(db, 7, {"day": 1}, item["id"])
        self.assertEqual(moved["since"], income.today().isoformat())

    def test_spend_month_end_and_leap_year_dates(self):
        d = date
        self.assertEqual(spend.next_charge(d(2026, 1, 31), "month", d(2026, 2, 10)), d(2026, 2, 28))
        self.assertEqual(spend.next_charge(d(2026, 1, 31), "month", d(2026, 3, 1)), d(2026, 3, 31))
        self.assertEqual(spend.next_charge(d(2024, 2, 29), "year", d(2026, 10, 22)), d(2027, 2, 28))
        self.assertEqual(spend.next_charge(d(2026, 10, 1), "week", d(2026, 10, 22)), d(2026, 10, 22))
        self.assertEqual(spend.next_charge(d(2026, 10, 1), "week", d(2026, 10, 23)), d(2026, 10, 29))
        self.assertEqual(spend.charges(d(2026, 1, 31), "month", d(2026, 2, 1), d(2026, 4, 30)),
                         [d(2026, 2, 28), d(2026, 3, 31), d(2026, 4, 30)])

    async def test_notes_and_calendar(self):
        note = await (await self.call("POST", "/api/notes", json={"title": "Идеи", "body": "Поход в горы"})).json()
        pinned = await (await self.call("PATCH", f"/api/notes/{note['id']}", json={"pinned": True})).json()
        self.assertTrue(pinned["pinned"])
        self.assertEqual((await self.call("POST", "/api/notes", json={"title": " ", "body": ""})).status, 400)
        self.assertEqual((await self.call("PATCH", f"/api/notes/{note['id']}", json={"owner_id": "2"})).status, 400)
        # день рождения 31 января повторяется каждый год; 31-е число раз в месяц — последний день короткого месяца
        await self.call("POST", "/api/events", json={"day": "2020-01-31", "title": "ДР Маши", "repeat": "yearly"})
        await self.call("POST", "/api/events", json={"day": "2026-01-31", "title": "Оплата", "repeat": "monthly", "time": "09:30"})
        await self.call("POST", "/api/events", json={"day": "2026-02-10", "title": "Врач"})
        month = await (await self.call("GET", "/api/events?from=2026-01-01&to=2026-03-31")).json()
        dates = [(e["date"], e["title"]) for e in month["events"]]
        self.assertIn(("2026-01-31", "ДР Маши"), dates)
        self.assertIn(("2026-02-28", "Оплата"), dates)
        self.assertIn(("2026-03-31", "Оплата"), dates)
        self.assertIn(("2026-02-10", "Врач"), dates)
        self.assertEqual(len([d for d in dates if d[1] == "ДР Маши"]), 1)
        self.assertEqual((await self.call("GET", "/api/events?from=2026-01-01&to=2028-01-01")).status, 400)
        self.assertEqual((await self.call("POST", "/api/events", json={"day": "2026-02-30", "title": "x"})).status, 400)
        self.assertEqual((await self.call("POST", "/api/events", json={"day": "2026-02-03", "title": "x", "time": "25:00"})).status, 400)
        overview = await (await self.call("GET", "/api/lists")).json()
        self.assertNotIn("wishlists", overview)
        self.assertEqual(len(overview["notes"]), 1)
        self.assertEqual((await (await self.call("GET", "/api/lists", uid=2)).json())["notes"], [])
        self.assertEqual((await self.call("POST", "/api/wishlists", json={"title": "x"})).status, 404)   # вишлистов больше нет

    async def test_daily_rate_can_skip_weekends_without_changing_other_periods(self):
        friday, monday = date(2026, 10, 2), date(2026, 10, 5)
        self.assertEqual(projects.periods_since(friday.isoformat(), "day", monday), 3)
        self.assertEqual(projects.periods_since(friday.isoformat(), "day", monday, True), 1)
        self.assertEqual(projects.periods_since(friday.isoformat(), "week", monday, True), 0)
        with patch.object(projects, "today", return_value=friday):
            weekdays = projects.save(self.db, "1", {"name":"Weekdays", "currency":"USD",
                "rate_percent":2, "period":"day", "business_days_only":True, "multi":False,
                "capitalization":True, "accounts":[{"amount":500}]})
            calendar_days = projects.save(self.db, "1", {"name":"Every day", "currency":"USD",
                "rate_percent":2, "period":"day", "business_days_only":False, "multi":False,
                "capitalization":True, "accounts":[{"amount":500}]})
            weekdays_forecast = projects.forecast(self.db, "1", weekdays["id"], monday.isoformat(), False)
            calendar_forecast = projects.forecast(self.db, "1", calendar_days["id"], monday.isoformat(), False)
        self.assertTrue(weekdays["business_days_only"])
        self.assertEqual(weekdays_forecast["total"], 510)
        self.assertEqual(calendar_forecast["total"], 530.604)

    async def test_project_fixed_income_instead_of_percent(self):
        fixed_today = date(2026, 10, 2)
        with patch.object(projects, "today", return_value=fixed_today):
            created = projects.save(self.db, "1", {"name":"Fixed", "currency":"USD", "income_mode":"fixed", "fixed_income":50,
                "period":"month", "capitalization":True, "multi":True, "accounts":[{"amount":1000, "rate_percent":9}, {"amount":1000}]})
            self.assertEqual(created["income_mode"], "fixed")
            self.assertEqual(created["fixed_income"], 50)
            self.assertAlmostEqual(created["rate_percent"], 2.5)
            self.assertEqual(created["expected_income"], 50)
            self.assertFalse(created["capitalization"])
            self.assertIsNone(created["accounts"][0]["rate_percent"])
            month = projects.forecast(self.db, "1", created["id"], "2026-11-02", True)["checkpoints"]["month"]
            self.assertAlmostEqual(month["total"], 2050)  # прибавка без капитализации: ровно сумма за период
            changed = projects.save(self.db, "1", {"accounts":[{"id":created["accounts"][0]["id"], "amount":3000}, {"id":created["accounts"][1]["id"], "amount":1000}]}, created["id"])
            self.assertEqual(changed["expected_income"], 50)  # сумма остаётся прежней, ставка пересчитана
            self.assertAlmostEqual(changed["rate_percent"], 1.25)
            back = projects.save(self.db, "1", {"income_mode":"percent", "rate_percent":2}, created["id"])
            self.assertEqual(back["income_mode"], "percent")
            self.assertIsNone(back["fixed_income"])
            self.assertEqual(back["expected_income"], 80)
        for bad in ({"fixed_income":0}, {"fixed_income":-1}, {"fixed_income":None}, {"fixed_income":"5"}, {"fixed_income":100000}, {"income_mode":"both"}):
            payload = {"name":"Bad", "currency":"USD", "income_mode":"fixed", "period":"month", "multi":False, "accounts":[{"amount":1000}], **bad}
            self.assertEqual((await self.call("POST", "/api/projects", json=payload)).status, 400, bad)

    async def test_project_forecast_has_checkpoints_and_independent_bonus_modes(self):
        fixed_today = date(2026, 10, 2)
        expiry = datetime(2026, 10, 5, 12, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        accounts = [
            {"name":"personal off / bonus off", "amount":1000, "capitalization":False,
             "bonus_amount":100, "bonus_expires_at":expiry, "bonus_capitalization":False},
            {"name":"personal on / bonus off", "amount":1000, "capitalization":True,
             "capitalization_from":"2026-10-01", "bonus_amount":100, "bonus_expires_at":expiry,
             "bonus_capitalization":False},
            {"name":"personal off / bonus on", "amount":1000, "capitalization":False,
             "bonus_amount":100, "bonus_expires_at":expiry, "bonus_capitalization":True},
            {"name":"personal on / bonus on", "amount":1000, "capitalization":True,
             "capitalization_from":"2026-10-01", "bonus_amount":100, "bonus_expires_at":expiry,
             "bonus_capitalization":True},
        ]
        class FixedClock(datetime):     # «сейчас» зафиксировано: срок бонуса не должен зависеть от реальной даты
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 10, 2, 9, tzinfo=tz or timezone.utc)

        with patch.object(projects, "today", return_value=fixed_today), patch.object(projects, "datetime", FixedClock):
            created = projects.save(self.db, "1", {"name":"Mixed forecast", "currency":"BYN",
                "rate_percent":1, "period":"day", "multi":True, "accounts":accounts})
            one_day = projects.forecast(self.db, "1", created["id"], "2026-10-03", True)
            one_week = projects.forecast(self.db, "1", created["id"], "2026-10-09", True)
            custom = projects.forecast(self.db, "1", created["id"], "2026-10-04", True)
            no_bonus = projects.forecast(self.db, "1", created["id"], "2026-10-09", False)
            api_response = await self.call("GET", f"/api/projects/forecast?until=2026-10-09&id={created['id']}")
            foreign_response = await self.call("GET", f"/api/projects/forecast?until=2026-10-09&id={created['id']}", uid=2)
        self.assertEqual(set(one_day["checkpoints"]), {"now", "day", "week", "month", "selected"})
        self.assertEqual(one_day["checkpoints"]["day"]["until"], "2026-10-03")
        self.assertEqual(one_day["checkpoints"]["month"]["until"], "2026-11-02")
        self.assertEqual(custom["checkpoints"]["selected"]["until"], "2026-10-04")
        self.assertEqual(len(custom["accounts"]), 4)
        self.assertEqual(one_week["until"], "2026-10-09")
        accounts_day = one_day["checkpoints"]["day"]["accounts"]
        self.assertEqual(len(accounts_day), 4)
        self.assertAlmostEqual(accounts_day[0]["personal"], 1010)
        self.assertAlmostEqual(accounts_day[0]["bonus"], 101)
        self.assertAlmostEqual(accounts_day[1]["personal"], 1020.1)
        self.assertAlmostEqual(accounts_day[1]["bonus"], 101)
        self.assertAlmostEqual(accounts_day[2]["personal"], 1010)
        self.assertAlmostEqual(accounts_day[2]["bonus"], 101)
        self.assertAlmostEqual(accounts_day[3]["personal"], 1020.1)
        self.assertAlmostEqual(accounts_day[3]["bonus"], 101)
        # бонус закончился 5-го, но доход на него за три дня остался: 3 + 3 + 3.0301 + 3.0301
        self.assertAlmostEqual(one_week["checkpoints"]["selected"]["bonus"], 12.0602)
        self.assertAlmostEqual(one_week["total"], no_bonus["total"] + 12.0602)
        self.assertAlmostEqual(one_week["checkpoints"]["selected"]["accounts"][0]["bonus"], 3)
        self.assertEqual(no_bonus["current"]["bonus"], 0)
        self.assertEqual(one_week["currency"], "BYN")
        self.assertEqual(api_response.status, 200)
        self.assertEqual(len((await api_response.json())["projects"][0]["checkpoints"]["selected"]["accounts"]), 4)
        self.assertEqual(foreign_response.status, 404)

    async def test_project_current_capital_and_bonus_expiration_are_backend_values(self):
        fixed_today = date(2026, 10, 4)
        future_expiry = (datetime.now(timezone.utc)+timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
        expired = (datetime.now(timezone.utc)-timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
        with patch.object(projects, "today", return_value=fixed_today):
            saved = projects.save(self.db, "1", {"name":"Balances", "currency":"RUB", "rate_percent":2,
                "period":"day", "multi":True, "capitalization":True, "capitalization_from":"2026-10-02",
                "accounts":[
                    {"amount":500, "bonus_amount":50, "bonus_expires_at":future_expiry, "bonus_activated_at":"2026-10-02T00:00:00Z", "bonus_capitalization":True},
                    {"amount":500, "bonus_amount":25, "bonus_expires_at":expired},
                ]})
        self.assertEqual(saved["total"], 1000)
        # доход на бонус (2.02) ложится в баланс, бонус остаётся своей суммой
        self.assertAlmostEqual(saved["current_total"], 1042.42)
        self.assertAlmostEqual(saved["accrued_income"], 42.42)
        self.assertAlmostEqual(saved["bonus_total"], 50)
        self.assertAlmostEqual(saved["working_total"], 1092.42)
        self.assertAlmostEqual(saved["expected_income"], 21.8484)
        self.assertTrue(saved["has_capitalization"])
        self.assertTrue(saved["accounts"][0]["bonus_active"])
        self.assertFalse(saved["accounts"][1]["bonus_active"])
        self.assertEqual(saved["accounts"][1]["bonus_status"], "expired")

    async def test_project_forecast_uses_compounding_and_discards_expired_bonus(self):
        with patch.object(projects, "today", return_value=date(2026, 10, 2)):
            async def create(name, capitalization, bonus=None):
                account = {"amount": 1000}
                if bonus is not None:
                    account.update(bonus_amount=bonus, bonus_expires_at=(datetime.now(timezone.utc)+timedelta(days=60)).isoformat(timespec="seconds").replace("+00:00", "Z"))
                response = await self.call("POST", "/api/projects", json={"name":name,"currency":"USD","rate_percent":1,"period":"month","multi":False,"capitalization":capitalization,"accounts":[account]})
                self.assertEqual(response.status, 201, await response.text())
                return await response.json()

            simple = await create("Simple", False)
            compound = await create("Compound", True)
            until_month = "2026-11-02"
            simple_result = projects.forecast(self.db, "1", simple["id"], until_month, False)
            compound_result = projects.forecast(self.db, "1", compound["id"], until_month, False)
            self.assertAlmostEqual(simple_result["total"], 1010, places=2)
            self.assertAlmostEqual(compound_result["total"], 1010, places=2)
            self.assertEqual(simple["current_total"], 1000)
            until_year = "2027-10-02"
            compound_year = projects.forecast(self.db, "1", compound["id"], until_year, False)
            self.assertAlmostEqual(compound_year["total"], 1000*(1.01**12), places=2)

            bonus = await create("Expires", False, 500)
            active_date = "2026-11-02"
            until_after_expiry = "2027-03-31"
            active = projects.forecast(self.db, "1", bonus["id"], active_date, True)
            self.assertAlmostEqual(active["total"], 1515, places=2)
            included = projects.forecast(self.db, "1", bonus["id"], until_after_expiry, True)
            excluded = projects.forecast(self.db, "1", bonus["id"], until_after_expiry, False)
            # после срока сам бонус выбыл, а доход на него до срока остался
            expires = date.fromisoformat(bonus["accounts"][0]["bonus_expires_at"][:10])
            earned = 500 * 0.01 * projects.fractional_periods(date(2026, 10, 2), expires, "month")
            self.assertAlmostEqual(included["total"], excluded["total"] + earned, places=6)
            self.assertEqual(bonus["working_total"], 1500)

    async def test_display_currency_preference_is_saved_and_rates_are_existing_fx(self):
        response = await self.call("GET", "/api/preferences/display-currency")
        self.assertEqual((await response.json())["currency"], "USD")
        response = await self.call("PUT", "/api/preferences/display-currency", json={"currency":"BYN"})
        self.assertEqual(response.status, 200)
        with patch.object(miniapp, "fx_snapshot", new=AsyncMock(return_value=SNAP({"BYN":1.0,"USD":3.0,"RUB":0.03}))):
            bootstrap = await self.call("GET", "/api/bootstrap")
        result = await bootstrap.json()
        self.assertEqual(result["display_currency"], "BYN")
        self.assertEqual(result["fx"]["byn_per_unit"]["RUB"], 0.03)
        invalid = await self.call("PUT", "/api/preferences/display-currency", json={"currency":"EUR"})
        self.assertEqual(invalid.status, 400)

    async def test_provider_switch_is_invisible_to_clients_and_one_snapshot_serves_all_views(self):
        accounts.add({**self.acc, "login": 456, "name": "RUB", "strategy": "RUB", "currency": "RUB", "multiplier": 1})
        store.save_state(self.tdb, 456, 100, 100, "RUB", "Demo", 100)
        state = {"myfin": (GOOD, None)}
        async def myfin():
            if isinstance(state["myfin"], Exception): raise state["myfin"]
            return state["myfin"]
        service, calls = make_fx(myfin, (GOOD, None))
        with patch.object(fx, "service", service):
            self.assertEqual((await self.call("PUT", "/api/preferences/display-currency", json={"currency": "RUB"})).status, 200)
            home = await (await self.call("GET", "/api/bootstrap")).json()
            overview = await self.call("GET", "/api/overview/report?period=month&currency=USD")
            self.assertEqual(overview.status, 200)
            self.assertEqual(calls, {"myfin": 1, "nbrb": 0})        # Обзор, Проекты, Прогноз: один снимок
            self.assertEqual((home["fx"]["provider"], home["fx"]["stale"]), ("myfin", False))
            service.valid_until = 0
            state["myfin"] = ValueError("down")
            stale_home = await (await self.call("GET", "/api/bootstrap")).json()
            self.assertTrue(stale_home["fx"]["stale"])
            if service._refresh_task:
                await service._refresh_task
            fallback = await (await self.call("GET", "/api/bootstrap")).json()
            self.assertEqual((fallback["fx"]["provider"], fallback["fx"]["stale"], fallback["fx_error"]), ("nbrb", False, ""))
            self.assertEqual(fallback["totals"], home["totals"])
            self.assertEqual(fallback["display_currency"], "RUB")    # выбор пользователя не сброшен
            service.valid_until = 0
            service.providers = (service.providers[0], ("nbrb", AsyncMock(side_effect=ValueError("down"))))
            stale_fb = await (await self.call("GET", "/api/bootstrap")).json()
            self.assertTrue(stale_fb["fx"]["stale"])
            if service._refresh_task:
                await service._refresh_task
            cached = await (await self.call("GET", "/api/bootstrap")).json()
            self.assertEqual((cached["fx"]["provider"], cached["fx"]["stale"]), ("cache", True))
            self.assertEqual(cached["totals"], home["totals"])
            self.assertEqual(cached["fx"]["updated_at"], fallback["fx"]["updated_at"])

    async def test_no_rates_ever_keeps_source_currency_with_one_warning(self):
        accounts.add({**self.acc, "login": 456, "name": "RUB", "strategy": "RUB", "currency": "RUB", "multiplier": 1})
        store.save_state(self.tdb, 456, 100, 100, "RUB", "Demo", 100)
        service, _ = make_fx(ValueError("down"), ValueError("down"))
        with patch.object(fx, "service", service):
            response = await self.call("GET", "/api/bootstrap")
            data = await response.json()
            self.assertEqual(response.status, 200)
            self.assertIsNone(data["fx"])
            self.assertTrue(data["fx_error"])
            self.assertEqual(data["totals"]["USD"]["capital"], 100)  # только USD-счёт, RUB без курса не конвертируется
            self.assertEqual((await self.call("GET", "/api/overview/report?period=month&currency=USD")).status, 503)

    async def test_chart_timeline_keeps_empty_days_and_unknown_history(self):
        now = datetime(2026, 10, 2, 15)
        state = {"balance": 1010, "synced": "2026-10-02T12:00:00"}
        rows = [{"time": datetime(2026, 9, 28, 12), "net": 20},
                {"time": datetime(2026, 10, 1, 12), "net": -10}]
        chart = {"2026-09-28": 20, "2026-10-01": -10}
        with patch.object(trades, "clock", return_value=now), patch.dict(os.environ, {"HISTORY_FROM": "2026-06-01"}):
            points = miniapp.report_timeline(chart, datetime(2026, 9, 28), now, state, rows)
            self.assertEqual([p["value"] for p in points], [20, 0, 0, -10, 0])
            self.assertEqual([p["balance"] for p in points], [1020, 1020, 1020, 1010, 1010])
            for start, end in ((now, now), (now-timedelta(days=1), now-timedelta(days=1)),
                               (datetime(2026, 9, 21), datetime(2026, 9, 27)),
                               (datetime(2026, 9, 1), datetime(2026, 9, 30))):
                empty = miniapp.report_timeline({}, start, end, state, [])
                self.assertEqual(len(empty), (end.date()-start.date()).days+1)
                self.assertTrue(all(p["value"] == 0 and p["balance"] == 1010 for p in empty))
            unknown = miniapp.report_timeline(chart, datetime(2026, 9, 28), now, state, rows, date(2026, 10, 1))
            self.assertEqual([p["balance"] for p in unknown], [None, None, None, 1010, 1010])
            stale = miniapp.report_timeline({}, now, now, {**state, "synced":"2026-10-01T12:00:00"}, [])
            self.assertIsNone(stale[0]["balance"])
        self.assertEqual(len(rows), 2)  # display points never become deals
        for period in ("today", "yesterday", "week", "lastweek", "month", "lastmonth", "all"):
            data = await (await self.call("GET", "/api/accounts/123/report?period="+period)).json()
            self.assertTrue(data["timeline"], period)
            self.assertEqual(sum(p["value"] for p in data["timeline"]), sum(p["value"] for p in data["chart"]))
        data = await (await self.call("GET", "/api/overview/report?period=week")).json()
        self.assertTrue(data["timeline"])

    async def test_projects_validation_and_decimal_totals(self):
        payload = {"name": "Valid", "currency": "USD", "rate_percent": 2.5,
                   "period": "month", "multi": True, "accounts": [{"amount": .1}, {"amount": .2}]}
        created = await (await self.call("POST", "/api/projects", json=payload)).json()
        self.assertEqual(created["total"], .3)
        self.assertEqual(created["expected_income"], .0075)
        for amount in (0, -1, True, "1", 1e13, float("nan"), float("inf"), .001):
            response = await self.call("POST", "/api/projects", json={**payload, "accounts": [{"amount": amount}]})
            self.assertEqual(response.status, 400, (amount, await response.text()))
        for changes in ({"name": " "}, {"name": 1}, {"name": "x" * 97}, {"currency": "EUR"}, {"currency": []},
                        {"period": "year"}, {"period": []}, {"multi": "true"}, {"accounts": []},
                        {"multi": False}, {"rate_percent": -1}, {"rate_percent": True},
                        {"rate_percent": "2.5"}, {"rate_percent": 1001}, {"rate_percent": float("nan")},
                        {"rate_percent": float("inf")}, {"rate_percent": .00001}):
            response = await self.call("POST", "/api/projects", json={**payload, **changes})
            self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(len((await (await self.call("GET", "/api/projects")).json())["projects"]), 1)

    async def test_bootstrap_converts_supported_currencies_to_usd(self):
        accounts.add({**self.acc, "login":456, "name":"RUB", "strategy":"RUB",
                      "currency":"RUB", "multiplier":1})
        accounts.add({**self.acc, "login":789, "name":"BYN", "strategy":"BYN",
                      "currency":"BYN", "multiplier":1})
        store.save_state(self.tdb, 456, 100, 100, "RUB", "Demo", 100)
        store.save_state(self.tdb, 789, 10, 10, "BYN", "Demo", 10)
        totals = {123: {"cur":"USD", "now":50, "pnl":0, "month_net":0, "today_net":0, "kept":0,
                        "last_trade_day":"2026-10-02", "last_trade_net":5},
                  456: {"cur":"RUB", "now":100, "pnl":0, "month_net":0, "today_net":0, "kept":0,
                        "last_trade_day":"2026-10-01", "last_trade_net":1000},
                  789: {"cur":"BYN", "now":10, "pnl":0, "month_net":0, "today_net":0, "kept":0,
                        "last_trade_day":"2026-09-30", "last_trade_net":4}}
        rates = {"USD":2.0, "RUB":0.02, "BYN":1.0}
        with patch.object(miniapp.logic, "account_totals", side_effect=lambda acc: totals[acc["login"]]), \
             patch.object(miniapp, "fx_snapshot", new=AsyncMock(return_value=SNAP(rates))):
            data = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertAlmostEqual(data["totals"]["USD"]["capital"], 56)
        self.assertEqual(set(data["totals"]), {"USD"})
        self.assertEqual(data["fx"]["source"], "MYFIN · НБРБ")
        self.assertFalse(data["fx"]["stale"])
        self.assertEqual(data["totals"]["USD"]["trading_day"], "2026-10-02")
        self.assertEqual(data["totals"]["USD"]["trading_day_net"], 5)
        totals[123]["last_trade_day"], totals[123]["last_trade_net"] = "2026-10-01", 5
        totals[456]["last_trade_day"], totals[456]["last_trade_net"] = "2026-09-30", 1000
        totals[789]["last_trade_day"], totals[789]["last_trade_net"] = "2026-10-01", 4
        with patch.object(miniapp.logic, "account_totals", side_effect=lambda acc: totals[acc["login"]]), \
             patch.object(miniapp, "fx_snapshot", new=AsyncMock(return_value=SNAP(rates))):
            fallback = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual(fallback["totals"]["USD"]["trading_day"], "2026-10-01")
        self.assertEqual(fallback["totals"]["USD"]["trading_day_net"], 7)

    async def test_formatted_media_broadcast_and_duplicate_request(self):
        partner.kv_set(self.db, "guest:2", "1")
        calls = []

        class Session:
            def __init__(self, **kwargs): pass
            async def close(self): pass

        class Sender:
            def __init__(self, *args, **kwargs): pass
            async def send_photo(self, recipient, media, **kwargs):
                calls.append(("photo", recipient, kwargs.get("caption"), Path(media.path).exists()))
            async def send_message(self, recipient, text, **kwargs):
                calls.append(("message", recipient, text))

        def form(request_id):
            data = FormData()
            data.add_field("target", "2")
            data.add_field("text", "<b>Новости</b> " + "Т" * 1100)
            data.add_field("request_id", request_id)
            data.add_field("media", io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"x" * 100),
                           filename="news.png", content_type="image/png")
            return data

        with patch.object(miniapp.logic, "AiohttpSession", Session), \
                patch.object(miniapp.logic, "Bot", Sender), \
                patch.object(miniapp.logic, "works", return_value=True):
            response = await self.call("POST", "/api/broadcast", data=form("broadcast-test-1"))
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["sent"], 1)
            self.assertEqual(calls[0], ("photo", "2", None, True))
            self.assertEqual(calls[1][0:2], ("message", "2"))
            repeat = await self.call("POST", "/api/broadcast", data=form("broadcast-test-1"))
            self.assertEqual(repeat.status, 200)
            self.assertEqual((await repeat.json())["sent"], 1)
            self.assertEqual(len(calls), 2)

    async def test_short_photo_caption_is_delivered_and_saved_in_inbox(self):
        partner.kv_set(self.db, "guest:2", "1")
        sent = []

        class Session:
            def __init__(self, **kwargs): pass
            async def close(self): pass

        class Sender:
            def __init__(self, *args, **kwargs): pass
            async def send_photo(self, recipient, media, **kwargs):
                sent.append((recipient, kwargs.get("caption")))

        form = FormData()
        form.add_field("target", "2")
        form.add_field("text", "<b>Привет</b> с картинкой")
        form.add_field("request_id", "broadcast-short-photo")
        form.add_field("media", io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"x" * 100),
                       filename="news.png", content_type="image/png")
        with patch.object(miniapp.logic, "AiohttpSession", Session), \
                patch.object(miniapp.logic, "Bot", Sender), \
                patch.object(miniapp.logic, "works", return_value=True):
            response = await self.call("POST", "/api/broadcast", data=form)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(sent, [("2", "<b>Привет</b> с картинкой")])
        inbox = await (await self.call("GET", "/api/notifications", uid=2)).json()
        self.assertEqual(inbox["unread"], 1)
        self.assertEqual(inbox["items"][0]["body"], "Привет с картинкой")

    async def test_blocked_recipient_is_reported_as_unreachable_not_as_pending_retry(self):
        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest:3", "1")
        partner.kv_set(self.db, "guest_name:3", "Заблокировавший")
        sent = []

        class Session:
            def __init__(self, **kwargs): pass
            async def close(self): pass

        class Sender:
            def __init__(self, *args, **kwargs): pass
            async def send_message(self, recipient, text, **kwargs):
                if recipient == "3":
                    raise TelegramForbiddenError(method=SendMessage(chat_id=3, text=text),
                                                 message="Forbidden: bot was blocked by the user")
                sent.append(recipient)

        def form(request_id):
            data = FormData()
            data.add_field("target", "all")
            data.add_field("text", "Привет")
            data.add_field("request_id", request_id)
            return data

        with patch.object(miniapp.logic, "AiohttpSession", Session), \
                patch.object(miniapp.logic, "Bot", Sender), \
                patch.object(miniapp.logic, "works", return_value=True):
            response = await self.call("POST", "/api/broadcast", data=form("blocked-1"))
            self.assertEqual(response.status, 200, await response.text())
            result = await response.json()
            self.assertEqual((result["sent"], result["failed"]), (1, 0), "блокировка — не «ожидает повтора»")
            self.assertEqual(result["unreachable"], [{"id": "3", "name": "Заблокировавший"}])
            # повтор той же рассылки не шлёт заново ни доставленному, ни недоступному
            again = await (await self.call("POST", "/api/broadcast", data=form("blocked-1"))).json()
            self.assertEqual(again, result)
            self.assertEqual(sent, ["2"])

    async def test_broadcast_limit_counts_visible_text_not_formatting_tags(self):
        partner.kv_set(self.db, "guest:2", "1")
        body = "<b>" + "а" * 2000 + "</b>" + "<i>б</i>" * 1500           # в сыром виде заметно больше 4096
        self.assertGreater(len(body), 4096)

        class Session:
            def __init__(self, **kwargs): pass
            async def close(self): pass

        class Sender:
            def __init__(self, *args, **kwargs): pass
            async def send_message(self, recipient, text, **kwargs): pass

        def form(text, request_id):
            data = FormData()
            data.add_field("target", "2")
            data.add_field("text", text)
            data.add_field("request_id", request_id)
            return data

        with patch.object(miniapp.logic, "AiohttpSession", Session), \
                patch.object(miniapp.logic, "Bot", Sender), \
                patch.object(miniapp.logic, "works", return_value=True):
            ok = await self.call("POST", "/api/broadcast", data=form(body, "limit-ok"))
            self.assertEqual(ok.status, 200, await ok.text())
            too_long = await self.call("POST", "/api/broadcast", data=form("а" * 4097, "limit-bad"))
            self.assertEqual(too_long.status, 400)

    async def test_broadcast_button_always_opens_the_mini_app(self):
        partner.kv_set(self.db, "guest:2", "1")
        sent = []

        class Session:
            def __init__(self, **kwargs): pass
            async def close(self): pass

        class Sender:
            def __init__(self, *args, **kwargs): pass
            async def send_message(self, recipient, text, **kwargs):
                sent.append(kwargs.get("reply_markup"))
            async def send_photo(self, recipient, media, **kwargs):
                sent.append(kwargs.get("reply_markup"))

        def form(request_id, button, photo=False):
            data = FormData()
            data.add_field("target", "2")
            data.add_field("text", "Новости")
            data.add_field("request_id", request_id)
            data.add_field("button_text", button)
            if photo:
                data.add_field("media", io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"x" * 100),
                               filename="news.png", content_type="image/png")
            return data

        with patch.dict(os.environ, {"MINI_APP_URL": "https://example.test/tagmarkets/app/"}), \
                patch.object(miniapp.logic, "AiohttpSession", Session), \
                patch.object(miniapp.logic, "Bot", Sender), \
                patch.object(miniapp.logic, "works", return_value=True):
            response = await self.call("POST", "/api/broadcast", data=form("btn-1", "Смотреть отчёт"))
            self.assertEqual(response.status, 200, await response.text())
            button = sent[0].inline_keyboard[0][0]
            self.assertEqual(button.text, "Смотреть отчёт")
            self.assertEqual(button.web_app.url, "https://example.test/tagmarkets/app/")
            # короткий текст в подписи к фото: кнопка под фото, одно сообщение
            response = await self.call("POST", "/api/broadcast", data=form("btn-2", "Открыть", photo=True))
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1].inline_keyboard[0][0].text, "Открыть")
            # без названия — без кнопки; длинное название не принимается
            await self.call("POST", "/api/broadcast", data=form("btn-3", ""))
            self.assertIsNone(sent[2])
            too_long = await self.call("POST", "/api/broadcast", data=form("btn-4", "x" * 41))
            self.assertEqual(too_long.status, 400)

    async def test_guest_earnings_count_only_the_guests_own_accounts(self):
        import bot
        guest_accounts = [
            {"owner": 5, "name": "own", "login": 501, "strategy": "OWN"},
            {"owner": 5, "name": "shared", "login": 123, "strategy": "SONIC", "shared_by": "1"},
            {"owner": 5, "name": "inviter", "login": 456, "strategy": "NEO"}]
        seen = []
        with patch.object(bot.accounts, "load", return_value=guest_accounts),                 patch.object(bot, "connect", side_effect=lambda a: seen.append(a["login"]) or False):
            self.assertEqual(bot._guest_period_summary(self.db, "5", exclude_logins=frozenset({456})), "")
        self.assertEqual(seen, [501], "в заработок гостя входят только его собственные счета")

    async def test_broadcast_checks_telegram_before_claiming_request(self):
        partner.kv_set(self.db, "guest:2", "1")
        data = FormData()
        data.add_field("target", "2")
        data.add_field("text", "Проверка")
        data.add_field("request_id", "broadcast-offline")
        with patch.object(miniapp.logic, "works", return_value=False):
            response = await self.call("POST", "/api/broadcast", data=data)
        self.assertEqual(response.status, 503)
        self.assertIsNone(partner.kv_get(self.db, "mini_broadcast:broadcast-offline"))

    async def test_broadcast_retry_skips_delivered_media_and_recipient(self):
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest:3", "1")
        calls = []
        fail_once = True

        class Session:
            def __init__(self, **kwargs): pass
            async def close(self): pass

        class Sender:
            def __init__(self, *args, **kwargs): pass
            async def send_photo(self, recipient, media, **kwargs):
                calls.append(("photo", recipient))
            async def send_message(self, recipient, body, **kwargs):
                nonlocal fail_once
                calls.append(("message", recipient))
                if recipient == "3" and fail_once:
                    fail_once = False
                    raise RuntimeError("temporary proxy failure")

        def form():
            data = FormData()
            data.add_field("target", "all")
            data.add_field("text", "Т" * 1100)
            data.add_field("request_id", "broadcast-retry")
            # Some mobile WebViews omit Content-Type; the signature is sufficient.
            data.add_field("media", io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"x" * 100),
                           filename="news.png", content_type="application/octet-stream")
            return data

        with patch.object(miniapp.logic, "AiohttpSession", Session), \
                patch.object(miniapp.logic, "Bot", Sender), \
                patch.object(miniapp.logic, "works", return_value=True):
            first = await self.call("POST", "/api/broadcast", data=form())
            self.assertEqual(await first.json(), {"sent": 1, "failed": 1, "unreachable": []})
            retry = await self.call("POST", "/api/broadcast", data=form())
        self.assertEqual(await retry.json(), {"sent": 2, "failed": 0, "unreachable": []})
        self.assertEqual(calls.count(("photo", "2")), 1)
        self.assertEqual(calls.count(("photo", "3")), 1)
        self.assertEqual(calls.count(("message", "2")), 1)
        self.assertEqual(calls.count(("message", "3")), 2)

    async def test_notifications_are_private_deduplicated_and_readable(self):
        self.assertTrue(partner.record_notification(self.db, 1, "trade:123:1", "trades", "SONIC", "+12 $"))
        self.assertFalse(partner.record_notification(self.db, 1, "trade:123:1", "trades", "SONIC", "+12 $"))
        partner.record_notification(self.db, 2, "trade:456:1", "trades", "OTHER", "+99 $")
        own = await (await self.call("GET", "/api/notifications", uid=1)).json()
        self.assertEqual(own["unread"], 1)
        self.assertEqual([i["title"] for i in own["items"]], ["SONIC"])
        foreign = partner.notifications_for(self.db, 2)["items"][0]["id"]
        r = await self.call("POST", "/api/notifications", uid=1,
                            json={"action":"read","ids":[foreign]})
        self.assertEqual((await r.json())["unread"], 1)
        own_id = own["items"][0]["id"]
        r = await self.call("POST", "/api/notifications", uid=1,
                            json={"action":"read","ids":[own_id]})
        self.assertEqual((await r.json())["unread"], 0)
        self.assertEqual(partner.notifications_for(self.db, 2)["unread"], 1)

    async def test_oversize_photo_is_rejected_before_any_send(self):
        partner.kv_set(self.db, "guest:2", "1")
        form = FormData()
        form.add_field("target", "2")
        form.add_field("text", "Картинка")
        form.add_field("request_id", "broadcast-large-photo")
        form.add_field("media", io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"x" * (10 * 1024 * 1024)),
                       filename="large.png", content_type="image/png")
        response = await self.call("POST", "/api/broadcast", data=form)
        self.assertEqual(response.status, 400)
        self.assertIn("Фото до 10 МБ", (await response.json())["error"])
        self.assertIsNone(partner.kv_get(self.db, "mini_broadcast:broadcast-large-photo"))

    async def test_approximate_wallet_is_not_exposed_as_balance(self):
        data = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertNotIn("wallets", data)
        response = await self.call("POST", "/api/actions",
                                   json={"action":"wallet_reset","cabinet":"CU1"})
        self.assertEqual(response.status, 403)

    async def test_no_auth_no_demo_backdoor(self):
        for path in ("/api/bootstrap", "/api/bootstrap?preview=1", "/api/accounts/123/report"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 401)

    async def test_bootstrap_excludes_password_and_other_users(self):
        response = await self.call("GET", "/api/bootstrap")
        self.assertEqual(response.status, 200, await response.text())
        data = await response.json()
        self.assertEqual(data["totals"]["USD"]["capital"], 100)
        self.assertNotIn("never-in-api", json.dumps(data))
        self.assertNotIn("password", json.dumps(data))
        other = await self.call("GET", "/api/bootstrap", uid=2)
        self.assertEqual((await other.json())["accounts"], [])
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_new_account_submission_is_saved_and_visible_to_owner(self):
        payload = {"name": "NEO", "login": 987654321, "password": "investor-secret",
                   "cabinet": "CU987"}
        response = await asyncio.wait_for(
            self.call("POST", "/api/accounts", uid=2, json=payload), timeout=3)
        self.assertEqual(response.status, 201, await response.text())
        saved = accounts.load(2)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["login"], payload["login"])
        self.assertEqual(saved[0]["password"], payload["password"])
        self.assertEqual(saved[0]["holder"], "")
        self.assertNotIn(payload["password"], Path(accounts.PATH).read_text(encoding="utf-8"))
        own = await (await self.call("GET", "/api/bootstrap", uid=2)).json()
        self.assertEqual([a["login"] for a in own["accounts"]], [payload["login"]])
        other = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertNotIn(payload["login"], [a["login"] for a in other["accounts"]])
        second = await self.call("POST", "/api/accounts", uid=2,
                                 json={"name": "SONIC", "login": 987654322,
                                       "password": "second-secret", "cabinet": "CU987"})
        self.assertEqual(second.status, 201, await second.text())
        self.assertEqual({a["cabinet"] for a in accounts.load(2)}, {"CU987"})
        duplicate_in_same_cabinet = await self.call("POST", "/api/accounts", uid=2,
            json={"name": "NEO", "login": 987654323,
                  "password": "third-secret", "cabinet": "CU987"})
        self.assertEqual(duplicate_in_same_cabinet.status, 400)
        same_name_other_cabinet = await self.call("POST", "/api/accounts", uid=2,
            json={"name": "NEO", "login": 987654324,
                  "password": "fourth-secret", "cabinet": "CU988"})
        self.assertEqual(same_name_other_cabinet.status, 201,
                         await same_name_other_cabinet.text())
        neo_accounts = [a for a in accounts.load(2) if a["strategy"] == "NEO"]
        self.assertEqual(len(neo_accounts), 2)
        self.assertEqual({a["cabinet"] for a in neo_accounts}, {"CU987", "CU988"})
        self.assertEqual(len({a["name"] for a in neo_accounts}), 2)
        rename_other_cabinet = await self.call("PATCH", "/api/accounts/987654324", uid=2,
            json={"name": "SONIC"})
        self.assertEqual(rename_other_cabinet.status, 200, await rename_other_cabinet.text())
        self.assertEqual({(a["login"], a["cabinet"], a["strategy"])
                          for a in accounts.load(2) if a["strategy"] == "SONIC"},
                         {(987654322, "CU987", "SONIC"), (987654324, "CU988", "SONIC")})
        rename_back = await self.call("PATCH", "/api/accounts/987654324", uid=2,
            json={"name": "NEO"})
        self.assertEqual(rename_back.status, 200, await rename_back.text())
        rename_same_cabinet = await self.call("PATCH", "/api/accounts/987654322", uid=2,
            json={"name": "NEO"})
        self.assertEqual(rename_same_cabinet.status, 400)
        self.assertEqual(next(a for a in accounts.load(2) if a["login"] == 987654322)["strategy"], "SONIC")
        removed = await self.call("DELETE", "/api/accounts/987654321", uid=2)
        self.assertEqual(removed.status, 200)
        self.assertEqual([a["login"] for a in accounts.load(2) if a["strategy"] == "NEO"],
                         [987654324])

    async def test_invited_user_onboarding_steps_follow_order(self):
        partner.kv_set(self.db, "guest_by:2", "1")
        initial = await (await self.call("GET", "/api/bootstrap", uid=2)).json()
        self.assertTrue(initial["onboarding"]["needed"])
        self.assertEqual(initial["onboarding"]["registration_url"],
                         partner.kv_get(self.db, "partner_link:1"))
        premature = await self.call("POST", "/api/onboarding", uid=2,
                                    json={"step": "verified", "done": True})
        self.assertEqual(premature.status, 409)
        for step in ("registered", "verified", "broker_account"):
            response = await self.call("POST", "/api/onboarding", uid=2,
                                       json={"step": step, "done": True})
            self.assertEqual(response.status, 200, await response.text())
            self.assertTrue((await response.json())["progress"][step])

    async def test_mt5_password_encrypted_at_rest_and_legacy_migration(self):
        path = Path(accounts.PATH)
        self.assertNotIn("never-in-api", path.read_text(encoding="utf-8"))
        self.assertEqual(accounts.load(1)[0]["password"], "never-in-api")
        path.write_text(json.dumps([self.acc]), encoding="utf-8")
        self.assertTrue(accounts.migrate_passwords())
        self.assertNotIn("never-in-api", path.read_text(encoding="utf-8"))
        self.assertEqual(accounts.load(1)[0]["password"], "never-in-api")

    async def test_cross_user_and_privilege_checks(self):
        for method,path,body in [("GET","/api/accounts/123/report",None),
                                  ("PATCH","/api/accounts/123",{"enabled":False}),
                                  ("DELETE","/api/accounts/123",None),
                                  ("GET","/api/admin",None),
                                  ("POST","/api/actions",{"action":"restart","login":123}),
                                  ("POST","/api/guests/1",{"action":"share","logins":[123]})]:
            r = await self.call(method,path,uid=2,json=body)
            self.assertIn(r.status,(403,404),await r.text())
        # ссылка не несёт счетов: без своей партнёрской ссылки её и не выдают
        r = await self.call("POST","/api/invites",uid=2,json={"logins":[123]})
        self.assertEqual(r.status,428)

    async def test_revoked_user_cannot_reuse_valid_telegram_session(self):
        partner.kv_set(self.db, "left:1", "1")
        r = await self.call("GET", "/api/bootstrap")
        self.assertEqual(r.status, 403)

    async def test_preferences_sync_and_invalid_values(self):
        r = await self.call("PATCH", "/api/accounts/123", json={"enabled":False,"notify":{"trades":False}})
        self.assertEqual(r.status,200)
        self.assertFalse(accounts.load(1)[0]["enabled"])
        self.assertFalse(accounts.notifies(accounts.load(1)[0], "trades"))
        for body in ({"base":"NaN"},{"enabled":"false"},{"owner":"2"},{"notify":{"trades":"false"}}):
            r = await self.call("PATCH", "/api/accounts/123", json=body)
            self.assertEqual(r.status,400)

    async def test_guessing_existing_account_does_not_grant_access(self):
        r = await self.call("POST", "/api/accounts",uid=2,
                            json={"name":"stolen","login":123,"password":"wrong","server":"Demo"})
        self.assertEqual(r.status,409)
        self.assertEqual(accounts.load(2),[])

    async def test_report_and_pagination(self):
        now = trades.clock()
        deals = [{"ticket":i,"time":now,"symbol":"XAUUSD","side":"buy","net":1,
                  "profit":1,"swap":0,"commission":0,"volume":0.1,"is_closing":True,
                  "is_opening":False,"is_balance":False} for i in range(1,61)]
        store.save_deals(self.tdb,123,deals)
        r = await self.call("GET","/api/accounts/123/report?period=month")
        self.assertEqual(r.status,200,await r.text())
        data = await r.json()
        self.assertEqual(len(data["deals"]),50)
        self.assertTrue(data["has_more"])
        self.assertEqual(data["summary"]["count"],60)
        self.assertAlmostEqual(data["summary"]["net_income"],42)
        self.assertAlmostEqual(data["deals"][0]["pct_capital"], 0.7179)
        r = await self.call("GET","/api/accounts/123/report?period=month&offset=50")
        self.assertEqual(len((await r.json())["deals"]),10)

    async def test_small_trade_uses_larger_matching_account_for_percentage(self):
        now = trades.clock().replace(microsecond=0) - timedelta(minutes=5)

        def close(ticket, when, net):
            return {"ticket": ticket, "time": when, "symbol": "XAUUSD.f", "side": "buy",
                    "volume": 0.1, "price": 2500.0, "net": net, "profit": net,
                    "swap": 0, "commission": 0, "is_closing": True}

        loss_time, unmatched_time = now + timedelta(minutes=1), now + timedelta(minutes=2)
        zero_time = now + timedelta(minutes=3)
        store.save_deals(self.tdb, 123, [
            close(1, now, 0.01), close(2, loss_time, -0.01), close(3, unmatched_time, 0.01)])
        for login, owner, base in [(124, "1", 500), (125, "1", 1000), (126, "2", 2000), (127, "1", 0)]:
            accounts.add({**self.acc, "name": str(login), "strategy": str(login),
                          "login": login, "owner": owner, "base": base})
            store.save_state(self.tdb, login, base * 24, base * 24, "USD", "Demo")

        store.save_deals(self.tdb, 124, [close(11, now, 0.5), close(12, loss_time, -0.5)])
        store.save_deals(self.tdb, 125, [
            close(21, now + timedelta(seconds=1), 2),
            close(22, loss_time, -3), close(23, loss_time, -6),
            {"ticket": 24, "time": unmatched_time + timedelta(minutes=1), "is_balance": True,
             "net": 2400, "comment": "Deposit"},
        ])
        store.save_deals(self.tdb, 126, [
            {**close(31, now, 20), "side": "sell"},
            {**close(32, unmatched_time, 20), "price": 2510},
            close(33, zero_time, -8),
        ])
        store.save_deals(self.tdb, 127, [close(41, zero_time, 0)])

        # Счёт 125 выигрывает по капиталу на момент сделки, до пополнения в 100.
        response = await self.call("GET", "/api/accounts/123/report?period=all")
        self.assertEqual(response.status, 200, await response.text())
        data = await response.json()
        deals = {row["ticket"]: row for row in data["deals"]}
        self.assertAlmostEqual(deals[1]["pct_capital"], 2 * 0.7 / 900 * 100, places=4)
        self.assertAlmostEqual(deals[1]["net_income"], 0.007)
        # Два закрытия на счёте 125 неоднозначны, поэтому берём счёт 124.
        self.assertAlmostEqual(deals[2]["pct_capital"], -0.07)
        self.assertAlmostEqual(deals[3]["pct_capital"], 0.007, places=4)

        acc = accounts.load(1)[0]
        trades.use(acc)
        rows = trades.since_ticket(0)
        notice, _, feed = trades.fmt_account_event(acc, rows[0], "USD")
        self.assertIn("<b>+0.01$</b>  <i>+0.156%</i>", notice)
        self.assertIn("+0.156%", feed)
        self.assertEqual(trades.account().login, 123)

        response = await self.call("GET", "/api/accounts/127/report?period=all")
        self.assertEqual(response.status, 200, await response.text())
        zero_deal, = (await response.json())["deals"]
        self.assertEqual(zero_deal["net_income"], 0)
        self.assertAlmostEqual(zero_deal["pct_capital"], -0.28)

        empty_account = next(acc for acc in accounts.load(1) if acc["login"] == 127)
        trades.use(empty_account)
        zero_row, = trades.since_ticket(0)
        notice, title, _ = trades.fmt_account_event(empty_account, zero_row, "USD")
        self.assertIn("Сделка в минус", notice)
        self.assertIn("Сделка в минус", title)
        self.assertIn("<b>+0.00$</b>  <i>-0.28%</i>", notice)

    async def test_weekly_dynamics_uses_matching_returns_instead_of_tiny_capital(self):
        week = bot.period("week")[1]
        lastweek = bot.period("lastweek")[1]
        accounts.add({**self.acc, "login": 124, "owner": "2", "base": 1000})
        store.save_state(self.tdb, 124, 24000, 24000, "USD", "Demo")
        store.save_state(self.tdb, 123, 0, 0, "USD", "Demo")

        def close(ticket, when, net):
            return {"ticket": ticket, "time": when, "symbol": "XAUUSD", "side": "buy",
                    "price": 2500, "volume": 0.1, "net": net, "profit": net, "swap": 0,
                    "commission": 0, "is_closing": True}

        store.save_deals(self.tdb, 123, [
            close(1, lastweek, 0.07), close(2, week, 0.01),
            {"ticket": 3, "time": week + timedelta(seconds=5), "is_balance": True,
             "net": -4.8, "comment": "Withdraw"},
        ])
        store.save_deals(self.tdb, 124, [close(10, lastweek, 20), close(11, week, 30)])
        for period, expected in (("week", 2.1), ("lastweek", 1.4)):
            response = await self.call("GET", f"/api/accounts/123/report?period={period}")
            self.assertEqual(response.status, 200, await response.text())
            data = await response.json()
            self.assertAlmostEqual(data["summary"]["pct_capital"], expected)
            self.assertAlmostEqual(data["insights"][period]["pct_capital"], expected)
            self.assertAlmostEqual(next(iter(data["day_totals"].values()))["pct_capital"], expected)
            self.assertAlmostEqual(data["deals"][0]["pct_capital"], expected)

        response = await self.call("GET", f"/api/accounts/123/report?period=custom&from={week:%Y-%m-%d}&to={week:%Y-%m-%d}")
        custom = await response.json()
        self.assertAlmostEqual(custom["summary"]["pct_capital"], 2.1)
        self.assertIn("+2.1%", custom["report"])
        response = await self.call("GET", "/api/accounts/123/report?period=all")
        report = await response.json()
        expected = 3.5 if week.month == lastweek.month else 3.5294
        self.assertAlmostEqual(report["summary"]["pct_capital"], expected, places=3)
        totals = bot.account_totals(accounts.load(1)[0])
        self.assertAlmostEqual(totals["roi"], expected)
        month_start = bot.period("month")[1]
        expected_month = (3.5 if lastweek >= month_start else 2.1) if week >= month_start else 0.0
        self.assertAlmostEqual(totals["month_pct"], expected_month)
        self.assertAlmostEqual(bot.month_growth(123, trades.since_ticket(0)), expected)

        # Сделка на счёте < $1 без точного совпадения по времени берёт самый точный дневной процент донора (1.4%).
        store.save_deals(self.tdb, 123, [close(4, lastweek + timedelta(hours=1), 0.07)])
        response = await self.call("GET", "/api/accounts/123/report?period=lastweek")
        self.assertAlmostEqual((await response.json())["summary"]["pct_capital"], 1.4)
        self.assertAlmostEqual(bot.account_totals(accounts.load(1)[0])["roi"], expected, places=3)
        # Если же на этот день вообще нет донора — процент честно скрыт (None).
        unbacked_day = lastweek + timedelta(days=1)
        store.save_deals(self.tdb, 123, [close(5, unbacked_day, 0.07)])
        response = await self.call("GET", "/api/accounts/123/report?period=lastweek")
        self.assertIsNone((await response.json())["summary"]["pct_capital"])
        self.assertIsNone(bot.account_totals(accounts.load(1)[0])["roi"])

    async def test_trade_insights_separate_current_and_previous_week(self):
        previous = miniapp.logic.period("lastweek")[1] + timedelta(days=1)
        current = trades.clock()  # часы брокера, как и period() — иначе тест плывёт у границы недели
        deals = [{"ticket": index, "time": moment, "symbol": "XAUUSD", "side": "buy",
                  "net": amount, "profit": amount, "swap": 0, "commission": 0,
                  "volume": .1, "is_closing": True, "is_opening": False,
                  "is_balance": False}
                 for index, moment, amount in ((1, previous, 10), (2, current, 20))]
        store.save_deals(self.tdb, 123, deals)
        response = await self.call("GET", "/api/accounts/123/report?period=all")
        self.assertEqual(response.status, 200, await response.text())
        data = await response.json()
        self.assertEqual(data["insights"]["week"]["count"], 1)
        self.assertEqual(data["insights"]["lastweek"]["count"], 1)
        self.assertEqual(data["insights"]["all"]["count"], 2)
        self.assertEqual(data["day_totals"][current.date().isoformat()]["count"], 1)

    async def test_overview_report_combines_accounts_and_excludes_demo(self):
        accounts.add({**self.acc, "login": 456, "name": "NEO", "strategy": "NEO"})
        accounts.add({**self.acc, "login": 789, "name": "Demo", "strategy": "Demo", "demo": True})
        store.save_state(self.tdb, 456, 4800, 4800, "USD", "Demo", 200)
        store.save_state(self.tdb, 789, 240000, 240000, "USD", "Demo", 10000)
        now = trades.clock()
        for login, amount in ((123, 10), (456, 20), (789, 1000)):
            store.save_deals(self.tdb, login, [{"ticket": login, "time": now,
                "symbol": "XAUUSD", "side": "buy", "net": amount, "profit": amount,
                "swap": 0, "commission": 0, "volume": .1, "is_closing": True,
                "is_opening": False, "is_balance": False}])
        r = await self.call("GET", "/api/overview/report?period=month&currency=USD")
        self.assertEqual(r.status, 200, await r.text())
        data = await r.json()
        self.assertEqual(data["accounts"], 2)
        self.assertEqual(data["summary"]["count"], 2)
        self.assertAlmostEqual(data["summary"]["net_income"], 21)
        self.assertAlmostEqual(sum(point["value"] for point in data["chart"]), 21)
        home = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertAlmostEqual(home["totals"]["USD"]["today"], 21)
        self.assertEqual(home["totals"]["USD"]["trading_day"], now.date().isoformat())
        self.assertAlmostEqual(home["totals"]["USD"]["trading_day_net"], 21)
        self.assertAlmostEqual(data["summary"]["pct_capital"],
                               round(21 / home["totals"]["USD"]["capital"] * 100, 3))

    def test_project_rate_is_converted_to_percent_per_day(self):
        # день — как есть; неделя — 7 календарных дней; месяц — дней в календарном месяце (как в fractional_periods)
        self.assertEqual(projects.daily_rate_percent(2, "day"), 2)
        self.assertAlmostEqual(projects.daily_rate_percent(7, "week"), 1)
        self.assertAlmostEqual(projects.daily_rate_percent(30, "month", date(2026, 9, 10)), 1)
        self.assertAlmostEqual(projects.daily_rate_percent(31, "month", date(2026, 10, 4)), 1)
        self.assertAlmostEqual(projects.daily_rate_percent(28, "month", date(2026, 2, 1)), 1)
        self.assertEqual(projects.period_days("week"), 7)
        weekly = projects.save(self.db, "1", {"name": "Weekly", "currency": "USD", "rate_percent": 7,
                                              "period": "week", "multi": False, "accounts": [{"amount": 1000}]})
        self.assertAlmostEqual(weekly["daily_rate_percent"], 1)
        self.assertAlmostEqual(weekly["daily_income"], weekly["expected_income"] / 7)
        self.assertAlmostEqual(weekly["accounts"][0]["daily_rate_percent"], 1)

    def test_tag_forecast_uses_percent_returns_over_trading_days_only(self):
        # пятница 2026-10-02: день, неделя (5 будней), месяц и выходные считаются по будням
        friday = date(2026, 10, 2)
        self.assertEqual(projects.weekdays_between(friday, date(2026, 10, 3)), 0)
        self.assertEqual(projects.weekdays_between(friday, date(2026, 10, 5)), 1)
        self.assertEqual(projects.weekdays_between(friday, date(2026, 10, 9)), 5)
        self.assertEqual(projects.weekdays_between(friday, friday), 0)
        history = [{"day": f"2026-09-{day:02d}", "net": 10 * (1 + day % 2), "base": 1000 + day * 10}
                   for day in range(1, 26)]
        result = projects.tag_forecast(history, friday, date(2026, 10, 16))
        expected = sum(d["net"] / d["base"] for d in history) / len(history)
        self.assertTrue(result["sufficient"])
        self.assertEqual(result["days_used"], 25)
        self.assertAlmostEqual(result["average_daily_return"], expected)
        self.assertEqual(result["trading_days"]["week"], 5)
        self.assertEqual(result["trading_days"]["selected"], 10)
        self.assertAlmostEqual(result["multipliers"]["selected"], (1 + expected) ** 10)
        self.assertAlmostEqual(result["multipliers"]["day"], (1 + expected) ** 0)  # завтра — суббота

    def test_tag_forecast_window_threshold_negative_and_zero_average(self):
        friday = date(2026, 10, 2)
        few = [{"day": f"2026-09-{d:02d}", "net": 5, "base": 100} for d in range(1, 5)]
        short = projects.tag_forecast(few, friday, date(2026, 10, 9))
        self.assertFalse(short["sufficient"])
        self.assertEqual(short["days_used"], 4)
        self.assertIsNone(short["average_daily_return"])
        self.assertEqual(short["multipliers"], {k: None for k in ("day", "week", "month", "selected")})
        # дни без капитала на начало в выборку не входят и нулями не подменяются
        broken = few + [{"day": "2026-09-10", "net": 5, "base": 0}]
        self.assertEqual(projects.tag_forecast(broken, friday, friday)["days_used"], 4)
        # берутся последние 30 торговых дней
        long = [{"day": f"2026-08-{d:02d}", "net": 1, "base": 100} for d in range(1, 29)] + \
               [{"day": f"2026-09-{d:02d}", "net": -1, "base": 100} for d in range(1, 11)]
        window = projects.tag_forecast(long, friday, date(2026, 10, 9))
        self.assertEqual((window["days_used"], window["from"]), (30, "2026-08-09"))
        losing = [{"day": f"2026-09-{d:02d}", "net": -2, "base": 100} for d in range(1, 8)]
        down = projects.tag_forecast(losing, friday, date(2026, 10, 9))
        self.assertAlmostEqual(down["multipliers"]["week"], 0.98 ** 5)
        self.assertLess(down["multipliers"]["week"], 1)
        flat = [{"day": f"2026-09-{d:02d}", "net": 0, "base": 100} for d in range(1, 8)]
        self.assertEqual(projects.tag_forecast(flat, friday, date(2026, 10, 9))["multipliers"]["week"], 1)

    async def test_tagmarket_forecast_endpoint_averages_own_account_returns(self):
        accounts.add({**self.acc, "login": 789, "name": "Demo", "strategy": "Demo", "demo": True})
        store.save_state(self.tdb, 789, 240000, 240000, "USD", "Demo", 10000)
        today = trades.clock().date()
        target = (projects.today() + timedelta(days=14)).isoformat()
        await_path = "/api/tagmarket/forecast?until=" + target
        early = await (await self.call("GET", await_path)).json()
        self.assertFalse(early["sufficient"])
        self.assertEqual(early["days_used"], 0)
        results = (10, 20, 30, 10, 20, 30)
        for index, amount in enumerate(results, start=1):
            when = datetime.combine(today - timedelta(days=index), datetime.min.time()).replace(hour=12)
            for login, value in ((123, amount), (789, 1000)):    # демо-счёт в расчёт не входит
                store.save_deals(self.tdb, login, [{"ticket": index * 1000 + login, "time": when,
                    "symbol": "XAUUSD", "side": "buy", "net": value, "profit": value,
                    "swap": 0, "commission": 0, "volume": .1, "is_closing": True,
                    "is_opening": False, "is_balance": False}])
        r = await self.call("GET", await_path)
        self.assertEqual(r.status, 200, await r.text())
        data = await r.json()
        self.assertTrue(data["sufficient"])
        self.assertEqual(data["days_used"], 6)
        trades.use(accounts.load(1)[0])     # капитал уже учитывает прибыль этих сделок
        returns = [trades.net_of_fee(trades.mine(v)) / trades.capital() for v in results]
        self.assertAlmostEqual(data["average_daily_return"], sum(returns) / 6)
        self.assertAlmostEqual(data["multipliers"]["selected"],
                               (1 + sum(returns) / 6) ** data["trading_days"]["selected"])
        # чужой пользователь без своих счетов: истории нет
        other = await (await self.call("GET", await_path, uid=2)).json()
        self.assertFalse(other["sufficient"])
        for bad in ("", "?until=garbage", "?until=2000-01-01"):
            self.assertEqual((await self.call("GET", "/api/tagmarket/forecast" + bad)).status, 400)

    async def test_shared_account_counts_like_own_and_says_who_issued_it(self):
        # выданный счёт у гостя выглядит как свой: в итогах, обзоре и без онбординга
        partner.kv_set(self.app[push.DB_KEY], "user_name:1", "Иван Петров")
        accounts.share([123], 1, 2)
        home = await (await self.call("GET", "/api/bootstrap", uid=2)).json()
        observed = next(a for a in home["accounts"] if a["login"] == 123)
        self.assertTrue(observed["shared"])
        self.assertEqual(observed["shared_by_name"], "Иван Петров")
        self.assertRegex(observed["shared_at"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(home["totals"]["USD"]["balance"], observed["totals"]["now"])
        self.assertFalse(home["onboarding"]["needed"])
        report = await self.call("GET", "/api/overview/report?period=all&currency=USD", uid=2)
        self.assertEqual(report.status, 200, await report.text())
        self.assertEqual((await report.json())["accounts"], 1)

    async def test_shared_account_balance_uses_inviter_current_capital_settings(self):
        accounts.share([123], 1, 2)
        # Shared rows are snapshots. A later owner override must still drive
        # the read-only balance shown to the guest.
        accounts.update("SONIC", 1, base=150)
        home = await (await self.call("GET", "/api/bootstrap", uid=2)).json()
        observed = next(a for a in home["accounts"] if a["login"] == 123)
        self.assertTrue(observed["shared"])
        self.assertEqual(observed["totals"]["now"], 150)

    async def test_week_report_survives_archived_month_at_its_start(self):
        # понедельник этой недели может лежать в уже свёрнутом (архивном) месяце —
        # report_archive не должен ронять весь отчёт 422, а просто не учитывать
        # архивный месяц, если он не укладывается в запрошенный период целиком
        today = trades.clock().date()
        month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        self.tdb.execute("INSERT INTO months (login, month, trades, gross, platform, wins, losses, growth) "
                         "VALUES (123, ?, 3, 30, -9, 2, 1, 1.0)", (month,))
        self.tdb.commit()
        r = await self.call("GET", "/api/accounts/123/report?period=week")
        self.assertEqual(r.status, 200, await r.text())
        r = await self.call("GET", "/api/overview/report?period=week&currency=USD")
        self.assertEqual(r.status, 200, await r.text())

    async def test_price_chart_returns_candles_and_trade_markers(self):
        # полдень сегодняшних суток, а не «сейчас»: период today отрезает всё
        # до полуночи, и получасом после неё свечи «30 минут назад» попадали
        # во вчера — тест падал, а с ним и выкладка с откатом (deploy_miniapp
        # гоняет набор с check=True). Тот же дефект, что findings.md №9
        now = trades.clock().replace(hour=12, minute=0, second=0, microsecond=0)
        store.save_candles(self.tdb, [
            {"time": (now - timedelta(minutes=30)).isoformat(), "open": 2400, "high": 2405, "low": 2398, "close": 2402},
            {"time": (now - timedelta(minutes=15)).isoformat(), "open": 2402, "high": 2410, "low": 2401, "close": 2408},
        ])
        # у брокера тикеры с суффиксом (XAUUSD.f) — сопоставление идёт по
        # базовому имени, иначе маркеры сделок пропадают с графика
        store.save_deals(self.tdb, 123, [
            {"ticket": 801, "time": now - timedelta(minutes=20), "symbol": "XAUUSD.f", "side": "buy",
             "price": 2403.5, "net": 0, "profit": 0, "swap": 0, "commission": 0, "volume": 0.1,
             "is_closing": False, "is_opening": True, "is_balance": False},
            {"ticket": 802, "time": now - timedelta(minutes=5), "symbol": "XAUUSD.f", "side": "buy",
             "price": 2407.2, "net": 12, "profit": 12, "swap": 0, "commission": 0, "volume": 0.1,
             "is_closing": True, "is_opening": False, "is_balance": False},
            {"ticket": 803, "time": now - timedelta(minutes=5), "symbol": "EURUSD.f", "side": "buy",
             "price": 1.1, "net": 3, "profit": 3, "swap": 0, "commission": 0, "volume": 0.1,
             "is_closing": True, "is_opening": False, "is_balance": False},
        ])
        r = await self.call("GET", "/api/accounts/123/candles?period=today")
        self.assertEqual(r.status, 200, await r.text())
        data = await r.json()
        self.assertEqual(data["symbol"], trades.CHART_SYMBOL)
        self.assertEqual(len(data["candles"]), 2)
        self.assertEqual(data["candles"][0]["close"], 2402)
        # только сделки золота и только вход/выход — EURUSD и баланс отсеяны
        self.assertEqual({m["kind"] for m in data["trades"]}, {"in", "out"})
        self.assertEqual(len(data["trades"]), 2)

    async def test_price_chart_hides_candles_older_than_retention(self):
        now = trades.clock()
        store.save_candles(self.tdb, [
            {"time": (now - timedelta(days=store.CANDLE_KEEP_DAYS + 5)).isoformat(),
             "open": 1, "high": 1, "low": 1, "close": 1},
        ])
        r = await self.call("GET", "/api/accounts/123/candles?period=all")
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["candles"], [])

    async def test_all_time_report_accepts_nullable_archive_counts(self):
        self.tdb.execute("INSERT INTO months (login, month, trades, gross, platform, wins, losses, growth) "
                         "VALUES (123, '2026-07', 2, 10, NULL, NULL, NULL, 1.0)")
        self.tdb.commit()
        r = await self.call("GET", "/api/accounts/123/report?period=all")
        self.assertEqual(r.status, 200, await r.text())
        data = await r.json()
        self.assertEqual(data["summary"]["count"], 2)
        self.assertEqual(data["summary"]["wins"], 0)
        self.assertAlmostEqual(data["summary"]["net_income"], 7)
        r = await self.call("GET", "/api/overview/report?period=all&currency=USD")
        self.assertEqual(r.status, 200, await r.text())
        self.assertAlmostEqual((await r.json())["summary"]["net_income"], 7)

    async def test_month_percent_uses_capital_of_that_month(self):
        # прибыль заработана на капитале 100, потом капитал вывели почти в ноль:
        # процент месяца должен остаться к капиталу того месяца, а не делиться
        # на сегодняшний остаток и превращаться в тысячи процентов
        # growth NULL — как у старых свёрток на сервере (июнь 2026): процент
        # считается запасным путём, к капиталу на конец месяца. Август хранит
        # свой процент — он и должен показываться, как в ROI карточки
        self.tdb.execute("INSERT INTO months (login, month, trades, gross, platform, wins, losses, growth) "
                         "VALUES (123, '2026-07', 2, 10, 0, 2, 0, NULL)")
        self.tdb.execute("INSERT INTO months (login, month, trades, gross, platform, wins, losses, growth) "
                         "VALUES (123, '2026-08', 1, 5, 0, 1, 0, 4.25)")
        self.tdb.commit()
        store.save_deals(self.tdb, 123, [
            {"ticket": 90, "time": "2026-08-02T10:00:00", "is_balance": True, "is_closing": False,
             "is_opening": False, "net": -2376.0, "volume": 0, "comment": "Withdrawal"}])
        store.save_state(self.tdb, 123, 24, 24, "USD", "Demo", 100)
        data = await (await self.call("GET", "/api/accounts/123/report?period=all")).json()
        july = next(m for m in data["months"] if m["month"] == "2026-07")
        self.assertAlmostEqual(july["net"], 7)
        self.assertAlmostEqual(july["pct_capital"], 7.0, places=3)
        august = next(m for m in data["months"] if m["month"] == "2026-08")
        self.assertAlmostEqual(august["pct_capital"], 4.25, places=3)

    async def test_card_and_dynamics_month_percent_agree(self):
        # пополнение посреди месяца: сделка до него заработана на меньшем
        # капитале. Карточка «Этот месяц» и «Динамика» за месяц раньше считали
        # по-разному (сделка к капиталу её момента против суммы к сегодняшнему)
        now = trades.clock()
        first = now.replace(day=1, hour=10, minute=0, second=0, microsecond=0)
        store.save_deals(self.tdb, 123, [
            {"ticket": 501, "time": first, "symbol": "XAUUSD", "side": "buy", "net": 48,
             "profit": 48, "swap": 0, "commission": 0, "volume": 0.1,
             "is_closing": True, "is_opening": False, "is_balance": False},
            {"ticket": 502, "time": first + timedelta(minutes=5), "is_balance": True,
             "is_closing": False, "is_opening": False, "net": 2400.0, "volume": 0,
             "comment": "Deposit"},
            {"ticket": 503, "time": first + timedelta(minutes=10), "symbol": "XAUUSD", "side": "buy",
             "net": 48, "profit": 48, "swap": 0, "commission": 0, "volume": 0.1,
             "is_closing": True, "is_opening": False, "is_balance": False}])
        store.save_state(self.tdb, 123, 4896, 4896, "USD", "Demo", 200)
        data = await (await self.call("GET", "/api/accounts/123/report?period=month")).json()
        acc = next(a for a in accounts.load(1) if int(a["login"]) == 123)
        card = bot.account_totals(acc)["month_pct"]
        self.assertAlmostEqual(data["summary"]["pct_capital"], card, places=2)
        self.assertAlmostEqual(data["insights"]["month"]["pct_capital"], card, places=2)

    async def test_invites_shared_accounts_and_revoke(self):
        partner.kv_set(self.db, "partner_link:1", "")
        denied = await self.call("POST", "/api/invites", json={"logins": [123]})
        self.assertEqual(denied.status, 428)
        self.assertEqual(miniapp.logic.invite_list(self.db, 1), [])
        partner.kv_set(self.db, "partner_link:1", "https://exfusion.ibportal.io/auth/register?e=test-link&a=1")
        r = await self.call("POST","/api/invites",json={})
        self.assertEqual(r.status,200)
        token = (await r.json())["url"].split("start=")[1]
        self.assertIsNotNone(miniapp.logic.invite_get(self.db,token))
        # ссылка одна и та же, сколько её ни запрашивай
        again = await self.call("POST","/api/invites",json={})
        self.assertEqual((await again.json())["url"].split("start=")[1], token)
        r = await self.call("DELETE","/api/invites/"+token,uid=2)
        self.assertEqual(r.status,404)
        # «обновить»: прежняя гаснет, вместо неё сразу новая
        renewed = await self.call("DELETE","/api/invites/"+token)
        fresh = (await renewed.json())["url"].split("start=")[1]
        self.assertNotEqual(fresh, token)
        self.assertIsNone(miniapp.logic.invite_get(self.db,token))
        self.assertIsNotNone(miniapp.logic.invite_get(self.db,fresh))
        accounts.share([123],1,2)
        accounts.share([123],1,2)
        self.assertEqual(len(accounts.load(2)),1)
        r = await self.call("POST","/api/actions",uid=2,json={"action":"restart","login":123})
        self.assertEqual(r.status,403)

    async def test_personal_link_survives_use_and_stale_cleanup(self):
        token = miniapp.logic.invite_personal(self.db, 1)
        inv = miniapp.logic.invite_get(self.db, token)
        self.assertTrue(inv["personal"])
        self.assertEqual(inv["logins"], [])
        # вошёл человек — ссылка та же и действует для следующего
        inv["uses"] = 5
        miniapp.logic.invite_save(self.db, token, inv)
        self.assertEqual(miniapp.logic.invite_check(self.db, 7, token, set())[0], "ok")
        self.assertEqual(miniapp.logic.invite_personal(self.db, 1), token)

    async def test_shared_demo_copies_are_hidden_and_purged(self):
        # общего демо-счёта больше нет: старые копии не видны нигде и удаляются из файла
        accounts.add({**self.acc, "login": 456, "name": "Demo", "strategy": "Demo", "demo": True})
        accounts.add({**self.acc, "owner": "2", "login": 456, "name": "Demo", "strategy": "Demo", "demo": True})
        self.assertEqual([a["login"] for a in accounts.load(1)], [123])
        home = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual([a["login"] for a in home["accounts"]], [123])
        self.assertEqual((await self.call("GET", "/api/accounts/456/report?period=all")).status, 404)
        self.assertEqual(accounts.purge_demo(), 2)
        self.assertFalse(any(a.get("demo") for a in accounts._read()))
        self.assertEqual(accounts.purge_demo(), 0)

    async def test_owner_can_open_own_accounts_to_a_guest_but_not_shared(self):
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest_by:2", "1")
        r = await self.call("POST", "/api/guests/2", json={"action": "share", "logins": [123]})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([a["login"] for a in accounts.load(2)], [123])
        self.assertEqual(accounts.load(2)[0].get("shared_by"), "1")
        # чужой гость и чужой счёт недоступны
        self.assertEqual((await self.call("POST", "/api/guests/2", uid=3,
                                          json={"action": "share", "logins": [123]})).status, 403)
        accounts.add({**self.acc, "owner": "3", "login": 999, "name": "Other", "strategy": "Other"})
        self.assertIn((await self.call("POST", "/api/guests/2", json={"action": "share", "logins": [999]})).status,
                      (403, 404))

    async def test_moves_hide_fee_rows_pair_reinvest_and_total_the_commission(self):
        store.save_deals(self.tdb, 123, [
            {"ticket": 1, "time": "2026-09-10T10:00:00", "is_balance": True, "is_closing": False,
             "is_opening": False, "net": 4800.0, "volume": 0, "comment": "Deposit"},
            {"ticket": 2, "time": "2026-09-11T00:00:00", "is_balance": True, "is_closing": False,
             "is_opening": False, "net": -15.0, "volume": 0, "comment": "PF Deduction"},
            {"ticket": 3, "time": "2026-09-12T12:00:00", "is_balance": True, "is_closing": False,
             "is_opening": False, "net": -6.0, "volume": 0, "comment": "Adjust-6.00"},
            {"ticket": 4, "time": "2026-09-12T12:00:00", "is_balance": True, "is_closing": False,
             "is_opening": False, "net": 144.0, "volume": 0, "comment": "Upgrade-144.00"},
            {"ticket": 5, "time": "2026-09-14T00:00:00", "is_balance": True, "is_closing": False,
             "is_opening": False, "net": -5.0, "volume": 0, "comment": "PF Deduction"},
        ])
        r = await self.call("GET", "/api/accounts/123/report?period=all&kind=moves")
        self.assertEqual(r.status, 200, await r.text())
        data = await r.json()
        kinds = {d["ticket"]: d["move"] for d in data["deals"]}
        self.assertEqual(kinds, {4: "reinvest", 1: "deposit"})
        self.assertEqual(data["commission_total"], 20.0)
        self.assertEqual(data["commission_count"], 2)
        reinvest = next(d for d in data["deals"] if d["ticket"] == 4)
        self.assertAlmostEqual(reinvest["capital_now"] - reinvest["capital_was"], 6.0)
        self.assertEqual(len(data["capital_series"]), 3)
        self.assertNotIn("PF Deduction", " ".join(str(d.get("comment")) for d in data["deals"]))

    async def test_reinvest_split_by_a_second_is_one_move(self):
        moment = trades.clock() - timedelta(days=1)
        balance = {"is_balance": True, "is_closing": False, "is_opening": False, "volume": 0}
        store.save_deals(self.tdb, 123, [
            {**balance, "ticket": 902, "time": moment.isoformat(), "net": -5.0, "comment": "Adjust-5.00"},
            {**balance, "ticket": 903, "time": (moment + timedelta(seconds=1)).isoformat(),
             "net": 120.0, "comment": "Upgrade-120.00"}])
        r = await self.call("GET", "/api/accounts/123/report?period=all&kind=moves")
        data = await r.json()
        self.assertEqual([(d["ticket"], d["move"]) for d in data["deals"]], [(903, "reinvest")])
        # итоги дня для движений не считаются: интерфейс их не показывает
        self.assertEqual(data["day_totals"], {})

    async def test_capital_steps_reach_every_page_and_match_capital_around(self):
        start = trades.clock() - timedelta(days=3)
        store.save_deals(self.tdb, 123, [
            {"ticket": 1000 + i, "time": (start + timedelta(minutes=i)).isoformat(), "is_balance": True,
             "is_closing": False, "is_opening": False, "volume": 0,
             "net": 240.0 if i % 3 else -48.0, "comment": "Deposit" if i % 3 else "Withdrawal"}
            for i in range(320)])
        r = await self.call("GET", "/api/accounts/123/report?period=all&kind=moves&offset=300")
        data = await r.json()
        self.assertEqual(len(data["deals"]), 20)
        self.assertTrue(all("capital_was" in d for d in data["deals"]), data["deals"][-1])
        self.assertEqual(len(data["capital_series"]), 321)
        trades.use(accounts.load(1)[0])
        moves = miniapp.moves_list(trades.fetch(datetime(2000, 1, 1), trades.clock() + timedelta(days=1)))
        steps = miniapp.capital_steps(moves)
        self.assertEqual(len(steps), 320)
        for row in moves[::41]:
            with self.subTest(ticket=row["ticket"]):
                was, became = trades.capital_around(row)
                self.assertAlmostEqual(steps[row["ticket"]][0], was, places=6)
                self.assertAlmostEqual(steps[row["ticket"]][1], became, places=6)

    async def test_status_command_counts_archived_months_like_the_report_head(self):
        self.tdb.execute("INSERT INTO months (login, month, trades, gross, platform, wins, losses) "
                         "VALUES (123, ?, 5, 100.0, 0, 4, 1)", (trades.REPORT_FROM.strftime("%Y-%m"),))
        self.tdb.commit()
        trades.use(accounts.load(1)[0])
        status = trades.fmt_status("USD")
        self.assertIn("Заработано <b>+70.00$</b>", status)
        self.assertIn("всего <b>+70.00", trades.fmt_head("USD"))

    async def test_strategy_balance_follows_profit_withdrawal_and_reinvest(self):
        """«На стратегии» = капитал + накопленный профит на момент операции: растёт после сделки,
        падает после вывода профита, не меняется при реинвесте."""
        trades.use(accounts.load(1)[0])
        base = trades.clock().replace(hour=9, minute=0, second=0, microsecond=0) - timedelta(days=1)

        def deal(ticket, minutes, net, comment="", closing=False, balance=False):
            return {"ticket": ticket, "time": (base + timedelta(minutes=minutes)).isoformat(), "is_balance": balance,
                    "is_closing": closing, "is_opening": False, "net": net, "volume": 0.1 if closing else 0,
                    "comment": comment, "symbol": "XAUUSD" if closing else "", "side": "BUY" if closing else "",
                    "position": ticket if closing else 0}

        store.save_deals(self.tdb, 123, [
            deal(1, 0, 2400.0, "Deposit", balance=True),
            deal(2, 10, 40.0, closing=True),
            deal(3, 20, -10.0, "Profit Withdrawal", balance=True),
            deal(4, 30, 20.0, closing=True)])
        store.save_state(self.tdb, 123, 2400.0 + 40.0 - 10.0 + 20.0, 2450.0, "USD", "Demo", 4)
        rows = {r["ticket"]: r for r in trades.fetch(datetime(2000, 1, 1), trades.clock() + timedelta(days=1))}
        first_trade = trades.strategy_around(rows[2])
        withdrawal = trades.strategy_around(rows[3])
        second_trade = trades.strategy_around(rows[4])
        self.assertGreater(first_trade["became"], first_trade["was"], "после сделки на стратегии больше")
        self.assertLess(withdrawal["became"], withdrawal["was"], "после вывода профита на стратегии меньше")
        self.assertAlmostEqual(withdrawal["cap_was"], withdrawal["cap_became"], msg="капитал при выводе профита не меняется")
        self.assertGreater(second_trade["became"], second_trade["was"])
        self.assertAlmostEqual(second_trade["became"], trades.capital() + trades.retained(), places=6,
                               msg="после последней операции — ровно то, что на стратегии сейчас")
        text, title, body = trades.fmt_account_event(accounts.load(1)[0], rows[3], "USD")
        self.assertIn("Баланс счёта: ", text)
        self.assertNotIn("профит 1", text)      # отдельной строки «капитал + профит» нет
        self.assertIn("Вывод профита", title)

    async def test_profit_withdrawal_settles_the_balance_for_the_next_trade(self):
        """Позавчера минус, вчера плюс, профит выведен целиком — осталось 1 999. Сегодняшняя
        сделка прибавляет к 1 999 ровно свой профит. Раньше доля брокера с уже выведенного
        профита ещё раз вычиталась из новой сделки: «1 999.00 → 2 009.40» при +15.42."""
        trades.use(accounts.load(1)[0])
        day = trades.clock().replace(hour=9, minute=0, second=0, microsecond=0)

        def deal(ticket, when, net, comment="", closing=False, balance=False):
            return {"ticket": ticket, "time": when.isoformat(), "is_balance": balance,
                    "is_closing": closing, "is_opening": False, "net": net, "volume": 0.1 if closing else 0,
                    "comment": comment, "symbol": "XAUUSD" if closing else "", "side": "SELL" if closing else "",
                    "position": ticket if closing else 0}

        store.save_deals(self.tdb, 123, [
            deal(1, day - timedelta(days=3), 1999.0, "Deposit", balance=True),
            deal(2, day - timedelta(days=2), -7.17, closing=True),              # позавчера минус
            deal(3, day - timedelta(days=1), 23.90, closing=True),              # вчера плюс, итог в плюсе
            deal(4, day - timedelta(days=1, minutes=-30), -16.73, "Profit Withdrawal", balance=True),
            deal(5, day, 22.03, closing=True)])                                 # сегодня плюс
        leverage = trades._multiplier or 1        # баланс = капитал × плечо + профит
        store.save_state(self.tdb, 123, 1999.0 * leverage + 22.03, 1999.0 * leverage + 22.03, "USD", "Demo", 5)
        rows = {r["ticket"]: r for r in trades.fetch(datetime(2000, 1, 1), trades.clock() + timedelta(days=1))}
        capital = trades.capital()
        self.assertAlmostEqual(capital, 1999.0, places=6)
        around = trades.strategy_around(rows[5])
        profit = trades.net_of_fee(trades.mine(22.03))
        self.assertAlmostEqual(around["was"], 1999.0, places=6, msg="после вывода профита на счёте ровно капитал")
        self.assertAlmostEqual(around["became"], 1999.0 + profit, places=6, msg="к 1 999 прибавляется только профит сделки")
        self.assertAlmostEqual(trades.capital() + trades.retained(), 1999.0 + profit, places=6,
                               msg="Mini App показывает тот же баланс")
        text = trades.fmt_notification(rows[5], "USD")
        self.assertIn("2 014.42", text.replace("\u202f", " ").replace("\xa0", " "), text)

    async def test_broker_comment_cannot_break_notification_markup(self):
        trades.use(accounts.load(1)[0])
        row = {"ticket": 7, "time": trades.clock(), "is_balance": True, "is_closing": False,
               "is_opening": False, "net": -3.0, "comment": "Fee <promo> & co", "symbol": "", "side": ""}
        text = trades.fmt_notification(row, "USD")
        self.assertIn("Fee &lt;promo&gt; &amp; co", text)

    async def test_site_deposits_are_listed_per_cabinet(self):
        partner.site_move_add(self.db, "CU1", "deposit", 250.0, "USD")
        partner.site_move_add(self.db, "CU2", "deposit", 999.0, "USD")
        store.save_deals(self.tdb, 123, [
            {"ticket": 1, "time": "2026-09-10T10:00:00", "is_balance": True, "is_closing": False,
             "is_opening": False, "net": 2400.0, "volume": 0, "comment": "Deposit"}])
        r = await self.call("GET", "/api/accounts/123/report?period=all&kind=moves")
        moves = (await r.json())["site_moves"]
        self.assertEqual([(m["kind"], m["amount"]) for m in moves], [("deposit", 250.0)])

    async def test_pf_deduction_is_not_shown_in_the_event_feed(self):
        partner.record_notification(self.db, 1, "trade:123:1", "withdrawals", "SONIC · Вывод",
                                    "Плата платформы\nPF Deduction")
        partner.record_notification(self.db, 1, "trade:123:2", "trades", "SONIC · Сделка", "+1.00 $")
        feed = partner.notifications_for(self.db, 1)
        self.assertEqual([i["title"] for i in feed["items"]], ["SONIC · Сделка"])
        self.assertEqual(feed["unread"], 1)

    async def test_revoking_guest_preserves_their_personal_accounts(self):
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest_by:2", "1")
        accounts.share([123], 1, 2)
        accounts.add({**self.acc, "owner":"2", "login":789, "name":"My account",
                      "strategy":"My account"})
        response = await self.call("POST", "/api/guests/2", json={"action":"revoke"})
        self.assertEqual(response.status, 200)
        self.assertEqual([a["login"] for a in accounts.load(2)], [789])
        self.assertIsNone(partner.kv_get(self.db, "guest_by:2"))
        self.assertEqual(partner.kv_get(self.db, "guest:2"), "1")
        self.assertEqual((await self.call("GET", "/api/bootstrap", uid=2)).status, 200)

    async def test_inviter_cannot_take_guest_owned_account_with_same_login(self):
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest_by:2", "1")
        accounts.add({**self.acc, "owner":"2", "name":"Independently added",
                      "password":"different-investor-password"})
        after_restart = web.Application()
        after_restart[push.DB_KEY] = self.db
        miniapp.setup(after_restart)
        self.assertIsNone(accounts.load(2)[0].get("shared_by"))
        response = await self.call("POST", "/api/guests/2", json={"action":"take", "login":123})
        self.assertEqual(response.status, 403)
        self.assertEqual(accounts.load(2)[0]["name"], "Independently added")

    async def test_ambiguous_legacy_copy_needs_review_before_revoke(self):
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest_by:2", "1")
        accounts.add({**self.acc, "owner":"2", "name":"Old copy"})
        after_restart = web.Application()
        after_restart[push.DB_KEY] = self.db
        miniapp.setup(after_restart)
        self.assertEqual(accounts.load(2)[0].get("shared_origin"), "inferred")
        response = await self.call("POST", "/api/guests/2", json={"action":"revoke"})
        self.assertEqual(response.status, 409)
        self.assertEqual(len(accounts.load(2)), 1)
        self.assertEqual(partner.kv_get(self.db, "guest_by:2"), "1")

    async def test_orphaned_inferred_copy_does_not_block_revoke(self):
        # Same ambiguous copy as above, but the owner has since deleted their
        # own side of the login — nothing left to confuse it with, so it
        # must not hold a guest with 0 visible accounts hostage forever.
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest_by:2", "1")
        accounts.add({**self.acc, "owner":"2", "name":"Old copy"})
        after_restart = web.Application()
        after_restart[push.DB_KEY] = self.db
        miniapp.setup(after_restart)
        self.assertEqual(accounts.load(2)[0].get("shared_origin"), "inferred")
        accounts.remove_login(self.acc["login"], 1)
        self.assertEqual(accounts.load(1), [])
        response = await self.call("POST", "/api/guests/2", json={"action":"revoke"})
        self.assertEqual(response.status, 200)
        self.assertEqual(accounts.load(2), [])
        self.assertIsNone(partner.kv_get(self.db, "guest_by:2"))

    async def test_fenced_sync_does_not_mutate_data(self):
        coordination.claim(self.db,"main","session-aaaaaaaaaaaaaaaa","primary")
        r = await self.client.post("/agent/sync",headers={"X-Token":"agent-test"},
                                   json={"login":123,"balance":0,"host":"reserve","session":"session-bbbbbbbbbbbbbbbb"})
        self.assertEqual(r.status,409)
        self.assertEqual(store.get_state(self.tdb,123)["balance"],2400)

    async def test_sync_from_different_server_does_not_mix_account_data(self):
        coordination.claim(self.db, "main", "session-aaaaaaaaaaaaaaaa", "primary")
        store.set_command(self.tdb, 123, "restart_terminal")
        command_id = store.get_command_id(self.tdb, 123)
        packet = {"login":123, "balance":2500, "equity":2500, "currency":"USD",
                  "server":"Other-Broker", "deals":[], "command_done":True,
                  "command_id":command_id, "host":"main",
                  "session":"session-aaaaaaaaaaaaaaaa"}
        response = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
                                          json=packet)
        self.assertEqual(response.status, 409, await response.text())
        self.assertEqual(store.get_state(self.tdb, 123)["balance"], 2400)
        self.assertEqual(store.get_state(self.tdb, 123)["server"], "Demo")
        self.assertEqual(store.last_ticket(self.tdb, 123), 0)
        self.assertEqual(store.get_command_id(self.tdb, 123), command_id)
        self.assertEqual(accounts.load(1)[0]["server"], "Demo")

    async def test_sync_rejects_entire_invalid_packet_without_acking_command(self):
        coordination.claim(self.db, "main", "session-aaaaaaaaaaaaaaaa", "primary")
        store.set_command(self.tdb, 123, "restart_terminal")
        command_id = store.get_command_id(self.tdb, 123)
        deal = {"ticket": 701, "time": "2026-09-17T09:00:00", "symbol": "XAUUSD",
                "side": "BUY", "volume": .1, "price": 3000, "profit": 12,
                "swap": 0, "commission": 0, "net": 12, "is_balance": False,
                "is_closing": True, "is_opening": False, "comment": ""}
        packet = {"login":123, "balance":2500, "equity":2500, "currency":"USD",
                  "server":"Demo", "capital_hist":100, "deals":[deal],
                  "command_done":True, "command_id":command_id,
                  "host":"main", "session":"session-aaaaaaaaaaaaaaaa"}
        for broken in ({**deal, "ticket":None}, {**deal, "ticket":702, "net":"NaN"},
                       {**deal, "ticket":702, "time":"bad"},
                       {**deal, "ticket":702, "is_closing":True, "is_opening":True}):
            r = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
                                       json={**packet, "deals":[deal, broken]})
            self.assertEqual(r.status, 400, await r.text())
            self.assertEqual(store.get_state(self.tdb,123)["balance"], 2400)
            self.assertEqual(store.last_ticket(self.tdb,123), 0)
            self.assertEqual(store.get_command(self.tdb,123), "restart_terminal")

        r = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"}, json=packet)
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["new"], 1)
        self.assertEqual(store.get_state(self.tdb,123)["balance"], 2500)
        self.assertEqual(store.last_ticket(self.tdb,123), 701)
        self.assertIsNone(store.get_command(self.tdb,123))

    async def test_retry_of_old_command_ack_does_not_clear_new_command(self):
        coordination.claim(self.db, "main", "session-aaaaaaaaaaaaaaaa", "primary")
        store.set_command(self.tdb, 123, "restart_terminal")
        old_id = store.get_command_id(self.tdb, 123)
        packet = {"login":123, "balance":2500, "equity":2500, "currency":"USD",
                  "server":"Demo", "deals":[], "command_done":True,
                  "command_id":old_id, "host":"main",
                  "session":"session-aaaaaaaaaaaaaaaa"}
        first = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
                                       json=packet)
        self.assertEqual(first.status, 200, await first.text())
        self.assertIsNone(store.get_command(self.tdb, 123))

        store.set_command(self.tdb, 123, "restart_terminal")
        new_id = store.get_command_id(self.tdb, 123)
        self.assertNotEqual(old_id, new_id)
        retry = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
                                       json=packet)
        self.assertEqual(retry.status, 200, await retry.text())
        self.assertEqual(store.get_command(self.tdb, 123), "restart_terminal")
        self.assertEqual(store.get_command_id(self.tdb, 123), new_id)

    async def test_command_done_without_id_does_not_clear_current_command(self):
        coordination.claim(self.db, "main", "session-aaaaaaaaaaaaaaaa", "primary")
        store.set_command(self.tdb, 123, "restart_terminal")
        command_id = store.get_command_id(self.tdb, 123)
        response = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
            json={"login":123, "balance":2500, "equity":2500, "currency":"USD",
                  "server":"Demo", "deals":[], "command_done":True,
                  "host":"main", "session":"session-aaaaaaaaaaaaaaaa"})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(store.get_command_id(self.tdb, 123), command_id)
        self.assertEqual(store.get_command(self.tdb, 123), "restart_terminal")

    async def test_sync_rolls_back_state_and_ack_if_database_insert_fails(self):
        coordination.claim(self.db, "main", "session-aaaaaaaaaaaaaaaa", "primary")
        store.set_command(self.tdb, 123, "restart_terminal")
        self.tdb.execute("CREATE TRIGGER reject_sync BEFORE INSERT ON deals "
                         "BEGIN SELECT RAISE(ABORT, 'test insert failure'); END")
        self.tdb.commit()
        deal = {"ticket":702,"time":"2026-09-17T09:00:00","symbol":"XAUUSD",
                "side":"BUY","volume":.1,"price":3000,"profit":12,"swap":0,
                "commission":0,"net":12,"is_balance":False,"is_closing":True,
                "is_opening":False,"comment":""}
        r = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
            json={"login":123,"balance":2600,"equity":2600,"currency":"USD",
                  "server":"Demo","deals":[deal],"command_done":True,
                  "host":"main","session":"session-aaaaaaaaaaaaaaaa"})
        self.assertEqual(r.status, 503)
        self.assertEqual(store.get_state(self.tdb,123)["balance"], 2400)
        self.assertEqual(store.last_ticket(self.tdb,123), 0)
        self.assertEqual(store.get_command(self.tdb,123), "restart_terminal")

    async def test_sync_rolls_back_when_account_file_write_fails(self):
        coordination.claim(self.db, "main", "session-aaaaaaaaaaaaaaaa", "primary")
        store.set_command(self.tdb, 123, "restart_terminal")
        command_id = store.get_command_id(self.tdb, 123)
        deal = {"ticket":702,"time":"2026-09-17T09:00:00","symbol":"XAUUSD",
                "side":"BUY","volume":.1,"price":3000,"profit":12,"swap":0,
                "commission":0,"net":12,"is_balance":False,"is_closing":True,
                "is_opening":False,"comment":""}
        packet = {"login":123,"balance":2600,"equity":2600,"currency":"USD",
                  "server":"Demo","holder":"Updated Holder","deals":[deal],
                  "command_done":True,"command_id":command_id,"host":"main",
                  "session":"session-aaaaaaaaaaaaaaaa"}
        with patch.object(accounts, "save", side_effect=OSError("disk full")):
            failed = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
                                            json=packet)
        self.assertEqual(failed.status, 503)
        self.assertEqual(store.get_state(self.tdb, 123)["balance"], 2400)
        self.assertEqual(store.last_ticket(self.tdb, 123), 0)
        self.assertEqual(store.get_command_id(self.tdb, 123), command_id)
        self.assertEqual(accounts.load(1)[0]["holder"], "Test")

        retried = await self.client.post("/agent/sync", headers={"X-Token":"agent-test"},
                                         json=packet)
        self.assertEqual(retried.status, 200, await retried.text())
        self.assertEqual(store.get_state(self.tdb, 123)["balance"], 2600)
        self.assertEqual(store.last_ticket(self.tdb, 123), 702)
        self.assertIsNone(store.get_command(self.tdb, 123))
        self.assertEqual(accounts.load(1)[0]["holder"], "Updated Holder")

    async def test_agent_candles_upserts_and_rejects_bad_rows(self):
        now = trades.clock()
        good = {"time": now.isoformat(), "open": 2400, "high": 2405, "low": 2398, "close": 2402}
        r = await self.client.post("/agent/candles", headers={"X-Token": "agent-test"},
                                   json={"candles": [good]})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["new"], 1)
        self.assertEqual(len(store.get_candles(self.tdb, now - timedelta(minutes=1), now + timedelta(minutes=1))), 1)
        # тот же бар с уточнённым close — обновляется на месте, не дублируется
        updated = {**good, "close": 2406}
        r = await self.client.post("/agent/candles", headers={"X-Token": "agent-test"},
                                   json={"candles": [updated]})
        self.assertEqual(r.status, 200, await r.text())
        rows = store.get_candles(self.tdb, now - timedelta(minutes=1), now + timedelta(minutes=1))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["close"], 2406)
        for bad in ({"candles": [{"time": "not-a-date", "open": 1, "high": 1, "low": 1, "close": 1}]},
                    {"candles": [{"time": now.isoformat(), "open": -1, "high": 1, "low": 1, "close": 1}]},
                    {"candles": "nope"}, {}):
            r = await self.client.post("/agent/candles", headers={"X-Token": "agent-test"}, json=bad)
            self.assertEqual(r.status, 400, await r.text())

    async def test_legacy_and_non_owner_agents_cannot_read_polling_work(self):
        coordination.claim(self.db,"main","session-aaaaaaaaaaaaaaaa","primary")
        r = await self.client.get("/agent/accounts",headers={"X-Token":"agent-test"})
        self.assertEqual(await r.json(),[])
        r = await self.client.get("/agent/accounts",headers={"X-Token":"agent-test",
            "X-Agent-Host":"main","X-Agent-Session":"session-aaaaaaaaaaaaaaaa"})
        self.assertEqual(len(await r.json()),1)

    async def test_role_change_cannot_override_elected_owner(self):
        coordination.claim(self.db,"main","session-aaaaaaaaaaaaaaaa","primary")
        partner.kv_set(self.db,"active_machine","main")
        for host, session in (("reserve",None),("main","old-session")):
            r = await self.client.post("/agent/role_change",headers={"X-Token":"agent-test"},
                json={"host":host,"session":session,"became":"active"})
            self.assertEqual(r.status,409)
            self.assertEqual(partner.kv_get(self.db,"active_machine"),"main")
        r = await self.client.post("/agent/role_change",headers={"X-Token":"agent-test"},
            json={"host":"main","session":"session-aaaaaaaaaaaaaaaa","became":"active"})
        self.assertEqual(r.status,200)

    async def test_owner_pause_stops_polling_even_with_enabled_guest_copy(self):
        # владелец решает, опрашивать ли физический логин — включённая
        # гостевая копия того же счёта не должна держать опрос вопреки паузе
        accounts.share([123],1,2)
        accounts.update("SONIC",1,enabled=False)
        r = await self.client.get("/agent/accounts",headers={"X-Token":"agent-test"})
        self.assertEqual(len(await r.json()),0)

    async def test_owner_controls_agent_machines_from_service_panel(self):
        partner.kv_set(self.db, "machine_seen:lancaster", trades.clock().isoformat())
        partner.kv_set(self.db, "machine_seen:laptop", trades.clock().isoformat())
        post = lambda body, uid=1: self.call("POST", "/api/admin/machine", uid=uid, json=body)  # noqa: E731
        r = await post({"host": "laptop", "action": "disable"})
        self.assertEqual(r.status, 200, await r.text())
        panel = {m["host"]: m for m in (await r.json())["machines"]}
        self.assertTrue(panel["laptop"]["disabled"])
        identity = {"host": "laptop", "session": "session-aaaaaaaaaaaaaaaa", "role": "standby"}
        headers = {"X-Token": "agent-test"}
        r = await self.client.post("/agent/claim", headers=headers, json=identity)
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["disabled"])
        r = await self.client.post("/agent/candles", headers=headers, json={**identity, "candles": []})
        self.assertEqual(r.status, 409)
        # выключенная машина не получает список счетов
        r = await self.client.get("/agent/accounts", headers={"X-Token": "agent-test", "X-Agent-Host": "laptop"})
        self.assertEqual(await r.json(), [])
        r = await post({"host": "laptop", "action": "primary"})
        data = await r.json()
        self.assertEqual(data["primary_host"], "laptop")
        panel = {m["host"]: m for m in data["machines"]}
        self.assertEqual((panel["laptop"]["role"], panel["lancaster"]["role"]), ("primary", "standby"))
        self.assertFalse(panel["laptop"]["disabled"])
        r = await self.client.post("/agent/claim", headers=headers, json=identity)
        self.assertTrue((await r.json())["granted"])
        r = await self.client.post("/agent/candles", headers=headers, json={**identity, "candles": []})
        self.assertEqual(r.status, 200)
        # release позволяет перезапущенному процессу забрать аренду сразу, не ожидая TTL
        r = await self.client.post("/agent/release", headers=headers, json={"host": "laptop", "session": identity["session"]})
        self.assertEqual(r.status, 200)
        r = await self.client.post("/agent/claim", headers=headers, json={**identity, "session": "session-bbbbbbbbbbbbbbbb"})
        self.assertTrue((await r.json())["granted"])
        # приоритетную выключить нельзя, чужая машина и мусор — ошибки, не-основатель — 403
        self.assertEqual((await post({"host": "laptop", "action": "disable"})).status, 400)
        self.assertEqual((await post({"host": "nope", "action": "enable"})).status, 404)
        self.assertEqual((await post({"host": "lancaster", "action": "boom"})).status, 400)
        self.assertEqual((await post({"host": "lancaster", "action": "enable"}, uid=2)).status, 403)

    async def test_legacy_tasks_reported_in_service_machines(self):
        headers = {"X-Token": "agent-test"}
        r = await self.client.post("/agent/heartbeat", headers=headers, json={
            "host": "lancaster", "role": "primary", "legacy_tasks": ["TagMarketsKeeper"],
        })
        self.assertEqual(r.status, 200)
        machines = {m["host"]: m for m in miniapp.machine_states(self.db, time.time())}
        self.assertEqual(machines["lancaster"]["legacy_tasks"], ["TagMarketsKeeper"])
        r = await self.client.post("/agent/heartbeat", headers=headers, json={
            "host": "lancaster", "role": "primary", "legacy_tasks": [],
        })
        self.assertEqual(r.status, 200)
        machines = {m["host"]: m for m in miniapp.machine_states(self.db, time.time())}
        self.assertEqual(machines["lancaster"]["legacy_tasks"], [])

    async def test_onboarding_later_is_remembered(self):
        # «Зарегистрируюсь позже» хранится на сервере — выбор не сбрасывается
        # на другом устройстве; «Продолжить» возвращает экран знакомства
        boot = await (await self.call("GET", "/api/bootstrap", uid=2)).json()
        self.assertTrue(boot["onboarding"]["needed"])
        self.assertFalse(boot["onboarding"]["later"])
        r = await self.call("POST", "/api/onboarding", uid=2, json={"step": "later", "done": True})
        self.assertEqual(r.status, 200, await r.text())
        boot = await (await self.call("GET", "/api/bootstrap", uid=2)).json()
        self.assertTrue(boot["onboarding"]["later"])
        await self.call("POST", "/api/onboarding", uid=2, json={"step": "later", "done": False})
        boot = await (await self.call("GET", "/api/bootstrap", uid=2)).json()
        self.assertFalse(boot["onboarding"]["later"])
        bad = await self.call("POST", "/api/onboarding", uid=2, json={"step": "later", "done": "yes"})
        self.assertEqual(bad.status, 400)

    async def test_faq_images_are_served_and_nothing_else(self):
        # картинки «Частых вопросов» отдаются, остальное из web/ — нет;
        # каждая есть и в поставке выкладки, иначе на сервере была бы 404
        import tools.deploy_miniapp as deploy
        for name in miniapp.FAQ_IMAGES:
            with self.subTest(name=name):
                r = await self.client.get("/app/" + name)
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["Content-Type"], "image/jpeg")
                self.assertIn("web/" + name, deploy.FILES)
        self.assertEqual((await self.client.get("/app/secret.jpg")).status, 404)

    async def test_release_journal_is_valid_served_and_shipped(self):
        import re
        import tools.deploy_miniapp as deploy
        r = await self.client.get("/app/releases.json")
        self.assertEqual(r.status, 200)
        entries = json.loads(await r.text())
        self.assertTrue(entries)
        versions = [e["v"] for e in entries]
        self.assertEqual(len(set(versions)), len(versions))
        self.assertEqual(versions, sorted(versions, reverse=True))        # новые сверху
        for e in entries:
            with self.subTest(v=e["v"]):
                self.assertRegex(e["v"], r"^\d{8}-\d+$")
                date.fromisoformat(e["date"])
                self.assertTrue(e["title"].strip())
                self.assertTrue(any(e.get(k) for k in ("added", "changed", "removed")))
                for k in ("added", "changed", "removed"):
                    self.assertIsInstance(e.get(k, []), list)
                    self.assertTrue(all(isinstance(i, str) and i.strip() for i in e.get(k, [])))
        # свежая запись соответствует номеру сборки в index.html
        index = await (await self.client.get("/app/")).text()
        build = re.search(r"app\.js\?v=(\d{8}-\d+)", index).group(1)
        self.assertEqual(entries[0]["v"], build)
        self.assertIn("web/releases.json", deploy.FILES)
        if os.name != "nt":
            import tools.rollback_miniapp as rollback
            self.assertIn("web/releases.json", rollback.OPTIONAL_FILES)

    async def test_theme_script_and_font_are_served_and_shipped(self):
        # тема до первой отрисовки (theme.js) и шрифт Inter: отдаются сервером и есть в поставке,
        # иначе после выкладки светлая тема мигала бы тёмной, а текст был бы системным шрифтом
        import tools.deploy_miniapp as deploy
        r = await self.client.get("/app/theme.js")
        self.assertEqual(r.status, 200)
        self.assertIn("tag-theme", await r.text())
        self.assertIn("web/theme.js", deploy.FILES)
        for name in miniapp.FONTS:
            with self.subTest(name=name):
                r = await self.client.get("/app/" + name)
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["Content-Type"], "font/woff2")
                self.assertIn("immutable", r.headers["Cache-Control"])
                self.assertIn("web/" + name, deploy.FILES)
        page = await (await self.client.get("/app/")).text()
        self.assertIn("theme.js", page)

    async def test_every_server_module_ships_with_the_deploy_and_rollback_lists(self):
        # выкладка принимает архив строго из FILES: модуль, который импортируется, но не перечислен,
        # ронял бы сервер на импорте после «успешной» выкладки
        import re
        import tools.deploy_miniapp as deploy
        root = Path(__file__).resolve().parents[1]
        shipped = {name for name in deploy.FILES if name.endswith(".py")}
        rollbackable = set()
        if os.name != "nt":
            import tools.rollback_miniapp as rollback
            rollbackable = set(rollback.FILES) | set(rollback.OPTIONAL_FILES)
        for name in ("webhook_server.py", "miniapp.py", "bot.py"):
            for module in re.findall(r"^(?:import|from)\s+(\w+)", (root / name).read_text(encoding="utf-8"), re.M):
                if (root / f"{module}.py").exists():
                    with self.subTest(module=module):
                        self.assertIn(f"{module}.py", shipped)
                        if os.name != "nt":
                            self.assertIn(f"{module}.py", rollbackable)
        for module in ("activity", "lists", "banks", "insights", "projects", "spend", "income", "goals", "friends", "backup", "devices", "live"):
            self.assertIn(f"{module}.py", shipped)

    async def test_guest_cannot_toggle_shared_account_polling(self):
        accounts.share([123],1,2)
        r = await self.call("PATCH", "/api/accounts/123", uid=2, json={"enabled": False})
        self.assertEqual(r.status, 403, await r.text())

    async def test_paused_account_stays_in_personal_capital(self):
        before = await (await self.call("GET", "/api/bootstrap")).json()
        accounts.update("SONIC", 1, enabled=False)
        after = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual(after["totals"], before["totals"])
        self.assertFalse(after["accounts"][0]["enabled"])

    async def test_invalid_patch_is_not_partially_applied(self):
        r = await self.call("PATCH","/api/accounts/123",json={"name":"Changed","base":"NaN"})
        self.assertEqual(r.status,400)
        self.assertEqual(accounts.load(1)[0]["name"],"SONIC")

    async def test_full_withdrawal_clears_invested_and_partial_keeps_remainder(self):
        base_at = (trades.clock() - timedelta(days=1)).isoformat()
        accounts.update("SONIC", 1, base=100, base_at=base_at)
        coordination.claim(self.db, "main", "session-aaaaaaaaaaaaaaaa", "primary")
        packet = {"login": 123, "balance": 1200, "equity": 1200, "currency": "USD",
                  "server": "Demo", "host": "main", "session": "session-aaaaaaaaaaaaaaaa",
                  "capital_hist": 100, "deals": []}
        row = {"ticket": 1, "time": trades.clock().isoformat(), "symbol": "", "side": "",
               "comment": "Capital Withdrawal", "volume": 0, "price": 0, "profit": -1200,
               "swap": 0, "commission": 0, "net": -1200, "is_balance": True,
               "is_closing": False, "is_opening": False}
        packet["deals"] = [row]
        response = await self.client.post("/agent/sync", headers={"X-Token": "agent-test"}, json=packet)
        self.assertEqual(response.status, 200, await response.text())
        data = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual(data["accounts"][0]["totals"]["now"], 50)
        self.assertEqual(accounts.load(1)[0]["base"], 100)
        packet.update(balance=0, equity=0, deals=[{**row, "ticket": 2}])
        response = await self.client.post("/agent/sync", headers={"X-Token": "agent-test"}, json=packet)
        self.assertEqual(response.status, 200, await response.text())
        self.assertIsNone(accounts.load(1)[0]["base"])
        self.assertIsNone(accounts.load(1)[0]["base_at"])
        data = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual(data["accounts"][0]["totals"]["now"], 0)
        self.assertEqual(data["totals"]["USD"]["capital"], 0)
        accounts.update("SONIC", 1, base=100, base_at=base_at)
        packet["deals"] = []
        response = await self.client.post("/agent/sync", headers={"X-Token": "agent-test"}, json=packet)
        self.assertEqual(response.status, 200, await response.text())
        self.assertIsNone(accounts.load(1)[0]["base"])
        accounts.update("SONIC", 1, base=100, base_at=trades.clock().isoformat())
        # Подтверждённый нулевой баланс не показывается старой ручной привязкой.
        data = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertEqual(data["accounts"][0]["totals"]["now"], 0)

    async def test_invested_override_changes_capital_and_can_be_reset(self):
        response = await self.call("PATCH", "/api/accounts/123", json={"base": 120})
        self.assertEqual(response.status, 200, await response.text())
        data = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertAlmostEqual(data["totals"]["USD"]["capital"], 120)
        response = await self.call("PATCH", "/api/accounts/123", json={"base": None})
        self.assertEqual(response.status, 200, await response.text())
        data = await (await self.call("GET", "/api/bootstrap")).json()
        self.assertAlmostEqual(data["totals"]["USD"]["capital"], 100)

    async def test_bot_cannot_claim_known_history_by_guessing_login(self):
        result = await miniapp.logic.finish_add(None, 2, 2, {"name":"Wrong","login":123,
            "password":"wrong","server":"Demo"})
        self.assertIn("приглашение",result)
        self.assertEqual(accounts.load(2),[])

    async def test_cabinet_report_authorization_and_content(self):
        r = await self.call("GET","/api/cabinets/CU1/report")
        self.assertEqual(r.status,200,await r.text())
        self.assertIn("report",await r.json())
        r = await self.call("GET","/api/cabinets/CU1/report",uid=2)
        self.assertEqual(r.status,404)

    async def test_agent_endpoints_answer_400_on_malformed_bodies(self):
        token = {"X-Token": "agent-test"}
        for path, body in (("/agent/heartbeat", "not json"), ("/agent/heartbeat", "[1, 2]"),
                           ("/agent/role_change", '"active"'), ("/agent/update_notify", "[]"),
                           ("/agent/update_report", "null")):
            with self.subTest(path=path, body=body):
                r = await self.client.post(path, headers={**token, "Content-Type": "application/json"},
                                           data=body)
                self.assertEqual(r.status, 400, await r.text())
        for body in ({"host": "h" * 129}, {"host": {"evil": 1}}):
            r = await self.client.post("/agent/heartbeat", headers=token, json=body)
            self.assertEqual(r.status, 400, await r.text())
        # коммит становится частью шаблона LIKE — «%» и «_» в нём недопустимы
        for commit in ("a%", "a_b", "", 7):
            r = await self.client.post("/agent/update_report", headers=token,
                                       json={"host": "reserve", "commit": commit})
            self.assertEqual(r.status, 400, await r.text())
        r = await self.client.get("/agent/machines_status?stale_after=abc", headers=token)
        self.assertEqual(r.status, 400)

    async def test_tokens_compare_safely_and_empty_setting_matches_nothing(self):
        for headers, query in (({"X-Token": "пароль".encode().decode("latin-1")}, ""),
                               ({}, "?token=%D0%BF%D0%B0%D1%80%D0%BE%D0%BB%D1%8C"), ({}, "")):
            r = await self.client.get("/agent/accounts" + query, headers=headers)
            self.assertEqual(r.status, 403, await r.text())
        r = await self.client.get("/hook/deposit?token=wrong&customer_no=CU9&amount=5")
        self.assertEqual(r.status, 403)
        r = await self.client.get("/hook/deposit?token=agent-test&customer_no=CU9&amount=5")
        self.assertEqual(r.status, 200, await r.text())
        with patch.object(webhook_server, "TOKEN", ""):
            r = await self.client.get("/agent/accounts?token=")
            self.assertEqual(r.status, 403)
            r = await self.client.get("/hook/deposit?customer_no=CU9&amount=5")
            self.assertEqual(r.status, 403)

    async def test_status_needs_token_and_survives_corrupt_heartbeat(self):
        r = await self.client.get("/status")
        self.assertEqual(r.status, 403)
        partner.kv_set(self.db, "bot_heartbeat", "not-a-date")
        r = await self.client.get("/status", headers={"X-Token": "agent-test"})
        self.assertEqual(r.status, 200, await r.text())
        data = await r.json()
        self.assertEqual(data["bot"], "остановлен")
        self.assertIsNone(data["bot_seconds_ago"])
        self.assertEqual(data["accounts"], 1)

    async def test_canary_counts_only_time_actually_lived_on_the_commit(self):
        now = webhook_server.utcnow()
        stamp = lambda ago: (now - timedelta(seconds=ago)).isoformat()
        commit = "abc123"
        # канарейка обновилась 4000 с назад, но замолчала через 100 с
        partner.kv_set(self.db, f"canary:reserve:{commit}", stamp(4000))
        partner.kv_set(self.db, "canary_latest_seen:reserve", stamp(3900))
        partner.kv_set(self.db, "machine_commit:reserve", commit)
        r = await self.client.get(f"/agent/update_status?commit={commit}", headers={"X-Token": "agent-test"})
        self.assertAlmostEqual((await r.json())["canary_age_seconds"], 100, delta=2)
        # живая канарейка — отчитывается до сих пор: засчитывается всё время
        partner.kv_set(self.db, "canary_latest_seen:reserve", stamp(0))
        self.assertAlmostEqual(webhook_server.canary_age(self.db, commit), 4000, delta=2)
        # откатилась на прежний код — больше не свидетель этого коммита
        partner.kv_set(self.db, "machine_commit:reserve", "0ld")
        self.assertIsNone(webhook_server.canary_age(self.db, commit))
        self.assertIsNone(webhook_server.canary_age(self.db, "a%"))
        # отчёт о коммите через API пишет обе отметки, по которым считается возраст
        r = await self.client.post("/agent/update_report", headers={"X-Token": "agent-test"},
                                   json={"host": "fresh", "commit": "fff"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertAlmostEqual(webhook_server.canary_age(self.db, "fff"), 0, delta=2)

    async def test_rollback_report_is_not_announced_as_update(self):
        sent = []

        async def capture(_app, text):
            sent.append(text)

        with patch.object(webhook_server, "notify", capture):
            r = await self.client.post("/agent/update_notify", headers={"X-Token": "agent-test"},
                                       json={"host": "pc<1>", "commit": "a" * 40, "rollback_from": "b" * 40})
            self.assertEqual(r.status, 200, await r.text())
            r = await self.client.post("/agent/update_notify", headers={"X-Token": "agent-test"},
                                       json={"host": "pc", "commit": "c" * 40})
            await asyncio.sleep(0)
        self.assertIn("откатил", sent[0])
        self.assertIn("pc&lt;1&gt;", sent[0])
        self.assertIn("bbbbbbbb", sent[0])
        self.assertIn("подтянул новый код", sent[1])

    async def test_account_logins_must_be_real_integers(self):
        for login in (True, 123.9, "12a", "١٢٣", [1], None, 0, -5, "0", 2**63):
            with self.subTest(login=login):
                r = await self.call("POST", "/api/accounts", json={"login": login, "name": "X",
                                                                    "password": "p", "cabinet": "CU5"})
                self.assertEqual(r.status, 400, await r.text())
        self.assertEqual([int(a["login"]) for a in accounts.load(1)], [123])
        r = await self.call("POST", "/api/accounts", json={"login": "555", "name": "NEO",
                                                            "password": "p", "cabinet": "CU5"})
        self.assertEqual(r.status, 201, await r.text())
        partner.kv_set(self.db, "guest_by:2", "1")
        partner.kv_set(self.db, "guest:2", "1")
        for logins in ("123", [True], [123.0], {"123": 1}):
            r = await self.call("POST", "/api/guests/2", json={"action": "share", "logins": logins})
            self.assertEqual(r.status, 400, await r.text())
        self.assertEqual(accounts.load(2), [])
        r = await self.call("POST", "/api/guests/2", json={"action": "share", "logins": [123, "123"]})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["added"], 1)

    async def test_non_object_json_is_a_client_error(self):
        partner.kv_set(self.db, "guest_by:2", "1")
        for method, path, body in (("PUT", "/api/profile/partner-link", []),
                                   ("POST", "/api/actions", "restart"),
                                   ("POST", "/api/guests/2", ["share"]),
                                   ("PATCH", "/api/accounts/123", ["name"]),
                                   ("POST", "/api/onboarding", ["registered"]),
                                   ("POST", "/api/accounts", [123])):
            with self.subTest(path=path):
                r = await self.call(method, path, json=body)
                self.assertEqual(r.status, 400, await r.text())

    async def test_one_broken_account_record_does_not_break_everyone(self):
        with self.assertRaises(ValueError):
            accounts.add({**self.acc, "login": 777, "name": "   ", "strategy": ""})
        # запись, испорченная вручную или старым кодом, пропускается, а не
        # роняет чтение счетов у всех пользователей
        with open(accounts.PATH, encoding="utf-8") as handle:
            raw = json.load(handle)
        raw.append({"owner": "5", "login": 778, "name": "", "password": "x", "server": "Demo"})
        with open(accounts.PATH, "w", encoding="utf-8") as handle:
            json.dump(raw, handle)
        with self.assertLogs("accounts", "ERROR"):
            self.assertEqual([int(a["login"]) for a in accounts.load()], [123])
        r = await self.call("GET", "/api/bootstrap")
        self.assertEqual(r.status, 200, await r.text())
        # мутации читают файл целиком — испорченную запись они не теряют
        accounts.update("SONIC", 1, enabled=False)
        with open(accounts.PATH, encoding="utf-8") as handle:
            self.assertEqual(len(json.load(handle)), 2)

    async def test_bot_keyboards_fit_telegram_callback_limit_with_long_names(self):
        logic = miniapp.logic
        accounts.add({**self.acc, "login": 1001, "name": "Константин Шаулюков · SONIC 2",
                      "strategy": "SONIC 2", "holder": "Константин Шаулюков", "cabinet": "CU228816"})
        partner.kv_set(self.db, "guest_by:2", "1")
        partner.kv_set(self.db, "guest:2", "1")
        accounts.share([1001], 1, 2)
        acc = next(a for a in accounts.load(1) if int(a["login"]) == 1001)
        self.assertEqual(len(acc["name"].encode()), 48)     # предел, до которого режется имя
        keyboards = {"account_menu": logic.account_menu(acc["name"], 1)[1],
                     "settings": logic.settings_menu(1, self.db)[1],
                     "cabinet_settings": logic.cabinet_settings(1, "CU228816", self.db)[1],
                     "dashboard": logic.dashboard(1)[1],
                     "cabinet_view": logic.cabinet_view(1, "CU228816", "lastweek")[1],
                     "account_view": logic.account_view(1, 1001, "lastmonth")[1],
                     "guest": logic.guest_view(self.db, 1, "2", expand_take=True)[1],
                     "invite": logic.invite_menu(1, [1001])[1]}
        keyboards.update({f"menu:{key}": logic.menu(key, acc["name"], 1) for key, _ in logic.PERIODS_FULL})
        for title, markup in keyboards.items():
            for row in markup.inline_keyboard:
                for button in row:
                    if button.callback_data:
                        with self.subTest(screen=title, data=button.callback_data):
                            self.assertLessEqual(len(button.callback_data.encode()), 64)
        # короткие коды переключателей и прежние полные названия понимаются одинаково
        for kind, code in logic.TOGGLE_CODES.items():
            self.assertEqual(logic.TOGGLE_KINDS.get(code, code), kind)
            self.assertEqual(logic.TOGGLE_KINDS.get(kind, kind), kind)

    async def test_new_cabinet_number_is_validated_like_in_the_bot(self):
        r = await self.call("POST", "/api/accounts", json={"login": 556, "name": "NEO", "password": "p",
                                                            "cabinet": "СU228816"})
        self.assertEqual(r.status, 400, await r.text())
        self.assertIn("латинские", (await r.json())["error"])
        r = await self.call("POST", "/api/accounts", json={"login": 556, "name": "NEO", "password": "p",
                                                            "cabinet": " cu 777 "})
        self.assertEqual(r.status, 201, await r.text())
        self.assertEqual(next(a["cabinet"] for a in accounts.load(1) if int(a["login"]) == 556), "CU777")
        # уже существующий кабинет владельца принимается как есть
        accounts.update("SONIC", 1, cabinet="old cab")
        r = await self.call("POST", "/api/accounts", json={"login": 557, "name": "GOLD", "password": "p",
                                                            "cabinet": "old cab"})
        self.assertEqual(r.status, 201, await r.text())

    async def test_partner_link_rejects_markup_and_spaces(self):
        base = "https://exfusion.ibportal.io/auth/register?e=link"
        for bad in (base + '&x="><img src=x onerror=alert(1)>', base + " x", base + "&x=`",
                    base + "\n&x=1", "https://exfusion.ibportal.io/auth/register",
                    "https://evil.example/auth/register?e=1"):
            with self.subTest(url=bad):
                r = await self.call("PUT", "/api/profile/partner-link", json={"url": bad})
                self.assertEqual(r.status, 400, await r.text())
        r = await self.call("PUT", "/api/profile/partner-link", json={"url": base + "&a=%D0%B1"})
        self.assertEqual(r.status, 200, await r.text())
        # уже сохранённое старым кодом значение с разметкой никуда не отдаётся
        partner.kv_set(self.db, "partner_link:7", base + '&x="><b>')
        self.assertEqual(miniapp.logic.partner_link(self.db, 7), "")

    async def test_password_prefixed_with_enc_v1_does_not_corrupt_accounts(self):
        secret = "enc:v1:user-chosen-secret-value"
        r = await self.call("POST", "/api/accounts", json={"login": 8899, "name": "GUARD", "password": secret})
        self.assertEqual(r.status, 201, await r.text())
        loaded = next(a for a in accounts.load(1) if int(a["login"]) == 8899)
        self.assertEqual(loaded["password"], secret)

    async def test_share_validates_logins_and_blocks_guest_reshare(self):
        for bad in ([True], [False], [-1], [0], [1.5], "123", 123):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    accounts.share(bad, 1, 2)
        self.assertEqual(accounts.share([123, "123"], 1, 2), ["SONIC"])
        self.assertEqual(accounts.share([123], 2, 3), [])
        self.assertEqual(accounts.load(3), [])

    async def test_registration_webhook_accepts_query_and_json_body(self):
        with patch.dict(os.environ, {"FOUNDER_ID": "1"}):
            # первый вызов инициализирует baseline unseen("lead"), второй — боевое событие в JSON POST
            r0 = await self.client.post("/hook/registration?token=agent-test",
                                        json={"customer_no": "CU100000", "name": "Seed", "country": "BY"})
            self.assertEqual(r0.status, 200, await r0.text())
            r = await self.client.post("/hook/registration?token=agent-test",
                                       json={"customer_no": "CU998877", "name": "Иван Петров", "country": "BY"})
            self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(partner.kv_get(self.db, "client_name:CU998877"), "Иван Петров")
        rows = self.db.execute("SELECT title FROM notifications WHERE kind='lead'").fetchall()
        self.assertTrue(any("Новая регистрация" in row[0] for row in rows), rows)

    async def test_user_reminders_target_owner_chat_escape_html_and_commit(self):
        today = spend.today()
        in_5_days = (today + timedelta(days=5)).isoformat()
        proj_today = projects.today()
        proj_started = (proj_today - timedelta(days=30)).isoformat()
        proj_end = (proj_today + timedelta(days=3)).isoformat()
        acc_today = trades.clock().date()
        acc_started = (acc_today - timedelta(days=30)).isoformat()
        acc_end = (acc_today + timedelta(days=3)).isoformat()

        spend.save(self.db, 2, {"title": "Sub <script>x</script>", "amount": 15, "currency": "USD",
                                "kind": "recurring", "period": "month", "category": "subs", "day": in_5_days})
        projects.save(self.db, 2, {"name": "Proj <b>bold</b>", "currency": "USD", "rate_percent": 5,
                                   "period": "month", "multi": False,
                                   "accounts": [{"amount": 500, "income_from": proj_started, "income_to": proj_end}]})
        accounts.add({"name": "Acc <i>tag</i>", "strategy": "Acc <i>tag</i>", "login": 7744,
                      "password": "pw", "server": "Demo", "owner": "2",
                      "term_start": acc_started, "term_end": acc_end})
        self.db.execute("DELETE FROM webhook_outbox")
        self.db.commit()

        spend.check_upcoming_reminders(self.db)
        self.assertFalse(self.db.in_transaction)
        projects.check_contract_terms(self.db)
        miniapp.check_account_terms(self.db)

        rows = partner.pending_webhook_deliveries(self.db, limit=10)
        self.assertEqual(len(rows), 3)
        for row in rows:
            item = json.loads(row["payload"])
            self.assertEqual(item.get("chat_id"), "2", item)
            self.assertNotIn("<script>", item["text"])
            self.assertNotIn("<b>bold</b>", item["text"])
            self.assertNotIn("<i>tag</i>", item["text"])

    async def test_custom_report_rejects_out_of_range_dates_and_case_insensitive_machine_disable(self):
        r1 = await self.call("GET", "/api/overview/report?period=custom&from=0001-01-01&to=2026-10-20")
        self.assertEqual(r1.status, 400)
        r2 = await self.call("GET", "/api/accounts/123/report?period=custom&from=0001-01-01&to=2026-10-20")
        self.assertEqual(r2.status, 400)
        coordination.set_disabled(self.db, "Laptop", True)
        self.assertTrue(coordination.is_disabled(self.db, "laptop"))
        self.assertTrue(coordination.is_disabled(self.db, "LAPTOP"))
        coordination.set_disabled(self.db, "LAPTOP", False)
        self.assertFalse(coordination.is_disabled(self.db, "Laptop"))

    async def test_guest_private_accounts_hide_balances_and_subguests(self):
        partner.kv_set(self.db, "guest:2", "1")
        partner.kv_set(self.db, "guest_by:2", "1")
        partner.kv_set(self.db, "guest:3", "1")
        partner.kv_set(self.db, "guest_by:3", "2")
        accounts.add({**self.acc, "owner": "2", "login": 2201, "name": "PRIV2", "strategy": "PRIV2"})
        accounts.add({**self.acc, "owner": "3", "login": 3301, "name": "SUB3", "strategy": "SUB3"})
        store.save_state(self.tdb, 2201, 5000, 5000, "USD", "Demo", 5000)
        store.save_state(self.tdb, 3301, 9000, 9000, "USD", "Demo", 9000)
        text, _ = miniapp.logic.guest_view(self.db, 1, "2")
        self.assertIn("PRIV2", text)
        self.assertIn("приватный", text)
        self.assertNotIn("5 000", text)
        self.assertNotIn("SUB3", text)
        partner.kv_set(self.db, "share_balance:2", "1")
        text_opt_in, _ = miniapp.logic.guest_view(self.db, 1, "2")
        self.assertNotIn("приватный", text_opt_in)
        self.assertNotIn("SUB3", text_opt_in)

    async def test_scoped_status_and_agent_tokens(self):
        with patch.dict(os.environ, {"STATUS_TOKEN": "stat-secret", "AGENT_TOKENS": "lancaster:lan-tok"}):
            self.assertTrue(webhook_server.token_matches("stat-secret", allow_status=True))
            self.assertFalse(webhook_server.token_matches("stat-secret", allow_status=False))
            self.assertTrue(webhook_server.token_matches("lan-tok", host="Lancaster"))
            self.assertFalse(webhook_server.token_matches("lan-tok", host="laptop"))

    async def test_tiny_account_falls_back_to_donor_day_and_month_percentage(self):
        # Крупный счёт стратегии SONIC ($1000) и крошечный счёт ($0.10), у которого
        # сделка закрылась на 30 секунд позже (не совпала по ±2с окну), а свёрнутый месяц 2026-11 имеет growth=None.
        big = {**self.acc, "owner": "1", "login": 9001, "name": "SONIC", "strategy": "SONIC", "server": "Demo", "cabinet": "CU-BIG"}
        tiny = {**self.acc, "owner": "2", "login": 9002, "name": "Sonic", "strategy": "Sonic", "server": "Demo", "cabinet": "CU-TINY"}
        accounts.add(big)
        accounts.add(tiny)
        store.save_state(self.tdb, 9001, 24000, 24000, "USD", "Demo", 1000)
        store.save_state(self.tdb, 9002, 2.4, 2.4, "USD", "Demo", 0.1)
        when = datetime(2026, 12, 20, 10, 0, 0)
        self.tdb.execute(
            "INSERT INTO deals(login,ticket,time,symbol,side,volume,price,profit,swap,commission,net,"
            "is_balance,is_closing,is_opening,comment) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (9001, 1, when.isoformat(), "XAUUSD.f", "BUY", 0.1, 2600.0, 10.0, 0, 0, 10.0, 0, 1, 0, ""),
        )
        self.tdb.execute(
            "INSERT INTO deals(login,ticket,time,symbol,side,volume,price,profit,swap,commission,net,"
            "is_balance,is_closing,is_opening,comment) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (9002, 2, (when + timedelta(seconds=30)).isoformat(), "XAUUSD.f", "BUY", 0.01, 2650.0, 0.001, 0, 0, 0.001, 0, 1, 0, ""),
        )
        self.tdb.execute(
            "INSERT OR REPLACE INTO months(login,month,trades,wins,gross,platform,growth) VALUES (?,?,?,?,?,?,?)",
            (9001, "2026-11", 10, 10, 160.0, 0.0, 16.5),
        )
        self.tdb.execute(
            "INSERT OR REPLACE INTO months(login,month,trades,wins,gross,platform,growth) VALUES (?,?,?,?,?,?,?)",
            (9002, "2026-11", 10, 10, 0.01, 0.0, None),
        )
        self.tdb.commit()

        trades.use(big)
        big_rows = trades.fetch(datetime(2026, 12, 1), datetime(2026, 12, 31))
        big_all = trades.fetch(datetime(2000, 1, 1), datetime(2026, 12, 31))
        expected_day_pct = trades.TradeReturns(big_all, current=trades.capital(), acc=big, cur="USD").period(big_rows)
        trades.use(tiny)
        tiny_rows = trades.fetch(datetime(2026, 12, 1), datetime(2026, 12, 31))
        tiny_all = trades.fetch(datetime(2000, 1, 1), datetime(2026, 12, 31))
        ret = trades.TradeReturns(tiny_all, current=trades.capital(), acc=tiny, cur="USD")
        self.assertAlmostEqual(ret.period(tiny_rows), expected_day_pct, places=6)
        archived = [m for m in trades.monthly(100) if not m.get("_live") and m["month"] == "2026-11"]
        expected_total = ((1 + 16.5 / 100) * (1 + expected_day_pct / 100) - 1) * 100
        self.assertAlmostEqual(ret.period(tiny_rows, archived), expected_total, places=6)

    async def test_trades_using_restores_previous_account_on_exception(self):
        other = {**self.acc, "owner": "2", "login": 4567, "name": "OTHER", "multiplier": 10}
        trades.use(self.acc)
        with self.assertRaises(RuntimeError):
            with trades.using(other):
                self.assertEqual(trades._login, 4567)
                self.assertEqual(trades._multiplier, 10.0)
                raise RuntimeError("boom")
        self.assertEqual(trades._login, self.acc["login"])
        self.assertEqual(trades._multiplier, float(self.acc["multiplier"]))
        self.assertIs(trades._active_account, self.acc)

    async def test_accounts_sqlite_migration_and_roundtrip(self):
        import domain
        db_file = str(Path(self.tmp.name) / "accounts_test.db")
        count = accounts.migrate_to_sqlite(db_file)
        self.assertEqual(count, 1)
        with patch.dict(os.environ, {"ACCOUNTS_STORAGE": "sqlite", "ACCOUNTS_DB": db_file}):
            loaded = accounts.load(1)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["password"], "never-in-api")
            # Проверяем, что в SQLite пароль зашифрован Fernet
            with closing(accounts._open_accounts_db(db_file)) as adb:
                raw_payload = adb.execute("SELECT payload FROM accounts_store").fetchone()[0]
            self.assertNotIn("never-in-api", raw_payload)
            self.assertIn("enc:v1:", raw_payload)
            accounts.add({**self.acc, "login": 5588, "name": "SQLITE_ACC", "strategy": "SQLITE_ACC", "password": "enc:v1:secret-pw"})
            added = next(a for a in accounts.load(1) if int(a["login"]) == 5588)
            self.assertEqual(added["password"], "enc:v1:secret-pw")
        # Проверяем доменный модуль без зависимостей от aiogram
        self.assertTrue(domain.valid_partner_link("https://exfusion.ibportal.io/auth/register?e=abc"))
        self.assertFalse(domain.valid_partner_link("https://evil.example/auth/register?e=abc"))
        self.assertEqual(domain.partner_link(self.db, 1), "https://exfusion.ibportal.io/auth/register?e=test-link&a=1")



class LeanAiogramTests(unittest.IsolatedAsyncioTestCase):
    # lean.py: aiogram не строит схемы всех типов при импорте (−100 МБ памяти сервера),
    # но каждый тип собирается при первом использовании так же, как раньше
    def test_schemas_are_lazy_and_every_type_still_builds(self):
        import pydantic
        import aiogram.methods
        import aiogram.types
        self.assertIn("lean", sys.modules)
        types = [getattr(aiogram.types, n) for n in aiogram.types.__all__]
        types = [t for t in types if isinstance(t, type) and issubclass(t, pydantic.BaseModel)]
        self.assertGreater(len(types), 200)
        self.assertTrue(any(not t.__pydantic_complete__ for t in types))   # схемы не собраны заранее
        methods = [getattr(aiogram.methods, n) for n in aiogram.methods.__all__]
        for t in types + [m for m in methods if isinstance(m, type) and issubclass(m, pydantic.BaseModel)]:
            with self.subTest(t=t.__name__):
                t.model_rebuild(force=True)                      # ссылки вперёд находятся
                self.assertTrue(t.__pydantic_complete__)

    async def test_bot_parses_updates_and_sends_keyboards(self):
        from aiogram import Bot, Dispatcher, F
        from aiogram.client.default import DefaultBotProperties
        from aiogram.client.session.base import BaseSession
        from aiogram.enums import ParseMode
        from aiogram.filters import Command
        from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
        sent = []

        class FakeSession(BaseSession):
            async def make_request(self, bot, method, timeout=None):
                sent.append(method)
                raw = {"message_id": 9, "date": 1700000000, "chat": {"id": 42, "type": "private"}, "text": "ok"}
                return method.__returning__.model_validate(raw) if method.__returning__ is Message else True
            async def close(self): pass
            async def stream_content(self, *a, **k):  # pragma: no cover
                yield b""

        tg = Bot("1:x", session=FakeSession(), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        dp = Dispatcher()
        seen = []

        @dp.message(Command("start"))
        async def start(message: Message):
            seen.append(message.text)
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть", web_app=WebAppInfo(url="https://x.y/app"))]])
            reply = await message.answer("<b>Привет</b>", reply_markup=kb)
            seen.append(reply.message_id)

        @dp.callback_query(F.data.startswith("dash:"))
        async def dash(call: CallbackQuery):
            seen.append(call.data)
            await call.answer()

        msg = {"message_id": 5, "date": 1700000000, "chat": {"id": 42, "type": "private", "first_name": "A"},
               "from": {"id": 42, "is_bot": False, "first_name": "A"}, "text": "/start abc",
               "entities": [{"type": "bot_command", "offset": 0, "length": 6}]}
        await dp.feed_raw_update(tg, {"update_id": 1, "message": msg})
        await dp.feed_raw_update(tg, {"update_id": 2, "callback_query": {"id": "c", "chat_instance": "i", "data": "dash:today",
                                      "from": {"id": 42, "is_bot": False, "first_name": "A"}, "message": msg}})
        self.assertEqual(seen, ["/start abc", 9, "dash:today"])
        self.assertEqual(sent[0].text, "<b>Привет</b>")
        self.assertEqual(sent[0].reply_markup.inline_keyboard[0][0].web_app.url, "https://x.y/app")
        self.assertEqual(type(sent[1]).__name__, "AnswerCallbackQuery")


class BankMessageParserTests(unittest.TestCase):
    """Разбор SMS и пушей банков: остаток, сумма со знаком, цифры карты, валюта."""

    CASES = [
        ("BLR ALFA-BANK. Karta *1234. Pokupka 25.40 BYN. Ostatok 1 340,10 BYN", "1234", "BYN", "1340.10", "-25.40"),
        ("Карта *1234: Покупка 25,40 BYN, остаток 1 340,10 BYN. MAGAZIN MINSK", "1234", "BYN", "1340.10", "-25.40"),
        ("Оплата 1 200,00 RUB. Карта *5678. Доступно 15 420,55 RUB", "5678", "RUB", "15420.55", "-1200.00"),
        ("Зачисление 500,00 BYN на карту 4321. Баланс: 2 100,00 BYN", "4321", "BYN", "2100.00", "500.00"),
        ("Purchase 12.50 USD card *9999 balance 340.20 USD", "9999", "USD", "340.20", "-12.50"),
        ("Пополнение счёта 3000 $. Остаток: $4,520.30 (*1111)", "1111", "USD", "4520.30", "3000"),
        ("Списано 45,90 р. Карта 1234. Остаток 90,10 р.", "1234", "RUB", "90.10", "-45.90"),
        ("Покупка 1,250.00 USD *9999 баланс 1,000,340.20 USD", "9999", "USD", "1000340.20", "-1250.00"),
        # Альфа-Банк Беларусь: латиницей, построчно, карта как «4.9490»
        ("Karta 4.9490\nPostuplenie\nUspeshno\nSumma:132.67 BYN\nOstatok:132.67 BYN\n15.10.2026 12:49:33", "9490", "BYN", "132.67", "132.67"),
        ("Karta 5.2774\nPostuplenie\nUspeshno\nSumma:350.00 BYN\nOstatok:389.82 BYN\n11.10.2026 23:31:10", "2774", "BYN", "389.82", "350.00"),
        ("Karta 5.2774\nPokupka\nUspeshno\nSumma:12.40 BYN\nOstatok:377.42 BYN\n12.10.2026 09:15:02", "2774", "BYN", "377.42", "-12.40"),
    ]

    def test_realistic_messages(self):
        for text, last4, currency, balance, amount in self.CASES:
            parsed = banks.parse_message(text)
            self.assertEqual((parsed["last4"], parsed["currency"], str(parsed["balance"]), str(parsed["amount"])),
                             (last4, currency, balance, amount), text)

    def test_one_time_codes_are_secrets_not_operations(self):
        """Коды подтверждения и временные пароли из SMS банка не разбираются и не хранятся."""
        for text in ("Ваш код подтверждения 8182. Сообщите его сотруднику банка",
                     "Никому не сообщайте временный пароль: 492253. Вход в Мобильный банк",
                     "Код подтверждения: 3335", "Никому не сообщайте код: 2765. Вход в Мобильный банк",
                     "Код: 0537. Подтвердите перевод на сумму 16.19 RUR получатель 792*2877",
                     "Kod: 0537. Podtverdite perevod na summu 16.19 RUR"):
            self.assertTrue(banks.is_secret(text), text)
        self.assertFalse(banks.is_secret("Karta 4.9490\nPostuplenie\nUspeshno\nSumma:132.67 BYN\nOstatok:132.67 BYN"))
        self.assertFalse(banks.is_secret("Карта *1234: Покупка 25,40 BYN, остаток 1 340,10 BYN"))
        self.assertFalse(banks.is_secret("Pokupka 12.40 BYN MCC code 5411 Karta *1234 Ostatok 100 BYN"))

    def test_operation_time_from_message(self):
        self.assertEqual(banks.message_time("Karta 4.9490\nSumma:1 BYN\nOstatok:2 BYN\n15.10.2026 12:49:33"), "2026-10-15T09:49:33+00:00")
        self.assertEqual(banks.message_time("Покупка 25,40 BYN 03.02.2026 08:05"), "2026-02-03T05:05:00+00:00")
        self.assertIsNone(banks.message_time("Покупка 25,40 BYN"))
        self.assertIsNone(banks.message_time("31.02.2026 10:00"))

    def test_noise_is_not_money(self):
        for text in ("Ваш код подтверждения 123456", "Вход в интернет-банк выполнен", "", "Акция: кэшбэк до 5%"):
            parsed = banks.parse_message(text)
            self.assertIsNone(parsed["balance"], text)
            self.assertIsNone(parsed["amount"], text)

    def test_amounts_and_separators(self):
        for raw, expected in (("1,340.10", "1340.10"), ("1.340,10", "1340.10"), ("1 340,10", "1340.10"), ("12,5", "12.5"), ("−25.4", "-25.4")):
            self.assertEqual(str(banks.amount_from_text(raw)), expected, raw)
        self.assertEqual(banks.cents("1 340,10"), 134010)
        for bad in (True, "abc", float("inf"), 1.005, 10**13):
            with self.assertRaises(ValueError):
                banks.cents(bad)

if __name__ == "__main__":
    unittest.main(verbosity=2)
