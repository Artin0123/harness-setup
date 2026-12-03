#!/usr/bin/env python3
"""All-in-one local Hub launcher, fixed-URL redirector, and telemetry/quota backend for agy --hub."""

import codecs
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path.home() / ".gemini" / "antigravity-cli"
PLUGIN_DATA_DIR = BASE_DIR / "plugin_data" / "agy-metrics"
QUOTA_DB_PATH = PLUGIN_DATA_DIR / "agy_metrics_quota.db"
CLOUDCODE_BASE = "https://daily-cloudcode-pa.googleapis.com"
CLOUDCODE_PROJECT = "aicode-consumers"
USER_AGENT = "antigravity/1.5.23"
DEFAULT_PORT = 4789

# Quota snapshot constants
WATCHER_POLL_INTERVAL_SEC = 0.5
QUOTA_RETRY_DELAYS_SEC = (2.0,)  # max 1 retry, 2s interval
_USER_INPUT_STEP_TYPE = 14

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]"
)
_HUB_URL_RE = re.compile(r"https?://[^\s/]+:(\d+)/#t=([A-Za-z0-9_-]{8,128})")


# ---------------------------------------------------------------------------
# Protobuf wire decoder (zero external deps)
# ---------------------------------------------------------------------------


def read_varint(buf: bytes, i: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, i
        shift += 7
        if shift >= 70:
            raise ValueError("Malformed protobuf varint: shift exceeds 70 bits")
    raise ValueError("Truncated protobuf varint")


def parse_pb(buf: bytes) -> dict[int, list]:
    fields: dict[int, list] = {}
    i = 0
    while i < len(buf):
        try:
            tag, i = read_varint(buf, i)
        except ValueError:
            break
        fn = tag >> 3
        wt_num = tag & 7
        if fn == 0:
            break
        fields.setdefault(fn, [])
        if wt_num == 0:
            try:
                v, i = read_varint(buf, i)
            except ValueError:
                break
            fields[fn].append(v)
        elif wt_num == 2:
            try:
                l, i = read_varint(buf, i)
            except ValueError:
                break
            if l < 0 or i + l > len(buf):
                break
            fields[fn].append(buf[i : i + l])
            i += l
        elif wt_num == 5:
            if i + 4 > len(buf):
                break
            fields[fn].append(buf[i : i + 4])
            i += 4
        elif wt_num == 1:
            if i + 8 > len(buf):
                break
            fields[fn].append(buf[i : i + 8])
            i += 8
        else:
            break
    return fields


def parse_duration(m1: dict[int, list], field_num: int) -> float | None:
    if not m1.get(field_num):
        return None
    val = m1[field_num][0]
    if not isinstance(val, (bytes, bytearray)):
        return None
    d = parse_pb(val)
    secs = d.get(1, [0])[0] if isinstance(d.get(1, [0])[0], (int, float)) else 0
    nanos = d.get(2, [0])[0] if isinstance(d.get(2, [0])[0], (int, float)) else 0
    return secs + nanos / 1e9


def _safe_str(val: Any) -> str:
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8", errors="ignore").strip()
    return str(val).strip() if val is not None else ""


def parse_gen_row(idx: int, data: bytes) -> dict | None:
    if not data:
        return None
    top = parse_pb(data)
    if 1 not in top:
        return None
    m1 = parse_pb(top[1][0])
    usage = parse_pb(m1[4][0]) if 4 in m1 else {}
    uncached_in = usage.get(2, [0])[0]
    cached_in = usage.get(5, [0])[0]
    total_out = usage.get(3, [0])[0]
    ttft = parse_duration(m1, 11)
    streaming = parse_duration(m1, 12)

    last_step_index = -1
    if 20 in m1:
        for kv_buf in m1[20]:
            if not isinstance(kv_buf, (bytes, bytearray)):
                continue
            kv = parse_pb(kv_buf)
            key = _safe_str(kv.get(1, [b""])[0])
            if key == "last_step_index" and 2 in kv:
                try:
                    last_step_index = int(_safe_str(kv[2][0]))
                except ValueError:
                    pass
                break

    tps = (
        (total_out / streaming)
        if (total_out > 0 and streaming and streaming > 0)
        else None
    )
    has_usage = 4 in m1 and (3 in usage or (ttft is not None and streaming is not None))
    if not has_usage:
        return None

    model_name = ""
    if 21 in m1 and m1[21]:
        model_name = _safe_str(m1[21][0])
    elif 19 in m1 and m1[19]:
        model_name = _safe_str(m1[19][0])

    return {
        "idx": idx,
        "lastStepIndex": last_step_index,
        "model": model_name,
        "uncachedIn": uncached_in,
        "cachedIn": cached_in,
        "totalOut": total_out,
        "duration": (ttft or 0.0) + (streaming or 0.0),
        "streaming": streaming,
        "tps": tps,
    }


def parse_step_time(meta_blob: bytes | None) -> str:
    if not meta_blob:
        return "—"
    meta = parse_pb(meta_blob)
    if 1 in meta and meta[1]:
        ts = parse_pb(meta[1][0])
        sec = ts.get(1, [None])[0]
        if isinstance(sec, int) and sec > 1_000_000_000:
            try:
                return datetime.fromtimestamp(sec).strftime("%m/%d %H:%M")
            except (OSError, OverflowError, ValueError):
                return "—"
    return "—"


def aggregate_requests(reqs: list[dict]) -> dict:
    """Sum request stats. durSum is total request time; tps uses streaming time only."""
    cached_in = sum(r["cachedIn"] for r in reqs)
    uncached_in = sum(r["uncachedIn"] for r in reqs)
    total_out = sum(r["totalOut"] for r in reqs)
    stream_sum = sum(r["streaming"] or 0.0 for r in reqs)
    return {
        "durSum": sum(r["duration"] for r in reqs),
        "cachedIn": cached_in,
        "totalIn": cached_in + uncached_in,
        "totalOut": total_out,
        "tps": (total_out / stream_sum) if (total_out > 0 and stream_sum > 0) else None,
    }


def group_by_turns(
    requests: list[dict], user_steps: list[tuple[int, str]]
) -> list[dict]:
    if not user_steps:
        return [
            {
                "turnNo": 1,
                "requestCount": len(requests),
                "model": requests[-1].get("model", ""),
                **aggregate_requests(requests),
                "time": "—",
            }
        ]

    buckets: dict[int, list[dict]] = {i: [] for i in range(len(user_steps))}
    for r in requests:
        ls = r["lastStepIndex"]
        if ls < 0:
            turn_idx = len(user_steps) - 1
        else:
            turn_idx = 0
            for i, (step_idx, _) in enumerate(user_steps):
                if ls >= step_idx:
                    turn_idx = i
                else:
                    break
        buckets[turn_idx].append(r)

    turns = []
    for i in range(len(user_steps)):
        reqs = buckets[i]
        if not reqs:
            continue
        turns.append(
            {
                "turnNo": i + 1,
                "requestCount": len(reqs),
                "model": reqs[-1].get("model", ""),
                **aggregate_requests(reqs),
                "time": user_steps[i][1],
            }
        )
    return turns[::-1]


_CONV_CACHE_LOCK = threading.Lock()
_CONV_CACHE: dict[str, tuple[int, int, int, dict]] = {}


def is_valid_cid(cid: str) -> bool:
    return bool(cid) and len(cid) <= 64 and all(c.isalnum() or c in "-_" for c in cid)


def inspect_conversation(cid: str) -> dict | None:
    if not is_valid_cid(cid):
        return None
    db_path = BASE_DIR / "conversations" / f"{cid}.db"
    if not db_path.is_file():
        return None
    try:
        db_mtime = db_path.stat().st_mtime_ns
        wal_path = db_path.with_name(db_path.name + "-wal")
        wal_mtime = wal_path.stat().st_mtime_ns if wal_path.is_file() else 0
        wal_size = 0
        if wal_mtime:
            with wal_path.open("rb") as wf:
                wal_size = wf.seek(0, os.SEEK_END)
    except OSError:
        return None

    with _CONV_CACHE_LOCK:
        cached = _CONV_CACHE.get(cid)
        if cached and cached[0] == db_mtime and cached[1] == wal_mtime and cached[2] == wal_size:
            return cached[3]

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT idx, data FROM gen_metadata ORDER BY idx ASC"
            ).fetchall()
            user_steps = [
                (r[0], parse_step_time(r[1]))
                for r in conn.execute(
                    "SELECT idx, metadata FROM steps WHERE step_type = 14 ORDER BY idx ASC"
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error:
        return None

    requests = []
    for idx, blob in rows:
        item = parse_gen_row(idx, blob)
        if item:
            requests.append(item)

    if not requests:
        result = {
            "id": cid,
            "latest": None,
            "totals": None,
            "turns": [],
        }
        with _CONV_CACHE_LOCK:
            _CONV_CACHE[cid] = (db_mtime, wal_mtime, wal_size, result)
        return result

    latest = requests[-1]
    turns = group_by_turns(requests, user_steps)
    totals = {
        "requests": len(requests),
        "uncachedIn": sum(r["uncachedIn"] for r in requests),
        **aggregate_requests(requests),
    }
    result = {
        "id": cid,
        "latest": latest,
        "totals": totals,
        "turns": turns,
    }
    with _CONV_CACHE_LOCK:
        if len(_CONV_CACHE) > 128:
            _CONV_CACHE.clear()
        _CONV_CACHE[cid] = (db_mtime, wal_mtime, wal_size, result)
    return result


def snapshot_signature() -> tuple[int, int, int]:
    conv_dir = BASE_DIR / "conversations"
    newest = 0
    count = 0
    if conv_dir.is_dir():
        try:
            with os.scandir(conv_dir) as entries:
                for entry in entries:
                    name = entry.name
                    if name.endswith(".db") or name.endswith(".db-wal"):
                        count += 1
                        try:
                            ns = entry.stat().st_mtime_ns
                            if ns > newest:
                                newest = ns
                        except OSError:
                            pass
        except OSError:
            pass
    return (count, newest, STEP_WATCHER.wal_sig())


# ---------------------------------------------------------------------------
# Direct OAuth Token Reader & CloudCode Quota Tracker
# ---------------------------------------------------------------------------


def _norm_email(val: str | None) -> str:
    return val.strip().lower() if isinstance(val, str) else ""


def _parse_iso_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        if "." in s:
            head, tail = s.split(".", 1)
            tz_pos = max(tail.find("+"), tail.find("-"))
            if tz_pos != -1:
                frac, tz = tail[:tz_pos][:6], tail[tz_pos:]
                s = f"{head}.{frac}{tz}"
            else:
                s = f"{head}.{tail[:6]}"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _read_windows_credential(target: str) -> str | None:
    if os.name != "nt":
        return None
    try:

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [
                ("Flags", wt.DWORD),
                ("Type", wt.DWORD),
                ("TargetName", wt.LPWSTR),
                ("Comment", wt.LPWSTR),
                ("LastWritten", wt.FILETIME),
                ("CredentialBlobSize", wt.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
                ("Persist", wt.DWORD),
                ("AttributeCount", wt.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wt.LPWSTR),
                ("UserName", wt.LPWSTR),
            ]

        advapi32 = ctypes.windll.advapi32
        advapi32.CredReadW.argtypes = [
            wt.LPWSTR,
            wt.DWORD,
            wt.DWORD,
            ctypes.POINTER(ctypes.POINTER(CREDENTIAL)),
        ]
        advapi32.CredReadW.restype = wt.BOOL
        advapi32.CredFree.argtypes = [ctypes.c_void_p]

        pcred = ctypes.POINTER(CREDENTIAL)()
        if not advapi32.CredReadW(target, 1, 0, ctypes.byref(pcred)):
            return None
        try:
            raw = ctypes.string_at(
                pcred.contents.CredentialBlob, pcred.contents.CredentialBlobSize
            )
            return raw.decode("utf-8", errors="ignore")
        finally:
            advapi32.CredFree(pcred)
    except Exception:
        return None


def read_oauth_token(
    base_dir: Path | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Return (access_token, expiry_iso, email) following agy ChainedAuth precedence."""
    root = base_dir or BASE_DIR
    file_cand: tuple[float, str, str | None, str | None] | None = None
    cred_cand: tuple[float, str, str | None, str | None] | None = None

    token_file = root / "antigravity-oauth-token"
    if token_file.is_file():
        try:
            parsed = json.loads(token_file.read_text(encoding="utf-8", errors="ignore"))
            tok = (parsed.get("token") or {}).get("access_token")
            if tok:
                exp_s = (parsed.get("token") or {}).get("expiry")
                file_cand = (
                    _parse_iso_ts(exp_s),
                    tok,
                    exp_s,
                    parsed.get("id_token_email"),
                )
        except Exception:
            pass

    if base_dir is None:
        raw_cred = _read_windows_credential("gemini:antigravity")
        if raw_cred:
            try:
                parsed = json.loads(raw_cred)
                tok = (parsed.get("token") or {}).get("access_token")
                if tok:
                    exp_s = (parsed.get("token") or {}).get("expiry")
                    cred_cand = (
                        _parse_iso_ts(exp_s),
                        tok,
                        exp_s,
                        parsed.get("id_token_email"),
                    )
            except Exception:
                pass

    if cred_cand and not file_cand:
        return (cred_cand[1], cred_cand[2], cred_cand[3])
    if file_cand and not cred_cand:
        return (file_cand[1], file_cand[2], file_cand[3])
    if not cred_cand and not file_cand:
        return (None, None, None)

    if _norm_email(cred_cand[3]) == _norm_email(file_cand[3]):
        best = file_cand if file_cand[0] > cred_cand[0] else cred_cand
        return (best[1], best[2], best[3])
    return (cred_cand[1], cred_cand[2], cred_cand[3])


def find_agy_executable() -> str | None:
    if os.name == "nt":
        candidates = []
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
        candidates.append(Path.home() / ".gemini" / "bin" / "agy.exe")
        for p in candidates:
            if p.is_file():
                return str(p)
    else:
        p = Path.home() / ".gemini" / "bin" / "agy"
        if p.is_file():
            return str(p)
    return shutil.which("agy")


def trigger_agy_token_refresh(timeout: float = 12.0) -> bool:
    """Invoke `agy models` hidden to refresh the OAuth access_token via refresh_token."""
    exe = find_agy_executable()
    if not exe:
        return False
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        res = subprocess.run([exe, "models"], **kwargs)
        return res.returncode == 0
    except Exception:
        return False


def model_family(model_name: str) -> str:
    """Quota is shared per family: 'gemini' (Google first-party) or '3p' (third-party)."""
    low = (model_name or "").lower()
    return "gemini" if ("gemini" in low or "orchestrator" in low) else "3p"


def parse_available_models_quota(data: dict | None) -> dict[str, float]:
    """Map CloudCode fetchAvailableModels response to {"gemini": float, "3p": float}."""
    out: dict[str, float] = {}
    models = (data or {}).get("models")
    if not isinstance(models, dict):
        return out
    for model_id, info in models.items():
        if not isinstance(info, dict):
            continue
        low = str(model_id).lower()
        if low.startswith("tab_") or low.endswith("-disabled"):
            continue
        qi = info.get("quotaInfo")
        if not isinstance(qi, dict):
            continue
        frac = qi.get("remainingFraction")
        if frac is None:
            continue
        out.setdefault(model_family(low), float(frac))
    return out


class ConversationStepWatcher:
    """Watches conversations/*.db (including -wal) for newly written user input steps (step_type=14)."""

    def __init__(self, conv_dir: Path | None = None):
        self.conv_dir = conv_dir
        self._sigs: dict[str, tuple[int, int, int, int]] = {}
        self._max_idx: dict[str, int] = {}
        self._wal_sig: int = 0

    def wal_sig(self) -> int:
        return self._wal_sig

    def _dir(self) -> Path:
        return self.conv_dir or (BASE_DIR / "conversations")

    def _scan_dbs(self) -> list[tuple[str, Path, tuple[int, int, int, int]]]:
        directory = self._dir()
        if not directory.is_dir():
            return []
        stats: dict[str, tuple[int, int]] = {}
        db_paths: dict[str, Path] = {}
        try:
            with os.scandir(directory) as entries:
                for e in entries:
                    try:
                        st = e.stat()
                    except OSError:
                        continue
                    stats[e.name] = (st.st_mtime_ns, st.st_size)
                    if e.name.endswith(".db"):
                        cid = e.name[:-3].lower()
                        if is_valid_cid(cid):
                            db_paths[cid] = Path(e.path)
        except OSError:
            return []

        found: list[tuple[str, Path, tuple[int, int, int, int]]] = []
        wal_total = 0
        for cid, p in db_paths.items():
            db_m, db_s = stats.get(p.name, (0, 0))
            wal_name = p.name + "-wal"
            wal_m, wal_s = stats.get(wal_name, (0, 0))
            if wal_name in stats:
                try:
                    with p.with_name(wal_name).open("rb") as wf:
                        wal_s = wf.seek(0, os.SEEK_END)
                except OSError:
                    pass
            wal_total += wal_s
            found.append((cid, p, (db_m, db_s, wal_m, wal_s)))
        self._wal_sig = wal_total
        return found

    @staticmethod
    def _read_max_idx(db_path: Path) -> int:
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            try:
                row = con.execute("SELECT COALESCE(MAX(idx), -1) FROM steps").fetchone()
                return int(row[0]) if row and row[0] is not None else -1
            finally:
                con.close()
        except Exception:
            return -1

    @staticmethod
    def _read_new_user_steps(db_path: Path, after_idx: int) -> tuple[list[int], int] | None:
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            try:
                rows = con.execute(
                    "SELECT idx, step_type FROM steps WHERE idx > ? ORDER BY idx ASC",
                    (after_idx,),
                ).fetchall()
            finally:
                con.close()
        except Exception:
            return None

        user_indices: list[int] = []
        max_idx = after_idx
        for idx_val, stype in rows:
            if idx_val is None:
                continue
            idx_int = int(idx_val)
            if idx_int > max_idx:
                max_idx = idx_int
            if stype is not None and int(stype) == _USER_INPUT_STEP_TYPE:
                user_indices.append(idx_int)
        return user_indices, max_idx

    def seed_existing(self) -> None:
        """Record existing conversations and their latest step index so history is not re-triggered."""
        for cid, p, sig in self._scan_dbs():
            self._sigs[cid] = sig
            self._max_idx[cid] = self._read_max_idx(p)

    def poll_events(self) -> list[tuple[str, float, str]]:
        """Return [(cid, ts, 'MM/DD HH:MM')] for newly committed user input steps."""
        dbs = self._scan_dbs()
        if not dbs:
            return []
        events: list[tuple[str, float, str]] = []
        now = time.time()
        tstr = datetime.fromtimestamp(now).strftime("%m/%d %H:%M")
        for cid, p, sig in dbs:
            if self._sigs.get(cid) == sig:
                continue
            prev_idx = self._max_idx.get(cid, -1)
            res = self._read_new_user_steps(p, prev_idx)
            if res is None:
                continue
            user_indices, new_max = res
            self._sigs[cid] = sig
            if new_max > prev_idx:
                self._max_idx[cid] = new_max
            for _ in user_indices:
                events.append((cid, now, tstr))
        return events


class QuotaTracker:
    """Event-driven pre-request quota & account tracker backed by CloudCode fetchAvailableModels and SQLite."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._cli_refresh_lock = threading.Lock()
        self._last_fetch_ts: float = 0.0
        self._last_cli_refresh_ts: float = 0.0
        self._last_token: str | None = None
        self._last_email: str = ""
        self._has_3p_quota: bool = False
        self._error: str | None = None
        self._version: int = 0
        self._in_flight_ids: set[int] = set()
        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS turn_quotas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    conversation_id TEXT NOT NULL,
                    turn_time TEXT NOT NULL,
                    expected_turn_no INTEGER NOT NULL,
                    turn_no INTEGER,
                    quotas_json TEXT,
                    account_email TEXT
                )
                """)
            cols = {
                r[1]
                for r in conn.execute("PRAGMA table_info(turn_quotas)").fetchall()
            }
            if "account_email" not in cols:
                conn.execute("ALTER TABLE turn_quotas ADD COLUMN account_email TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_conv ON turn_quotas(conversation_id)"
            )
            conn.commit()
        finally:
            conn.close()

    def mark_done(self, row_id: int) -> None:
        with self._lock:
            self._in_flight_ids.discard(row_id)

    def has_in_flight(self) -> bool:
        with self._lock:
            return bool(self._in_flight_ids)

    def sync_auth_state(self) -> bool:
        """Clear stale auth errors as soon as a new OAuth token appears (no-op when error-free)."""
        with self._lock:
            if not self._error:
                return False
            prev_tok = self._last_token
            prev_email = _norm_email(self._last_email)
        tok, _, email = read_oauth_token()
        curr_email = _norm_email(email)
        changed = bool(
            (tok and tok != prev_tok)
            or (curr_email and prev_email and curr_email != prev_email)
        )
        if not changed:
            return False
        with self._lock:
            self._last_token = tok
            if curr_email:
                self._last_email = curr_email
            self._error = None
            self._version += 1
        return True

    def _post_v1(self, path: str, token: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{CLOUDCODE_BASE}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _fetch_buckets(self, token: str) -> dict[str, float]:
        data = self._post_v1(
            "/v1internal:fetchAvailableModels",
            token,
            {"project": CLOUDCODE_PROJECT},
        )
        return parse_available_models_quota(data)

    def _try_cli_refresh_token(
        self, stale_token: str
    ) -> tuple[str | None, str | None, str | None]:
        """Auto-refresh expired OAuth token via `agy models` (rate-limited to once per 60s)."""
        with self._cli_refresh_lock:
            tok, exp, email = read_oauth_token()
            if tok and tok != stale_token:
                return (tok, exp, email)
            now = time.time()
            if now - self._last_cli_refresh_ts < 60.0:
                return (None, None, None)
            self._last_cli_refresh_ts = now
            if not trigger_agy_token_refresh():
                return (None, None, None)
            tok, exp, email = read_oauth_token()
            if tok and tok != stale_token:
                return (tok, exp, email)
            return (None, None, None)

    def _fetch_snapshot(
        self, force: bool = False, min_interval: float = 0.0, bypass_cooldown: bool = False
    ) -> tuple[dict[str, float] | None, str]:
        now = time.time()
        token, _, email = read_oauth_token()
        curr_email = _norm_email(email)
        with self._lock:
            token_changed = bool(token and token != self._last_token)
            prev_email = _norm_email(self._last_email)
            email_changed = bool(curr_email and prev_email and curr_email != prev_email)
            cooldown = 0.0 if bypass_cooldown else (2.0 if force else min_interval)
            if (
                not token_changed
                and not email_changed
                and cooldown > 0.0
                and (now - self._last_fetch_ts < cooldown)
            ):
                return None, self._last_email
            self._last_fetch_ts = now
            self._last_token = token
            if curr_email:
                self._last_email = curr_email
            if token_changed or email_changed:
                self._has_3p_quota = False

        if not token:
            with self._lock:
                self._error = "找不到 OAuth Token（請先啟動 agy 登入）"
            return None, curr_email

        buckets: dict[str, float] = {}
        err_msg: str | None = None
        try:
            buckets = self._fetch_buckets(token)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                new_tok, _, new_email = self._try_cli_refresh_token(token)
                if new_tok:
                    token = new_tok
                    if new_email:
                        curr_email = _norm_email(new_email)
                    with self._lock:
                        self._last_token = token
                        if curr_email:
                            self._last_email = curr_email
                    try:
                        buckets = self._fetch_buckets(token)
                    except urllib.error.HTTPError as e2:
                        err_msg = f"Quota API HTTP {e2.code}"
                    except Exception as e2:
                        err_msg = f"Quota API 錯誤: {e2}"
                else:
                    err_msg = "Token 已過期（自動刷新失敗，請重新登入 agy）"
            else:
                err_msg = f"Quota API HTTP {e.code}"
        except Exception as e:
            err_msg = f"Quota API 錯誤: {e}"

        if err_msg:
            with self._lock:
                self._error = err_msg
            return None, curr_email

        with self._lock:
            self._error = None
            self._has_3p_quota = "3p" in buckets
            if curr_email:
                self._last_email = curr_email
        return buckets, curr_email

    def refresh(self, force: bool = False, min_interval: float = 2.0) -> bool:
        buckets, _ = self._fetch_snapshot(force=force, min_interval=min_interval)
        if buckets is None:
            return False
        with self._lock:
            self._version += 1
        return True

    def record_pending_turn(self, cid: str, ts: float, turn_time: str) -> int:
        """Create a pending pre-request quota & account row as soon as the user sends a message."""
        info = inspect_conversation(cid)
        max_db = max((t.get("turnNo", 0) for t in (info or {}).get("turns") or []), default=0)
        with self._lock:
            acct = self._last_email or None
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(expected_turn_no), 0) FROM turn_quotas WHERE conversation_id = ? AND turn_no IS NULL",
                (cid,),
            ).fetchone()
            expected = max(max_db, row[0] if row else 0) + 1
            cur = conn.execute(
                "INSERT INTO turn_quotas (ts, conversation_id, turn_time, expected_turn_no, account_email) VALUES (?, ?, ?, ?, ?)",
                (ts, cid, turn_time, expected, acct),
            )
            conn.commit()
            row_id = int(cur.lastrowid)
        finally:
            conn.close()
        with self._lock:
            self._version += 1
            self._in_flight_ids.add(row_id)
        return row_id

    def fetch_for_pending(self, row_id: int) -> bool:
        """Fetch pre-request remaining quota & account email from local LS GetUserStatus RPC."""
        buckets, email = self._fetch_snapshot(bypass_cooldown=True)
        if not buckets:
            with self._lock:
                self._version += 1
            return False
        qmap = dict(buckets)
        acct = _norm_email(email) or None
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.execute(
                "UPDATE turn_quotas SET quotas_json = ?, account_email = COALESCE(?, account_email) WHERE id = ?",
                (json.dumps(qmap), acct, row_id),
            )
            conn.commit()
        finally:
            conn.close()
        with self._lock:
            self._version += 1
        return True

    def resolve_and_attach_turns(self, cid: str, metrics: dict | None) -> dict | None:
        """Bind pending quota rows to confirmed DB turns, prepend pending turns, and attach latest account."""
        if not cid:
            return metrics
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT id, ts, turn_time, expected_turn_no, turn_no, quotas_json, account_email "
                "FROM turn_quotas WHERE conversation_id = ? ORDER BY ts ASC, id ASC",
                (cid,),
            ).fetchall()
        finally:
            conn.close()

        if not rows:
            return metrics

        db_turns_desc = list((metrics or {}).get("turns") or [])
        db_turns_asc = sorted(db_turns_desc, key=lambda t: t.get("turnNo", 0))
        bound: dict[int, dict] = {}
        unbound: list[tuple] = []
        max_bound_id = 0
        cid_has_3p: bool | None = None
        last_account = ""
        for row_id, rts, ttime, exp_no, turn_no, qjson, acct in rows:
            if acct and isinstance(acct, str) and acct.strip():
                last_account = acct.strip()
            qmap = json.loads(qjson) if qjson else {}
            if qmap:
                cid_has_3p = "3p" in qmap
            if turn_no is not None:
                if int(turn_no) > 0:
                    bound[int(turn_no)] = qmap
                max_bound_id = max(max_bound_id, int(row_id))
            else:
                unbound.append((int(row_id), float(rts), ttime, int(exp_no), qmap))

        available_turns = [t for t in db_turns_asc if int(t.get("turnNo", 0)) not in bound]
        newly_bound: list[tuple[int, int]] = []
        matched_ids: set[int] = set()
        for t in available_turns:
            tno = int(t["turnNo"])
            ttime_db = t.get("time") or ""
            cand = next(
                (item for item in unbound if item[0] not in matched_ids and item[2] == ttime_db),
                None,
            ) or next(
                (item for item in unbound if item[0] not in matched_ids and item[3] <= tno),
                None,
            )
            if cand is not None:
                bound[tno] = cand[4]
                matched_ids.add(cand[0])
                newly_bound.append((tno, cand[0]))
                max_bound_id = max(max_bound_id, cand[0])

        still_pending: list[tuple] = []
        for item in unbound:
            if item[0] in matched_ids:
                continue
            if item[0] < max_bound_id:
                newly_bound.append((-1, item[0]))
            else:
                still_pending.append(item)

        if newly_bound:
            wconn = sqlite3.connect(self.db_path, timeout=5.0)
            try:
                wconn.executemany("UPDATE turn_quotas SET turn_no = ? WHERE id = ?", newly_bound)
                wconn.commit()
            finally:
                wconn.close()

        def _pct(qmap: dict, model_name: str) -> float | None:
            val = qmap.get(model_family(model_name))
            return round(val * 100.0, 4) if val is not None else None

        base_model = ((metrics or {}).get("latest") or {}).get("model") or ""
        turns_out: list[dict] = []
        for _, _, ttime, exp_no, qmap in reversed(still_pending):
            turns_out.append({
                "turnNo": exp_no, "pending": True, "requestCount": 1,
                "durSum": None, "tps": None, "cachedIn": None, "totalIn": None,
                "totalOut": None, "time": ttime,
                "quotaPct": _pct(qmap, base_model) if base_model else None,
            })
        for t in db_turns_desc:
            t_obj = dict(t)
            qmap = bound.get(int(t.get("turnNo", 0)))
            m_name = t.get("model") or base_model
            if qmap is not None and m_name:
                t_obj["quotaPct"] = _pct(qmap, m_name)
            turns_out.append(t_obj)

        out = dict(metrics) if metrics else {
            "id": cid, "latest": None, "totals": None, "turns": [],
        }
        out["turns"] = turns_out
        if cid_has_3p is not None:
            out["_has3pQuota"] = cid_has_3p
        if last_account:
            out["_accountEmail"] = last_account
        return out

    def error(self) -> str | None:
        with self._lock:
            return self._error

    def has_3p_quota(self) -> bool:
        with self._lock:
            return self._has_3p_quota

    def version(self) -> int:
        with self._lock:
            return self._version


# ---------------------------------------------------------------------------
# Hub State & Fixed-URL Redirector
# ---------------------------------------------------------------------------


def extract_hub_endpoint(line: str) -> tuple[int, str] | None:
    """Extract (port, token) from an `agy --hub` output line containing `http://...:<port>/#t=<token>`."""
    clean = _ANSI_RE.sub("", line or "")
    m = _HUB_URL_RE.search(clean)
    if not m:
        return None
    try:
        return int(m.group(1)), m.group(2)
    except ValueError:
        return None


def parse_host_header(host_header: str | None) -> str:
    """Extract hostname/IP (without port) from an HTTP Host header, preserving IPv6 brackets."""
    raw = (host_header or "").strip()
    if not raw:
        return "localhost"
    if raw.startswith("["):
        end = raw.find("]")
        return raw[: end + 1] if end != -1 else "localhost"
    if ":" in raw:
        host, maybe_port = raw.rsplit(":", 1)
        if maybe_port.isdigit() and host:
            return host
    return raw


def build_hub_redirect_url(
    host_header: str | None, hub_port: int, hub_token: str, query: str = ""
) -> str:
    host = parse_host_header(host_header)
    qs = f"?{query}" if query else ""
    return f"http://{host}:{hub_port}/{qs}#t={hub_token}"


def detect_lan_ipv4() -> str:
    """Best-effort local LAN IPv4 address for display only."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return ""


class HubState:
    def __init__(self):
        self._lock = threading.Lock()
        self._port: int | None = None
        self._token: str = ""

    def update(self, port: int, token: str) -> bool:
        with self._lock:
            changed = (self._port != port) or (self._token != token)
            self._port = port
            self._token = token
            return changed

    def get(self) -> tuple[int | None, str]:
        with self._lock:
            return self._port, self._token


QUOTA_TRACKER = QuotaTracker(QUOTA_DB_PATH)
STEP_WATCHER = ConversationStepWatcher()
HUB_STATE = HubState()


def start_quota_watcher() -> None:
    """Background watcher. Polls conversations/*.db for new user input steps (step_type=14)."""
    STEP_WATCHER.seed_existing()

    def _fetch_worker(row_id: int) -> None:
        try:
            if QUOTA_TRACKER.fetch_for_pending(row_id):
                return
            for delay in QUOTA_RETRY_DELAYS_SEC:
                time.sleep(delay)
                if QUOTA_TRACKER.fetch_for_pending(row_id):
                    return
        except Exception:
            pass
        finally:
            QUOTA_TRACKER.mark_done(row_id)

    def _loop():
        last_auth_check = 0.0
        while True:
            time.sleep(WATCHER_POLL_INTERVAL_SEC)
            try:
                for cid, ts, tstr in STEP_WATCHER.poll_events():
                    row_id = QUOTA_TRACKER.record_pending_turn(cid, ts, tstr)
                    threading.Thread(target=_fetch_worker, args=(row_id,), daemon=True).start()
                now_mono = time.monotonic()
                if now_mono - last_auth_check >= 1.0:
                    last_auth_check = now_mono
                    QUOTA_TRACKER.sync_auth_state()
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True).start()


def get_active_payload(requested_cid: str = "", force_refresh: bool = False) -> dict:
    if force_refresh:
        QUOTA_TRACKER.refresh(force=True)

    cid = requested_cid.strip().lower()
    conv_meta = None
    if is_valid_cid(cid):
        conv_meta = {"id": cid}
    else:
        cid = ""

    metrics = inspect_conversation(cid) if cid else None
    resolved_metrics = QUOTA_TRACKER.resolve_and_attach_turns(cid, metrics)
    cid_has_3p = (
        resolved_metrics.pop("_has3pQuota", None)
        if isinstance(resolved_metrics, dict)
        else None
    )
    account_email = (
        resolved_metrics.pop("_accountEmail", "")
        if isinstance(resolved_metrics, dict)
        else ""
    )

    return {
        "conversation": conv_meta,
        "metrics": resolved_metrics,
        "accountEmail": account_email,
        "quota": {
            "error": QUOTA_TRACKER.error(),
            "has3pQuota": QUOTA_TRACKER.has_3p_quota() if cid_has_3p is None else cid_has_3p,
        },
    }


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------


_WAITING_HTML = (
    "<!doctype html><meta charset='utf-8'><meta http-equiv='refresh' content='1'>"
    "<title>agy-metrics</title>"
    "<body style='background:#0f1117;color:#e6e9f0;font-family:system-ui;display:grid;"
    "place-items:center;height:100vh;margin:0'><div>正在等待 agy --hub 啟動...</div></body>"
).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send(self, code: int, content_type: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_hub_redirect(self, query: str = ""):
        hub_port, hub_token = HUB_STATE.get()
        if hub_port and hub_token:
            target = build_hub_redirect_url(
                self.headers.get("Host"), hub_port, hub_token, query=query
            )
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self._send(503, "text/html; charset=utf-8", _WAITING_HTML)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/":
            self._send_hub_redirect(parsed.query)
        elif parsed.path == "/api/active":
            cid = (
                qs.get("id", [""])[0]
                or qs.get("cid", [""])[0]
                or qs.get("conversation_id", [""])[0]
            )
            force = qs.get("refresh", ["0"])[0] in ("1", "true")
            data = get_active_payload(requested_cid=cid, force_refresh=force)
            self._send(
                200,
                "application/json; charset=utf-8",
                json.dumps(data, ensure_ascii=False).encode("utf-8"),
            )
        elif parsed.path == "/api/ping":
            sig = snapshot_signature()
            token = f"{sig[0]}:{sig[1]}:{sig[2]}:{QUOTA_TRACKER.version()}"
            self._send(
                200,
                "application/json; charset=utf-8",
                json.dumps({"token": token}).encode("utf-8"),
            )
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not Found")


class _HubHttpServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


# ---------------------------------------------------------------------------
# Hub Process Launcher & Lifecycle
# ---------------------------------------------------------------------------


_CDE_ENV_KEYS = (
    "CLOUD_WORKSTATIONS",
    "GOOGLE_CLOUD_WORKSTATIONS",
    "CLOUD_SHELL",
    "ANTIGRAVITY_CDE",
)
_OPEN_BROWSER_ENV_KEY = "AGY_METRICS_OPEN_BROWSER"


def is_cde_mode(env: dict[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    return any(src.get(k) == "true" for k in _CDE_ENV_KEYS)


def should_open_browser(env: dict[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    return (src.get(_OPEN_BROWSER_ENV_KEY) or "").strip().lower() in ("1", "true", "yes", "on")


def build_hub_command(exe: str, extra_args: list[str]) -> list[str]:
    has_hub = any(a == "--hub" or a.startswith("--hub=") for a in extra_args)
    return [exe, *extra_args] if has_hub else [exe, "--hub", *extra_args]


def build_hub_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["AGY_ENABLE_HUB"] = "1"
    env.pop(_OPEN_BROWSER_ENV_KEY, None)
    return env


def _drain_in_flight_quota(max_wait: float = 5.0) -> None:
    deadline = time.monotonic() + max_wait
    while QUOTA_TRACKER.has_in_flight() and time.monotonic() < deadline:
        time.sleep(0.1)


def _terminate_proc(proc: Any) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class _WinConPtyProcess:
    """Minimal zero-dependency Windows ConPTY wrapper so `agy --hub` sees a TTY and prints its banner."""

    _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
    _EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    _CREATE_UNICODE_ENVIRONMENT = 0x00000400
    _STARTF_USESTDHANDLES = 0x00000100
    _STILL_ACTIVE = 259

    def __init__(self, cmd: list[str], env: dict[str, str]):
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32 = k32
        self._closed = False

        class COORD(ctypes.Structure):
            _fields_ = [("X", wt.SHORT), ("Y", wt.SHORT)]

        class STARTUPINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
                ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
                ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
                ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
                ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
                ("lpAttributeList", ctypes.c_void_p),
            ]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
                ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD),
            ]

        # Explicit 64-bit-safe signatures for Win32 ConPTY & process APIs
        k32.CreatePipe.argtypes = [
            ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), ctypes.c_void_p, wt.DWORD,
        ]
        k32.CreatePipe.restype = wt.BOOL
        k32.CreatePseudoConsole.argtypes = [
            COORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE),
        ]
        k32.CreatePseudoConsole.restype = ctypes.c_long
        k32.ClosePseudoConsole.argtypes = [wt.HANDLE]
        k32.ClosePseudoConsole.restype = None
        k32.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t),
        ]
        k32.InitializeProcThreadAttributeList.restype = wt.BOOL
        k32.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p,
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
        ]
        k32.UpdateProcThreadAttribute.restype = wt.BOOL
        k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        k32.DeleteProcThreadAttributeList.restype = None
        k32.CreateProcessW.argtypes = [
            wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL,
            wt.DWORD, ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
        ]
        k32.CreateProcessW.restype = wt.BOOL
        k32.PeekNamedPipe.argtypes = [
            wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
            ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
        ]
        k32.PeekNamedPipe.restype = wt.BOOL
        k32.ReadFile.argtypes = [
            wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
        ]
        k32.ReadFile.restype = wt.BOOL
        k32.WriteFile.argtypes = [
            wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
        ]
        k32.WriteFile.restype = wt.BOOL
        k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        k32.GetExitCodeProcess.restype = wt.BOOL
        k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        k32.TerminateProcess.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL

        in_r, in_w = wt.HANDLE(), wt.HANDLE()
        out_r, out_w = wt.HANDLE(), wt.HANDLE()
        if not k32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0):
            raise OSError(f"CreatePipe(in) failed: {ctypes.get_last_error()}")
        if not k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0):
            k32.CloseHandle(in_r)
            k32.CloseHandle(in_w)
            raise OSError(f"CreatePipe(out) failed: {ctypes.get_last_error()}")

        hpc = wt.HANDLE()
        hr = k32.CreatePseudoConsole(COORD(120, 30), in_r, out_w, 0, ctypes.byref(hpc))
        k32.CloseHandle(in_r)
        k32.CloseHandle(out_w)
        if hr != 0:
            k32.CloseHandle(in_w)
            k32.CloseHandle(out_r)
            raise OSError(f"CreatePseudoConsole failed: HRESULT={hr}")

        attr_size = ctypes.c_size_t(0)
        k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not k32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            k32.ClosePseudoConsole(hpc)
            k32.CloseHandle(in_w)
            k32.CloseHandle(out_r)
            raise OSError(f"InitializeProcThreadAttributeList failed: {ctypes.get_last_error()}")

        if not k32.UpdateProcThreadAttribute(
            attr_buf, 0, self._PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
            hpc, ctypes.sizeof(wt.HANDLE), None, None,
        ):
            k32.DeleteProcThreadAttributeList(attr_buf)
            k32.ClosePseudoConsole(hpc)
            k32.CloseHandle(in_w)
            k32.CloseHandle(out_r)
            raise OSError(f"UpdateProcThreadAttribute failed: {ctypes.get_last_error()}")

        si = STARTUPINFOEXW()
        si.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.dwFlags = self._STARTF_USESTDHANDLES
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)
        pi = PROCESS_INFORMATION()

        cmd_line = subprocess.list2cmdline(cmd)
        env_block = "\0".join(f"{k}={v}" for k, v in env.items()) + "\0\0"
        env_buf = ctypes.create_unicode_buffer(env_block)
        ok = k32.CreateProcessW(
            None,
            ctypes.create_unicode_buffer(cmd_line),
            None,
            None,
            False,
            self._EXTENDED_STARTUPINFO_PRESENT | self._CREATE_UNICODE_ENVIRONMENT,
            env_buf,
            None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        k32.DeleteProcThreadAttributeList(attr_buf)
        if not ok:
            err = ctypes.get_last_error()
            k32.ClosePseudoConsole(hpc)
            k32.CloseHandle(in_w)
            k32.CloseHandle(out_r)
            raise OSError(f"CreateProcessW failed: {err}")

        k32.CloseHandle(pi.hThread)
        self._hpc = hpc
        self._in_w = in_w
        self._out_r = out_r
        self._hproc = pi.hProcess
        self.pid = pi.dwProcessId

    def iter_lines(self):
        buf = ctypes.create_string_buffer(4096)
        nread = wt.DWORD()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        while True:
            avail = wt.DWORD()
            has_data = self._k32.PeekNamedPipe(
                self._out_r, None, 0, None, ctypes.byref(avail), None
            )
            if has_data and avail.value > 0:
                to_read = min(4096, avail.value)
                if self._k32.ReadFile(self._out_r, buf, to_read, ctypes.byref(nread), None) and nread.value > 0:
                    chunk = decoder.decode(buf.raw[: nread.value])
                    chunk = chunk.replace("\r\n", "\n").replace("\r", "\n")
                    pending += chunk
                    while "\n" in pending:
                        line, pending = pending.split("\n", 1)
                        yield _ANSI_RE.sub("", line) + "\n"
                    continue
            if self.poll() is not None:
                tail = decoder.decode(b"", final=True)
                if tail:
                    pending += tail.replace("\r\n", "\n").replace("\r", "\n")
                if pending:
                    yield _ANSI_RE.sub("", pending) + "\n"
                break
            time.sleep(0.05)

    def poll(self) -> int | None:
        if self._closed:
            return 0
        code = wt.DWORD()
        if not self._k32.GetExitCodeProcess(self._hproc, ctypes.byref(code)):
            return 0
        return None if code.value == self._STILL_ACTIVE else int(code.value)

    def wait(self, timeout: float | None = None) -> int:
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        while True:
            rc = self.poll()
            if rc is not None:
                return rc
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("agy --hub", timeout)
            time.sleep(0.1)

    def terminate(self) -> None:
        if self._closed:
            return
        # Send Ctrl-C through ConPTY first for graceful shutdown
        written = wt.DWORD()
        try:
            self._k32.WriteFile(self._in_w, b"\x03", 1, ctypes.byref(written), None)
        except Exception:
            pass

    def kill(self) -> None:
        if self._closed:
            return
        try:
            self._k32.TerminateProcess(self._hproc, 1)
        except Exception:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for fn, handle in (
            (self._k32.ClosePseudoConsole, self._hpc),
            (self._k32.CloseHandle, self._in_w),
            (self._k32.CloseHandle, self._out_r),
            (self._k32.CloseHandle, self._hproc),
        ):
            try:
                fn(handle)
            except Exception:
                pass


class _PosixPtyProcess:
    """POSIX PTY wrapper using Python stdlib `pty`."""

    def __init__(self, cmd: list[str], env: dict[str, str]):
        import pty

        master_fd, slave_fd = pty.openpty()
        self._master_fd = master_fd
        try:
            self._proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
        finally:
            os.close(slave_fd)

    def iter_lines(self):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        while True:
            try:
                data = os.read(self._master_fd, 4096)
            except OSError:
                break
            if not data:
                break
            chunk = decoder.decode(data).replace("\r\n", "\n").replace("\r", "\n")
            pending += chunk
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                yield _ANSI_RE.sub("", line) + "\n"
        tail = decoder.decode(b"", final=True)
        if tail:
            pending += tail.replace("\r\n", "\n").replace("\r", "\n")
        if pending:
            yield _ANSI_RE.sub("", pending) + "\n"

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self._proc.wait(timeout=timeout)

    def terminate(self) -> None:
        self._proc.terminate()

    def kill(self) -> None:
        self._proc.kill()

    def close(self) -> None:
        try:
            os.close(self._master_fd)
        except OSError:
            pass


def _spawn_hub_tty(cmd: list[str], env: dict[str, str]):
    if os.name == "nt":
        return _WinConPtyProcess(cmd, env)
    return _PosixPtyProcess(cmd, env)


def main(argv: list[str] | None = None) -> int:
    extra_args = list(sys.argv[1:] if argv is None else argv)

    lan_mode = is_cde_mode()
    host = "0.0.0.0" if lan_mode else "127.0.0.1"

    exe = find_agy_executable()
    if not exe:
        print(
            "[agy-metrics] Error: agy executable not found in PATH or default install locations.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    try:
        server = _HubHttpServer((host, DEFAULT_PORT), Handler)
    except OSError as e:
        print(
            f"[agy-metrics] Error: cannot bind http://{host}:{DEFAULT_PORT} ({e}). "
            "Is another agy-metrics server already running?",
            file=sys.stderr,
            flush=True,
        )
        return 1

    start_quota_watcher()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    fixed_local_url = f"http://localhost:{DEFAULT_PORT}"
    lan_ip = detect_lan_ipv4() if lan_mode else ""
    open_browser = should_open_browser()
    browser_opened = False

    cmd = build_hub_command(exe, extra_args)
    env = build_hub_env()
    proc = _spawn_hub_tty(cmd, env)

    def _on_signal(_signum, _frame):
        _terminate_proc(proc)

    for sig_name in ("SIGTERM",):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass

    def _pump_output() -> None:
        nonlocal browser_opened
        for line in proc.iter_lines():
            sys.stdout.write(line)
            sys.stdout.flush()
            endpoint = extract_hub_endpoint(line)
            if endpoint is not None:
                hub_port, hub_token = endpoint
                if HUB_STATE.update(hub_port, hub_token):
                    print(f"  ➜  Fixed URL (local):     {fixed_local_url}", flush=True)
                    if lan_ip:
                        print(f"  ➜  Fixed URL (LAN):       http://{lan_ip}:{DEFAULT_PORT}", flush=True)
                    if open_browser and not browser_opened:
                        browser_opened = True
                        threading.Thread(
                            target=webbrowser.open,
                            args=(fixed_local_url,),
                            daemon=True,
                        ).start()

    pump_thread = threading.Thread(target=_pump_output, daemon=True)
    pump_thread.start()

    rc = 0
    try:
        rc = proc.wait()
        pump_thread.join(timeout=1.0)
    except KeyboardInterrupt:
        _terminate_proc(proc)
        pump_thread.join(timeout=1.0)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.close()
        _drain_in_flight_quota()
        server.shutdown()
        server.server_close()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
