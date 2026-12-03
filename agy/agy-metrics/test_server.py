#!/usr/bin/env python3
"""Unit tests for agy-metrics Hub launcher, fixed-URL redirector, and telemetry/quota backend."""

import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import server


# ---------------------------------------------------------------------------
# Protobuf encoding helpers for tests
# ---------------------------------------------------------------------------


def enc_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def enc_field_varint(fn: int, v: int) -> bytes:
    return enc_varint((fn << 3) | 0) + enc_varint(v)


def enc_field_bytes(fn: int, data: bytes) -> bytes:
    return enc_varint((fn << 3) | 2) + enc_varint(len(data)) + data


def enc_duration(secs: int, nanos: int = 0) -> bytes:
    return enc_field_varint(1, secs) + enc_field_varint(2, nanos)


def make_gen_blob(
    *,
    uncached_in: int = 100,
    cached_in: int = 900,
    total_out: int = 200,
    ttft_s: int = 1,
    stream_s: int = 2,
    model: str = "gemini-3.8-flash",
    last_step_index: int = 0,
) -> bytes:
    usage = (
        enc_field_varint(2, uncached_in)
        + enc_field_varint(3, total_out)
        + enc_field_varint(5, cached_in)
    )
    kv = enc_field_bytes(1, b"last_step_index") + enc_field_bytes(
        2, str(last_step_index).encode("utf-8")
    )
    m1 = (
        enc_field_bytes(4, usage)
        + enc_field_bytes(11, enc_duration(ttft_s))
        + enc_field_bytes(12, enc_duration(stream_s))
        + enc_field_bytes(20, kv)
        + enc_field_bytes(21, model.encode("utf-8"))
    )
    return enc_field_bytes(1, m1)


def make_step_meta_blob(unix_sec: int) -> bytes:
    ts = enc_field_varint(1, unix_sec)
    return enc_field_bytes(1, ts)


# ---------------------------------------------------------------------------
# Protobuf & Turn Grouping Tests
# ---------------------------------------------------------------------------


class TestProtobufAndTurns(unittest.TestCase):
    def test_parse_gen_row_excludes_context_fields(self):
        blob = make_gen_blob(
            uncached_in=200,
            cached_in=800,
            total_out=300,
            ttft_s=1,
            stream_s=3,
            model="claude-opus-4-6",
            last_step_index=5,
        )
        row = server.parse_gen_row(0, blob)
        self.assertIsNotNone(row)
        self.assertEqual(row["model"], "claude-opus-4-6")
        self.assertEqual(row["uncachedIn"], 200)
        self.assertEqual(row["cachedIn"], 800)
        self.assertEqual(row["totalOut"], 300)
        self.assertAlmostEqual(row["duration"], 4.0)
        self.assertAlmostEqual(row["tps"], 100.0)
        self.assertNotIn("contextTokens", row)
        self.assertNotIn("maxContextTokens", row)

    def test_group_by_turns_desc_order_and_streaming_tps(self):
        reqs = [
            {
                "idx": 0, "lastStepIndex": 0, "model": "gemini-3.8-flash",
                "uncachedIn": 100, "cachedIn": 400, "totalOut": 100,
                "duration": 3.0, "streaming": 2.0, "tps": 50.0,
            },
            {
                "idx": 1, "lastStepIndex": 1, "model": "gemini-3.8-flash",
                "uncachedIn": 50, "cachedIn": 550, "totalOut": 200,
                "duration": 4.0, "streaming": 2.0, "tps": 100.0,
            },
            {
                "idx": 2, "lastStepIndex": 4, "model": "claude-opus-4-6",
                "uncachedIn": 100, "cachedIn": 900, "totalOut": 150,
                "duration": 5.0, "streaming": 3.0, "tps": 50.0,
            },
        ]
        user_steps = [(0, "12/03 10:00"), (4, "12/03 10:05")]
        turns = server.group_by_turns(reqs, user_steps)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0]["turnNo"], 2)
        self.assertEqual(turns[0]["model"], "claude-opus-4-6")
        self.assertEqual(turns[0]["requestCount"], 1)
        self.assertEqual(turns[1]["turnNo"], 1)
        self.assertEqual(turns[1]["requestCount"], 2)
        self.assertAlmostEqual(turns[1]["tps"], 300 / 4.0)

    def test_parse_step_time(self):
        ts = 1_764_750_000
        expected = datetime.fromtimestamp(ts).strftime("%m/%d %H:%M")
        self.assertEqual(server.parse_step_time(make_step_meta_blob(ts)), expected)
        self.assertEqual(server.parse_step_time(None), "—")


# ---------------------------------------------------------------------------
# Hub URL Extraction, Redirector & Command Builder Tests
# ---------------------------------------------------------------------------


class TestHubLauncherHelpers(unittest.TestCase):
    def test_extract_hub_endpoint_plain_and_ansi(self):
        line = "  ➜  Open in your browser:  http://localhost:4400/#t=8426b02ddaa82eecee92fea928601cc3\n"
        self.assertEqual(
            server.extract_hub_endpoint(line),
            (4400, "8426b02ddaa82eecee92fea928601cc3"),
        )
        ansi_line = "\x1b[32mhttp://127.0.0.1:5500/#t=abc_def-012345\x1b[0m"
        self.assertEqual(server.extract_hub_endpoint(ansi_line), (5500, "abc_def-012345"))
        self.assertIsNone(server.extract_hub_endpoint("Antigravity server is running."))

    def test_hub_state_update_deduplicates(self):
        st = server.HubState()
        self.assertTrue(st.update(4400, "tok12345678"))
        self.assertFalse(st.update(4400, "tok12345678"))
        self.assertTrue(st.update(4400, "tok99999999"))
        self.assertEqual(st.get(), (4400, "tok99999999"))

    def test_parse_host_header_and_redirect_url(self):
        self.assertEqual(server.parse_host_header("localhost:4789"), "localhost")
        self.assertEqual(server.parse_host_header("192.168.1.50:4789"), "192.168.1.50")
        self.assertEqual(server.parse_host_header("[::1]:4789"), "[::1]")
        self.assertEqual(server.parse_host_header(""), "localhost")
        self.assertEqual(
            server.build_hub_redirect_url("192.168.1.50:4789", 4400, "abc12345"),
            "http://192.168.1.50:4400/#t=abc12345",
        )

    def test_build_hub_command_passes_through_extra_args(self):
        self.assertEqual(
            server.build_hub_command("agy.exe", []),
            ["agy.exe", "--hub"],
        )
        self.assertEqual(
            server.build_hub_command("agy.exe", ["--hub-port", "5500", "--log-file", "x.log"]),
            ["agy.exe", "--hub", "--hub-port", "5500", "--log-file", "x.log"],
        )
        # Avoid duplicate --hub if caller passed it
        self.assertEqual(
            server.build_hub_command("agy.exe", ["--hub", "--hub-port", "5500"]),
            ["agy.exe", "--hub", "--hub-port", "5500"],
        )

    def test_build_hub_env_and_is_cde_mode(self):
        env_local = server.build_hub_env(base_env={"PATH": "x"})
        self.assertEqual(env_local["AGY_ENABLE_HUB"], "1")
        self.assertFalse(server.is_cde_mode(env_local))

        env_lan = server.build_hub_env(base_env={"PATH": "x", "ANTIGRAVITY_CDE": "true"})
        self.assertEqual(env_lan["AGY_ENABLE_HUB"], "1")
        self.assertEqual(env_lan["ANTIGRAVITY_CDE"], "true")
        self.assertTrue(server.is_cde_mode(env_lan))
        self.assertFalse(server.is_cde_mode({"ANTIGRAVITY_CDE": "1"}))


# ---------------------------------------------------------------------------
# CloudCode Quota & OAuth Tracker Tests
# ---------------------------------------------------------------------------


class TestQuotaTrackerAndCloudCode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "agy_metrics_quota.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_model_family_first_party_vs_3p(self):
        self.assertEqual(server.model_family("gemini-3.8-flash"), "gemini")
        self.assertEqual(server.model_family("Gemini 4 Hydrogen (Medium)"), "gemini")
        self.assertEqual(server.model_family("Orchestrator (Neon)"), "gemini")
        self.assertEqual(server.model_family("claude-opus-4-6"), "3p")
        self.assertEqual(server.model_family("gpt-5"), "3p")
        self.assertEqual(server.model_family("future-vendor-model"), "3p")

    def test_parse_available_models_quota(self):
        payload = {
            "models": {
                "gemini-4-neon": {"quotaInfo": {"remainingFraction": 0.9915}},
                "orchestrator-neon": {"quotaInfo": {"remainingFraction": 0.9915}},
                "tab_autocomplete": {"quotaInfo": {"remainingFraction": 0.1}},
                "claude-opus-5-5": {"quotaInfo": {"remainingFraction": 0.80}},
            }
        }
        buckets = server.parse_available_models_quota(payload)
        self.assertAlmostEqual(buckets["gemini"], 0.9915)
        self.assertAlmostEqual(buckets["3p"], 0.80)

    def test_db_migration_adds_account_email_column(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE turn_quotas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                conversation_id TEXT NOT NULL,
                turn_time TEXT NOT NULL,
                expected_turn_no INTEGER NOT NULL,
                turn_no INTEGER,
                quotas_json TEXT
            )
        """)
        conn.commit()
        conn.close()

        tracker = server.QuotaTracker(self.db_path)
        conn2 = sqlite3.connect(self.db_path)
        cols = {r[1] for r in conn2.execute("PRAGMA table_info(turn_quotas)").fetchall()}
        conn2.close()
        self.assertIn("account_email", cols)
        self.assertIsNotNone(tracker)

    def test_record_fetch_and_resolve_via_cloudcode(self):
        cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        tracker = server.QuotaTracker(self.db_path)
        fake_models_resp = {
            "models": {
                "gemini-4-neon": {"quotaInfo": {"remainingFraction": 0.85}},
                "claude-sonnet-4-6": {"quotaInfo": {"remainingFraction": 0.90}},
            }
        }
        with (
            mock.patch.object(server, "inspect_conversation", return_value=None),
            mock.patch.object(
                server,
                "read_oauth_token",
                return_value=("tok-123", "2099-01-01T00:00:00Z", "Alice@Example.com"),
            ),
            mock.patch.object(tracker, "_post_v1", return_value=fake_models_resp),
        ):
            row_id = tracker.record_pending_turn(cid, 1700000000.0, "12/03 18:00")
            self.assertTrue(tracker.fetch_for_pending(row_id))
            tracker.mark_done(row_id)

        metrics = {
            "id": cid,
            "latest": {"model": "gemini-3.8-flash"},
            "totals": {"requests": 1, "cachedIn": 800, "totalIn": 1000, "totalOut": 100},
            "turns": [
                {
                    "turnNo": 1,
                    "requestCount": 1,
                    "model": "gemini-3.8-flash",
                    "durSum": 2.0,
                    "tps": 50.0,
                    "cachedIn": 800,
                    "totalIn": 1000,
                    "totalOut": 100,
                    "time": "12/03 18:00",
                }
            ],
        }
        out = tracker.resolve_and_attach_turns(cid, metrics)
        self.assertIsNotNone(out)
        self.assertEqual(out.get("_accountEmail"), "alice@example.com")
        self.assertTrue(out.get("_has3pQuota"))
        self.assertAlmostEqual(out["turns"][0]["quotaPct"], 85.0)

    def test_fetch_handles_missing_token_gracefully(self):
        cid = "11111111-2222-3333-4444-555555555555"
        tracker = server.QuotaTracker(self.db_path)
        with (
            mock.patch.object(server, "inspect_conversation", return_value=None),
            mock.patch.object(server, "read_oauth_token", return_value=(None, None, None)),
        ):
            row_id = tracker.record_pending_turn(cid, 1700000000.0, "12/03 18:01")
            ok = tracker.fetch_for_pending(row_id)
            self.assertFalse(ok)
            self.assertIsNotNone(tracker.error())

    def test_fetch_retries_on_401_after_cli_refresh(self):
        cid = "33333333-4444-5555-6666-777777777777"
        tracker = server.QuotaTracker(self.db_path)
        calls = {"n": 0}
        created_errs = []

        def fake_post(_path, token, _payload):
            calls["n"] += 1
            if token == "expired-tok":
                err = urllib.error.HTTPError("https://example", 401, "Unauthorized", {}, None)
                created_errs.append(err)
                raise err
            return {"models": {"gemini-4-neon": {"quotaInfo": {"remainingFraction": 0.75}}}}

        try:
            with (
                mock.patch.object(server, "inspect_conversation", return_value=None),
                mock.patch.object(
                    server,
                    "read_oauth_token",
                    side_effect=[
                        ("expired-tok", "2020-01-01T00:00:00Z", "alice@example.com"),
                        ("expired-tok", "2020-01-01T00:00:00Z", "alice@example.com"),
                        ("fresh-tok", "2099-01-01T00:00:00Z", "alice@example.com"),
                    ],
                ),
                mock.patch.object(server, "trigger_agy_token_refresh", return_value=True),
                mock.patch.object(tracker, "_post_v1", side_effect=fake_post),
            ):
                row_id = tracker.record_pending_turn(cid, 1700000000.0, "12/03 18:02")
                self.assertTrue(tracker.fetch_for_pending(row_id))
                self.assertEqual(calls["n"], 2)
        finally:
            for err in created_errs:
                err.close()

    def test_sync_auth_state_clears_error_on_new_token(self):
        tracker = server.QuotaTracker(self.db_path)
        # Error-free fast path should not even read OAuth token
        with mock.patch.object(server, "read_oauth_token") as m_read:
            self.assertFalse(tracker.sync_auth_state())
            m_read.assert_not_called()

        # Simulate stale token error, then re-login with a new token
        tracker._error = "Token 已過期"
        tracker._last_token = "old-tok"
        v_before = tracker.version()
        with mock.patch.object(
            server,
            "read_oauth_token",
            return_value=("new-tok", "2099-01-01T00:00:00Z", "alice@example.com"),
        ):
            self.assertTrue(tracker.sync_auth_state())
        self.assertIsNone(tracker.error())
        self.assertGreater(tracker.version(), v_before)


# ---------------------------------------------------------------------------
# ConversationStepWatcher Tests
# ---------------------------------------------------------------------------


class TestStepWatcher(unittest.TestCase):
    def test_detects_new_user_input_step(self):
        with tempfile.TemporaryDirectory() as td:
            conv_dir = Path(td)
            cid = "22222222-3333-4444-5555-666666666666"
            db_path = conv_dir / f"{cid}.db"
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER)")
            con.execute("INSERT INTO steps (idx, step_type) VALUES (0, 14)")
            con.commit()
            con.close()

            watcher = server.ConversationStepWatcher(conv_dir=conv_dir)
            watcher.seed_existing()
            self.assertEqual(watcher.poll_events(), [])

            con = sqlite3.connect(db_path)
            con.execute("INSERT INTO steps (idx, step_type) VALUES (1, 2)")
            con.execute("INSERT INTO steps (idx, step_type) VALUES (2, 14)")
            con.commit()
            con.close()
            # Ensure NTFS mtime advances even when both commits land in the same 15ms clock tick
            st = db_path.stat()
            os.utime(db_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

            events = watcher.poll_events()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], cid)


# ---------------------------------------------------------------------------
# HTTP Server & Redirect Endpoint Tests
# ---------------------------------------------------------------------------


class TestHttpEndpoints(unittest.TestCase):
    def setUp(self):
        self.orig_hub_state = server.HUB_STATE
        server.HUB_STATE = server.HubState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.HUB_STATE = self.orig_hub_state

    def _req(self, method: str, path: str, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request(method, path, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict(resp.getheaders()), body
        finally:
            conn.close()

    def test_hub_redirect_waiting_then_ready(self):
        status, headers, body = self._req("GET", "/", {"Host": "localhost:4789"})
        self.assertEqual(status, 503)
        self.assertIn(b"refresh", body.lower())

        server.HUB_STATE.update(4400, "deadbeef12345678")
        status2, headers2, _ = self._req("GET", "/", {"Host": "192.168.1.99:4789"})
        self.assertEqual(status2, 302)
        self.assertEqual(headers2.get("Location"), "http://192.168.1.99:4400/#t=deadbeef12345678")

        status3, headers3, _ = self._req("GET", "/", {"Host": "localhost:4789"})
        self.assertEqual(status3, 302)
        self.assertEqual(headers3.get("Location"), "http://localhost:4400/#t=deadbeef12345678")

        status4, headers4, _ = self._req(
            "GET", "/?customSubagent=build", {"Host": "192.168.1.99:4789"}
        )
        self.assertEqual(status4, 302)
        self.assertEqual(
            headers4.get("Location"),
            "http://192.168.1.99:4400/?customSubagent=build#t=deadbeef12345678",
        )

    def test_ping_and_active_endpoints(self):
        status, _, body = self._req("GET", "/api/ping")
        self.assertEqual(status, 200)
        self.assertIn("token", json.loads(body.decode("utf-8")))

        status2, _, body2 = self._req("GET", "/api/active")
        self.assertEqual(status2, 200)
        payload = json.loads(body2.decode("utf-8"))
        self.assertIn("accountEmail", payload)
        self.assertIn("quota", payload)

    def test_open_browser_env_and_hub_env_isolation(self):
        self.assertFalse(server.should_open_browser({}))
        self.assertFalse(server.should_open_browser({"AGY_METRICS_OPEN_BROWSER": "0"}))
        self.assertFalse(server.should_open_browser({"AGY_METRICS_OPEN_BROWSER": "false"}))
        for val in ("1", "true", "TRUE", "yes", "on"):
            self.assertTrue(server.should_open_browser({"AGY_METRICS_OPEN_BROWSER": val}))

        hub_env = server.build_hub_env({"AGY_METRICS_OPEN_BROWSER": "1", "PATH": "x"})
        self.assertEqual(hub_env.get("AGY_ENABLE_HUB"), "1")
        self.assertNotIn("AGY_METRICS_OPEN_BROWSER", hub_env)


if __name__ == "__main__":
    unittest.main()
