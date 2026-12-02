#!/usr/bin/env python3
"""Unit tests for agy-metrics/server.py (zero external dependencies)."""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import server


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


class TestServerCore(unittest.TestCase):
    def setUp(self):
        # Prevent unit tests from accidentally calling live local Language Server if running
        self._ls_patcher = mock.patch.object(server.QuotaTracker, "_fetch_buckets_from_ls", return_value=None)
        self._ls_patcher.start()
        self.addCleanup(self._ls_patcher.stop)

    def test_is_valid_cid(self):
        self.assertTrue(server.is_valid_cid("cf242d80-cc7d-4cfe-897c-9ce8cfc8ccd3"))
        self.assertTrue(server.is_valid_cid("abc_123-XYZ"))
        self.assertFalse(server.is_valid_cid(""))
        self.assertFalse(server.is_valid_cid("../secret"))
        self.assertFalse(server.is_valid_cid("a/b"))
        self.assertFalse(server.is_valid_cid("a\\b"))
        self.assertFalse(server.is_valid_cid("id with space"))

    def test_model_family(self):
        self.assertEqual(server.model_family("Gemini 4 Neon (Medium)"), "gemini")
        self.assertEqual(server.model_family("Claude Opus 5.5 (High)"), "3p")
        self.assertEqual(server.model_family("Claude Sonnet 5.5 (Medium)"), "3p")
        self.assertEqual(server.model_family("GPT-OSS 120B (Medium)"), "3p")
        self.assertEqual(server.model_family(""), "gemini")

    def test_parse_gen_row(self):
        usage = (
            _pb_varint(2, 1200)   # uncachedIn
            + _pb_varint(3, 500)  # totalOut
            + _pb_varint(5, 8800) # cachedIn
            + _pb_varint(9, 150)  # think
            + _pb_varint(10, 350) # reply
        )
        ttft = _pb_varint(1, 1) + _pb_varint(2, 500_000_000)       # 1.5s
        streaming = _pb_varint(1, 2) + _pb_varint(2, 500_000_000)  # 2.5s
        m10 = _pb_varint(4, 512000)
        m9 = _pb_bytes(10, m10)
        kv = _pb_bytes(1, b"last_step_index") + _pb_bytes(2, b"14")
        m1 = (
            _pb_bytes(4, usage)
            + _pb_bytes(9, m9)
            + _pb_bytes(11, ttft)
            + _pb_bytes(12, streaming)
            + _pb_bytes(20, kv)
            + _pb_bytes(21, b"Gemini 4 Neon (Medium)")
        )
        blob = _pb_bytes(1, m1)
        row = server.parse_gen_row(7, blob)
        self.assertIsNotNone(row)
        self.assertEqual(row["idx"], 7)
        self.assertEqual(row["lastStepIndex"], 14)
        self.assertEqual(row["model"], "Gemini 4 Neon (Medium)")
        self.assertEqual(row["uncachedIn"], 1200)
        self.assertEqual(row["cachedIn"], 8800)
        self.assertEqual(row["contextTokens"], 10000)
        self.assertEqual(row["maxContextTokens"], 512000)
        self.assertEqual(row["totalOut"], 500)
        self.assertAlmostEqual(row["duration"], 4.0, places=6)  # ttft 1.5 + streaming 2.5
        self.assertAlmostEqual(row["streaming"], 2.5, places=6)
        self.assertAlmostEqual(row["tps"], 200.0, places=6)

    def test_read_varint_and_parse_pb_malformed_protection(self):
        # 11 bytes all with MSB set -> shift reaches 70 -> raises ValueError
        bad_varint = b"\x80" * 11
        with self.assertRaises(ValueError):
            server.read_varint(bad_varint, 0)

        # Truncated varint at end of buffer
        with self.assertRaises(ValueError):
            server.read_varint(b"\x80\x80", 0)

        # parse_pb should handle malformed protobuf without raising exception
        # Wire type 0 with truncated varint
        parsed_corrupted_wt0 = server.parse_pb(b"\x08\x80")
        self.assertIsInstance(parsed_corrupted_wt0, dict)

        # Wire type 2 with length exceeding buffer
        parsed_corrupted_wt2 = server.parse_pb(b"\x12\x7f")
        self.assertEqual(parsed_corrupted_wt2.get(2, []), [])

        # Wire type 5 with < 4 bytes
        parsed_corrupted_wt5 = server.parse_pb(b"\x0d\x01\x02")
        self.assertEqual(parsed_corrupted_wt5.get(1, []), [])

        # Wire type 1 with < 8 bytes
        parsed_corrupted_wt1 = server.parse_pb(b"\x09\x01\x02\x03")
        self.assertEqual(parsed_corrupted_wt1.get(1, []), [])

    def test_parse_step_time_robustness(self):
        self.assertEqual(server.parse_step_time(None), "—")
        self.assertEqual(server.parse_step_time(b""), "—")
        huge_ts = _pb_bytes(1, _pb_bytes(1, _pb_varint(1, 9999999999999999)))
        self.assertEqual(server.parse_step_time(huge_ts), "—")

    def test_group_by_turns_and_resolve_turn_quotas(self):
        reqs = [
            {"lastStepIndex": 1, "uncachedIn": 100, "cachedIn": 900, "totalOut": 50, "duration": 2.0, "streaming": 1.0, "model": "Gemini 4 Hydrogen (Medium)"},
            {"lastStepIndex": 3, "uncachedIn": 200, "cachedIn": 800, "totalOut": 100, "duration": 2.0, "streaming": 1.5, "model": "Gemini 4 Hydrogen (Medium)"},
            {"lastStepIndex": 12, "uncachedIn": 300, "cachedIn": 1700, "totalOut": 200, "duration": 4.0, "streaming": 2.0, "model": "Claude Opus 5.5 (High)"},
        ]
        user_steps = [(0, "11/25 01:00"), (10, "11/25 01:05")]
        turns = server.group_by_turns(reqs, user_steps)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0]["turnNo"], 2)
        self.assertEqual(turns[0]["model"], "Claude Opus 5.5 (High)")
        self.assertEqual((turns[0]["startReq"], turns[0]["endReq"]), (3, 3))
        self.assertEqual(turns[1]["turnNo"], 1)
        self.assertEqual(turns[1]["model"], "Gemini 4 Hydrogen (Medium)")
        self.assertEqual((turns[1]["startReq"], turns[1]["endReq"]), (1, 2))

    def test_get_active_payload_new_cid_does_not_fallback(self):
        new_cid = "00000000-0000-0000-0000-000000000000"
        payload = server.get_active_payload(requested_cid=new_cid)
        self.assertEqual(payload["conversation"], {"id": new_cid})
        self.assertIsNone(payload["metrics"])
        self.assertEqual(payload["accountEmail"], "")
        self.assertIn("error", payload["quota"])

    def test_get_active_payload_includes_account_email_for_active_conversation(self):
        cid = "aaaaaaaa-0000-0000-0000-000000000099"
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            conv_dir = base / "conversations"
            log_dir = base / "log"
            conv_dir.mkdir()
            log_dir.mkdir()
            (conv_dir / f"{cid}.db").write_bytes(b"")
            (log_dir / "cli-20261126_160000.log").write_text(
                "I1126 16:00:01 server_oauth.go:226] OAuth: authenticated successfully as active@example.com,\n"
                f"I1126 16:00:05 latency_breakdown.go:168] SEND_USER_CASCADE_MESSAGE_LATENCY latency breakdown: map[cascade_id:{cid} status:OK]\n",
                encoding="utf-8",
            )
            fake_metrics = {
                "id": cid,
                "latest": {"model": "Gemini 4 Neon (Medium)", "contextTokens": 1000, "maxContextTokens": 512000},
                "totals": {"requests": 1, "totalIn": 1000, "cachedIn": 800, "uncachedIn": 200, "totalOut": 100},
                "turns": [],
                "mtimeMs": 123456,
            }
            with mock.patch.object(server, "BASE_DIR", base), \
                 mock.patch.object(server, "inspect_conversation", return_value=fake_metrics), \
                 mock.patch.object(server.QUOTA_TRACKER, "resolve_and_attach_turns", return_value=fake_metrics):
                payload = server.get_active_payload(requested_cid=cid)
            self.assertEqual(payload["accountEmail"], "active@example.com")

    def test_get_conversation_last_account_from_cli_logs(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            (log_dir / "cli-20261126_100000.log").write_text(
                "I1126 10:00:01 server_oauth.go:226] OAuth: authenticated successfully as first@example.com\n"
                "I1126 10:01:00 latency_breakdown.go:168] SEND_USER_CASCADE_MESSAGE_LATENCY latency breakdown: "
                "map[cascade_id:aaaaaaaa-0000-0000-0000-000000000001 status:OK]\n"
                "I1126 10:02:00 auth_manager.go:314] Logging out current user\n"
                "I1126 10:02:10 server_oauth.go:226] OAuth: authenticated successfully as second@example.com\n"
                "I1126 10:03:00 latency_breakdown.go:168] SEND_USER_CASCADE_MESSAGE_LATENCY latency breakdown: "
                "map[cascade_id:bbbbbbbb-0000-0000-0000-000000000002 status:OK]\n",
                encoding="utf-8",
            )
            # Newer log only views conversation aaaaaaaa under second@example.com without sending a message
            (log_dir / "cli-20261126_110000.log").write_text(
                "I1126 11:00:01 server_oauth.go:226] OAuth: authenticated successfully as second@example.com\n"
                "I1126 11:00:02 common.go:496] Resuming conversation aaaaaaaa-0000-0000-0000-000000000001\n",
                encoding="utf-8",
            )
            self.assertEqual(
                server.get_conversation_last_account("aaaaaaaa-0000-0000-0000-000000000001", log_dir=log_dir),
                "first@example.com",
            )
            self.assertEqual(
                server.get_conversation_last_account("bbbbbbbb-0000-0000-0000-000000000002", log_dir=log_dir),
                "second@example.com",
            )
            self.assertEqual(
                server.get_conversation_last_account("cccccccc-0000-0000-0000-000000000003", log_dir=log_dir),
                "",
            )

    def test_read_oauth_token_prefers_keyring_and_disambiguates_with_cli_log(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            log_dir = base / "log"
            log_dir.mkdir()
            (base / "antigravity-oauth-token").write_text(
                json.dumps({
                    "id_token_email": "ssh@example.com",
                    "token": {"access_token": "tok-ssh", "expiry": "2026-11-26T20:00:00Z"},
                }),
                encoding="utf-8",
            )
            desktop_cred = json.dumps({
                "id_token_email": "desktop@example.com",
                "token": {"access_token": "tok-desktop", "expiry": "2026-11-26T12:00:00Z"},
            })
            with mock.patch.object(server, "BASE_DIR", base), \
                 mock.patch.object(server, "_read_windows_credential", return_value=desktop_cred):
                # Without cli log, desktop keyring wins even if SSH file has a later expiry
                tok, _, email = server.read_oauth_token()
                self.assertEqual((tok, email), ("tok-desktop", "desktop@example.com"))

                # When active cli log confirms ssh@example.com, disambiguates to file token
                (log_dir / "cli-20261126_150000.log").write_text(
                    "I1126 15:00:01 server_oauth.go:226] OAuth: authenticated successfully as ssh@example.com\n",
                    encoding="utf-8",
                )
                tok2, _, email2 = server.read_oauth_token()
                self.assertEqual((tok2, email2), ("tok-ssh", "ssh@example.com"))

    # --- quota accounting -------------------------------------------------

    T0 = 1_800_000_000.0

    @staticmethod
    def _iso(ts: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

    def _bucket(self, key: str, frac: float, reset_ts: float) -> dict:
        return {key: {"remainingFraction": frac, "resetTime": self._iso(reset_ts)}}

    def _poll(self, qt, now: float, family: str = "gemini", **fractions) -> list[tuple]:
        """Feed one poll at time `now` with active conversation activity; return the usage rows."""
        buckets = {}
        for key, (frac, reset_ts) in fractions.items():
            buckets.update(self._bucket(key.replace("_", "-"), frac, reset_ts))
        with qt._lock:
            qt._active = {"cid": "cid-1", "reqCount": 7, "family": family, "ts": now}
            return qt._apply_poll(buckets, now)

    def _total(self, *row_lists) -> float:
        return sum(r[4] for rows in row_lists for r in rows)

    def test_conversation_step_watcher_detects_new_user_steps_only(self):
        with tempfile.TemporaryDirectory() as td:
            conv_dir = Path(td)
            cid1 = "aaaaaaaa-0000-0000-0000-000000000001"
            cid2 = "bbbbbbbb-0000-0000-0000-000000000002"
            db1 = conv_dir / f"{cid1}.db"
            con1 = sqlite3.connect(str(db1))
            con1.execute("PRAGMA journal_mode=WAL")
            con1.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER)")
            con1.execute("INSERT INTO steps VALUES (0, 15, 3), (1, 132, 3)")
            con1.commit()
            con1.close()

            watcher = server.ConversationStepWatcher(conv_dir)
            watcher.seed_existing()
            self.assertEqual(watcher.poll_events(), [])

            # Append a non-user step (132) -> should not trigger
            con1 = sqlite3.connect(str(db1))
            con1.execute("INSERT INTO steps VALUES (2, 132, 2)")
            con1.commit()
            self.assertEqual(watcher.poll_events(), [])

            # Append a new user input step (15) while connection/WAL is open -> triggers immediately
            con1.execute("INSERT INTO steps VALUES (3, 15, 3)")
            con1.commit()
            events = watcher.poll_events()
            con1.close()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], cid1)
            self.assertEqual(watcher.poll_events(), [])

            # New conversation DB created after seed_existing -> triggers on first user step
            db2 = conv_dir / f"{cid2}.db"
            con2 = sqlite3.connect(str(db2))
            con2.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER)")
            con2.execute("INSERT INTO steps VALUES (0, 15, 3)")
            con2.commit()
            con2.close()
            events2 = watcher.poll_events()
            self.assertEqual(len(events2), 1)
            self.assertEqual(events2[0][0], cid2)

            # Transient read failure must not advance _sigs, so retry succeeds on next poll
            con2 = sqlite3.connect(str(db2))
            con2.execute("INSERT INTO steps VALUES (1, 15, 3)")
            con2.commit()
            con2.close()
            with mock.patch.object(watcher, "_read_new_user_steps", return_value=None):
                self.assertEqual(watcher.poll_events(), [])
            events3 = watcher.poll_events()
            self.assertEqual(len(events3), 1)
            self.assertEqual(events3[0][0], cid2)

    def test_pending_turn_pre_request_quota_and_db_binding(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            cid = "c0000000-0000-0000-0000-000000000001"
            buckets = {
                "gemini-5h": {"remainingFraction": 0.92, "resetTime": "2099-01-01T05:00:00Z"},
                "gemini-weekly": {"remainingFraction": 0.85, "resetTime": "2099-01-07T00:00:00Z"},
                "3p-5h": {"remainingFraction": 0.60, "resetTime": "2099-01-01T05:00:00Z"},
                "3p-weekly": {"remainingFraction": 0.70, "resetTime": "2099-01-07T00:00:00Z"},
            }
            tok = ("tok-1", "2099-01-01T00:00:00Z", "u@test")
            with mock.patch.object(server, "inspect_conversation", return_value=None):
                row_id = qt.record_pending_turn(cid, self.T0, "12/01 14:00")
            with mock.patch.object(server, "read_oauth_token", return_value=tok), \
                 mock.patch.object(qt, "_fetch_buckets", return_value=buckets):
                self.assertTrue(qt.fetch_for_pending(row_id))

            # Before DB writes: pending row appears with default Gemini model, requestCount=1, & gemini quota
            pending_res = qt.resolve_and_attach_turns(cid, None)
            self.assertEqual(pending_res["latest"]["model"], "Gemini")
            self.assertEqual(pending_res["mtimeMs"], int(self.T0 * 1000))
            self.assertEqual(len(pending_res["turns"]), 1)
            self.assertTrue(pending_res["turns"][0]["pending"])
            self.assertEqual(pending_res["turns"][0]["requestCount"], 1)
            self.assertAlmostEqual(pending_res["turns"][0]["quota5hPct"], 92.0, places=4)
            self.assertAlmostEqual(pending_res["turns"][0]["quotaWeeklyPct"], 85.0, places=4)

            # Once DB writes turn 1 with Claude model, it binds and picks 3p quota
            db_metrics = {
                "id": cid,
                "latest": {"model": "Claude Opus 5.5 (High)"},
                "totals": {"requests": 3},
                "turns": [{"turnNo": 1, "requestCount": 3, "startReq": 1, "endReq": 3, "model": "Claude Opus 5.5 (High)", "time": "12/01 14:00"}],
            }
            bound_res = qt.resolve_and_attach_turns(cid, db_metrics)
            self.assertEqual(len(bound_res["turns"]), 1)
            self.assertNotIn("pending", bound_res["turns"][0])
            self.assertAlmostEqual(bound_res["turns"][0]["quota5hPct"], 60.0, places=4)
            self.assertAlmostEqual(bound_res["turns"][0]["quotaWeeklyPct"], 70.0, places=4)

    def test_pending_turn_uses_previous_conversation_model_family(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            cid = "c0000000-0000-0000-0000-000000000002"
            db_metrics = {
                "id": cid,
                "latest": {"model": "Claude Sonnet 5.5 (Medium)"},
                "totals": {"requests": 2},
                "turns": [{"turnNo": 1, "requestCount": 2, "startReq": 1, "endReq": 2, "model": "Claude Sonnet 5.5 (Medium)", "time": "12/01 13:55"}],
            }
            with mock.patch.object(server, "inspect_conversation", return_value=db_metrics):
                row_id = qt.record_pending_turn(cid, self.T0, "12/01 14:02")
            buckets = {
                "gemini-5h": {"remainingFraction": 0.90, "resetTime": ""},
                "gemini-weekly": {"remainingFraction": 0.95, "resetTime": ""},
                "3p-5h": {"remainingFraction": 0.42, "resetTime": ""},
                "3p-weekly": {"remainingFraction": 0.88, "resetTime": ""},
            }
            with mock.patch.object(server, "read_oauth_token", return_value=("tok", "", "u@test")), \
                 mock.patch.object(qt, "_fetch_buckets", return_value=buckets):
                self.assertTrue(qt.fetch_for_pending(row_id))

            res = qt.resolve_and_attach_turns(cid, db_metrics)
            self.assertEqual(len(res["turns"]), 2)
            self.assertTrue(res["turns"][0]["pending"])
            self.assertEqual(res["turns"][0]["requestCount"], 1)
            self.assertAlmostEqual(res["turns"][0]["quota5hPct"], 42.0, places=4)
            self.assertAlmostEqual(res["turns"][0]["quotaWeeklyPct"], 88.0, places=4)

    def test_cancelled_pending_turn_does_not_misalign_or_stick(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            cid = "c0000000-0000-0000-0000-000000000004"
            with mock.patch.object(server, "inspect_conversation", return_value=None):
                r_cancelled = qt.record_pending_turn(cid, self.T0, "12/01 14:00")
                r_real = qt.record_pending_turn(cid, self.T0 + 300, "12/01 14:05")

            b_cancelled = {"gemini-5h": {"remainingFraction": 0.90, "resetTime": ""}, "gemini-weekly": {"remainingFraction": 0.90, "resetTime": ""}}
            b_real = {"gemini-5h": {"remainingFraction": 0.77, "resetTime": ""}, "gemini-weekly": {"remainingFraction": 0.88, "resetTime": ""}}
            with mock.patch.object(server, "read_oauth_token", return_value=("tok", "", "u@test")):
                with mock.patch.object(qt, "_fetch_buckets", return_value=b_cancelled):
                    self.assertTrue(qt.fetch_for_pending(r_cancelled))
                with mock.patch.object(qt, "_fetch_buckets", return_value=b_real):
                    self.assertTrue(qt.fetch_for_pending(r_real))

            db_metrics = {
                "id": cid,
                "latest": {"model": "Gemini 4 Hydrogen (Medium)"},
                "totals": {"requests": 2},
                "turns": [{"turnNo": 1, "requestCount": 2, "startReq": 1, "endReq": 2, "model": "Gemini 4 Hydrogen (Medium)", "time": "12/01 14:05"}],
            }
            res = qt.resolve_and_attach_turns(cid, db_metrics)
            self.assertEqual(len(res["turns"]), 1)
            self.assertNotIn("pending", res["turns"][0])
            self.assertAlmostEqual(res["turns"][0]["quota5hPct"], 77.0, places=4)
            self.assertAlmostEqual(res["turns"][0]["quotaWeeklyPct"], 88.0, places=4)
            # Subsequent calls keep the exact same clean state
            res2 = qt.resolve_and_attach_turns(cid, db_metrics)
            self.assertEqual(len(res2["turns"]), 1)
            self.assertAlmostEqual(res2["turns"][0]["quota5hPct"], 77.0, places=4)

    def test_quota_retry_config_and_failure_stops_cleanly(self):
        self.assertEqual(server.QUOTA_RETRY_DELAYS_SEC, (2.0,))
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            cid = "c0000000-0000-0000-0000-000000000003"
            with mock.patch.object(server, "inspect_conversation", return_value=None):
                row_id = qt.record_pending_turn(cid, self.T0, "12/01 14:03")
            v_before = qt.version()
            with mock.patch.object(server, "read_oauth_token", return_value=("tok", "", "u@test")), \
                 mock.patch.object(qt, "_fetch_buckets", side_effect=RuntimeError("LS down")):
                self.assertFalse(qt.fetch_for_pending(row_id))
            self.assertIn("LS down", qt.error())
            self.assertGreater(qt.version(), v_before)
            qt.mark_done(row_id)
            self.assertFalse(qt.has_in_flight())

    def test_sync_auth_state_clears_error_without_calling_quota_api(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            with qt._lock:
                qt._last_token = "tok-a"
                qt._last_email = "a@example.com"
                qt._error = "Quota API HTTP 401"
            v_before = qt.version()
            with mock.patch.object(server, "read_oauth_token", return_value=("tok-b", "", "b@example.com")), \
                 mock.patch.object(qt, "_fetch_buckets") as fetch_mock:
                self.assertTrue(qt.sync_auth_state())
                fetch_mock.assert_not_called()
            self.assertIsNone(qt.error())
            self.assertGreater(qt.version(), v_before)
            with mock.patch.object(server, "read_oauth_token", return_value=("tok-b", "", "b@example.com")):
                self.assertFalse(qt.sync_auth_state())

    def test_account_switch_detected_and_refreshes_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            models_a = {"models": {"gemini-4-hydrogen-sonar": {"quotaInfo": {"remainingFraction": 0.90, "resetTime": "2099-01-01T05:00:00Z"}}}}
            models_b = {"models": {"gemini-4-hydrogen-sonar": {"quotaInfo": {"remainingFraction": 0.40, "resetTime": "2099-01-01T05:00:00Z"}}}}
            with mock.patch.object(server, "read_oauth_token", return_value=("tok-a", "2099-01-01T00:00:00Z", "a@example.com")), \
                 mock.patch.object(qt, "_post_v1", return_value=models_a):
                self.assertTrue(qt.refresh(force=True))

            with mock.patch.object(server, "read_oauth_token", return_value=("tok-b", "2099-01-01T00:00:00Z", "b@example.com")), \
                 mock.patch.object(qt, "_post_v1", return_value=models_b):
                self.assertTrue(qt.has_auth_change())
                self.assertTrue(qt.refresh(force=False, min_interval=999.0))
                self.assertFalse(qt.has_auth_change())

    def test_fetch_buckets_from_cloudcode_available_models_pro_and_free(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            lca_pro = {
                "cloudaicompanionProject": "aicode-consumers",
                "currentTier": {"id": "free-tier"},
                "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
            }
            fam_pro = {
                "models": {
                    "tab_jump_flash_lite_preview": {"quotaInfo": {"remainingFraction": 1}},
                    "gemini-4-hydrogen-sonar": {"quotaInfo": {"remainingFraction": 0.75, "resetTime": "2026-11-30T13:30:00Z"}},
                    "claude-opus-5-5-medium": {"quotaInfo": {"remainingFraction": 0.90, "resetTime": "2026-11-30T13:30:00Z"}},
                }
            }
            calls = []

            def fake_post(path, tok, payload):
                calls.append((path, payload))
                if path == "/v1internal:loadCodeAssist":
                    return lca_pro
                return fam_pro

            with mock.patch.object(server, "read_oauth_token", return_value=("fake-tok-pro", "2099-01-01T00:00:00Z", "pro@test")), \
                 mock.patch.object(qt, "_post_v1", side_effect=fake_post):
                buckets = qt._fetch_snapshot(bypass_cooldown=True)
                # Second call should reuse cached loadCodeAssist context (even after first _fetch_snapshot)
                buckets2 = qt._fetch_snapshot(bypass_cooldown=True)

            self.assertEqual(calls, [
                ("/v1internal:loadCodeAssist", {"metadata": {"ideType": "ANTIGRAVITY"}}),
                ("/v1internal:fetchAvailableModels", {"project": "aicode-consumers"}),
                ("/v1internal:fetchAvailableModels", {"project": "aicode-consumers"}),
            ])
            self.assertIn("gemini-5h", buckets)
            self.assertIn("3p-5h", buckets)
            self.assertNotIn("gemini-weekly", buckets)
            self.assertAlmostEqual(buckets["gemini-5h"]["remainingFraction"], 0.75, places=6)
            self.assertAlmostEqual(buckets["3p-5h"]["remainingFraction"], 0.90, places=6)
            self.assertEqual(buckets, buckets2)

            # Switch to free account -> sync_auth_state clears cache
            with qt._lock:
                qt._last_token = "fake-tok-pro"
                qt._last_email = "pro@test"
            with mock.patch.object(server, "read_oauth_token", return_value=("fake-tok-free", "", "free@test")):
                self.assertTrue(qt.sync_auth_state())

            lca_free = {
                "cloudaicompanionProject": "aicode-consumers",
                "currentTier": {"id": "free-tier"},
                "paidTier": {"id": "free-tier", "name": "Antigravity Starter Quota"},
            }
            fam_free = {
                "models": {
                    "tab_flash_lite_preview": {"quotaInfo": {"remainingFraction": 1}},
                    "gemini-4-hydrogen-sonar": {"quotaInfo": {"remainingFraction": 0.788208, "resetTime": "2026-12-09T13:54:00Z"}},
                    "claude-opus-5-5-medium": {"quotaInfo": {"remainingFraction": 1}},
                }
            }
            calls.clear()

            def fake_post_free(path, tok, payload):
                calls.append((path, payload))
                if path == "/v1internal:loadCodeAssist":
                    return lca_free
                return fam_free

            with mock.patch.object(qt, "_post_v1", side_effect=fake_post_free):
                free_buckets = qt._fetch_buckets("fake-tok-free")

            self.assertEqual(calls, [
                ("/v1internal:loadCodeAssist", {"metadata": {"ideType": "ANTIGRAVITY"}}),
                ("/v1internal:fetchAvailableModels", {"project": "aicode-consumers"}),
            ])
            self.assertEqual(list(free_buckets.keys()), ["gemini-weekly"])
            self.assertAlmostEqual(free_buckets["gemini-weekly"]["remainingFraction"], 0.788208, places=6)
            self.assertEqual(free_buckets["gemini-weekly"]["resetTime"], "2026-12-09T13:54:00Z")

    def test_fetch_buckets_from_ls_free_single_bucket_short_circuits(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            ls_single = {"gemini-weekly": {"remainingFraction": 0.80, "resetTime": "2026-12-09T13:54:00Z"}}
            with mock.patch.object(qt, "_fetch_buckets_from_ls", return_value=ls_single), \
                 mock.patch.object(qt, "_post_v1") as post_mock:
                buckets = qt._fetch_buckets("fake-tok")
            self.assertEqual(buckets, ls_single)
            post_mock.assert_not_called()

    def test_token_expired_auto_refreshes_transparently(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            fake_401 = urllib.error.HTTPError(
                url="https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
                code=401,
                msg="Unauthorized",
                hdrs=None,
                fp=None,
            )
            fake_lca = {"cloudaicompanionProject": "aicode-consumers", "paidTier": {"id": "g1-pro-tier"}}
            fake_models = {
                "models": {
                    "gemini-4-hydrogen-sonar": {"quotaInfo": {"remainingFraction": 0.95, "resetTime": "2099-01-01T00:00:00Z"}}
                }
            }
            tokens = [
                ("ya29.expired", "2020-01-01T00:00:00Z", "u@test"),
                ("ya29.expired", "2020-01-01T00:00:00Z", "u@test"),
                ("ya29.fresh", "2099-01-01T00:00:00Z", "u@test"),
            ]
            with mock.patch.object(server, "read_oauth_token", side_effect=tokens), \
                 mock.patch.object(server, "trigger_agy_token_refresh", return_value=True) as cli_mock, \
                 mock.patch.object(qt, "_post_v1", side_effect=[fake_401, fake_lca, fake_models]):
                self.assertTrue(qt.refresh(force=True))
                cli_mock.assert_called_once()
                self.assertIsNone(qt.error())
                self.assertEqual(qt.version(), 1)

    def test_token_expired_fallback_and_immediate_recovery_on_token_change(self):
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            fake_401 = urllib.error.HTTPError(
                url="https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
                code=401,
                msg="Unauthorized",
                hdrs=None,
                fp=None,
            )

            with mock.patch.object(server, "read_oauth_token", return_value=("ya29.expired", "2020-01-01T00:00:00Z", "u@test")), \
                 mock.patch.object(server, "trigger_agy_token_refresh", return_value=False), \
                 mock.patch.object(qt, "_post_v1", side_effect=fake_401):
                self.assertFalse(qt.refresh(force=True))
                self.assertIn("Token 已過期", qt.error())
                self.assertFalse(qt.has_auth_change())

            with mock.patch.object(server, "read_oauth_token", return_value=("ya29.expired", "2020-01-01T00:00:00Z", "u@test")), \
                 mock.patch.object(qt, "_post_v1") as post_mock:
                self.assertFalse(qt.refresh(force=True))
                post_mock.assert_not_called()

            fake_lca = {"cloudaicompanionProject": "aicode-consumers", "paidTier": {"id": "g1-pro-tier"}}
            fake_models = {
                "models": {
                    "gemini-4-hydrogen-sonar": {"quotaInfo": {"remainingFraction": 0.95, "resetTime": "2099-01-01T00:00:00Z"}}
                }
            }
            with mock.patch.object(server, "read_oauth_token", return_value=("ya29.fresh", "2099-01-01T00:00:00Z", "u@test")), \
                 mock.patch.object(qt, "_post_v1", side_effect=[fake_lca, fake_models]):
                self.assertTrue(qt.has_auth_change())
                self.assertTrue(qt.refresh(force=True))
                self.assertIsNone(qt.error())
                self.assertEqual(qt.version(), 1)
                self.assertFalse(qt.has_auth_change())

    def test_fetch_buckets_from_ls_success(self):
        # Stop default patch to test _fetch_buckets_from_ls directly
        self._ls_patcher.stop()
        with tempfile.TemporaryDirectory() as td:
            qt = server.QuotaTracker(Path(td) / "quota.db")
            ls_payload = {
                "response": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "5h", "remainingFraction": 0.88, "resetTime": "2026-11-30T14:30:51Z"},
                                {"window": "weekly", "remainingFraction": 0.091, "resetTime": "2026-12-03T07:09:40Z"},
                            ]
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"window": "5h", "remainingFraction": 0.407, "resetTime": "2026-11-30T14:33:04Z"},
                                {"window": "weekly", "remainingFraction": 0.703, "resetTime": "2026-12-07T07:11:03Z"},
                            ]
                        }
                    ]
                }
            }
            fake_resp = mock.MagicMock()
            fake_resp.read.return_value = json.dumps(ls_payload).encode("utf-8")
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = None

            with mock.patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "localhost:49007", "ANTIGRAVITY_CSRF_TOKEN": "test-csrf"}), \
                 mock.patch("urllib.request.urlopen", return_value=fake_resp) as urlopen_mock:
                buckets = qt._fetch_buckets_from_ls()

            req_arg = urlopen_mock.call_args.args[0]
            self.assertTrue(req_arg.full_url.startswith("http://127.0.0.1:49007/"))

            self.assertIsNotNone(buckets)
            self.assertIn("gemini-5h", buckets)
            self.assertIn("gemini-weekly", buckets)
            self.assertIn("3p-5h", buckets)
            self.assertIn("3p-weekly", buckets)
            self.assertAlmostEqual(buckets["gemini-5h"]["remainingFraction"], 0.88, places=3)
            self.assertAlmostEqual(buckets["gemini-weekly"]["remainingFraction"], 0.091, places=3)
            self.assertAlmostEqual(buckets["3p-5h"]["remainingFraction"], 0.407, places=3)
            self.assertAlmostEqual(buckets["3p-weekly"]["remainingFraction"], 0.703, places=3)

    def test_http_routes_backend_only(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body, {"service": "agy-metrics", "status": "ok"})
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

            with mock.patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "localhost:33276"}):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ls_address": "localhost:33276"})

            with mock.patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}):
                ls_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ls",
                    data=json.dumps({"ls_address": "localhost:55555", "csrf_token": "csrf-xyz"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(ls_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
                    self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ls_address": "localhost:55555"})

                with mock.patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "localhost:66666", "ANTIGRAVITY_CSRF_TOKEN": "csrf-abc"}):
                    self.assertTrue(server._handoff_or_takeover_sidecar(port))
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
                        self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ls_address": "localhost:66666"})

            # Test CORS preflight (OPTIONS)
            opt_req = urllib.request.Request(f"http://127.0.0.1:{port}/api/active", method="OPTIONS")
            with urllib.request.urlopen(opt_req, timeout=3) as resp:
                self.assertEqual(resp.status, 204)
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
                self.assertIn("OPTIONS", resp.headers.get("Access-Control-Allow-Methods", ""))

            for removed in (
                "/userscript/agy-metrics-overlay.user.js",
                "/manifest.webmanifest",
                "/api/conversations",
                "/api/metrics?id=abc",
                "/api/quota",
                "/api/events",
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}{removed}", timeout=3)
                self.assertEqual(ctx.exception.code, 404, f"Expected 404 for {removed}")
                ctx.exception.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestEnsureServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hooks_dir = str(Path(__file__).resolve().parent / "hooks")
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        import ensure_server as es  # noqa: E402
        cls.es = es

    def test_get_latest_conversation_skips_child_and_invalid_projects(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "conversation_summaries.db"
            proj_dir = root / "projects"
            proj_dir.mkdir()
            (proj_dir / "11111111-0000-0000-0000-000000000001.json").write_text("{}", encoding="utf-8")
            (proj_dir / "default-cli-project.json").write_text("{}", encoding="utf-8")
            con = sqlite3.connect(str(db_path))
            try:
                con.execute(
                    "CREATE TABLE conversation_summaries ("
                    "conversation_id TEXT PRIMARY KEY, "
                    "project_id TEXT NOT NULL DEFAULT '', "
                    "last_modified_time DATETIME NOT NULL, "
                    "parent_conversation_id TEXT NOT NULL DEFAULT '')"
                )
                con.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                    [
                        ("aaaaaaaa-0000-0000-0000-000000000001", "11111111-0000-0000-0000-000000000001", "2026-11-25 06:00:00+00:00", ""),
                        ("bbbbbbbb-0000-0000-0000-000000000002", "default-cli-project", "2026-11-25 08:00:00+00:00", ""),
                        ("cccccccc-0000-0000-0000-000000000003", "22222222-0000-0000-0000-000000000002", "2026-11-25 08:30:00+00:00", ""),
                        ("dddddddd-0000-0000-0000-000000000004", "outside-of-project", "2026-11-25 09:00:00+00:00", ""),
                        ("eeeeeeee-0000-0000-0000-000000000005", "11111111-0000-0000-0000-000000000001", "2026-11-25 10:00:00+00:00", "aaaaaaaa-0000-0000-0000-000000000001"),
                    ],
                )
                con.commit()
            finally:
                con.close()
            # Skips child conversation, outside-of-project, and deleted project; picks default-cli-project
            self.assertEqual(
                self.es.get_latest_conversation(db_path, projects_dir=proj_dir),
                ("bbbbbbbb-0000-0000-0000-000000000002", "default-cli-project"),
            )
            # When NO project json exists, falls back to latest top-level conversation with empty pid
            empty_proj_dir = root / "empty_projects"
            empty_proj_dir.mkdir()
            self.assertEqual(
                self.es.get_latest_conversation(db_path, projects_dir=empty_proj_dir),
                ("dddddddd-0000-0000-0000-000000000004", ""),
            )

    def test_get_latest_conversation_rejects_invalid_format(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "conversation_summaries.db"
            con = sqlite3.connect(str(db_path))
            try:
                con.execute(
                    "CREATE TABLE conversation_summaries ("
                    "conversation_id TEXT PRIMARY KEY, "
                    "project_id TEXT NOT NULL DEFAULT '', "
                    "last_modified_time DATETIME NOT NULL, "
                    "parent_conversation_id TEXT NOT NULL DEFAULT '')"
                )
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                    ("bad; echo pwned", "", "2026-11-25 09:00:00+00:00", ""),
                )
                con.commit()
            finally:
                con.close()
            self.assertEqual(self.es.get_latest_conversation(db_path), ("", ""))

    def test_get_latest_conversation_missing_db_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(self.es.get_latest_conversation(Path(tmpdir) / "missing.db"), ("", ""))

    def test_needs_ls_restart_detects_changed_or_missing_status(self):
        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = json.dumps({"ls_address": "localhost:11111"}).encode("utf-8")
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = None

        with mock.patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "localhost:11111"}), \
             mock.patch("urllib.request.urlopen", return_value=fake_resp):
            self.assertFalse(self.es.needs_ls_restart(47891))

        with mock.patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "localhost:22222"}), \
             mock.patch("urllib.request.urlopen", return_value=fake_resp):
            self.assertTrue(self.es.needs_ls_restart(47891))

        err_404 = urllib.error.HTTPError("http://127.0.0.1:47891/api/status", 404, "Not Found", None, None)
        with mock.patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "localhost:22222"}), \
             mock.patch("urllib.request.urlopen", side_effect=err_404):
            self.assertTrue(self.es.needs_ls_restart(47891))

    def test_get_active_user_email_from_token_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            self.assertEqual(self.es.get_active_user_email(base), "")
            (base / "antigravity-oauth-token").write_text("{not-json", encoding="utf-8")
            self.assertEqual(self.es.get_active_user_email(base), "")
            (base / "antigravity-oauth-token").write_text(
                json.dumps({
                    "id_token_email": "alice@example.com",
                    "token": {"access_token": "tok", "expiry": "2026-11-26T12:00:00Z"},
                }),
                encoding="utf-8",
            )
            self.assertEqual(self.es.get_active_user_email(base), "alice@example.com")

    def test_get_active_user_email_chained_auth_and_log_disambiguation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir)
            cli_dir = fake_home / ".gemini" / "antigravity-cli"
            log_dir = cli_dir / "log"
            log_dir.mkdir(parents=True)
            (cli_dir / "antigravity-oauth-token").write_text(
                json.dumps({
                    "id_token_email": "ssh@example.com",
                    "token": {"expiry": "2026-11-26T20:00:00Z"},
                }),
                encoding="utf-8",
            )
            desktop_cred = json.dumps({
                "id_token_email": "desktop@example.com",
                "token": {"expiry": "2026-11-26T12:00:00Z"},
            })
            with (
                mock.patch("pathlib.Path.home", return_value=fake_home),
                mock.patch.object(self.es, "_read_windows_credential", return_value=desktop_cred),
            ):
                # Desktop keyring wins by default (ChainedAuth order) even if SSH file has later expiry
                self.assertEqual(self.es.get_active_user_email(), "desktop@example.com")

                # Active cli log disambiguates to ssh@example.com when both exist
                (log_dir / "cli-20261126_150000.log").write_text(
                    "I1126 15:00:01 server_oauth.go:226] OAuth: authenticated successfully as ssh@example.com\n",
                    encoding="utf-8",
                )
                self.assertEqual(self.es.get_active_user_email(), "ssh@example.com")

            # On SSH where Credential Manager is unavailable, falls back to file
            with (
                mock.patch("pathlib.Path.home", return_value=fake_home),
                mock.patch.object(self.es, "_read_windows_credential", return_value=None),
            ):
                self.assertEqual(self.es.get_active_user_email(), "ssh@example.com")

    def test_build_remote_url(self):
        self.assertEqual(
            self.es.build_remote_url("7c598ac2-f03d-4548-a073-aad41497bcc6-v2"),
            self.es.REMOTE_URL,
        )
        self.assertEqual(
            self.es.build_remote_url("7c598ac2-f03d-4548-a073-aad41497bcc6-v2", authuser="alice@example.com"),
            "https://antigravity.google.com/remote?path=%2Fview%2Fremote-control&authuser=alice%40example.com",
        )
        self.assertEqual(
            self.es.build_remote_url(
                "7c598ac2-f03d-4548-a073-aad41497bcc6-v2",
                "51019dc7-497c-46f1-a9b0-3326b303304a",
                "9c8f0368-9c1b-41b4-8e87-ae309004fe68",
            ),
            "https://antigravity.google.com/r/7c598ac2-f03d-4548-a073-aad41497bcc6-v2"
            "?p=c%2F51019dc7-497c-46f1-a9b0-3326b303304a%3Fproject%3D9c8f0368-9c1b-41b4-8e87-ae309004fe68",
        )
        self.assertEqual(
            self.es.build_remote_url(
                "7c598ac2-f03d-4548-a073-aad41497bcc6-v2",
                "51019dc7-497c-46f1-a9b0-3326b303304a",
                "9c8f0368-9c1b-41b4-8e87-ae309004fe68",
                authuser="alice@example.com",
            ),
            "https://antigravity.google.com/r/7c598ac2-f03d-4548-a073-aad41497bcc6-v2"
            "?p=c%2F51019dc7-497c-46f1-a9b0-3326b303304a%3Fproject%3D9c8f0368-9c1b-41b4-8e87-ae309004fe68"
            "&authuser=alice%40example.com",
        )

    def test_wait_and_open_remote_reads_new_log_and_opens_direct_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir)
            (log_dir / "cli-20261125_160000.log").write_text(
                "[remote-control-00000000-0000-0000-0000-000000000000-v2] Connection status: Connected\n",
                encoding="utf-8",
            )
            (log_dir / "cli-20261125_163251.log").write_text(
                "I1125 16:32:52.950144 734 remote_control_v2.go:2235] "
                "[remote-control-7c598ac2-f03d-4548-a073-aad41497bcc6-v2] Connection status: Connected\n",
                encoding="utf-8",
            )
            with mock.patch("time.sleep"), mock.patch("webbrowser.open") as mock_open:
                self.es.wait_and_open_remote(
                    "cli-20261125_160000.log",
                    cid="51019dc7-497c-46f1-a9b0-3326b303304a",
                    project_id="9c8f0368-9c1b-41b4-8e87-ae309004fe68",
                    log_dir=log_dir,
                    timeout_sec=5.0,
                )
                mock_open.assert_called_once_with(
                    "https://antigravity.google.com/r/7c598ac2-f03d-4548-a073-aad41497bcc6-v2"
                    "?p=c%2F51019dc7-497c-46f1-a9b0-3326b303304a%3Fproject%3D9c8f0368-9c1b-41b4-8e87-ae309004fe68"
                )
                mock_open.reset_mock()
                self.es.wait_and_open_remote(
                    "cli-20261125_160000.log",
                    cid="51019dc7-497c-46f1-a9b0-3326b303304a",
                    project_id="9c8f0368-9c1b-41b4-8e87-ae309004fe68",
                    authuser="alice@example.com",
                    log_dir=log_dir,
                    timeout_sec=5.0,
                )
                mock_open.assert_called_once_with(
                    "https://antigravity.google.com/r/7c598ac2-f03d-4548-a073-aad41497bcc6-v2"
                    "?p=c%2F51019dc7-497c-46f1-a9b0-3326b303304a%3Fproject%3D9c8f0368-9c1b-41b4-8e87-ae309004fe68"
                    "&authuser=alice%40example.com"
                )

    def test_wait_and_open_remote_prefers_auth_email_from_matched_log(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir)
            (log_dir / "cli-20261126_150000.log").write_text(
                "I1126 15:00:01 server_oauth.go:226] OAuth: authenticated successfully as old@example.com\n"
                "I1126 15:00:02 auth_manager.go:314] Logging out current user\n"
                "I1126 15:00:03 server_oauth.go:226] OAuth: authenticated successfully as fresh@example.com\n"
                "I1126 15:00:04 remote_control_v2.go:2235] "
                "[remote-control-7c598ac2-f03d-4548-a073-aad41497bcc6-v2] Connection status: Connected\n",
                encoding="utf-8",
            )
            with mock.patch("time.sleep"), mock.patch("webbrowser.open") as mock_open:
                self.es.wait_and_open_remote(
                    "cli-20261126_140000.log",
                    cid="51019dc7-497c-46f1-a9b0-3326b303304a",
                    project_id="default-cli-project",
                    authuser="stale@example.com",
                    log_dir=log_dir,
                    timeout_sec=5.0,
                )
                mock_open.assert_called_once_with(
                    "https://antigravity.google.com/r/7c598ac2-f03d-4548-a073-aad41497bcc6-v2"
                    "?p=c%2F51019dc7-497c-46f1-a9b0-3326b303304a%3Fproject%3Ddefault-cli-project"
                    "&authuser=fresh%40example.com"
                )

    def test_main_modes_default_open_remote_and_fixed(self):
        cid = "51019dc7-497c-46f1-a9b0-3326b303304a"
        pid = "9c8f0368-9c1b-41b4-8e87-ae309004fe68"
        with (
            mock.patch.object(self.es, "is_listening", return_value=True),
            mock.patch.object(self.es, "get_latest_conversation", return_value=(cid, pid)) as mock_latest,
            mock.patch.object(self.es, "get_active_user_email", return_value=""),
            mock.patch.object(self.es, "spawn_detached") as mock_spawn,
        ):
            self.es.main([])
            mock_latest.assert_not_called()
            mock_spawn.assert_not_called()

            self.es.main(["--open-remote"])
            mock_latest.assert_called_once()
            self.assertIn("--_cid", mock_spawn.call_args.args[0])
            self.assertIn(cid, mock_spawn.call_args.args[0])
            self.assertNotIn("--_authuser", mock_spawn.call_args.args[0])

            mock_spawn.reset_mock()
            with mock.patch.object(self.es, "get_active_user_email", return_value="alice@example.com"):
                self.es.main(["--open-remote"])
                spawn_args = mock_spawn.call_args.args[0]
                self.assertIn("--_authuser", spawn_args)
                self.assertEqual(spawn_args[spawn_args.index("--_authuser") + 1], "alice@example.com")

            mock_latest.reset_mock()
            mock_spawn.reset_mock()
            with mock.patch.object(self.es, "get_active_user_email", return_value="alice@example.com"):
                self.es.main(["--open-remote", "fixed"])
                mock_latest.assert_not_called()
                spawn_args = mock_spawn.call_args.args[0]
                self.assertNotIn("--_cid", spawn_args)
                self.assertIn("--_authuser", spawn_args)
                self.assertEqual(spawn_args[spawn_args.index("--_authuser") + 1], "alice@example.com")

            mock_spawn.reset_mock()
            with (
                mock.patch.object(self.es, "get_latest_conversation", return_value=("", "")),
                mock.patch.object(self.es, "get_active_user_email", return_value="alice@example.com"),
            ):
                self.es.main(["--open-remote"])
                mock_spawn.assert_called_once()
                spawn_args = mock_spawn.call_args.args[0]
                self.assertNotIn("--_cid", spawn_args)
                self.assertIn("--_authuser", spawn_args)
                self.assertEqual(spawn_args[spawn_args.index("--_authuser") + 1], "alice@example.com")

        with mock.patch.object(self.es, "wait_and_open_remote") as mock_wait:
            self.es.main([
                "--_wait-remote", "cli-20261125_160000.log",
                "--_cid", cid,
                "--_pid", pid,
                "--_authuser", "alice@example.com",
            ])
            mock_wait.assert_called_once_with(
                "cli-20261125_160000.log",
                cid=cid,
                project_id=pid,
                authuser="alice@example.com",
            )


class TestLatestCid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        agy_dir = str(Path(__file__).resolve().parent.parent)
        if agy_dir not in sys.path:
            sys.path.insert(0, agy_dir)
        try:
            import latest_cid as lc  # noqa: E402
            cls.lc = lc
        except ImportError:
            raise unittest.SkipTest("latest_cid module not found in parent directory")

    def test_prefers_valid_local_project_and_falls_back_to_latest_top_level(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "conversation_summaries.db"
            proj_dir = root / "projects"
            proj_dir.mkdir()
            (proj_dir / "default-cli-project.json").write_text("{}", encoding="utf-8")
            con = sqlite3.connect(str(db_path))
            try:
                con.execute(
                    "CREATE TABLE conversation_summaries ("
                    "conversation_id TEXT PRIMARY KEY, "
                    "project_id TEXT NOT NULL DEFAULT '', "
                    "last_modified_time DATETIME NOT NULL, "
                    "parent_conversation_id TEXT NOT NULL DEFAULT '')"
                )
                con.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                    [
                        ("aaaaaaaa-0000-0000-0000-000000000001", "default-cli-project", "2026-11-26 07:00:00+00:00", ""),
                        ("bbbbbbbb-0000-0000-0000-000000000002", "outside-of-project", "2026-11-26 08:00:00+00:00", ""),
                        ("cccccccc-0000-0000-0000-000000000003", "missing-project-id", "2026-11-26 09:00:00+00:00", ""),
                    ],
                )
                con.commit()
            finally:
                con.close()

            self.assertEqual(
                self.lc.get_latest_conversation_id(db_path, projects_dir=proj_dir),
                "aaaaaaaa-0000-0000-0000-000000000001",
            )
            empty_proj_dir = root / "empty_projects"
            empty_proj_dir.mkdir()
            self.assertEqual(
                self.lc.get_latest_conversation_id(db_path, projects_dir=empty_proj_dir),
                "cccccccc-0000-0000-0000-000000000003",
            )


if __name__ == "__main__":
    unittest.main()
