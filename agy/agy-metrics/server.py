#!/usr/bin/env python3
"""Local telemetry & Quota Tracker backend for the agy-metrics userscript."""

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import shutil
import socket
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

# Quota snapshot constants
QUOTA_WINDOWS = ("5h", "weekly")
WATCHER_POLL_INTERVAL_SEC = 0.5
AUTH_CHECK_INTERVAL_SEC = 3.0
QUOTA_RETRY_DELAYS_SEC = (2.0,)  # max 1 retry, 2s interval
_LS_ENV_LOCK = threading.Lock()
_USER_INPUT_STEP_TYPE = 15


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
                "model": reqs[-1].get("model", ""),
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
            if frac is None or window not in QUOTA_WINDOWS:
                continue
            out.setdefault(
                f"{family}-{window}",
                {
                    "remainingFraction": float(frac),
                    "resetTime": b.get("resetTime") or "",
                },
            )
    return out


def parse_available_models_quota(data: dict | None, is_free: bool = False) -> dict[str, dict]:
    """Map CloudCode fetchAvailableModels response to {"<family>-<window>": {"remainingFraction", "resetTime"}}."""
    out: dict[str, dict] = {}
    models = (data or {}).get("models")
    if not isinstance(models, dict):
        return out
    window = "weekly" if is_free else "5h"
    for model_id, info in models.items():
        if not isinstance(info, dict):
            continue
        low = str(model_id).lower()
        if "gemini" in low:
            family = "gemini"
        elif any(k in low for k in ("claude", "opus", "sonnet", "gpt", "3p")):
            if is_free:
                continue
            family = "3p"
        else:
            continue
        qi = info.get("quotaInfo")
        if not isinstance(qi, dict):
            continue
        frac = qi.get("remainingFraction")
        if frac is None:
            continue
        out.setdefault(
            f"{family}-{window}",
            {
                "remainingFraction": float(frac),
                "resetTime": qi.get("resetTime") or "",
            },
        )
    return out


class ConversationStepWatcher:
    """Watches conversations/*.db (including -wal) for newly written user input steps (step_type=15)."""

    def __init__(self, conv_dir: Path | None = None):
        self.conv_dir = conv_dir
        self._sigs: dict[str, tuple[int, int, int, int]] = {}
        self._max_idx: dict[str, int] = {}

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
            found.append((cid, p, (db_m, db_s, wal_m, wal_s)))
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
    """Event-driven pre-request quota snapshot fetcher & per-turn tracker."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._cli_refresh_lock = threading.Lock()
        self._last_cli_refresh_ts: float = 0.0
        self._last_fetch_ts: float = 0.0
        self._last_token: str | None = None
        self._last_email: str | None = None
        self._account_ctx_key: str | None = None
        self._account_project: str | None = None
        self._account_is_free: bool = False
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
                    quotas_json TEXT
                )
                """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_conv ON turn_quotas(conversation_id)"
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

    def mark_done(self, row_id: int) -> None:
        with self._lock:
            self._in_flight_ids.discard(row_id)

    def has_in_flight(self) -> bool:
        with self._lock:
            return bool(self._in_flight_ids)

    def sync_auth_state(self) -> bool:
        """Update local auth state without calling the quota API; clears stale errors on switch."""
        tok, _, email = read_oauth_token()
        curr_email = _norm_email(email)
        with self._lock:
            prev_tok = self._last_token
            prev_email = _norm_email(self._last_email)
            changed = bool(
                (curr_email and prev_email and curr_email != prev_email)
                or (self._error and tok and tok != prev_tok)
            )
            if not changed:
                return False
            self._last_token = tok
            if curr_email:
                self._last_email = curr_email
            self._account_ctx_key = None
            self._account_project = None
            self._account_is_free = False
            self._error = None
            self._version += 1
            return True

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
        with _LS_ENV_LOCK:
            ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
            csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        if not ls_addr or not csrf:
            return None
        ls_addr = re.sub(r"^localhost(?=:|$)", "127.0.0.1", ls_addr, flags=re.IGNORECASE)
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

    def _load_account_context(self, token: str) -> tuple[str | None, bool]:
        """Fetch and cache (cloudaicompanionProject, is_free_tier) via loadCodeAssist."""
        with self._lock:
            ctx_key = _norm_email(self._last_email) or token
            if self._account_ctx_key == ctx_key:
                return self._account_project, self._account_is_free

        try:
            lca = self._post_v1(
                "/v1internal:loadCodeAssist",
                token,
                {"metadata": {"ideType": "ANTIGRAVITY"}},
            )
        except urllib.error.HTTPError as he:
            if he.code == 401:
                raise
            return None, False
        except Exception:
            return None, False

        project_id = lca.get("cloudaicompanionProject") or None
        paid_tier = lca.get("paidTier") if isinstance(lca.get("paidTier"), dict) else {}
        curr_tier = lca.get("currentTier") if isinstance(lca.get("currentTier"), dict) else {}
        tier_id = str(paid_tier.get("id") or curr_tier.get("id") or "").lower()
        paid_name = str(paid_tier.get("name") or "").lower()
        is_free = (tier_id == "free-tier") or ("starter" in paid_name)

        with self._lock:
            self._account_ctx_key = ctx_key
            self._account_project = project_id
            self._account_is_free = is_free
        return project_id, is_free

    def _fetch_buckets(self, token: str) -> dict[str, dict]:
        buckets = self._fetch_buckets_from_ls()
        if buckets:
            return buckets

        project_id, is_free = self._load_account_context(token)
        payload = {"project": project_id} if project_id else {}
        data = self._post_v1("/v1internal:fetchAvailableModels", token, payload)
        return parse_available_models_quota(data, is_free=is_free)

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
    ) -> dict[str, dict] | None:
        now = time.time()
        token, _, email = read_oauth_token()
        with self._lock:
            token_changed = bool(token and token != self._last_token)
            curr_email = _norm_email(email)
            prev_email = _norm_email(self._last_email)
            email_changed = bool(curr_email and prev_email and curr_email != prev_email)
            cooldown = 0.0 if bypass_cooldown else (2.0 if force else min_interval)
            if (
                not token_changed
                and not email_changed
                and cooldown > 0.0
                and (now - self._last_fetch_ts < cooldown)
            ):
                return None
            self._last_fetch_ts = now
            self._last_token = token
            if curr_email:
                self._last_email = curr_email
            if token_changed or email_changed:
                self._account_ctx_key = None
                self._account_project = None
                self._account_is_free = False

        if not token:
            with self._lock:
                self._error = "找不到 OAuth Token（請先啟動 agy 登入）"
            return None

        buckets: dict[str, dict] = {}
        err_msg: str | None = None
        try:
            buckets = self._fetch_buckets(token)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                new_tok, _, new_email = self._try_cli_refresh_token(token)
                if new_tok:
                    token, email = new_tok, new_email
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
            return None

        with self._lock:
            self._error = None
            curr_email = _norm_email(email)
            if curr_email:
                self._last_email = curr_email
        return buckets

    def refresh(self, force: bool = False, min_interval: float = 2.0) -> bool:
        if self._fetch_snapshot(force=force, min_interval=min_interval) is None:
            return False
        with self._lock:
            self._version += 1
        return True

    def record_pending_turn(self, cid: str, ts: float, turn_time: str) -> int:
        """Create a pending pre-request quota row as soon as the user sends a message."""
        info = inspect_conversation(cid)
        max_db = max((t.get("turnNo", 0) for t in (info or {}).get("turns") or []), default=0)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(expected_turn_no), 0) FROM turn_quotas WHERE conversation_id = ? AND turn_no IS NULL",
                (cid,),
            ).fetchone()
            expected = max(max_db, row[0] if row else 0) + 1
            cur = conn.execute(
                "INSERT INTO turn_quotas (ts, conversation_id, turn_time, expected_turn_no) VALUES (?, ?, ?, ?)",
                (ts, cid, turn_time, expected),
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
        """Fetch pre-request remaining quota once and store it on the pending turn row."""
        buckets = self._fetch_snapshot(bypass_cooldown=True)
        if not buckets:
            with self._lock:
                self._version += 1
            return False
        qmap = {k: v["remainingFraction"] for k, v in buckets.items()}
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.execute(
                "UPDATE turn_quotas SET quotas_json = ? WHERE id = ?",
                (json.dumps(qmap), row_id),
            )
            conn.commit()
        finally:
            conn.close()
        with self._lock:
            self._version += 1
        return True

    def resolve_and_attach_turns(self, cid: str, metrics: dict | None) -> dict | None:
        """Bind pending quota rows to confirmed DB turns and prepend any still-pending turns."""
        if not cid:
            return metrics
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT id, ts, turn_time, expected_turn_no, turn_no, quotas_json FROM turn_quotas WHERE conversation_id = ? ORDER BY ts ASC, id ASC",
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
        for row_id, rts, ttime, exp_no, turn_no, qjson in rows:
            qmap = json.loads(qjson) if qjson else {}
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
            # Prefer exact timestamp match (handles cancelled/empty prior turns), then oldest eligible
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
                # An older pending row skipped by a newer bound turn (cancelled/empty turn)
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

        def _pcts(qmap: dict, model_name: str) -> tuple[float | None, float | None]:
            fam = model_family(model_name)
            f5h, fwk = qmap.get(f"{fam}-5h"), qmap.get(f"{fam}-weekly")
            return (
                round(f5h * 100.0, 4) if f5h is not None else None,
                round(fwk * 100.0, 4) if fwk is not None else None,
            )

        base_model = ((metrics or {}).get("latest") or {}).get("model") or "Gemini"
        turns_out: list[dict] = []
        for _, _, ttime, exp_no, qmap in reversed(still_pending):
            q5h, qwk = _pcts(qmap, base_model)
            turns_out.append({
                "turnNo": exp_no, "pending": True, "requestCount": 1,
                "durSum": None, "tps": None, "cachedIn": None, "totalIn": None,
                "totalOut": None, "time": ttime, "quota5hPct": q5h, "quotaWeeklyPct": qwk,
            })
        for t in db_turns_desc:
            t_obj = dict(t)
            qmap = bound.get(int(t.get("turnNo", 0)))
            if qmap is not None:
                t_obj["quota5hPct"], t_obj["quotaWeeklyPct"] = _pcts(qmap, t.get("model") or base_model)
            turns_out.append(t_obj)

        pending_mtime = int(still_pending[-1][1] * 1000) if still_pending else int(time.time() * 1000)
        out = dict(metrics) if metrics else {
            "id": cid, "latest": None, "totals": None, "turns": [], "mtimeMs": pending_mtime,
        }
        if still_pending and not out.get("latest"):
            out["latest"] = {"model": "Gemini"}
        out["turns"] = turns_out
        return out

    def error(self) -> str | None:
        with self._lock:
            return self._error

    def version(self) -> int:
        with self._lock:
            return self._version


QUOTA_TRACKER = QuotaTracker(QUOTA_DB_PATH)
STEP_WATCHER = ConversationStepWatcher()


def start_quota_watcher() -> None:
    """Background watcher. Polls conversations/*.db for new user input steps (step_type=15)
    and dispatches non-blocking pre-request quota fetches (with up to 1 retry at 2s on failure).
    """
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
                now = time.time()
                for cid, ts, tstr in STEP_WATCHER.poll_events():
                    row_id = QUOTA_TRACKER.record_pending_turn(cid, ts, tstr)
                    threading.Thread(target=_fetch_worker, args=(row_id,), daemon=True).start()

                if now - last_auth_check >= AUTH_CHECK_INTERVAL_SEC:
                    last_auth_check = now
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
    has_activity = bool(
        resolved_metrics
        and (resolved_metrics.get("latest") or resolved_metrics.get("turns"))
    )
    account_email = get_conversation_last_account(cid) if (cid and has_activity) else ""

    return {
        "conversation": conv_meta,
        "metrics": resolved_metrics,
        "accountEmail": account_email,
        "quota": {
            "error": QUOTA_TRACKER.error(),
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
        elif parsed.path == "/api/status":
            with _LS_ENV_LOCK:
                ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
            self._send(
                200,
                "application/json; charset=utf-8",
                json.dumps({"ls_address": ls_addr}).encode("utf-8"),
            )
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not Found")

    def do_POST(self):
        path = urlparse(self.path).path
        client_ip = self.client_address[0] if self.client_address else ""
        if path in ("/api/shutdown", "/api/ls") and client_ip not in (
            "127.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
        ):
            self._send(
                403, "application/json; charset=utf-8", b'{"error":"loopback only"}'
            )
            return
        if path == "/api/shutdown":
            self._send(200, "application/json; charset=utf-8", b'{"ok":true}')
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        elif path == "/api/ls":
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            raw = self.rfile.read(min(length, 16384)) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send(400, "application/json; charset=utf-8", b'{"error":"invalid json"}')
                return
            ls_addr = str(body.get("ls_address") or "").strip()
            csrf = str(body.get("csrf_token") or "").strip()
            if not ls_addr or not csrf:
                self._send(400, "application/json; charset=utf-8", b'{"error":"missing ls_address or csrf_token"}')
                return
            with _LS_ENV_LOCK:
                os.environ["ANTIGRAVITY_LS_ADDRESS"] = ls_addr
                os.environ["ANTIGRAVITY_CSRF_TOKEN"] = csrf
            with QUOTA_TRACKER._lock:
                QUOTA_TRACKER._error = None
                QUOTA_TRACKER._version += 1
            self._send(200, "application/json; charset=utf-8", b'{"ok":true}')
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
    exited_at: float | None = None
    max_drain = 5.0
    while True:
        time.sleep(1)
        if is_agy_running():
            saw_agy = True
            exited_at = None
        elif saw_agy or (time.time() - started_at > 10):
            if exited_at is None:
                exited_at = time.time()
            if not QUOTA_TRACKER.has_in_flight() or (time.time() - exited_at > max_drain):
                server.shutdown()
                return


def _is_port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _handoff_or_takeover_sidecar(port: int) -> bool:
    """When launched as an agy sidecar and port is already in use, hand off LS creds or replace old server.

    Returns True if handoff succeeded and this sidecar process should exit cleanly.
    """
    if not _is_port_listening(port):
        return False
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if ls_addr and csrf:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/ls",
            data=json.dumps({"ls_address": ls_addr, "csrf_token": csrf}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status == 200:
                    return True
        except urllib.error.HTTPError as he:
            if he.code != 404:
                return True
        except Exception:
            return True
    else:
        return True

    # Older server without /api/ls: ask it to shut down so we can take over with LS env.
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", method="POST")
        urllib.request.urlopen(req, timeout=2.0).read()
    except Exception:
        pass
    for _ in range(20):
        if not _is_port_listening(port):
            break
        time.sleep(0.05)
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--lan", action="store_true", help="Bind to 0.0.0.0 for LAN access"
    )
    parser.add_argument("--port", type=int, default=47891)
    parser.add_argument(
        "--sidecar",
        action="store_true",
        help="Launched by agy as a sidecar; hand off LS credentials if server is already listening",
    )
    parser.add_argument(
        "--no-watch-exit",
        action="store_true",
        help="Do not exit when agy stops running",
    )
    args = parser.parse_args()
    if args.sidecar and _handoff_or_takeover_sidecar(args.port):
        print(f"[agy-metrics] handed off LS credentials to 127.0.0.1:{args.port}", flush=True)
        return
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
