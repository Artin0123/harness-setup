#!/usr/bin/env python3
"""Local telemetry & Quota Tracker backend for the agy-metrics userscript."""

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path.home() / ".gemini" / "antigravity-cli"
PLUGIN_DATA_DIR = BASE_DIR / "plugin_data" / "agy-metrics"
QUOTA_DB_PATH = PLUGIN_DATA_DIR / "agy_metrics_quota.db"
CLOUDCODE_BASE = "https://daily-cloudcode-pa.googleapis.com"
USER_AGENT = "antigravity/1.5.20"

# Quota accounting constants
QUOTA_WINDOWS = {
    "5h": 5 * 3600,
    "weekly": 7 * 24 * 3600,
}  # window name -> length in seconds
WINDOW_ROLLOVER_SEC = (
    3600.0  # a resetTime shift larger than this means the quota window was replaced
)
WINDOW_START_SLACK_SEC = (
    60.0  # tolerance when deciding that a new window began after the previous poll
)
QUOTA_POLL_BACKOFF_SEC = (
    6.0,
    4.0,
    4.0,
    6.0,
)  # poll at +6s, then every 3s up to 20s total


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

    max_ctx = 0
    if 9 in m1:
        m9 = parse_pb(m1[9][0])
        if 10 in m9:
            m10 = parse_pb(m9[10][0])
            max_ctx = m10.get(4, [0])[0]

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

    total_ctx = uncached_in + cached_in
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
        "contextTokens": total_ctx,
        "maxContextTokens": max_ctx,
        "totalOut": total_out,
        "duration": (ttft or 0.0)
        + (streaming or 0.0),  # time to first token + streaming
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
    """Sum request stats. durSum is total request time; tps uses streaming time only (pure generation speed)."""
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
                "startReq": 1,
                "endReq": len(requests),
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
    cum_reqs = 0
    for i in range(len(user_steps)):
        reqs = buckets[i]
        if not reqs:
            continue
        start_req = cum_reqs + 1
        cum_reqs += len(reqs)
        turns.append(
            {
                "turnNo": i + 1,
                "requestCount": len(reqs),
                "startReq": start_req,
                "endReq": cum_reqs,
                **aggregate_requests(reqs),
                "time": user_steps[i][1],
            }
        )
    return turns[::-1]


_CONV_CACHE_LOCK = threading.Lock()
_CONV_CACHE: dict[str, tuple[int, int, dict]] = {}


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
    except OSError:
        return None

    with _CONV_CACHE_LOCK:
        cached = _CONV_CACHE.get(cid)
        if cached and cached[0] == db_mtime and cached[1] == wal_mtime:
            return cached[2]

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
            "mtimeMs": int(db_mtime / 1_000_000),
        }
        with _CONV_CACHE_LOCK:
            _CONV_CACHE[cid] = (db_mtime, wal_mtime, result)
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
        "mtimeMs": int(db_mtime / 1_000_000),
    }
    with _CONV_CACHE_LOCK:
        if len(_CONV_CACHE) > 128:
            _CONV_CACHE.clear()
        _CONV_CACHE[cid] = (db_mtime, wal_mtime, result)
    return result


def snapshot_signature() -> tuple:
    conv_dir = BASE_DIR / "conversations"
    newest = 0
    count = 0
    newest_cid = ""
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
                                newest_cid = name.split(".", 1)[0]
                        except OSError:
                            pass
        except OSError:
            pass
    sum_db = BASE_DIR / "conversation_summaries.db"
    sum_ns = 0
    if sum_db.is_file():
        try:
            sum_ns = sum_db.stat().st_mtime_ns
        except OSError:
            pass
    return (count, newest, sum_ns, newest_cid)


# ---------------------------------------------------------------------------
# Direct OAuth Token Reader & v1internal Quota Tracker (Scheme D)
# ---------------------------------------------------------------------------


def _parse_iso_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # Trim sub-microsecond nanoseconds if present (e.g. .8819952+08:00)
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


_AUTH_EMAIL_RE = re.compile(
    r"authenticated successfully as ([^\s@,;)\]]+@[^\s@,;)\]]+)"
)
_SEND_CID_RE = re.compile(
    r"SEND_USER_CASCADE_MESSAGE_LATENCY\b.*?cascade_id:([0-9a-fA-F-]{8,64})"
)
_LOGOUT_MARKER = "Logging out current user"
_CLI_LOG_CACHE: dict[str, tuple[int, int, dict[str, str], str]] = {}
_CLI_LOG_CACHE_LOCK = threading.Lock()


def _norm_email(val: str | None) -> str:
    return val.strip().lower() if isinstance(val, str) else ""


def _parse_cli_log_cached(log_file: Path) -> tuple[dict[str, str], str]:
    """Parse a single agy cli-*.log into ({cid_lower: last_request_email}, final_auth_email)."""
    try:
        st = log_file.stat()
    except OSError:
        return {}, ""
    key = str(log_file)
    with _CLI_LOG_CACHE_LOCK:
        cached = _CLI_LOG_CACHE.get(key)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2], cached[3]

    try:
        text = log_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}, ""

    conv_emails: dict[str, str] = {}
    cur_email = ""
    for line in text.splitlines():
        if _LOGOUT_MARKER in line:
            cur_email = ""
            continue
        if "authenticated successfully as" in line:
            m_auth = _AUTH_EMAIL_RE.search(line)
            if m_auth:
                cur_email = m_auth.group(1).strip().rstrip(".")
                continue
        if cur_email and "cascade_id:" in line:
            m_cid = _SEND_CID_RE.search(line)
            if m_cid:
                conv_emails[m_cid.group(1).lower()] = cur_email

    with _CLI_LOG_CACHE_LOCK:
        if len(_CLI_LOG_CACHE) > 512:
            _CLI_LOG_CACHE.clear()
        _CLI_LOG_CACHE[key] = (st.st_mtime_ns, st.st_size, conv_emails, cur_email)
    return conv_emails, cur_email


def get_latest_cli_log_email(log_dir: Path | None = None, limit: int = 10) -> str:
    """Return the most recent authenticated account email seen in agy cli-*.log files."""
    directory = log_dir or (BASE_DIR / "log")
    if not directory.is_dir():
        return ""
    logs = sorted(directory.glob("cli-*.log"), key=lambda p: p.name, reverse=True)[
        :limit
    ]
    for log_file in logs:
        _, final_email = _parse_cli_log_cached(log_file)
        if final_email:
            return final_email
    return ""


def get_conversation_last_account(cid: str, log_dir: Path | None = None) -> str:
    """Return the Google account email used for the latest user request of `cid` from agy cli-*.log."""
    target = (cid or "").strip().lower()
    if not target:
        return ""
    directory = log_dir or (BASE_DIR / "log")
    if not directory.is_dir():
        return ""
    logs = sorted(directory.glob("cli-*.log"), key=lambda p: p.name, reverse=True)
    for log_file in logs:
        conv_emails, _ = _parse_cli_log_cached(log_file)
        email = conv_emails.get(target)
        if email:
            return email
    return ""


def read_oauth_token(
    base_dir: Path | None = None,
    log_dir: Path | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Return (access_token, expiry_iso, email) following agy ChainedAuth precedence.

    Prefers Windows Credential Manager (keyring) on desktop and falls back to
    `antigravity-oauth-token` (SSH). When both exist with different emails,
    disambiguates using the latest active cli-*.log auth event.
    """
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
        _, tok, exp_s, email = cred_cand
        return (tok, exp_s, email)
    if file_cand and not cred_cand:
        _, tok, exp_s, email = file_cand
        return (tok, exp_s, email)
    if not cred_cand and not file_cand:
        return (None, None, None)

    if _norm_email(cred_cand[3]) == _norm_email(file_cand[3]):
        best = file_cand if file_cand[0] > cred_cand[0] else cred_cand
        return (best[1], best[2], best[3])

    resolved_log_dir = log_dir if log_dir is not None else (root / "log")
    log_email = _norm_email(get_latest_cli_log_email(resolved_log_dir))
    if log_email and log_email == _norm_email(file_cand[3]):
        return (file_cand[1], file_cand[2], file_cand[3])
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


def _win32_list_agy_pids() -> list[int]:
    """Return PIDs of all running agy.exe processes via Win32 Toolhelp32 snapshot."""
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", wt.LONG),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wt.BOOL
    k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.CloseHandle.restype = wt.BOOL

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE or not snap:
        return []
    pids: list[int] = []
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                if pe.szExeFile.lower() == "agy.exe":
                    pids.append(pe.th32ProcessID)
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return pids


def model_family(model_name: str) -> str:
    """Quota is shared per family: 'gemini' or '3p' (Claude / GPT)."""
    low = (model_name or "").lower()
    return (
        "3p"
        if any(k in low for k in ("claude", "opus", "sonnet", "gpt", "3p"))
        else "gemini"
    )


def parse_quota_groups(groups: list | None) -> dict[str, dict]:
    """Map API quota groups to {"<family>-<window>": {"remainingFraction", "resetTime"}}."""
    out: dict[str, dict] = {}
    for g in groups or []:
        name = str(g.get("displayName") or g.get("name") or "").lower()
        if "gemini" in name:
            family = "gemini"
        elif any(k in name for k in ("claude", "gpt", "3p")):
            family = "3p"
        else:
            continue
        for b in g.get("buckets", []):
            window = b.get("window")
            frac = b.get("remainingFraction")
            if frac is None:
                frac = b.get("remaining_fraction")
            if frac is None or window not in QUOTA_WINDOWS:
                continue
            out.setdefault(
                f"{family}-{window}",
                {
                    "remainingFraction": float(frac),
                    "resetTime": b.get("resetTime") or b.get("reset_time") or "",
                },
            )
    return out


def is_new_window(prev: dict, reset_ts: float) -> bool:
    """resetTime moved by more than an hour (either direction): the quota window was replaced."""
    return (
        prev["resetTs"] > 0
        and reset_ts > 0
        and abs(reset_ts - prev["resetTs"]) > WINDOW_ROLLOVER_SEC
    )


def window_usage(window: str, prev: dict, fraction: float, reset_ts: float) -> float:
    """Quota fraction consumed since the previous poll of one bucket.

    prev["fraction"] is the lowest remaining fraction seen in the current window. The API sometimes
    flips between two slightly different values, so a rise is noise: only going below that lowest
    value counts as consumption (35% -> 36% -> 34% consumes 1%; 99.0% -> 99.9% -> 99.0% consumes 0).

    When the window was replaced the old window's leftover is unknowable and ignored. The new
    window's usage (1 - remaining) counts only if it provably began after the previous poll
    (start = resetTime - length); otherwise nothing is counted.
    e.g. 37% -> 35% -> 100% -> 97% consumes 2% + 0% + 3% = 5%.
    """
    if is_new_window(prev, reset_ts):
        if (
            reset_ts - QUOTA_WINDOWS[window]
            >= prev["polledAt"] - WINDOW_START_SLACK_SEC
        ):
            return max(0.0, 1.0 - fraction)
        return 0.0
    return max(0.0, prev["fraction"] - fraction)


class QuotaTracker:
    """Event-driven direct v1internal quota fetcher & per-conversation usage tracker."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._cli_refresh_lock = threading.Lock()
        self._last_cli_refresh_ts: float = 0.0
        self._last_fetch_ts: float = 0.0
        self._last_token: str | None = None
        self._last_email: str | None = None
        self._error: str | None = None
        self._version: int = 0
        self._drop_version: int = 0

        # conversation id -> last seen request count (detects new requests)
        self._conv_requests: dict[str, int] = {}
        # Latest conversation activity that quota drops are charged to:
        # {"cid", "reqCount", "family"}
        self._active: dict | None = None
        # bucket key -> {"fraction", "resetTs", "polledAt"} from the previous poll
        self._baseline: dict[str, dict] = {}

        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            # One row per observed quota drop, charged to a conversation's request.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS quota_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    conversation_id TEXT NOT NULL,
                    window TEXT NOT NULL,
                    req_count INTEGER NOT NULL,
                    used_fraction REAL NOT NULL
                )
                """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_qu_conv ON quota_usage(conversation_id)"
            )
            conn.commit()
        finally:
            conn.close()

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

    def record_conversation_activity(self, cid: str) -> bool:
        """Note a conversation's latest request count. Returns True if new requests appeared,
        in which case later quota drops are charged to that conversation's newest request.
        A conversation never seen before counts from zero, so its very first request is charged.
        """
        if not cid:
            return False
        info = inspect_conversation(cid)
        if not info or not info.get("totals") or not info.get("latest"):
            return False
        requests = info["totals"]["requests"]
        family = model_family(info["latest"].get("model", ""))
        with self._lock:
            prev = self._conv_requests.get(cid, 0)
            self._conv_requests[cid] = requests
            if requests <= prev:
                return False
            self._active = {"cid": cid, "reqCount": requests, "family": family}
            return True

    def clear_active(self) -> None:
        """Stop attributing future quota drops once the current request's polling finishes."""
        with self._lock:
            self._active = None

    def has_auth_change(self) -> bool:
        with self._lock:
            prev_tok = self._last_token
            prev_email = _norm_email(self._last_email)
            errored = bool(self._error)
        tok, _, email = read_oauth_token()
        curr_email = _norm_email(email)
        if curr_email and prev_email and curr_email != prev_email:
            return True
        if errored and tok and tok != prev_tok:
            return True
        return False

    def _fetch_buckets_from_ls(self) -> dict[str, dict] | None:
        """Fetch quota groups from the local Antigravity Language Server RPC, or None."""
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        if not ls_addr or not csrf:
            return None
        try:
            req = urllib.request.Request(
                f"http://{ls_addr}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary",
                data=b"{}",
                headers={
                    "x-antigravity-csrf-token": csrf,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return parse_quota_groups(data.get("response", {}).get("groups")) or None
        except Exception:
            return None

    def _fetch_buckets(self, token: str) -> dict[str, dict]:
        # 1. Prefer the local Language Server (fast, complete dual-window data)
        buckets = self._fetch_buckets_from_ls() or {}
        if len(buckets) == 4:
            return buckets

        # 2. Fill the gaps from Google Cloud Code retrieveUserQuotaSummary
        try:
            summary = self._post_v1("/v1internal:retrieveUserQuotaSummary", token, {})
            for key, val in parse_quota_groups(summary.get("groups")).items():
                buckets.setdefault(key, val)
        except urllib.error.HTTPError as he:
            if he.code == 401 or not buckets:
                raise
        except Exception:
            if not buckets:
                raise
        return buckets

    def _try_cli_refresh_token(
        self, stale_token: str
    ) -> tuple[str | None, str | None, str | None]:
        """Auto-refresh expired OAuth token via `agy models` (rate-limited to once per 60s)."""
        with self._cli_refresh_lock:
            # Check if another thread or agy already refreshed the token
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

    def refresh(self, force: bool = False, min_interval: float = 2.0) -> bool:
        now = time.time()
        token, expiry, email = read_oauth_token()
        with self._lock:
            token_changed = bool(token and token != self._last_token)
            curr_email = _norm_email(email)
            prev_email = _norm_email(self._last_email)
            email_changed = bool(curr_email and prev_email and curr_email != prev_email)
            cooldown = 2.0 if force else min_interval
            if (
                not token_changed
                and not email_changed
                and (now - self._last_fetch_ts < cooldown)
            ):
                return False
            self._last_fetch_ts = now
            self._last_token = token

        if not token:
            with self._lock:
                self._error = "找不到 OAuth Token（請先啟動 agy 登入）"
            return False

        buckets: dict[str, dict] = {}
        err_msg: str | None = None

        try:
            buckets = self._fetch_buckets(token)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                new_tok, new_exp, new_email = self._try_cli_refresh_token(token)
                if new_tok:
                    token, expiry, email = new_tok, new_exp, new_email
                    with self._lock:
                        self._last_token = token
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
            return False

        with self._lock:
            self._error = None
            self._version += 1
            curr_email = _norm_email(email)
            prev_email = _norm_email(self._last_email)
            account_switched = bool(
                curr_email and prev_email and curr_email != prev_email
            )
            if curr_email:
                self._last_email = curr_email
            if account_switched:
                # Another account has unrelated quota: restart every baseline, charge nothing.
                self._conv_requests.clear()
                self._active = None
                self._baseline = {}
            rows = self._apply_poll(buckets, time.time())
            if {"5h", "weekly"}.issubset({r[2] for r in rows}):
                self._drop_version = self._version

        if rows:
            conn = sqlite3.connect(self.db_path, timeout=5.0)
            try:
                conn.executemany(
                    "INSERT INTO quota_usage (ts, conversation_id, window, req_count, used_fraction) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()
        return True

    def _apply_poll(self, buckets: dict[str, dict], now: float) -> list[tuple]:
        """Compare a fresh poll with the previous one and return quota_usage rows to store.
        Always advances the baselines. Caller must hold self._lock."""
        active = self._active
        rows: list[tuple] = []
        for key, info in buckets.items():
            family, window = key.split("-", 1)
            frac = info["remainingFraction"]
            reset_ts = _parse_iso_ts(info.get("resetTime"))
            prev = self._baseline.get(key)
            lowest = (
                frac
                if prev is None or is_new_window(prev, reset_ts)
                else min(prev["fraction"], frac)
            )
            self._baseline[key] = {
                "fraction": lowest,
                "resetTs": reset_ts,
                "polledAt": now,
            }
            if prev is None or active is None or family != active["family"]:
                continue
            used = window_usage(window, prev, frac, reset_ts)
            if used > 1e-7:
                rows.append((now, active["cid"], window, active["reqCount"], used))
        return rows

    def usage_rows(self, cid: str) -> list[tuple[str, int, float]]:
        """(window, req_count, used_pct) for every quota drop charged to a conversation."""
        if not cid:
            return []
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT window, req_count, used_fraction FROM quota_usage WHERE conversation_id = ?",
                (cid,),
            ).fetchall()
        finally:
            conn.close()
        return [(w, req, frac * 100.0) for w, req, frac in rows]

    def error(self) -> str | None:
        with self._lock:
            return self._error

    def version(self) -> int:
        with self._lock:
            return self._version

    def drop_version(self) -> int:
        with self._lock:
            return self._drop_version


QUOTA_TRACKER = QuotaTracker(QUOTA_DB_PATH)


def start_quota_watcher() -> None:
    """Background watcher. Scanning conversation files for new requests is cheap and runs every 0.8s;
    the quota API is queried after a new request and stops as soon as a drop is observed (or after backoff).
    """

    def _loop():
        try:
            QUOTA_TRACKER.refresh(force=True)
        except Exception:
            pass
        last_sig = snapshot_signature()
        next_poll = 0.0
        delays: list[float] = []
        tick = 0
        while True:
            time.sleep(0.8)
            tick += 1
            try:
                now = time.time()
                sig = snapshot_signature()
                if sig[:3] != last_sig[:3]:
                    last_sig = sig
                    cid = sig[3]
                    if cid and QUOTA_TRACKER.record_conversation_activity(cid):
                        if not next_poll:
                            delays = list(QUOTA_POLL_BACKOFF_SEC)
                            next_poll = now + delays.pop(0)
                        else:
                            delays = list(QUOTA_POLL_BACKOFF_SEC[1:])
                if next_poll and now >= next_poll:
                    before_drop = QUOTA_TRACKER.drop_version()
                    QUOTA_TRACKER.refresh(force=True)
                    if QUOTA_TRACKER.drop_version() != before_drop or not delays:
                        next_poll = 0.0
                        delays = []
                        QUOTA_TRACKER.clear_active()
                    else:
                        next_poll = now + delays.pop(0)
                elif tick % 3 == 0 and QUOTA_TRACKER.has_auth_change():
                    QUOTA_TRACKER.refresh(force=True)
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True).start()


def attach_turn_quotas(
    metrics: dict | None, usage: list[tuple[str, int, float]]
) -> dict | None:
    """Return a shallow copy of metrics with each turn's 5h / weekly quota usage summed in."""
    if not metrics or not metrics.get("turns") or not usage:
        return metrics
    turns_out = []
    for turn in metrics["turns"]:
        s_req, e_req = turn.get("startReq", 0), turn.get("endReq", 0)
        t_obj = dict(turn)
        if s_req and e_req:
            for window, field in (("5h", "quota5hPct"), ("weekly", "quotaWeeklyPct")):
                hits = [
                    pct
                    for w, req, pct in usage
                    if w == window and s_req <= req <= e_req
                ]
                if hits:
                    t_obj[field] = round(sum(hits), 4)
        turns_out.append(t_obj)
    return {**metrics, "turns": turns_out}


def get_active_payload(requested_cid: str = "", force_refresh: bool = False) -> dict:
    if force_refresh:
        QUOTA_TRACKER.refresh(force=True)

    cid = requested_cid.strip().lower()
    conv_meta = None
    if is_valid_cid(cid):
        conv_meta = {"id": cid}
        if not (BASE_DIR / "conversations" / f"{cid}.db").is_file():
            cid = ""
    else:
        cid = ""

    metrics = inspect_conversation(cid) if cid else None
    has_latest = bool(metrics and metrics.get("latest"))
    account_email = get_conversation_last_account(cid) if (cid and has_latest) else ""
    usage = QUOTA_TRACKER.usage_rows(cid)
    totals = {
        w: round(sum(pct for uw, _, pct in usage if uw == w), 4)
        for w in QUOTA_WINDOWS
        if any(uw == w for uw, _, _ in usage)
    }

    return {
        "conversation": conv_meta,
        "metrics": attach_turn_quotas(metrics, usage),
        "accountEmail": account_email,
        "quota": {
            "error": QUOTA_TRACKER.error(),
            "total5hPct": totals.get("5h"),
            "totalWeeklyPct": totals.get("weekly"),
        },
    }


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------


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

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/":
            info = {"service": "agy-metrics", "status": "ok"}
            self._send(
                200,
                "application/json; charset=utf-8",
                json.dumps(info, ensure_ascii=False).encode("utf-8"),
            )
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
            sig = snapshot_signature()[:3]
            token = f"{sig[0]}:{sig[1]}:{sig[2]}:{QUOTA_TRACKER.version()}"
            self._send(
                200,
                "application/json; charset=utf-8",
                json.dumps({"token": token}).encode("utf-8"),
            )
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not Found")

    def do_POST(self):
        if urlparse(self.path).path == "/api/shutdown":
            client_ip = self.client_address[0] if self.client_address else ""
            if client_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                self._send(
                    403, "application/json; charset=utf-8", b'{"error":"loopback only"}'
                )
                return
            self._send(200, "application/json; charset=utf-8", b'{"ok":true}')
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not Found")


def is_agy_running() -> bool:
    try:
        if os.name == "nt":
            return bool(_win32_list_agy_pids())
        res = subprocess.run(
            ["pgrep", "-x", "agy"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return res.returncode == 0
    except Exception:
        return True


def watch_agy_exit(server: ThreadingHTTPServer) -> None:
    started_at = time.time()
    saw_agy = False
    while True:
        time.sleep(1)
        if is_agy_running():
            saw_agy = True
        elif saw_agy or (time.time() - started_at > 10):
            server.shutdown()
            return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--lan", action="store_true", help="Bind to 0.0.0.0 for LAN access"
    )
    parser.add_argument("--port", type=int, default=47891)
    parser.add_argument(
        "--no-watch-exit",
        action="store_true",
        help="Do not exit when agy stops running",
    )
    args = parser.parse_args()
    host = "0.0.0.0" if args.lan else args.host
    start_quota_watcher()
    server = ThreadingHTTPServer((host, args.port), Handler)
    server.daemon_threads = True
    if not args.no_watch_exit:
        threading.Thread(target=watch_agy_exit, args=(server,), daemon=True).start()
    print(f"[agy-metrics] listening on http://{host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
