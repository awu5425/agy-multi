"""
agy_multi.usage
Collects, aggregates, and renders usage statistics (tokens, requests, 5h rolling window,
weekly usage, calendar heatmap) across all Antigravity profiles.
"""

import os
import re
import sys
import json
import math
import bisect
import logging
import sqlite3
import socket
import threading
import time
import shutil
import subprocess
import concurrent.futures
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, Any, Optional

from .utils import inspect_token_file, secure_write_json

logger = logging.getLogger("agy_multi.usage")

_DIGITS_RE = re.compile(r"\d+")
_MIN_VALID_EPOCH = 946684800.0   # 2000-01-01 UTC
_MAX_VALID_EPOCH = 4102444800.0  # 2100-01-01 UTC


def _normalize_epoch_ts(raw_ts: Any) -> float:
    """Normalize a step timestamp to UNIX seconds, tolerating ms epochs and rejecting corrupt values."""
    if not isinstance(raw_ts, (int, float)) or isinstance(raw_ts, bool):
        return 0.0
    ts = float(raw_ts)
    if math.isnan(ts) or math.isinf(ts) or ts <= 0:
        return 0.0
    if 1e11 <= ts < 1e14:
        ts /= 1000.0
    if _MIN_VALID_EPOCH <= ts <= _MAX_VALID_EPOCH:
        return ts
    return 0.0


def decode_varint(data: bytes, pos: int):
    val = 0
    shift = 0
    n = len(data)
    while pos < n:
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift >= 70:  # Guard against malformed >10-byte varints (64-bit max)
            return val, n
    return val, pos


def get_next_monday_utc(current_ts: float) -> float:
    """Calculates the UNIX timestamp for the next Monday at 00:00 UTC."""
    now_dt = datetime.fromtimestamp(current_ts, tz=timezone.utc)
    days_ahead = (7 - now_dt.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    next_monday = (now_dt + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
    return next_monday.timestamp()


_TOKEN_FIELD_MAP = {
    1: "system_tokens",
    2: "prompt_tokens",
    3: "candidate_tokens",
    5: "cached_tokens",
    9: "thinking_tokens",
    10: "output_tokens",
}


def parse_step_metadata(data: bytes) -> Dict[str, Any]:
    """Parses protobuf metadata blob from the steps table in conversation db."""
    res: Dict[str, Any] = {}
    pos = 0
    n = len(data)
    while pos < n:
        b = data[pos]
        if b < 0x80:
            key = b
            pos += 1
        else:
            key, pos = decode_varint(data, pos)
        field_num = key >> 3
        wire_type = key & 0x7
        if wire_type == 0:
            if pos < n and data[pos] < 0x80:
                pos += 1
            else:
                _, pos = decode_varint(data, pos)
        elif wire_type == 2:
            if pos < n and data[pos] < 0x80:
                length = data[pos]
                pos += 1
            else:
                length, pos = decode_varint(data, pos)
            end = pos + length
            if end > n:
                end = n
            if field_num == 1:  # Timestamp container
                sub_pos = pos
                while sub_pos < end:
                    sb = data[sub_pos]
                    if sb < 0x80:
                        sub_k = sb
                        sub_pos += 1
                    else:
                        sub_k, sub_pos = decode_varint(data, sub_pos)
                    fn = sub_k >> 3
                    wt = sub_k & 0x7
                    if wt == 0:
                        v, sub_pos = decode_varint(data, sub_pos)
                        if fn == 1:
                            res["timestamp"] = v
                    elif wt == 2:
                        slen, sub_pos = decode_varint(data, sub_pos)
                        sub_pos += slen
                    elif wt == 1:
                        sub_pos += 8
                    elif wt == 5:
                        sub_pos += 4
                    else:
                        break
            elif field_num == 9:  # Token usage container
                sub_pos = pos
                while sub_pos < end:
                    sb = data[sub_pos]
                    if sb < 0x80:
                        sub_k = sb
                        sub_pos += 1
                    else:
                        sub_k, sub_pos = decode_varint(data, sub_pos)
                    fn = sub_k >> 3
                    wt = sub_k & 0x7
                    if wt == 0:
                        if sub_pos < end and data[sub_pos] < 0x80:
                            v = data[sub_pos]
                            sub_pos += 1
                        else:
                            v, sub_pos = decode_varint(data, sub_pos)
                        mapped = _TOKEN_FIELD_MAP.get(fn)
                        if mapped:
                            res[mapped] = v
                    elif wt == 2:
                        slen, sub_pos = decode_varint(data, sub_pos)
                        sub_pos += slen
                    elif wt == 1:
                        sub_pos += 8
                    elif wt == 5:
                        sub_pos += 4
                    else:
                        break
            pos = end
        elif wire_type == 1:
            pos += 8
        elif wire_type == 5:
            pos += 4
        else:
            break
    return res


def normalize_model_family(raw: Optional[str]) -> str:
    """Normalize model string into canonical model family display names:
    'Gemini 4 Neon', 'Gemini 4 Carbon', 'Gemini 4 Argon', 'Gemini Helium',
    'Gemini 4 Hydrogen', 'Gemini 3.8 Flash', 'Claude Models', 'Gemini Pro',
    'GPT Models', 'Other'.
    """
    if not raw:
        return "Gemini 3.8 Flash"
    lower = raw.lower()
    if "neon" in lower or lower == "gemini-pro-orchestrator-neon":
        return "Gemini 4 Neon"
    if "carbon" in lower or lower == "gemini-pro-orchestrator":
        return "Gemini 4 Carbon"
    if "argon" in lower or lower == "gemini-pro-orchestrator-g1-pro":
        return "Gemini 4 Argon"
    if "helium" in lower:
        return "Gemini Helium"
    if "hydrogen" in lower:
        return "Gemini 4 Hydrogen"
    if "flash" in lower:
        return "Gemini 3.8 Flash"
    if any(k in lower for k in ("claude", "opus", "sonnet")):
        return "Claude Models"
    if "pro" in lower or "ultra" in lower:
        return "Gemini Pro"
    if "gpt" in lower:
        return "GPT Models"
    return "Other"


def extract_model_resolver(conn: sqlite3.Connection):
    """Extract model mappings from gen_metadata and return a callable get_model(step_idx) -> str."""
    mapping = {}
    gen_models = []
    default_family = "Gemini 3.8 Flash"
    try:
        cur = conn.cursor()
        cur.execute("SELECT idx, data FROM gen_metadata WHERE data IS NOT NULL ORDER BY idx ASC;")
        rows = cur.fetchall()
        for g_idx, blob in rows:
            pos = 0
            model = None
            last_idx = None
            while pos < len(blob):
                key, pos = decode_varint(blob, pos)
                fn, wt = key >> 3, key & 0x7
                if wt == 0:
                    val, pos = decode_varint(blob, pos)
                elif wt == 2:
                    length, pos = decode_varint(blob, pos)
                    sub = blob[pos:pos+length]
                    pos += length
                    if fn == 1:
                        sp = 0
                        while sp < len(sub):
                            sk, sp = decode_varint(sub, sp)
                            sfn, swt = sk >> 3, sk & 0x7
                            if swt == 0:
                                _, sp = decode_varint(sub, sp)
                            elif swt == 2:
                                slen, sp = decode_varint(sub, sp)
                                sbytes = sub[sp:sp+slen]
                                sp += slen
                                if sfn in (19, 21) and not model:
                                    try:
                                        m = sbytes.decode("utf-8", errors="ignore").strip()
                                        if m:
                                            model = m
                                    except Exception:
                                        pass
                                elif sfn == 20:
                                    try:
                                        txt = sbytes.decode("utf-8", errors="ignore")
                                        if "last_step_index" in txt:
                                            match = _DIGITS_RE.search(txt)
                                            if match:
                                                last_idx = int(match.group(0))
                                    except Exception:
                                        pass
                            elif swt == 1:
                                sp += 8
                            elif swt == 5:
                                sp += 4
                            else:
                                break
                    elif fn == 3:
                        sp = 0
                        while sp < len(sub):
                            sk, sp = decode_varint(sub, sp)
                            sfn, swt = sk >> 3, sk & 0x7
                            if swt == 0:
                                _, sp = decode_varint(sub, sp)
                            elif swt == 2:
                                slen, sp = decode_varint(sub, sp)
                                sbytes = sub[sp:sp+slen]
                                sp += slen
                                if sfn == 28 and not model:
                                    try:
                                        m = sbytes.decode("utf-8", errors="ignore").strip()
                                        if m:
                                            model = m
                                    except Exception:
                                        pass
                            elif swt == 1:
                                sp += 8
                            elif swt == 5:
                                sp += 4
                            else:
                                break
                elif wt == 1:
                    pos += 8
                elif wt == 5:
                    pos += 4
                else:
                    break

            if model:
                fam = normalize_model_family(model)
                gen_models.append((g_idx, last_idx, fam))
                mapping[g_idx] = fam
                if last_idx is not None:
                    mapping[last_idx] = fam
                    mapping[last_idx + 1] = fam

        if gen_models:
            default_family = gen_models[-1][2]
    except Exception as exc:
        logger.debug("extract_model_resolver skipped gen_metadata: %s", exc)

    # Pre-index by sorted (ref_idx, seq) for O(log G) bisect lookup instead of O(G) linear scan.
    indexed = sorted(
        ((l_idx if l_idx is not None else g_idx), seq, fam)
        for seq, (g_idx, l_idx, fam) in enumerate(gen_models)
    )
    ref_indices = [item[0] for item in indexed]
    ref_fams = [item[2] for item in indexed]
    _bisect_right = bisect.bisect_right

    def get_model(s_idx: int) -> str:
        fam = mapping.get(s_idx)
        if fam is not None:
            return fam
        pos = _bisect_right(ref_indices, s_idx) - 1
        if pos >= 0:
            return ref_fams[pos]
        return default_family

    return get_model


def get_oauth_client_credentials() -> tuple[str, str]:
    """Read OAuth client credentials from environment only (no built-in secrets).

    Supported env vars:
      - AGY_OAUTH_CLIENT_ID / AGY_OAUTH_CLIENT_SECRET (preferred)
      - GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET (aliases)
    """
    client_id = (
        os.environ.get("AGY_OAUTH_CLIENT_ID")
        or os.environ.get("GOOGLE_OAUTH_CLIENT_ID")
        or ""
    ).strip()
    client_secret = (
        os.environ.get("AGY_OAUTH_CLIENT_SECRET")
        or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")
        or ""
    ).strip()
    return client_id, client_secret


# Back-compat aliases: always empty at import; prefer get_oauth_client_credentials().
CLIENT_ID = ""
CLIENT_SECRET = ""

_MISSING_OAUTH_CREDS_REASON = (
    "OAuth client credentials missing; cannot refresh token. "
    "Set AGY_OAUTH_CLIENT_ID / AGY_OAUTH_CLIENT_SECRET "
    "(or GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET), "
    "or re-login with `agy` / `agy-multi login`. | "
    "缺少 OAuth 客户端凭证，无法刷新 Token。"
    "请设置 AGY_OAUTH_CLIENT_ID / AGY_OAUTH_CLIENT_SECRET"
    "（或 GOOGLE_OAUTH_* 别名），或重新执行 `agy` / `agy-multi login` 登录。"
)


_QUOTA_CACHE_LOCK = threading.Lock()
_QUOTA_CACHE: Dict[str, tuple[float, float, float, float, Dict[str, Any]]] = {}
_QUOTA_FETCH_LOCKS_GUARD = threading.Lock()
_QUOTA_FETCH_LOCKS: Dict[str, threading.Lock] = {}
_QUOTA_CACHE_TTL = 180.0          # seconds (3 min; avoids hammering Google anti-abuse)
_SUBSCRIPTION_CACHE_TTL = 21600.0 # seconds (6 hours for tier)
_VALIDATION_BACKOFF_TTL = 600.0   # seconds (10 min circuit breaker on VALIDATION_REQUIRED)
_RATE_LIMIT_BACKOFF_TTL = 300.0   # seconds (5 min backoff on HTTP 429)
_QUOTA_DISK_CACHE_FILENAME = ".agy_multi_quota_cache.json"

# Incremental mtime+size cache for parsed conversation SQLite files (including -wal)
_CONVO_DB_CACHE_LOCK = threading.Lock()
_CONVO_DB_CACHE: Dict[str, tuple[tuple[int, int, int, int], list]] = {}

# In-memory TTL cache for remote peer pulls (avoids hammering peers on rapid dashboard polls)
_REMOTE_PULL_TTL = 21600.0  # seconds (6 hours; manual sync bypasses TTL)
_REMOTE_PUSH_ONLINE_TTL = 25200.0  # seconds (7 hours; 6h schedule + 1h grace)
_REMOTE_PEER_MEM_LOCK = threading.Lock()
_REMOTE_PEER_MEM_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}

_STATS_FIELDS = (
    "requests",
    "prompt_tokens",
    "candidate_tokens",
    "cached_tokens",
    "thinking_tokens",
    "output_tokens",
    "total_tokens",
)


def _empty_stats_bucket(date_str: Optional[str] = None) -> Dict[str, Any]:
    bucket: Dict[str, Any] = {
        "requests": 0,
        "prompt_tokens": 0,
        "candidate_tokens": 0,
        "cached_tokens": 0,
        "thinking_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "models": {},
    }
    if date_str is not None:
        bucket["date"] = date_str
    return bucket


def _add_stats_bucket(dst: Dict[str, Any], src: Optional[Dict[str, Any]]) -> None:
    if not isinstance(src, dict):
        return
    for k in _STATS_FIELDS:
        dst[k] = dst.get(k, 0) + int(src.get(k, 0) or 0)
    src_models = src.get("models")
    if isinstance(src_models, dict):
        dst_models = dst.setdefault("models", {})
        for m_k, m_v in src_models.items():
            dst_models[m_k] = dst_models.get(m_k, 0) + int(m_v or 0)


def _init_calendar_range(current_ts: float) -> Dict[str, Dict[str, Any]]:
    start_dt = datetime(2026, 9, 1).date()
    end_dt = datetime.fromtimestamp(current_ts).date()
    calendar_days_count = max(1, (end_dt - start_dt).days + 1)
    cal: Dict[str, Dict[str, Any]] = {}
    for i in range(calendar_days_count):
        d_str = (start_dt + timedelta(days=i)).strftime("%Y-%m-%d")
        cal[d_str] = _empty_stats_bucket(date_str=d_str)
    return cal


def _init_today_hourly(current_ts: float) -> Dict[str, Dict[str, Any]]:
    today_str = datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d")
    hourly: Dict[str, Dict[str, Any]] = {}
    for h in range(24):
        h_str = f"{h:02d}:00"
        bucket = _empty_stats_bucket(date_str=f"{today_str} {h_str}")
        bucket["hour"] = h_str
        hourly[h_str] = bucket
    return hourly


def _db_file_signature(db_path: Path) -> tuple[int, int, int, int]:
    st = db_path.stat()
    wal_path = Path(str(db_path) + "-wal")
    try:
        wst = wal_path.stat()
        wal_sig = (wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = (0, 0)
    return (st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1])


def _read_convo_db_steps(db_path: Path) -> list:
    """Read token-bearing steps from a conversation SQLite DB with mtime+WAL caching."""
    cache_key = str(db_path.resolve())
    try:
        sig = _db_file_signature(db_path)
    except OSError:
        return []

    with _CONVO_DB_CACHE_LOCK:
        cached = _CONVO_DB_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]

    parsed_steps = []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
        get_model = extract_model_resolver(conn)
        cur = conn.cursor()
        cur.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx ASC;")
        for idx, raw_meta in cur.fetchall():
            usage = parse_step_metadata(raw_meta)
            if not usage or ("prompt_tokens" not in usage and "cached_tokens" not in usage):
                continue
            ts = _normalize_epoch_ts(usage.get("timestamp", 0))
            p_tok = usage.get("prompt_tokens", 0)
            c_tok = usage.get("candidate_tokens", 0)
            cached_tok = usage.get("cached_tokens", 0)
            th_tok = usage.get("thinking_tokens", 0)
            out_tok = usage.get("output_tokens", 0)
            tot_tok = p_tok + c_tok + cached_tok
            m_family = get_model(idx)
            parsed_steps.append((idx, ts, p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family))
    except Exception as exc:
        logger.warning("Failed reading conversation DB %s: %s (using cached=%s)", db_path.name, exc, cached is not None)
        # On transient lock/WAL read error, preserve last known cached steps if available
        if cached is not None:
            return cached[1]
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    with _CONVO_DB_CACHE_LOCK:
        _CONVO_DB_CACHE[cache_key] = (sig, parsed_steps)
    return parsed_steps


def _extract_project_from_workspace_uris(raw_ws: Any) -> str:
    if not raw_ws:
        return ""
    uris = []
    if isinstance(raw_ws, str):
        s = raw_ws.strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    uris = [str(u) for u in parsed if u]
            except Exception:
                uris = [s]
        elif s:
            uris = [s]
    elif isinstance(raw_ws, list):
        uris = [str(u) for u in raw_ws if u]
    for u in uris:
        text = u.strip()
        if text.startswith("file://"):
            text = urllib.parse.unquote(text[7:])
        name = os.path.basename(text.rstrip("/\\"))
        if name:
            return name
    return ""


def scan_conversations_dir(
    data_dir: Path,
    current_ts: Optional[float] = None,
    include_conversations: bool = True,
    seen_cids: Optional[set] = None,
) -> Dict[str, Any]:
    """Scan an Antigravity data directory (CLI, Desktop, or IDE) for token usage statistics."""
    if current_ts is None:
        current_ts = time.time()

    convos_dir = data_dir / "conversations"
    summaries_db = data_dir / "conversation_summaries.db"

    convo_titles: Dict[str, Dict[str, Any]] = {}
    if include_conversations and summaries_db.is_file():
        try:
            conn = sqlite3.connect(f"file:{summaries_db.resolve()}?mode=ro", uri=True, timeout=5.0)
            cur = conn.cursor()
            cols = {r[1] for r in cur.execute("PRAGMA table_info(conversation_summaries);").fetchall()}
            has_parent_col = "parent_conversation_id" in cols
            has_depth_col = "nesting_depth" in cols
            has_ws_col = "workspace_uris" in cols
            select_cols = ["conversation_id", "title", "last_modified_time"]
            if has_parent_col:
                select_cols.append("parent_conversation_id")
            if has_depth_col:
                select_cols.append("nesting_depth")
            if has_ws_col:
                select_cols.append("workspace_uris")
            cur.execute(f"SELECT {', '.join(select_cols)} FROM conversation_summaries;")
            for row in cur.fetchall():
                cid = row[0]
                title = row[1]
                last_mod = row[2]
                idx = 3
                parent_id = ""
                depth = 0
                ws_uris = ""
                if has_parent_col:
                    parent_id = str(row[idx] or "").strip()
                    idx += 1
                if has_depth_col:
                    try:
                        depth = int(row[idx] or 0)
                    except (TypeError, ValueError):
                        depth = 0
                    idx += 1
                if has_ws_col:
                    ws_uris = str(row[idx] or "").strip()
                convo_titles[cid] = {
                    "title": title or "Untitled Conversation",
                    "last_modified": last_mod or "",
                    "is_subagent": bool(parent_id or depth > 0),
                    "parent_conversation_id": parent_id,
                    "workspace_uris": ws_uris,
                    "project": _extract_project_from_workspace_uris(ws_uris),
                }
            conn.close()
            # Propagate active subagent last_modified timestamps up to their root conversation
            for cid, meta in list(convo_titles.items()):
                if not meta.get("is_subagent") or not meta.get("last_modified"):
                    continue
                visited = {cid}
                curr_parent = meta.get("parent_conversation_id", "")
                while curr_parent and curr_parent not in visited:
                    visited.add(curr_parent)
                    pmeta = convo_titles.get(curr_parent)
                    if not pmeta:
                        break
                    if str(meta["last_modified"]) > str(pmeta.get("last_modified") or ""):
                        pmeta["last_modified"] = meta["last_modified"]
                    if not pmeta.get("is_subagent"):
                        break
                    curr_parent = pmeta.get("parent_conversation_id", "")
        except Exception:
            pass

    window_5h_threshold = current_ts - (5 * 3600)
    window_7d_threshold = current_ts - (7 * 86400)

    stats_5h = _empty_stats_bucket()
    stats_7d = _empty_stats_bucket()
    stats_all = _empty_stats_bucket()
    timestamps_5h = []
    timestamps_7d = []

    now_local = datetime.fromtimestamp(current_ts)
    today_date_obj = now_local.date()
    today_str = today_date_obj.strftime("%Y-%m-%d")

    daily_stats: Dict[str, Dict[str, Any]] = {}
    for i in range(7):
        d_str = (today_date_obj - timedelta(days=6 - i)).strftime("%Y-%m-%d")
        daily_stats[d_str] = _empty_stats_bucket()

    calendar_stats = _init_calendar_range(current_ts)
    today_hourly = _init_today_hourly(current_ts)

    # Precompute DST-exact local day & hour boundaries once -> O(log D) integer bisect per step
    cal_keys = list(calendar_stats.keys())
    cal_starts: list[float] = []
    cal_buckets: list[Dict[str, Any]] = []
    for d_str in cal_keys:
        y, m, d = int(d_str[0:4]), int(d_str[5:7]), int(d_str[8:10])
        cal_starts.append(datetime(y, m, d, 0, 0, 0).timestamp())
        cal_buckets.append(calendar_stats[d_str])
    cal_end_ts = datetime(
        (today_date_obj + timedelta(days=1)).year,
        (today_date_obj + timedelta(days=1)).month,
        (today_date_obj + timedelta(days=1)).day,
        0, 0, 0,
    ).timestamp()
    today_start_ts = datetime(today_date_obj.year, today_date_obj.month, today_date_obj.day, 0, 0, 0).timestamp()
    hour_starts = [
        datetime(today_date_obj.year, today_date_obj.month, today_date_obj.day, h, 0, 0).timestamp()
        for h in range(24)
    ]
    hour_buckets = [today_hourly[f"{h:02d}:00"] for h in range(24)]
    daily_buckets_by_idx = [daily_stats.get(k) for k in cal_keys]
    cal_first_ts = cal_starts[0] if cal_starts else cal_end_ts
    _bisect_right = bisect.bisect_right

    conversations_list = []
    conversation_count = 0

    def _bump(bucket: Dict[str, Any], p_t: int, c_t: int, ca_t: int, th_t: int, o_t: int, tot_t: int, mf: str) -> None:
        bucket["requests"] += 1
        bucket["prompt_tokens"] += p_t
        bucket["candidate_tokens"] += c_t
        bucket["cached_tokens"] += ca_t
        bucket["thinking_tokens"] += th_t
        bucket["output_tokens"] += o_t
        bucket["total_tokens"] += tot_t
        models = bucket["models"]
        models[mf] = models.get(mf, 0) + tot_t

    if convos_dir.is_dir():
        for db_path in convos_dir.glob("*.db"):
            cid = db_path.stem
            if seen_cids is not None:
                if cid in seen_cids:
                    continue
                seen_cids.add(cid)

            steps = _read_convo_db_steps(db_path)
            if not steps:
                continue

            conversation_count += 1
            convo_reqs = 0
            convo_prompt = 0
            convo_candidate = 0
            convo_cached = 0
            convo_thinking = 0
            convo_output = 0
            convo_models: Dict[str, int] = {}

            for idx, ts, p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family in steps:
                convo_reqs += 1
                convo_prompt += p_tok
                convo_candidate += c_tok
                convo_cached += cached_tok
                convo_thinking += th_tok
                convo_output += out_tok
                convo_models[m_family] = convo_models.get(m_family, 0) + tot_tok

                _bump(stats_all, p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family)

                cal_idx = -1
                if cal_first_ts <= ts < cal_end_ts:
                    cal_idx = _bisect_right(cal_starts, ts) - 1
                    if cal_idx >= 0:
                        _bump(cal_buckets[cal_idx], p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family)

                if today_start_ts <= ts < cal_end_ts:
                    h_idx = _bisect_right(hour_starts, ts) - 1
                    if 0 <= h_idx < 24:
                        _bump(hour_buckets[h_idx], p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family)

                if ts >= window_7d_threshold:
                    _bump(stats_7d, p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family)
                    timestamps_7d.append(ts)
                    if cal_idx >= 0:
                        d_day = daily_buckets_by_idx[cal_idx]
                        if d_day is not None:
                            _bump(d_day, p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family)

                if ts >= window_5h_threshold:
                    _bump(stats_5h, p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family)
                    timestamps_5h.append(ts)

            if include_conversations and convo_reqs > 0:
                meta_info = convo_titles.get(cid, {"title": f"Conversation {cid[:8]}", "last_modified": ""})
                # Format time_str ONLY for the last 20 steps shown in UI (not all steps!)
                tail_steps = [
                    {
                        "step_idx": idx,
                        "timestamp": ts,
                        "time_str": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "-",
                        "prompt_tokens": p_tok,
                        "candidate_tokens": c_tok,
                        "cached_tokens": cached_tok,
                        "thinking_tokens": th_tok,
                        "output_tokens": out_tok,
                        "total_tokens": tot_tok,
                        "model": m_family,
                    }
                    for idx, ts, p_tok, c_tok, cached_tok, th_tok, out_tok, tot_tok, m_family in steps[-20:]
                ]
                conversations_list.append({
                    "id": cid,
                    "title": meta_info["title"],
                    "last_modified": meta_info["last_modified"],
                    "is_subagent": bool(meta_info.get("is_subagent", False)),
                    "parent_conversation_id": meta_info.get("parent_conversation_id", ""),
                    "workspace_uris": meta_info.get("workspace_uris", ""),
                    "project": meta_info.get("project", ""),
                    "requests": convo_reqs,
                    "prompt_tokens": convo_prompt,
                    "candidate_tokens": convo_candidate,
                    "cached_tokens": convo_cached,
                    "thinking_tokens": convo_thinking,
                    "output_tokens": convo_output,
                    "total_tokens": convo_prompt + convo_candidate + convo_cached,
                    "models": convo_models,
                    "steps": tail_steps,
                })

    conversations_list.sort(key=lambda c: c["last_modified"], reverse=True)

    if timestamps_5h:
        earliest_5h = min(timestamps_5h)
        latest_5h = max(timestamps_5h)
        stats_5h["earliest_ts"] = earliest_5h
        stats_5h["latest_ts"] = latest_5h
        stats_5h["next_reset_ts"] = earliest_5h + (5 * 3600)
        stats_5h["full_reset_ts"] = latest_5h + (5 * 3600)
        stats_5h["next_reset_seconds"] = max(0, int(stats_5h["next_reset_ts"] - current_ts))
        stats_5h["full_reset_seconds"] = max(0, int(stats_5h["full_reset_ts"] - current_ts))
    else:
        stats_5h["earliest_ts"] = None
        stats_5h["latest_ts"] = None
        stats_5h["next_reset_ts"] = None
        stats_5h["full_reset_ts"] = None
        stats_5h["next_reset_seconds"] = 0
        stats_5h["full_reset_seconds"] = 0

    if timestamps_7d:
        earliest_7d = min(timestamps_7d)
        latest_7d = max(timestamps_7d)
        stats_7d["earliest_ts"] = earliest_7d
        stats_7d["latest_ts"] = latest_7d
        stats_7d["next_reset_ts"] = earliest_7d + (7 * 86400)
        stats_7d["full_reset_ts"] = latest_7d + (7 * 86400)
        stats_7d["next_reset_seconds"] = max(0, int(stats_7d["next_reset_ts"] - current_ts))
        stats_7d["full_reset_seconds"] = max(0, int(stats_7d["full_reset_ts"] - current_ts))
    else:
        stats_7d["earliest_ts"] = None
        stats_7d["latest_ts"] = None
        stats_7d["next_reset_ts"] = None
        stats_7d["full_reset_ts"] = None
        stats_7d["next_reset_seconds"] = 0
        stats_7d["full_reset_seconds"] = 0

    return {
        "stats_5h": stats_5h,
        "stats_7d": stats_7d,
        "stats_all": stats_all,
        "daily_stats": daily_stats,
        "calendar_stats": calendar_stats,
        "today_hourly": today_hourly,
        "today_stats": calendar_stats.get(today_str, _empty_stats_bucket(date_str=today_str)),
        "conversations": conversations_list,
        "conversation_count": conversation_count,
    }


def _get_quota_fetch_lock(cache_key: str) -> threading.Lock:
    with _QUOTA_FETCH_LOCKS_GUARD:
        lock = _QUOTA_FETCH_LOCKS.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            _QUOTA_FETCH_LOCKS[cache_key] = lock
        return lock


def _is_validation_required_text(text: str) -> bool:
    lower = (text or "").lower()
    return (
        "validation_required" in lower
        or "verify your account" in lower
        or "verification required" in lower
    )


def _read_quota_disk_cache(cache_file: Path) -> Optional[Dict[str, Any]]:
    if not cache_file.is_file():
        return None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_quota_disk_cache(
    cache_file: Path,
    *,
    cached_ts: float,
    token_mtime: float,
    backoff_until: float,
    quota: Dict[str, Any],
    subscription: Optional[Dict[str, Any]] = None,
    subscription_ts: float = 0.0,
) -> None:
    try:
        payload = {
            "cached_ts": cached_ts,
            "token_mtime": token_mtime,
            "backoff_until": backoff_until,
            "subscription": subscription,
            "subscription_ts": subscription_ts,
            "quota": quota,
        }
        secure_write_json(cache_file, payload, mode=0o600)
    except Exception:
        pass


def _fetch_via_cli(profile_dir: Path) -> Optional[Dict[str, Any]]:
    """
    Fetches real-time quota data directly via official `agy --output-format json -p "/usage"`.
    Uses HOME set to profile_dir so official client connects to Antigravity services with proper context.
    """
    if "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules or os.environ.get("AGY_DISABLE_CLI_QUOTA"):
        return None

    agy_bin = shutil.which("agy")
    if not agy_bin:
        for cand in [Path.home() / ".local/bin/agy", Path("/home/agentuser/.local/bin/agy"), Path("/usr/local/bin/agy")]:
            if cand.is_file() and os.access(cand, os.X_OK):
                agy_bin = str(cand)
                break
    if not agy_bin:
        return None

    try:
        env = os.environ.copy()
        env["HOME"] = str(profile_dir)
        cp = subprocess.run(
            [agy_bin, "--output-format", "json", "-p", "/usage"],
            env=env,
            capture_output=True,
            text=True,
            timeout=12,
        )
        if cp.returncode == 0 and cp.stdout:
            out_obj = json.loads(cp.stdout)
            data = out_obj.get("command", {}).get("data", {})
            if isinstance(data.get("groups"), list) and data["groups"]:
                return data
        else:
            combined = f"{cp.stderr or ''}\n{cp.stdout or ''}"
            if _is_validation_required_text(combined):
                logger.warning("_fetch_via_cli hit VALIDATION_REQUIRED for %s; backing off", profile_dir.name)
                return {"_validation_required": True}
            logger.debug("_fetch_via_cli returned rc=%s for %s", cp.returncode, profile_dir.name)
    except Exception as exc:
        logger.debug("_fetch_via_cli failed for %s: %s", profile_dir.name, exc)
    return None


def fetch_official_quota(profile_dir: Path, use_cache: Optional[bool] = None) -> Dict[str, Any]:
    """
    Fetches real-time official model quota from Google Antigravity prediction service:
    POST https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary
    Automatically refreshes expired access tokens using the refresh_token if client credentials are provided.
    """
    token_file = profile_dir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    if not token_file.is_file():
        return {"available": False, "reason": "未登录 (无 Token)"}

    if use_cache is None:
        use_cache = not ("PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules)

    cache_key = str(profile_dir.resolve())
    cache_file = token_file.parent / _QUOTA_DISK_CACHE_FILENAME

    # Single-flight per profile so concurrent callers share cache and backoff instead of thundering-herding Google.
    with _get_quota_fetch_lock(cache_key):
        return _fetch_official_quota_locked(profile_dir, token_file, cache_key, cache_file, use_cache)


def _fetch_official_quota_locked(
    profile_dir: Path,
    token_file: Path,
    cache_key: str,
    cache_file: Path,
    use_cache: bool,
) -> Dict[str, Any]:
    token_mtime = token_file.stat().st_mtime if token_file.is_file() else 0.0
    now = time.time()
    cached_sub: Optional[Dict[str, Any]] = None
    cached_sub_ts: float = 0.0

    if use_cache:
        with _QUOTA_CACHE_LOCK:
            cached = _QUOTA_CACHE.get(cache_key)
            if cached is not None:
                cached_ts, cached_mtime, backoff_until, mem_sub_ts, cached_val = cached
                if token_mtime == cached_mtime:
                    if backoff_until > now or (now - cached_ts < _QUOTA_CACHE_TTL):
                        return cached_val
                    prev_sub = cached_val.get("subscription")
                    if (
                        isinstance(prev_sub, dict)
                        and prev_sub.get("tier")
                        and (now - mem_sub_ts < _SUBSCRIPTION_CACHE_TTL)
                    ):
                        cached_sub = prev_sub
                        cached_sub_ts = mem_sub_ts

        disk = _read_quota_disk_cache(cache_file)
        if disk is not None:
            disk_mtime = float(disk.get("token_mtime") or 0.0)
            disk_ts = float(disk.get("cached_ts") or 0.0)
            disk_backoff = float(disk.get("backoff_until") or 0.0)
            disk_quota = disk.get("quota")
            disk_sub = disk.get("subscription")
            disk_sub_ts = float(disk.get("subscription_ts") or 0.0)
            if (
                disk_mtime == token_mtime
                and isinstance(disk_sub, dict)
                and disk_sub.get("tier")
                and (now - disk_sub_ts < _SUBSCRIPTION_CACHE_TTL)
                and disk_sub_ts > cached_sub_ts
            ):
                cached_sub = disk_sub
                cached_sub_ts = disk_sub_ts
            if disk_mtime == token_mtime and isinstance(disk_quota, dict):
                if disk_backoff > now or (now - disk_ts < _QUOTA_CACHE_TTL):
                    with _QUOTA_CACHE_LOCK:
                        _QUOTA_CACHE[cache_key] = (disk_ts, disk_mtime, disk_backoff, disk_sub_ts, disk_quota)
                    return disk_quota

    try:
        with open(token_file, "r", encoding="utf-8") as f:
            auth_data = json.load(f)
    except Exception as e:
        return {"available": False, "reason": f"Token 读取失败: {e}"}

    token_obj = auth_data.get("token", {})
    access_token = token_obj.get("access_token")
    refresh_token = token_obj.get("refresh_token")

    api_state: Dict[str, Any] = {"validation_required": False, "rate_limited": False}

    def call_api(tok: str, endpoint: str = "retrieveUserQuotaSummary") -> Optional[Dict[str, Any]]:
        # daily-cloudcode-pa.googleapis.com is the prediction backend used by Antigravity CLI
        # that tracks real-time 5H and weekly usage buckets as well as per-model quotas.
        if api_state["validation_required"] or api_state["rate_limited"]:
            return None
        for host in ["daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com"]:
            try:
                req = urllib.request.Request(
                    f"https://{host}/v1internal:{endpoint}",
                    data=b"{}",
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Content-Type": "application/json",
                        "User-Agent": "antigravity-cli",
                    },
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    logger.debug("Quota API %s/%s returned 401 for %s", host, endpoint, profile_dir.name)
                    return None
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass
                if e.code == 403 and _is_validation_required_text(err_body):
                    api_state["validation_required"] = True
                    logger.warning(
                        "Quota API %s/%s hit VALIDATION_REQUIRED for %s; circuit-breaking",
                        host, endpoint, profile_dir.name,
                    )
                    return None
                if e.code == 429:
                    api_state["rate_limited"] = True
                    logger.warning(
                        "Quota API %s/%s returned HTTP 429 for %s; backing off",
                        host, endpoint, profile_dir.name,
                    )
                    return None
                logger.warning("Quota API %s/%s failed with HTTP %s for %s", host, endpoint, e.code, profile_dir.name)
                continue
            except Exception as exc:
                logger.warning("Quota API %s/%s error for %s: %s", host, endpoint, profile_dir.name, exc)
                continue
        return None

    def _record_backoff(kind: str) -> Dict[str, Any]:
        ttl = _VALIDATION_BACKOFF_TTL if kind == "validation" else _RATE_LIMIT_BACKOFF_TTL
        backoff_until = now + ttl
        mins = max(1, int(ttl // 60))
        if kind == "validation":
            result = {
                "available": False,
                "validation_required": True,
                "backoff_until": backoff_until,
                "reason": f"Google 触发账号安全验证 (VALIDATION_REQUIRED)，已自动暂停后台轮询 {mins} 分钟",
            }
        else:
            result = {
                "available": False,
                "rate_limited": True,
                "backoff_until": backoff_until,
                "reason": f"配额查询触发频率限制 (HTTP 429)，已自动暂停后台轮询 {mins} 分钟",
            }
        if cached_sub is not None:
            result["subscription"] = cached_sub
        if use_cache:
            with _QUOTA_CACHE_LOCK:
                _QUOTA_CACHE[cache_key] = (now, token_mtime, backoff_until, cached_sub_ts, result)
            _write_quota_disk_cache(
                cache_file,
                cached_ts=now,
                token_mtime=token_mtime,
                backoff_until=backoff_until,
                quota=result,
                subscription=cached_sub,
                subscription_ts=cached_sub_ts,
            )
        return result

    is_token_expired = False
    if token_obj.get("expiry"):
        try:
            exp_str = str(token_obj["expiry"]).replace("Z", "+00:00")
            dt = datetime.fromisoformat(exp_str)
            is_token_expired = dt.timestamp() < time.time()
        except Exception:
            pass

    active_token = access_token if (access_token and not is_token_expired) else None

    # If access token was expired or missing, try refresh if credentials are configured
    if (is_token_expired or not access_token) and refresh_token:
        client_id, client_secret = get_oauth_client_credentials()
        if not client_id or not client_secret:
            return {
                "available": False,
                "reason": _MISSING_OAUTH_CREDS_REASON,
            }
        post_data = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        r_req = urllib.request.Request("https://oauth2.googleapis.com/token", data=post_data)
        try:
            with urllib.request.urlopen(r_req, timeout=8) as r_resp:
                new_token_info = json.loads(r_resp.read().decode("utf-8"))
                new_access_token = new_token_info.get("access_token")
                if new_access_token:
                    token_obj["access_token"] = new_access_token
                    active_token = new_access_token
                    if "expires_in" in new_token_info:
                        token_obj["expiry"] = datetime.fromtimestamp(
                            time.time() + new_token_info["expires_in"], tz=timezone.utc
                        ).isoformat()
                    auth_data["token"] = token_obj
                    try:
                        secure_write_json(token_file, auth_data, mode=0o600)
                        token_mtime = token_file.stat().st_mtime
                    except Exception:
                        pass
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8")
            except Exception:
                pass
            if "invalid_grant" in err_body.lower() or e.code == 400:
                return {"available": False, "reason": "Refresh Token 已失效，需重新登录 (agy-multi login)"}
            return {"available": False, "reason": f"Token 刷新失败 (HTTP {e.code})"}
        except Exception as e:
            return {"available": False, "reason": f"Token 刷新失败: {e}"}

    if not active_token:
        return {"available": False, "reason": "无法获取配额数据 (无可用 Access Token)"}

    # Query official CLI first for full official fidelity (including merged/dedicated Gemini groups).
    # If CLI hits VALIDATION_REQUIRED, circuit-break immediately instead of hammering raw REST endpoints.
    cli_summary = _fetch_via_cli(profile_dir)
    if isinstance(cli_summary, dict) and cli_summary.get("_validation_required"):
        return _record_backoff("validation")

    summary_from_cli = bool(cli_summary)
    summary_data = cli_summary
    if summary_data is None:
        summary_data = call_api(active_token, "retrieveUserQuotaSummary")
        if api_state["validation_required"]:
            return _record_backoff("validation")
        if api_state["rate_limited"]:
            return _record_backoff("rate_limit")

    # Skip redundant naked-urllib fetchAvailableModels when CLI already returned a Gemini group
    cli_has_gemini = False
    if summary_from_cli and isinstance(summary_data, dict) and isinstance(summary_data.get("groups"), list):
        g_names = [str(g.get("displayName") or g.get("name", "")).lower() for g in summary_data["groups"]]
        cli_has_gemini = any("gemini" in n and "argon" not in n for n in g_names)

    models_data = None if cli_has_gemini else call_api(active_token, "fetchAvailableModels")
    if api_state["validation_required"]:
        return _record_backoff("validation")
    if api_state["rate_limited"]:
        return _record_backoff("rate_limit")

    if not summary_data and not models_data:
        return {"available": False, "reason": "无法获取配额数据"}

    res = {"available": True, "raw": summary_data or models_data or {}, "groups": {}, "models": []}

    # 1. Parse aggregate quota groups if returned
    if summary_data and isinstance(summary_data.get("groups"), list):
        for g in summary_data.get("groups", []):
            g_name = g.get("displayName") or g.get("name", "")
            g_name_lower = g_name.lower()
            if "argon" in g_name_lower:
                g_key = "argon"
            elif "gemini" in g_name_lower:
                g_key = "gemini"
            else:
                g_key = "claude_gpt"
            g_info = {
                "displayName": g_name,
                "description": g.get("description", ""),
                "buckets": {},
            }
            for b in g.get("buckets", []):
                b_id = b.get("bucketId") or b.get("id", "")
                rem = b.get("remainingFraction") if b.get("remainingFraction") is not None else b.get("remaining_fraction", 1.0)
                reset_time = b.get("resetTime") or b.get("reset_time")
                reset_ts = None
                if reset_time:
                    try:
                        dt = datetime.fromisoformat(reset_time.replace("Z", "+00:00"))
                        reset_ts = dt.timestamp()
                    except Exception:
                        pass
                b_disp = b.get("displayName") or b.get("name", "")
                b_win = b.get("window", "")
                g_info["buckets"][b_id] = {
                    "bucketId": b_id,
                    "displayName": b_disp,
                    "window": b_win,
                    "remainingFraction": rem,
                    "remainingPct": round(rem * 100, 2),
                    "resetTime": reset_time,
                    "resetTs": reset_ts,
                    "disabled": b.get("disabled", False),
                    "description": b.get("description", ""),
                }
            res["groups"][g_key] = g_info

    if use_cache and cached_sub is not None and cached_sub.get("tier"):
        subscription = dict(cached_sub)
    else:
        subscription = fetch_subscription(active_token or "", api_state=api_state)
        if api_state["validation_required"]:
            return _record_backoff("validation")
        if api_state["rate_limited"]:
            return _record_backoff("rate_limit")
        if isinstance(subscription, dict) and subscription.get("tier"):
            cached_sub = dict(subscription)
            cached_sub_ts = now

    # 2. Parse granular per-model quotas
    raw_models = (models_data or {}).get("models", {})
    pname = profile_dir.name.lower()

    g_group_info = res.get("groups", {}).get("gemini", {})
    g_desc_lower = str(g_group_info.get("description") or "").lower()
    c_group_info = res.get("groups", {}).get("claude_gpt", {})
    c_desc_lower = str(c_group_info.get("description") or "").lower()
    sub_tier = (subscription or {}).get("tier")

    has_claude_5_5 = (
        "5.5" in c_desc_lower
        or any("5-5" in k for k in raw_models)
        or (
            not c_desc_lower
            and not any("4-6" in k for k in raw_models)
            and pname in ("panya", "martin", "biif", "agy-1", "agy-3", "agy-4", "agy-5", "1", "3", "4", "5")
        )
    )
    has_gemini_4_models = (
        "neon" in g_desc_lower
        or "helium" in g_desc_lower
        or "hydrogen" in g_desc_lower
        or any("gemini-4-" in k or "helium" in k for k in raw_models)
    )
    has_authoritative_gemini_group = bool(
        summary_data
        and isinstance(summary_data.get("groups"), list)
        and "gemini" in res["groups"]
    )
    has_claude_group = "claude_gpt" in res["groups"]
    include_claude = has_claude_group or (
        not has_authoritative_gemini_group
        and (
            sub_tier != "FREE"
            or any(tok in k for k in raw_models for tok in ("claude", "opus", "sonnet"))
        )
    )
    has_dedicated_argon_group = "argon" in res.get("groups", {})
    has_shared_gemini_pool = (
        not has_dedicated_argon_group
        and (
            "carbon" in g_desc_lower
            or "argon" in g_desc_lower
            or sub_tier == "ULTRA"
            or any("carbon" in k for k in raw_models)
        )
    )
    has_separate_argon = (
        not has_shared_gemini_pool
        and (
            has_dedicated_argon_group
            or any("argon" in k for k in raw_models)
        )
    )
    if (
        sub_tier == "PRO"
        and not has_separate_argon
        and not has_shared_gemini_pool
        and not has_claude_5_5
        and not has_gemini_4_models
    ):
        subscription = dict(subscription)
        subscription["label"] = "JIO"
        subscription["variant"] = "JIO"

    # Defaults from aggregate groups if present
    gemini_buckets = res.get("groups", {}).get("gemini", {}).get("buckets", {})
    g_5h = gemini_buckets.get("gemini-5h", {})
    def_g_rem = g_5h.get("remainingFraction", 1.0)
    def_g_reset = g_5h.get("resetTime")
    def_g_rts = g_5h.get("resetTs")

    g_wk = gemini_buckets.get("gemini-weekly", {})
    gemini_has_5h = bool(g_5h) if (has_authoritative_gemini_group and gemini_buckets) else True
    def_g_wk_rem = g_wk.get("remainingFraction", def_g_rem)
    def_g_wk_reset = g_wk.get("resetTime")
    def_g_wk_rts = g_wk.get("resetTs")
    if def_g_wk_reset and not def_g_wk_rts:
        try:
            def_g_wk_rts = datetime.fromisoformat(def_g_wk_reset.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass

    c_5h = res.get("groups", {}).get("claude_gpt", {}).get("buckets", {}).get("3p-5h", {})
    c_wk = res.get("groups", {}).get("claude_gpt", {}).get("buckets", {}).get("3p-weekly", {})
    is_c_depleted = bool(c_wk.get("disabled") or (c_wk.get("remainingFraction") is not None and c_wk.get("remainingFraction") <= 0.0))
    def_c_rem = 0.0 if is_c_depleted else c_5h.get("remainingFraction", 1.0)
    def_c_reset = c_5h.get("resetTime")

    def_c_wk_rem = 0.0 if is_c_depleted else c_wk.get("remainingFraction", 1.0)
    def_c_wk_reset = c_wk.get("resetTime")
    def_c_wk_rts = c_wk.get("resetTs")
    if def_c_wk_reset and not def_c_wk_rts:
        try:
            def_c_wk_rts = datetime.fromisoformat(def_c_wk_reset.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass

    # Authoritative weekly reset defaults (shared by individual subscription tier)
    default_wk_reset = def_c_wk_reset or def_g_wk_reset
    default_wk_rts = def_c_wk_rts or def_g_wk_rts
    if not default_wk_rts:
        try:
            next_mon = get_next_monday_utc(time.time())
            default_wk_rts = next_mon
            default_wk_reset = datetime.fromtimestamp(next_mon, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass

    def _extract_q(keys, def_rem=1.0, def_reset=None):
        for k in keys:
            m_item = raw_models.get(k)
            if isinstance(m_item, dict) and m_item.get("quotaInfo"):
                qi = m_item["quotaInfo"]
                rem = qi.get("remainingFraction", def_rem)
                rt = qi.get("resetTime", def_reset)
                rts = None
                if rt:
                    try:
                        rts = datetime.fromisoformat(rt.replace("Z", "+00:00")).timestamp()
                    except Exception:
                        pass
                return rem, rt, rts
        rts = None
        if def_reset:
            try:
                rts = datetime.fromisoformat(def_reset.replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
        return def_rem, def_reset, rts

    def _build_flash_model(sort_order: int, recommended: bool) -> Dict[str, Any]:
        flash_rem, flash_rt, flash_rts = _extract_q(
            ["gemini-3.8-flash-tiered", "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3-flash",
             "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-carbon-high", "gemini-helium-high",
             "gemini-helium-medium", "gemini-helium", "gemini-4-hydrogen-sonar", "gemini-2.5-pro"],
            def_g_rem,
            def_g_reset,
        )
        now_ts = time.time()
        if not gemini_has_5h:
            flash_wk_rem = def_g_wk_rem
            flash_wk_rt = def_g_wk_reset or default_wk_reset
            flash_wk_rts = def_g_wk_rts or default_wk_rts
            flash_rem_frac = flash_wk_rem
            flash_rt_out = flash_wk_rt
            flash_rts_out = flash_wk_rts
            flash_5h_pct_out = None
            flash_5h_rts_out = None
        else:
            # If resetTime is > 5.5 hours away, server returned weekly limit tier quota, not 5h rolling limit
            is_flash_weekly = bool(flash_rts and (flash_rts - now_ts > 5.5 * 3600))
            if is_flash_weekly:
                flash_wk_rem = flash_rem
                flash_wk_rt = flash_rt
                flash_wk_rts = flash_rts
                is_flash_wk_exhausted = bool(flash_wk_rem <= 0.01)
                flash_5h_rem = 0.0 if is_flash_wk_exhausted else 1.0
                flash_5h_rt = None
                flash_5h_rts = None
            else:
                flash_5h_rem = flash_rem
                flash_5h_rt = flash_rt
                flash_5h_rts = flash_rts
                flash_wk_rem = def_g_wk_rem
                flash_wk_rt = def_g_wk_reset or default_wk_reset
                flash_wk_rts = def_g_wk_rts or default_wk_rts
            flash_rem_frac = flash_5h_rem if not is_flash_weekly else flash_wk_rem
            flash_rt_out = flash_5h_rt or (flash_wk_rt if is_flash_weekly else None)
            flash_rts_out = flash_5h_rts or (flash_wk_rts if is_flash_weekly else None)
            flash_5h_pct_out = round(flash_5h_rem * 100, 1)
            flash_5h_rts_out = flash_5h_rts

        is_general_gemini_pool = bool(
            has_separate_argon
            or has_gemini_4_models
            or has_claude_5_5
            or (sub_tier == "PRO" and (subscription or {}).get("variant") != "JIO")
        )
        flash_display_name = (
            "Gemini" if is_general_gemini_pool else "Gemini 3.8 Flash"
        )
        default_flash_desc = (
            "Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)"
            if is_general_gemini_pool
            else "Gemini 3.8 Flash high efficiency model"
        )

        return {
            "id": "gemini-3.8-flash",
            "displayName": flash_display_name,
            "provider": "Google Gemini",
            "providerCode": "gemini",
            "sortOrder": sort_order,
            "has5h": gemini_has_5h,
            "hasWeekly": True,
            "remainingFraction": flash_rem_frac,
            "remainingPct": round(flash_rem_frac * 100, 1),
            "resetTime": flash_rt_out,
            "resetTs": flash_rts_out,
            "remaining5hPct": flash_5h_pct_out,
            "reset5hTs": flash_5h_rts_out,
            "remainingWkPct": round(flash_wk_rem * 100, 1),
            "resetWkTs": flash_wk_rts,
            "resetWkTime": flash_wk_rt,
            "recommended": recommended,
            "tagTitle": None,
            "tagDescription": g_group_info.get("description") or default_flash_desc,
            "supportsThinking": True,
        }

    def _build_claude_model(sort_order: int) -> Dict[str, Any]:
        if has_claude_5_5:
            keys = ["claude-opus-5-5-high", "claude-sonnet-5-5-high", "claude-opus-5-5-medium", "claude-sonnet-5-5-medium"]
            model_id = "claude-models-5-5"
            display_name = "Claude Models (Opus 5.5 / Sonnet 5.5)"
            tag_title = "New"
            recommended = True
        else:
            keys = ["claude-opus-4-6-thinking", "claude-sonnet-4-6"]
            model_id = "claude-models-4-6"
            display_name = "Claude Models (Opus 4.6 / Sonnet 4.6)"
            tag_title = None
            recommended = False
        c_rem, c_rt, c_rts = _extract_q(keys, def_c_rem, def_c_reset)
        if is_c_depleted:
            c_rem = 0.0
            c_rt = default_wk_reset
            c_rts = default_wk_rts
        return {
            "id": model_id,
            "displayName": display_name,
            "provider": "Anthropic Claude",
            "providerCode": "anthropic",
            "sortOrder": sort_order,
            "has5h": True,
            "hasWeekly": True,
            "remainingFraction": c_rem,
            "remainingPct": round(c_rem * 100, 1),
            "resetTime": c_rt,
            "resetTs": c_rts,
            "remaining5hPct": round(c_rem * 100, 1),
            "reset5hTs": c_rts,
            "remainingWkPct": round(def_c_wk_rem * 100, 1),
            "resetWkTs": def_c_wk_rts or default_wk_rts,
            "recommended": recommended,
            "tagTitle": tag_title,
            "tagDescription": display_name,
            "supportsThinking": True,
        }

    model_list = []
    if has_shared_gemini_pool:
        # Pro and Ultra accounts can share a single Gemini quota pool across Neon, Carbon, Argon, Hydrogen, and Flash
        if g_wk and g_5h:
            pool_wk_rem = def_g_wk_rem
            pool_wk_rt = def_g_wk_reset or default_wk_reset
            pool_wk_rts = def_g_wk_rts or default_wk_rts
            if bucket_is_depleted(g_wk):
                pool_5h_rem = 0.0
                pool_5h_rt = pool_wk_rt
                pool_5h_rts = pool_wk_rts
            else:
                pool_5h_rem = def_g_rem
                pool_5h_rt = def_g_reset
                pool_5h_rts = def_g_rts
        else:
            raw_p_rem, raw_p_rt, raw_p_rts = _extract_q(
                ["gemini-3.8-flash-tiered", "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3-flash",
                 "gemini-4-neon-high", "gemini-4-carbon-high", "gemini-helium-high", "gemini-helium-medium",
                 "gemini-helium", "gemini-4-hydrogen-sonar", "gemini-2.5-pro"],
                def_g_rem,
                def_g_reset,
            )
            now_ts = time.time()
            is_pool_weekly = bool(raw_p_rts and (raw_p_rts - now_ts > 5.5 * 3600))
            if is_pool_weekly:
                pool_wk_rem = raw_p_rem
                pool_wk_rt = raw_p_rt
                pool_wk_rts = raw_p_rts
                is_pool_wk_ex = bool(pool_wk_rem <= 0.01)
                pool_5h_rem = 0.0 if is_pool_wk_ex else 1.0
                pool_5h_rt = pool_wk_rt if is_pool_wk_ex else None
                pool_5h_rts = pool_wk_rts if is_pool_wk_ex else None
            else:
                pool_5h_rem = def_g_rem if g_5h else raw_p_rem
                pool_5h_rt = def_g_reset if g_5h else raw_p_rt
                pool_5h_rts = def_g_rts if g_5h else raw_p_rts
                pool_wk_rem = def_g_wk_rem if g_wk else 1.0
                pool_wk_rt = def_g_wk_reset or default_wk_reset
                pool_wk_rts = def_g_wk_rts or default_wk_rts

        pool_5h_rem = 1.0 if pool_5h_rem is None else pool_5h_rem
        pool_wk_rem = 1.0 if pool_wk_rem is None else pool_wk_rem
        if not gemini_has_5h:
            pool_rem_frac = pool_wk_rem
            pool_rt = pool_wk_rt
            pool_rts = pool_wk_rts
            pool_rem_5h_pct = None
            pool_reset_5h_ts = None
        else:
            pool_rem_frac = min(pool_5h_rem, pool_wk_rem)
            pool_rt = pool_wk_rt if (pool_wk_rem < pool_5h_rem) else pool_5h_rt
            pool_rts = pool_wk_rts if (pool_wk_rem < pool_5h_rem) else pool_5h_rts
            pool_rem_5h_pct = round(pool_5h_rem * 100, 1)
            pool_reset_5h_ts = pool_5h_rts
        model_list.append({
            "id": "gemini-models",
            "displayName": "Gemini",
            "provider": "Google Gemini",
            "providerCode": "gemini",
            "sortOrder": 1,
            "has5h": gemini_has_5h,
            "hasWeekly": True,
            "remainingFraction": pool_rem_frac,
            "remainingPct": round(pool_rem_frac * 100, 1),
            "resetTime": pool_rt,
            "resetTs": pool_rts,
            "remaining5hPct": pool_rem_5h_pct,
            "reset5hTs": pool_reset_5h_ts,
            "remainingWkPct": round(pool_wk_rem * 100, 1),
            "resetWkTs": pool_wk_rts,
            "resetWkTime": pool_wk_rt,
            "recommended": True,
            "tagTitle": "New",
            "tagDescription": g_group_info.get("description") or "Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)",
            "supportsThinking": True,
        })
        if include_claude:
            model_list.append(_build_claude_model(sort_order=2))
    elif has_separate_argon:
        # 1. Gemini 4 Argon: 7D weekly limit only on Pro plans (has5h: False unless dedicated 5h bucket exists)
        # Dedicated quota group ("Gemini 4 Argon") with weekly limit bucket (gemini-argon-wtu-weekly)
        # on Pro plans, or shares Gemini pool / granular model fallback.
        argon_group = res.get("groups", {}).get("argon", {})
        argon_buckets = argon_group.get("buckets", {})
        argon_wtu_b = None
        argon_5h_b = None
        for b_id, b_val in argon_buckets.items():
            b_id_l = b_id.lower()
            win = b_val.get("window", "").lower()
            if "weekly" in b_id_l or win == "weekly":
                argon_wtu_b = b_val
            elif "5h" in b_id_l or win == "5h":
                argon_5h_b = b_val

        raw_argon_rem, raw_argon_rt, raw_argon_rts = _extract_q(
            ["gemini-4-argon", "gemini-4-argon-medium", "gemini-4-argon-high", "gemini-4-argon-low",
             "gemini-3.8-flash-tiered", "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3-flash", "gemini-2.5-pro"],
            def_g_rem,
            def_g_reset,
        )

        if argon_wtu_b is not None:
            argon_wk_rem = argon_wtu_b.get("remainingFraction", 1.0)
            argon_wk_rt = argon_wtu_b.get("resetTime")
            argon_wk_rts = argon_wtu_b.get("resetTs")
            if argon_5h_b is not None:
                argon_5h_rem = argon_5h_b.get("remainingFraction", 1.0)
                argon_5h_rt = argon_5h_b.get("resetTime")
                argon_5h_rts = argon_5h_b.get("resetTs")
            else:
                is_argon_wk_exhausted = bool(argon_wk_rem <= 0.01)
                argon_5h_rem = 0.0 if is_argon_wk_exhausted else def_g_rem
                argon_5h_rt = def_g_reset
                argon_5h_rts = def_g_rts
        elif raw_argon_rem is not None:
            now_ts = time.time()
            is_argon_weekly = bool(raw_argon_rts and (raw_argon_rts - now_ts > 5.5 * 3600))
            if is_argon_weekly:
                argon_wk_rem = raw_argon_rem
                argon_wk_rt = raw_argon_rt
                argon_wk_rts = raw_argon_rts
                is_argon_wk_exhausted = bool(argon_wk_rem <= 0.01)
                argon_5h_rem = 0.0 if is_argon_wk_exhausted else 1.0
                argon_5h_rt = None
                argon_5h_rts = None
            else:
                argon_5h_rem = raw_argon_rem
                argon_5h_rt = raw_argon_rt
                argon_5h_rts = raw_argon_rts
                argon_wk_rem = def_g_wk_rem
                argon_wk_rt = def_g_wk_reset or default_wk_reset
                argon_wk_rts = def_g_wk_rts or default_wk_rts
        else:
            argon_5h_rem = def_g_rem
            argon_5h_rt = def_g_reset
            argon_5h_rts = def_g_rts
            argon_wk_rem = def_g_wk_rem
            argon_wk_rt = def_g_wk_reset or default_wk_reset
            argon_wk_rts = def_g_wk_rts or default_wk_rts

        has_argon_5h = bool(argon_5h_b is not None)
        if has_argon_5h:
            argon_rem_frac = min(argon_5h_rem, argon_wk_rem)
            argon_rem_pct = round(argon_rem_frac * 100, 1)
            argon_rt = argon_wk_rt if (argon_wk_rem < argon_5h_rem) else argon_5h_rt
            argon_rts = argon_wk_rts if (argon_wk_rem < argon_5h_rem) else argon_5h_rts
            argon_rem_5h_pct = round(argon_5h_rem * 100, 1)
            argon_reset_5h_ts = argon_5h_rts
        else:
            argon_rem_frac = argon_wk_rem
            argon_rem_pct = round(argon_wk_rem * 100, 1)
            argon_rt = argon_wk_rt
            argon_rts = argon_wk_rts
            argon_rem_5h_pct = None
            argon_reset_5h_ts = None

        model_list.append({
            "id": "gemini-4-argon",
            "displayName": "Gemini 4 Argon",
            "provider": "Google Gemini",
            "providerCode": "gemini",
            "sortOrder": 1,
            "has5h": has_argon_5h,
            "hasWeekly": True,
            "remainingFraction": argon_rem_frac,
            "remainingPct": argon_rem_pct,
            "resetTime": argon_rt,
            "resetTs": argon_rts,
            "remaining5hPct": argon_rem_5h_pct,
            "reset5hTs": argon_reset_5h_ts,
            "remainingWkPct": round(argon_wk_rem * 100, 1),
            "resetWkTs": argon_wk_rts,
            "resetWkTime": argon_wk_rt,
            "recommended": True,
            "tagTitle": "New",
            "tagDescription": "Gemini 4 Argon reasoning model",
            "supportsThinking": True,
        })
        model_list.append(_build_flash_model(sort_order=2, recommended=False))
        if include_claude:
            model_list.append(_build_claude_model(sort_order=3))
    else:
        # Other accounts: Gemini 3.8 Flash, Claude Models
        model_list.append(_build_flash_model(sort_order=1, recommended=True))
        if include_claude:
            model_list.append(_build_claude_model(sort_order=2))

    res["models"] = model_list

    # 3. Synthesize 'gemini' group in res["groups"] if missing from retrieveUserQuotaSummary
    if "gemini" not in res["groups"]:
        gemini_models = [m for m in model_list if m["providerCode"] == "gemini"]
        if gemini_models:
            # Prefer 5H-enabled model (e.g. Gemini 3.8 Flash) for gemini-5h bucket
            g_5h_rep = next((m for m in gemini_models if m.get("has5h")), gemini_models[0])
            # Prefer standard Gemini model (e.g. Gemini 3.8 Flash) for gemini-weekly bucket
            g_wk_rep = next((m for m in gemini_models if m.get("id") == "gemini-3.8-flash"), gemini_models[0])
            res["groups"]["gemini"] = {
                "displayName": "Gemini models",
                "description": "Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)",
                "buckets": {
                    "gemini-5h": {
                        "bucketId": "gemini-5h",
                        "displayName": "Five Hour Limit Remaining",
                        "window": "5h",
                        "remainingFraction": (g_5h_rep.get("remaining5hPct", 100.0) / 100.0) if g_5h_rep.get("remaining5hPct") is not None else g_5h_rep["remainingFraction"],
                        "remainingPct": g_5h_rep.get("remaining5hPct", g_5h_rep["remainingPct"]),
                        "resetTime": g_5h_rep.get("resetTime") if (g_5h_rep.get("resetTs") and g_5h_rep["resetTs"] - time.time() <= 5.5 * 3600) else None,
                        "resetTs": g_5h_rep.get("reset5hTs"),
                        "disabled": bool(g_wk_rep.get("remainingWkPct", 100.0) <= 1.0),
                        "description": "",
                    },
                    "gemini-weekly": {
                        "bucketId": "gemini-weekly",
                        "displayName": "Weekly Limit Remaining",
                        "window": "weekly",
                        "remainingFraction": (g_wk_rep.get("remainingWkPct", 100.0) / 100.0) if g_wk_rep.get("remainingWkPct") is not None else g_wk_rep["remainingFraction"],
                        "remainingPct": g_wk_rep.get("remainingWkPct", g_wk_rep["remainingPct"]),
                        "resetTime": g_wk_rep.get("resetWkTime") or default_wk_reset,
                        "resetTs": g_wk_rep.get("resetWkTs", g_wk_rep.get("resetTs")),
                        "disabled": bool(g_wk_rep.get("remainingWkPct", 100.0) <= 1.0),
                        "description": "",
                    }
                }
            }

    # 4. Synthesize 'claude_gpt' group if missing
    if "claude_gpt" not in res["groups"]:
        claude_models = [m for m in model_list if m["providerCode"] in ("anthropic", "openai")]
        if claude_models:
            c_rep = claude_models[0]
            res["groups"]["claude_gpt"] = {
                "displayName": "Claude and GPT models",
                "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
                "buckets": {
                    "3p-5h": {
                        "bucketId": "3p-5h",
                        "displayName": "Five Hour Limit Remaining",
                        "window": "5h",
                        "remainingFraction": c_rep["remainingFraction"],
                        "remainingPct": c_rep["remainingPct"],
                        "resetTime": c_rep["resetTime"],
                        "resetTs": c_rep["resetTs"],
                        "disabled": False,
                        "description": "",
                    },
                    "3p-weekly": {
                        "bucketId": "3p-weekly",
                        "displayName": "Weekly Limit Remaining",
                        "window": "weekly",
                        "remainingFraction": c_rep["remainingFraction"],
                        "remainingPct": c_rep["remainingPct"],
                        "resetTime": c_rep["resetTime"],
                        "resetTs": c_rep["resetTs"],
                        "disabled": False,
                        "description": "",
                    }
                }
            }

    # 5. Synthesize 'argon' group only when a dedicated separate gemini-4-argon model is present
    # (never synthesize a fake 'argon' group for merged shared Gemini pools)
    if "argon" not in res["groups"]:
        argon_models = [m for m in model_list if m.get("id") == "gemini-4-argon"]
        if argon_models:
            a_rep = argon_models[0]
            res["groups"]["argon"] = {
                "displayName": "Gemini 4 Argon",
                "description": "For paid Pro plans, Argon quota is separate. Higher Argon quota (included as part of the larger Gemini quota bucket) is available on Ultra plans.",
                "buckets": {
                    "gemini-argon-wtu-weekly": {
                        "bucketId": "gemini-argon-wtu-weekly",
                        "displayName": "Gemini 4 Argon Weekly Limit",
                        "window": "weekly",
                        "remainingFraction": (a_rep.get("remainingWkPct", 100.0) / 100.0) if a_rep.get("remainingWkPct") is not None else a_rep["remainingFraction"],
                        "remainingPct": a_rep.get("remainingWkPct", a_rep["remainingPct"]),
                        "resetTime": a_rep.get("resetWkTime") or a_rep.get("resetTime") or default_wk_reset,
                        "resetTs": a_rep.get("resetWkTs", a_rep.get("resetTs")),
                        "disabled": bool(a_rep.get("remainingWkPct", 100.0) <= 1.0),
                        "description": "",
                    }
                }
            }

    res["subscription"] = subscription

    if res.get("available") and use_cache:
        sub_to_store = subscription if (isinstance(subscription, dict) and subscription.get("tier")) else cached_sub
        sub_ts_to_store = (
            cached_sub_ts
            if (sub_to_store is not None and cached_sub_ts > 0.0)
            else (now if sub_to_store is not None else 0.0)
        )
        with _QUOTA_CACHE_LOCK:
            _QUOTA_CACHE[cache_key] = (now, token_mtime, 0.0, sub_ts_to_store, res)
        _write_quota_disk_cache(
            cache_file,
            cached_ts=now,
            token_mtime=token_mtime,
            backoff_until=0.0,
            quota=res,
            subscription=sub_to_store,
            subscription_ts=sub_ts_to_store,
        )

    return res


def profile_on_dashboard(profile: Dict[str, Any]) -> bool:
    """Whether this profile's quota belongs on the dashboard.

    An explicit ``show_on_dashboard`` flag wins. Otherwise a region-restricted
    profile stays off the board until someone opts it in.
    """
    if "show_on_dashboard" in profile:
        return bool(profile.get("show_on_dashboard"))
    return not bool(profile.get("region_restricted"))


def normalize_subscription_tier(raw: Optional[str]) -> Optional[str]:
    """Map a loadCodeAssist tier id or display name to FREE, PRO, or ULTRA."""
    lower = (raw or "").strip().lower()
    if not lower:
        return None
    if "ultra" in lower or "helium" in lower:
        return "ULTRA"
    if "free" in lower or "starter" in lower:
        return "FREE"
    if "pro" in lower or "premium" in lower or "advanced" in lower:
        return "PRO"
    return None


def subscription_from_load_code_assist(data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Read paidTier, then currentTier, then the default allowed tier.

    A real response with no recognized tier is FREE. A missing response stays
    unknown so a failed request is not shown as a free plan.
    """
    if not isinstance(data, dict):
        return {"tier": None, "label": None, "multiplier": None, "tier_id": None, "ineligible": []}

    def ident(tier: Any) -> Optional[str]:
        if not isinstance(tier, dict):
            return None
        value = tier.get("id") or tier.get("name")
        return str(value) if value else None

    paid_tier = data.get("paidTier") if isinstance(data.get("paidTier"), dict) else None
    raw = ident(paid_tier) or ident(data.get("currentTier"))
    if not raw:
        for tier in data.get("allowedTiers") or []:
            if not isinstance(tier, dict):
                continue
            if tier.get("id") == "free-tier" or tier.get("isDefault") is True:
                raw = ident(tier)
                break
    tier = normalize_subscription_tier(raw or "free-tier") or "FREE"
    ineligible = []
    for item in data.get("ineligibleTiers") or []:
        if isinstance(item, dict) and item.get("reasonCode"):
            ineligible.append(str(item["reasonCode"]))

    raw_lower = (raw or "").strip().lower()
    upgrade_txt = str((paid_tier or {}).get("upgradeSubscriptionText") or "").lower()
    multiplier = None
    if tier == "ULTRA":
        if "ultra-lite" in raw_lower or "5x" in raw_lower or "higher google ai ultra" in upgrade_txt:
            multiplier = "5x"
            label = "Ultra 5x"
        else:
            multiplier = "20x"
            label = "Ultra 20x"
    elif tier == "PRO":
        multiplier = "1x"
        label = "Pro"
    else:
        label = {"FREE": "Free"}.get(tier, tier)

    return {
        "tier": tier,
        "label": label,
        "multiplier": multiplier,
        "tier_id": raw,
        "ineligible": ineligible,
    }


def fetch_subscription(access_token: str, *, api_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Subscription tier from loadCodeAssist. Failure leaves the tier unknown."""
    if not access_token:
        return subscription_from_load_code_assist(None)
    body = json.dumps({"metadata": {"ideType": "ANTIGRAVITY"}}).encode("utf-8")
    for host in ("daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com"):
        try:
            req = urllib.request.Request(
                f"https://{host}/v1internal:loadCodeAssist",
                data=body,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    "User-Agent": "antigravity-cli",
                },
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            return subscription_from_load_code_assist(payload)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return subscription_from_load_code_assist(None)
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            if e.code == 403 and _is_validation_required_text(err_body):
                if api_state is not None:
                    api_state["validation_required"] = True
                logger.warning("loadCodeAssist on %s hit VALIDATION_REQUIRED; circuit-breaking", host)
                return subscription_from_load_code_assist(None)
            if e.code == 429:
                if api_state is not None:
                    api_state["rate_limited"] = True
                logger.warning("loadCodeAssist on %s returned HTTP 429; backing off", host)
                return subscription_from_load_code_assist(None)
            continue
        except Exception:
            continue
    return subscription_from_load_code_assist(None)


def _safe_num(d: Optional[Dict[str, Any]], key: str, default: float) -> float:
    raw = d.get(key) if isinstance(d, dict) else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if not math.isnan(val):
            return val
    return default


def bucket_is_depleted(bucket: Optional[Dict[str, Any]], threshold_pct: float = 1.0) -> bool:
    """True when a bucket is disabled or its remaining percent is below threshold_pct.

    The quota API often leaves a hair above zero (0.37%) after the weekly limit
    is effectively gone. The dashboard already treats < 1% as exhausted.
    """
    if not isinstance(bucket, dict):
        return False
    if bucket.get("disabled"):
        return True
    pct = bucket.get("remainingPct")
    if pct is None:
        frac = bucket.get("remainingFraction")
        if isinstance(frac, (int, float)) and not isinstance(frac, bool):
            pct = float(frac) * 100
    if not isinstance(pct, (int, float)) or isinstance(pct, bool):
        return False
    val = float(pct)
    return (not math.isnan(val)) and val < threshold_pct


def get_profile_usage(profile: Dict[str, Any], current_ts: Optional[float] = None, min_buffer_pct: float = 0.0) -> Dict[str, Any]:
    """Extracts usage statistics for a single profile including calendar heatmap and usability assessment."""
    if current_ts is None:
        current_ts = time.time()

    pdir = Path(profile["profile_dir"])
    cli_dir = pdir / ".gemini" / "antigravity-cli"
    scanned = scan_conversations_dir(cli_dir, current_ts=current_ts, include_conversations=True)
    stats_5h = scanned["stats_5h"]
    stats_7d = scanned["stats_7d"]
    stats_all = scanned["stats_all"]
    daily_stats = scanned["daily_stats"]
    calendar_stats = scanned["calendar_stats"]
    today_hourly = scanned["today_hourly"]
    conversations_list = scanned["conversations"]

    # Fetch Official Quota from Google Antigravity Prediction Service
    official_quota = fetch_official_quota(pdir)

    gemini_q = official_quota.get("groups", {}).get("gemini", {}).get("buckets", {})
    claude_q = official_quota.get("groups", {}).get("claude_gpt", {}).get("buckets", {})

    g_5h = gemini_q.get("gemini-5h")
    g_wk = gemini_q.get("gemini-weekly")
    c_wk = claude_q.get("3p-weekly")

    # Comprehensive Usability Assessment
    g_exhausted = bucket_is_depleted(g_wk)
    c_exhausted = bucket_is_depleted(c_wk)
    if official_quota.get("available"):
        weekly_exhausted = g_exhausted
    else:
        weekly_exhausted = bool(profile.get("weekly_quota_exhausted", False))

    g_5h_disabled = bool(g_5h and g_5h.get("disabled", False))
    g_5h_rem = _safe_num(g_5h, "remainingPct", 100.0)
    g_5h_frac = _safe_num(g_5h, "remainingFraction", 1.0)
    g_wk_frac = _safe_num(g_wk, "remainingFraction", 1.0)

    auth_valid = bool(profile.get("auth", {}).get("is_valid", False))

    # Check token expiry directly via inspect_token_file
    token_file = pdir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    token_auth = inspect_token_file(token_file, now_ts=current_ts)
    token_exp_info = token_auth.get("expiry_info", {})
    token_is_expired = token_exp_info.get("is_expired", False)

    oq_reason = str(official_quota.get("reason", ""))
    oq_reason_lower = oq_reason.lower()
    is_validation_required = bool(official_quota.get("validation_required"))
    is_region = (
        not is_validation_required
        and (
            profile.get("region_restricted")
            or "地区" in profile.get("description", "")
            or "region" in oq_reason_lower
            or "403" in oq_reason
        )
    )

    is_target_eligible = True
    target_ineligible_reason = ""

    if not auth_valid:
        usability = {
            "code": "NOT_AUTH",
            "label": "○ 未登录",
            "badge_class": "status-not-auth",
            "is_usable": False,
            "reason": "未登录 Google 账号，需执行 login",
        }
        is_target_eligible = False
        target_ineligible_reason = "未登录 Google 账号"
    elif is_region:
        usability = {
            "code": "REGION_PENDING",
            "label": "⚠️ 地区受限",
            "badge_class": "status-pending",
            "is_usable": False,
            "reason": "Google 账号地区受限",
        }
        is_target_eligible = False
        target_ineligible_reason = "Google 账号地区受限"
    elif is_validation_required:
        usability = {
            "code": "VERIFICATION_REQUIRED",
            "label": "⚠️ 需账号验证",
            "badge_class": "status-pending",
            "is_usable": False,
            "reason": oq_reason or "Google 触发账号安全验证 (VALIDATION_REQUIRED)，已自动暂停后台轮询",
        }
        is_target_eligible = False
        target_ineligible_reason = "账号需安全验证 (已退避)"
    elif token_is_expired or (not official_quota.get("available") and ("过期" in oq_reason or "expired" in oq_reason_lower or "invalid_grant" in oq_reason_lower)):
        usability = {
            "code": "TOKEN_EXPIRED",
            "label": "⚠️ 凭证已过期",
            "badge_class": "status-pending",
            "is_usable": False,
            "reason": oq_reason or "Access Token 已过期，请重新登录或刷新凭证",
        }
        is_target_eligible = False
        target_ineligible_reason = "凭证已过期 (需刷新或登录)"
    elif g_exhausted and c_exhausted:
        usability = {
            "code": "WEEKLY_EXHAUSTED",
            "label": "🚫 周额度已耗尽",
            "badge_class": "status-exhausted",
            "is_usable": False,
            "reason": "Gemini 与 Claude/GPT 周配额均已耗尽",
        }
        is_target_eligible = False
        target_ineligible_reason = "周配额已耗尽"
    elif g_exhausted:
        usability = {
            "code": "WEEKLY_EXHAUSTED",
            "label": "🚫 Gemini周额耗尽",
            "badge_class": "status-exhausted",
            "is_usable": False,
            "reason": "Gemini 周配额已达上限",
        }
        is_target_eligible = False
        target_ineligible_reason = "Gemini 周配额已耗尽"
    elif g_5h_disabled:
        usability = {
            "code": "COOLDOWN_5H",
            "label": "⏳ 5H限额停用",
            "badge_class": "status-cooldown",
            "is_usable": False,
            "reason": "周配额已耗尽，Gemini 5小时限额停用",
        }
        is_target_eligible = False
        target_ineligible_reason = "5小时配额已停用"
    elif g_5h and g_5h_frac == 0:
        usability = {
            "code": "COOLDOWN_5H",
            "label": "⏳ 5H已耗尽 (0%)",
            "badge_class": "status-cooldown",
            "is_usable": False,
            "reason": "Gemini 5小时配额已完全耗尽，等待窗口重置",
        }
        is_target_eligible = False
        target_ineligible_reason = "5小时配额已完全耗尽 (0%)"
    elif g_5h and min_buffer_pct > 0 and g_5h_rem <= min_buffer_pct:
        usability = {
            "code": "COOLDOWN_5H",
            "label": f"⏳ 触碰保底 ({round(g_5h_rem)}%)",
            "badge_class": "status-cooldown",
            "is_usable": False,
            "reason": f"Gemini 5小时配额触碰预设保底余量 ({min_buffer_pct}%)",
        }
        is_target_eligible = False
        target_ineligible_reason = f"配额低于保底余量 ({round(g_5h_rem)}% <= {min_buffer_pct}%)"
    elif c_exhausted and not g_exhausted:
        usability = {
            "code": "CLAUDE_EXHAUSTED",
            "label": "⚠️ Claude已耗尽",
            "badge_class": "status-cooldown",
            "is_usable": True,
            "reason": "Claude/GPT 周配额已耗尽，Gemini 可用",
        }
        is_target_eligible = True
        target_ineligible_reason = ""
    elif g_5h and g_5h_frac < 0.1:
        usability = {
            "code": "COOLDOWN_5H",
            "label": f"⏳ 5H余量低 ({round(g_5h_rem)}%)",
            "badge_class": "status-cooldown",
            "is_usable": False,
            "reason": "Gemini 5小时配额余量不足 10%",
        }
        is_target_eligible = False
        target_ineligible_reason = f"5小时配额不足 10% ({round(g_5h_rem)}%)"
    elif (g_wk and g_wk_frac < 1.0) or (g_5h and g_5h_frac < 1.0):
        g_rem_wk = _safe_num(g_wk, "remainingPct", 100.0)
        is_low_weekly = bool(g_wk and g_rem_wk <= 25.0)
        is_low_5h = bool(g_5h and g_5h_rem <= 25.0)
        is_warning = is_low_weekly or is_low_5h
        is_critical = bool((g_wk and g_rem_wk <= 10.0) or (g_5h and g_5h_rem <= 10.0))

        code = "LOW_WEEKLY" if is_low_weekly else "READY"
        badge_class = "status-exhausted" if is_critical else ("status-warning" if is_warning else "status-ready")
        label = (
            f"● 可用 (周: {round(g_rem_wk)}% | 5H: {round(g_5h_rem)}%)"
            if g_5h
            else f"● 可用 (周: {round(g_rem_wk)}%)"
        )
        reason = (
            f"Gemini 周度剩余 {round(g_rem_wk)}%, 5小时剩余 {round(g_5h_rem)}%"
            if g_5h
            else f"Gemini 周度剩余 {round(g_rem_wk)}%"
        )
        if is_critical:
            reason += " (配额告急 <=10%)"
        elif is_low_weekly:
            reason += " (周配额告急预警)"
        usability = {
            "code": code,
            "label": label,
            "badge_class": badge_class,
            "is_usable": True,
            "reason": reason,
        }
        is_target_eligible = True
        target_ineligible_reason = ""
    elif not official_quota.get("available"):
        usability = {
            "code": "READY",
            "label": "● 可用",
            "badge_class": "status-ready",
            "is_usable": True,
            "reason": "凭证有效 (未获取官方配额)",
        }
        is_target_eligible = True
        target_ineligible_reason = ""
    elif stats_5h["requests"] > 0:
        usability = {
            "code": "READY",
            "label": "● 可用",
            "badge_class": "status-ready",
            "is_usable": True,
            "reason": "配额充裕",
        }
        is_target_eligible = True
        target_ineligible_reason = ""
    else:
        usability = {
            "code": "READY",
            "label": "● 满额可用",
            "badge_class": "status-ready",
            "is_usable": True,
            "reason": "配额充裕 (100%)",
        }
        is_target_eligible = True
        target_ineligible_reason = ""

    usability["is_target_eligible"] = is_target_eligible
    usability["target_ineligible_reason"] = target_ineligible_reason

    return {
        "id": profile["id"],
        "name": profile["name"],
        "email": profile["email"],
        "auth": profile["auth"],
        "token_expiry": token_exp_info,
        "active_pids": profile["active_pids"],
        "region_restricted": bool(profile.get("region_restricted")),
        "show_on_dashboard": profile_on_dashboard(profile),
        "subscription": official_quota.get("subscription") or subscription_from_load_code_assist(None),
        "weekly_quota_exhausted": weekly_exhausted,
        "usability": usability,
        "official_quota": official_quota,
        "stats_5h": stats_5h,
        "stats_7d": stats_7d,
        "stats_all": stats_all,
        "daily_stats": daily_stats,
        "calendar_stats": calendar_stats,
        "today_hourly": today_hourly,
        "today_stats": calendar_stats.get(datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d"), {
            "date": datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d"),
            "requests": 0,
            "prompt_tokens": 0,
            "candidate_tokens": 0,
            "cached_tokens": 0,
            "thinking_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "models": {},
        }),
        "conversations": conversations_list,
    }


def collect_host_usage_export(
    manager=None,
    current_ts: Optional[float] = None,
    real_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect lightweight, read-only local token usage across Antigravity Desktop, IDE, CLI, and profiles.

    Never reads OAuth secrets, never calls external Google APIs, never exports conversation content,
    and never recursively pulls remote peers.
    """
    if current_ts is None:
        current_ts = time.time()

    if real_home is None:
        if manager is not None and getattr(manager, "real_home", None):
            real_home = Path(manager.real_home)
        else:
            from .utils import detect_real_home
            real_home = detect_real_home()

    gemini_root = Path(real_home) / ".gemini"
    candidates: list[tuple[str, str, str, Optional[str], Path]] = [
        ("antigravity-desktop", "desktop", "Antigravity Desktop", None, gemini_root / "antigravity"),
        ("antigravity-ide", "ide", "Antigravity IDE", None, gemini_root / "antigravity-ide"),
    ]

    if manager is not None and hasattr(manager, "list_profiles"):
        try:
            for p in manager.list_profiles():
                pdir = Path(p["profile_dir"]) / ".gemini" / "antigravity-cli"
                candidates.append((
                    f"profile-{p.get('name', p.get('id', 'unknown'))}",
                    "profile",
                    f"Profile {p.get('name', p.get('id', ''))}",
                    p.get("email") or None,
                    pdir,
                ))
        except Exception:
            pass

    candidates.append(("antigravity-cli", "cli", "Antigravity CLI", None, gemini_root / "antigravity-cli"))

    seen_dirs: set[str] = set()
    seen_cids: set[str] = set()
    sources = []
    totals = {
        "stats_5h": _empty_stats_bucket(),
        "stats_7d": _empty_stats_bucket(),
        "stats_all": _empty_stats_bucket(),
    }
    totals_calendar = _init_calendar_range(current_ts)
    totals_today_hourly = _init_today_hourly(current_ts)

    for source_id, kind, label, email, data_dir in candidates:
        convos_dir = data_dir / "conversations"
        if not convos_dir.is_dir():
            continue
        try:
            resolved_dir = str(convos_dir.resolve())
        except OSError:
            resolved_dir = str(convos_dir)
        if resolved_dir in seen_dirs:
            continue
        seen_dirs.add(resolved_dir)

        scanned = scan_conversations_dir(
            data_dir,
            current_ts=current_ts,
            include_conversations=False,
            seen_cids=seen_cids,
        )
        if scanned["conversation_count"] == 0 and scanned["stats_all"]["total_tokens"] == 0:
            continue

        for scope in ("stats_5h", "stats_7d", "stats_all"):
            _add_stats_bucket(totals[scope], scanned[scope])
        for d_str, d_stat in scanned["calendar_stats"].items():
            if d_str in totals_calendar:
                _add_stats_bucket(totals_calendar[d_str], d_stat)
        for h_str, h_stat in scanned["today_hourly"].items():
            if h_str in totals_today_hourly:
                _add_stats_bucket(totals_today_hourly[h_str], h_stat)

        sources.append({
            "source_id": source_id,
            "kind": kind,
            "label": label,
            "email": email,
            "conversation_count": scanned["conversation_count"],
            "stats_5h": scanned["stats_5h"],
            "stats_7d": scanned["stats_7d"],
            "stats_all": scanned["stats_all"],
            "today_stats": scanned["today_stats"],
            "daily_stats": scanned["daily_stats"],
            "calendar_stats": {
                d: s
                for d, s in scanned["calendar_stats"].items()
                if s.get("total_tokens") or s.get("requests")
            },
        })

    today_str = datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d")
    totals["today"] = totals_calendar.get(today_str, _empty_stats_bucket(date_str=today_str))

    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = "unknown-host"

    return {
        "schema_version": 1,
        "host_id": hostname,
        "hostname": hostname,
        "platform": sys.platform,
        "generated_at": datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d %H:%M:%S"),
        "today_date": today_str,
        "timestamp": current_ts,
        "sources": sources,
        "totals": totals,
        "totals_calendar": totals_calendar,
        "totals_today_hourly": totals_today_hourly,
    }


def _load_peer_cache(cache_file: Path) -> Optional[Dict[str, Any]]:
    if not cache_file.is_file():
        return None
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            return data
    except Exception:
        pass
    return None


def _build_peer_view(
    peer: Dict[str, Any],
    payload: Optional[Dict[str, Any]],
    current_ts: float,
    status: str,
    stale: bool,
    synced_at_ts: Optional[float],
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """Normalize a remote peer snapshot onto the current time window with stale 5h/7d decay."""
    today_str = datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d")
    cal = _init_calendar_range(current_ts)
    today_hourly = _init_today_hourly(current_ts)
    stats_5h = _empty_stats_bucket()
    stats_7d = _empty_stats_bucket()
    stats_all = _empty_stats_bucket()
    sources_summary = []
    hostname = None
    platform_name = None

    if isinstance(payload, dict):
        hostname = payload.get("hostname") or payload.get("host_id")
        platform_name = payload.get("platform")
        raw_cal = payload.get("totals_calendar")
        if isinstance(raw_cal, dict):
            for d_str, d_stat in raw_cal.items():
                if d_str in cal:
                    _add_stats_bucket(cal[d_str], d_stat)

        raw_hourly = payload.get("totals_today_hourly")
        if payload.get("today_date") == today_str and isinstance(raw_hourly, dict):
            for h_str, h_stat in raw_hourly.items():
                if h_str in today_hourly:
                    _add_stats_bucket(today_hourly[h_str], h_stat)

        raw_totals = payload.get("totals") if isinstance(payload.get("totals"), dict) else {}
        _add_stats_bucket(stats_all, raw_totals.get("stats_all"))

        snap_ts = float(payload.get("timestamp") or synced_at_ts or 0.0)
        age_sec = max(0.0, current_ts - snap_ts) if snap_ts else 1e9
        if age_sec <= 5 * 3600:
            _add_stats_bucket(stats_5h, raw_totals.get("stats_5h"))

        seven_day_keys = [
            (datetime.fromtimestamp(current_ts) - timedelta(days=6 - i)).strftime("%Y-%m-%d")
            for i in range(7)
        ]
        if not stale and payload.get("today_date") == today_str and isinstance(raw_totals.get("stats_7d"), dict):
            _add_stats_bucket(stats_7d, raw_totals.get("stats_7d"))
        else:
            # Recompute 7-day rolling totals from calendar days so stale snapshots never over-report
            for d_str in seven_day_keys:
                if d_str in cal:
                    _add_stats_bucket(stats_7d, cal[d_str])

        raw_sources = [s for s in (payload.get("sources") or []) if isinstance(s, dict)]
        has_any_src_daily = any(
            isinstance(s.get("daily_stats"), dict) or isinstance(s.get("calendar_stats"), dict)
            for s in raw_sources
        )
        active_7d_sids = [
            str(s.get("source_id", ""))
            for s in raw_sources
            if int((s.get("stats_7d") or {}).get("total_tokens", 0) or 0) > 0
        ]
        single_7d_fallback_sid = active_7d_sids[0] if (not has_any_src_daily and len(active_7d_sids) == 1) else None
        active_all_sids = [
            str(s.get("source_id", ""))
            for s in raw_sources
            if int((s.get("stats_all") or {}).get("total_tokens", 0) or 0) > 0
        ]
        single_all_fallback_sid = active_all_sids[0] if (not has_any_src_daily and len(active_all_sids) == 1) else None

        for src in raw_sources:
            sid = str(src.get("source_id", ""))
            src_stats_5h = _empty_stats_bucket()
            if age_sec <= 5 * 3600:
                _add_stats_bucket(src_stats_5h, src.get("stats_5h"))
            src_stats_all = _empty_stats_bucket()
            _add_stats_bucket(src_stats_all, src.get("stats_all"))

            src_daily_stats = {d: _empty_stats_bucket(date_str=d) for d in seven_day_keys}
            raw_src_daily = src.get("daily_stats")
            raw_src_cal = src.get("calendar_stats")
            if isinstance(raw_src_daily, dict):
                for d_str in seven_day_keys:
                    if isinstance(raw_src_daily.get(d_str), dict):
                        _add_stats_bucket(src_daily_stats[d_str], raw_src_daily[d_str])
            elif isinstance(raw_src_cal, dict):
                for d_str in seven_day_keys:
                    if isinstance(raw_src_cal.get(d_str), dict):
                        _add_stats_bucket(src_daily_stats[d_str], raw_src_cal[d_str])
            elif sid and sid == single_7d_fallback_sid:
                for d_str in seven_day_keys:
                    if d_str in cal:
                        _add_stats_bucket(src_daily_stats[d_str], cal[d_str])

            src_calendar_stats: Dict[str, Dict[str, Any]] = {}
            if isinstance(raw_src_cal, dict):
                for d_str, d_stat in raw_src_cal.items():
                    if d_str in cal and isinstance(d_stat, dict) and (d_stat.get("total_tokens") or d_stat.get("requests")):
                        bucket = _empty_stats_bucket(date_str=d_str)
                        _add_stats_bucket(bucket, d_stat)
                        src_calendar_stats[d_str] = bucket
            elif isinstance(raw_src_daily, dict):
                for d_str, d_stat in src_daily_stats.items():
                    if d_stat.get("total_tokens") or d_stat.get("requests"):
                        bucket = _empty_stats_bucket(date_str=d_str)
                        _add_stats_bucket(bucket, d_stat)
                        src_calendar_stats[d_str] = bucket
            elif sid and sid == single_all_fallback_sid:
                for d_str, d_stat in cal.items():
                    if d_stat.get("total_tokens") or d_stat.get("requests"):
                        bucket = _empty_stats_bucket(date_str=d_str)
                        _add_stats_bucket(bucket, d_stat)
                        src_calendar_stats[d_str] = bucket

            src_stats_7d = _empty_stats_bucket()
            if not stale and payload.get("today_date") == today_str and isinstance(src.get("stats_7d"), dict):
                _add_stats_bucket(src_stats_7d, src.get("stats_7d"))
            else:
                for d_str in seven_day_keys:
                    _add_stats_bucket(src_stats_7d, src_daily_stats[d_str])

            sources_summary.append({
                "source_id": sid,
                "kind": src.get("kind", ""),
                "label": src.get("label", sid),
                "email": src.get("email"),
                "conversation_count": int(src.get("conversation_count", 0) or 0),
                "total_tokens": int((src.get("stats_all") or {}).get("total_tokens", 0) or 0),
                "today_tokens": int((src.get("today_stats") or {}).get("total_tokens", 0) or 0),
                "stats_5h": src_stats_5h,
                "stats_7d": src_stats_7d,
                "stats_all": src_stats_all,
                "daily_stats": src_daily_stats,
                "calendar_stats": src_calendar_stats,
            })

    today_stats = cal.get(today_str, _empty_stats_bucket(date_str=today_str))
    return {
        "id": peer["id"],
        "label": peer.get("label") or peer["id"],
        "default_account": str(peer.get("default_account") or ""),
        "hostname": hostname,
        "platform": platform_name,
        "status": status,
        "stale": stale,
        "last_sync_ts": synced_at_ts,
        "last_sync_at": (
            datetime.fromtimestamp(synced_at_ts).strftime("%Y-%m-%d %H:%M:%S")
            if synced_at_ts
            else None
        ),
        "error": error,
        "sources": sources_summary,
        "totals": {
            "stats_5h": stats_5h,
            "stats_7d": stats_7d,
            "stats_all": stats_all,
            "today": today_stats,
        },
        "calendar_stats": cal,
        "today_hourly": today_hourly,
        "today_stats": today_stats,
    }


def ingest_remote_peer_push(
    manager,
    peer_id: str,
    payload: Dict[str, Any],
    label: Optional[str] = None,
    default_account: Optional[str] = None,
    current_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Validate and persist a usage export pushed by a remote peer."""
    if current_ts is None:
        current_ts = time.time()

    pid = manager.validate_peer_id(peer_id)
    if not isinstance(payload, dict) or not isinstance(payload.get("totals_calendar"), dict):
        raise ValueError("Invalid usage export payload")

    peer = manager.ensure_push_peer(pid, label=label, default_account=default_account)
    cache_dir = (
        manager.get_remote_cache_dir()
        if hasattr(manager, "get_remote_cache_dir")
        else Path(manager.base_dir) / "remote_usage_cache"
    )
    cache_file = cache_dir / f"{pid}.json"
    envelope = {
        "peer_id": pid,
        "label": peer.get("label") or pid,
        "mode": "push",
        "synced_at": current_ts,
        "synced_at_str": datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d %H:%M:%S"),
        "payload": payload,
    }
    cache_dir.mkdir(parents=True, exist_ok=True)
    secure_write_json(cache_file, envelope, mode=0o600)

    view = _build_peer_view(
        peer,
        payload=payload,
        current_ts=current_ts,
        status="online",
        stale=False,
        synced_at_ts=current_ts,
        error=None,
    )
    with _REMOTE_PEER_MEM_LOCK:
        _REMOTE_PEER_MEM_CACHE[pid] = (current_ts, view)
    return view


def push_usage_to_hub(
    manager,
    hub_url: str,
    peer_id: str,
    label: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = 10.0,
    current_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Collect local usage export and push it to a remote Hub dashboard's /api/peers/push endpoint."""
    exported = collect_host_usage_export(manager, current_ts=current_ts)
    norm_url = manager.normalize_peer_url(hub_url) if hasattr(manager, "normalize_peer_url") else str(hub_url).rstrip("/")
    push_url = norm_url.rstrip("/") + "/api/peers/push"
    body_bytes = json.dumps({
        "peer_id": peer_id,
        "label": (label or peer_id),
        "payload": exported,
    }, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "agy-multi-peer-push",
    }
    tok = str(token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    req = urllib.request.Request(push_url, data=body_bytes, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        raw = resp.read()
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Invalid response from Hub")
    return parsed


def pull_remote_peer(
    peer: Dict[str, Any],
    cache_dir: Path,
    current_ts: Optional[float] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Actively pull usage export from a remote peer with atomic disk cache fallback when offline."""
    if current_ts is None:
        current_ts = time.time()

    pid = str(peer["id"])
    cache_file = cache_dir / f"{pid}.json"
    in_pytest = "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules

    if not force and not in_pytest:
        with _REMOTE_PEER_MEM_LOCK:
            mem_entry = _REMOTE_PEER_MEM_CACHE.get(pid)
            if mem_entry is not None and (current_ts - mem_entry[0] < _REMOTE_PULL_TTL):
                return mem_entry[1]

    cached = _load_peer_cache(cache_file)
    cached_ts = float(cached.get("synced_at") or 0.0) if cached is not None else 0.0
    peer_url = str(peer.get("url") or "")

    if peer_url.startswith("push://"):
        if cached is not None:
            is_fresh = cached_ts > 0 and (current_ts - cached_ts) <= _REMOTE_PUSH_ONLINE_TTL
            view = _build_peer_view(
                peer,
                payload=cached.get("payload"),
                current_ts=current_ts,
                status="online" if is_fresh else "offline",
                stale=not is_fresh,
                synced_at_ts=cached.get("synced_at"),
                error=None if is_fresh else "Push snapshot stale",
            )
        else:
            view = _build_peer_view(
                peer,
                payload=None,
                current_ts=current_ts,
                status="offline",
                stale=True,
                synced_at_ts=None,
                error="Waiting for first push",
            )
        with _REMOTE_PEER_MEM_LOCK:
            _REMOTE_PEER_MEM_CACHE[pid] = (current_ts, view)
        return view

    if (
        cached is not None
        and cached.get("mode") == "push"
        and cached_ts > 0
        and (current_ts - cached_ts) <= _REMOTE_PUSH_ONLINE_TTL
    ):
        view = _build_peer_view(
            peer,
            payload=cached.get("payload"),
            current_ts=current_ts,
            status="online",
            stale=False,
            synced_at_ts=cached.get("synced_at"),
            error=None,
        )
        with _REMOTE_PEER_MEM_LOCK:
            _REMOTE_PEER_MEM_CACHE[pid] = (current_ts, view)
        return view

    export_url = peer_url.rstrip("/") + "/api/usage/export"
    timeout = float(peer.get("timeout", 3.0))
    headers = {"Accept": "application/json", "User-Agent": "agy-multi-hub"}
    token = str(peer.get("token") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    payload = None
    err_msg = None
    try:
        req = urllib.request.Request(export_url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict) or not isinstance(parsed.get("totals_calendar"), dict):
            raise ValueError("Invalid export payload structure")
        payload = parsed
    except urllib.error.HTTPError as e:
        err_msg = f"HTTP {e.code}"
    except urllib.error.URLError as e:
        err_msg = str(getattr(e, "reason", e))
    except Exception as e:
        err_msg = str(e)

    if payload is not None:
        envelope = {
            "peer_id": pid,
            "label": peer.get("label") or pid,
            "synced_at": current_ts,
            "synced_at_str": datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d %H:%M:%S"),
            "payload": payload,
        }
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            secure_write_json(cache_file, envelope, mode=0o600)
        except Exception:
            pass
        view = _build_peer_view(
            peer,
            payload=payload,
            current_ts=current_ts,
            status="online",
            stale=False,
            synced_at_ts=current_ts,
            error=None,
        )
    else:
        if cached is not None:
            view = _build_peer_view(
                peer,
                payload=cached.get("payload"),
                current_ts=current_ts,
                status="offline",
                stale=True,
                synced_at_ts=cached.get("synced_at"),
                error=err_msg,
            )
        else:
            view = _build_peer_view(
                peer,
                payload=None,
                current_ts=current_ts,
                status="offline",
                stale=True,
                synced_at_ts=None,
                error=err_msg,
            )

    with _REMOTE_PEER_MEM_LOCK:
        _REMOTE_PEER_MEM_CACHE[pid] = (current_ts, view)
    return view


def get_all_usage(
    manager,
    include_remote: bool = True,
    force_remote_sync: bool = False,
) -> Dict[str, Any]:
    """Collects usage across all configured profiles and (when configured) remote peers."""
    profiles = manager.list_profiles()
    current_ts = time.time()
    config = manager.get_config() if hasattr(manager, "get_config") else {"min_buffer_pct": 0.0}
    min_buffer_pct = float(config.get("min_buffer_pct", 0.0))

    accounts_usage = []
    local_totals = {
        "stats_5h": _empty_stats_bucket(),
        "stats_7d": _empty_stats_bucket(),
        "stats_all": _empty_stats_bucket(),
        "usable_accounts": 0,
        "exhausted_accounts": 0,
    }
    local_totals_calendar = _init_calendar_range(current_ts)
    local_totals_today_hourly = _init_today_hourly(current_ts)

    if profiles:
        # Cap concurrency to 2 so cold quota fetches don't burst all Google accounts simultaneously from one IP.
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(2, len(profiles))) as ex:
            futs = [ex.submit(get_profile_usage, p, current_ts, min_buffer_pct) for p in profiles]
            raw_usages = [f.result() for f in futs]
    else:
        raw_usages = []

    for u in raw_usages:
        if hasattr(manager, "get_active_profile_sessions"):
            try:
                u["active_sessions"] = manager.get_active_profile_sessions(u["name"])
            except Exception:
                u["active_sessions"] = []
        accounts_usage.append(u)
        if not u.get("show_on_dashboard", True):
            continue

        if u["usability"]["is_usable"]:
            local_totals["usable_accounts"] += 1
        if u["usability"]["code"] == "WEEKLY_EXHAUSTED":
            local_totals["exhausted_accounts"] += 1

        for scope in ("stats_5h", "stats_7d", "stats_all"):
            _add_stats_bucket(local_totals[scope], u[scope])

        for d_str, d_stat in u.get("calendar_stats", {}).items():
            if d_str in local_totals_calendar:
                _add_stats_bucket(local_totals_calendar[d_str], d_stat)
        for h_str, h_stat in u.get("today_hourly", {}).items():
            if h_str in local_totals_today_hourly:
                _add_stats_bucket(local_totals_today_hourly[h_str], h_stat)

    today_str = datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d")
    local_totals["today"] = local_totals_calendar.get(today_str, _empty_stats_bucket(date_str=today_str))

    # Build combined totals (start as deep-ish copy of local)
    totals = {
        "stats_5h": _empty_stats_bucket(),
        "stats_7d": _empty_stats_bucket(),
        "stats_all": _empty_stats_bucket(),
        "usable_accounts": local_totals["usable_accounts"],
        "exhausted_accounts": local_totals["exhausted_accounts"],
    }
    for scope in ("stats_5h", "stats_7d", "stats_all"):
        _add_stats_bucket(totals[scope], local_totals[scope])

    totals_calendar = _init_calendar_range(current_ts)
    for d_str, d_stat in local_totals_calendar.items():
        _add_stats_bucket(totals_calendar[d_str], d_stat)

    totals_today_hourly = _init_today_hourly(current_ts)
    for h_str, h_stat in local_totals_today_hourly.items():
        _add_stats_bucket(totals_today_hourly[h_str], h_stat)

    remote_peers_data = []
    if include_remote and hasattr(manager, "list_remote_peers"):
        enabled_peers = [p for p in manager.list_remote_peers(include_tokens=True) if p.get("enabled", True)]
        if enabled_peers:
            cache_dir = (
                manager.get_remote_cache_dir()
                if hasattr(manager, "get_remote_cache_dir")
                else Path(manager.base_dir) / "remote_usage_cache"
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(enabled_peers))) as ex:
                p_futs = [
                    ex.submit(pull_remote_peer, peer, cache_dir, current_ts, force_remote_sync)
                    for peer in enabled_peers
                ]
                remote_peers_data = [f.result() for f in p_futs]

            for pv in remote_peers_data:
                p_totals = pv.get("totals") or {}
                for scope in ("stats_5h", "stats_7d", "stats_all"):
                    _add_stats_bucket(totals[scope], p_totals.get(scope))
                for d_str, d_stat in (pv.get("calendar_stats") or {}).items():
                    if d_str in totals_calendar:
                        _add_stats_bucket(totals_calendar[d_str], d_stat)
                for h_str, h_stat in (pv.get("today_hourly") or {}).items():
                    if h_str in totals_today_hourly:
                        _add_stats_bucket(totals_today_hourly[h_str], h_stat)

    totals["today"] = totals_calendar.get(today_str, _empty_stats_bucket(date_str=today_str))

    # Merge remote peer source usage into matching local accounts (after totals are finalized)
    if remote_peers_data and accounts_usage:
        acc_by_email: Dict[str, Dict[str, Any]] = {}
        acc_by_name: Dict[str, Dict[str, Any]] = {}
        for acc in accounts_usage:
            em = str(acc.get("email") or "").strip().lower()
            nm = str(acc.get("name") or "").strip().lower()
            if em:
                acc_by_email[em] = acc
            if nm:
                acc_by_name[nm] = acc

        for pv in remote_peers_data:
            default_key = str(pv.get("default_account") or "").strip().lower()
            for src in pv.get("sources") or []:
                if not isinstance(src, dict):
                    continue
                target_acc = None
                src_email = str(src.get("email") or "").strip().lower()
                src_kind = str(src.get("kind") or "")
                src_id = str(src.get("source_id") or "")
                if src_email:
                    target_acc = acc_by_email.get(src_email)
                elif src_kind == "profile" and src_id.startswith("profile-"):
                    target_acc = acc_by_name.get(src_id[8:].strip().lower())
                elif default_key:
                    target_acc = acc_by_name.get(default_key) or acc_by_email.get(default_key)
                if target_acc is None:
                    continue

                for scope in ("stats_5h", "stats_7d", "stats_all"):
                    _add_stats_bucket(target_acc[scope], src.get(scope))
                target_daily = target_acc.get("daily_stats") or {}
                for d_str, d_stat in (src.get("daily_stats") or {}).items():
                    if d_str in target_daily:
                        _add_stats_bucket(target_daily[d_str], d_stat)
                target_cal = target_acc.get("calendar_stats") or {}
                src_cal = src.get("calendar_stats") or src.get("daily_stats") or {}
                for d_str, d_stat in src_cal.items():
                    if d_str in target_cal:
                        _add_stats_bucket(target_cal[d_str], d_stat)
                target_acc["today_stats"] = target_cal.get(today_str, target_acc.get("today_stats"))

    return {
        "generated_at": datetime.fromtimestamp(current_ts).strftime("%Y-%m-%d %H:%M:%S"),
        "today_date": today_str,
        "current_hour": datetime.fromtimestamp(current_ts).hour,
        "timestamp": current_ts,
        "accounts": accounts_usage,
        "totals": totals,
        "totals_calendar": totals_calendar,
        "totals_today_hourly": totals_today_hourly,
        "local_totals": local_totals,
        "local_totals_calendar": local_totals_calendar,
        "local_totals_today_hourly": local_totals_today_hourly,
        "remote_peers": remote_peers_data,
        "config": config,
    }


def render_html_dashboard(usage_data: Dict[str, Any]) -> str:
    """Renders a self-contained dual-theme Liquid Glass HTML usage dashboard with concentric semi-arc gauges."""
    safe_json = json.dumps(usage_data, ensure_ascii=False).replace("</", "<\\/")
    return _DASHBOARD_HTML_TEMPLATE.replace("__AGY_USAGE_DATA_JSON__", safe_json)


_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="color-scheme" content="light dark">
  <script id="theme-init">
    try {
      var saved = localStorage.getItem("color-scheme");
      document.querySelector('meta[name="color-scheme"]').content = saved || "light dark";
    } catch (_) {}
  </script>
  <title>agy-multi — 多账号监控看板</title>
  <style>
    :root {
      color-scheme: light dark;

      /* Spring & fluid easing tokens */
      --ease-out: cubic-bezier(0.23, 1, 0.32, 1);
      --ease-in-out: cubic-bezier(0.77, 0, 0.175, 1);
      --ease-drawer: cubic-bezier(0.32, 0.72, 0, 1);
      --spring-jelly: linear(
        0, 0.009, 0.035 2.1%, 0.141 4.4%, 0.723 12.9%, 0.938 16.7%, 1.017 19.3%,
        1.077 22.1%, 1.102 25.1%, 1.095 28.4%, 1.045 35.1%, 0.996 42.4%,
        0.979 48.2%, 0.986 58.6%, 1.003 72.1%, 1
      );
      --spring-fluid: linear(
        0, 0.012, 0.048 2.4%, 0.193 5.3%, 0.562 11.4%, 0.808 17.2%, 0.941 23.2%,
        0.994 29.8%, 1.008 36.8%, 1.004 48.4%, 1 68%, 1
      );

      /* Dynamic buffer threshold updated by slider */
      --buffer-pct: 5%;

      /* Studio Canvas: Warm Cream-Ivory Daylight (zero cyan) / Jewel-Muted Night */
      --bg-canvas: light-dark(#F5F1E8, #090A0E);
      --bg-light-top: light-dark(rgba(255, 253, 247, 0.96), rgba(91, 180, 229, 0.06));
      --bg-light-left: light-dark(rgba(217, 159, 67, 0.075), rgba(91, 180, 229, 0.045));
      --bg-light-right: light-dark(rgba(186, 132, 86, 0.055), rgba(164, 139, 224, 0.045));

      /* Liquid Glass Material Tokens */
      --glass-card-bg: light-dark(rgba(255, 253, 248, 0.74), rgba(20, 22, 29, 0.58));
      --glass-card-bg-hover: light-dark(rgba(255, 253, 249, 0.86), rgba(26, 29, 37, 0.66));
      --glass-dock-bg: light-dark(rgba(255, 252, 245, 0.82), rgba(16, 18, 24, 0.66));
      --glass-well-bg: light-dark(rgba(45, 36, 24, 0.055), rgba(255, 255, 255, 0.06));
      --glass-thumb-bg: light-dark(rgba(255, 254, 250, 0.96), rgba(255, 255, 255, 0.145));
      --glass-thumb-border: light-dark(rgba(255, 254, 250, 0.98), rgba(255, 255, 255, 0.20));
      --glass-thumb-shadow: light-dark(
        0 1px 2px rgba(45, 36, 24, 0.08), 0 4px 12px rgba(45, 36, 24, 0.06),
        0 1px 2px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.24)
      );
      --glass-border: light-dark(rgba(45, 36, 24, 0.095), rgba(255, 255, 255, 0.095));
      --glass-border-strong: light-dark(rgba(45, 36, 24, 0.18), rgba(255, 255, 255, 0.18));
      --glass-border-subtle: light-dark(rgba(45, 36, 24, 0.06), rgba(255, 255, 255, 0.06));
      --glass-rim: inset 0 1px 0 light-dark(rgba(255, 254, 250, 0.96), rgba(255, 255, 255, 0.11));
      --glass-shadow: light-dark(
        0 1px 2px rgba(45, 36, 24, 0.04), 0 10px 28px -12px rgba(45, 36, 24, 0.10),
        0 14px 36px -14px rgba(0, 0, 0, 0.60)
      );
      --glass-dock-shadow: light-dark(
        0 1px 3px rgba(45, 36, 24, 0.05), 0 12px 32px -12px rgba(45, 36, 24, 0.14),
        0 16px 40px -12px rgba(0, 0, 0, 0.68)
      );
      --glass-sheen: light-dark(rgba(255, 253, 245, 0.46), rgba(255, 255, 255, 0.06));

      --bg-solid-fallback: light-dark(#FCF9F2, #15171E);
      --bg-elevated: light-dark(rgba(45, 36, 24, 0.038), rgba(255, 255, 255, 0.045));
      --bg-hover: light-dark(rgba(45, 36, 24, 0.065), rgba(255, 255, 255, 0.075));

      /* Text Hierarchy: Espresso Ink (Light) / Crisp Platinum (Dark) */
      --text-primary: light-dark(#1F1B16, #EEF1F6);
      --text-secondary: light-dark(#5C5449, #A0A8B6);
      --text-muted: light-dark(#8A8072, #6E7685);

      /* Light: Warm Burnished Ochre & Plum (Zero Cyan) | Dark: Jewel-Muted Sapphire & Lavender */
      --accent: light-dark(#B86A1F, #5BB4E5);
      --accent-soft: light-dark(rgba(184, 106, 31, 0.10), rgba(91, 180, 229, 0.14));
      --accent-border: light-dark(rgba(184, 106, 31, 0.28), rgba(91, 180, 229, 0.30));

      --pool-gemini: light-dark(#2A6F8E, #5BB4E5);
      --pool-gemini-soft: light-dark(rgba(42, 111, 142, 0.40), rgba(91, 180, 229, 0.38));
      --pool-other: light-dark(#6E52A8, #A48BE0);
      --pool-other-soft: light-dark(rgba(110, 82, 168, 0.36), rgba(164, 139, 224, 0.38));

      /* Semantic Statuses */
      --status-green: light-dark(#2E7D52, #34C789);
      --status-green-bg: light-dark(rgba(46, 125, 82, 0.10), rgba(52, 199, 137, 0.13));
      --status-green-border: light-dark(rgba(46, 125, 82, 0.26), rgba(52, 199, 137, 0.28));

      --status-amber: light-dark(#D97706, #F0A93B);
      --status-amber-bg: light-dark(rgba(184, 110, 14, 0.11), rgba(229, 164, 69, 0.14));
      --status-amber-border: light-dark(rgba(184, 110, 14, 0.28), rgba(229, 164, 69, 0.30));

      --status-red: light-dark(#DC2626, #F05252);
      --status-red-bg: light-dark(rgba(196, 62, 62, 0.09), rgba(226, 100, 107, 0.14));
      --status-red-border: light-dark(rgba(196, 62, 62, 0.26), rgba(226, 100, 107, 0.30));

      /* Tier Tints */
      --tier-ultra-fg: light-dark(#A16207, #E8BE6E);
      --tier-ultra-bg: light-dark(rgba(200, 125, 20, 0.12), rgba(232, 190, 110, 0.13));
      --tier-ultra-border: light-dark(rgba(200, 125, 20, 0.30), rgba(232, 190, 110, 0.32));

      --tier-pro-fg: light-dark(#9A5B18, #7CC4EA);
      --tier-pro-bg: light-dark(rgba(184, 106, 31, 0.10), rgba(91, 180, 229, 0.12));
      --tier-pro-border: light-dark(rgba(184, 106, 31, 0.25), rgba(91, 180, 229, 0.26));

      --tier-jio-fg: light-dark(#2F6E52, #54C4B6);
      --tier-jio-bg: light-dark(rgba(47, 110, 82, 0.10), rgba(84, 196, 182, 0.12));
      --tier-jio-border: light-dark(rgba(47, 110, 82, 0.25), rgba(84, 196, 182, 0.28));

      --track-bg: light-dark(rgba(45, 36, 24, 0.09), rgba(255, 255, 255, 0.10));
      --track-exhausted: light-dark(rgba(220, 38, 38, 0.24), rgba(240, 82, 82, 0.28));
      --tick-color: light-dark(#1F1B16, #EEF1F6);

      --btn-primary-bg: light-dark(#241E18, #5BB4E5);
      --btn-primary-fg: light-dark(#FCF9F2, #07121A);
      --btn-primary-hover: light-dark(#382F26, #72C2EC);

      /* Heatmap: Muted Editorial Ochre (Light) / Frosted Sapphire (Dark) */
      --hm-0: light-dark(rgba(45, 36, 24, 0.055), rgba(255, 255, 255, 0.045));
      --hm-1: light-dark(rgba(184, 106, 31, 0.16), rgba(91, 180, 229, 0.14));
      --hm-2: light-dark(rgba(184, 106, 31, 0.34), rgba(91, 180, 229, 0.30));
      --hm-3: light-dark(rgba(168, 92, 24, 0.56), rgba(91, 180, 229, 0.52));
      --hm-4: light-dark(rgba(134, 68, 16, 0.82), rgba(122, 198, 240, 0.78));

      /* Trend Chart Series: Zero-Cyan Warm (Light) / Jewel-Muted (Dark) */
      --series-total: light-dark(#B86A1F, #5BB4E5);
      --series-argon: light-dark(#B86A1F, #5BB4E5);
      --series-flash: light-dark(#2E7D52, #42BE8C);
      --series-claude: light-dark(#6E52A8, #A48BE0);
      --series-neon: light-dark(#3B5B8A, #E5A445);
      --series-carbon: light-dark(#8C5B32, #67B7D1);
      --series-helium: light-dark(#B44B66, #DD7998);
      --series-hydrogen: light-dark(#5C6B73, #8EA4F0);
      --series-pro: light-dark(#A16207, #E8BE6E);
      --series-gpt: light-dark(#6E52A8, #54C4B6);
      --series-other: light-dark(#8A8072, #8B95A7);
      --series-prompt: light-dark(#B86A1F, #5BB4E5);
      --series-cached: light-dark(#6E52A8, #A48BE0);
      --series-output: light-dark(#2E7D52, #42BE8C);
      --series-thinking: light-dark(#B86E0E, #E5A445);

      --backdrop-bg: light-dark(rgba(36, 30, 22, 0.24), rgba(0, 0, 0, 0.56));
      --tooltip-bg: light-dark(rgba(255, 253, 248, 0.94), rgba(22, 24, 32, 0.88));
      --tooltip-shadow: light-dark(0 12px 32px rgba(45, 36, 24, 0.14), 0 14px 36px rgba(0, 0, 0, 0.62));
      --overlay-bg: light-dark(rgba(252, 249, 242, 0.92), rgba(18, 20, 27, 0.84));
      --overlay-shadow: light-dark(0 24px 64px rgba(45, 36, 24, 0.18), 0 26px 68px rgba(0, 0, 0, 0.72));

      --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif;
      --font-mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;

      --radius-sm: 7px;
      --radius-md: 10px;
      --radius-lg: 15px;
      --radius-dock: 18px;
      --radius-pill: 9999px;
    }

    :root:has(> head > meta[name="color-scheme"][content="dark"]) { color-scheme: dark; }
    :root:has(> head > meta[name="color-scheme"][content="light"]) { color-scheme: light; }

    .theme-icon-dark { display: none; }
    .theme-icon-light { display: block; }
    @media (prefers-color-scheme: dark) {
      :root:not(:has(> head > meta[name="color-scheme"][content="light"])) .theme-icon-dark { display: block; }
      :root:not(:has(> head > meta[name="color-scheme"][content="light"])) .theme-icon-light { display: none; }
    }
    :root:has(> head > meta[name="color-scheme"][content="dark"]) .theme-icon-dark { display: block; }
    :root:has(> head > meta[name="color-scheme"][content="dark"]) .theme-icon-light { display: none; }

    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

    html {
      font-family: var(--font-sans);
      font-size: 13.5px;
      line-height: 1.45;
      background-color: var(--bg-canvas);
      color: var(--text-primary);
      -webkit-font-smoothing: antialiased;
      -moz-osx-font-smoothing: grayscale;
    }

    body {
      min-height: 100vh;
      background-color: var(--bg-canvas);
      background-image:
        radial-gradient(ellipse 85% 48% at 50% -12%, var(--bg-light-top) 0%, transparent 65%),
        radial-gradient(circle at 10% 24%, var(--bg-light-left) 0%, transparent 40%),
        radial-gradient(circle at 90% 76%, var(--bg-light-right) 0%, transparent 42%);
      background-attachment: fixed;
      color: var(--text-primary);
      overflow-x: hidden;
    }

    ::selection { background-color: var(--accent-soft); color: var(--text-primary); }
    .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
    .tabular { font-variant-numeric: tabular-nums; }

    .icon {
      width: 14px; height: 14px; flex-shrink: 0;
      stroke: currentColor; stroke-width: 1.5; fill: none;
      stroke-linecap: round; stroke-linejoin: round;
    }
    .icon-sm { width: 13px; height: 13px; }

    /* Liquid Glass Surface Primitive */
    .glass-surface {
      background: var(--glass-card-bg);
      backdrop-filter: blur(22px) saturate(165%);
      -webkit-backdrop-filter: blur(22px) saturate(165%);
      border: 1px solid var(--glass-border);
      box-shadow: var(--glass-rim), var(--glass-shadow);
      position: relative;
    }

    .glass-sheen-card::after {
      content: "";
      position: absolute;
      inset: 0;
      border-radius: inherit;
      pointer-events: none;
      opacity: 0;
      background: radial-gradient(260px circle at var(--mx, 50%) var(--my, 0%), var(--glass-sheen), transparent 70%);
      transition: opacity 220ms var(--ease-out);
    }

    .dock-edge-mask {
      position: fixed;
      top: 0; left: 0; right: 0; height: 68px;
      pointer-events: none; z-index: 35;
      background: linear-gradient(180deg, var(--bg-canvas) 0%, transparent 100%);
      opacity: 0.72;
    }

    /* Floating Liquid Glass Top Dock */
    .topbar-wrap {
      position: sticky; top: 10px; z-index: 40;
      padding: 0 20px; max-width: 1440px; margin: 10px auto 0;
    }

    .topbar-dock {
      min-height: 48px;
      padding: 6px 10px 6px 14px;
      border-radius: var(--radius-dock);
      background: var(--glass-dock-bg);
      backdrop-filter: blur(28px) saturate(180%);
      -webkit-backdrop-filter: blur(28px) saturate(180%);
      border: 1px solid var(--glass-border);
      box-shadow: var(--glass-rim), var(--glass-dock-shadow);
      display: flex; align-items: center; justify-content: space-between;
      gap: 12px; flex-wrap: wrap;
    }

    .topbar-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
    .topbar-right { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }

    .brand {
      display: inline-flex; align-items: center; gap: 8px;
      text-decoration: none; color: var(--text-primary); white-space: nowrap;
    }
    .brand-mark {
      width: 24px; height: 24px; border-radius: 7px;
      border: 1px solid var(--accent-border);
      background: var(--accent-soft);
      box-shadow: var(--glass-rim);
      display: inline-flex; align-items: center; justify-content: center;
      color: var(--accent);
    }
    .brand-name { font-family: var(--font-mono); font-size: 13px; font-weight: 700; letter-spacing: -0.02em; }
    .brand-sub { font-size: 11px; color: var(--text-muted); white-space: nowrap; }

    /* Spring Jelly Glass Segmented Sliders */
    .spring-slider {
      position: relative;
      display: inline-flex; align-items: center;
      padding: 2.5px; border-radius: var(--radius-pill);
      background: var(--glass-well-bg);
      border: 1px solid var(--glass-border-subtle);
      box-shadow: inset 0 1px 2px light-dark(rgba(9, 10, 14, 0.06), rgba(0, 0, 0, 0.35));
      user-select: none; -webkit-user-select: none;
      touch-action: none; cursor: grab;
      max-width: 100%; overflow-x: auto; scrollbar-width: none;
    }
    .spring-slider::-webkit-scrollbar { display: none; }
    .spring-slider.dragging { cursor: grabbing; }
    .spring-slider .glass-thumb {
      position: absolute; top: 2.5px; bottom: 2.5px; left: 0;
      border-radius: var(--radius-pill);
      background: var(--glass-thumb-bg);
      border: 1px solid var(--glass-thumb-border);
      box-shadow: var(--glass-thumb-shadow);
      pointer-events: none; transform-origin: center center;
      will-change: transform, width; z-index: 0;
    }
    .spring-slider .seg-opt {
      appearance: none; position: relative; z-index: 1;
      border: none; background: transparent;
      color: var(--text-secondary);
      font-family: var(--font-sans); font-size: 11px; font-weight: 500;
      padding: 3px 9px; border-radius: var(--radius-pill);
      cursor: pointer; white-space: nowrap;
      transition: color 160ms var(--ease-out); line-height: 1.3;
    }
    .spring-slider .seg-opt.active { color: var(--text-primary); font-weight: 600; }
    .spring-slider.slider-block { display: grid; width: 100%; }
    .spring-slider.slider-block .seg-opt { justify-content: center; text-align: center; padding: 5px 8px; font-size: 12px; }

    /* Live Pill */
    .live-pill {
      display: inline-flex; align-items: center; gap: 6px;
      height: 29px; padding: 0 10px; border-radius: var(--radius-pill);
      border: 1px solid var(--status-green-border);
      background: var(--status-green-bg);
      color: var(--status-green);
      font-size: 11.5px; font-weight: 500; cursor: pointer; white-space: nowrap;
      transition: transform 280ms var(--spring-jelly), border-color 160ms ease, color 160ms ease, background-color 160ms ease;
    }
    .live-pill:active { transform: scale(0.95); transition-duration: 90ms; transition-timing-function: var(--ease-out); }
    .live-dot { width: 6.5px; height: 6.5px; border-radius: 50%; background-color: var(--status-green); animation: live-breathe 2.4s ease-in-out infinite; }
    .live-pill.paused { border-color: var(--glass-border); background: var(--glass-well-bg); color: var(--text-secondary); }
    .live-pill.paused .live-dot { background-color: var(--text-muted); animation: none; }
    .live-timer { font-size: 11px; opacity: 0.85; }
    @keyframes live-breathe { 0%, 100% { opacity: 1; } 50% { opacity: 0.36; } }

    .icon-group {
      display: inline-flex; align-items: center; padding: 2px;
      border: 1px solid var(--glass-border); border-radius: var(--radius-pill);
      background: var(--glass-well-bg); gap: 1px;
    }

    .btn {
      appearance: none; display: inline-flex; align-items: center; justify-content: center;
      gap: 5px; height: 29px; padding: 0 11px; border-radius: var(--radius-pill);
      border: 1px solid var(--glass-border); background: var(--glass-well-bg);
      color: var(--text-primary); font-family: var(--font-sans); font-size: 12px; font-weight: 500;
      cursor: pointer; white-space: nowrap;
      transition: transform 320ms var(--spring-jelly), background-color 160ms ease, border-color 160ms ease, color 160ms ease;
    }
    .btn:active { transform: scale(0.94); transition-duration: 90ms; transition-timing-function: var(--ease-out); }
    .btn-icon {
      appearance: none; display: inline-flex; align-items: center; justify-content: center;
      height: 25px; min-width: 25px; padding: 0 7px; border: none; border-radius: var(--radius-pill);
      background: transparent; color: var(--text-secondary);
      font-family: var(--font-sans); font-size: 10.5px; font-weight: 600; cursor: pointer;
      transition: transform 300ms var(--spring-jelly), background-color 150ms ease, color 150ms ease;
    }
    .btn-icon:active { transform: scale(0.92); transition-duration: 85ms; transition-timing-function: var(--ease-out); }
    .btn-icon.active, .btn-icon.btn-active-mask { background: var(--accent-soft); color: var(--accent); }
    .btn-theme { height: 29px; width: 29px; padding: 0; border: 1px solid var(--glass-border); border-radius: var(--radius-pill); background: var(--glass-well-bg); color: var(--text-secondary); }
    .btn-primary {
      background: var(--btn-primary-bg); color: var(--btn-primary-fg);
      border-color: transparent; font-weight: 600;
      box-shadow: 0 2px 10px light-dark(rgba(36, 30, 24, 0.20), rgba(91, 180, 229, 0.22));
    }
    .btn-sm { height: 24px; padding: 0 9px; font-size: 11px; }
    .btn-relay-compact { height: 22px; padding: 0 8px; font-size: 10.5px; }
    .btn[disabled], .btn.disabled, .btn-relay-quick.disabled { opacity: 0.38; cursor: not-allowed; transform: none; pointer-events: none; }

    .btn-relay-quick {
      appearance: none; display: inline-flex; align-items: center; gap: 4px;
      height: 22px; padding: 0 9px; border-radius: var(--radius-pill);
      border: 1px solid var(--status-amber-border);
      background: var(--status-amber-bg); color: var(--status-amber);
      font-family: var(--font-sans); font-size: 10.5px; font-weight: 600;
      cursor: pointer; white-space: nowrap;
      transition: transform 280ms var(--spring-jelly), border-color 150ms ease, background-color 150ms ease;
    }
    .btn-relay-quick:active:not(.disabled) { transform: scale(0.94); transition-duration: 90ms; }

    .btn:focus-visible, .btn-icon:focus-visible, .seg-opt:focus-visible, .live-pill:focus-visible, .switch-btn:focus-visible, .kpi-link:focus-visible, .btn-relay-quick:focus-visible {
      outline: 2px solid var(--accent); outline-offset: 2px;
    }

    /* Main Container */
    .main-container {
      max-width: 1440px; margin: 0 auto;
      padding: 12px 20px 36px;
      display: flex; flex-direction: column; gap: 10px;
      position: relative; z-index: 1;
    }

    /* KPI Telemetry Strip */
    .telemetry-strip { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); border-radius: var(--radius-lg); overflow: hidden; }
    .kpi-cell { padding: 10px 15px; display: flex; flex-direction: column; gap: 3px; min-width: 0; }
    .kpi-cell + .kpi-cell { border-left: 1px solid var(--glass-border-subtle); }
    .kpi-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .kpi-label { font-size: 11px; font-weight: 500; color: var(--text-secondary); white-space: nowrap; }
    .kpi-value-row { display: flex; align-items: baseline; gap: 5px; }
    .kpi-value { font-size: 20px; font-weight: 700; letter-spacing: -0.025em; line-height: 1.15; color: var(--text-primary); }
    .kpi-unit { font-size: 10.5px; font-weight: 500; color: var(--text-muted); }
    .kpi-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; font-size: 11px; color: var(--text-secondary); }
    .kpi-meta-item { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
    .kpi-link {
      appearance: none; border: none; background: transparent; padding: 0;
      color: var(--accent); font: inherit; font-weight: 600;
      text-decoration: underline; text-decoration-color: var(--accent-border);
      text-underline-offset: 2px; cursor: pointer;
    }

    .dot-inline { width: 5.5px; height: 5.5px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
    .dot-green { background-color: var(--status-green); }
    .dot-amber { background-color: var(--status-amber); }
    .dot-red { background-color: var(--status-red); }
    .dot-muted { background-color: var(--text-muted); }

    /* Remote Peers Strip */
    .peers-bar {
      display: flex; align-items: center; justify-content: space-between;
      gap: 10px; padding: 6px 12px; border-radius: var(--radius-md); flex-wrap: wrap;
    }
    .peers-left { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
    .peers-label { font-size: 11px; font-weight: 600; color: var(--accent); display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }
    .peer-pill {
      display: inline-flex; align-items: center; gap: 5px;
      height: 22px; padding: 0 8px; border-radius: var(--radius-pill);
      border: 1px solid var(--glass-border-subtle); background: var(--glass-well-bg);
      font-size: 10.5px; color: var(--text-primary); white-space: nowrap;
    }
    .peer-pill.online { border-color: var(--status-green-border); }
    .peer-pill.offline { color: var(--text-muted); }
    .peer-meta { color: var(--text-muted); font-size: 10px; }

    .section-title { font-size: 13px; font-weight: 600; color: var(--text-primary); letter-spacing: -0.01em; }
    .section-sub { font-size: 11px; color: var(--text-secondary); }

    /* High-Density 4-up Concentric Dual Semi-Arc Glass Cards */
    .accounts-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 9px; }

    .account-card {
      border-radius: var(--radius-lg);
      display: flex; flex-direction: column;
      min-width: 0; overflow: hidden;
      transition: border-color 200ms var(--ease-out), background-color 200ms var(--ease-out);
    }
    .account-card.card-ultra { border-color: var(--tier-ultra-border); }
    .account-card.state-exhausted, .account-card.card-exhausted { border-color: var(--status-red-border); }
    .account-card.state-warning { border-color: var(--status-amber-border); }

    .acc-head {
      padding: 8px 11px; display: flex; align-items: center; justify-content: space-between;
      gap: 7px; border-bottom: 1px solid var(--glass-border-subtle); min-width: 0;
    }
    .acc-identity { display: flex; align-items: center; gap: 7px; min-width: 0; flex: 1; }
    .acc-index {
      width: 21px; height: 21px; border-radius: 6px;
      background: var(--accent-soft); border: 1px solid var(--accent-border);
      display: flex; align-items: center; justify-content: center;
      font-family: var(--font-mono); font-size: 10px; font-weight: 700;
      color: var(--accent); flex-shrink: 0;
    }
    .acc-name-wrap { min-width: 0; flex: 1; }
    .acc-name-line { display: flex; align-items: center; gap: 5px; min-width: 0; }
    .acc-name { font-size: 12.5px; font-weight: 600; color: var(--text-primary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .acc-email { font-family: var(--font-mono); font-size: 9.8px; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; line-height: 1.2; }

    .tier-badge, .tag, .status-tag {
      display: inline-flex; align-items: center; gap: 3px;
      height: 18px; padding: 0 6px; border-radius: var(--radius-pill);
      border: 1px solid var(--glass-border); background: var(--glass-well-bg);
      color: var(--text-secondary); font-family: var(--font-mono);
      font-size: 9.5px; font-weight: 600; letter-spacing: 0.015em;
      white-space: nowrap; flex-shrink: 0;
    }
    .tier-ultra-20x, .tier-ultra-5x, .tag-ultra { color: var(--tier-ultra-fg); background: var(--tier-ultra-bg); border-color: var(--tier-ultra-border); }
    .tier-pro, .tag-pro { color: var(--tier-pro-fg); background: var(--tier-pro-bg); border-color: var(--tier-pro-border); }
    .tier-jio, .tag-jio { color: var(--tier-jio-fg); background: var(--tier-jio-bg); border-color: var(--tier-jio-border); }
    .tier-free { color: var(--text-secondary); background: var(--glass-well-bg); border-color: var(--glass-border); }
    .tag-green, .status-ready { color: var(--status-green); background: var(--status-green-bg); border-color: var(--status-green-border); font-family: var(--font-sans); }
    .tag-amber, .status-warning { color: var(--status-amber); background: var(--status-amber-bg); border-color: var(--status-amber-border); font-family: var(--font-sans); }
    .tag-red, .status-exhausted { color: var(--status-red); background: var(--status-red-bg); border-color: var(--status-red-border); font-family: var(--font-sans); }

    .acc-head .status-tag {
      display: inline-block;
      line-height: 16px;
      max-width: 44%;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    /* Concentric Dual 210° Semi-Arcs */
    .dual-gauges {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
      padding: 7px 8px 6px; gap: 4px; flex: 1; position: relative;
    }
    .gauge-pool {
      display: flex; flex-direction: column; align-items: center;
      min-width: 0; padding: 2px 4px; border-radius: var(--radius-sm);
      position: relative; cursor: default; transition: background-color 150ms ease;
    }
    .gauge-pool + .gauge-pool::before {
      content: ""; position: absolute; left: -2.5px; top: 14%; bottom: 14%; width: 1px;
      background: linear-gradient(180deg, transparent, var(--glass-border-subtle) 22%, var(--glass-border-subtle) 78%, transparent);
    }
    .gauge-pool.is-empty { opacity: 0.48; }

    .gauge-visual { position: relative; width: 108px; height: 67px; max-width: 100%; display: flex; align-items: center; justify-content: center; }
    .gauge-svg { width: 100%; height: 100%; overflow: visible; }
    .gauge-track-outer { fill: none; stroke: var(--track-bg); stroke-width: 5.2; stroke-linecap: round; }
    .arc-outer { fill: none; stroke-width: 5.2; stroke-linecap: round; transition: stroke-dashoffset 460ms var(--spring-fluid), stroke 220ms ease, opacity 160ms ease; }
    .gauge-track-inner { fill: none; stroke: var(--track-bg); stroke-width: 3.6; stroke-linecap: round; opacity: 0.85; }
    .gauge-track-outer.is-exhausted, .gauge-track-inner.is-exhausted { stroke: var(--track-exhausted); }
    .arc-inner { fill: none; stroke-width: 3.6; stroke-linecap: round; transition: stroke-dashoffset 460ms var(--spring-fluid), stroke 220ms ease, opacity 160ms ease; }
    .arc-buffer-tick { stroke: var(--tick-color); stroke-width: 1.5; stroke-linecap: round; opacity: 0.72; }

    .gauge-center {
      position: absolute; left: 50%; top: 67%; transform: translate(-50%, -50%);
      display: flex; flex-direction: column; align-items: center;
      pointer-events: none; width: 100%; gap: 1.5px;
    }
    .gauge-val { font-family: var(--font-mono); font-size: 15.5px; font-weight: 700; line-height: 1; color: var(--text-primary); font-variant-numeric: tabular-nums; letter-spacing: -0.02em; }
    .gauge-val.val-red { color: var(--status-red); }
    .gauge-val.val-amber { color: var(--status-amber); }
    .gauge-val.val-muted { color: var(--text-muted); font-weight: 500; }
    .gauge-unit { font-size: 9px; font-weight: 500; opacity: 0.7; margin-left: 0.5px; }
    .gauge-sub { font-family: var(--font-mono); font-size: 9.5px; font-weight: 500; color: var(--text-muted); line-height: 1.05; white-space: nowrap; font-variant-numeric: tabular-nums; }
    .gauge-sub.text-red { color: var(--status-red); }
    .gauge-sub.text-amber { color: var(--status-amber); }

    .pool-meta-line { margin-top: 2px; display: inline-flex; align-items: center; justify-content: center; gap: 4px; max-width: 100%; line-height: 1.15; white-space: nowrap; overflow: hidden; }
    .pool-dot { width: 5.5px; height: 5.5px; border-radius: 50%; flex-shrink: 0; }
    .pool-name { font-size: 10.5px; font-weight: 600; color: var(--text-primary); }
    .pool-sep { color: var(--text-muted); opacity: 0.5; font-size: 9.5px; }
    .pool-cd { font-family: var(--font-mono); font-size: 9.8px; color: var(--text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-variant-numeric: tabular-nums; }
    .pool-cd.text-red { color: var(--status-red); }
    .pool-cd.text-amber { color: var(--status-amber); }

    /* Compact Local Telemetry Row */
    .acc-stats-strip {
      padding: 5px 11px;
      border-top: 1px solid var(--glass-border-subtle);
      display: flex; align-items: center; justify-content: space-between;
      gap: 6px; font-size: 10px; color: var(--text-muted);
      font-family: var(--font-mono); font-variant-numeric: tabular-nums;
      white-space: nowrap; overflow: hidden;
    }
    .acc-stats-strip strong { color: var(--text-primary); font-weight: 600; }
    .argon-chip {
      font-size: 9.5px; font-weight: 600; padding: 0.5px 5px;
      border-radius: 4px;
      color: var(--tier-pro-fg); background: var(--tier-pro-bg); border: 1px solid var(--tier-pro-border);
    }

    .cooldown-strip {
      padding: 5px 11px;
      border-top: 1px dashed var(--status-amber-border);
      background: var(--status-amber-bg);
      display: flex; align-items: center; justify-content: space-between;
      gap: 6px; flex-wrap: wrap;
      font-size: 10.5px; color: var(--status-amber);
    }

    /* Compact Card Footer */
    .acc-foot {
      padding: 6px 11px;
      border-top: 1px solid var(--glass-border-subtle);
      background: var(--bg-elevated);
      display: flex; align-items: center; justify-content: space-between;
      gap: 7px; min-width: 0;
    }
    .acc-runtime { display: inline-flex; align-items: center; gap: 5px; min-width: 0; font-family: var(--font-mono); font-size: 10px; color: var(--text-secondary); white-space: nowrap; }
    .alias-code { font-family: var(--font-mono); font-size: 9.8px; color: var(--accent); padding: 1px 5px; border-radius: 5px; border: 1px solid var(--accent-border); background: var(--accent-soft); white-space: nowrap; }
    .inline-spark { display: inline-flex; align-items: center; gap: 5px; margin-left: auto; margin-right: 2px; min-width: 0; }
    .spark-bars-mini { display: flex; align-items: flex-end; gap: 2px; height: 14px; width: 38px; flex-shrink: 0; }
    .spark-mini-col { flex: 1; height: 100%; display: flex; align-items: flex-end; cursor: default; }
    .spark-mini-bar { width: 100%; min-height: 2px; border-radius: 1.5px 1.5px 0 0; background-color: light-dark(rgba(184, 106, 31, 0.28), rgba(91, 180, 229, 0.30)); transition: background-color 140ms ease; }
    .spark-mini-col.today .spark-mini-bar { background-color: var(--accent); }
    .spark-total { font-family: var(--font-mono); font-size: 10px; color: var(--text-secondary); white-space: nowrap; }

    /* Glass Panels (Analytics & Table) */
    .panel { border-radius: var(--radius-lg); overflow: hidden; }
    .panel-topbar {
      padding: 9px 14px; border-bottom: 1px solid var(--glass-border-subtle);
      display: flex; align-items: center; justify-content: space-between;
      gap: 10px; flex-wrap: wrap;
    }
    .analytics-split { display: grid; grid-template-columns: minmax(0, 0.90fr) minmax(0, 1.10fr); }
    .analytics-pane { padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; min-width: 0; }
    .analytics-pane + .analytics-pane { border-left: 1px solid var(--glass-border-subtle); }
    .pane-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .pane-title { font-size: 12.5px; font-weight: 600; color: var(--text-primary); }
    .controls-cluster { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }

    /* Heatmap */
    .heatmap-scroll { overflow-x: auto; min-height: 146px; display: flex; align-items: center; padding: 2px; }
    .heatmap-grid { display: inline-flex; gap: 7px; align-items: flex-start; }
    .heatmap-day-labels { display: grid; grid-template-rows: repeat(7, 13.5px); gap: 3.5px; font-size: 9.5px; color: var(--text-muted); line-height: 13.5px; text-align: right; padding-top: 1px; }
    .heatmap-weeks { display: flex; gap: 3.5px; }
    .heatmap-col { display: grid; grid-template-rows: repeat(7, 13.5px); gap: 3.5px; }
    .hm-cell {
      width: 13.5px; height: 13.5px; border-radius: 3.5px;
      background-color: var(--hm-0);
      border: 1px solid light-dark(rgba(10, 12, 18, 0.03), rgba(255, 255, 255, 0.025));
      cursor: pointer; transition: transform 220ms var(--spring-jelly);
    }
    .hm-cell.lvl-1 { background-color: var(--hm-1); }
    .hm-cell.lvl-2 { background-color: var(--hm-2); }
    .hm-cell.lvl-3 { background-color: var(--hm-3); }
    .hm-cell.lvl-4 { background-color: var(--hm-4); }
    .hm-cell.is-today { outline: 1.5px solid var(--text-primary); outline-offset: 1px; }

    /* Persistent Morphing Spline Chart */
    .chart-box { min-height: 146px; width: 100%; position: relative; display: flex; align-items: center; }
    .trend-svg { width: 100%; height: 146px; display: block; overflow: visible; }
    .trend-series-path { fill: none; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; transition: opacity 240ms var(--ease-out); }
    .trend-area-path { transition: opacity 240ms var(--ease-out); }
    .trend-hover-dot { transition: opacity 150ms var(--ease-out); }

    .pane-footer {
      margin-top: auto; padding-top: 9px;
      border-top: 1px solid var(--glass-border-subtle);
      display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px;
      font-size: 11px; color: var(--text-secondary);
    }
    .metric-inline { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
    .metric-inline strong { color: var(--text-primary); font-family: var(--font-mono); font-weight: 600; }
    .metric-highlight strong { color: var(--accent); }
    .legend-dot { width: 6.5px; height: 6.5px; border-radius: 50%; flex-shrink: 0; }

    /* Tooltip */
    #floating-tooltip {
      position: fixed; z-index: 900; display: none; pointer-events: none;
      background: var(--tooltip-bg);
      backdrop-filter: blur(22px) saturate(175%); -webkit-backdrop-filter: blur(22px) saturate(175%);
      border: 1px solid var(--glass-border-strong); border-radius: var(--radius-md);
      padding: 8px 11px; box-shadow: var(--glass-rim), var(--tooltip-shadow);
      font-size: 11px; color: var(--text-primary); min-width: 170px; line-height: 1.45;
      max-width: 300px;
    }
    .tt-title { font-family: var(--font-mono); font-weight: 600; color: var(--text-primary); margin-bottom: 3px; border-bottom: 1px solid var(--glass-border-subtle); padding-bottom: 2px; }
    .tt-section { margin-top: 4px; padding-top: 4px; border-top: 1px solid var(--glass-border-subtle); }
    .tt-section-label { font-size: 10px; color: var(--text-muted); margin-bottom: 2px; }
    .tt-row { display: flex; justify-content: space-between; gap: 12px; color: var(--text-secondary); }
    .tt-row strong { color: var(--text-primary); font-family: var(--font-mono); font-weight: 600; }

    /* Responsive Data Table */
    .table-wrapper { overflow: auto; max-inline-size: 100%; max-block-size: min(520px, 76vh); container-type: inline-size; }
    .data-table { width: 100%; border-collapse: separate; border-spacing: 0; text-align: left; font-size: 12px; }
    .data-table thead { position: sticky; inset-block-start: 0; z-index: 2; }
    .data-table th {
      background: var(--bg-solid-fallback); color: var(--text-secondary);
      font-size: 10.8px; font-weight: 600; padding: 8px 12px;
      border-bottom: 1px solid var(--glass-border-subtle); white-space: nowrap;
    }
    .data-table td, .data-table tbody th { padding: 8.5px 12px; border-bottom: 1px solid var(--glass-border-subtle); color: var(--text-secondary); vertical-align: middle; background: transparent; }
    .data-table tbody th { position: sticky; inset-inline-start: 0; z-index: 1; font-weight: 500; color: var(--text-primary); white-space: nowrap; background: var(--bg-solid-fallback); }
    .data-table tbody tr:last-child td, .data-table tbody tr:last-child th { border-bottom: none; }
    .data-table .num { text-align: right; font-family: var(--font-mono); font-variant-numeric: tabular-nums; white-space: nowrap; }
    .data-table .num-total { color: var(--text-primary); font-weight: 600; }
    .data-table .num-cached { color: var(--pool-other); }
    .data-table .num-think { color: var(--status-amber); }
    .data-table .num-out { color: var(--status-green); }
    .session-title { color: var(--text-primary); font-weight: 500; max-width: 380px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .session-id { font-family: var(--font-mono); font-size: 10px; color: var(--text-muted); white-space: nowrap; }
    .table-expand-row { padding: 8px 14px; border-top: 1px solid var(--glass-border-subtle); background: var(--bg-elevated); display: flex; align-items: center; justify-content: center; }

    @container (width < 680px) {
      .data-table.convos-table, .data-table.convos-table thead, .data-table.convos-table tbody,
      .data-table.convos-table tr, .data-table.convos-table th, .data-table.convos-table td { display: block; }
      .data-table.convos-table thead { display: none; }
      .data-table.convos-table tr { margin: 8px 10px; border: 1px solid var(--glass-border); border-radius: var(--radius-md); overflow: hidden; background: var(--bg-elevated); }
      .data-table.convos-table tbody th { position: sticky; inset-block-start: 0; z-index: 2; background: var(--bg-solid-fallback); border-bottom: 1px solid var(--glass-border-subtle); padding: 7px 12px; }
      .data-table.convos-table td { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 6px 12px; text-align: right; }
      .data-table.convos-table td::before { color: var(--text-muted); font-family: var(--font-sans); font-size: 11px; font-weight: 500; flex-shrink: 0; }
      .data-table.convos-table td:nth-child(2) { flex-direction: column; align-items: flex-start; gap: 2px; text-align: left; }
      .data-table.convos-table td:nth-child(2) > div { width: 100%; min-width: 0; }
      .data-table.convos-table td:nth-child(2)::before { content: var(--label-2); }
      .data-table.convos-table td:nth-child(3)::before { content: var(--label-3); }
      .data-table.convos-table td:nth-child(4)::before { content: var(--label-4); }
      .data-table.convos-table td:nth-child(5)::before { content: var(--label-5); }
      .data-table.convos-table td:nth-child(6)::before { content: var(--label-6); }
      .data-table.convos-table td:nth-child(7)::before { content: var(--label-7); }
      .data-table.convos-table td:nth-child(8)::before { content: var(--label-8); }
      .data-table.convos-table td:nth-child(9)::before { content: var(--label-9); }
      .session-title { max-width: 100%; white-space: normal; line-height: 1.35; }
      .session-id { max-width: 100%; overflow: hidden; text-overflow: ellipsis; }
    }

    /* Jelly Glass Switch */
    .switch-btn {
      position: relative; display: inline-flex; align-items: center;
      width: 38px; height: 21px; border-radius: var(--radius-pill);
      border: 1px solid var(--glass-border-strong); background: var(--glass-well-bg);
      cursor: pointer; padding: 0;
      transition: background-color 220ms var(--ease-out), border-color 220ms var(--ease-out); flex-shrink: 0;
    }
    .switch-btn[aria-checked="true"] { background-color: var(--status-green); border-color: var(--status-green); }
    .switch-thumb { width: 15px; height: 15px; border-radius: var(--radius-pill); background-color: #FFFFFF; transform: translateX(2px); transition: transform 360ms var(--spring-jelly); box-shadow: 0 1px 3px rgba(0, 0, 0, 0.28); }
    .switch-btn[aria-checked="true"] .switch-thumb { transform: translateX(19px); }
    .switch-btn:active .switch-thumb { transform: translateX(2px) scaleX(1.22) scaleY(0.88); transition-duration: 90ms; }
    .switch-btn[aria-checked="true"]:active .switch-thumb { transform: translateX(16px) scaleX(1.22) scaleY(0.88); transition-duration: 90ms; }

    /* Native <dialog> Liquid Glass Overlays */
    dialog.overlay-dialog {
      border: none; padding: 0; background: var(--overlay-bg);
      backdrop-filter: blur(32px) saturate(180%); -webkit-backdrop-filter: blur(32px) saturate(180%);
      color: var(--text-primary); box-shadow: var(--glass-rim), var(--overlay-shadow);
      max-width: none; max-height: none; opacity: 0;
      transition-property: opacity, transform, filter, display, overlay;
      transition-duration: 300ms; transition-timing-function: var(--spring-fluid);
      transition-behavior: allow-discrete;
    }
    dialog.overlay-dialog::backdrop {
      background-color: transparent; backdrop-filter: blur(0px); -webkit-backdrop-filter: blur(0px);
      transition-property: background-color, backdrop-filter, display, overlay;
      transition-duration: 280ms; transition-timing-function: var(--ease-out);
      transition-behavior: allow-discrete;
    }
    dialog.drawer { inset: 10px 10px 10px auto; margin: 0 0 0 auto; width: min(420px, calc(100vw - 20px)); height: calc(100dvh - 20px); border: 1px solid var(--glass-border-strong); border-radius: 20px; display: none; flex-direction: column; overflow: hidden; }
    dialog.drawer.drawer-wide { width: min(680px, calc(100vw - 20px)); }
    dialog.drawer[open] { display: flex; }
    dialog.modal-centered { margin: auto; width: min(540px, calc(100vw - 24px)); max-height: calc(100dvh - 32px); border: 1px solid var(--glass-border-strong); border-radius: 20px; display: none; flex-direction: column; overflow: hidden; }
    dialog.modal-centered[open] { display: flex; }

    @media (prefers-reduced-motion: no-preference) {
      dialog.drawer { transform: translateX(calc(100% + 24px)); filter: blur(4px); }
      dialog.modal-centered { transform: scale(0.95) translateY(10px); filter: blur(4px); }
    }
    :is(dialog.overlay-dialog[open]):where(:not([data-closing])) {
      opacity: 1;
      @starting-style { opacity: 0; }
      @media (prefers-reduced-motion: no-preference) { transform: none; filter: blur(0px); }
      &::backdrop {
        background-color: var(--backdrop-bg); backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px);
        @starting-style { background-color: transparent; backdrop-filter: blur(0px); -webkit-backdrop-filter: blur(0px); }
      }
    }
    @media (prefers-reduced-motion: no-preference) {
      dialog.drawer[open]:where(:not([data-closing])) { @starting-style { transform: translateX(calc(100% + 24px)); filter: blur(4px); } }
      dialog.modal-centered[open]:where(:not([data-closing])) { @starting-style { transform: scale(0.95) translateY(10px); filter: blur(4px); } }
    }

    .dialog-head { padding: 14px 18px; border-bottom: 1px solid var(--glass-border-subtle); display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-shrink: 0; }
    .dialog-title { font-size: 14px; font-weight: 600; color: var(--text-primary); display: inline-flex; align-items: center; gap: 8px; }
    .dialog-body { padding: 16px 18px; overflow-y: auto; flex: 1; display: flex; flex-direction: column; gap: 14px; }
    .dialog-foot { padding: 12px 18px; border-top: 1px solid var(--glass-border-subtle); background: var(--bg-elevated); display: flex; align-items: center; justify-content: flex-end; gap: 8px; flex-shrink: 0; }

    .field-block { display: flex; flex-direction: column; gap: 7px; }
    .field-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
    .field-label { font-size: 12.5px; font-weight: 600; color: var(--text-primary); }
    .field-desc { font-size: 11.5px; color: var(--text-secondary); line-height: 1.48; }
    .range-input { width: 100%; accent-color: var(--accent); cursor: pointer; }
    .select-input { width: 100%; height: 34px; padding: 0 10px; border-radius: var(--radius-md); border: 1px solid var(--glass-border-strong); background: var(--glass-well-bg); color: var(--text-primary); font-family: var(--font-sans); font-size: 12px; }
    .divider-line { height: 1px; background: var(--glass-border-subtle); }
    .save-toast { padding: 8px 12px; border-radius: var(--radius-md); border: 1px solid var(--status-green-border); background: var(--status-green-bg); color: var(--status-green); font-size: 11.5px; font-weight: 500; display: none; align-items: center; gap: 6px; }
    .save-toast.show { display: flex; }

    .timeline { display: flex; flex-direction: column; position: relative; padding-left: 22px; }
    .timeline::before { content: ""; position: absolute; left: 7px; top: 8px; bottom: 8px; width: 1px; background: var(--glass-border-strong); }
    .tl-item { position: relative; padding-bottom: 16px; }
    .tl-item:last-child { padding-bottom: 0; }
    .tl-dot { position: absolute; left: -19px; top: 4px; width: 9px; height: 9px; border-radius: 50%; background: var(--bg-solid-fallback); border: 2px solid var(--accent); }
    .tl-title { font-size: 12.5px; font-weight: 600; color: var(--text-primary); margin-bottom: 3px; }
    .tl-phase { font-family: var(--font-mono); font-size: 10px; color: var(--accent); margin-right: 6px; }
    .tl-desc { font-size: 11.5px; color: var(--text-secondary); line-height: 1.5; }
    .tl-desc code { font-family: var(--font-mono); font-size: 11px; padding: 1px 4px; border-radius: 4px; background: var(--glass-well-bg); color: var(--text-primary); }

    .candidate-list { display: flex; flex-direction: column; gap: 6px; max-height: 220px; overflow-y: auto; }
    .relay-item {
      padding: 9px 12px; border-radius: var(--radius-md); border: 1px solid var(--glass-border);
      background: var(--glass-well-bg); display: flex; align-items: center; justify-content: space-between;
      gap: 10px; cursor: pointer; transition: transform 280ms var(--spring-jelly), border-color 150ms ease, background-color 150ms ease;
    }
    .relay-item:active:not(.disabled) { transform: scale(0.985); transition-duration: 90ms; }
    .relay-item.selected { border-color: var(--accent); background: var(--accent-soft); }
    .relay-item.disabled { opacity: 0.46; cursor: not-allowed; }
    .relay-warning-banner {
      padding: 9px 12px; border-radius: var(--radius-md);
      background: var(--status-red-bg); border: 1px solid var(--status-red-border);
      font-size: 11.5px; color: var(--status-red); line-height: 1.45;
    }

    /* Relay Handover Beam Progress (Glass-calibrated) */
    .relay-anim-container {
      border: 1px solid var(--glass-border); border-radius: var(--radius-md);
      background: var(--glass-well-bg); padding: 12px; display: none;
      flex-direction: column; gap: 10px;
    }
    .relay-beam-row {
      display: flex; align-items: center; gap: 10px;
    }
    .relay-node {
      min-width: 82px; text-align: center; padding: 6px 8px;
      border-radius: var(--radius-sm); border: 1px solid var(--glass-border);
      background: var(--bg-elevated); font-size: 11px;
    }
    .relay-node.active { border-color: var(--status-green-border); background: var(--status-green-bg); color: var(--status-green); }
    .relay-node-name { font-family: var(--font-mono); font-weight: 600; color: var(--text-primary); }
    .relay-node-sub { font-size: 9.5px; color: var(--text-muted); }
    .relay-beam-track {
      flex: 1; height: 6px; border-radius: var(--radius-pill);
      background: var(--track-bg); position: relative; overflow: visible;
    }
    .relay-beam-progress {
      height: 100%; width: 0%; border-radius: var(--radius-pill);
      background: var(--accent);
      transition: width 420ms var(--spring-fluid), background-color 200ms ease;
    }
    .relay-beam-spark {
      position: absolute; top: 50%; left: 0%;
      width: 10px; height: 10px; border-radius: 50%;
      background: var(--accent);
      transform: translate(-50%, -50%);
      box-shadow: 0 0 10px var(--accent);
      transition: left 420ms var(--spring-fluid), background-color 200ms ease;
    }
    .relay-beam-msg { font-size: 11px; color: var(--text-secondary); }

    .relay-result-box {
      display: none; flex-direction: column; gap: 8px;
      padding: 10px 12px; border-radius: var(--radius-md);
      border: 1px solid var(--status-green-border); background: var(--status-green-bg);
      font-size: 11.5px; color: var(--text-primary);
    }
    .cmd-box {
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      padding: 7px 10px; border-radius: var(--radius-sm);
      border: 1px solid var(--glass-border); background: var(--bg-solid-fallback);
      font-family: var(--font-mono); font-size: 11px; color: var(--text-primary);
    }

    @media (hover: hover) and (pointer: fine) {
      .glass-sheen-card:hover::after { opacity: 1; }
      .btn:hover:not([disabled]):not(.disabled) { background: var(--bg-hover); border-color: var(--glass-border-strong); }
      .btn-primary:hover:not([disabled]) { background: var(--btn-primary-hover); }
      .btn-icon:hover:not(.active):not(.btn-active-mask) { background: var(--bg-hover); color: var(--text-primary); }
      .btn-theme:hover { background: var(--bg-hover); border-color: var(--glass-border-strong); color: var(--text-primary); }
      .live-pill:hover { border-color: var(--status-green); }
      .live-pill.paused:hover { border-color: var(--glass-border-strong); color: var(--text-primary); }
      .account-card:hover { background: var(--glass-card-bg-hover); border-color: var(--glass-border-strong); }
      .account-card.state-exhausted:hover, .account-card.card-exhausted:hover { border-color: var(--status-red); }
      .account-card.state-warning:hover { border-color: var(--status-amber); }
      .gauge-pool:hover:not(.is-empty) { background: var(--bg-elevated); }
      .spark-mini-col:hover .spark-mini-bar { background-color: var(--accent); }
      .hm-cell:hover { transform: scale(1.25); }
      .spring-slider .seg-opt:hover:not(.active) { color: var(--text-primary); }
      .relay-item:hover:not(.disabled):not(.selected) { border-color: var(--glass-border-strong); }
      .data-table tbody tr:hover td, .data-table tbody tr:hover th { background: var(--bg-hover); }
    }

    @media (prefers-reduced-motion: reduce) {
      dialog.overlay-dialog, dialog.overlay-dialog::backdrop { transition-duration: 100ms; }
      .live-dot { animation: none; }
      .arc-outer, .arc-inner, .relay-beam-progress, .relay-beam-spark, .switch-thumb, .btn, .btn-icon, .live-pill, .hm-cell { transition-duration: 0ms; }
    }

    @media (prefers-reduced-transparency: reduce), (prefers-contrast: more) {
      .glass-surface, .topbar-dock, #floating-tooltip, dialog.overlay-dialog {
        background: var(--bg-solid-fallback); backdrop-filter: none; -webkit-backdrop-filter: none; border-color: var(--glass-border-strong);
      }
      .dock-edge-mask { display: none; }
    }

    @media (max-width: 1120px) { .accounts-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 1024px) {
      .telemetry-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .kpi-cell:nth-child(3) { border-left: none; }
      .kpi-cell:nth-child(3), .kpi-cell:nth-child(4) { border-top: 1px solid var(--glass-border-subtle); }
      .analytics-split { grid-template-columns: 1fr; }
      .analytics-pane + .analytics-pane { border-left: none; border-top: 1px solid var(--glass-border-subtle); }
    }
    @media (max-width: 600px) {
      .topbar-wrap { padding: 0 10px; top: 6px; margin-top: 6px; }
      .topbar-dock { padding: 7px 10px; border-radius: 15px; gap: 8px; }
      .brand-sub { display: none; }
      .main-container { padding: 10px 10px 28px; }
      .telemetry-strip { grid-template-columns: 1fr; }
      .kpi-cell + .kpi-cell { border-left: none; border-top: 1px solid var(--glass-border-subtle); }
      .accounts-grid { grid-template-columns: 1fr; }
      .relay-beam-row { flex-direction: column; align-items: stretch; }
      .relay-beam-track { width: 100%; }
    }
  </style>
</head>
<body>
  <div class="dock-edge-mask" aria-hidden="true"></div>
  <div id="floating-tooltip" role="tooltip"></div>

  <!-- Floating Liquid Glass Top Dock -->
  <div class="topbar-wrap">
    <header class="topbar-dock">
      <div class="topbar-left">
        <a href="#top" class="brand" aria-label="agy-multi">
          <span class="brand-mark" aria-hidden="true">
            <svg class="icon icon-sm" viewBox="0 0 24 24">
              <path d="M12 3L3 8l9 5 9-5-9-5z"/>
              <path d="M3 13l9 5 9-5"/>
              <path d="M3 17.5l9 5 9-5"/>
            </svg>
          </span>
          <span class="brand-name">agy-multi</span>
          <span class="brand-sub" id="dash-title">多账号监控看板</span>
        </a>
      </div>

      <div class="topbar-right">
        <button class="live-pill" id="live-pill" type="button" onclick="toggleAutoRefresh()">
          <span class="live-dot" aria-hidden="true"></span>
          <span id="txt-live"></span>
          <span class="live-timer mono" id="txt-refresh-timer">(60s)</span>
        </button>

        <button class="btn btn-theme" id="theme-toggle-btn" type="button" onclick="toggleTheme()">
          <svg class="icon theme-icon-light" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>
          </svg>
          <svg class="icon theme-icon-dark" viewBox="0 0 24 24" aria-hidden="true">
            <circle cx="12" cy="12" r="4"/>
            <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>
          </svg>
        </button>

        <div class="icon-group" role="group" aria-label="Utilities">
          <button class="btn-icon" id="accounts-btn" type="button" onclick="openAccountsDrawer()">
            <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/>
              <circle cx="9" cy="7" r="4"/>
              <path d="M22 21v-2a4 4 0 0 0-3-3.87"/>
              <path d="M16 3.13a4 4 0 0 1 0 7.75"/>
            </svg>
          </button>
          <button class="btn-icon" id="mask-email-btn" type="button" onclick="toggleEmailMask()">
            <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z"/>
              <circle cx="12" cy="12" r="3"/>
            </svg>
          </button>
          <button class="btn-icon" id="lang-btn" type="button" onclick="toggleLang()">
            <span id="lang-btn-text" class="mono">EN</span>
          </button>
          <button class="btn-icon" id="policy-btn" type="button" onclick="openPolicyModal()">
            <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>
              <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>
            </svg>
          </button>
          <button class="btn-icon" id="export-btn" type="button" onclick="exportData()">
            <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
              <polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>
            </svg>
          </button>
          <button class="btn-icon" id="refresh-btn" type="button" onclick="manualRefresh()">
            <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/>
            </svg>
          </button>
        </div>

        <button class="btn btn-primary" id="config-btn" type="button" onclick="openConfigModal()">
          <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true">
            <line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/>
            <line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/>
            <line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/>
            <line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>
          </svg>
          <span id="txt-config-btn"></span>
        </button>
      </div>
    </header>
  </div>

  <main class="main-container" id="top">
    <!-- KPI Telemetry Strip -->
    <section class="telemetry-strip glass-surface" aria-label="KPI">
      <div class="kpi-cell">
        <div class="kpi-top">
          <span class="kpi-label" id="lbl-stat-accounts"></span>
          <span class="kpi-meta-item" style="font-size:10.5px;color:var(--text-secondary)">
            <span id="lbl-buffer"></span> <button type="button" class="kpi-link mono" id="buffer-pct" onclick="openConfigModal()">5%</button>
            <span style="opacity:0.4">·</span>
            <span id="lbl-auto-relay-stat"></span> <button type="button" class="kpi-link" id="auto-relay-stat" onclick="openConfigModal()"></button>
          </span>
        </div>
        <div class="kpi-value-row">
          <span class="kpi-value tabular" id="total-accounts">0</span>
          <span class="kpi-unit" id="unit-profiles"></span>
        </div>
        <div class="kpi-meta">
          <span class="kpi-meta-item"><span class="dot-inline dot-green"></span><span id="lbl-ready"></span> <strong class="mono" id="usable-count">0</strong></span>
          <span class="kpi-meta-item"><span class="dot-inline dot-red"></span><span id="lbl-exhausted"></span> <strong class="mono" id="exhausted-count">0</strong></span>
          <span class="kpi-meta-item"><span class="dot-inline dot-muted"></span><span id="lbl-active-pids"></span> <strong class="mono" id="active-pids-count">0</strong></span>
        </div>
      </div>

      <div class="kpi-cell">
        <span class="kpi-label" id="lbl-stat-5h"></span>
        <div class="kpi-value-row">
          <span class="kpi-value mono" id="total-5h-tokens">0</span>
          <span class="kpi-unit">Tokens</span>
        </div>
        <div class="kpi-meta">
          <span class="kpi-meta-item"><span id="lbl-5h-reqs"></span> <strong class="mono" id="total-5h-reqs">0</strong></span>
          <span class="kpi-meta-item"><span id="lbl-5h-thinking"></span> <strong class="mono" id="total-5h-thinking">0</strong></span>
        </div>
      </div>

      <div class="kpi-cell">
        <span class="kpi-label" id="lbl-stat-7d"></span>
        <div class="kpi-value-row">
          <span class="kpi-value mono" id="total-7d-tokens">0</span>
          <span class="kpi-unit">Tokens</span>
        </div>
        <div class="kpi-meta">
          <span class="kpi-meta-item"><span id="lbl-7d-reqs"></span> <strong class="mono" id="total-7d-reqs">0</strong></span>
          <span class="kpi-meta-item" id="lbl-7d-window"></span>
        </div>
      </div>

      <div class="kpi-cell">
        <span class="kpi-label" id="lbl-stat-all"></span>
        <div class="kpi-value-row">
          <span class="kpi-value mono" id="total-all-tokens">0</span>
          <span class="kpi-unit">Tokens</span>
        </div>
        <div class="kpi-meta">
          <span class="kpi-meta-item"><span id="lbl-all-reqs"></span> <strong class="mono" id="total-all-reqs">0</strong></span>
          <span class="kpi-meta-item mono" id="gen-time">-</span>
        </div>
      </div>
    </section>

    <!-- Remote Peers Bar (hidden when no remote peers configured) -->
    <section class="peers-bar glass-surface" id="remote-peers-bar" style="display:none;" aria-label="Remote Peers"></section>

    <!-- Concentric Dual Semi-Arc Glass Account Cards -->
    <section aria-label="Account Quotas">
      <div class="accounts-grid" id="accounts-container"></div>
    </section>

    <!-- Activity Heatmap & Smooth Morphing Trend Curve -->
    <section class="panel glass-surface" aria-label="Activity and Trend">
      <div class="panel-topbar">
        <h2 class="section-title" id="txt-act-title"></h2>
        <div class="spring-slider" id="heatmap-tabs" role="tablist"></div>
      </div>
      <div class="analytics-split">
        <!-- Heatmap Pane -->
        <div class="analytics-pane">
          <div class="pane-head">
            <span class="pane-title" id="txt-cal-title"></span>
            <div class="spring-slider" id="heatmap-range-selector" role="radiogroup">
              <span class="glass-thumb" aria-hidden="true"></span>
              <button class="seg-opt" type="button" id="btn-range-current" data-value="current" onclick="setHeatmapRange('current', this)"></button>
              <button class="seg-opt" type="button" id="btn-range-4w" data-value="4w" onclick="setHeatmapRange('4w', this)"></button>
              <button class="seg-opt active" type="button" id="btn-range-all" data-value="all" onclick="setHeatmapRange('all', this)"></button>
            </div>
          </div>
          <div class="heatmap-scroll">
            <div class="heatmap-grid" id="heatmap-grid-container"></div>
          </div>
          <div class="pane-footer" id="heatmap-summary-chips"></div>
        </div>

        <!-- Morphing Spline Trend Chart Pane -->
        <div class="analytics-pane">
          <div class="pane-head">
            <span class="pane-title" id="txt-trend-title"></span>
            <div class="controls-cluster">
              <div class="spring-slider" id="dimension-selector" role="radiogroup">
                <span class="glass-thumb" aria-hidden="true"></span>
                <button class="seg-opt active" type="button" id="btn-dim-total" data-value="total" onclick="setTrendDimension('total', this)"></button>
                <button class="seg-opt" type="button" id="btn-dim-models" data-value="models" onclick="setTrendDimension('models', this)"></button>
                <button class="seg-opt" type="button" id="btn-dim-rw" data-value="breakdown" onclick="setTrendDimension('breakdown', this)"></button>
                <button class="seg-opt" type="button" id="btn-dim-thinking" data-value="thinking" onclick="setTrendDimension('thinking', this)"></button>
              </div>
              <div class="spring-slider" id="scale-selector" role="radiogroup">
                <span class="glass-thumb" aria-hidden="true"></span>
                <button class="seg-opt active" type="button" id="btn-scale-linear" data-value="linear" onclick="setTrendScale('linear', this)"></button>
                <button class="seg-opt" type="button" id="btn-scale-log" data-value="log" onclick="setTrendScale('log', this)"></button>
              </div>
              <div class="spring-slider" id="trend-range-selector" role="radiogroup">
                <span class="glass-thumb" aria-hidden="true"></span>
                <button class="seg-opt" type="button" id="btn-trend-today" data-value="today" onclick="setTrendRange('today', this)"></button>
                <button class="seg-opt" type="button" id="btn-trend-7d" data-value="7d" onclick="setTrendRange('7d', this)"></button>
                <button class="seg-opt" type="button" id="btn-trend-14d" data-value="14d" onclick="setTrendRange('14d', this)"></button>
                <button class="seg-opt active" type="button" id="btn-trend-sep" data-value="sep" onclick="setTrendRange('sep', this)"></button>
                <button class="seg-opt" type="button" id="btn-trend-all" data-value="all" onclick="setTrendRange('all', this)"></button>
              </div>
            </div>
          </div>
          <div class="chart-box" id="trend-chart-wrapper">
            <svg class="trend-svg" id="trend-svg" viewBox="0 0 560 146" preserveAspectRatio="none">
              <defs>
                <linearGradient id="trend-area-grad" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stop-color="var(--series-total)" stop-opacity="0.22"/>
                  <stop offset="100%" stop-color="var(--series-total)" stop-opacity="0"/>
                </linearGradient>
              </defs>
              <g id="trend-grid-layer"></g>
              <path id="trend-area-path" class="trend-area-path" fill="url(#trend-area-grad)" d="" opacity="0"/>
              <g id="trend-series-layer"></g>
              <line id="trend-crosshair" x1="0" y1="10" x2="0" y2="124" stroke="var(--glass-border-strong)" stroke-width="1" stroke-dasharray="2 2" style="opacity:0;pointer-events:none;"/>
              <g id="trend-dots-layer" style="pointer-events:none;"></g>
              <rect id="trend-hit-area" x="44" y="10" width="504" height="114" fill="transparent" style="cursor:crosshair;"/>
            </svg>
          </div>
          <div class="pane-footer" id="trend-stats-footer"></div>
        </div>
      </div>
    </section>

    <!-- Detailed Conversations Table -->
    <section class="panel glass-surface" aria-label="Recent Conversations">
      <div class="panel-topbar">
        <h2 class="section-title" id="txt-detail-title"></h2>
        <div class="spring-slider" id="account-tabs" role="tablist"></div>
      </div>
      <div class="table-wrapper" tabindex="0" role="region" aria-labelledby="txt-detail-title">
        <table class="data-table convos-table" id="convos-table">
          <thead>
            <tr>
              <th id="th-acc"></th>
              <th id="th-sess"></th>
              <th id="th-active"></th>
              <th id="th-reqs" class="num"></th>
              <th id="th-prompt" class="num"></th>
              <th id="th-cached" class="num"></th>
              <th id="th-think" class="num"></th>
              <th id="th-out" class="num"></th>
              <th id="th-tot" class="num"></th>
            </tr>
          </thead>
          <tbody id="detailed-table-body"></tbody>
        </table>
      </div>
      <div class="table-expand-row" id="table-expand-wrapper" style="display:none;">
        <button class="btn btn-sm" id="btn-table-expand-text" type="button" onclick="toggleTableExpand()"></button>
      </div>
    </section>
  </main>

  <!-- Accounts Inventory Drawer -->
  <dialog id="accounts-drawer" class="overlay-dialog drawer drawer-wide" closedby="any" aria-labelledby="accounts-dialog-title">
    <div class="dialog-head">
      <div>
        <h2 class="dialog-title" id="accounts-dialog-title">
          <svg class="icon" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/>
            <circle cx="9" cy="7" r="4"/>
            <path d="M22 21v-2a4 4 0 0 0-3-3.87"/>
            <path d="M16 3.13a4 4 0 0 1 0 7.75"/>
          </svg>
          <span id="txt-accounts-title"></span>
        </h2>
        <p class="field-desc" id="txt-accounts-hint" style="margin-top:2px;"></p>
      </div>
      <button class="btn-icon" type="button" onclick="closeTopLayer(document.getElementById('accounts-drawer'))" aria-label="Close">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>
    </div>
    <div class="dialog-body" style="padding:0;">
      <div class="table-wrapper" tabindex="0" role="region" aria-labelledby="accounts-dialog-title" style="max-block-size:none;">
        <table class="data-table">
          <thead>
            <tr>
              <th id="th-admin-acc"></th>
              <th id="th-admin-email"></th>
              <th id="th-admin-tier"></th>
              <th id="th-admin-login"></th>
              <th id="th-admin-region"></th>
              <th id="th-admin-board"></th>
            </tr>
          </thead>
          <tbody id="account-admin-body"></tbody>
        </table>
      </div>
    </div>
    <div class="dialog-foot">
      <button class="btn btn-primary" type="button" onclick="closeTopLayer(document.getElementById('accounts-drawer'))" id="btn-accounts-close"></button>
    </div>
  </dialog>

  <!-- Config Liquid Glass Drawer -->
  <dialog id="config-drawer" class="overlay-dialog drawer" closedby="any" aria-labelledby="cfg-dialog-title">
    <div class="dialog-head">
      <h2 class="dialog-title" id="cfg-dialog-title">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true">
          <line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/>
          <line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/>
          <line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/>
          <line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>
        </svg>
        <span id="txt-config-modal-title"></span>
      </h2>
      <button class="btn-icon" type="button" onclick="closeTopLayer(document.getElementById('config-drawer'))" aria-label="Close">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>
    </div>
    <div class="dialog-body">
      <div class="field-block">
        <div class="field-row">
          <label class="field-label" for="cfg-buffer-slider" id="lbl-cfg-buffer"></label>
          <span class="mono" style="font-size:14.5px;font-weight:700;color:var(--accent);" id="cfg-buffer-display">5.0%</span>
        </div>
        <input class="range-input" type="range" id="cfg-buffer-slider" min="0" max="50" step="0.5" value="5" oninput="updateBufferSlider(this.value)">
        <p class="field-desc" id="desc-cfg-buffer"></p>
      </div>
      <div class="divider-line"></div>
      <div class="field-block">
        <div class="field-row">
          <div style="flex:1;min-width:0;">
            <div class="field-label" id="lbl-cfg-auto-relay"></div>
            <p class="field-desc" id="desc-cfg-auto-relay"></p>
          </div>
          <input type="checkbox" id="cfg-auto-relay-checkbox" checked hidden aria-hidden="true">
          <button class="switch-btn" id="cfg-auto-relay-switch" type="button" role="switch" aria-checked="true" onclick="toggleConfigSwitch(this)">
            <span class="switch-thumb"></span>
          </button>
        </div>
      </div>
      <div class="divider-line"></div>
      <div class="field-block">
        <label class="field-label" for="cfg-fallback-select" id="lbl-cfg-fallback"></label>
        <select class="select-input" id="cfg-fallback-select">
          <option value="pause" id="opt-pause"></option>
          <option value="burn" id="opt-burn"></option>
        </select>
      </div>
      <div class="divider-line"></div>
      <div class="field-block">
        <div class="field-label" id="lbl-cfg-theme"></div>
        <p class="field-desc" id="desc-cfg-theme"></p>
        <div class="spring-slider slider-block" id="slider-theme-tri" role="radiogroup" style="grid-template-columns:repeat(3,1fr);">
          <span class="glass-thumb" aria-hidden="true"></span>
          <button class="seg-opt" type="button" id="opt-theme-auto" data-value="light dark"></button>
          <button class="seg-opt" type="button" id="opt-theme-light" data-value="light"></button>
          <button class="seg-opt" type="button" id="opt-theme-dark" data-value="dark"></button>
        </div>
        <div class="field-desc mono" style="font-size:10.5px;" id="theme-system-hint"></div>
      </div>
      <div class="save-toast" id="cfg-save-toast" role="status">
        <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>
        <span id="txt-cfg-saved"></span>
      </div>
    </div>
    <div class="dialog-foot">
      <button class="btn" type="button" onclick="closeTopLayer(document.getElementById('config-drawer'))" id="btn-cfg-cancel"></button>
      <button class="btn btn-primary" type="button" onclick="saveDashboardConfig()" id="btn-cfg-save"></button>
    </div>
  </dialog>

  <!-- Policy Lifecycle Liquid Glass Modal -->
  <dialog id="policy-modal" class="overlay-dialog modal-centered" closedby="any" aria-labelledby="policy-dialog-title">
    <div class="dialog-head">
      <h2 class="dialog-title" id="policy-dialog-title">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>
          <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>
        </svg>
        <span id="txt-policy-modal-title"></span>
      </h2>
      <button class="btn-icon" type="button" onclick="closePolicyModal()" aria-label="Close">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>
    </div>
    <div class="dialog-body" id="policy-body-content"></div>
    <div class="dialog-foot">
      <button class="btn btn-primary" type="button" onclick="closePolicyModal()" id="btn-policy-close"></button>
    </div>
  </dialog>

  <!-- Quota Relay Handover Modal -->
  <dialog id="relay-modal" class="overlay-dialog modal-centered" closedby="any" aria-labelledby="relay-dialog-title">
    <div class="dialog-head">
      <h2 class="dialog-title" id="relay-dialog-title">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true">
          <polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/>
          <polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/>
        </svg>
        <span id="txt-relay-modal-title"></span>
      </h2>
      <button class="btn-icon" type="button" onclick="closeRelayModal()" aria-label="Close">
        <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
      </button>
    </div>
    <div class="dialog-body">
      <div style="display:flex;flex-direction:column;gap:8px;font-size:12px;">
        <div style="display:flex;gap:8px;align-items:center;">
          <span style="color:var(--text-secondary);min-width:68px;" id="lbl-relay-from"></span>
          <strong class="mono" id="modal-relay-from-text">--</strong>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          <span style="color:var(--text-secondary);min-width:68px;" id="lbl-relay-convo"></span>
          <span class="mono" id="modal-relay-convo-text" style="font-size:11px;color:var(--text-primary);word-break:break-word;"></span>
          <select class="select-input mono" id="modal-relay-convo-select" style="display:none;height:30px;font-size:11px;" onchange="onRelayConvoSelectChange(this.value)"></select>
        </div>
      </div>

      <div class="field-block">
        <div class="field-label" style="font-size:11.5px;color:var(--text-secondary);" id="lbl-relay-target"></div>
        <div class="candidate-list" id="modal-relay-candidates-list"></div>
      </div>

      <div class="relay-anim-container" id="relay-anim-container">
        <div class="relay-beam-row">
          <div class="relay-node" id="relay-node-src">
            <div class="relay-node-name" id="relay-anim-src-name">--</div>
            <div class="relay-node-sub" id="relay-anim-src-sub"></div>
          </div>
          <div class="relay-beam-track">
            <div class="relay-beam-progress" id="relay-beam-progress"></div>
            <div class="relay-beam-spark" id="relay-beam-spark"></div>
          </div>
          <div class="relay-node" id="relay-node-dst">
            <div class="relay-node-name" id="relay-anim-dst-name">--</div>
            <div class="relay-node-sub" id="relay-anim-dst-sub"></div>
          </div>
        </div>
        <div class="relay-beam-msg" id="relay-beam-msg"></div>
      </div>

      <div class="relay-result-box" id="relay-result-box">
        <div id="relay-status-msg"></div>
        <div class="cmd-box" id="relay-cmd-container">
          <span id="relay-cmd-text" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></span>
          <button class="btn btn-sm" type="button" id="btn-copy-text" onclick="copyRelayCmd()"></button>
        </div>
      </div>
    </div>
    <div class="dialog-foot">
      <button class="btn" type="button" onclick="closeRelayModal()" id="btn-relay-cancel"></button>
      <button class="btn btn-primary" type="button" id="btn-relay-submit" onclick="executeRelay()"></button>
    </div>
  </dialog>

  <script>
    const data = __AGY_USAGE_DATA_JSON__;

    const REDUCED_MOTION_MQ = window.matchMedia('(prefers-reduced-motion: reduce)');
    const FINE_POINTER_MQ = window.matchMedia('(hover: hover) and (pointer: fine)');

    const I18N = {
      zh: {
        title: "多账号监控看板",
        live: "实时监控",
        paused: "已暂停",
        langBtn: "EN",
        refresh: "刷新数据",
        export: "导出 JSON",
        accountsBtn: "账号清单",
        accountsTitle: "账号清单",
        accountsHint: "取消勾选后，该账号不再出现在额度看板和汇总里。地区受限的账号默认不进看板。",
        colAccount: "账号",
        colEmail: "邮箱",
        colTier: "订阅档",
        colLogin: "登录与风控",
        colRegion: "地区",
        colOnBoard: "额度看板",
        loggedIn: "已登录",
        regionYes: "受限",
        regionNo: "正常",
        tierUnknown: "未知",
        close: "关闭",
        cancel: "取消",
        totalAccounts: "监控账号",
        unitProfiles: "个 Profile",
        readyCount: "就绪:",
        exhaustedCount: "耗尽:",
        lblBuffer: "保底:",
        activePids: "活跃:",
        stat5h: "近 5 小时消耗",
        stat7d: "近 7 天消耗",
        statAll: "全周期总消耗",
        requests: "请求:",
        unitTimes: "次",
        thinking: "思维:",
        rolling7d: "7天持续滑动",
        allCalls: "调用:",
        allCombined: "全部账号",
        allHostsCombined: "全部合并",
        localHostOnly: "仅本机",
        hostDist: "主机分布",
        localHostLabel: "本机",
        peerOnline: "在线",
        peerOfflineCached: "离线·缓存",
        peerOfflineNoData: "离线·无缓存",
        syncPeersBtn: "同步远端",
        syncingPeers: "同步中...",
        remoteHostsLabel: "跨机聚合",
        legendArcs: "外环 5H · 内环 7D · 标尺 保底",
        accTabPrefix: "账号",
        actTitle: "每日 Token 活跃度与用量走势",
        calTitle: "活跃日历",
        rangeCurrent: "本周",
        range4w: "近4周",
        rangeAll: "全部",
        rangeTodayHourly: "今日按时",
        range7d: "近7天",
        range14d: "近14天",
        rangeSep: "9月至今",
        scaleLinear: "线性",
        scaleLog: "对数",
        trendTitle: "Token 走势曲线",
        dimTotal: "总计",
        dimModels: "按模型",
        dimRW: "读/写/缓存",
        dimThinking: "思考/输出",
        modelDist: "模型分布",
        dayLabels: ["一", "", "三", "", "五", "", "日"],
        todayUsage: "今日:",
        activeDays: "活跃:",
        unitDays: "天",
        rangeTotal: "区间总量:",
        peakDay: "峰值:",
        dailyAvg: "日均:",
        peakHour: "峰值时段:",
        hourlyAvg: "时均:",
        readLbl: "读",
        cachedLbl: "缓存",
        writeLbl: "写",
        pureOutLbl: "纯输出",
        detailTitle: "近期会话与 Token 详细明细",
        allAccTab: "全部账号",
        thAccount: "账号",
        thSession: "会话标题 / ID",
        thLastActive: "最后活跃",
        thRequests: "请求",
        thPrompt: "输入",
        thCached: "缓存",
        thThinking: "思维",
        thOutput: "生成",
        thTotal: "总 Token",
        tblLabelSess: '"会话"',
        tblLabelActive: '"最后活跃"',
        tblLabelReqs: '"请求"',
        tblLabelPrompt: '"输入"',
        tblLabelCached: '"缓存"',
        tblLabelThink: '"思维"',
        tblLabelOut: '"生成"',
        tblLabelTot: '"总 Token"',
        btnRelay: "接力",
        btnRelayAccount: "接力",
        accountRelayTip: "将此账号当前任务无缝接续至其他账号",
        relayModalTitle: "账号算力接力",
        relayFromLabel: "源账号:",
        relayConvoLabel: "接力会话:",
        relayTargetLabel: "选择接力目标账号:",
        relayBtnSubmit: "确认接力",
        relayClose: "关闭",
        relayAnimSrcSub: "交出现场",
        relayAnimDstSub: "等待接棒",
        relayAnimMsgReady: "准备接力传输...",
        relaySuccess: "接力成功",
        relayResumePrompt: "请在终端运行以下命令继续会话:",
        relayAutoSwitchedMsg: "接力指令已直接送达终端，会话正在当前分屏自动接续。",
        relayAutoSwitchedSub: "守护进程（SessionRunner）已自动完成上下文热迁移并切换配额账号。",
        relayMultiplexerSub: "终端多路复用器已就地注入接力启动指令并刷新分屏标签。",
        relayStep1: "1/3: 正在同步会话上下文与历史脑图 (SQLite & Brain)...",
        relayStep2: "2/3: 正在向终端分屏派发温和交接信号与续跑指令...",
        relayStep3: "3/3: 接力交接已完成，目标账号已就绪接管。",
        relayOfflineMsg: "离线模式：已就地生成接力启动指令。",
        relayingText: "正在接力...",
        copyText: "复制",
        copiedText: "已复制",
        showMoreConvos: "展开更多会话 (已展示 10 / 共 {{total}} 条)",
        showLessConvos: "收起会话 (仅保留最近 10 条)",
        relayAutoPick: "智能推荐",
        relayCooldownHint: "5H配额告急，建议接力到空闲账号",
        relayIneligiblePrefix: "不可用: ",
        relayAutoRefreshPaused: "已暂停",
        label5h: "5H",
        labelWeekly: "7D",
        rem5h: "5H 余量",
        reset5h: "5H 重置",
        rem7d: "7D 余量",
        reset7d: "7D 重置",
        ready100Short: "满额",
        pendingAuth: "待认证",
        disabledStatus: "已停用",
        notIncluded: "未包含",
        only7d: "仅7D",
        needLogin: "需登录",
        verifyShort: "待验证",
        pausedShort: "熔断",
        statAllShort: "总",
        statusReady: "可用",
        statusReady100: "满额可用",
        statusLowQuota: "低额度",
        statusExhausted: "周额耗尽",
        statusExhaustedGemini: "Gemini已耗尽",
        statusExhaustedBoth: "额度已耗尽",
        statusCooldown: "5H冷却中",
        statusNotAuth: "未登录",
        statusRegion: "地区受限",
        statusVerification: "需账号验证",
        statusClaudeEx: "Claude已耗尽",
        statusExpired: "凭证已过期",
        statusExpiringSoon: "Token 临期",
        statusAutoRefresh: "自动刷新就绪",
        statusQuotaUnavail: "配额不可用",
        statusLbl: "状态",
        pidRunning: "运行中",
        pidSingle: "PID",
        pidIdle: "空闲",
        aliasTitle: "终端别名: ",
        noRecords: "暂无会话或尚未产生 Token 消耗记录",
        released: "已释放",
        releasedExact: "已释放",
        noPending: "无待释放请求",
        exactReleaseTime: "预计精确释放时间: ",
        localTimeSuffix: " (本地时间)",
        todaySubLabel: "今日",
        nowSubLabel: "当前",
        dayUnit: "天 ",
        policyBtn: "接管策略",
        configBtn: "接管设置",
        policyModalTitle: "多账号接管策略与生命周期",
        policyIntro: "保底余量守护、事务级 WAL 热备份、智能挂起唤醒与防并发主动退场，确保多终端会话连续不断点。",
        policyPhases: [
          ["Phase 1", "启动前就绪选优 (Launch Readiness Selection)", "启动会话时校验周配额与 5H 余量。若低于保底阈值且开启自动接管，自动推荐空闲且余量最高的账号。"],
          ["Phase 2", "运行期静默守护 (Quiet Runtime Watchdog)", "开启 <code>auto_relay=true</code> 时后台按 180s 周期结合跨进程缓存检查配额；关闭时停止后台配额轮询，零风控开销。"],
          ["Phase 3", "SQLite WAL 热备份与原地接力 (Online Backup)", "通过 SQLite Online Backup API 热备 <code>conversations/&lt;cid&gt;.db</code> 与脑图元数据，随后拉起目标账号续跑。"],
          ["Phase 4", "保护性挂起与动态唤醒 (Protective Suspend)", "无可用空闲账号时进入倒计时挂起；一旦其他账号释放或最早窗口解冻，立即自动唤醒并重新拉起任务。"],
          ["Phase 5", "防脑裂双跑与主动退场 (Anti-Conflict Auto-Exit)", "挂起期间实时扫描 <code>presence/*.lock</code> 与进程文件描述符，发现已在他处运行时立即安全退出（退出码 0）。"],
        ],
        configModalTitle: "策略与接管设置",
        lblCfgBuffer: "5H 配额保底余量比例",
        descCfgBuffer: "拖动时所有 5H 半弧上的径向保底标尺会实时旋转。低于阈值时触发接力迁移或保护性挂起。",
        lblCfgAutoRelay: "自动接管 (Auto Takeover)",
        descCfgAutoRelay: "开启时：每 3 分钟检查配额并自动迁移至空闲就绪账号。关闭时：停止后台配额轮询（防风控），仅保留本地会话追踪与看板手动接力。",
        lblCfgFallback: "无替代账号可用时策略",
        optPause: "挂起倒计时等待（推荐，配额刷新自动唤醒）",
        optBurn: "继续消耗保底余量（直至 0% 彻底耗尽）",
        lblCfgTheme: "外观主题",
        descCfgTheme: "默认跟随系统；可点击或左右拖动切换。",
        themeAuto: "跟随系统",
        themeLight: "浅色",
        themeDark: "深色",
        themeHint: os => `当前系统偏好：${os}`,
        btnSaveConfig: "保存设置",
        saving: "保存中...",
        configSavedToast: "设置已保存并在所有终端实时生效",
        statusOn: "开启",
        statusOff: "关闭",
        lblAutoRelayStat: "接管:",
        relayDisabledNotAuth: "未登录，无法发起接力",
        relayDisabledExpired: "凭证已过期，无法发起接力",
        relayDisabledRegion: "地区受限，无法发起接力",
        relayDisabledVerification: "账号触发安全验证（已退避），无法发起接力",
        relayDisabledIdle: "账号当前处于空闲状态（无运行中任务），无法发起接力",
        relayDisabledNoConvo: "无活跃会话记录，无法接力",
        relayNoTargetBtn: "无可接力目标",
        relayNoTargetTitle: "当前无可用的接力目标账号",
        relayNoTargetMsg: "所有其他候选账号均未登录、地区受限、凭证已过期或配额已耗尽。请先登录或刷新目标账号凭证。",
        relayReasonNotAuth: "未登录",
        relayReasonExpired: "凭证已过期",
        relayReasonRegion: "地区受限",
        relayReasonVerification: "需安全验证 (已退避)",
        relayReasonCooldown: "5H配额耗尽/冷却中",
        relayReasonBuffer: "配额触碰保底",
        relayReasonWeekly: "周配额已耗尽",
        relayReasonQuotaUnavail: "配额不可用",
        relayReasonIneligible: "账号不可用",
        noOtherAccounts: "未配置其他账号",
        maskEmailBtn: "邮箱打码",
        unmaskEmailBtn: "显示邮箱",
        emailMaskedTip: "已打码",
        themeTip: "切换深浅主题",
        osDark: "深色",
        osLight: "浅色",
      },
      en: {
        title: "Multi-Account Dashboard",
        live: "Live",
        paused: "Paused",
        langBtn: "中",
        refresh: "Refresh",
        export: "Export JSON",
        accountsBtn: "Accounts",
        accountsTitle: "Accounts",
        accountsHint: "Unchecked accounts stay off the quota board and its totals. Region-restricted accounts are off by default.",
        colAccount: "Account",
        colEmail: "Email",
        colTier: "Plan",
        colLogin: "Auth & Risk",
        colRegion: "Region",
        colOnBoard: "On board",
        loggedIn: "Signed in",
        regionYes: "Restricted",
        regionNo: "OK",
        tierUnknown: "Unknown",
        close: "Close",
        cancel: "Cancel",
        totalAccounts: "Monitored Profiles",
        unitProfiles: "Profiles",
        readyCount: "Ready:",
        exhaustedCount: "Exhausted:",
        lblBuffer: "Buffer:",
        activePids: "Active:",
        stat5h: "5H Token Usage",
        stat7d: "7D Token Usage",
        statAll: "All-Time Usage",
        requests: "Reqs:",
        unitTimes: " calls",
        thinking: "Think:",
        rolling7d: "7D Rolling",
        allCalls: "Calls:",
        allCombined: "All Accounts",
        allHostsCombined: "All Hosts",
        localHostOnly: "Local Host",
        hostDist: "By Host",
        localHostLabel: "Local",
        peerOnline: "Online",
        peerOfflineCached: "Offline (cached)",
        peerOfflineNoData: "Offline",
        syncPeersBtn: "Sync Peers",
        syncingPeers: "Syncing...",
        remoteHostsLabel: "Remote Hosts",
        legendArcs: "Outer 5H · Inner 7D · Tick Buffer",
        accTabPrefix: "Account",
        actTitle: "Daily Token Activity & Usage Trend",
        calTitle: "Activity Calendar",
        rangeCurrent: "Week",
        range4w: "4W",
        rangeAll: "All",
        rangeTodayHourly: "Today 1H",
        range7d: "7D",
        range14d: "14D",
        rangeSep: "Sep+",
        scaleLinear: "Linear",
        scaleLog: "Log",
        trendTitle: "Token Trend",
        dimTotal: "Total",
        dimModels: "By Model",
        dimRW: "In/Out/Cache",
        dimThinking: "Think/Out",
        modelDist: "By Model",
        dayLabels: ["M", "", "W", "", "F", "", "S"],
        todayUsage: "Today:",
        activeDays: "Active:",
        unitDays: "d",
        rangeTotal: "Total:",
        peakDay: "Peak:",
        dailyAvg: "Avg/d:",
        peakHour: "Peak:",
        hourlyAvg: "Avg/h:",
        readLbl: "In",
        cachedLbl: "Cache",
        writeLbl: "Out",
        pureOutLbl: "Output",
        detailTitle: "Recent Conversations & Token Usage",
        allAccTab: "All Accounts",
        thAccount: "Account",
        thSession: "Title / Session ID",
        thLastActive: "Last Active",
        thRequests: "Reqs",
        thPrompt: "Prompt",
        thCached: "Cached",
        thThinking: "Thinking",
        thOutput: "Output",
        thTotal: "Total",
        tblLabelSess: '"Session"',
        tblLabelActive: '"Last Active"',
        tblLabelReqs: '"Reqs"',
        tblLabelPrompt: '"Prompt"',
        tblLabelCached: '"Cached"',
        tblLabelThink: '"Thinking"',
        tblLabelOut: '"Output"',
        tblLabelTot: '"Total"',
        btnRelay: "Relay",
        btnRelayAccount: "Relay",
        accountRelayTip: "Relay this account's active task to another profile",
        relayModalTitle: "Account Quota Relay",
        relayFromLabel: "Source:",
        relayConvoLabel: "Session:",
        relayTargetLabel: "Select Target Profile:",
        relayBtnSubmit: "Execute Relay",
        relayClose: "Close",
        relayAnimSrcSub: "Source",
        relayAnimDstSub: "Target",
        relayAnimMsgReady: "Preparing relay handoff...",
        relaySuccess: "Relay Successful",
        relayResumePrompt: "Run the following command in terminal to continue:",
        relayAutoSwitchedMsg: "Relay command dispatched to terminal. Session is resuming in-place.",
        relayAutoSwitchedSub: "SessionRunner supervisor hot-migrated the context and switched account profile.",
        relayMultiplexerSub: "Multiplexer injected relay command and refreshed pane label.",
        relayStep1: "1/3: Syncing conversation context & brain index...",
        relayStep2: "2/3: Dispatching handoff signal & auto-resume prompt...",
        relayStep3: "3/3: Handover complete. Target profile ready.",
        relayOfflineMsg: "Offline mode: relay command generated.",
        relayingText: "Relaying...",
        copyText: "Copy",
        copiedText: "Copied",
        showMoreConvos: "Show more conversations (10 of {{total}})",
        showLessConvos: "Collapse conversations (recent 10)",
        relayAutoPick: "Recommended",
        relayCooldownHint: "5H Low - ready to relay",
        relayIneligiblePrefix: "Ineligible: ",
        relayAutoRefreshPaused: "Paused",
        label5h: "5H",
        labelWeekly: "7D",
        rem5h: "5H Rem",
        reset5h: "5H Reset",
        rem7d: "7D Rem",
        reset7d: "7D Reset",
        ready100Short: "Full",
        pendingAuth: "Pending",
        disabledStatus: "Disabled",
        notIncluded: "N/A",
        only7d: "7D only",
        needLogin: "Login",
        verifyShort: "Verify",
        pausedShort: "Paused",
        statAllShort: "All",
        statusReady: "Ready",
        statusReady100: "Ready (100%)",
        statusLowQuota: "Low Quota",
        statusExhausted: "Weekly Exhausted",
        statusExhaustedGemini: "Gemini Exhausted",
        statusExhaustedBoth: "Quota Exhausted",
        statusCooldown: "5H Cooldown",
        statusNotAuth: "Not Logged In",
        statusRegion: "Region Restricted",
        statusVerification: "Verification Required",
        statusClaudeEx: "Claude Exhausted",
        statusExpired: "Token Expired",
        statusExpiringSoon: "Token Expiring Soon",
        statusAutoRefresh: "Auto-refresh Ready",
        statusQuotaUnavail: "Quota Unavailable",
        statusLbl: "Status",
        pidRunning: "Running",
        pidSingle: "PID",
        pidIdle: "Idle",
        aliasTitle: "Terminal Alias: ",
        noRecords: "No conversations or token records found",
        released: "Reset",
        releasedExact: "Reset",
        noPending: "No pending requests",
        exactReleaseTime: "Estimated Reset: ",
        localTimeSuffix: " (Local)",
        todaySubLabel: "Today",
        nowSubLabel: "Now",
        dayUnit: "d ",
        policyBtn: "Policy",
        configBtn: "Settings",
        policyModalTitle: "Multi-Account Relay & Lifecycle Policy",
        policyIntro: "Buffer protection, atomic SQLite WAL backup, smart wakeup, and anti-conflict auto-exit keep multi-pane sessions continuous.",
        policyPhases: [
          ["Phase 1", "Launch Readiness Selection", "Validates weekly and 5H quota on startup; auto-selects the healthiest idle account if below buffer threshold."],
          ["Phase 2", "Quiet Runtime Watchdog", "With <code>auto_relay=true</code>, polls quota every 180s via shared cache; disabling stops background quota polling completely."],
          ["Phase 3", "SQLite WAL Backup & Resume", "Uses SQLite Online Backup API for <code>conversations/&lt;cid&gt;.db</code> and resumes cleanly on the target account."],
          ["Phase 4", "Protective Suspend & Wakeup", "Waits with live countdown when no target is idle; wakes immediately when another slot frees or resets."],
          ["Phase 5", "Anti-Split-Brain Auto-Exit", "Checks <code>presence/*.lock</code> and live FDs during suspend and exits cleanly (code 0) if resumed elsewhere."],
        ],
        configModalTitle: "Policy & Relay Settings",
        lblCfgBuffer: "5H Reserve Buffer Ratio",
        descCfgBuffer: "Drag to rotate the radial threshold tick across every active 5H semi-arc.",
        lblCfgAutoRelay: "Automatic Takeover (Auto Relay)",
        descCfgAutoRelay: "When enabled: polls quota every 3 min and auto-migrates to an idle ready account. When disabled: stops background quota polling (anti-risk-control) while keeping local session tracking and manual relay.",
        lblCfgFallback: "When No Alternative Account Available",
        optPause: "Suspend with Countdown (Recommended)",
        optBurn: "Burn Buffer (Keep running until 0%)",
        lblCfgTheme: "Appearance",
        descCfgTheme: "Follows system by default; click or slide directly to switch.",
        themeAuto: "System",
        themeLight: "Light",
        themeDark: "Dark",
        themeHint: os => `OS preference: ${os}`,
        btnSaveConfig: "Save Settings",
        saving: "Saving...",
        configSavedToast: "Settings saved and active across all sessions",
        statusOn: "ON",
        statusOff: "OFF",
        lblAutoRelayStat: "Relay:",
        relayDisabledNotAuth: "Not logged in, cannot relay",
        relayDisabledExpired: "Token expired, cannot relay",
        relayDisabledRegion: "Region restricted, cannot relay",
        relayDisabledVerification: "Account verification required (backed off), cannot relay",
        relayDisabledIdle: "Account is idle (no running task), cannot relay",
        relayDisabledNoConvo: "No active conversations to relay",
        relayNoTargetBtn: "No Target Available",
        relayNoTargetTitle: "No Eligible Target Accounts",
        relayNoTargetMsg: "All other candidate accounts are not logged in, region restricted, token expired, or exhausted. Please log in or refresh credentials first.",
        relayReasonNotAuth: "Not logged in",
        relayReasonExpired: "Token expired",
        relayReasonRegion: "Region restricted",
        relayReasonVerification: "Verification required (backed off)",
        relayReasonCooldown: "5H cooldown/exhausted",
        relayReasonBuffer: "Below reserve buffer",
        relayReasonWeekly: "Weekly limit reached",
        relayReasonQuotaUnavail: "Quota unavailable",
        relayReasonIneligible: "Ineligible",
        noOtherAccounts: "No other profiles configured",
        maskEmailBtn: "Mask Email",
        unmaskEmailBtn: "Show Email",
        emailMaskedTip: "Masked",
        themeTip: "Toggle theme",
        osDark: "Dark",
        osLight: "Light",
      }
    };

    let currentLang = 'zh';
    let emailMasked = false;
    try {
      currentLang = localStorage.getItem('agy_dashboard_lang') || 'zh';
      emailMasked = localStorage.getItem('agy_mask_email') === '1';
    } catch (_) {}

    function t(key) {
      if (I18N[currentLang] && Object.prototype.hasOwnProperty.call(I18N[currentLang], key)) {
        return I18N[currentLang][key];
      }
      if (I18N.zh && Object.prototype.hasOwnProperty.call(I18N.zh, key)) {
        return I18N.zh[key];
      }
      return key;
    }

    function maskEmailStr(raw) {
      if (!raw || raw === '-') return raw || '-';
      const s = String(raw).trim();
      const atIdx = s.indexOf('@');
      if (atIdx <= 0) {
        return s.length > 2 ? (s.slice(0, 2) + '****') : '***';
      }
      const local = s.slice(0, atIdx);
      const domain = s.slice(atIdx + 1);
      const maskedLocal = (local.length > 3 ? local.slice(0, 2) : local.slice(0, 1)) + '****';
      const dotIdx = domain.lastIndexOf('.');
      const maskedDomain = dotIdx > 0 ? (domain.slice(0, 1) + '***' + domain.slice(dotIdx)) : '***';
      return `${maskedLocal}@${maskedDomain}`;
    }

    function formatEmail(raw) {
      return emailMasked ? maskEmailStr(raw) : (raw || '-');
    }

    function escAttr(str) {
      return String(str || '').replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }

    function formatNumber(num) {
      return Number(num || 0).toLocaleString();
    }

    function formatCompact(num) {
      const v = Number(num || 0);
      if (v >= 1000000) return `${(v / 1000000).toFixed(2)}M`;
      if (v >= 1000) return `${Math.round(v / 1000)}K`;
      return String(v);
    }

    function updateEmailMaskBtn() {
      const btn = document.getElementById('mask-email-btn');
      if (!btn) return;
      const tip = emailMasked ? t('unmaskEmailBtn') : t('maskEmailBtn');
      btn.title = tip;
      btn.setAttribute('aria-label', tip);
      btn.classList.toggle('btn-active-mask', emailMasked);
    }

    function toggleEmailMask() {
      emailMasked = !emailMasked;
      try { localStorage.setItem('agy_mask_email', emailMasked ? '1' : '0'); } catch (_) {}
      updateEmailMaskBtn();
      initDashboard();
      updateCountdowns();
    }

    function renderTierBadge(sub) {
      const s = sub || {};
      const tier = (s.tier || '').toUpperCase();
      const label = String(s.label || '');
      const mult = String(s.multiplier || '');
      if (tier === 'ULTRA') {
        const is5x = (mult === '5x' || label.toLowerCase().includes('5x'));
        const cls = is5x ? 'tier-ultra-5x' : 'tier-ultra-20x';
        const text = is5x ? 'ULTRA 5x' : 'ULTRA 20x';
        return `<span class="tier-badge ${cls}" title="${escAttr(label || text)}">${text}</span>`;
      }
      if (tier === 'JIO' || String(s.variant || '').toUpperCase() === 'JIO' || label.toUpperCase() === 'JIO') {
        return `<span class="tier-badge tier-jio" title="JIO (Google AI Pro without Argon)">JIO</span>`;
      }
      if (tier === 'PRO') {
        return `<span class="tier-badge tier-pro" title="${escAttr(label || 'Pro')}">PRO</span>`;
      }
      if (label) {
        return `<span class="tier-badge tier-free" title="${escAttr(label)}">${escAttr(label.toUpperCase())}</span>`;
      }
      return '';
    }

    function exportData() {
      const accounts = Array.isArray(data.accounts) ? data.accounts : [];
      const payload = emailMasked
        ? Object.assign({}, data, { accounts: accounts.map(a => Object.assign({}, a, { email: maskEmailStr(a.email) })) })
        : data;
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `antigravity_usage_${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
    }

    // =========================================
    // Apple Fluid Physics & Spring Jelly Slider
    // =========================================
    function rubberband(overshoot, dimension, constant = 0.52) {
      return (overshoot * dimension * constant) / (dimension + constant * Math.abs(overshoot));
    }
    function projectMomentum(velocityPxPerSec, decelerationRate = 0.992) {
      return (velocityPxPerSec / 1000) * decelerationRate / (1 - decelerationRate);
    }

    const sliderRegistry = new Map();

    function createSpringSlider(containerEl, onSelect) {
      if (!containerEl) return null;
      const thumb = containerEl.querySelector('.glass-thumb');
      if (!thumb) return null;

      let x = 0, w = 0, vx = 0, vw = 0, tx = 0, tw = 0;
      let rafId = 0, lastT = 0, initialized = false;
      let dragging = false, pointerId = null, grabOffsetX = 0, startClientX = 0, moved = false;
      let history = [], pressSquash = 0;
      const STIFFNESS = 430, DAMPING = 28;

      const getButtons = () => Array.from(containerEl.querySelectorAll('.seg-opt'));
      const measureButton = btn => {
        const cRect = containerEl.getBoundingClientRect();
        const bRect = btn.getBoundingClientRect();
        return { x: bRect.left - cRect.left + containerEl.scrollLeft, w: bRect.width };
      };
      const applyThumb = (sx = 1, sy = 1) => {
        thumb.style.width = `${Math.max(0, w).toFixed(2)}px`;
        thumb.style.transform = `translate3d(${x.toFixed(2)}px, 0, 0) scaleX(${sx.toFixed(4)}) scaleY(${sy.toFixed(4)})`;
      };

      function step(now) {
        if (!lastT) lastT = now;
        const dt = Math.min(0.032, (now - lastT) / 1000);
        lastT = now;
        vx += ((tx - x) * STIFFNESS - vx * DAMPING) * dt;
        vw += ((tw - w) * STIFFNESS - vw * DAMPING) * dt;
        x += vx * dt; w += vw * dt;
        const velStretch = REDUCED_MOTION_MQ.matches ? 0 : Math.min(0.11, Math.abs(vx) / 4200);
        const sq = Math.max(velStretch, pressSquash);
        applyThumb(1 + sq, 1 - sq * 0.52);
        const settled = Math.abs(tx - x) < 0.15 && Math.abs(tw - w) < 0.15 && Math.abs(vx) < 1 && Math.abs(vw) < 1;
        if (!settled && !dragging) rafId = requestAnimationFrame(step);
        else { x = tx; w = tw; vx = 0; vw = 0; applyThumb(1, 1); rafId = 0; lastT = 0; }
      }

      function startSpring() {
        if (REDUCED_MOTION_MQ.matches) { x = tx; w = tw; vx = 0; vw = 0; applyThumb(1, 1); return; }
        if (!rafId) { lastT = 0; rafId = requestAnimationFrame(step); }
      }

      function syncToValue(val, instant = false) {
        const btns = getButtons();
        if (!btns.length) return;
        const targetBtn = btns.find(b => b.dataset.value === String(val)) || btns[0];
        btns.forEach(b => {
          const isActive = b === targetBtn;
          b.classList.toggle('active', isActive);
          if (b.hasAttribute('aria-selected')) b.setAttribute('aria-selected', isActive ? 'true' : 'false');
        });
        const m = measureButton(targetBtn);
        if (m.w <= 0) return;
        tx = m.x; tw = m.w;
        if (!initialized || instant) { x = tx; w = tw; vx = 0; vw = 0; initialized = true; applyThumb(1, 1); }
        else startSpring();
      }

      function pickNearestByCenter(cx) {
        const btns = getButtons();
        let best = btns[0], bestDist = Infinity;
        btns.forEach(b => {
          const m = measureButton(b);
          const d = Math.abs((m.x + m.w / 2) - cx);
          if (d < bestDist) { bestDist = d; best = b; }
        });
        return best;
      }

      containerEl.addEventListener('pointerdown', e => {
        if (e.button !== 0 || !getButtons().length) return;
        const cRect = containerEl.getBoundingClientRect();
        const px = e.clientX - cRect.left + containerEl.scrollLeft;
        dragging = true; moved = false; pointerId = e.pointerId; startClientX = e.clientX;
        history = [{ t: performance.now(), x: px }];
        containerEl.classList.add('dragging');
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        grabOffsetX = (px >= x && px <= x + w) ? (px - x) : (w / 2);
        pressSquash = REDUCED_MOTION_MQ.matches ? 0 : 0.045;
        applyThumb(1 + pressSquash, 1 - pressSquash * 0.5);
        try { containerEl.setPointerCapture(pointerId); } catch (_) {}
      });

      containerEl.addEventListener('pointermove', e => {
        if (!dragging || e.pointerId !== pointerId) return;
        if (Math.abs(e.clientX - startClientX) > 4) moved = true;
        if (!moved) return;
        const cRect = containerEl.getBoundingClientRect();
        const px = e.clientX - cRect.left + containerEl.scrollLeft;
        const minX = 2.5, maxX = Math.max(minX, containerEl.scrollWidth - w - 2.5);
        let rawX = px - grabOffsetX;
        if (rawX < minX) rawX = minX - rubberband(minX - rawX, 60);
        else if (rawX > maxX) rawX = maxX + rubberband(rawX - maxX, 60);
        x = rawX;
        history.push({ t: performance.now(), x: px });
        if (history.length > 6) history.shift();
        const liveBtn = pickNearestByCenter(x + w / 2);
        getButtons().forEach(b => b.classList.toggle('active', b === liveBtn));
        applyThumb(1.06, 0.965);
      });

      function endDrag(e) {
        if (!dragging || (pointerId !== null && e.pointerId !== pointerId)) return;
        dragging = false; pressSquash = 0; containerEl.classList.remove('dragging');
        try { containerEl.releasePointerCapture(pointerId); } catch (_) {}
        pointerId = null;
        let chosenBtn = null, releaseV = 0;
        const cRect = containerEl.getBoundingClientRect();
        if (!moved) {
          chosenBtn = e.target.closest('.seg-opt') || pickNearestByCenter(e.clientX - cRect.left + containerEl.scrollLeft);
        } else {
          if (history.length >= 2) {
            const f = history[0], l = history[history.length - 1];
            releaseV = ((l.x - f.x) / Math.max(12, l.t - f.t)) * 1000;
          }
          chosenBtn = pickNearestByCenter((x + w / 2) + projectMomentum(releaseV, 0.992) * 0.45);
        }
        if (chosenBtn) {
          const val = chosenBtn.dataset.value;
          const m = measureButton(chosenBtn);
          tx = m.x; tw = m.w; vx = Math.max(-1800, Math.min(1800, releaseV));
          getButtons().forEach(b => {
            const isActive = b === chosenBtn;
            b.classList.toggle('active', isActive);
            if (b.hasAttribute('aria-selected')) b.setAttribute('aria-selected', isActive ? 'true' : 'false');
          });
          startSpring();
          if (typeof onSelect === 'function') onSelect(val, chosenBtn);
        }
      }

      containerEl.addEventListener('pointerup', endDrag);
      containerEl.addEventListener('pointercancel', endDrag);
      containerEl.addEventListener('keydown', e => {
        if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
          const btns = getButtons();
          if (!btns.length) return;
          const idx = btns.findIndex(b => b.classList.contains('active'));
          const next = btns[e.key === 'ArrowRight' ? (idx + 1) % btns.length : (idx - 1 + btns.length) % btns.length];
          if (next) {
            e.preventDefault(); next.focus(); syncToValue(next.dataset.value);
            if (typeof onSelect === 'function') onSelect(next.dataset.value, next);
          }
        }
      });

      if (typeof ResizeObserver !== 'undefined') {
        const ro = new ResizeObserver(() => {
          const active = containerEl.querySelector('.seg-opt.active');
          if (active && !dragging) syncToValue(active.dataset.value, true);
        });
        ro.observe(containerEl);
      }

      const api = { syncToValue, el: containerEl, resetInit: () => { initialized = false; } };
      sliderRegistry.set(containerEl.id, api);
      return api;
    }

    function syncAllSlidersInstant() {
      requestAnimationFrame(() => {
        sliderRegistry.forEach(s => {
          const active = s.el.querySelector('.seg-opt.active');
          if (active) s.syncToValue(active.dataset.value, true);
        });
      });
    }

    function bindGlassSheen() {
      if (!FINE_POINTER_MQ.matches) return;
      document.querySelectorAll('.glass-sheen-card').forEach(card => {
        if (card.dataset.sheenBound) return;
        card.dataset.sheenBound = '1';
        card.addEventListener('pointermove', e => {
          const r = card.getBoundingClientRect();
          card.style.setProperty('--mx', `${(e.clientX - r.left).toFixed(1)}px`);
          card.style.setProperty('--my', `${(e.clientY - r.top).toFixed(1)}px`);
        });
      });
    }

    // =========================================
    // Top-Layer <dialog> Open/Close Fallbacks
    // =========================================
    let _supportsDisplayTransition;
    function canTransitionDisplay() {
      if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
      if (!window.CSS?.supports?.('transition-behavior', 'allow-discrete') || !document.body) return false;
      const probe = document.createElement('div');
      probe.style.cssText = 'transition: display 1s allow-discrete !important; display: block;';
      document.body.appendChild(probe); getComputedStyle(probe).display; probe.style.display = 'none';
      _supportsDisplayTransition = getComputedStyle(probe).display === 'block'; probe.remove();
      return _supportsDisplayTransition;
    }
    function openDialog(id) {
      const d = document.getElementById(id);
      if (!d) return;
      d.removeAttribute('data-closing');
      if (!d.open && typeof d.showModal === 'function') d.showModal();
    }
    async function closeTopLayer(dlg) {
      if (!dlg || !dlg.open) return;
      if (!(window.CSS?.supports?.('overlay', 'auto') && canTransitionDisplay())) {
        dlg.setAttribute('data-closing', '');
        const anims = dlg.getAnimations ? dlg.getAnimations({ subtree: true }) : [];
        if (anims.length > 0) await Promise.race([Promise.allSettled(anims.map(a => a.finished)), new Promise(r => setTimeout(r, 400))]);
        if (!dlg.hasAttribute('data-closing')) return;
        dlg.removeAttribute('data-closing');
      }
      if (typeof dlg.close === 'function') dlg.close();
    }
    document.querySelectorAll('dialog.overlay-dialog').forEach(dlg => {
      dlg.addEventListener('cancel', e => { e.preventDefault(); closeTopLayer(dlg); });
      if (!('closedBy' in HTMLDialogElement.prototype)) {
        dlg.addEventListener('click', event => {
          if (event.target !== dlg) return;
          const r = dlg.getBoundingClientRect();
          if (!(r.top <= event.clientY && event.clientY <= r.top + r.height && r.left <= event.clientX && event.clientX <= r.left + r.width)) closeTopLayer(dlg);
        });
      }
    });

    // =========================================
    // Dual Theme System (light-dark + FOUC-safe)
    // =========================================
    const osDarkMQ = window.matchMedia('(prefers-color-scheme: dark)');
    const getMetaScheme = () => document.querySelector('meta[name="color-scheme"]');
    const getCurrentStoredScheme = () => { try { return localStorage.getItem('color-scheme'); } catch (_) { return null; } };
    const getEffectiveScheme = () => {
      const s = getCurrentStoredScheme();
      return (s === 'light' || s === 'dark') ? s : (osDarkMQ.matches ? 'dark' : 'light');
    };
    function applyThemeUI() {
      const stored = getCurrentStoredScheme() || 'light dark';
      const meta = getMetaScheme();
      if (meta) meta.content = stored;
      sliderRegistry.get('slider-theme-tri')?.syncToValue(stored);
      const hint = document.getElementById('theme-system-hint');
      if (hint) {
        hint.textContent = t('themeHint')(osDarkMQ.matches ? t('osDark') : t('osLight'));
      }
    }
    function toggleTheme() {
      const target = getEffectiveScheme() === 'dark' ? 'light' : 'dark';
      const osScheme = osDarkMQ.matches ? 'dark' : 'light';
      try {
        if (target === osScheme) localStorage.removeItem('color-scheme');
        else localStorage.setItem('color-scheme', target);
      } catch (_) {
        const meta = getMetaScheme();
        if (meta) meta.content = target;
        return;
      }
      applyThemeUI();
    }
    function setThemePreference(pref) {
      try {
        if (pref === 'light dark') localStorage.removeItem('color-scheme');
        else localStorage.setItem('color-scheme', pref);
      } catch (_) {
        const meta = getMetaScheme();
        if (meta) meta.content = pref;
        return;
      }
      applyThemeUI();
    }
    window.addEventListener('storage', e => { if (e.key === 'color-scheme') applyThemeUI(); });
    osDarkMQ.addEventListener('change', () => applyThemeUI());

    // =========================================
    // Concentric Dual Semi-Arc Geometry (210°)
    // =========================================
    const ARC_CX = 50, ARC_CY = 46, OUTER_R = 40, INNER_R = 31.2, ARC_START = 195, ARC_END = -15, ARC_SWEEP = 210;
    function getArcPath(cx, cy, r, sDeg, eDeg) {
      const s = (sDeg * Math.PI) / 180, e = (eDeg * Math.PI) / 180;
      const x1 = cx + r * Math.cos(s), y1 = cy - r * Math.sin(s);
      const x2 = cx + r * Math.cos(e), y2 = cy - r * Math.sin(e);
      return `M ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${Math.abs(eDeg - sDeg) > 180 ? 1 : 0} 1 ${x2.toFixed(2)} ${y2.toFixed(2)}`;
    }
    const OUTER_ARC_PATH = getArcPath(ARC_CX, ARC_CY, OUTER_R, ARC_START, ARC_END);
    const INNER_ARC_PATH = getArcPath(ARC_CX, ARC_CY, INNER_R, ARC_START, ARC_END);
    const OUTER_ARC_LEN = (ARC_SWEEP / 360) * 2 * Math.PI * OUTER_R;
    const INNER_ARC_LEN = (ARC_SWEEP / 360) * 2 * Math.PI * INNER_R;

    function getArcTickCoords(pct) {
      const rad = ((ARC_START - (Math.max(0, Math.min(100, Number(pct) || 0)) / 100) * ARC_SWEEP) * Math.PI) / 180;
      return {
        x1: (ARC_CX + 35.8 * Math.cos(rad)).toFixed(2), y1: (ARC_CY - 35.8 * Math.sin(rad)).toFixed(2),
        x2: (ARC_CX + 44.2 * Math.cos(rad)).toFixed(2), y2: (ARC_CY - 44.2 * Math.sin(rad)).toFixed(2),
      };
    }
    function updateAllArcBufferTicks(pct) {
      const c = getArcTickCoords(pct);
      document.querySelectorAll('.arc-buffer-tick').forEach(l => {
        l.setAttribute('x1', c.x1); l.setAttribute('y1', c.y1);
        l.setAttribute('x2', c.x2); l.setAttribute('y2', c.y2);
      });
    }

    function poolStrokeColor(pct, fallbackVar, buf, disabled = false) {
      if (disabled || pct < 1 || pct <= buf) return 'var(--status-red)';
      if (pct <= Math.max(20, buf + 8)) return 'var(--status-amber)';
      return fallbackVar;
    }

    // =========================================
    // Floating Glass Tooltip
    // =========================================
    const tooltip = document.getElementById('floating-tooltip');
    function showTooltipHtml(event, html) {
      if (!tooltip) return;
      tooltip.innerHTML = html;
      tooltip.style.display = 'block';
      moveHeatmapTooltip(event);
    }
    function moveHeatmapTooltip(event) {
      if (!tooltip || tooltip.style.display === 'none') return;
      const pad = 12;
      const tipWidth = tooltip.offsetWidth || 210;
      const tipHeight = tooltip.offsetHeight || 160;
      let left = event.clientX + pad;
      let top = event.clientY + pad;
      if (left + tipWidth > window.innerWidth - 10) left = event.clientX - tipWidth - pad;
      if (left < 10) left = 10;
      if (top + tipHeight > window.innerHeight - 10) top = event.clientY - tipHeight - pad;
      if (top < 10) top = 10;
      tooltip.style.left = left + 'px';
      tooltip.style.top = top + 'px';
    }
    function hideHeatmapTooltip() {
      if (tooltip) tooltip.style.display = 'none';
    }

    // =========================================
    // Static Text Sync (100% Bilingual ZH / EN)
    // =========================================
    function updateStaticTexts() {
      document.documentElement.lang = currentLang === 'zh' ? 'zh-CN' : 'en';
      const setEl = (id, val) => { const el = document.getElementById(id); if (el) el.innerText = val; };
      const setTip = (id, val) => {
        const el = document.getElementById(id);
        if (el) { el.title = val; el.setAttribute('aria-label', val); }
      };

      setEl('dash-title', t('title'));
      setEl('txt-live', isAutoRefreshEnabled ? t('live') : t('paused'));
      setEl('lang-btn-text', t('langBtn'));
      setTip('theme-toggle-btn', t('themeTip'));
      setTip('accounts-btn', t('accountsBtn'));
      setTip('policy-btn', t('policyBtn'));
      setTip('export-btn', t('export'));
      setTip('refresh-btn', t('refresh'));
      updateEmailMaskBtn();
      setEl('txt-config-btn', t('configBtn'));

      setEl('lbl-stat-accounts', t('totalAccounts'));
      setEl('unit-profiles', t('unitProfiles'));
      setEl('lbl-ready', t('readyCount'));
      setEl('lbl-exhausted', t('exhaustedCount'));
      setEl('lbl-buffer', t('lblBuffer'));
      setEl('lbl-auto-relay-stat', t('lblAutoRelayStat'));
      setEl('lbl-active-pids', t('activePids'));

      setEl('lbl-stat-5h', t('stat5h'));
      setEl('lbl-5h-reqs', t('requests'));
      setEl('lbl-5h-thinking', t('thinking'));

      setEl('lbl-stat-7d', t('stat7d'));
      setEl('lbl-7d-reqs', t('requests'));
      setEl('lbl-7d-window', t('rolling7d'));

      setEl('lbl-stat-all', t('statAll'));
      setEl('lbl-all-reqs', t('allCalls'));

      setEl('txt-accounts-title', t('accountsTitle'));
      setEl('txt-accounts-hint', t('accountsHint'));
      setEl('th-admin-acc', t('colAccount'));
      setEl('th-admin-email', t('colEmail'));
      setEl('th-admin-tier', t('colTier'));
      setEl('th-admin-login', t('colLogin'));
      setEl('th-admin-region', t('colRegion'));
      setEl('th-admin-board', t('colOnBoard'));
      setEl('btn-accounts-close', t('close'));

      setEl('txt-act-title', t('actTitle'));
      setEl('txt-cal-title', t('calTitle'));
      setEl('btn-range-current', t('rangeCurrent'));
      setEl('btn-range-4w', t('range4w'));
      setEl('btn-range-all', t('rangeAll'));

      setEl('txt-trend-title', t('trendTitle'));
      setEl('btn-trend-today', t('rangeTodayHourly'));
      setEl('btn-trend-7d', t('range7d'));
      setEl('btn-trend-14d', t('range14d'));
      setEl('btn-trend-sep', t('rangeSep'));
      setEl('btn-trend-all', t('rangeAll'));
      setEl('btn-scale-linear', t('scaleLinear'));
      setEl('btn-scale-log', t('scaleLog'));
      setEl('btn-dim-total', t('dimTotal'));
      setEl('btn-dim-models', t('dimModels'));
      setEl('btn-dim-rw', t('dimRW'));
      setEl('btn-dim-thinking', t('dimThinking'));

      setEl('txt-detail-title', t('detailTitle'));
      setEl('th-acc', t('thAccount'));
      setEl('th-sess', t('thSession'));
      setEl('th-active', t('thLastActive'));
      setEl('th-reqs', t('thRequests'));
      setEl('th-prompt', t('thPrompt'));
      setEl('th-cached', t('thCached'));
      setEl('th-think', t('thThinking'));
      setEl('th-out', t('thOutput'));
      setEl('th-tot', t('thTotal'));

      const tbl = document.getElementById('convos-table');
      if (tbl) {
        tbl.style.setProperty('--label-2', t('tblLabelSess'));
        tbl.style.setProperty('--label-3', t('tblLabelActive'));
        tbl.style.setProperty('--label-4', t('tblLabelReqs'));
        tbl.style.setProperty('--label-5', t('tblLabelPrompt'));
        tbl.style.setProperty('--label-6', t('tblLabelCached'));
        tbl.style.setProperty('--label-7', t('tblLabelThink'));
        tbl.style.setProperty('--label-8', t('tblLabelOut'));
        tbl.style.setProperty('--label-9', t('tblLabelTot'));
      }

      setEl('txt-config-modal-title', t('configModalTitle'));
      setEl('lbl-cfg-buffer', t('lblCfgBuffer'));
      setEl('desc-cfg-buffer', t('descCfgBuffer'));
      setEl('lbl-cfg-auto-relay', t('lblCfgAutoRelay'));
      setEl('desc-cfg-auto-relay', t('descCfgAutoRelay'));
      setEl('lbl-cfg-fallback', t('lblCfgFallback'));
      setEl('opt-pause', t('optPause'));
      setEl('opt-burn', t('optBurn'));
      setEl('lbl-cfg-theme', t('lblCfgTheme'));
      setEl('desc-cfg-theme', t('descCfgTheme'));
      setEl('opt-theme-auto', t('themeAuto'));
      setEl('opt-theme-light', t('themeLight'));
      setEl('opt-theme-dark', t('themeDark'));
      setEl('txt-cfg-saved', t('configSavedToast'));
      setEl('btn-cfg-cancel', t('cancel'));
      setEl('btn-cfg-save', t('btnSaveConfig'));

      setEl('txt-policy-modal-title', t('policyModalTitle'));
      setEl('btn-policy-close', t('close'));
      const policyBody = document.getElementById('policy-body-content');
      if (policyBody) {
        policyBody.innerHTML = `
          <p class="field-desc">${t('policyIntro')}</p>
          <div class="timeline">
            ${t('policyPhases').map(([phase, heading, desc]) => `
              <div class="tl-item">
                <span class="tl-dot" aria-hidden="true"></span>
                <div class="tl-title"><span class="tl-phase">${phase}</span>${heading}</div>
                <p class="tl-desc">${desc}</p>
              </div>
            `).join('')}
          </div>
        `;
      }

      setEl('txt-relay-modal-title', t('relayModalTitle'));
      setEl('lbl-relay-from', t('relayFromLabel'));
      setEl('lbl-relay-convo', t('relayConvoLabel'));
      setEl('lbl-relay-target', t('relayTargetLabel'));
      setEl('btn-relay-submit', t('relayBtnSubmit'));
      setEl('btn-relay-cancel', t('relayClose'));
      setEl('relay-anim-src-sub', t('relayAnimSrcSub'));
      setEl('relay-anim-dst-sub', t('relayAnimDstSub'));
      setEl('relay-beam-msg', t('relayAnimMsgReady'));
      setEl('btn-copy-text', t('copyText'));
    }

    function toggleLang() {
      currentLang = (currentLang === 'zh' ? 'en' : 'zh');
      try { localStorage.setItem('agy_dashboard_lang', currentLang); } catch (_) {}
      updateStaticTexts();
      applyThemeUI();
      initDashboard();
      updateCountdowns();
      syncAllSlidersInstant();
    }

    // =========================================
    // Dashboard State & Initialization
    // =========================================
    let currentAccount = 'all';
    let currentTableAccount = 'all';
    let currentTrendDimension = 'total';
    let currentTrendRange = 'sep';
    let currentTrendScale = 'linear';
    let currentHeatmapRange = 'all';
    let tableExpanded = false;
    let isAutoRefreshEnabled = true;

    const MODEL_COLORS = {
      'Gemini 4 Neon': 'var(--series-neon)',
      'Gemini 4 Carbon': 'var(--series-carbon)',
      'Gemini 4 Argon': 'var(--series-argon)',
      'Gemini Helium': '#f472b6',
      'Gemini 4 Hydrogen': 'var(--series-hydrogen)',
      'Gemini 3.8 Flash': 'var(--series-flash)',
      'Claude Models': 'var(--series-claude)',
      'Gemini Pro': 'var(--series-pro)',
      'GPT Models': 'var(--series-gpt)',
      'Other': 'var(--series-other)'
    };

    function buildSmoothPathForModel(pts, modelName) {
      if (!pts || !pts.length) return '';
      if (pts.length === 1) return `M ${pts[0].x} ${pts[0].yModels[modelName]}`;
      let path = `M ${pts[0].x} ${pts[0].yModels[modelName]}`;
      for (let i = 0; i < pts.length - 1; i++) {
        const p0 = pts[i], p1 = pts[i + 1];
        const cpX = (p0.x + p1.x) / 2;
        path += ` C ${cpX} ${p0.yModels[modelName]}, ${cpX} ${p1.yModels[modelName]}, ${p1.x} ${p1.yModels[modelName]}`;
      }
      return path;
    }

    function renderPoolCol(label, poolCfg, baseColorVar, softColorVar, buf, stateFlags) {
      const tick = getArcTickCoords(buf);
      const { isNotAuth, isRegion, isVerificationRequired, isTokenExpired, oqAvailable, isClaude } = stateFlags;

      if (!poolCfg) {
        return `
          <div class="gauge-pool is-empty">
            <div class="gauge-visual">
              <svg viewBox="0 0 100 62" class="gauge-svg" aria-hidden="true">
                <path class="gauge-track-outer" d="${OUTER_ARC_PATH}" />
                <path class="gauge-track-inner" d="${INNER_ARC_PATH}" />
              </svg>
              <div class="gauge-center">
                <div class="gauge-val val-muted">—</div>
                <div class="gauge-sub">${t('notIncluded')}</div>
              </div>
            </div>
            <div class="pool-meta-line">
              <span class="pool-dot" style="background:var(--text-muted);opacity:0.4"></span>
              <span class="pool-name" style="color:var(--text-muted)">${escAttr(label)}</span>
              <span class="pool-sep">·</span>
              <span class="pool-cd">—</span>
            </div>
          </div>
        `;
      }

      const { has5h, pctWk, wkResetTs, isWkExhausted, pct5h, h5ResetTs, show5hAsDisabled } = poolCfg;
      const wkInt = Math.round(pctWk);
      const h5Int = Math.round(pct5h);
      const isAccountBlocked = isNotAuth || isRegion || isVerificationRequired || isTokenExpired || !oqAvailable;

      let outerPct = 0, innerPct = wkInt, outerDisabled = false, outerColor = baseColorVar, innerColor = softColorVar, showTick = false;
      let outerTrackExhausted = false, innerTrackExhausted = false;
      let centerValHtml = '', centerSubHtml = '', footerCdHtml = '', tooltipRows = '';

      if (isAccountBlocked) {
        outerPct = 0; innerPct = 0; outerDisabled = true;
        const shortText = isVerificationRequired ? t('verifyShort')
          : (isRegion ? t('regionYes')
          : (isTokenExpired ? t('statusExpired')
          : (isNotAuth ? t('statusNotAuth') : t('pendingAuth'))));
        const tone = isVerificationRequired || isRegion ? 'amber' : (isTokenExpired ? 'red' : 'muted');
        centerValHtml = `<span class="val-${tone}">${isVerificationRequired || isRegion || isTokenExpired ? '!' : '—'}</span>`;
        centerSubHtml = `<span class="${tone === 'muted' ? '' : 'text-' + tone}">${escAttr(shortText)}</span>`;
        footerCdHtml = `<span class="pool-cd ${tone === 'muted' ? '' : 'text-' + tone}">${isVerificationRequired ? t('pausedShort') : escAttr(shortText)}</span>`;
        tooltipRows = `<div class="tt-row"><span>${t('statusLbl')}</span><strong>${isVerificationRequired ? 'VALIDATION_REQUIRED' : escAttr(shortText)}</strong></div>`;
      } else if (has5h) {
        showTick = true;
        outerDisabled = show5hAsDisabled;
        outerPct = show5hAsDisabled ? 0 : h5Int;
        const outerExhausted = show5hAsDisabled || outerPct < 1;
        const outerCritical = outerExhausted || outerPct <= buf;
        const outerWarn = !outerCritical && outerPct <= Math.max(20, buf + 8);
        const innerExhausted = isWkExhausted || wkInt < 1;
        const innerCritical = innerExhausted || wkInt <= buf;
        const innerWarn = !innerCritical && wkInt <= 20;
        outerTrackExhausted = outerExhausted;
        innerTrackExhausted = innerExhausted;
        outerColor = poolStrokeColor(outerPct, baseColorVar, buf, show5hAsDisabled);
        innerColor = innerCritical ? 'var(--status-red)' : (innerWarn ? 'var(--status-amber)' : softColorVar);
        const valClass = outerCritical ? 'val-red' : (outerWarn ? 'val-amber' : '');
        const subClass = innerCritical ? 'text-red' : (innerWarn ? 'text-amber' : '');
        centerValHtml = `<span class="${valClass}">${outerPct}<span class="gauge-unit">%</span></span>`;
        centerSubHtml = `<span class="${subClass}">7D ${wkInt}%</span>`;

        const status5hText = show5hAsDisabled ? t('disabledStatus') : `${outerPct}%`;
        if (isWkExhausted && wkResetTs) {
          footerCdHtml = `<strong class="pool-cd text-red countdown-time" data-prefix="7D " data-reset-ts="${wkResetTs}">...</strong>`;
        } else if (show5hAsDisabled) {
          footerCdHtml = `<span class="pool-cd text-red">${t('disabledStatus')}</span>`;
        } else if (h5ResetTs && outerPct < 100) {
          const cdTone = outerCritical ? 'text-red' : (outerWarn ? 'text-amber' : '');
          footerCdHtml = `<strong class="pool-cd ${cdTone} countdown-time" data-reset-ts="${h5ResetTs}">...</strong>`;
        } else if (wkResetTs && wkInt < 100) {
          const cdTone = innerCritical ? 'text-red' : (innerWarn ? 'text-amber' : '');
          footerCdHtml = `<strong class="pool-cd ${cdTone} countdown-time" data-prefix="7D " data-reset-ts="${wkResetTs}">...</strong>`;
        } else {
          footerCdHtml = `<span class="pool-cd">${t('ready100Short')}</span>`;
        }
        tooltipRows = `
          <div class="tt-row"><span>${t('rem5h')}</span><strong>${escAttr(status5hText)}</strong></div>
          <div class="tt-row"><span>${t('reset5h')}</span><strong>${show5hAsDisabled ? t('disabledStatus') : (h5ResetTs && outerPct < 100 ? escAttr(formatExactTime(h5ResetTs)) : t('ready100Short'))}</strong></div>
          <div class="tt-row"><span>${t('rem7d')}</span><strong>${wkInt}%</strong></div>
          <div class="tt-row"><span>${t('reset7d')}</span><strong>${wkResetTs && wkInt < 100 ? escAttr(formatExactTime(wkResetTs)) : t('ready100Short')}</strong></div>
        `;
      } else {
        outerPct = wkInt; innerPct = 0;
        const outerExhausted = isWkExhausted || wkInt < 1;
        const outerCritical = outerExhausted || wkInt <= buf;
        const outerWarn = !outerCritical && wkInt <= 20;
        outerTrackExhausted = outerExhausted;
        outerColor = outerCritical ? 'var(--status-red)' : (outerWarn ? 'var(--status-amber)' : baseColorVar);
        const valClass = outerCritical ? 'val-red' : (outerWarn ? 'val-amber' : '');
        const cdTone = outerCritical ? 'text-red' : (outerWarn ? 'text-amber' : '');
        centerValHtml = `<span class="${valClass}">${wkInt}<span class="gauge-unit">%</span></span>`;
        centerSubHtml = `<span>${t('only7d')}</span>`;
        footerCdHtml = (wkResetTs && wkInt < 100)
          ? `<strong class="pool-cd ${cdTone} countdown-time" data-prefix="7D " data-reset-ts="${wkResetTs}">...</strong>`
          : `<span class="pool-cd">${t('ready100Short')}</span>`;
        tooltipRows = `
          <div class="tt-row"><span>${t('rem7d')}</span><strong>${wkInt}%</strong></div>
          <div class="tt-row"><span>${t('reset7d')}</span><strong>${wkResetTs && wkInt < 100 ? escAttr(formatExactTime(wkResetTs)) : t('ready100Short')}</strong></div>
        `;
      }

      const outerDraw = isAccountBlocked || outerDisabled ? 0 : Math.max(0, Math.min(100, outerPct));
      const innerDraw = isAccountBlocked ? 0 : Math.max(0, Math.min(100, innerPct));
      const outerOffset = OUTER_ARC_LEN - (outerDraw / 100) * OUTER_ARC_LEN;
      const innerOffset = INNER_ARC_LEN - (innerDraw / 100) * INNER_ARC_LEN;
      const tipHtml = `<div class="tt-title">${escAttr(label)}</div>${tooltipRows}`;

      return `
        <div class="gauge-pool"
             onmouseenter='showTooltipHtml(event, ${JSON.stringify(tipHtml)})'
             onmousemove="moveHeatmapTooltip(event)" onmouseleave="hideHeatmapTooltip()">
          <div class="gauge-visual">
            <svg viewBox="0 0 100 62" class="gauge-svg" aria-hidden="true">
              <path class="gauge-track-outer${outerTrackExhausted ? ' is-exhausted' : ''}" d="${OUTER_ARC_PATH}" />
              <path class="arc-outer" d="${OUTER_ARC_PATH}"
                    style="stroke:${outerColor};stroke-dasharray:${OUTER_ARC_LEN.toFixed(2)};stroke-dashoffset:${outerOffset.toFixed(2)};opacity:${outerDraw <= 0 ? 0 : 1};" />
              <path class="gauge-track-inner${innerTrackExhausted ? ' is-exhausted' : ''}" d="${INNER_ARC_PATH}" />
              <path class="arc-inner" d="${INNER_ARC_PATH}"
                    style="stroke:${innerColor};stroke-dasharray:${INNER_ARC_LEN.toFixed(2)};stroke-dashoffset:${innerOffset.toFixed(2)};opacity:${innerDraw <= 0 ? 0 : 1};" />
              ${showTick ? `<line class="arc-buffer-tick" x1="${tick.x1}" y1="${tick.y1}" x2="${tick.x2}" y2="${tick.y2}" />` : ''}
            </svg>
            <div class="gauge-center">
              <div class="gauge-val">${centerValHtml}</div>
              <div class="gauge-sub">${centerSubHtml}</div>
            </div>
          </div>
          <div class="pool-meta-line">
            <span class="pool-dot" style="background:${baseColorVar}"></span>
            <span class="pool-name">${escAttr(label)}</span>
            <span class="pool-sep">·</span>
            ${footerCdHtml}
          </div>
        </div>
      `;
    }

    function initDashboard() {
      updateStaticTexts();
      const accounts = Array.isArray(data.accounts) ? data.accounts : [];
      const totals = data.totals || {};
      const stats5h = totals.stats_5h || {};
      const stats7d = totals.stats_7d || {};
      const statsAll = totals.stats_all || {};
      const cfg = data.config || {};
      const bufPct = cfg.min_buffer_pct !== undefined ? Number(cfg.min_buffer_pct) : 5.0;

      document.documentElement.style.setProperty('--buffer-pct', `${bufPct}%`);
      const genEl = document.getElementById('gen-time');
      if (genEl) genEl.innerText = data.generated_at || '-';

      const boardAccounts = accounts.filter(acc => acc && acc.show_on_dashboard !== false);
      const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.innerText = v; };
      setTxt('total-accounts', boardAccounts.length);
      setTxt('usable-count', totals.usable_accounts || 0);
      setTxt('exhausted-count', totals.exhausted_accounts || 0);
      setTxt('buffer-pct', `${bufPct}%`);
      const autoEl = document.getElementById('auto-relay-stat');
      if (autoEl) {
        const isAuto = cfg.auto_relay !== false;
        autoEl.innerText = isAuto ? t('statusOn') : t('statusOff');
        autoEl.style.color = isAuto ? 'var(--status-green)' : 'var(--status-amber)';
      }
      const activePidsCount = boardAccounts.reduce((sum, a) => sum + (Array.isArray(a.active_pids) ? a.active_pids.length : 0), 0);
      setTxt('active-pids-count', activePidsCount);

      setTxt('total-5h-tokens', formatNumber(stats5h.total_tokens || 0));
      setTxt('total-5h-reqs', formatNumber(stats5h.requests || 0));
      setTxt('total-5h-thinking', formatNumber(stats5h.thinking_tokens || 0));
      setTxt('total-7d-tokens', formatNumber(stats7d.total_tokens || 0));
      setTxt('total-7d-reqs', formatNumber(stats7d.requests || 0));
      setTxt('total-all-tokens', formatNumber(statsAll.total_tokens || 0));
      setTxt('total-all-reqs', formatNumber(statsAll.requests || 0));

      // Render Remote Peers Status Bar (only when remote peers are configured)
      const remotePeers = Array.isArray(data.remote_peers) ? data.remote_peers : [];
      const peersBar = document.getElementById('remote-peers-bar');
      if (peersBar) {
        if (remotePeers.length > 0) {
          peersBar.style.display = 'flex';
          let pillsHtml = `<div class="peers-left"><span class="peers-label">${t('remoteHostsLabel')}</span>`;
          pillsHtml += `<span class="peer-pill online"><span class="dot-inline dot-green"></span><strong class="mono">${t('localHostLabel')}</strong></span>`;
          remotePeers.forEach(p => {
            const isOnline = p.status === 'online';
            const cls = isOnline ? 'online' : 'offline';
            const srcParts = (p.sources || []).map(s => `${s.kind === 'desktop' ? 'Desktop' : (s.kind === 'ide' ? 'IDE' : (s.kind === 'cli' ? 'CLI' : s.label))} ${s.conversation_count || 0}`);
            const srcText = srcParts.length ? ` · ${srcParts.join(' / ')}` : '';
            const syncLabel = isOnline
              ? `${t('peerOnline')}${p.last_sync_at ? ' · ' + p.last_sync_at.slice(11, 16) : ''}`
              : (p.last_sync_at ? `${t('peerOfflineCached')} ${p.last_sync_at.slice(5, 16)}` : t('peerOfflineNoData'));
            const titleAttr = p.error ? ` title="${escAttr(p.error)}"` : '';
            pillsHtml += `<span class="peer-pill ${cls}"${titleAttr}><span class="dot-inline ${isOnline ? 'dot-green' : 'dot-muted'}"></span><strong class="mono">${escAttr(p.label || p.id)}</strong><span class="peer-meta">${escAttr(syncLabel)}${escAttr(srcText)}</span></span>`;
          });
          pillsHtml += `<span class="section-sub" style="margin-left:4px;">${t('legendArcs')} <strong class="mono" style="color:var(--text-primary)" id="tick-legend-pct">${bufPct}%</strong></span></div>`;
          pillsHtml += `<button class="btn btn-sm" id="btn-sync-peers" type="button" onclick="syncRemotePeers()">${t('syncPeersBtn')}</button>`;
          peersBar.innerHTML = pillsHtml;
        } else {
          peersBar.style.display = 'none';
          peersBar.innerHTML = '';
        }
      }

      // Render Accounts Grid (Concentric Dual Semi-Arcs)
      const container = document.getElementById('accounts-container');
      if (container) {
        container.innerHTML = '';
        boardAccounts.forEach(acc => {
          const usability = acc.usability || {};
          const subObj = acc.subscription || {};
          const oq = acc.official_quota || {};
          const gGroup = (oq.groups && oq.groups.gemini) ? oq.groups.gemini : null;
          const cGroup = (oq.groups && oq.groups.claude_gpt) ? oq.groups.claude_gpt : null;
          const aGroup = (oq.groups && oq.groups.argon) ? oq.groups.argon : null;

          const g5h = gGroup && gGroup.buckets ? gGroup.buckets['gemini-5h'] : null;
          const gWk = gGroup && gGroup.buckets ? gGroup.buckets['gemini-weekly'] : null;
          const cWk = cGroup && cGroup.buckets ? cGroup.buckets['3p-weekly'] : null;
          const c5h = cGroup && cGroup.buckets ? cGroup.buckets['3p-5h'] : null;

          const isNotAuth = !acc.auth || !acc.auth.is_valid || usability.code === 'NOT_AUTH';
          const isRegion = usability.code === 'REGION_PENDING';
          const isVerificationRequired = usability.code === 'VERIFICATION_REQUIRED';
          const isTokenExpired = usability.code === 'TOKEN_EXPIRED';

          const hasArgonGroup = !!aGroup;
          let argonWeeklyPct = null;
          if (hasArgonGroup) {
            const aBuckets = aGroup.buckets || {};
            const aWk = aBuckets['gemini-argon-wtu-weekly']
              || Object.values(aBuckets).find(b => b && (String(b.window || '').toLowerCase() === 'weekly' || String(b.bucketId || '').toLowerCase().includes('weekly')))
              || null;
            if (aWk && aWk.remainingPct !== undefined) argonWeeklyPct = Math.round(aWk.remainingPct);
          }

          const hasGemini5h = !gGroup || !!g5h;
          const includeClaudeFallback = !!cGroup || (!gGroup && subObj.tier !== 'FREE');

          // Gemini pool values
          const pctWk = isNotAuth ? 0 : (gWk && gWk.remainingPct !== undefined ? gWk.remainingPct : 100);
          const pctWkInt = Math.round(pctWk);
          const isWklyNearZero = !!(gWk && gWk.remainingPct < 1);
          const isExhausted = usability.code === 'WEEKLY_EXHAUSTED' || isWklyNearZero;
          const is5hDisabled = !!(g5h && g5h.disabled);
          const pct5h = isNotAuth ? 0 : (g5h && g5h.remainingPct !== undefined ? g5h.remainingPct : 100);
          const pct5hInt = Math.round(pct5h);
          const show5hAsDisabled = is5hDisabled || isWklyNearZero;

          // Claude & GPT (Other) pool values
          const isClaudeWkExhausted = cWk && cWk.remainingPct < 1;
          const isClaude5hDisabled = c5h && c5h.disabled;
          const showClaude5hAsDisabled = isClaude5hDisabled || isClaudeWkExhausted;
          let fillClaude5hClass = 'fill-green';
          if (showClaude5hAsDisabled) {
            fillClaude5hClass = 'fill-red';
          }
          const pctClaudeWk = isNotAuth ? 0 : (cWk && cWk.remainingPct !== undefined ? cWk.remainingPct : 100);
          const pctClaude5h = isNotAuth ? 0 : (c5h && c5h.remainingPct !== undefined ? c5h.remainingPct : 100);
          const claude5hStatusText = showClaude5hAsDisabled ? t('disabledStatus') : `${Math.round(pctClaude5h)}%`;

          const tokenExpInfo = (acc.token_expiry || (acc.auth || {}).expiry_info) || {};
          const isTokenExpiringSoon = tokenExpInfo.state === 'expiring_soon';
          const isAnomalyState = (usability.code && usability.code !== 'READY') || pctWkInt < 20 || (hasGemini5h && pct5hInt < 20) || isTokenExpiringSoon || isExhausted;

          let statusLabel = usability.label || t('statusReady');
          let badgeClass = 'status-ready';
          let statusTitle = usability.reason || '';
          if (usability.code === 'NOT_AUTH') { statusLabel = t('statusNotAuth'); badgeClass = 'status-exhausted'; }
          else if (usability.code === 'REGION_PENDING') { statusLabel = t('statusRegion'); badgeClass = 'status-warning'; }
          else if (isVerificationRequired) { statusLabel = t('statusVerification'); badgeClass = 'status-warning'; }
          else if (isTokenExpired) { statusLabel = t('statusExpired'); badgeClass = 'status-exhausted'; }
          else if (isExhausted) {
            statusLabel = (isWklyNearZero && isClaudeWkExhausted) ? t('statusExhaustedBoth') : t('statusExhaustedGemini');
            badgeClass = 'status-exhausted';
          } else if (usability.code === 'CLAUDE_EXHAUSTED') { statusLabel = t('statusClaudeEx'); badgeClass = 'status-warning'; }
          else if (usability.code === 'COOLDOWN_5H') {
            statusLabel = show5hAsDisabled ? t('disabledStatus') : t('statusCooldown');
            if (!show5hAsDisabled && !statusTitle) statusTitle = `${t('statusCooldown')} (${pct5hInt}%)`;
            badgeClass = 'status-warning';
          } else if (isTokenExpiringSoon) {
            statusLabel = `${t('statusExpiringSoon')} (${tokenExpInfo.days_remaining}d)`;
            badgeClass = 'status-warning';
          } else if (pctWkInt <= 10 || (hasGemini5h && pct5hInt <= 10)) {
            statusLabel = t('statusLowQuota');
            statusTitle = hasGemini5h ? `${t('statusReady')} (7D:${pctWkInt}% 5H:${pct5hInt}%)` : `${t('statusReady')} (7D:${pctWkInt}%)`;
            badgeClass = 'status-exhausted';
          } else if (usability.code === 'LOW_WEEKLY' || pctWkInt <= 25 || (hasGemini5h && pct5hInt <= 25)) {
            statusLabel = t('statusLowQuota');
            statusTitle = hasGemini5h ? `${t('statusReady')} (7D:${pctWkInt}% 5H:${pct5hInt}%)` : `${t('statusReady')} (7D:${pctWkInt}%)`;
            badgeClass = 'status-warning';
          }
          if (!statusTitle) statusTitle = statusLabel;

          const stateFlags = { isNotAuth, isRegion, isVerificationRequired, isTokenExpired, oqAvailable: !!oq.available };
          const geminiPoolCfg = {
            has5h: hasGemini5h,
            pctWk: pctWk,
            wkResetTs: gWk ? gWk.resetTs : 0,
            isWkExhausted: isWklyNearZero,
            pct5h: pct5h,
            h5ResetTs: g5h ? g5h.resetTs : 0,
            show5hAsDisabled: show5hAsDisabled,
          };
          const otherPoolCfg = includeClaudeFallback ? {
            has5h: !cGroup || !!c5h,
            pctWk: pctClaudeWk,
            wkResetTs: cWk ? cWk.resetTs : 0,
            isWkExhausted: !!isClaudeWkExhausted,
            pct5h: pctClaude5h,
            h5ResetTs: c5h ? c5h.resetTs : 0,
            show5hAsDisabled: !!showClaude5hAsDisabled,
          } : null;

          const geminiHtml = renderPoolCol('Gemini', geminiPoolCfg, 'var(--pool-gemini)', 'var(--pool-gemini-soft)', bufPct, Object.assign({}, stateFlags, { isClaude: false }));
          const otherHtml = renderPoolCol('Other', otherPoolCfg, 'var(--pool-other)', 'var(--pool-other-soft)', bufPct, Object.assign({}, stateFlags, { isClaude: true }));

          const dailyEntries = Object.entries(acc.daily_stats || {});
          const maxDaily = Math.max(...dailyEntries.map(([, d]) => (d && d.total_tokens) || 0), 1000);
          const miniBars = dailyEntries.slice(-7).map(([dStr, dStat], idx, arr) => {
            const tok = (dStat && dStat.total_tokens) || 0;
            const req = (dStat && dStat.requests) || 0;
            const hPct = Math.max(8, Math.round((tok / maxDaily) * 100));
            const tip = `<div class="tt-title">${escAttr(dStr)}</div><div class="tt-row"><span>Tokens</span><strong>${formatNumber(tok)}</strong></div><div class="tt-row"><span>${t('thRequests')}</span><strong>${req}</strong></div>`;
            return `<div class="spark-mini-col ${idx === arr.length - 1 ? 'today' : ''}" onmouseenter='showTooltipHtml(event, ${JSON.stringify(tip)})' onmousemove="moveHeatmapTooltip(event)" onmouseleave="hideHeatmapTooltip()"><div class="spark-mini-bar" style="height:${hPct}%"></div></div>`;
          }).join('');

          // Relay eligibility for this source card
          let canInitiateRelay = true;
          let relayDisabledReason = '';
          if (!acc.auth || !acc.auth.is_valid) {
            canInitiateRelay = false;
            relayDisabledReason = t('relayDisabledNotAuth');
          } else if (usability.code === 'TOKEN_EXPIRED') {
            canInitiateRelay = false;
            relayDisabledReason = t('relayDisabledExpired');
          } else if (usability.code === 'REGION_PENDING') {
            canInitiateRelay = false;
            relayDisabledReason = t('relayDisabledRegion');
          } else if (isVerificationRequired) {
            canInitiateRelay = false;
            relayDisabledReason = t('relayDisabledVerification');
          } else if (!acc.active_pids || acc.active_pids.length === 0) {
            canInitiateRelay = false;
            relayDisabledReason = t('relayDisabledIdle');
          } else if ((!acc.active_sessions || !acc.active_sessions.some(s => s && s.conversation_id)) && (!acc.conversations || acc.conversations.length === 0)) {
            canInitiateRelay = false;
            relayDisabledReason = t('relayDisabledNoConvo');
          }

          const pids = Array.isArray(acc.active_pids) ? acc.active_pids : [];
          const pidText = pids.length === 0 ? t('pidIdle') : (pids.length > 1 ? `${t('pidRunning')} (${pids.length})` : `${t('pidSingle')} ${pids[0]}`);
          const acc5h = acc.stats_5h || {};
          const acc7d = acc.stats_7d || {};
          const accAll = acc.stats_all || {};
          const isUltraAcc = (subObj.tier === 'ULTRA');
          const dispEmail = formatEmail(acc.email);
          const emailTip = emailMasked ? `${dispEmail} (${t('emailMaskedTip')})` : (acc.email || '');
          const rightStatChip = (hasArgonGroup && argonWeeklyPct !== null)
            ? `<span class="argon-chip" title="Pro Argon 7D">Argon ${argonWeeklyPct}%</span>`
            : `<span>${t('statAllShort')} <strong>${formatCompact(accAll.total_tokens || 0)}</strong></span>`;

          const cardCls = `account-card glass-surface glass-sheen-card ${isExhausted ? 'card-exhausted state-exhausted' : (isUltraAcc ? 'card-ultra' : (badgeClass === 'status-warning' && isAnomalyState ? 'state-warning' : ''))}`;
          const card = document.createElement('article');
          card.className = cardCls;
          card.setAttribute('data-claude-5h-class', fillClaude5hClass);
          card.setAttribute('data-claude-5h-status', claude5hStatusText);
          card.innerHTML = `
            <div class="acc-head">
              <div class="acc-identity">
                <div class="acc-index">${escAttr(acc.id)}</div>
                <div class="acc-name-wrap">
                  <div class="acc-name-line">
                    <span class="acc-name">${escAttr(acc.name)}</span>
                    ${renderTierBadge(subObj)}
                  </div>
                  <div class="acc-email" title="${escAttr(emailTip)}">${escAttr(dispEmail)}</div>
                </div>
              </div>
              ${isAnomalyState ? `<span class="status-tag ${badgeClass}" title="${escAttr(statusTitle)}">${escAttr(statusLabel)}</span>` : ''}
            </div>
            <div class="dual-gauges">${geminiHtml}${otherHtml}</div>
            <div class="acc-stats-strip">
              <span>5H <strong>${formatCompact(acc5h.total_tokens || 0)}</strong>/${acc5h.requests || 0}</span>
              <span>7D <strong>${formatCompact(acc7d.total_tokens || 0)}</strong>/${acc7d.requests || 0}</span>
              ${rightStatChip}
            </div>
            ${usability.code === 'COOLDOWN_5H' ? `
            <div class="cooldown-strip">
              <span>${t('relayCooldownHint')}</span>
              ${canInitiateRelay
                ? `<button class="btn-relay-quick" type="button" onclick="openAccountRelay('${escAttr(acc.name)}')">${t('btnRelay')}</button>`
                : `<button class="btn-relay-quick disabled" type="button" disabled title="${escAttr(relayDisabledReason)}">${t('btnRelay')}</button>`}
            </div>` : ''}
            <div class="acc-foot">
              <div class="acc-runtime" title="${pids.length ? 'PID: ' + pids.join(', ') : t('pidIdle')}">
                <span class="dot-inline ${pids.length ? 'dot-green' : 'dot-muted'}"></span>
                <span class="alias-code" title="${t('aliasTitle')}agy-${escAttr(acc.id)} / agy-${escAttr(acc.name)}">agy-${escAttr(acc.id)}</span>
                ${pids.length > 0 ? `<span style="font-size:9.5px;color:var(--status-green)">${escAttr(pidText)}</span>` : ''}
              </div>
              <div class="inline-spark" title="7D ${formatNumber(acc7d.total_tokens || 0)} Tokens">
                <div class="spark-bars-mini">${miniBars}</div>
                <span class="spark-total">${formatCompact(acc7d.total_tokens || 0)}</span>
              </div>
              <button class="btn btn-sm btn-relay-compact ${canInitiateRelay ? '' : 'disabled'}" type="button"
                      ${canInitiateRelay ? `onclick="openAccountRelay('${escAttr(acc.name)}')" title="${escAttr(t('accountRelayTip'))}"` : `disabled title="${escAttr(relayDisabledReason)}"`}>
                <span>${t('btnRelayAccount')}</span>
              </button>
            </div>
          `;
          container.appendChild(card);
        });
        bindGlassSheen();
      }

      // Setup Combined Activity Slider Tabs (Heatmap + Trend Chart)
      const heatmapTabs = document.getElementById('heatmap-tabs');
      if (heatmapTabs) {
        const allLabel = remotePeers.length > 0 ? t('allHostsCombined') : t('allCombined');
        let html = `<span class="glass-thumb" aria-hidden="true"></span>`;
        html += `<button class="seg-opt" type="button" id="btn-tab-all" data-value="all" data-tab-key="all">${escAttr(allLabel)}</button>`;
        if (remotePeers.length > 0) {
          html += `<button class="seg-opt" type="button" data-value="local" data-tab-key="local">${escAttr(t('localHostOnly'))}</button>`;
          remotePeers.forEach(p => {
            const key = `peer:${p.id}`;
            html += `<button class="seg-opt" type="button" data-value="${escAttr(key)}" data-tab-key="${escAttr(key)}">${escAttr(p.label || p.id)}</button>`;
          });
        }
        boardAccounts.forEach(acc => {
          html += `<button class="seg-opt" type="button" data-value="${escAttr(acc.name)}" data-tab-key="${escAttr(acc.name)}">${escAttr(acc.name)}</button>`;
        });
        heatmapTabs.innerHTML = html;
        const existing = sliderRegistry.get('heatmap-tabs');
        if (existing) { existing.resetInit(); existing.syncToValue(currentAccount, true); }
        else createSpringSlider(heatmapTabs, val => switchAccountView(val))?.syncToValue(currentAccount, true);
      }

      // Setup Table Account Filter Slider Tabs
      const tabsContainer = document.getElementById('account-tabs');
      if (tabsContainer) {
        let html = `<span class="glass-thumb" aria-hidden="true"></span>`;
        html += `<button class="seg-opt" type="button" id="btn-tab-table-all" data-value="all">${escAttr(t('allAccTab'))}</button>`;
        boardAccounts.forEach(acc => {
          html += `<button class="seg-opt" type="button" data-value="${escAttr(acc.name)}">${escAttr(acc.name)}</button>`;
        });
        tabsContainer.innerHTML = html;
        const existing = sliderRegistry.get('account-tabs');
        if (existing) { existing.resetInit(); existing.syncToValue(currentTableAccount, true); }
        else createSpringSlider(tabsContainer, val => filterTable(val))?.syncToValue(currentTableAccount, true);
      }

      renderHeatmap(currentAccount, currentHeatmapRange);
      renderTrendChart(currentAccount, currentTrendRange, morphState.liveYs.length === 0);
      renderTable(currentTableAccount || 'all');
      renderAccountAdmin();
      syncAllSlidersInstant();
    }

    // =========================================
    // Activity Source Resolver & Heatmap
    // =========================================
    function resolveActivitySource(accountName) {
      const todayDate = data.today_date || new Date().toISOString().slice(0, 10);
      const totals = data.totals || {};
      const accounts = Array.isArray(data.accounts) ? data.accounts : [];
      const remotePeers = Array.isArray(data.remote_peers) ? data.remote_peers : [];
      let sourceCalendar = {};
      let sourceTodayHourly = {};
      let todayStat = { total_tokens: 0, requests: 0 };

      if (accountName === 'all') {
        sourceCalendar = data.totals_calendar || {};
        sourceTodayHourly = data.totals_today_hourly || {};
        todayStat = totals.today ? totals.today : (sourceCalendar[todayDate] || todayStat);
      } else if (accountName === 'local') {
        sourceCalendar = data.local_totals_calendar || data.totals_calendar || {};
        sourceTodayHourly = data.local_totals_today_hourly || data.totals_today_hourly || {};
        todayStat = (data.local_totals && data.local_totals.today) ? data.local_totals.today : (sourceCalendar[todayDate] || todayStat);
      } else if (String(accountName || '').startsWith('peer:')) {
        const pid = String(accountName).slice(5);
        const peer = remotePeers.find(p => p.id === pid);
        sourceCalendar = peer ? (peer.calendar_stats || {}) : {};
        sourceTodayHourly = peer ? (peer.today_hourly || {}) : {};
        todayStat = (peer && peer.today_stats) ? peer.today_stats : (sourceCalendar[todayDate] || todayStat);
      } else {
        const acc = accounts.find(a => a.name === accountName);
        sourceCalendar = acc ? (acc.calendar_stats || {}) : {};
        sourceTodayHourly = acc ? (acc.today_hourly || {}) : {};
        todayStat = (acc && acc.today_stats) ? acc.today_stats : (sourceCalendar[todayDate] || todayStat);
      }
      return { sourceCalendar, sourceTodayHourly, todayStat, todayDate };
    }

    function switchAccountView(accountName) {
      currentAccount = accountName || 'all';
      sliderRegistry.get('heatmap-tabs')?.syncToValue(currentAccount);
      renderHeatmap(currentAccount, currentHeatmapRange);
      renderTrendChart(currentAccount, currentTrendRange);
    }

    function setHeatmapRange(rangeKey, clickedBtn) {
      if (currentHeatmapRange === rangeKey && clickedBtn) return;
      currentHeatmapRange = rangeKey;
      sliderRegistry.get('heatmap-range-selector')?.syncToValue(rangeKey);
      renderHeatmap(currentAccount, rangeKey);
    }

    function setTrendDimension(dim, clickedBtn) {
      if (currentTrendDimension === dim && clickedBtn) return;
      currentTrendDimension = dim;
      sliderRegistry.get('dimension-selector')?.syncToValue(dim);
      renderTrendChart(currentAccount, currentTrendRange);
    }

    function setTrendScale(scale, clickedBtn) {
      if (currentTrendScale === scale && clickedBtn) return;
      currentTrendScale = scale;
      sliderRegistry.get('scale-selector')?.syncToValue(scale);
      renderTrendChart(currentAccount, currentTrendRange);
    }

    function setTrendRange(rangeKey, clickedBtn) {
      if (currentTrendRange === rangeKey && clickedBtn) return;
      currentTrendRange = rangeKey;
      sliderRegistry.get('trend-range-selector')?.syncToValue(rangeKey);
      renderTrendChart(currentAccount, rangeKey);
    }

    function renderHeatmap(accountName, rangeKey) {
      if (!rangeKey) rangeKey = currentHeatmapRange;
      const { sourceCalendar, todayStat, todayDate } = resolveActivitySource(accountName);
      const gridContainer = document.getElementById('heatmap-grid-container');
      const summaryContainer = document.getElementById('heatmap-summary-chips');
      const allDays = Object.values(sourceCalendar || {});
      if (!allDays.length) {
        if (gridContainer) gridContainer.innerHTML = `<span class="section-sub">${t('noRecords')}</span>`;
        if (summaryContainer) summaryContainer.innerHTML = '';
        return;
      }

      const firstDate = new Date(allDays[0].date);
      const firstDow = (firstDate.getUTCDay() + 6) % 7;
      let currentWeek = new Array(firstDow).fill(null);
      const allWeeks = [];
      allDays.forEach(d => {
        currentWeek.push(d);
        if (currentWeek.length === 7) { allWeeks.push(currentWeek); currentWeek = []; }
      });
      if (currentWeek.length > 0) {
        while (currentWeek.length < 7) currentWeek.push(null);
        allWeeks.push(currentWeek);
      }

      let weeks = allWeeks;
      if (rangeKey === 'current') weeks = allWeeks.slice(-1);
      else if (rangeKey === '4w') weeks = allWeeks.slice(-4);

      const displayedDays = weeks.flat().filter(d => d !== null);
      const activeDays = displayedDays.filter(d => (d.total_tokens || 0) > 0);
      const totalTokens = displayedDays.reduce((s, d) => s + (d.total_tokens || 0), 0);
      const maxDay = displayedDays.reduce((prev, curr) => ((curr.total_tokens || 0) > (prev.total_tokens || 0) ? curr : prev), { total_tokens: 0, date: '-' });

      const nonZeroVals = activeDays.map(d => d.total_tokens).sort((a, b) => a - b);
      const maxTok = nonZeroVals.length ? nonZeroVals[nonZeroVals.length - 1] : 0;
      let q1, q2, q3;
      if (nonZeroVals.length >= 4) {
        q1 = nonZeroVals[Math.floor(nonZeroVals.length * 0.25)];
        q2 = nonZeroVals[Math.floor(nonZeroVals.length * 0.5)];
        q3 = nonZeroVals[Math.floor(nonZeroVals.length * 0.75)];
      } else if (maxTok > 0) {
        q1 = Math.round(maxTok * 0.15); q2 = Math.round(maxTok * 0.40); q3 = Math.round(maxTok * 0.75);
      } else { q1 = 10000; q2 = 50000; q3 = 200000; }

      const getLevel = tok => (!tok || tok <= 0) ? 0 : (tok <= q1 ? 1 : (tok <= q2 ? 2 : (tok <= q3 ? 3 : 4)));

      if (gridContainer) {
        const labelsHtml = `<div class="heatmap-day-labels">${t('dayLabels').map(l => `<span>${l}</span>`).join('')}</div>`;
        const weeksHtml = weeks.map(week => `<div class="heatmap-col">${week.map(day => {
          if (!day) return `<div class="hm-cell" style="opacity:0.2;pointer-events:none"></div>`;
          const isToday = day.date === todayDate;
          const lvl = getLevel(day.total_tokens);
          return `<div class="hm-cell ${lvl > 0 ? 'lvl-' + lvl : ''} ${isToday ? 'is-today' : ''}"
            data-date="${escAttr(day.date)}"
            data-tokens="${day.total_tokens || 0}"
            data-prompt="${day.prompt_tokens || 0}"
            data-cached="${day.cached_tokens || 0}"
            data-candidate="${day.candidate_tokens || 0}"
            data-thinking="${day.thinking_tokens || 0}"
            data-output="${day.output_tokens || 0}"
            data-reqs="${day.requests || 0}"
            data-models="${encodeURIComponent(JSON.stringify(day.models || {}))}"
            data-istoday="${isToday ? '1' : '0'}"
            onmouseenter="showHeatmapTooltip(event, this)"
            onmousemove="moveHeatmapTooltip(event)"
            onmouseleave="hideHeatmapTooltip()"></div>`;
        }).join('')}</div>`).join('');
        gridContainer.innerHTML = `${labelsHtml}<div class="heatmap-weeks">${weeksHtml}</div>`;
      }

      if (summaryContainer) {
        summaryContainer.innerHTML = `
          <span class="metric-inline metric-highlight">${t('todayUsage')} <strong>${formatNumber(todayStat.total_tokens || 0)}</strong> <span style="color:var(--text-muted)">(${todayStat.requests || 0}${t('unitTimes')})</span></span>
          <span class="metric-inline">${t('activeDays')} <strong>${activeDays.length}/${displayedDays.length} ${t('unitDays')}</strong></span>
          <span class="metric-inline">${t('rangeTotal')} <strong>${formatCompact(totalTokens)}</strong></span>
          <span class="metric-inline">${t('peakDay')} <strong>${formatCompact(maxDay.total_tokens || 0)}</strong> <span class="mono" style="color:var(--text-muted)">(${escAttr(maxDay.date)})</span></span>
        `;
      }
    }

    function showHeatmapTooltip(event, el) {
      const d = el.getAttribute('data-date') || '';
      const hourKey = el.getAttribute('data-hour') || '';
      const isHourly = Boolean(hourKey);
      const isToday = el.getAttribute('data-istoday') === '1';
      const headerText = isHourly ? `${d}–${hourKey.slice(0, 2)}:59` : d;
      const subLabel = isHourly ? t('nowSubLabel') : t('todaySubLabel');
      const dateHeader = isToday ? `${escAttr(headerText)} <span style="color:var(--accent)">(${subLabel})</span>` : escAttr(headerText);

      const tok = parseInt(el.getAttribute('data-tokens') || '0', 10);
      const req = parseInt(el.getAttribute('data-reqs') || '0', 10);
      const prompt = parseInt(el.getAttribute('data-prompt') || '0', 10);
      const cached = parseInt(el.getAttribute('data-cached') || '0', 10);
      const candidate = parseInt(el.getAttribute('data-candidate') || '0', 10);
      const think = parseInt(el.getAttribute('data-thinking') || '0', 10);
      const out = parseInt(el.getAttribute('data-output') || '0', 10);

      let modelsData = null;
      try {
        const rawM = el.getAttribute('data-models');
        if (rawM) modelsData = JSON.parse(decodeURIComponent(rawM));
      } catch (_) {}

      let modelsHtml = '';
      if (modelsData) {
        const mEntries = Object.entries(modelsData).filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1]);
        if (mEntries.length) {
          modelsHtml = `<div class="tt-section"><div class="tt-section-label">${t('modelDist')}</div>` +
            mEntries.map(([mName, mVal]) => {
              const col = MODEL_COLORS[mName] || 'var(--series-other)';
              const mPct = tok > 0 ? Math.round((mVal / tok) * 100) : 0;
              return `<div class="tt-row"><span style="display:inline-flex;align-items:center;gap:4px;"><span class="legend-dot" style="background:${col}"></span>${escAttr(mName)}</span><strong>${formatNumber(mVal)} <span style="color:var(--text-muted);font-weight:400">(${mPct}%)</span></strong></div>`;
            }).join('') + `</div>`;
        }
      }

      let hostsHtml = '';
      if (currentAccount === 'all' && Array.isArray(data.remote_peers) && data.remote_peers.length > 0 && tok > 0) {
        const hostRows = [];
        const localDay = isHourly
          ? ((data.local_totals_today_hourly && data.local_totals_today_hourly[hourKey]) || null)
          : ((data.local_totals_calendar && data.local_totals_calendar[d]) || null);
        if (localDay && localDay.total_tokens > 0) hostRows.push([t('localHostLabel'), localDay.total_tokens, 'var(--pool-gemini)']);
        data.remote_peers.forEach(p => {
          const pDay = isHourly
            ? ((p.today_hourly && p.today_hourly[hourKey]) || null)
            : ((p.calendar_stats && p.calendar_stats[d]) || null);
          if (pDay && pDay.total_tokens > 0) hostRows.push([p.label || p.id, pDay.total_tokens, 'var(--status-green)']);
        });
        if (hostRows.length) {
          hostsHtml = `<div class="tt-section"><div class="tt-section-label">${t('hostDist')}</div>` +
            hostRows.map(([hName, hVal, hCol]) => {
              const hPct = tok > 0 ? Math.round((hVal / tok) * 100) : 0;
              return `<div class="tt-row"><span style="display:inline-flex;align-items:center;gap:4px;"><span class="legend-dot" style="background:${hCol}"></span>${escAttr(hName)}</span><strong>${formatNumber(hVal)} (${hPct}%)</strong></div>`;
            }).join('') + `</div>`;
        }
      }

      const html = `
        <div class="tt-title">${dateHeader}</div>
        <div class="tt-row"><span>${t('thTotal')}</span><strong>${formatNumber(tok)}</strong></div>
        <div class="tt-row"><span>${t('thRequests')}</span><strong>${req}</strong></div>
        <div class="tt-row"><span>${t('thPrompt')}</span><strong>${formatNumber(prompt)}</strong></div>
        <div class="tt-row"><span>${t('thCached')}</span><strong style="color:var(--series-cached)">${formatNumber(cached)}</strong></div>
        <div class="tt-row"><span>${t('thOutput')}</span><strong>${formatNumber(candidate || (think + out))}</strong></div>
        <div class="tt-row" style="padding-left:8px;"><span>${t('thThinking')}</span><strong style="color:var(--series-thinking)">${formatNumber(think)}</strong></div>
        <div class="tt-row" style="padding-left:8px;"><span>${t('pureOutLbl')}</span><strong>${formatNumber(out)}</strong></div>
        ${hostsHtml}${modelsHtml}
      `;
      showTooltipHtml(event, html);
    }

    // =========================================
    // Persistent Morphing Monotone Spline Chart
    // =========================================
    const CHART_SAMPLES = 48, SVG_W = 560, SVG_H = 146, PAD_L = 44, PAD_R = 12, PAD_T = 10, PAD_B = 22;
    const PLOT_W = SVG_W - PAD_L - PAD_R, PLOT_H = SVG_H - PAD_T - PAD_B, BASE_Y = PAD_T + PLOT_H;
    const SAMPLE_XS = Array.from({ length: CHART_SAMPLES }, (_, i) => PAD_L + (i / (CHART_SAMPLES - 1)) * PLOT_W);
    const MAX_SERIES_POOL = 10;
    let morphState = { rafId: 0, liveYs: [], rawDays: [], seriesDefs: [], yMax: 1000, isHourly: false };

    function resampleArray(arr, targetCount) {
      if (!arr.length) return new Array(targetCount).fill(0);
      if (arr.length === 1) return new Array(targetCount).fill(arr[0]);
      const out = [];
      for (let i = 0; i < targetCount; i++) {
        const pos = (i / (targetCount - 1)) * (arr.length - 1);
        const lo = Math.floor(pos), hi = Math.min(arr.length - 1, lo + 1);
        out.push(arr[lo] + (arr[hi] - arr[lo]) * (pos - lo));
      }
      return out;
    }

    function monotoneSplinePath(xs, ys) {
      const n = xs.length;
      if (n < 2) return '';
      const dx = [], dy = [], m = [], c = new Array(n).fill(0);
      for (let i = 0; i < n - 1; i++) { dx.push(xs[i + 1] - xs[i]); dy.push(ys[i + 1] - ys[i]); m.push(dx[i] === 0 ? 0 : dy[i] / dx[i]); }
      c[0] = m[0]; c[n - 1] = m[n - 2];
      for (let i = 1; i < n - 1; i++) c[i] = (m[i - 1] * m[i] <= 0) ? 0 : (m[i - 1] + m[i]) / 2;
      for (let i = 0; i < n - 1; i++) {
        if (Math.abs(m[i]) < 1e-6) { c[i] = 0; c[i + 1] = 0; }
        else { const a = c[i] / m[i], b = c[i + 1] / m[i], s = a * a + b * b; if (s > 9) { const k = 3 / Math.sqrt(s); c[i] = k * a * m[i]; c[i + 1] = k * b * m[i]; } }
      }
      let d = `M ${xs[0].toFixed(2)} ${ys[0].toFixed(2)}`;
      for (let i = 0; i < n - 1; i++) {
        const h = dx[i] / 3;
        d += ` C ${(xs[i] + h).toFixed(2)} ${(ys[i] + c[i] * h).toFixed(2)}, ${(xs[i + 1] - h).toFixed(2)} ${(ys[i + 1] - c[i + 1] * h).toFixed(2)}, ${xs[i + 1].toFixed(2)} ${ys[i + 1].toFixed(2)}`;
      }
      return d;
    }

    function valueToY(v, yMax) {
      if (!v || v <= 0) return BASE_Y;
      const ratio = currentTrendScale === 'log'
        ? Math.log10(Math.max(1, v)) / Math.log10(Math.max(10, yMax))
        : v / yMax;
      return BASE_Y - Math.max(0, Math.min(1, ratio)) * PLOT_H;
    }

    function formatYLabel(num) {
      if (num >= 1000000) return (num / 1000000).toFixed(1) + 'M';
      if (num >= 1000) return (num / 1000).toFixed(0) + 'k';
      return String(Math.round(num));
    }

    function renderTrendChart(accountName, rangeKey, instant = false) {
      const { sourceCalendar, sourceTodayHourly, todayStat, todayDate } = resolveActivitySource(accountName);
      const isHourly = (rangeKey === 'today');
      const rawCurrentHour = (typeof data.current_hour === 'number') ? data.current_hour : new Date().getHours();
      const currentHour = Math.max(0, Math.min(23, rawCurrentHour));

      let chartDays = [];
      if (isHourly) {
        const allHours = [];
        let lastNonZeroHour = 0;
        for (let h = 0; h < 24; h++) {
          const hKey = String(h).padStart(2, '0') + ':00';
          const bucket = (sourceTodayHourly && sourceTodayHourly[hKey]) ? sourceTodayHourly[hKey] : {
            date: `${todayDate} ${hKey}`, hour: hKey, requests: 0, prompt_tokens: 0,
            candidate_tokens: 0, cached_tokens: 0, thinking_tokens: 0, output_tokens: 0,
            total_tokens: 0, models: {},
          };
          const normalized = Object.assign({ date: `${todayDate} ${hKey}`, hour: hKey }, bucket);
          if ((normalized.total_tokens || 0) > 0) lastNonZeroHour = h;
          allHours.push(normalized);
        }
        const endHour = Math.max(currentHour, lastNonZeroHour);
        chartDays = allHours.slice(0, endHour + 1);
      } else {
        const allDays = Object.values(sourceCalendar || {});
        if (!allDays.length) {
          const grid = document.getElementById('trend-grid-layer');
          const seriesLayer = document.getElementById('trend-series-layer');
          const area = document.getElementById('trend-area-path');
          if (grid) grid.innerHTML = '';
          if (seriesLayer) Array.from(seriesLayer.children).forEach(p => p.setAttribute('opacity', '0'));
          if (area) area.setAttribute('opacity', '0');
          morphState.rawDays = [];
          return;
        }
        chartDays = allDays;
        if (rangeKey === '7d') chartDays = allDays.slice(-7);
        else if (rangeKey === '14d') chartDays = allDays.slice(-14);
        else if (rangeKey === 'sep') {
          const sepDays = allDays.filter(d => d.date >= '2026-09-01');
          chartDays = sepDays.length ? sepDays : allDays;
        }
      }
      if (!chartDays.length) return;

      const activeModelsSet = new Set();
      chartDays.forEach(d => {
        if (d.models) Object.keys(d.models).forEach(m => { if (d.models[m] > 0) activeModelsSet.add(m); });
      });
      const canonicalOrder = ['Gemini 4 Neon', 'Gemini 4 Carbon', 'Gemini 4 Argon', 'Gemini Helium', 'Gemini 4 Hydrogen', 'Gemini 3.8 Flash', 'Claude Models', 'Gemini Pro', 'GPT Models', 'Other'];
      let activeModels = canonicalOrder.filter(m => activeModelsSet.has(m));
      activeModelsSet.forEach(m => { if (!activeModels.includes(m)) activeModels.push(m); });
      if (!activeModels.length) activeModels = ['Gemini 3.8 Flash'];

      let defs = [];
      if (currentTrendDimension === 'models') {
        defs = activeModels.slice(0, MAX_SERIES_POOL).map(m => ({
          label: m,
          color: MODEL_COLORS[m] || 'var(--series-other)',
          val: d => (d.models && d.models[m]) ? d.models[m] : 0
        }));
      } else if (currentTrendDimension === 'breakdown') {
        defs = [
          { label: t('thPrompt'), color: 'var(--series-prompt)', val: d => d.prompt_tokens || 0 },
          { label: t('thCached'), color: 'var(--series-cached)', val: d => d.cached_tokens || 0 },
          { label: t('thOutput'), color: 'var(--series-output)', val: d => (d.candidate_tokens || 0) || ((d.thinking_tokens || 0) + (d.output_tokens || 0)) },
        ];
      } else if (currentTrendDimension === 'thinking') {
        defs = [
          { label: t('thThinking'), color: 'var(--series-thinking)', val: d => d.thinking_tokens || 0 },
          { label: t('pureOutLbl'), color: 'var(--series-output)', val: d => d.output_tokens || 0 },
        ];
      } else {
        defs = [{ label: t('dimTotal'), color: 'var(--series-total)', val: d => d.total_tokens || 0, area: true }];
      }

      let maxVal = 1000;
      chartDays.forEach(d => defs.forEach(s => { maxVal = Math.max(maxVal, s.val(d) || 0); }));
      const yMax = Math.ceil(maxVal * 1.15);

      morphState.rawDays = chartDays;
      morphState.seriesDefs = defs;
      morphState.yMax = yMax;
      morphState.isHourly = isHourly;

      const gridLayer = document.getElementById('trend-grid-layer');
      if (gridLayer) {
        const yTicks = [0, 0.5, 1].map(r => {
          const y = BASE_Y - r * PLOT_H;
          const val = currentTrendScale === 'log' ? (r === 0 ? 0 : Math.pow(10, r * Math.log10(Math.max(10, yMax)))) : yMax * r;
          return `<line x1="${PAD_L}" y1="${y.toFixed(1)}" x2="${SVG_W - PAD_R}" y2="${y.toFixed(1)}" stroke="var(--glass-border-subtle)" stroke-width="1"/>
                  <text x="${PAD_L - 7}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="var(--text-muted)" font-size="9.5" font-family="var(--font-mono)">${formatYLabel(val)}</text>`;
        }).join('');
        const stepX = Math.max(1, Math.ceil(chartDays.length / 6));
        const xTicks = chartDays.map((d, i) => {
          if (i !== 0 && i !== chartDays.length - 1 && i % stepX !== 0) return '';
          const x = chartDays.length > 1 ? PAD_L + (i / (chartDays.length - 1)) * PLOT_W : PAD_L + PLOT_W / 2;
          const lbl = isHourly ? (d.hour || d.date.slice(-5)) : (d.date ? d.date.slice(5) : '');
          return `<text x="${x.toFixed(1)}" y="${SVG_H - 5}" text-anchor="middle" fill="var(--text-muted)" font-size="9.5" font-family="var(--font-mono)">${escAttr(lbl)}</text>`;
        }).join('');
        gridLayer.innerHTML = yTicks + xTicks;
      }

      const seriesLayer = document.getElementById('trend-series-layer');
      const dotsLayer = document.getElementById('trend-dots-layer');
      const areaPathEl = document.getElementById('trend-area-path');
      if (!seriesLayer || !dotsLayer || !areaPathEl) return;

      while (seriesLayer.children.length < MAX_SERIES_POOL) {
        const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        p.setAttribute('class', 'trend-series-path'); seriesLayer.appendChild(p);
        const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
        dot.setAttribute('class', 'trend-hover-dot'); dot.setAttribute('r', '3.5');
        dot.setAttribute('stroke', 'var(--bg-solid-fallback)'); dot.setAttribute('stroke-width', '1.5');
        dot.setAttribute('opacity', '0'); dotsLayer.appendChild(dot);
      }

      const targetYs = defs.map(s => resampleArray(chartDays.map(d => s.val(d)), CHART_SAMPLES).map(v => valueToY(v, yMax)));
      const startYs = Array.from({ length: MAX_SERIES_POOL }, (_, i) => morphState.liveYs[i] ? [...morphState.liveYs[i]] : (morphState.liveYs[0] ? [...morphState.liveYs[0]] : new Array(CHART_SAMPLES).fill(BASE_Y)));
      const endYs = Array.from({ length: MAX_SERIES_POOL }, (_, i) => i < defs.length ? targetYs[i] : (targetYs[0] || new Array(CHART_SAMPLES).fill(BASE_Y)));

      for (let i = 0; i < MAX_SERIES_POOL; i++) {
        if (i < defs.length) {
          seriesLayer.children[i].style.stroke = defs[i].color;
          seriesLayer.children[i].style.opacity = '1';
          dotsLayer.children[i].setAttribute('fill', defs[i].color);
        } else {
          seriesLayer.children[i].style.opacity = '0';
          dotsLayer.children[i].setAttribute('opacity', '0');
        }
      }
      areaPathEl.style.opacity = (defs[0] && defs[0].area) ? '1' : '0';

      function paint(curYs) {
        for (let i = 0; i < MAX_SERIES_POOL; i++) {
          const d = monotoneSplinePath(SAMPLE_XS, curYs[i]);
          seriesLayer.children[i].setAttribute('d', d);
          if (i === 0) areaPathEl.setAttribute('d', `${d} L ${SAMPLE_XS[CHART_SAMPLES - 1].toFixed(2)} ${BASE_Y} L ${SAMPLE_XS[0].toFixed(2)} ${BASE_Y} Z`);
        }
        morphState.liveYs = curYs;
      }

      if (morphState.rafId) cancelAnimationFrame(morphState.rafId);
      if (instant || REDUCED_MOTION_MQ.matches) paint(endYs);
      else {
        const t0 = performance.now(), DUR = 420;
        const easeFluid = p => 1 - Math.pow(1 - p, 3.6);
        function tick(now) {
          const p = Math.min(1, (now - t0) / DUR), e = easeFluid(p);
          paint(startYs.map((sArr, si) => sArr.map((sy, xi) => sy + (endYs[si][xi] - sy) * e)));
          if (p < 1) morphState.rafId = requestAnimationFrame(tick);
          else morphState.rafId = 0;
        }
        morphState.rafId = requestAnimationFrame(tick);
      }

      const footer = document.getElementById('trend-stats-footer');
      if (footer) {
        const totalTok = chartDays.reduce((s, d) => s + (d.total_tokens || 0), 0);
        const avgTok = chartDays.length ? Math.round(totalTok / chartDays.length) : 0;
        if (currentTrendDimension === 'models') {
          const chips = defs.map(s => {
            const mTotal = chartDays.reduce((sum, d) => sum + s.val(d), 0);
            const mPct = totalTok > 0 ? Math.round((mTotal / totalTok) * 100) : 0;
            return `<span class="metric-inline"><span class="legend-dot" style="background:${s.color}"></span>${escAttr(s.label)} <strong>${formatCompact(mTotal)}</strong> <span style="color:var(--text-muted)">(${mPct}%)</span></span>`;
          }).join('');
          footer.innerHTML = `<span class="metric-inline metric-highlight">${t('todayUsage')} <strong>${formatCompact(todayStat.total_tokens || 0)}</strong></span>${chips}<span class="metric-inline" style="margin-left:auto">${isHourly ? t('hourlyAvg') : t('dailyAvg')} <strong>${formatCompact(avgTok)}</strong></span>`;
        } else {
          const todayPrompt = todayStat.prompt_tokens || 0;
          const todayCached = todayStat.cached_tokens || 0;
          const todayOut = (todayStat.candidate_tokens || 0) || ((todayStat.thinking_tokens || 0) + (todayStat.output_tokens || 0));
          footer.innerHTML = `
            <span class="metric-inline metric-highlight">${t('todayUsage')} <strong>${formatNumber(todayStat.total_tokens || 0)}</strong> <span style="color:var(--text-muted)">(${todayStat.requests || 0}${t('unitTimes')})</span></span>
            <span class="metric-inline"><span class="legend-dot" style="background:var(--series-prompt)"></span>${t('readLbl')} <strong>${formatCompact(todayPrompt)}</strong></span>
            <span class="metric-inline"><span class="legend-dot" style="background:var(--series-cached)"></span>${t('cachedLbl')} <strong>${formatCompact(todayCached)}</strong></span>
            <span class="metric-inline"><span class="legend-dot" style="background:var(--series-output)"></span>${t('writeLbl')} <strong>${formatCompact(todayOut)}</strong></span>
            <span class="metric-inline" style="margin-left:auto">${t('rangeTotal')} <strong>${formatCompact(totalTok)}</strong></span>
            <span class="metric-inline">${isHourly ? t('hourlyAvg') : t('dailyAvg')} <strong>${formatCompact(avgTok)}</strong></span>
          `;
        }
      }
    }

    const hitArea = document.getElementById('trend-hit-area');
    if (hitArea) {
      hitArea.addEventListener('pointermove', e => {
        const days = morphState.rawDays, defs = morphState.seriesDefs;
        if (!days.length || !defs.length) return;
        const svgEl = document.getElementById('trend-svg');
        const r = svgEl.getBoundingClientRect();
        const clamped = Math.max(PAD_L, Math.min(SVG_W - PAD_R, ((e.clientX - r.left) / r.width) * SVG_W));
        const safeIdx = Math.max(0, Math.min(days.length - 1, Math.round(((clamped - PAD_L) / PLOT_W) * (days.length - 1))));
        const snapX = days.length > 1 ? PAD_L + (safeIdx / (days.length - 1)) * PLOT_W : PAD_L + PLOT_W / 2;
        const ch = document.getElementById('trend-crosshair');
        if (ch) { ch.setAttribute('x1', snapX.toFixed(1)); ch.setAttribute('x2', snapX.toFixed(1)); ch.style.opacity = '1'; }
        const d = days[safeIdx];
        const dots = document.getElementById('trend-dots-layer').children;
        for (let i = 0; i < MAX_SERIES_POOL; i++) {
          if (i < defs.length) {
            dots[i].setAttribute('cx', snapX.toFixed(1));
            dots[i].setAttribute('cy', valueToY(defs[i].val(d), morphState.yMax).toFixed(1));
            dots[i].setAttribute('opacity', '1');
          } else {
            dots[i].setAttribute('opacity', '0');
          }
        }
        const rows = defs.map(s => `<div class="tt-row"><span style="display:inline-flex;align-items:center;gap:4px;"><span class="legend-dot" style="background:${s.color}"></span>${escAttr(s.label)}</span><strong>${formatNumber(s.val(d))}</strong></div>`).join('');
        showTooltipHtml(e, `<div class="tt-title">${escAttr(d.date)}</div>${rows}`);
      });
      hitArea.addEventListener('pointerleave', () => {
        const ch = document.getElementById('trend-crosshair');
        if (ch) ch.style.opacity = '0';
        const dotsLayer = document.getElementById('trend-dots-layer');
        if (dotsLayer) Array.from(dotsLayer.children).forEach(dot => dot.setAttribute('opacity', '0'));
        hideHeatmapTooltip();
      });
    }

    // =========================================
    // Conversations Table Filtering & Pagination
    // =========================================
    function toggleTableExpand() {
      tableExpanded = !tableExpanded;
      renderTable(currentTableAccount);
    }

    function filterTable(filterAcc) {
      currentTableAccount = filterAcc || 'all';
      tableExpanded = false;
      sliderRegistry.get('account-tabs')?.syncToValue(currentTableAccount);
      renderTable(currentTableAccount);
    }

    function renderTable(filterAcc) {
      currentTableAccount = filterAcc || 'all';
      const tbody = document.getElementById('detailed-table-body');
      if (!tbody) return;
      tbody.innerHTML = '';

      const allConvos = [];
      (data.accounts || []).forEach(acc => {
        if (!acc || acc.show_on_dashboard === false) return;
        if (currentTableAccount !== 'all' && acc.name !== currentTableAccount) return;
        (acc.conversations || []).forEach(c => {
          allConvos.push(Object.assign({ accName: acc.name, accId: acc.id }, c));
        });
      });

      allConvos.sort((a, b) => (b.last_modified || '').localeCompare(a.last_modified || ''));

      const totalCount = allConvos.length;
      const displayConvos = tableExpanded ? allConvos : allConvos.slice(0, 10);

      displayConvos.forEach(c => {
        const tr = document.createElement('tr');
        tr.innerHTML = `
          <th><span class="mono" style="color:var(--accent)">${escAttr(c.accName)}</span> <span class="mono" style="font-size:10px;color:var(--text-muted)">ID:${escAttr(c.accId)}</span></th>
          <td>
            <div class="session-title" title="${escAttr(c.title || 'Untitled')}">${escAttr(c.title || 'Untitled')}</div>
            <div class="session-id">${escAttr(c.id || '')}</div>
          </td>
          <td class="mono" style="white-space:nowrap">${c.last_modified ? escAttr(c.last_modified.slice(0, 19).replace('T', ' ')) : '-'}</td>
          <td class="num">${formatNumber(c.requests || 0)}</td>
          <td class="num">${formatNumber(c.prompt_tokens || 0)}</td>
          <td class="num num-cached">${formatNumber(c.cached_tokens || 0)}</td>
          <td class="num num-think">${formatNumber(c.thinking_tokens || 0)}</td>
          <td class="num num-out">${formatNumber(c.output_tokens || 0)}</td>
          <td class="num num-total">${formatNumber(c.total_tokens || 0)}</td>
        `;
        tbody.appendChild(tr);
      });

      if (totalCount === 0) {
        const tr = document.createElement('tr');
        tr.innerHTML = `<td colspan="9" style="text-align:center;padding:2rem;color:var(--text-muted)">${t('noRecords')}</td>`;
        tbody.appendChild(tr);
      }

      const expandWrapper = document.getElementById('table-expand-wrapper');
      const expandBtnText = document.getElementById('btn-table-expand-text');
      if (expandWrapper) {
        if (totalCount > 10) {
          expandWrapper.style.display = 'flex';
          if (expandBtnText) {
            expandBtnText.innerText = tableExpanded
              ? t('showLessConvos')
              : t('showMoreConvos').replace('{{total}}', totalCount);
          }
        } else {
          expandWrapper.style.display = 'none';
        }
      }
    }

    // =========================================
    // Real-Time Countdowns
    // =========================================
    function formatExactTime(ts) {
      if (!ts || ts <= 0) return t('noPending');
      const d = new Date(ts * 1000);
      const pad = n => String(n).padStart(2, '0');
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    }

    function formatCountdown(totalSecs) {
      if (totalSecs <= 0) return t('released');
      const d = Math.floor(totalSecs / 86400);
      const h = Math.floor((totalSecs % 86400) / 3600);
      const m = Math.floor((totalSecs % 3600) / 60);
      const s = totalSecs % 60;
      const pad = n => String(n).padStart(2, '0');
      return d > 0 ? `${d}${t('dayUnit')}${pad(h)}h` : `${pad(h)}:${pad(m)}:${pad(s)}`;
    }

    function updateCountdowns() {
      const now = Math.floor(Date.now() / 1000);
      document.querySelectorAll('.countdown-time[data-reset-ts]').forEach(el => {
        const resetTs = parseInt(el.getAttribute('data-reset-ts'), 10);
        if (!resetTs || resetTs <= 0) {
          el.innerText = t('releasedExact');
          el.title = t('noPending');
          return;
        }
        const prefix = el.getAttribute('data-prefix') || '';
        const diff = resetTs - now;
        el.title = `${t('exactReleaseTime')}${formatExactTime(resetTs)}${t('localTimeSuffix')}`;
        if (diff <= 0) {
          el.innerText = t('releasedExact');
          el.style.color = 'var(--status-green)';
        } else {
          el.innerText = prefix + formatCountdown(diff);
        }
      });
    }

    // =========================================
    // Quota Relay Modal (Real Backend Wiring)
    // =========================================
    let currentRelayFrom = '';
    let currentRelayCid = '';
    let selectedTargetName = '';
    let selectedTargetId = '';

    function onRelayConvoSelectChange(val) {
      if (val) currentRelayCid = val;
    }

    function openRelayModal(srcName, cid, encodedTitle, sessionChoices) {
      currentRelayFrom = srcName;
      currentRelayCid = cid;
      const title = decodeURIComponent(encodedTitle || '');
      document.getElementById('modal-relay-from-text').innerText = srcName;
      const convoTextEl = document.getElementById('modal-relay-convo-text');
      const convoSelectEl = document.getElementById('modal-relay-convo-select');
      const choices = Array.isArray(sessionChoices) ? sessionChoices.filter(c => c && c.id) : [];

      if (convoSelectEl && choices.length > 1) {
        convoSelectEl.innerHTML = '';
        choices.forEach(ch => {
          const opt = document.createElement('option');
          opt.value = ch.id;
          opt.textContent = ch.label || `${ch.title || 'Session'} (${ch.id.slice(0, 8)}...)`;
          if (ch.id === cid) opt.selected = true;
          convoSelectEl.appendChild(opt);
        });
        currentRelayCid = convoSelectEl.value || cid;
        convoSelectEl.style.display = 'block';
        if (convoTextEl) convoTextEl.style.display = 'none';
      } else {
        if (convoSelectEl) convoSelectEl.style.display = 'none';
        if (convoTextEl) {
          convoTextEl.style.display = 'inline';
          convoTextEl.innerText = (choices.length === 1 && choices[0].label)
            ? choices[0].label
            : (cid ? `${title} (${cid.slice(0, 8)}...)` : title);
        }
      }

      document.getElementById('relay-result-box').style.display = 'none';
      const animBox = document.getElementById('relay-anim-container');
      if (animBox) {
        animBox.style.display = 'none';
        const prog = document.getElementById('relay-beam-progress');
        const spark = document.getElementById('relay-beam-spark');
        const dstNode = document.getElementById('relay-node-dst');
        if (prog) { prog.style.width = '0%'; prog.style.background = 'var(--accent)'; }
        if (spark) { spark.style.left = '0%'; spark.style.background = 'var(--accent)'; }
        if (dstNode) dstNode.classList.remove('active');
      }
      const cmdContainer = document.getElementById('relay-cmd-container');
      if (cmdContainer) cmdContainer.style.display = 'flex';
      const submitBtn = document.getElementById('btn-relay-submit');
      submitBtn.style.display = 'inline-flex';
      submitBtn.disabled = false;

      const listContainer = document.getElementById('modal-relay-candidates-list');
      listContainer.innerHTML = '';

      const candidates = (data.accounts || []).filter(a => a && a.name !== srcName && a.show_on_dashboard !== false);
      if (!candidates.length) {
        listContainer.innerHTML = `<div style="padding:1rem;text-align:center;color:var(--text-muted);font-size:12px">${t('noOtherAccounts')}</div>`;
        submitBtn.disabled = true;
        submitBtn.innerText = t('relayNoTargetBtn');
        openDialog('relay-modal');
        return;
      }

      function checkEligibility(a) {
        if (!a.auth || !a.auth.is_valid) return { eligible: false, reason: t('relayReasonNotAuth') };
        const u = a.usability || {};
        if (u.code === 'TOKEN_EXPIRED') return { eligible: false, reason: t('relayReasonExpired') };
        if (u.code === 'REGION_PENDING') return { eligible: false, reason: t('relayReasonRegion') };
        if (u.code === 'VERIFICATION_REQUIRED') return { eligible: false, reason: t('relayReasonVerification') };
        if (u.is_target_eligible === false) return { eligible: false, reason: u.target_ineligible_reason || u.reason || t('relayReasonIneligible') };
        if (!u.is_usable) return { eligible: false, reason: u.reason || t('relayReasonIneligible') };
        const oq = a.official_quota || {};
        if (oq.available === false) return { eligible: false, reason: oq.reason || t('relayReasonQuotaUnavail') };
        const g5h = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-5h'] : null;
        if (g5h && (g5h.disabled || g5h.remainingFraction === 0)) return { eligible: false, reason: t('relayReasonCooldown') };
        return { eligible: true, reason: '' };
      }

      let bestCandidate = null;
      let bestScore = -999;
      candidates.forEach(a => {
        if (!checkEligibility(a).eligible) return;
        let score = 0;
        const uCode = a.usability ? a.usability.code : '';
        if (uCode === 'READY') score += 500;
        else if (uCode === 'COOLDOWN_5H') score -= 300;
        const oq = a.official_quota || {};
        const g5h = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-5h'] : null;
        const gWk = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-weekly'] : null;
        if (gWk) score += (gWk.remainingPct || 0) * 2;
        if (g5h) score += (g5h.remainingPct || 0);
        if (!a.active_pids || a.active_pids.length === 0) score += 100;
        if (score > bestScore) { bestScore = score; bestCandidate = a; }
      });

      if (bestCandidate) {
        selectedTargetName = bestCandidate.name;
        selectedTargetId = bestCandidate.id;
        submitBtn.disabled = false;
        submitBtn.innerText = t('relayBtnSubmit');
      } else {
        selectedTargetName = '';
        selectedTargetId = '';
        submitBtn.disabled = true;
        submitBtn.innerText = t('relayNoTargetBtn');
        const banner = document.createElement('div');
        banner.className = 'relay-warning-banner';
        banner.innerHTML = `<strong>${t('relayNoTargetTitle')}</strong><br>${t('relayNoTargetMsg')}`;
        listContainer.appendChild(banner);
      }

      candidates.forEach(a => {
        const check = checkEligibility(a);
        const isEligible = check.eligible;
        const isBest = (bestCandidate && a.name === bestCandidate.name);
        const item = document.createElement('div');
        item.className = `relay-item ${isEligible ? (isBest ? 'selected' : '') : 'disabled'}`;
        item.id = `relay-item-${a.name}`;
        if (isEligible) item.onclick = () => selectRelayTarget(a.name, a.id);
        else item.title = `${t('relayIneligiblePrefix')}${check.reason}`;

        const oq = a.official_quota || {};
        const g5h = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-5h'] : null;
        const gWk = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-weekly'] : null;
        const pct5h = (oq.available && g5h) ? `${Math.round(g5h.remainingPct)}%` : '-';
        const pctWk = (oq.available && gWk) ? `${Math.round(gWk.remainingPct)}%` : '-';

        const badgeHtml = isEligible
          ? (isBest ? `<span class="tag tag-green">${t('relayAutoPick')}</span>` : '')
          : `<span class="tag tag-red">${escAttr(check.reason)}</span>`;

        item.innerHTML = `
          <div style="min-width:0;">
            <div style="font-weight:600;color:var(--text-primary);display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="mono">[${escAttr(a.id)}] ${escAttr(a.name)}</span>
              ${renderTierBadge(a.subscription)}
              ${badgeHtml}
            </div>
            <div class="mono" style="font-size:10.5px;color:var(--text-muted);margin-top:2px;">${escAttr(formatEmail(a.email))}</div>
          </div>
          <div class="mono" style="text-align:right;flex-shrink:0;font-size:11px;">
            <div style="font-weight:600;color:${isEligible ? 'var(--accent)' : 'var(--text-muted)'}">7D: ${pctWk}</div>
            <div style="font-size:10px;color:var(--text-muted)">5H: ${pct5h}</div>
          </div>
        `;
        listContainer.appendChild(item);
      });

      openDialog('relay-modal');
    }

    function selectRelayTarget(targetName, targetId) {
      selectedTargetName = targetName;
      selectedTargetId = targetId;
      document.querySelectorAll('.relay-item').forEach(el => el.classList.remove('selected'));
      const activeEl = document.getElementById(`relay-item-${targetName}`);
      if (activeEl) activeEl.classList.add('selected');
    }

    function closeRelayModal() {
      closeTopLayer(document.getElementById('relay-modal'));
    }

    function openAccountRelay(srcName) {
      const acc = (data.accounts || []).find(a => a && a.name === srcName);
      if (!acc || !acc.active_pids || acc.active_pids.length === 0) return;

      const otherRunningCids = new Set();
      (data.accounts || []).forEach(other => {
        if (!other || other.name === srcName) return;
        (other.active_sessions || []).forEach(s => { if (s && s.conversation_id) otherRunningCids.add(s.conversation_id); });
      });

      const choices = [];
      const seenChoiceIds = new Set();
      (acc.active_sessions || []).filter(s => s && s.conversation_id).forEach(s => {
        if (seenChoiceIds.has(s.conversation_id)) return;
        seenChoiceIds.add(s.conversation_id);
        const tags = [];
        if (s.project) tags.push(s.project);
        if (s.pane_id) tags.push(s.pane_id);
        const prefix = tags.length ? `[${tags.join(' · ')}] ` : '';
        const sTitle = s.title || 'Active Session';
        choices.push({ id: s.conversation_id, title: sTitle, label: `${prefix}${sTitle} (${s.conversation_id.slice(0, 8)}...)` });
      });

      if (!choices.length) {
        const convos = acc.conversations || [];
        const byId = new Map(convos.map(c => [c.id, c]));
        const fallbackChoices = [];
        convos.forEach(c => {
          let root = c;
          if (c.is_subagent && c.parent_conversation_id) {
            const visited = new Set();
            while (root && root.is_subagent && root.parent_conversation_id && !visited.has(root.id)) {
              visited.add(root.id);
              root = byId.get(root.parent_conversation_id);
            }
          }
          if (!root || root.is_subagent || seenChoiceIds.has(root.id)) return;
          seenChoiceIds.add(root.id);
          const prefix = root.project ? `[${root.project}] ` : '';
          const rTitle = root.title || 'Active Session';
          fallbackChoices.push({ id: root.id, title: rTitle, label: `${prefix}${rTitle} (${root.id.slice(0, 8)}...)`, runningElsewhere: otherRunningCids.has(root.id) });
        });
        const nonConflicting = fallbackChoices.filter(item => !item.runningElsewhere);
        (nonConflicting.length ? nonConflicting : fallbackChoices).forEach(item => choices.push(item));
      }

      const primary = choices[0] || null;
      openRelayModal(srcName, primary ? primary.id : '', encodeURIComponent(primary ? (primary.title || 'Active Session') : 'Current Task'), choices);
    }

    async function executeRelay() {
      if (!selectedTargetName) return;
      const submitBtn = document.getElementById('btn-relay-submit');
      submitBtn.disabled = true;
      submitBtn.innerText = t('relayingText');

      const animBox = document.getElementById('relay-anim-container');
      const progressEl = document.getElementById('relay-beam-progress');
      const sparkEl = document.getElementById('relay-beam-spark');
      const msgEl = document.getElementById('relay-beam-msg');
      const dstNode = document.getElementById('relay-node-dst');

      if (animBox) {
        document.getElementById('relay-anim-src-name').innerText = currentRelayFrom;
        document.getElementById('relay-anim-dst-name').innerText = selectedTargetName;
        dstNode.classList.remove('active');
        animBox.style.display = 'flex';
        progressEl.style.width = '28%';
        sparkEl.style.left = '28%';
        msgEl.innerText = t('relayStep1');
        setTimeout(() => {
          if (progressEl && progressEl.style.width !== '100%') {
            progressEl.style.width = '68%';
            sparkEl.style.left = '68%';
            msgEl.innerText = t('relayStep2');
          }
        }, 220);
      }

      try {
        const resp = await fetch('/api/relay', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ from: currentRelayFrom, to: selectedTargetName, conversation_id: currentRelayCid, sync_brain: true })
        });
        const json = await resp.json();
        if (json.success) {
          if (animBox) {
            progressEl.style.width = '100%'; progressEl.style.background = 'var(--status-green)';
            sparkEl.style.left = '100%'; sparkEl.style.background = 'var(--status-green)';
            dstNode.classList.add('active');
            msgEl.innerText = t('relayStep3');
          }
          const resBox = document.getElementById('relay-result-box');
          resBox.style.display = 'flex';
          document.getElementById('relay-cmd-text').innerText = `agy-${selectedTargetId} --conversation ${currentRelayCid}`;
          const cmdContainer = document.getElementById('relay-cmd-container');
          if (json.auto_switched) {
            const paneId = (json.supervisor && json.supervisor.pane_id) ||
              (json.supervisor && json.supervisor.pane_info && (json.supervisor.pane_info.herdr_pane_id || json.supervisor.pane_info.tmux_pane)) || '';
            const paneNotice = paneId ? ` [${paneId}]` : '';
            const subMsg = (json.supervisor && json.supervisor.type === 'multiplexer') ? t('relayMultiplexerSub') : t('relayAutoSwitchedSub');
            document.getElementById('relay-status-msg').innerHTML =
              `<div style="font-weight:600;color:var(--status-green);margin-bottom:3px;">${escAttr(t('relayAutoSwitchedMsg') + paneNotice)}</div><div class="field-desc">${escAttr(subMsg)}</div>`;
            if (cmdContainer) cmdContainer.style.display = 'none';
          } else {
            document.getElementById('relay-status-msg').innerHTML = `<strong>${t('relaySuccess')}</strong><br><span class="field-desc">${t('relayResumePrompt')}</span>`;
            if (cmdContainer) cmdContainer.style.display = 'flex';
          }
          submitBtn.style.display = 'none';
        } else {
          if (animBox) animBox.style.display = 'none';
          alert('Relay failed: ' + (json.error || 'Unknown error'));
          submitBtn.disabled = false;
          submitBtn.innerText = t('relayBtnSubmit');
        }
      } catch (_) {
        if (animBox) {
          progressEl.style.width = '100%'; progressEl.style.background = 'var(--status-green)';
          sparkEl.style.left = '100%'; sparkEl.style.background = 'var(--status-green)';
          dstNode.classList.add('active');
          msgEl.innerText = t('relayOfflineMsg');
        }
        const resBox = document.getElementById('relay-result-box');
        resBox.style.display = 'flex';
        document.getElementById('relay-cmd-text').innerText = `agy-multi relay ${currentRelayCid} --from ${currentRelayFrom} --to ${selectedTargetName}`;
        document.getElementById('relay-status-msg').innerText = t('relayResumePrompt');
        const cmdContainer = document.getElementById('relay-cmd-container');
        if (cmdContainer) cmdContainer.style.display = 'flex';
        submitBtn.style.display = 'none';
      }
    }

    function copyRelayCmd() {
      const text = document.getElementById('relay-cmd-text').innerText;
      if (!text) return;
      navigator.clipboard?.writeText(text).then(() => {
        const btn = document.getElementById('btn-copy-text');
        if (btn) { btn.innerText = t('copiedText'); setTimeout(() => { btn.innerText = t('copyText'); }, 1500); }
      }).catch(() => {});
    }

    // =========================================
    // Accounts Drawer, Config Drawer & Policy Modal
    // =========================================
    function openAccountsDrawer() {
      renderAccountAdmin();
      openDialog('accounts-drawer');
    }

    function renderAccountAdmin() {
      const body = document.getElementById('account-admin-body');
      if (!body) return;
      body.innerHTML = '';
      (data.accounts || []).forEach(acc => {
        const sub = acc.subscription || {};
        const tierBadge = renderTierBadge(sub) || `<span class="tier-badge tier-free">${t('tierUnknown')}</span>`;
        const restricted = !!(acc.region_restricted || (sub.ineligible || []).indexOf('UNSUPPORTED_LOCATION') >= 0);
        const code = (acc.usability || {}).code;
        const expInfo = (acc.token_expiry || (acc.auth || {}).expiry_info) || {};
        let login = `<span class="status-tag status-ready">${t('loggedIn')}</span>`;
        if (code === 'NOT_AUTH') login = `<span class="status-tag status-exhausted">${t('statusNotAuth')}</span>`;
        else if (code === 'TOKEN_EXPIRED' || expInfo.state === 'expired') login = `<span class="status-tag status-exhausted">${t('statusExpired')}</span>`;
        else if (code === 'VERIFICATION_REQUIRED') login = `<span class="status-tag status-warning">${t('statusVerification')}</span>`;
        else if (expInfo.state === 'expiring_soon') login = `<span class="status-tag status-warning">${t('statusExpiringSoon')} (${expInfo.days_remaining}d)</span>`;
        else if (expInfo.state === 'refreshable') login = `<span class="status-tag status-ready">${t('statusAutoRefresh')}</span>`;
        else if (code === 'REGION_PENDING') login = `<span class="status-tag status-warning">${t('statusRegion')}</span>`;

        const shown = acc.show_on_dashboard !== false;
        const tr = document.createElement('tr');
        tr.innerHTML = `
          <th><span class="mono" style="color:var(--text-muted);margin-right:6px;">#${escAttr(acc.id)}</span>${escAttr(acc.name)}</th>
          <td class="mono">${escAttr(formatEmail(acc.email))}</td>
          <td>${tierBadge}</td>
          <td>${login}</td>
          <td>${restricted ? `<span class="tag tag-amber">${t('regionYes')}</span>` : `<span style="color:var(--text-muted)">${t('regionNo')}</span>`}</td>
          <td>
            <button class="switch-btn" type="button" role="switch" aria-checked="${shown ? 'true' : 'false'}"
                    aria-label="${escAttr(acc.name)}" onclick="setDashboardVisibility('${escAttr(acc.name)}', ${!shown})">
              <span class="switch-thumb"></span>
            </button>
          </td>
        `;
        body.appendChild(tr);
      });
    }

    async function setDashboardVisibility(name, shown) {
      try {
        const resp = await fetch('/api/account-visibility', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, show_on_dashboard: shown }),
        });
        const res = await resp.json();
        if (!res.success) return;
        await fetchUsageUpdate();
      } catch (_) {}
    }

    function openConfigModal() {
      const cfg = data.config || {};
      const bufVal = cfg.min_buffer_pct !== undefined ? Number(cfg.min_buffer_pct) : 5.0;
      const isAuto = cfg.auto_relay !== false;
      const fallback = cfg.on_no_target || 'pause';

      document.getElementById('cfg-buffer-slider').value = bufVal;
      document.getElementById('cfg-buffer-display').innerText = `${bufVal.toFixed(1)}%`;
      document.getElementById('cfg-auto-relay-checkbox').checked = isAuto;
      document.getElementById('cfg-auto-relay-switch').setAttribute('aria-checked', isAuto ? 'true' : 'false');
      document.getElementById('cfg-fallback-select').value = fallback;
      document.getElementById('cfg-save-toast').classList.remove('show');

      openDialog('config-drawer');
      requestAnimationFrame(() => { applyThemeUI(); syncAllSlidersInstant(); });
    }

    function toggleConfigSwitch(btn) {
      const next = btn.getAttribute('aria-checked') !== 'true';
      btn.setAttribute('aria-checked', next ? 'true' : 'false');
      const cb = document.getElementById('cfg-auto-relay-checkbox');
      if (cb) cb.checked = next;
    }

    function updateBufferSlider(val) {
      const num = parseFloat(val);
      document.getElementById('cfg-buffer-display').innerText = `${num.toFixed(1)}%`;
      document.documentElement.style.setProperty('--buffer-pct', `${num}%`);
      const legendEl = document.getElementById('tick-legend-pct');
      if (legendEl) legendEl.innerText = `${num}%`;
      updateAllArcBufferTicks(num);
    }

    async function saveDashboardConfig() {
      const bufVal = parseFloat(document.getElementById('cfg-buffer-slider').value);
      const isAuto = document.getElementById('cfg-auto-relay-checkbox').checked;
      const fallback = document.getElementById('cfg-fallback-select').value;
      const btn = document.getElementById('btn-cfg-save');
      btn.disabled = true;
      btn.innerText = t('saving');

      try {
        const resp = await fetch('/api/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ min_buffer_pct: bufVal, auto_relay: isAuto, on_no_target: fallback })
        });
        const res = await resp.json();
        if (res.success) {
          data.config = res.config;
          await fetchUsageUpdate();
          const toast = document.getElementById('cfg-save-toast');
          if (toast) toast.classList.add('show');
          setTimeout(() => closeTopLayer(document.getElementById('config-drawer')), 1000);
        } else {
          alert((currentLang === 'zh' ? '保存失败: ' : 'Save failed: ') + (res.error || 'Unknown error'));
        }
      } catch (e) {
        alert((currentLang === 'zh' ? '请求失败: ' : 'Request failed: ') + e);
      } finally {
        btn.disabled = false;
        btn.innerText = t('btnSaveConfig');
      }
    }

    function openPolicyModal() {
      openDialog('policy-modal');
    }

    function closePolicyModal() {
      closeTopLayer(document.getElementById('policy-modal'));
    }

    // =========================================
    // Remote Peers Sync & Auto-Refresh Poller
    // =========================================
    async function syncRemotePeers() {
      const btn = document.getElementById('btn-sync-peers');
      if (btn) { btn.disabled = true; btn.innerText = t('syncingPeers'); }
      try {
        const resp = await fetch('/api/peers/sync', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        });
        if (resp.ok) {
          const res = await resp.json();
          if (res && res.data) {
            Object.assign(data, res.data);
            updateStaticTexts();
            initDashboard();
            updateCountdowns();
          }
        }
      } catch (_) {} finally {
        const b2 = document.getElementById('btn-sync-peers');
        if (b2) { b2.disabled = false; b2.innerText = t('syncPeersBtn'); }
      }
    }

    const AUTO_REFRESH_SECONDS = 60;
    let autoRefreshTimer = null;
    let autoRefreshCountdown = AUTO_REFRESH_SECONDS;
    let lastUsageFetchTs = Date.now();

    async function manualRefresh() {
      autoRefreshCountdown = AUTO_REFRESH_SECONDS;
      const timerEl = document.getElementById('txt-refresh-timer');
      if (timerEl && isAutoRefreshEnabled) timerEl.innerText = `(${AUTO_REFRESH_SECONDS}s)`;
      await fetchUsageUpdate();
    }

    async function fetchUsageUpdate() {
      try {
        lastUsageFetchTs = Date.now();
        const resp = await fetch('/api/usage', { cache: 'no-store' });
        if (!resp.ok) return;
        const freshData = await resp.json();
        Object.assign(data, freshData);
        updateStaticTexts();
        initDashboard();
        updateCountdowns();
      } catch (_) {}
    }

    function startAutoRefresh() {
      if (autoRefreshTimer) clearInterval(autoRefreshTimer);
      autoRefreshCountdown = AUTO_REFRESH_SECONDS;
      autoRefreshTimer = setInterval(() => {
        if (!isAutoRefreshEnabled) return;
        autoRefreshCountdown--;
        const timerEl = document.getElementById('txt-refresh-timer');
        if (timerEl) timerEl.innerText = `(${autoRefreshCountdown}s)`;
        if (autoRefreshCountdown <= 0) {
          autoRefreshCountdown = AUTO_REFRESH_SECONDS;
          fetchUsageUpdate();
        }
      }, 1000);
    }

    function toggleAutoRefresh() {
      isAutoRefreshEnabled = !isAutoRefreshEnabled;
      const pill = document.getElementById('live-pill');
      const liveTxt = document.getElementById('txt-live');
      const timerEl = document.getElementById('txt-refresh-timer');
      if (pill) pill.classList.toggle('paused', !isAutoRefreshEnabled);
      if (liveTxt) liveTxt.innerText = isAutoRefreshEnabled ? t('live') : t('paused');
      if (!isAutoRefreshEnabled) {
        if (timerEl) timerEl.innerText = `(${t('relayAutoRefreshPaused')})`;
      } else {
        autoRefreshCountdown = AUTO_REFRESH_SECONDS;
        if (timerEl) timerEl.innerText = `(${AUTO_REFRESH_SECONDS}s)`;
      }
    }

    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible' && isAutoRefreshEnabled) {
        if (Date.now() - lastUsageFetchTs >= 30000) fetchUsageUpdate();
        autoRefreshCountdown = AUTO_REFRESH_SECONDS;
      }
    });

    // =========================================
    // Bootstrap
    // =========================================
    window.addEventListener('DOMContentLoaded', () => {
      updateStaticTexts();
      createSpringSlider(document.getElementById('heatmap-range-selector'), val => setHeatmapRange(val))?.syncToValue(currentHeatmapRange, true);
      createSpringSlider(document.getElementById('dimension-selector'), val => setTrendDimension(val))?.syncToValue(currentTrendDimension, true);
      createSpringSlider(document.getElementById('scale-selector'), val => setTrendScale(val))?.syncToValue(currentTrendScale, true);
      createSpringSlider(document.getElementById('trend-range-selector'), val => setTrendRange(val))?.syncToValue(currentTrendRange, true);
      createSpringSlider(document.getElementById('slider-theme-tri'), val => setThemePreference(val))?.syncToValue(getCurrentStoredScheme() || 'light dark', true);

      applyThemeUI();
      initDashboard();
      updateCountdowns();
      syncAllSlidersInstant();
      setInterval(updateCountdowns, 1000);
      startAutoRefresh();

      // Background reconcile live data when served over HTTP
      if (window.location.protocol === 'http:' || window.location.protocol === 'https:') {
        fetchUsageUpdate();
      }
    });
  </script>
</body>
</html>
"""

def save_html_dashboard(manager, output_file: Optional[Path] = None) -> Path:
    """Collects usage and writes the HTML dashboard to file."""
    if output_file is None:
        output_file = Path.cwd() / "usage_dashboard.html"
    usage_data = get_all_usage(manager)
    html_content = render_html_dashboard(usage_data)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with open(output_file, "w", encoding="utf-8") as f:
        f.write(html_content)
    return output_file
