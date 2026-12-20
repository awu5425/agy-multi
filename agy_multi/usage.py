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
_REMOTE_PULL_TTL = 30.0  # seconds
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

        if not stale and payload.get("today_date") == today_str and isinstance(raw_totals.get("stats_7d"), dict):
            _add_stats_bucket(stats_7d, raw_totals.get("stats_7d"))
        else:
            # Recompute 7-day rolling totals from calendar days so stale snapshots never over-report
            for i in range(7):
                d_str = (datetime.fromtimestamp(current_ts) - timedelta(days=6 - i)).strftime("%Y-%m-%d")
                if d_str in cal:
                    _add_stats_bucket(stats_7d, cal[d_str])

        for src in payload.get("sources") or []:
            if isinstance(src, dict):
                sources_summary.append({
                    "source_id": src.get("source_id", ""),
                    "kind": src.get("kind", ""),
                    "label": src.get("label", src.get("source_id", "")),
                    "conversation_count": int(src.get("conversation_count", 0) or 0),
                    "total_tokens": int((src.get("stats_all") or {}).get("total_tokens", 0) or 0),
                    "today_tokens": int((src.get("today_stats") or {}).get("total_tokens", 0) or 0),
                })

    today_stats = cal.get(today_str, _empty_stats_bucket(date_str=today_str))
    return {
        "id": peer["id"],
        "label": peer.get("label") or peer["id"],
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

    export_url = str(peer["url"]).rstrip("/") + "/api/usage/export"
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
        cached = _load_peer_cache(cache_file)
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
    """Renders a modern, responsive single-page HTML usage dashboard with calendar heatmap and dual quota gauges."""
    json_data = json.dumps(usage_data, ensure_ascii=False)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Antigravity Multi-Account Usage Dashboard</title>
  <style>
    :root {{
      --bg: #090d16;
      --card-bg: rgba(18, 26, 43, 0.75);
      --card-border: rgba(255, 255, 255, 0.08);
      --card-hover: rgba(255, 255, 255, 0.14);
      --text-main: #f1f5f9;
      --text-muted: #94a3b8;
      --accent-blue: #38bdf8;
      --accent-cyan: #06b6d4;
      --accent-purple: #a855f7;
      --accent-green: #10b981;
      --accent-amber: #f59e0b;
      --accent-rose: #f43f5e;
      --glow-blue: rgba(56, 189, 248, 0.15);
    }}

    * {{
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }}

    body {{
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif;
      background-color: var(--bg);
      background-image: 
        radial-gradient(at 0% 0%, rgba(56, 189, 248, 0.08) 0px, transparent 50%),
        radial-gradient(at 100% 100%, rgba(168, 85, 247, 0.08) 0px, transparent 50%),
        radial-gradient(at 50% 50%, rgba(15, 23, 42, 0.5) 0px, transparent 100%);
      color: var(--text-main);
      min-height: 100vh;
      padding: 2rem 1.5rem;
      line-height: 1.5;
      overflow-x: hidden;
    }}

    .container {{
      max-width: 1440px;
      margin: 0 auto;
    }}

    /* Header */
    header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 2rem;
      padding-bottom: 1.5rem;
      border-bottom: 1px solid var(--card-border);
      flex-wrap: wrap;
      gap: 1rem;
    }}

    .logo-area {{
      display: flex;
      align-items: center;
      gap: 0.85rem;
      min-width: 0;
    }}

    .logo-badge {{
      width: 44px;
      height: 44px;
      min-width: 44px;
      border-radius: 12px;
      background: linear-gradient(135deg, #0284c7, #8b5cf6);
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 0 20px rgba(56, 189, 248, 0.35);
    }}

    .logo-badge svg {{
      width: 24px;
      height: 24px;
      fill: #fff;
    }}

    .brand-info {{
      display: flex;
      flex-direction: column;
      gap: 0.2rem;
      min-width: 0;
    }}

    .brand-row {{
      display: flex;
      align-items: baseline;
      gap: 0.5rem;
      flex-wrap: wrap;
    }}

    .brand-name {{
      font-size: 1.4rem;
      font-weight: 800;
      letter-spacing: -0.02em;
      font-family: 'JetBrains Mono', monospace;
      background: linear-gradient(135deg, #38bdf8 0%, #818cf8 50%, #c084fc 100%);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
      line-height: 1.2;
    }}

    .brand-sep {{
      color: rgba(148, 163, 184, 0.4);
      font-weight: 300;
      font-size: 1.15rem;
      user-select: none;
    }}

    .brand-title {{
      font-size: 1.15rem;
      font-weight: 600;
      color: #f1f5f9;
      margin: 0;
      letter-spacing: -0.01em;
      line-height: 1.2;
      white-space: nowrap;
    }}

    .subtitle {{
      font-size: 0.8125rem;
      color: var(--text-muted);
      margin: 0;
      line-height: 1.3;
    }}

    .header-actions {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
    }}

    .btn {{
      padding: 0.5rem 1rem;
      border-radius: 8px;
      font-size: 0.8125rem;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 0.5rem;
      transition: all 0.2s;
      border: 1px solid var(--card-border);
      background: var(--card-bg);
      color: var(--text-main);
      backdrop-filter: blur(12px);
    }}

    .btn:hover {{
      border-color: var(--card-hover);
      background: rgba(255, 255, 255, 0.06);
      transform: translateY(-1px);
    }}

    .btn.btn-active-mask {{
      border-color: rgba(56, 189, 248, 0.45);
      background: rgba(56, 189, 248, 0.14);
      color: #38bdf8;
    }}

    .btn-primary {{
      background: linear-gradient(135deg, #0284c7, #2563eb);
      border: none;
      color: #fff;
      box-shadow: 0 4px 12px rgba(37, 99, 235, 0.3);
    }}

    .btn-primary:hover {{
      background: linear-gradient(135deg, #0369a1, #1d4ed8);
    }}

    .badge-live {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 0.35rem 0.75rem;
      border-radius: 9999px;
      font-size: 0.75rem;
      font-weight: 600;
      background: rgba(16, 185, 129, 0.1);
      color: var(--accent-green);
      border: 1px solid rgba(16, 185, 129, 0.2);
    }}

    .badge-live .dot {{
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--accent-green);
      animation: pulse 2s infinite;
    }}

    @keyframes pulse {{
      0% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); }}
      70% {{ box-shadow: 0 0 0 8px rgba(16, 185, 129, 0); }}
      100% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }}
    }}

    /* Global Ribbon */
    .ribbon {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 1rem;
      margin-bottom: 2rem;
    }}

    .stat-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 14px;
      padding: 1.25rem;
      backdrop-filter: blur(12px);
      position: relative;
      overflow: hidden;
    }}

    .stat-card::after {{
      content: '';
      position: absolute;
      top: 0;
      left: 0;
      right: 0;
      height: 2px;
      background: linear-gradient(90deg, transparent, var(--accent-blue), transparent);
      opacity: 0.4;
    }}

    .stat-label {{
      font-size: 0.75rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--text-muted);
      margin-bottom: 0.35rem;
    }}

    .stat-value {{
      font-size: 1.75rem;
      font-weight: 800;
      letter-spacing: -0.03em;
      color: #fff;
      display: flex;
      align-items: baseline;
      gap: 0.35rem;
    }}

    .stat-unit {{
      font-size: 0.8125rem;
      font-weight: 500;
      color: var(--text-muted);
    }}

    .stat-sub {{
      font-size: 0.75rem;
      color: var(--text-muted);
      margin-top: 0.5rem;
      display: flex;
      justify-content: space-between;
      gap: 0.4rem;
      flex-wrap: wrap;
    }}

    .stat-sub-grid {{
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 0.35rem 0.5rem;
      font-size: 0.715rem;
    }}

    .stat-sub-grid span {{
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}

    /* Accounts Grid */
    .accounts-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
      gap: 1.25rem;
      margin-bottom: 2.5rem;
    }}

    .account-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 16px;
      padding: 1.5rem;
      backdrop-filter: blur(12px);
      transition: all 0.25s ease;
      display: flex;
      flex-direction: column;
      position: relative;
    }}

    .account-card.card-ultra {{
      border-color: rgba(168, 85, 247, 0.35);
      background: linear-gradient(180deg, rgba(168, 85, 247, 0.06) 0%, rgba(18, 26, 43, 0.85) 100%);
    }}

    .account-card.card-exhausted {{
      border-color: rgba(244, 63, 94, 0.3);
      background: linear-gradient(180deg, rgba(244, 63, 94, 0.05) 0%, rgba(18, 26, 43, 0.85) 100%);
    }}

    .tier-badge {{
      display: inline-flex;
      align-items: center;
      gap: 3px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.65rem;
      font-weight: 800;
      letter-spacing: 0.04em;
      padding: 0.22rem 0.55rem;
      border-radius: 9999px;
      white-space: nowrap;
      flex-shrink: 0;
      text-transform: uppercase;
    }}

    .tier-badge.tier-ultra-20x {{
      background: linear-gradient(135deg, rgba(245, 158, 11, 0.24), rgba(168, 85, 247, 0.26));
      color: #fde68a;
      border: 1px solid rgba(251, 191, 36, 0.5);
      box-shadow: 0 0 12px rgba(245, 158, 11, 0.22);
    }}

    .tier-badge.tier-ultra-5x {{
      background: linear-gradient(135deg, rgba(56, 189, 248, 0.22), rgba(168, 85, 247, 0.24));
      color: #bae6fd;
      border: 1px solid rgba(56, 189, 248, 0.48);
      box-shadow: 0 0 10px rgba(56, 189, 248, 0.18);
    }}

    .tier-badge.tier-pro {{
      background: rgba(59, 130, 246, 0.14);
      color: #93c5fd;
      border: 1px solid rgba(96, 165, 250, 0.32);
    }}

    .tier-badge.tier-jio {{
      background: rgba(20, 184, 166, 0.14);
      color: #5eead4;
      border: 1px solid rgba(45, 212, 191, 0.34);
    }}

    .tier-badge.tier-free {{
      background: rgba(148, 163, 184, 0.12);
      color: #94a3b8;
      border: 1px solid rgba(148, 163, 184, 0.28);
    }}

    .account-card:hover {{
      border-color: var(--card-hover);
      box-shadow: 0 8px 30px rgba(0, 0, 0, 0.35);
      transform: translateY(-2px);
    }}

    .acc-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 0.65rem;
      gap: 0.5rem;
      min-width: 0;
    }}

    .acc-title-area {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
      min-width: 0;
      flex: 1;
      overflow: hidden;
    }}

    .acc-id-badge {{
      width: 34px;
      height: 34px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid var(--card-border);
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: 700;
      font-size: 0.875rem;
      color: var(--accent-blue);
      font-family: 'JetBrains Mono', monospace;
      flex-shrink: 0;
    }}

    .acc-name {{
      font-size: 1.125rem;
      font-weight: 700;
      color: #fff;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }}

    .acc-email {{
      font-size: 0.75rem;
      color: var(--text-muted);
      font-family: 'JetBrains Mono', monospace;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 100%;
    }}

    .acc-status-row {{
      display: flex;
      align-items: center;
      margin-bottom: 1rem;
      min-width: 0;
    }}

    .btn-relay-card {{
      background: rgba(56, 189, 248, 0.12);
      border: 1px solid rgba(56, 189, 248, 0.3);
      color: var(--accent-blue);
      border-radius: 6px;
      padding: 0.22rem 0.55rem;
      font-size: 0.6875rem;
      font-weight: 700;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 0.3rem;
      transition: all 0.2s ease;
      white-space: nowrap;
      flex-shrink: 0;
    }}
    .btn-relay-card:hover {{
      background: rgba(56, 189, 248, 0.25);
      border-color: rgba(56, 189, 248, 0.5);
      color: #fff;
      transform: translateY(-1px);
    }}
    .btn-relay-card.disabled {{
      background: rgba(255, 255, 255, 0.04) !important;
      border: 1px solid rgba(255, 255, 255, 0.1) !important;
      color: var(--text-muted) !important;
      opacity: 0.4 !important;
      cursor: not-allowed !important;
      pointer-events: auto !important;
      box-shadow: none !important;
      transform: none !important;
    }}
    .btn-relay-card.disabled:hover {{
      background: rgba(255, 255, 255, 0.04) !important;
      border-color: rgba(255, 255, 255, 0.1) !important;
      color: var(--text-muted) !important;
      transform: none !important;
    }}

    /* Usability Badges */
    .status-tag {{
      font-size: 0.6875rem;
      font-weight: 700;
      padding: 0.28rem 0.55rem;
      border-radius: 9999px;
      letter-spacing: 0.03em;
      white-space: nowrap;
      flex-shrink: 0;
    }}

    .status-tag.status-ready {{
      background: rgba(5, 150, 105, 0.15);
      color: #10b981;
      border: 1px solid rgba(5, 150, 105, 0.3);
    }}

    .status-tag.status-cooldown {{
      background: rgba(6, 182, 212, 0.15);
      color: #22d3ee;
      border: 1px solid rgba(6, 182, 212, 0.3);
    }}

    .status-tag.status-exhausted {{
      background: rgba(244, 63, 94, 0.18);
      color: #fb7185;
      border: 1px solid rgba(244, 63, 94, 0.35);
    }}

    .status-tag.status-warning,
    .status-tag.status-pending {{
      background: rgba(184, 134, 11, 0.15);
      color: #d4a017;
      border: 1px solid rgba(184, 134, 11, 0.35);
    }}

    .status-tag.status-not-auth {{
      background: rgba(148, 163, 184, 0.15);
      color: #cbd5e1;
      border: 1px solid rgba(148, 163, 184, 0.3);
    }}

    /* Warning Banner for Exhausted Quota */
    .quota-exhausted-banner {{
      background: rgba(244, 63, 94, 0.12);
      border: 1px solid rgba(244, 63, 94, 0.25);
      border-radius: 8px;
      padding: 0.5rem 0.75rem;
      margin-bottom: 0.75rem;
      font-size: 0.75rem;
      color: #fecdd3;
      display: flex;
      align-items: flex-start;
      gap: 0.5rem;
    }}

    /* Metrics Section */
    .metric-block {{
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.04);
      border-radius: 12px;
      padding: 1rem;
      margin-bottom: 0.875rem;
    }}

    .metric-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 0.5rem;
    }}

    .metric-title {{
      font-size: 0.8125rem;
      font-weight: 600;
      color: #cbd5e1;
      display: flex;
      align-items: center;
      gap: 0.4rem;
    }}

    .metric-badge {{
      font-size: 0.6875rem;
      padding: 0.15rem 0.4rem;
      border-radius: 4px;
      font-weight: 700;
      background: rgba(56, 189, 248, 0.15);
      color: var(--accent-blue);
    }}

    .metric-val {{
      font-size: 1.125rem;
      font-weight: 700;
      font-family: 'JetBrains Mono', monospace;
      color: #fff;
    }}

    .progress-bar-wrapper {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
      margin-top: 0.5rem;
      margin-bottom: 0.5rem;
    }}

    .progress-bar-container {{
      flex: 1;
      height: 6px;
      background: rgba(255, 255, 255, 0.06);
      border-radius: 9999px;
      overflow: hidden;
      margin: 0;
    }}

    .progress-bar {{
      height: 100%;
      border-radius: 9999px;
      background: linear-gradient(90deg, #38bdf8, #818cf8);
      transition: width 0.6s ease;
    }}

    .progress-bar.bar-exhausted {{
      background: linear-gradient(90deg, #f43f5e, #fb7185);
    }}

    .progress-bar.bar-warning {{
      background: linear-gradient(90deg, #f59e0b, #fbbf24);
    }}

    .progress-pct {{
      font-size: 0.75rem;
      font-weight: 700;
      font-family: 'JetBrains Mono', monospace;
      color: var(--accent-blue);
      min-width: 36px;
      text-align: right;
    }}

    .progress-pct.pct-exhausted {{
      color: var(--accent-rose);
    }}

    .progress-pct.pct-warning {{
      color: var(--accent-amber);
    }}

    .breakdown-chips {{
      display: flex;
      gap: 0.5rem;
      flex-wrap: wrap;
      margin-top: 0.5rem;
    }}

    .chip {{
      font-size: 0.6875rem;
      padding: 0.2rem 0.5rem;
      border-radius: 6px;
      background: rgba(255, 255, 255, 0.04);
      color: var(--text-muted);
      font-family: 'JetBrains Mono', monospace;
      display: flex;
      align-items: center;
      gap: 0.3rem;
    }}

    .chip strong {{
      color: #e2e8f0;
    }}

    .reset-countdown {{
      margin-top: 0.65rem;
      padding: 0.45rem 0.65rem;
      border-radius: 8px;
      background: rgba(56, 189, 248, 0.08);
      border: 1px solid rgba(56, 189, 248, 0.2);
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 0.75rem;
    }}

    .reset-countdown.ready {{
      background: rgba(16, 185, 129, 0.08);
      border-color: rgba(16, 185, 129, 0.2);
    }}

    /* Modern Pill / Capsule Quota Progress Bar (Vibrant dynamic gradient, clean naked typography) */
    .capsule-meter {{
      position: relative;
      width: 100%;
      margin-bottom: 0.5rem;
    }}

    .capsule-meter:last-child {{
      margin-bottom: 0;
    }}

    .capsule-track {{
      position: relative;
      width: 100%;
      height: 26px;
      border-radius: 9999px;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid rgba(255, 255, 255, 0.1);
      box-shadow: inset 0 1px 3px rgba(0, 0, 0, 0.4);
      overflow: hidden;
      display: flex;
      align-items: center;
      transition: border-color 0.3s ease, box-shadow 0.3s ease;
    }}

    .capsule-track.track-green {{
      border-color: rgba(5, 150, 105, 0.32);
    }}

    .capsule-track.track-yellow {{
      border-color: rgba(184, 134, 11, 0.45);
      box-shadow: inset 0 1px 3px rgba(0, 0, 0, 0.4), 0 0 8px rgba(184, 134, 11, 0.18);
    }}

    .capsule-track.track-red {{
      border-color: rgba(239, 68, 68, 0.5);
      box-shadow: inset 0 1px 3px rgba(0, 0, 0, 0.4), 0 0 10px rgba(239, 68, 68, 0.18);
    }}

    .capsule-track.track-disabled {{
      border-color: rgba(100, 116, 139, 0.2);
    }}

    .capsule-fill {{
      position: absolute;
      top: 0;
      left: 0;
      bottom: 0;
      border-radius: 0;
      transition: width 0.6s cubic-bezier(0.4, 0, 0.2, 1), background 0.3s ease;
      pointer-events: none;
    }}

    .capsule-fill.fill-green {{
      background: linear-gradient(90deg, #064e3b 0%, #047857 55%, #059669 100%);
      box-shadow: 0 0 10px rgba(5, 150, 105, 0.2), inset 0 1px 1px rgba(255, 255, 255, 0.15);
    }}

    .capsule-fill.fill-yellow {{
      background: linear-gradient(90deg, #714e04 0%, #946907 55%, #b8860b 100%);
      box-shadow: 0 0 10px rgba(184, 134, 11, 0.2), inset 0 1px 1px rgba(255, 255, 255, 0.15);
    }}

    .capsule-fill.fill-red {{
      background: linear-gradient(90deg, #e11d48 0%, #f43f5e 60%, #fb7185 100%);
      box-shadow: 0 0 12px rgba(244, 63, 94, 0.28), inset 0 1px 1px rgba(255, 255, 255, 0.3);
    }}

    .capsule-fill.fill-disabled {{
      background: linear-gradient(90deg, #475569 0%, #64748b 100%);
    }}

    .capsule-content {{
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 12px;
      z-index: 2;
      pointer-events: none;
      font-family: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}

    .capsule-tag {{
      font-size: 0.75rem;
      font-weight: 800;
      letter-spacing: 0.04em;
      color: #ffffff;
      text-shadow: 0 1px 2px rgba(0, 0, 0, 0.85), 0 0 3px rgba(0, 0, 0, 0.6);
      flex-shrink: 0;
    }}

    .capsule-center {{
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 0.71875rem;
      font-weight: 600;
      color: rgba(255, 255, 255, 0.95);
      text-shadow: 0 1px 2px rgba(0, 0, 0, 0.85), 0 0 3px rgba(0, 0, 0, 0.6);
      white-space: nowrap;
    }}

    .capsule-pct {{
      font-size: 0.8125rem;
      font-weight: 800;
      color: #ffffff;
      text-shadow: 0 1px 2px rgba(0, 0, 0, 0.85), 0 0 3px rgba(0, 0, 0, 0.6);
      flex-shrink: 0;
    }}

    /* Granular Models Quota Section */
    .models-container {{
      display: flex;
      flex-direction: column;
      gap: 0.5rem;
      margin-bottom: 0.875rem;
    }}

    .model-quota-block {{
      background: rgba(255, 255, 255, 0.025);
      border: 1px solid rgba(255, 255, 255, 0.06);
      border-radius: 10px;
      padding: 0.45rem 0.6rem;
      transition: border-color 0.2s ease, background 0.2s ease;
    }}

    .model-quota-block:hover {{
      border-color: rgba(255, 255, 255, 0.12);
      background: rgba(255, 255, 255, 0.04);
    }}

    .model-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 0.35rem;
      line-height: 1.2;
    }}

    .model-name-group {{
      display: flex;
      align-items: center;
      gap: 5px;
      min-width: 0;
      flex: 1;
    }}

    .model-icon {{
      font-size: 0.8rem;
      line-height: 1;
      flex-shrink: 0;
    }}

    .model-name {{
      font-size: 0.75rem;
      font-weight: 700;
      color: #f1f5f9;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      letter-spacing: -0.01em;
    }}

    .model-badge {{
      font-size: 0.5625rem;
      font-weight: 700;
      text-transform: uppercase;
      padding: 1px 4px;
      border-radius: 4px;
      letter-spacing: 0.02em;
      line-height: 1.1;
      flex-shrink: 0;
    }}

    .model-badge.tag-new {{
      background: rgba(56, 189, 248, 0.2);
      color: #38bdf8;
      border: 1px solid rgba(56, 189, 248, 0.35);
    }}

    .model-badge.tag-notice {{
      background: rgba(245, 158, 11, 0.2);
      color: #fbbf24;
      border: 1px solid rgba(245, 158, 11, 0.35);
    }}

    .model-badge.tag-thinking {{
      background: rgba(168, 85, 247, 0.2);
      color: #c084fc;
      border: 1px solid rgba(168, 85, 247, 0.35);
    }}

    .model-capsules {{
      display: flex;
      flex-direction: column;
      gap: 3px;
    }}

    .model-capsules .capsule-meter {{
      margin-bottom: 0;
    }}

    .model-capsules .capsule-track {{
      height: 22px;
      border-radius: 6px;
    }}

    .model-capsules .capsule-content {{
      padding: 0 8px;
    }}

    .model-capsules .capsule-tag {{
      font-size: 0.6875rem;
      font-weight: 800;
    }}

    .model-capsules .capsule-center {{
      font-size: 0.6875rem;
      gap: 4px;
    }}

    .model-capsules .capsule-pct {{
      font-size: 0.75rem;
      font-weight: 800;
    }}

    /* Sparkline Bar Chart */
    .chart-container {{
      margin-top: 0.75rem;
      display: flex;
      align-items: flex-end;
      gap: 4px;
      height: 48px;
      padding-top: 4px;
    }}

    .bar-col {{
      flex: 1;
      display: flex;
      flex-direction: column;
      align-items: center;
      height: 100%;
      justify-content: flex-end;
      position: relative;
    }}

    .bar {{
      width: 100%;
      background: rgba(56, 189, 248, 0.35);
      border-radius: 3px 3px 0 0;
      transition: all 0.3s ease;
      min-height: 2px;
    }}

    .bar-col:hover .bar {{
      background: var(--accent-blue);
      box-shadow: 0 0 8px rgba(56, 189, 248, 0.6);
    }}

    .bar-date {{
      font-size: 0.5625rem;
      color: #64748b;
      margin-top: 4px;
      font-family: 'JetBrains Mono', monospace;
    }}

    .acc-footer {{
      margin-top: auto;
      padding-top: 0.75rem;
      border-top: 1px solid rgba(255, 255, 255, 0.05);
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 0.5rem;
      flex-wrap: nowrap;
    }}

    .pid-tag {{
      font-size: 0.6875rem;
      font-family: 'JetBrains Mono', monospace;
      color: var(--text-muted);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}

    .pid-tag.active {{
      color: var(--accent-green);
    }}

    .alias-pill {{
      font-size: 0.6875rem;
      font-family: 'JetBrains Mono', monospace;
      color: var(--accent-blue);
      background: rgba(56, 189, 248, 0.08);
      border: 1px solid rgba(56, 189, 248, 0.2);
      border-radius: 4px;
      padding: 2px 6px;
      white-space: nowrap;
      flex-shrink: 0;
    }}

    /* Activity & Trend Combined Section */
    .activity-section {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 16px;
      padding: 1.5rem;
      backdrop-filter: blur(12px);
      margin-bottom: 2.5rem;
    }}

    .activity-top-bar {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 1.25rem;
      flex-wrap: wrap;
      gap: 1rem;
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
      padding-bottom: 1rem;
    }}

    .remote-peers-bar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 0.6rem;
      margin-bottom: 1rem;
      padding: 0.55rem 0.85rem;
      border-radius: 10px;
      background: rgba(56, 189, 248, 0.05);
      border: 1px solid rgba(56, 189, 248, 0.16);
      font-size: 0.78rem;
    }}

    .remote-peers-list {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.5rem;
    }}

    .peer-pill {{
      display: inline-flex;
      align-items: center;
      gap: 0.4rem;
      padding: 0.22rem 0.6rem;
      border-radius: 999px;
      background: rgba(15, 23, 42, 0.75);
      border: 1px solid rgba(255, 255, 255, 0.1);
      color: #e2e8f0;
      font-size: 0.75rem;
    }}

    .peer-pill.online {{ border-color: rgba(16, 185, 129, 0.4); }}
    .peer-pill.offline {{ border-color: rgba(148, 163, 184, 0.28); color: #94a3b8; }}

    .peer-dot {{
      width: 7px;
      height: 7px;
      border-radius: 50%;
      display: inline-block;
      flex-shrink: 0;
    }}

    .peer-dot.online {{ background: #10b981; box-shadow: 0 0 6px rgba(16, 185, 129, 0.7); }}
    .peer-dot.offline {{ background: #64748b; }}

    .peer-sync-btn {{
      padding: 0.25rem 0.65rem;
      border-radius: 7px;
      border: 1px solid rgba(56, 189, 248, 0.35);
      background: rgba(56, 189, 248, 0.12);
      color: #7dd3fc;
      cursor: pointer;
      font-size: 0.75rem;
      font-weight: 600;
      transition: all 0.15s ease;
    }}

    .peer-sync-btn:hover {{ background: rgba(56, 189, 248, 0.22); color: #fff; }}
    .peer-sync-btn:disabled {{ opacity: 0.6; cursor: wait; }}

    .activity-split-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 1.25rem;
      align-items: stretch;
      min-width: 0;
    }}

    @media (max-width: 1024px) {{
      .activity-split-grid {{
        grid-template-columns: 1fr;
      }}
    }}

    .activity-pane {{
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.05);
      border-radius: 12px;
      padding: 1.25rem;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      min-height: 295px;
      min-width: 0;
      overflow: hidden;
    }}

    .pane-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 1rem;
      flex-wrap: wrap;
      gap: 0.5rem;
    }}

    .pane-title {{
      font-size: 0.875rem;
      font-weight: 700;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 0.5rem;
    }}

    /* Range Selector Buttons */
    .range-selector {{
      display: flex;
      background: rgba(0, 0, 0, 0.35);
      border-radius: 8px;
      padding: 2px;
      gap: 2px;
      border: 1px solid var(--card-border);
    }}

    .range-btn {{
      background: transparent;
      border: none;
      color: var(--text-muted);
      font-size: 0.6875rem;
      font-weight: 600;
      padding: 0.25rem 0.6rem;
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.2s ease;
    }}

    .range-btn:hover {{
      color: #fff;
    }}

    .range-btn.active {{
      background: var(--accent-blue);
      color: #090d16;
      font-weight: 700;
    }}

    /* Heatmap Layout */
    .heatmap-scroll-wrapper {{
      height: 160px;
      min-height: 160px;
      max-height: 160px;
      display: flex;
      align-items: center;
      overflow-x: auto;
      padding: 0.25rem 0;
    }}

    .heatmap-grid-layout {{
      display: inline-flex;
      flex-direction: column;
      gap: 6px;
    }}

    .heatmap-body {{
      display: flex;
      gap: 6px;
    }}

    .heatmap-days-labels {{
      display: flex;
      flex-direction: column;
      gap: 4px;
      font-size: 0.625rem;
      color: #64748b;
      padding-top: 1px;
      width: 20px;
    }}

    .heatmap-days-labels span {{
      height: 14px;
      line-height: 14px;
      text-align: right;
    }}

    .heatmap-weeks-container {{
      display: flex;
      gap: 4px;
    }}

    .heatmap-week-col {{
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}

    .heatmap-cell {{
      width: 14px;
      height: 14px;
      border-radius: 3px;
      background: #1e293b;
      cursor: pointer;
      transition: transform 0.15s ease, box-shadow 0.15s ease;
      position: relative;
    }}

    .heatmap-cell:hover {{
      transform: scale(1.35);
      z-index: 10;
      box-shadow: 0 0 10px rgba(56, 189, 248, 0.6);
    }}

    .heatmap-cell.level-0 {{ background: #182234; }}
    .heatmap-cell.level-1 {{ background: #064e3b; }}
    .heatmap-cell.level-2 {{ background: #047857; }}
    .heatmap-cell.level-3 {{ background: #10b981; }}
    .heatmap-cell.level-4 {{ background: #34d399; box-shadow: 0 0 6px rgba(52, 211, 153, 0.5); }}

    .heatmap-cell.today-cell {{
      outline: 2px solid var(--accent-cyan);
      outline-offset: 1px;
      box-shadow: 0 0 8px rgba(6, 182, 212, 0.85);
      z-index: 5;
    }}

    /* Trend Curve Chart */
    .trend-chart-wrapper {{
      position: relative;
      height: 160px;
      min-height: 160px;
      max-height: 160px;
      width: 100%;
      display: flex;
      align-items: center;
    }}

    .trend-chart-svg {{
      width: 100%;
      height: 100%;
      display: block;
      overflow: visible;
    }}

    .trend-point {{
      cursor: pointer;
      transition: r 0.2s ease, fill 0.2s ease;
    }}

    .trend-point:hover {{
      r: 6;
      fill: #fff;
      stroke: var(--accent-blue);
      stroke-width: 3;
    }}

    /* Unified Bottom Metrics Row & Chips for Both Panes */
    .pane-metrics-row {{
      display: flex;
      gap: 0.4rem;
      flex-wrap: wrap;
      margin-top: auto;
      padding-top: 0.85rem;
      border-top: 1px solid rgba(255, 255, 255, 0.06);
      align-items: center;
      overflow-x: auto;
    }}

    .metric-chip {{
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 7px;
      padding: 0.32rem 0.6rem;
      font-size: 0.6875rem;
      color: var(--text-muted);
      display: inline-flex;
      align-items: center;
      gap: 0.35rem;
      transition: all 0.2s ease;
      white-space: nowrap;
    }}

    .metric-chip:hover {{
      background: rgba(255, 255, 255, 0.06);
      border-color: rgba(255, 255, 255, 0.16);
    }}

    .metric-chip strong {{
      color: #fff;
      font-family: 'JetBrains Mono', monospace;
      font-weight: 600;
    }}

    .metric-chip.highlight-cyan {{
      background: rgba(6, 182, 212, 0.12);
      border-color: rgba(6, 182, 212, 0.35);
      color: #e0f2fe;
    }}

    .metric-chip.highlight-cyan strong {{
      color: var(--accent-cyan);
      font-weight: 700;
    }}

    .metric-chip .chip-sub {{
      font-size: 0.625rem;
      color: var(--text-muted);
    }}

    .metric-chip.highlight-cyan .chip-sub {{
      color: var(--accent-cyan);
      opacity: 0.85;
    }}

    /* Floating Tooltip */
    #heatmap-tooltip {{
      position: fixed;
      display: none;
      background: rgba(15, 23, 42, 0.95);
      border: 1px solid rgba(56, 189, 248, 0.35);
      border-radius: 10px;
      padding: 0.75rem 1rem;
      color: #fff;
      font-size: 0.75rem;
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.6);
      pointer-events: none;
      z-index: 1000;
      backdrop-filter: blur(12px);
      min-width: 190px;
    }}

    /* Detailed Table Section */
    .section-title {{
      font-size: 1.25rem;
      font-weight: 700;
      margin-bottom: 1rem;
      display: flex;
      align-items: center;
      gap: 0.5rem;
    }}

    .table-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 16px;
      overflow-x: auto;
      backdrop-filter: blur(12px);
      margin-bottom: 3rem;
    }}

    .btn-table-expand {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 8px 24px;
      font-size: 0.8125rem;
      font-weight: 600;
      color: var(--accent-blue);
      background: rgba(59, 130, 246, 0.08);
      border: 1px solid rgba(59, 130, 246, 0.25);
      border-radius: 8px;
      cursor: pointer;
      transition: all 0.2s ease;
    }}

    .btn-table-expand:hover {{
      background: rgba(59, 130, 246, 0.16);
      border-color: rgba(59, 130, 246, 0.45);
      transform: translateY(-1px);
    }}

    table {{

      width: 100%;
      border-collapse: collapse;
      text-align: left;
      font-size: 0.8125rem;
    }}

    th {{
      background: rgba(255, 255, 255, 0.03);
      padding: 0.875rem 1rem;
      font-weight: 600;
      color: var(--text-muted);
      border-bottom: 1px solid var(--card-border);
      text-transform: uppercase;
      font-size: 0.6875rem;
      letter-spacing: 0.05em;
    }}

    td {{
      padding: 0.875rem 1rem;
      border-bottom: 1px solid rgba(255, 255, 255, 0.04);
      color: #cbd5e1;
    }}

    tr:hover td {{
      background: rgba(255, 255, 255, 0.02);
    }}

    .mono {{
      font-family: 'JetBrains Mono', monospace;
    }}

    /* Filter tabs */
    .tabs {{
      display: flex;
      gap: 0.5rem;
      margin-bottom: 1rem;
      overflow-x: auto;
      padding-bottom: 0.5rem;
    }}

    .tab-btn {{
      padding: 0.4rem 0.85rem;
      border-radius: 8px;
      font-size: 0.75rem;
      font-weight: 600;
      border: 1px solid var(--card-border);
      background: var(--card-bg);
      color: var(--text-muted);
      cursor: pointer;
      transition: all 0.2s;
    }}

    .tab-btn.active {{
      background: rgba(56, 189, 248, 0.15);
      border-color: rgba(56, 189, 248, 0.3);
      color: var(--accent-blue);
    }}

    /* Relay Button & Modal */
    .btn-relay {{
      background: linear-gradient(135deg, #0ea5e9, #0284c7);
      color: #fff;
      border: none;
      border-radius: 6px;
      padding: 0.3rem 0.65rem;
      font-size: 0.75rem;
      font-weight: 700;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 0.35rem;
      transition: all 0.2s ease;
      box-shadow: 0 2px 6px rgba(14, 165, 233, 0.3);
      white-space: nowrap;
    }}
    .btn-relay:hover {{
      background: linear-gradient(135deg, #38bdf8, #0ea5e9);
      box-shadow: 0 4px 12px rgba(56, 189, 248, 0.4);
      transform: translateY(-1px);
    }}
    .btn-relay-quick {{
      background: rgba(234, 179, 8, 0.2);
      border: 1px solid rgba(234, 179, 8, 0.4);
      color: #fef08a;
      border-radius: 4px;
      padding: 0.2rem 0.5rem;
      font-size: 0.6875rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.2s ease;
      white-space: nowrap;
    }}
    .btn-relay-quick:hover {{
      background: rgba(234, 179, 8, 0.35);
      color: #fff;
    }}
    .btn-relay-quick.disabled {{
      background: rgba(255, 255, 255, 0.04) !important;
      border: 1px solid rgba(255, 255, 255, 0.1) !important;
      color: var(--text-muted) !important;
      opacity: 0.4 !important;
      cursor: not-allowed !important;
      pointer-events: auto !important;
      box-shadow: none !important;
      transform: none !important;
    }}
    .btn-relay-quick.disabled:hover {{
      background: rgba(255, 255, 255, 0.04) !important;
      border-color: rgba(255, 255, 255, 0.1) !important;
      color: var(--text-muted) !important;
      transform: none !important;
    }}
    .modal-overlay {{
      position: fixed;
      top: 0;
      left: 0;
      width: 100vw;
      height: 100vh;
      background: rgba(9, 13, 22, 0.85);
      backdrop-filter: blur(8px);
      z-index: 1000;
      display: none;
      align-items: center;
      justify-content: center;
      padding: 1.5rem;
    }}
    .modal-card {{
      background: #0f172a;
      border: 1px solid rgba(255, 255, 255, 0.12);
      border-radius: 16px;
      width: 100%;
      max-width: 580px;
      box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.75);
      padding: 1.75rem;
      position: relative;
    }}
    .modal-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 1.25rem;
      padding-bottom: 0.75rem;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    }}
    .modal-title {{
      font-size: 1.1rem;
      font-weight: 700;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 0.5rem;
    }}
    .modal-close-btn {{
      background: transparent;
      border: none;
      color: var(--text-muted);
      font-size: 1.25rem;
      cursor: pointer;
      line-height: 1;
    }}
    .modal-close-btn:hover {{
      color: #fff;
    }}
    .relay-item {{
      padding: 0.75rem 1rem;
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.06);
      border-radius: 8px;
      margin-bottom: 0.6rem;
      display: flex;
      justify-content: space-between;
      align-items: center;
      cursor: pointer;
      transition: all 0.2s ease;
    }}
    .relay-item:hover, .relay-item.selected {{
      background: rgba(56, 189, 248, 0.08);
      border-color: rgba(56, 189, 248, 0.4);
    }}
    .relay-item.disabled {{
      opacity: 0.45 !important;
      cursor: not-allowed !important;
      border: 1px dashed rgba(239, 68, 68, 0.3) !important;
      background: rgba(239, 68, 68, 0.03) !important;
      box-shadow: none !important;
      transform: none !important;
    }}
    .relay-item.disabled:hover {{
      border-color: rgba(239, 68, 68, 0.3) !important;
      background: rgba(239, 68, 68, 0.03) !important;
      transform: none !important;
    }}
    .relay-cmd-box {{
      background: #020617;
      border: 1px solid rgba(255, 255, 255, 0.1);
      border-radius: 8px;
      padding: 0.75rem 1rem;
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.8125rem;
      color: #38bdf8;
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-top: 1rem;
    }}
    .btn-copy-cmd {{
      background: rgba(255, 255, 255, 0.1);
      border: none;
      color: #fff;
      border-radius: 4px;
      padding: 0.25rem 0.5rem;
      font-size: 0.75rem;
      cursor: pointer;
    }}
    .btn-copy-cmd:hover {{
      background: var(--accent-blue);
      color: #090d16;
    }}

    /* Relay Transfer Animation */
    .relay-anim-container {{
      margin: 0.75rem 0 1rem 0;
      padding: 1.1rem 0.85rem;
      background: radial-gradient(circle at 50% 50%, rgba(15, 23, 42, 0.95), rgba(2, 6, 23, 0.98));
      border: 1px solid rgba(56, 189, 248, 0.35);
      border-radius: 12px;
      box-shadow: 0 0 25px rgba(56, 189, 248, 0.12) inset;
      position: relative;
      overflow: hidden;
      display: none;
    }}
    .relay-anim-flex {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      position: relative;
      z-index: 2;
    }}
    .relay-node {{
      display: flex;
      flex-direction: column;
      align-items: center;
      width: 95px;
      text-align: center;
    }}
    .relay-node-badge {{
      width: 44px;
      height: 44px;
      border-radius: 50%;
      background: rgba(30, 41, 59, 0.9);
      border: 2px solid rgba(56, 189, 248, 0.4);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 1.25rem;
      transition: all 0.35s ease;
      box-shadow: 0 0 12px rgba(56, 189, 248, 0.2);
    }}
    .relay-node-src .relay-node-badge {{
      border-color: #38bdf8;
      animation: pulse-src-glow 1.4s infinite alternate ease-in-out;
    }}
    .relay-node-dst .relay-node-badge {{
      border-color: rgba(255, 255, 255, 0.2);
    }}
    .relay-node-dst.active .relay-node-badge {{
      border-color: #34d399;
      background: rgba(16, 185, 129, 0.2);
      box-shadow: 0 0 20px rgba(52, 211, 153, 0.7);
      transform: scale(1.1);
    }}
    .relay-node-name {{
      font-weight: 700;
      font-size: 0.8125rem;
      color: #fff;
      margin-top: 0.4rem;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      max-width: 100%;
    }}
    .relay-node-sub {{
      font-size: 0.6875rem;
      color: var(--text-muted);
      margin-top: 2px;
    }}
    .relay-beam-wrapper {{
      flex: 1;
      margin: 0 0.8rem;
      display: flex;
      flex-direction: column;
      align-items: center;
      position: relative;
    }}
    .relay-beam-track {{
      width: 100%;
      height: 6px;
      background: rgba(255, 255, 255, 0.08);
      border-radius: 3px;
      position: relative;
      overflow: visible;
    }}
    .relay-beam-progress {{
      position: absolute;
      left: 0;
      top: 0;
      height: 100%;
      width: 0%;
      background: linear-gradient(90deg, #38bdf8, #818cf8, #34d399);
      border-radius: 3px;
      box-shadow: 0 0 12px rgba(56, 189, 248, 0.8);
      transition: width 0.3s ease;
    }}
    .relay-beam-spark {{
      position: absolute;
      top: -11px;
      left: 0%;
      transform: translateX(-50%);
      font-size: 1.15rem;
      transition: left 0.3s ease;
      filter: drop-shadow(0 0 6px #fef08a);
      animation: spark-wobble 0.7s infinite alternate ease-in-out;
    }}
    .relay-beam-msg {{
      font-size: 0.72rem;
      color: #cbd5e1;
      margin-top: 0.65rem;
      font-weight: 500;
      text-align: center;
      min-height: 1.1rem;
    }}
    @keyframes pulse-src-glow {{
      from {{ box-shadow: 0 0 8px rgba(56, 189, 248, 0.2); }}
      to {{ box-shadow: 0 0 20px rgba(56, 189, 248, 0.6); }}
    }}
    @keyframes spark-wobble {{
      from {{ transform: translateX(-50%) rotate(-6deg) scale(0.95); }}
      to {{ transform: translateX(-50%) rotate(6deg) scale(1.1); }}
    }}

    /* Switch Toggle */
    .switch {{
      position: relative;
      display: inline-block;
      width: 44px;
      height: 24px;
    }}
    .switch input {{
      opacity: 0;
      width: 0;
      height: 0;
    }}
    .toggle-slider {{
      position: absolute;
      cursor: pointer;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background-color: #334155;
      transition: .3s;
      border-radius: 24px;
    }}
    .toggle-slider:before {{
      position: absolute;
      content: "";
      height: 18px;
      width: 18px;
      left: 3px;
      bottom: 3px;
      background-color: white;
      transition: .3s;
      border-radius: 50%;
    }}
    input:checked + .toggle-slider {{
      background-color: var(--accent-green);
    }}
    input:checked + .toggle-slider:before {{
      transform: translateX(20px);
    }}

    /* Modal Large */
    .modal-card.modal-lg {{
      max-width: 840px;
      max-height: 88vh;
      overflow-y: auto;
    }}

    /* Policy Guide Flow */
    .policy-flow {{
      display: flex;
      flex-direction: column;
      gap: 0.85rem;
      margin-top: 1rem;
    }}
    .policy-card {{
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 12px;
      padding: 1.1rem 1.25rem;
      position: relative;
      transition: all 0.2s ease;
    }}
    .policy-card:hover {{
      border-color: rgba(56, 189, 248, 0.35);
      background: rgba(255, 255, 255, 0.05);
    }}
    .policy-card-header {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
      margin-bottom: 0.5rem;
    }}
    .policy-badge {{
      font-size: 0.6875rem;
      font-weight: 800;
      padding: 0.2rem 0.55rem;
      border-radius: 6px;
      letter-spacing: 0.05em;
      text-transform: uppercase;
    }}
    .badge-p1 {{ background: rgba(56, 189, 248, 0.2); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.3); }}
    .badge-p2 {{ background: rgba(168, 85, 247, 0.2); color: #c084fc; border: 1px solid rgba(168, 85, 247, 0.3); }}
    .badge-p3 {{ background: rgba(16, 185, 129, 0.2); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); }}
    .badge-p4 {{ background: rgba(245, 158, 11, 0.2); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.3); }}
    .badge-p5 {{ background: rgba(244, 63, 94, 0.2); color: #fb7185; border: 1px solid rgba(244, 63, 94, 0.3); }}
    .policy-title {{
      font-size: 0.9375rem;
      font-weight: 700;
      color: #fff;
    }}
    .policy-desc {{
      font-size: 0.8125rem;
      color: #cbd5e1;
      line-height: 1.6;
    }}
    .policy-desc ul {{
      margin-left: 1.25rem;
      margin-top: 0.4rem;
    }}
    .policy-desc li {{
      margin-bottom: 0.3rem;
    }}
    .policy-arrow {{
      text-align: center;
      color: var(--accent-blue);
      font-size: 1.25rem;
      line-height: 1;
      opacity: 0.7;
    }}
  </style>
</head>
<body>
  <div class="container">
    <!-- Tooltip element -->
    <div id="heatmap-tooltip"></div>

    <!-- Header -->
    <header>
      <div class="logo-area">
        <div class="logo-badge">
          <svg viewBox="0 0 24 24">
            <path d="M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5"/>
          </svg>
        </div>
        <div class="brand-info">
          <div class="brand-row">
            <span class="brand-name mono">agy-multi</span>
            <span class="brand-sep">/</span>
            <h1 class="brand-title" id="dash-title">多账号监控看板</h1>
          </div>
          <p class="subtitle" id="dash-subtitle">Google AI Pro 多环境并发隔离 • 配额智能接管与 Token 分析</p>
        </div>
      </div>
      <div class="header-actions">
        <div class="badge-live" id="live-badge" title="Click to pause/resume auto-refresh" onclick="toggleAutoRefresh()" style="cursor:pointer;user-select:none">
          <span class="dot"></span>
          <span id="txt-live">实时监控中</span>
          <span id="txt-refresh-timer" class="mono" style="font-size:0.6875rem;opacity:0.8;margin-left:2px">(60s)</span>
        </div>
        <button class="btn" id="lang-btn" onclick="toggleLang()" style="display:inline-flex;align-items:center;gap:6px">
          <span>🌐</span>
          <span id="lang-btn-text">English</span>
        </button>
        <button class="btn" id="mask-email-btn" onclick="toggleEmailMask()" style="display:inline-flex;align-items:center;gap:6px">
          <span id="mask-email-icon">🙈</span>
          <span id="txt-mask-email">邮箱打码</span>
        </button>
        <button class="btn" id="accounts-view-btn" onclick="toggleAccountAdmin()" style="display:inline-flex;align-items:center;gap:6px">
          <span>☰</span>
          <span id="txt-accounts-btn">账号清单</span>
        </button>
        <button class="btn" onclick="openPolicyModal()" style="display:inline-flex;align-items:center;gap:6px">
          <span>📖</span>
          <span id="txt-policy-btn">接管策略</span>
        </button>
        <button class="btn" onclick="openConfigModal()" style="display:inline-flex;align-items:center;gap:6px">
          <span>⚙️</span>
          <span id="txt-config-btn">接管设置</span>
        </button>
        <button class="btn" onclick="location.reload()">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/>
          </svg>
          <span id="txt-refresh">刷新</span>
        </button>
        <button class="btn" onclick="exportData()">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"/>
          </svg>
          <span id="txt-export">导出 JSON</span>
        </button>
      </div>
    </header>

    <!-- Global Ribbon -->
    <div class="ribbon">
      <div class="stat-card">
        <div class="stat-label" id="lbl-stat-accounts">总监控账号状态</div>
        <div class="stat-value" id="total-accounts">4 <span class="stat-unit" id="unit-profiles">个 Profile</span></div>
        <div class="stat-sub stat-sub-grid">
          <span><span id="lbl-ready">满额就绪:</span> <strong style="color:var(--accent-green)" id="usable-count">0</strong></span>
          <span><span id="lbl-exhausted">周额耗尽:</span> <strong style="color:var(--accent-rose)" id="exhausted-count">0</strong></span>
          <span><span id="lbl-buffer">保底余量:</span> <strong style="color:var(--accent-cyan);cursor:pointer;" id="buffer-pct" onclick="openConfigModal()" title="点击修改保底余量">0%</strong></span>
          <span><span id="lbl-auto-relay-stat">自动接管:</span> <strong style="color:var(--accent-green);cursor:pointer;" id="auto-relay-stat" onclick="openConfigModal()" title="点击切换接管设置">开启</strong></span>
        </div>
      </div>
      <div class="stat-card">
        <div class="stat-label" id="lbl-stat-5h">近 5 小时全账号消耗</div>
        <div class="stat-value" id="total-5h-tokens">-- <span class="stat-unit">Tokens</span></div>
        <div class="stat-sub">
          <span><span id="lbl-5h-reqs">总请求:</span> <strong id="total-5h-reqs">--</strong> <span class="unit-times">次</span></span>
          <span><span id="lbl-5h-thinking">思维:</span> <strong id="total-5h-thinking">--</strong></span>
        </div>
      </div>
      <div class="stat-card">
        <div class="stat-label" id="lbl-stat-7d">近 7 天全账号消耗</div>
        <div class="stat-value" id="total-7d-tokens">-- <span class="stat-unit">Tokens</span></div>
        <div class="stat-sub">
          <span><span id="lbl-7d-reqs">总请求:</span> <strong id="total-7d-reqs">--</strong> <span class="unit-times">次</span></span>
          <span><span id="lbl-7d-window-desc">统计窗口:</span> <strong style="color:var(--accent-cyan)" id="lbl-7d-window">7天持续滑动</strong></span>
        </div>
      </div>
      <div class="stat-card">
        <div class="stat-label" id="lbl-stat-all">全周期总请求与 Token</div>
        <div class="stat-value" id="total-all-tokens">-- <span class="stat-unit">Tokens</span></div>
        <div class="stat-sub">
          <span><span id="lbl-all-reqs">总模型调用:</span> <strong id="total-all-reqs">--</strong> <span class="unit-times">次</span></span>
          <span><span id="lbl-all-updated">更新时间:</span> <span id="gen-time">--</span></span>
        </div>
      </div>
    </div>

    <div id="account-admin" class="table-card" style="display:none;margin-bottom:1.25rem">
      <div class="section-title" style="margin-bottom:0.75rem">
        <span id="txt-accounts-title">账号清单</span>
        <span id="txt-accounts-hint" style="font-size:0.75rem;font-weight:500;color:var(--text-muted)"></span>
      </div>
      <table>
        <thead>
          <tr>
            <th id="th-admin-acc">账号</th>
            <th id="th-admin-email">邮箱</th>
            <th id="th-admin-tier">订阅档</th>
            <th id="th-admin-login">登录</th>
            <th id="th-admin-region">地区</th>
            <th id="th-admin-board">额度看板</th>
          </tr>
        </thead>
        <tbody id="account-admin-body"></tbody>
      </table>
    </div>

    <div id="quota-view">
    <!-- Accounts Grid -->
    <div class="accounts-grid" id="accounts-container">
      <!-- Injected by JavaScript -->
    </div>

    <!-- Activity Heatmap & Trend Chart Section -->
    <div class="activity-section">
      <div class="activity-top-bar">
        <div class="section-title" style="margin-bottom:0">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect>
            <line x1="16" y1="2" x2="16" y2="6"></line>
            <line x1="8" y1="2" x2="8" y2="6"></line>
            <line x1="3" y1="10" x2="21" y2="10"></line>
          </svg>
          <span id="txt-act-title">每日 Token 活跃度与用量走势</span>
        </div>

        <div class="tabs heatmap-tabs" id="heatmap-tabs" style="margin-bottom:0">
          <button class="tab-btn active" id="btn-tab-all" onclick="switchAccountView('all', this)">全部账号合并</button>
          <!-- Account tab buttons injected by JS -->
        </div>
      </div>

      <div id="remote-peers-bar" class="remote-peers-bar" style="display:none"></div>

      <!-- Split Grid: Left = Calendar Heatmap, Right = Trend Curve Chart -->
      <div class="activity-split-grid">
        <!-- Left: Heatmap -->
        <div class="activity-pane heatmap-pane">
          <div class="pane-header">
            <span class="pane-title" id="txt-cal-title">📅 活跃日历</span>
            <div class="range-selector" id="heatmap-range-selector">
              <button class="range-btn" id="btn-range-current" onclick="setHeatmapRange('current', this)">本周 (当前列)</button>
              <button class="range-btn" id="btn-range-4w" onclick="setHeatmapRange('4w', this)">近4周</button>
              <button class="range-btn active" id="btn-range-all" onclick="setHeatmapRange('all', this)">全部</button>
            </div>
          </div>
          <div class="heatmap-scroll-wrapper">
            <div class="heatmap-grid-layout" id="heatmap-grid-container">
              <!-- Injected by JavaScript -->
            </div>
          </div>
          <div class="pane-metrics-row" id="heatmap-summary-chips">
            <!-- Summary chips injected by JS -->
          </div>
        </div>

        <!-- Right: Trend Curve Chart -->
        <div class="activity-pane trend-pane">
          <div class="pane-header" style="flex-wrap:wrap;gap:0.4rem">
            <span class="pane-title" id="txt-trend-title">📈 Token 消耗走势曲线</span>
            <div style="display:flex;gap:0.35rem;align-items:center;flex-wrap:wrap">
              <div class="range-selector" id="dimension-selector">
                <button class="range-btn active" id="btn-dim-total" onclick="setTrendDimension('total', this)">总计</button>
                <button class="range-btn" id="btn-dim-models" onclick="setTrendDimension('models', this)">按模型</button>
                <button class="range-btn" id="btn-dim-rw" onclick="setTrendDimension('breakdown', this)">读/写/缓存</button>
                <button class="range-btn" id="btn-dim-thinking" onclick="setTrendDimension('thinking', this)">思考/输出</button>
              </div>
              <div class="range-selector" id="scale-selector">
                <button class="range-btn active" id="btn-scale-linear" onclick="setTrendScale('linear', this)">线性</button>
                <button class="range-btn" id="btn-scale-log" onclick="setTrendScale('log', this)">对数</button>
              </div>
              <div class="range-selector" id="trend-range-selector">
                <button class="range-btn" id="btn-trend-today" onclick="setTrendRange('today', this)">今日按时</button>
                <button class="range-btn" id="btn-trend-7d" onclick="setTrendRange('7d', this)">近7天</button>
                <button class="range-btn" id="btn-trend-14d" onclick="setTrendRange('14d', this)">近14天</button>
                <button class="range-btn active" id="btn-trend-sep" onclick="setTrendRange('sep', this)">9月至今</button>
                <button class="range-btn" id="btn-trend-all" onclick="setTrendRange('all', this)">全部</button>
              </div>
            </div>
          </div>

          <div class="trend-chart-wrapper" id="trend-chart-wrapper">
            <!-- Injected by JavaScript -->
          </div>

          <div class="pane-metrics-row" id="trend-stats-footer">
            <!-- Injected by JavaScript -->
          </div>
        </div>
      </div>
    </div>

    <!-- Detailed Conversations Table -->
    <div class="section-title" style="margin-top: 1rem;">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
        <polyline points="14 2 14 8 20 8"/>
        <line x1="16" y1="13" x2="8" y2="13"/>
        <line x1="16" y1="17" x2="8" y2="17"/>
      </svg>
      <span id="txt-detail-title">近期会话与 Token 详细明细</span>
    </div>

    <div class="tabs" id="account-tabs">
      <button class="tab-btn active" id="btn-tab-table-all" onclick="filterTable('all')">全部账号</button>
      <!-- Injected by JavaScript -->
    </div>

    <div class="table-card">
      <table>
        <thead>
          <tr>
            <th id="th-acc">账号</th>
            <th id="th-sess">会话 ID / 标题</th>
            <th id="th-active">最后活跃时间</th>
            <th id="th-reqs">请求次数</th>
            <th id="th-prompt">输入 (Prompt)</th>
            <th id="th-cached">缓存 (Cached)</th>
            <th id="th-think">思维 (Thinking)</th>
            <th id="th-out">生成 (Output)</th>
            <th id="th-tot">总 Token 消耗</th>
          </tr>
        </thead>
        <tbody id="detailed-table-body">
          <!-- Injected by JavaScript -->
        </tbody>
      </table>
      <div id="table-expand-wrapper" style="display: none; padding: 14px; text-align: center; border-top: 1px solid var(--card-border); background: rgba(15, 23, 42, 0.3);">
        <button id="btn-table-expand" class="btn-table-expand" onclick="toggleTableExpand()">
          <span id="btn-table-expand-text">展开更多会话</span>
        </button>
      </div>
    </div>

    </div>
  </div>

  <script>
    const data = {json_data};

    const I18N = {{
      zh: {{
        title: "多账号监控看板",
        subtitle: "Google AI Pro 多环境并发隔离 • 配额智能接管与 Token 分析",
        live: "实时监控中",
        langBtn: "English",
        refresh: "刷新",
        export: "导出 JSON",
        accountsBtn: "账号清单",
        accountsTitle: "账号清单",
        accountsHint: "取消勾选后，该账号不再出现在额度看板和汇总里。地区受限的账号默认不进看板。",
        colAccount: "账号",
        colEmail: "邮箱",
        colTier: "订阅档",
        colLogin: "登录",
        colRegion: "地区",
        colOnBoard: "额度看板",
        loggedIn: "已登录",
        regionYes: "受限",
        regionNo: "正常",
        tierUnknown: "未知",
        backToBoard: "返回看板",
        totalAccounts: "总监控账号状态",
        unitProfiles: "个 Profile",
        readyCount: "满额就绪:",
        exhaustedCount: "周额耗尽:",
        lblBuffer: "保底余量:",
        activePids: "活跃进程:",
        stat5h: "近 5 小时全账号消耗",
        stat7d: "近 7 天全账号消耗",
        statAll: "全周期总请求与 Token",
        requests: "总请求:",
        unitTimes: " 次",
        thinking: "思维:",
        rolling7dDesc: "统计窗口:",
        rolling7d: "7天持续滑动",
        allCalls: "总模型调用:",
        updated: "更新时间:",
        allCombined: "全部账号合并",
        allHostsCombined: "全部合并 (全主机)",
        localHostOnly: "本机合计",
        hostDist: "主机分布",
        localHostLabel: "本机",
        peerOnline: "在线",
        peerOfflineCached: "离线·缓存",
        peerOfflineNoData: "离线·无缓存",
        syncPeersBtn: "🔄 同步远端",
        syncingPeers: "同步中...",
        remoteHostsLabel: "跨机聚合:",
        accTabPrefix: "账号",
        actTitle: "每日 Token 活跃度与用量走势",
        calTitle: "📅 活跃日历",
        rangeCurrent: "本周 (当前列)",
        range4w: "近4周",
        rangeAll: "全部",
        rangeTodayHourly: "今日按时",
        range7d: "近7天",
        range14d: "近14天",
        rangeSep: "9月至今",
        scaleLinear: "线性",
        scaleLog: "对数",
        trendTitle: "📈 Token 消耗走势曲线",
        dimTotal: "总计",
        dimModels: "按模型",
        dimRW: "读/写/缓存",
        dimThinking: "思考/输出",
        modelDist: "模型分布",
        dayMon: "一", dayWed: "三", dayFri: "五", daySun: "日",
        todayUsage: "🌟 今日消耗:",
        activeDays: "活跃天数:",
        unitDays: "天",
        rangeTotal: "区间总量:",
        totalCalls: "总调用:",
        peakDay: "最高单日:",
        dailyAvg: "日均消耗:",
        peakHour: "峰值时段:",
        hourlyAvg: "时均消耗:",
        detailTitle: "近期会话与 Token 详细明细",
        allAccTab: "全部账号",
        thAccount: "账号",
        thSession: "会话 ID / 标题",
        thLastActive: "最后活跃时间",
        thRequests: "请求次数",
        thPrompt: "输入 (Prompt)",
        thCached: "缓存 (Cached)",
        thThinking: "思维 (Thinking)",
        thOutput: "生成 (Output)",
        thTotal: "总 Token 消耗",
        thActions: "操作",
        btnRelay: "🚀 接力",
        btnRelayAccount: "⚡ 账号接力",
        accountRelayTip: "将此账号当前任务无缝接续至其他账号",
        relayModalTitle: "⚡ 账号算力接力",
        relayFromLabel: "源账号:",
        relayConvoLabel: "接力会话:",
        relayTargetLabel: "选择接力目标账号:",
        relayBtnSubmit: "⚡ 确认接力",
        relayClose: "关闭",
        relayAnimSrcSub: "交出现场",
        relayAnimDstSub: "等待接棒",
        relayAnimMsgReady: "准备接力传输...",
        relaySuccess: "接力成功！",
        relayResumePrompt: "请在终端运行以下命令继续会话:",
        relayAutoSwitchedMsg: "接力指令已直接送达终端！会话正在当前分屏自动接续，无需手动执行命令。",
        relayAutoSwitchedSub: "守护进程（SessionRunner）已自动完成上下文热迁移并切换配额账号。",
        showMoreConvos: "展开更多会话 (已展示 10 / 共 {{total}} 条) ▼",
        showLessConvos: "收起会话 (仅保留最近 10 条) ▲",



        relayAutoPick: "★ 智能推荐 (算力最充裕)",
        relayCooldownHint: "5H配额告急，建议接力到空闲账号",
        relayAutoRefreshTitle: "自动刷新",
        relayAutoRefreshPaused: "已暂停",
        gModelsTitle: "♊ GEMINI MODELS (Flash, Pro)",
        modelsTitle: "模型额度明细",
        unitModels: "款",
        tagThinking: "思考",
        label5h: "5H",
        labelWeekly: "7D",
        labelClaude: "Claude",
        officialQuota: "官方配额余量",
        limit5hRem: "5 小时配额余量",
        limitWkRem: "周度配额余量",

        countdown5h: "⏳ 5H 刷新倒计时:",
        countdownWk: "⏳ 周刷新倒计时:",
        ready5h: "✅ 5小时配额:",
        readyWk: "✅ 周度配额:",
        ready100: "100% 满额可用",
        ready100Short: "满额",
        pendingAuth: "待认证",
        disabledStatus: "已停用",
        disabledWeeklyLimit: "周配额耗尽，5H限额停用",
        statusDisabled: "🚫 周配额耗尽 (5H停用)",
        claudeTitle: "🧠 Claude & GPT",
        claudeWk: "周配额",
        claudeRem: "周度余量",
        claudeCd: "⏳ 刷新倒计时:",
        claudeStatus: "○ 状态:",
        claudeQuota: "✅ 配额:",
        claude100: "100% 充裕",
        needLogin: "需登录",
        localHistory: "📊 本地 Token 历史消耗",
        totalTokens: "总Tokens",
        chip5hTok: "5H消耗:",
        chip5hReq: "5H请求:",
        chip7dTok: "7天消耗:",
        chip7dReq: "7天请求:",
        statusReady: "● 可用",
        statusReady100: "● 满额可用",
        statusExhausted: "🚫 周额度已耗尽",
        statusExhaustedGemini: "🚫 Gemini额度已耗尽",
        statusExhaustedBoth: "🚫 额度已耗尽",
        statusCooldown: "⏳ 5H冷却中",
        statusNotAuth: "○ 未登录",
        statusRegion: "⚠️ 地区受限",
        statusVerification: "⚠️ 需账号验证",
        statusClaudeEx: "⚠️ Claude已耗尽",
        pidRunning: "● 运行中",
        pidSingle: "● PID:",
        pidIdle: "○ 空闲",
        aliasTitle: "终端别名: ",
        noRecords: "暂无会话或尚未产生 Token 消耗记录",
        released: "已释放 (可恢复)",
        releasedExact: "已释放",
        noPending: "无待释放请求",
        exactReleaseTime: "预计精确释放时间: ",
        localTimeSuffix: " (本地时间)",
        todayDot: "今日: ",
        nowDot: "当前: ",
        dayUnit: "天 ",
        todaySubLabel: "今日",
        nowSubLabel: "当前",
        policyBtn: "接管策略",
        configBtn: "接管设置",
        policyModalTitle: "📖 多账号接管策略与生命周期流程图",
        configModalTitle: "⚙️ 策略与接管设置",
        lblCfgBuffer: "5H 配额保底余量比例",
        descCfgBuffer: "当账号 5H 剩余配额低于此阈值时，自动触发接力迁移或保护性挂起，防止把当前账号额度完全打光。",
        lblCfgAutoRelay: "自动接管开关 (Auto Takeover)",
        descCfgAutoRelay: "开启时：每 3 分钟检查配额并在触碰保底时自动迁移至空闲就绪账号。关闭时：停止后台配额轮询（防风控），仅保留本地会话追踪与看板手动接力。",
        lblCfgFallback: "无替代账号可用时策略",
        optPause: "挂起倒计时等待（推荐，等账号配额刷新自动唤醒）",
        optBurn: "继续消耗保底余量（直至 0% 彻底耗尽）",
        btnSaveConfig: "💾 保存设置",
        saving: "保存中...",
        configSavedToast: "✓ 设置已保存并在所有终端实时生效！",
        statusOn: "开启",
        statusOff: "关闭",
        lblAutoRelayStat: "自动接管:",
        statusExpired: "⚠️ 凭证已过期",
        statusExpiringSoon: "⚠️ Token 临期",
        statusAutoRefresh: "自动刷新就绪",
        statusValid: "有效",
        statusQuotaUnavail: "⚠️ 配额不可用",
        relayDisabledNotAuth: "未登录，无法发起接力",
        relayDisabledExpired: "凭证已过期，无法发起接力",
        relayDisabledRegion: "地区受限，无法发起接力",
        relayDisabledVerification: "账号触发安全验证（已退避），无法发起接力",
        relayDisabledIdle: "账号当前处于空闲状态（无运行中任务），无法发起接力",
        relayDisabledNoConvo: "无活跃会话记录，无法接力",
        relayNoTargetBtn: "无可接力目标",
        relayNoTargetTitle: "当前无可用的接力目标账号",
        relayNoTargetMsg: "所有其他候选账号均未登录、地区受限、凭证已过期或配额已耗尽。请先登录或刷新目标账号凭证。",
        relayReasonNotAuth: "未登录 (需 login)",
        relayReasonExpired: "凭证已过期 (需刷新)",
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
      }},
      en: {{
        title: "Multi-Account Dashboard",
        subtitle: "Google AI Pro Environment Isolation • Smart Relay & Token Analytics",
        live: "Live",
        langBtn: "中文",
        refresh: "Refresh",
        export: "Export JSON",
        accountsBtn: "Accounts",
        accountsTitle: "Accounts",
        accountsHint: "Unchecked accounts stay off the quota board and its totals. Region-restricted accounts are off by default.",
        colAccount: "Account",
        colEmail: "Email",
        colTier: "Plan",
        colLogin: "Sign-in",
        colRegion: "Region",
        colOnBoard: "On board",
        loggedIn: "Signed in",
        regionYes: "Restricted",
        regionNo: "OK",
        tierUnknown: "Unknown",
        backToBoard: "Back to board",
        totalAccounts: "Monitored Profiles",
        unitProfiles: "Profiles",
        readyCount: "Ready:",
        exhaustedCount: "Exhausted:",
        lblBuffer: "Reserve Buffer:",
        activePids: "Active PIDs:",
        stat5h: "5H Token Usage",
        stat7d: "7D Token Usage",
        statAll: "All-Time Calls & Tokens",
        requests: "Requests:",
        unitTimes: " calls",
        thinking: "Thinking:",
        rolling7dDesc: "Window:",
        rolling7d: "7D Rolling",
        allCalls: "Total Calls:",
        updated: "Updated:",
        allCombined: "All Accounts",
        allHostsCombined: "All Hosts",
        localHostOnly: "Local Host",
        hostDist: "By Host",
        localHostLabel: "Local",
        peerOnline: "Online",
        peerOfflineCached: "Offline (cached)",
        peerOfflineNoData: "Offline",
        syncPeersBtn: "🔄 Sync Peers",
        syncingPeers: "Syncing...",
        remoteHostsLabel: "Remote Hosts:",
        accTabPrefix: "Account",
        actTitle: "Daily Token Activity & Usage Trend",
        calTitle: "📅 Activity Calendar",
        rangeCurrent: "Week",
        range4w: "4W",
        rangeAll: "All",
        rangeTodayHourly: "Today 1H",
        range7d: "7D",
        range14d: "14D",
        rangeSep: "Sep",
        scaleLinear: "Linear",
        scaleLog: "Log",
        trendTitle: "📈 Token Trend",
        dimTotal: "Total",
        dimModels: "By Model",
        dimRW: "Read/Write/Cache",
        dimThinking: "Thinking/Output",
        modelDist: "By Model",
        dayMon: "M", dayWed: "W", dayFri: "F", daySun: "S",
        todayUsage: "🌟 Today:",
        activeDays: "Active:",
        unitDays: "Days",
        rangeTotal: "Total:",
        totalCalls: "Calls:",
        peakDay: "Peak:",
        dailyAvg: "Daily Avg:",
        peakHour: "Peak Hour:",
        hourlyAvg: "Hourly Avg:",
        detailTitle: "Recent Conversations & Detailed Token Usage",
        allAccTab: "All Accounts",
        thAccount: "Account",
        thSession: "Session ID / Title",
        thLastActive: "Last Active",
        thRequests: "Requests",
        thPrompt: "Prompt",
        thCached: "Cached",
        thThinking: "Thinking",
        thOutput: "Output",
        thTotal: "Total Tokens",
        thActions: "Actions",
        btnRelay: "🚀 Relay",
        btnRelayAccount: "⚡ Relay",
        accountRelayTip: "Relay this account's active task to another profile",
        relayModalTitle: "⚡ Account Quota Relay",
        relayFromLabel: "Source Profile:",
        relayConvoLabel: "Active Task:",
        relayTargetLabel: "Select Target Profile:",
        relayBtnSubmit: "⚡ Execute Relay",
        relayClose: "Close",
        relayAnimSrcSub: "Source Active",
        relayAnimDstSub: "Target Ready",
        relayAnimMsgReady: "Preparing relay handoff...",
        relaySuccess: "Relay Successful!",
        relayResumePrompt: "Run the following command in terminal to continue:",
        relayAutoSwitchedMsg: "Relay command dispatched to terminal! Session is automatically resuming in-place.",
        relayAutoSwitchedSub: "SessionRunner supervisor has hot-migrated the context and switched account profile.",
        showMoreConvos: "Show more conversations (showing 10 of {{total}}) ▼",
        showLessConvos: "Collapse conversations (show recent 10) ▲",



        relayAutoPick: "★ Auto-Recommended (Highest Quota)",
        relayCooldownHint: "5H Low • Ready to Relay",
        relayAutoRefreshTitle: "Auto-refresh",
        relayAutoRefreshPaused: "Paused",
        gModelsTitle: "♊ GEMINI MODELS (Flash, Pro)",
        modelsTitle: "Model Quotas",
        unitModels: "models",
        tagThinking: "Thinking",
        label5h: "5H",
        labelWeekly: "7D",
        labelClaude: "Claude",
        officialQuota: "Official Quota",
        limit5hRem: "5-Hour Limit Remaining",
        limitWkRem: "Weekly Limit Remaining",

        countdown5h: "⏳ 5H Reset In:",
        countdownWk: "⏳ Weekly Reset In:",
        ready5h: "✅ 5-Hour Quota:",
        readyWk: "✅ Weekly Quota:",
        ready100: "100% Available",
        ready100Short: "Full",
        pendingAuth: "Pending Auth",
        disabledStatus: "Disabled",
        disabledWeeklyLimit: "Weekly limit reached, 5H disabled",
        statusDisabled: "🚫 Weekly Limit Reached (5H Disabled)",
        claudeTitle: "🧠 Claude & GPT",
        claudeWk: "Weekly Quota",
        claudeRem: "Weekly Remaining",
        claudeCd: "⏳ Reset In:",
        claudeStatus: "○ Status:",
        claudeQuota: "✅ Quota:",
        claude100: "100% Available",
        needLogin: "Login Required",
        localHistory: "📊 Local Token History",
        totalTokens: "Total Tokens",
        chip5hTok: "5H Tokens:",
        chip5hReq: "5H Reqs:",
        chip7dTok: "7D Tokens:",
        chip7dReq: "7D Reqs:",
        statusReady: "● Ready",
        statusReady100: "● Ready (100%)",
        statusExhausted: "🚫 Weekly Limit Reached",
        statusExhaustedGemini: "🚫 Gemini Quota Exhausted",
        statusExhaustedBoth: "🚫 Quota Exhausted",
        statusCooldown: "⏳ 5H Cooldown",
        statusNotAuth: "○ Not Logged In",
        statusRegion: "⚠️ Region Restricted",
        statusVerification: "⚠️ Verification Required",
        statusClaudeEx: "⚠️ Claude Exhausted",
        statusExpired: "⚠️ Token Expired",
        statusExpiringSoon: "⚠️ Token Expiring Soon",
        statusAutoRefresh: "Auto-refresh Ready",
        statusValid: "Valid",
        statusQuotaUnavail: "⚠️ Quota Unavailable",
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
        pidRunning: "● Running",
        pidSingle: "● PID:",
        pidIdle: "○ Idle",
        aliasTitle: "Terminal Alias: ",
        noRecords: "No conversations or token records found",
        released: "Reset (Available)",
        releasedExact: "Reset",
        noPending: "No pending requests",
        exactReleaseTime: "Estimated Exact Reset Time: ",
        localTimeSuffix: " (Local Time)",
        todayDot: "Today: ",
        nowDot: "Now: ",
        dayUnit: "d ",
        todaySubLabel: "Today",
        nowSubLabel: "Now",
        policyBtn: "Policy Guide",
        configBtn: "Settings",
        policyModalTitle: "📖 Multi-Account Relay & Lifecycle Policy",
        configModalTitle: "⚙️ Policy & Relay Settings",
        lblCfgBuffer: "5H Reserve Buffer Ratio",
        descCfgBuffer: "When 5H remaining quota drops below this threshold, automatically triggers relay or graceful suspension.",
        lblCfgAutoRelay: "Automatic Takeover (Auto Relay)",
        descCfgAutoRelay: "When enabled: polls quota every 3 min and automatically migrates to an idle ready account. When disabled: stops background quota polling (anti-risk-control) while keeping local session tracking and manual relay.",
        lblCfgFallback: "When No Alternative Account Available",
        optPause: "Suspend with Countdown (Recommended: auto-wakes on quota reset)",
        optBurn: "Burn Buffer (Keep running until 0%)",
        btnSaveConfig: "💾 Save Settings",
        saving: "Saving...",
        configSavedToast: "✓ Settings saved and active across all sessions!",
        statusOn: "ON",
        statusOff: "OFF",
        lblAutoRelayStat: "Auto Relay:",
        maskEmailBtn: "Mask Email",
        unmaskEmailBtn: "Show Email",
        emailMaskedTip: "Masked",
      }}
    }};

    let currentLang = localStorage.getItem('agy_dashboard_lang') || 'zh';
    let emailMasked = localStorage.getItem('agy_mask_email') === '1';

    function maskEmailStr(raw) {{
      if (!raw || raw === '-') return raw || '-';
      const s = String(raw).trim();
      const atIdx = s.indexOf('@');
      if (atIdx <= 0) {{
        return s.length > 2 ? (s.slice(0, 2) + '****') : '***';
      }}
      const local = s.slice(0, atIdx);
      const domain = s.slice(atIdx + 1);
      const maskedLocal = (local.length > 3 ? local.slice(0, 2) : local.slice(0, 1)) + '****';
      const dotIdx = domain.lastIndexOf('.');
      const maskedDomain = dotIdx > 0 ? (domain.slice(0, 1) + '***' + domain.slice(dotIdx)) : '***';
      return `${{maskedLocal}}@${{maskedDomain}}`;
    }}

    function formatEmail(raw) {{
      return emailMasked ? maskEmailStr(raw) : (raw || '-');
    }}

    function updateEmailMaskBtn() {{
      const btn = document.getElementById('mask-email-btn');
      const icon = document.getElementById('mask-email-icon');
      const txt = document.getElementById('txt-mask-email');
      if (icon) icon.innerText = emailMasked ? '👁️' : '🙈';
      if (txt) txt.innerText = emailMasked ? t('unmaskEmailBtn') : t('maskEmailBtn');
      if (btn) btn.classList.toggle('btn-active-mask', emailMasked);
    }}

    function toggleEmailMask() {{
      emailMasked = !emailMasked;
      localStorage.setItem('agy_mask_email', emailMasked ? '1' : '0');
      initDashboard();
      updateCountdowns();
    }}

    function t(key) {{
      if (I18N[currentLang] && Object.prototype.hasOwnProperty.call(I18N[currentLang], key)) {{
        return I18N[currentLang][key];
      }}
      if (I18N['zh'] && Object.prototype.hasOwnProperty.call(I18N['zh'], key)) {{
        return I18N['zh'][key];
      }}
      return key;
    }}

    function updateStaticTexts() {{
      const setEl = (id, val) => {{ const el = document.getElementById(id); if (el) el.innerText = val; }};

      setEl('dash-title', t('title'));
      setEl('dash-subtitle', t('subtitle'));
      setEl('txt-live', t('live'));
      setEl('lang-btn-text', t('langBtn'));
      updateEmailMaskBtn();
      setEl('txt-policy-btn', t('policyBtn'));
      setEl('txt-accounts-btn', accountAdminOpen ? t('backToBoard') : t('accountsBtn'));
      setEl('txt-accounts-title', t('accountsTitle'));
      setEl('txt-accounts-hint', t('accountsHint'));
      setEl('th-admin-acc', t('colAccount'));
      setEl('th-admin-email', t('colEmail'));
      setEl('th-admin-tier', t('colTier'));
      setEl('th-admin-login', t('colLogin'));
      setEl('th-admin-region', t('colRegion'));
      setEl('th-admin-board', t('colOnBoard'));
      setEl('txt-config-btn', t('configBtn'));
      setEl('txt-refresh', t('refresh'));
      setEl('txt-export', t('export'));

      setEl('lbl-stat-accounts', t('totalAccounts'));
      setEl('unit-profiles', t('unitProfiles'));
      setEl('lbl-ready', t('readyCount'));
      setEl('lbl-exhausted', t('exhaustedCount'));
      setEl('lbl-buffer', t('lblBuffer'));
      setEl('lbl-auto-relay-stat', t('lblAutoRelayStat'));

      setEl('lbl-stat-5h', t('stat5h'));
      setEl('lbl-5h-reqs', t('requests'));
      setEl('lbl-5h-thinking', t('thinking'));

      setEl('lbl-stat-7d', t('stat7d'));
      setEl('lbl-7d-reqs', t('requests'));
      setEl('lbl-7d-window-desc', t('rolling7dDesc'));
      setEl('lbl-7d-window', t('rolling7d'));

      setEl('lbl-stat-all', t('statAll'));
      setEl('lbl-all-reqs', t('allCalls'));
      setEl('lbl-all-updated', t('updated'));

      document.querySelectorAll('.unit-times').forEach(el => el.innerText = (currentLang === 'zh' ? '次' : ''));

      setEl('txt-act-title', t('actTitle'));
      setEl('btn-tab-all', t('allCombined'));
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
      setEl('btn-tab-table-all', t('allAccTab'));

      setEl('th-acc', t('thAccount'));
      setEl('th-sess', t('thSession'));
      setEl('th-active', t('thLastActive'));
      setEl('th-reqs', t('thRequests'));
      setEl('th-prompt', t('thPrompt'));
      setEl('th-cached', t('thCached'));
      setEl('th-think', t('thThinking'));
      setEl('th-out', t('thOutput'));
      setEl('th-tot', t('thTotal'));

      setEl('txt-relay-modal-title', t('relayModalTitle'));
      setEl('lbl-relay-from', t('relayFromLabel'));
      setEl('lbl-relay-convo', t('relayConvoLabel'));
      setEl('lbl-relay-target', t('relayTargetLabel'));
      setEl('btn-relay-submit', t('relayBtnSubmit'));
      setEl('btn-relay-cancel', t('relayClose'));
      setEl('relay-anim-src-sub', t('relayAnimSrcSub'));
      setEl('relay-anim-dst-sub', t('relayAnimDstSub'));
      setEl('relay-beam-msg', t('relayAnimMsgReady'));

      setEl('txt-policy-modal-title', t('policyModalTitle'));
      setEl('txt-config-modal-title', t('configModalTitle'));
      setEl('lbl-cfg-buffer', t('lblCfgBuffer'));
      setEl('desc-cfg-buffer', t('descCfgBuffer'));
      setEl('lbl-cfg-auto-relay', t('lblCfgAutoRelay'));
      setEl('desc-cfg-auto-relay', t('descCfgAutoRelay'));
      setEl('lbl-cfg-fallback', t('lblCfgFallback'));
      setEl('opt-pause', t('optPause'));
      setEl('opt-burn', t('optBurn'));
      setEl('btn-cfg-save', t('btnSaveConfig'));
    }}

    function toggleLang() {{
      currentLang = (currentLang === 'zh' ? 'en' : 'zh');
      localStorage.setItem('agy_dashboard_lang', currentLang);
      updateStaticTexts();
      initDashboard();
      updateCountdowns();
    }}

    function formatNumber(num) {{
      return (num || 0).toLocaleString();
    }}

    function escAttr(str) {{
      return String(str || '').replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }}

    function renderTierBadge(sub) {{
      const s = sub || {{}};
      const tier = (s.tier || '').toUpperCase();
      const label = String(s.label || '');
      const mult = String(s.multiplier || '');
      if (tier === 'ULTRA') {{
        const is5x = (mult === '5x' || label.toLowerCase().includes('5x'));
        const cls = is5x ? 'tier-ultra-5x' : 'tier-ultra-20x';
        const text = is5x ? '⚡ ULTRA 5x' : '⚡ ULTRA 20x';
        return `<span class="tier-badge ${{cls}}" title="${{escAttr(label || text)}}">${{text}}</span>`;
      }}
      if (tier === 'JIO' || String(s.variant || '').toUpperCase() === 'JIO' || label.toUpperCase() === 'JIO') {{
        return `<span class="tier-badge tier-jio" title="JIO (Google AI Pro without Argon)">JIO</span>`;
      }}
      if (tier === 'PRO') {{
        return `<span class="tier-badge tier-pro" title="${{escAttr(label || 'Pro')}}">PRO</span>`;
      }}
      if (label) {{
        return `<span class="tier-badge tier-free" title="${{escAttr(label)}}">${{escAttr(label.toUpperCase())}}</span>`;
      }}
      return '';
    }}

    function exportData() {{
      const payload = emailMasked
        ? Object.assign({{}}, data, {{ accounts: (data.accounts || []).map(a => Object.assign({{}}, a, {{ email: maskEmailStr(a.email) }})) }})
        : data;
      const blob = new Blob([JSON.stringify(payload, null, 2)], {{ type: 'application/json' }});
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `antigravity_usage_${{new Date().toISOString().slice(0, 10)}}.json`;
      a.click();
    }}

    // ==========================================
    // Combined Activity & Trend Controllers
    // ==========================================
    let currentAccount = 'all';
    let currentTableAccount = 'all';
    let currentTrendRange = 'sep';
    let currentTrendScale = 'linear';
    let currentHeatmapRange = 'all';

    function initDashboard() {{
      updateStaticTexts();
      document.getElementById('gen-time').innerText = data.generated_at;

      // Update totals
      const boardAccounts = data.accounts.filter(acc => acc.show_on_dashboard !== false);
      document.getElementById('total-accounts').innerHTML = `${{boardAccounts.length}} <span class="stat-unit">${{t('unitProfiles')}}</span>`;
      document.getElementById('usable-count').innerText = data.totals.usable_accounts || 0;
      document.getElementById('exhausted-count').innerText = data.totals.exhausted_accounts || 0;
      if (document.getElementById('buffer-pct')) {{
        document.getElementById('buffer-pct').innerText = `${{data.config ? (data.config.min_buffer_pct || 0) : 0}}%`;
      }}
      if (document.getElementById('auto-relay-stat')) {{
        const isAuto = data.config ? (data.config.auto_relay !== false) : true;
        const autoEl = document.getElementById('auto-relay-stat');
        autoEl.innerText = isAuto ? t('statusOn') : t('statusOff');
        autoEl.style.color = isAuto ? 'var(--accent-green)' : 'var(--accent-amber)';
      }}

      const activePidsCount = boardAccounts.reduce((sum, a) => sum + (a.active_pids ? a.active_pids.length : 0), 0);
      const activePidsEl = document.getElementById('active-pids-count');
      if (activePidsEl) {{
        activePidsEl.innerText = activePidsCount;
      }}

      document.getElementById('total-5h-tokens').innerHTML = `${{formatNumber(data.totals.stats_5h.total_tokens)}} <span class="stat-unit">Tokens</span>`;
      document.getElementById('total-5h-reqs').innerText = formatNumber(data.totals.stats_5h.requests);
      document.getElementById('total-5h-thinking').innerText = formatNumber(data.totals.stats_5h.thinking_tokens);

      document.getElementById('total-7d-tokens').innerHTML = `${{formatNumber(data.totals.stats_7d.total_tokens)}} <span class="stat-unit">Tokens</span>`;
      document.getElementById('total-7d-reqs').innerText = formatNumber(data.totals.stats_7d.requests);

      document.getElementById('total-all-tokens').innerHTML = `${{formatNumber(data.totals.stats_all.total_tokens)}} <span class="stat-unit">Tokens</span>`;
      document.getElementById('total-all-reqs').innerText = formatNumber(data.totals.stats_all.requests);

      // Render Accounts Grid
      const container = document.getElementById('accounts-container');
      container.innerHTML = '';

      boardAccounts.forEach(acc => {{
        const usability = acc.usability || {{}};
        let isExhausted = usability.code === 'WEEKLY_EXHAUSTED';
        const oq = acc.official_quota || {{}};
        const gGroup = (oq.groups && oq.groups.gemini) ? oq.groups.gemini : null;
        const cGroup = (oq.groups && oq.groups.claude_gpt) ? oq.groups.claude_gpt : null;

        const g5h = gGroup && gGroup.buckets ? gGroup.buckets['gemini-5h'] : null;
        const gWk = gGroup && gGroup.buckets ? gGroup.buckets['gemini-weekly'] : null;
        const cWk = cGroup && cGroup.buckets ? cGroup.buckets['3p-weekly'] : null;
        const c5h = cGroup && cGroup.buckets ? cGroup.buckets['3p-5h'] : null;

        // Calculate max daily token for sparkline scale
        const dailyVals = Object.values(acc.daily_stats || {{}}).map(d => d.total_tokens);
        const maxDaily = Math.max(...dailyVals, 1000);

        let sparklineBars = '';
        Object.entries(acc.daily_stats || {{}}).forEach(([dStr, dStat]) => {{
          const heightPct = Math.max(4, Math.round((dStat.total_tokens / maxDaily) * 100));
          const dayLabel = dStr.slice(5); // MM-DD
          sparklineBars += `
            <div class="bar-col" title="${{dStr}}: ${{formatNumber(dStat.total_tokens)}} Tokens (${{dStat.requests}}${{t('unitTimes')}})">
              <div class="bar" style="height: ${{heightPct}}%"></div>
              <div class="bar-date">${{dayLabel}}</div>
            </div>
          `;
        }});

        const isNotAuth = !acc.auth || !acc.auth.is_valid || usability.code === 'NOT_AUTH';
        const isRegion = usability.code === 'REGION_PENDING';
        const isVerificationRequired = usability.code === 'VERIFICATION_REQUIRED';
        const isTokenExpired = usability.code === 'TOKEN_EXPIRED';
        const isAccountDisabled = isNotAuth || isRegion || isTokenExpired || isVerificationRequired;

        // Gemini Weekly Limit Remaining (ROW 1: WEEKLY)
        const pctWk = isNotAuth ? 0 : (gWk ? gWk.remainingPct : 100);
        const pctWkInt = Math.round(pctWk);
        const barWkClass = pctWkInt <= 10 ? 'bar-exhausted' : (pctWkInt <= 25 ? 'bar-warning' : '');
        const pctWkClass = pctWkInt <= 10 ? 'pct-exhausted' : (pctWkInt <= 25 ? 'pct-warning' : '');

        // Gemini 5H Limit Remaining (ROW 2: 5H)
        const is5hDisabled = g5h && g5h.disabled;
        const pct5h = isNotAuth ? 0 : (g5h ? g5h.remainingPct : 100);
        const pct5hInt = Math.round(pct5h);

        // 5H bar: also treat as empty when weekly quota is ~0% (< 1%).
        // API may return tiny non-zero fractions (e.g. 0.003) when practically exhausted.
        const isWklyNearZero = gWk && gWk.remainingPct < 1;
        if (isWklyNearZero) isExhausted = true;
        const show5hAsDisabled = is5hDisabled || isWklyNearZero;
        const bar5hClass = show5hAsDisabled ? 'bar-exhausted' : (pct5hInt <= 10 ? 'bar-exhausted' : (pct5hInt <= 25 ? 'bar-warning' : ''));
        const pct5hClass = show5hAsDisabled ? 'pct-exhausted' : (pct5hInt <= 10 ? 'pct-exhausted' : (pct5hInt <= 25 ? 'pct-warning' : ''));

        // Claude & GPT Weekly Limit Remaining (ROW 1: WEEKLY)
        // Use < 1% threshold (not strict === 0) for near-zero fractions
        const isClaudeWkExhausted = cWk && cWk.remainingPct < 1;
        const pctClaudeWk = isNotAuth ? 0 : (cWk ? cWk.remainingPct : 100);
        const pctClaudeWkInt = Math.round(pctClaudeWk);

        // Claude & GPT 5H Limit Remaining (ROW 2: 5H)
        const isClaude5hDisabled = c5h && c5h.disabled;
        const pctClaude5h = isNotAuth ? 0 : (c5h ? c5h.remainingPct : 100);
        const pctClaude5hInt = Math.round(pctClaude5h);

        // Claude 5H bar: also treat as disabled/exhausted when Claude weekly quota is ~0% (< 1%).
        const showClaude5hAsDisabled = isClaude5hDisabled || isClaudeWkExhausted;
        const barClaude5hClass = showClaude5hAsDisabled ? 'bar-exhausted' : (pctClaude5hInt <= 10 ? 'bar-exhausted' : (pctClaude5hInt <= 25 ? 'bar-warning' : ''));
        const pctClaude5hClass = showClaude5hAsDisabled ? 'pct-exhausted' : (pctClaude5hInt <= 10 ? 'pct-exhausted' : (pctClaude5hInt <= 25 ? 'pct-warning' : ''));

        // Status tag label localization (Weekly first, 5H second)
        let statusLabel = usability.label || t('statusReady');
        if (usability.code === 'NOT_AUTH') statusLabel = t('statusNotAuth');
        else if (usability.code === 'REGION_PENDING') statusLabel = t('statusRegion');
        else if (isVerificationRequired) statusLabel = t('statusVerification');
        else if (usability.code === 'WEEKLY_EXHAUSTED' || isWklyNearZero) {{
          // Both Gemini + Claude/GPT exhausted → generic; only Gemini → Gemini-specific.
          // Near-zero weekly (e.g. 0.37%) rounds to 0% and must not stay "可用".
          const bothExhausted = isWklyNearZero && isClaudeWkExhausted;
          statusLabel = bothExhausted ? t('statusExhaustedBoth') : t('statusExhaustedGemini');
        }}
        else if (usability.code === 'CLAUDE_EXHAUSTED') statusLabel = t('statusClaudeEx');
        else if (usability.code === 'COOLDOWN_5H') {{
          if (show5hAsDisabled) statusLabel = t('disabledStatus');
          else statusLabel = `${{t('statusCooldown')}} (${{pct5hInt}}%)`;
        }}
        else if (usability.code === 'READY' || usability.code === 'LOW_WEEKLY') {{
          const wkLabel = t('labelWeekly') || '周';
          if (pctWkInt < 100 || (g5h && pct5hInt < 100)) {{
            statusLabel = g5h
              ? `${{t('statusReady')}} (${{wkLabel}}: ${{pctWkInt}}% | 5H: ${{pct5hInt}}%)`
              : `${{t('statusReady')}} (${{wkLabel}}: ${{pctWkInt}}%)`;
          }} else {{
            statusLabel = t('statusReady100');
          }}
        }}

        const tokenExpInfo = (acc.token_expiry || (acc.auth || {{}}).expiry_info) || {{}};
        const isTokenExpiringSoon = tokenExpInfo.state === 'expiring_soon';

        // Only show status badge for anomaly states; hide when account is fully healthy (READY with no warnings)
        const isAnomalyState = usability.code !== 'READY' || pctWkInt < 20 || pct5hInt < 20 || isTokenExpiringSoon;

        let badgeClass = usability.badge_class || 'status-ready';
        if (isTokenExpiringSoon && usability.code === 'READY') {{
          badgeClass = 'status-warning';
          statusLabel = `${{t('statusExpiringSoon')}} (${{tokenExpInfo.days_remaining}}d)`;
        }} else if (!isAccountDisabled && !isExhausted) {{
          if (pctWkInt <= 10 || pct5hInt <= 10) {{
            badgeClass = 'status-exhausted';
          }} else if (usability.code === 'LOW_WEEKLY' || pctWkInt <= 25 || pct5hInt <= 25) {{
            badgeClass = 'status-warning';
          }}
        }}

        // 1. Gemini Weekly Capsule (ROW 1: WEEKLY)
        let fillWkClass = 'fill-green';
        let trackWkClass = 'track-green';
        if (isAccountDisabled) {{
          fillWkClass = 'fill-disabled';
          trackWkClass = 'track-disabled';
        }} else if (pctWkInt <= 10) {{
          fillWkClass = 'fill-red';
          trackWkClass = 'track-red';
        }} else if (pctWkInt <= 25) {{
          fillWkClass = 'fill-yellow';
          trackWkClass = 'track-yellow';
        }}

        const cdWkCapsuleHtml = isRegion ? `
          <span>${{t('statusRegion')}}</span>
        ` : (isVerificationRequired ? `
          <span>${{t('statusVerification')}}</span>
        ` : (isNotAuth ? `
          <span>${{t('statusNotAuth')}}</span>
        ` : (isTokenExpired ? `
          <span>${{t('relayDisabledExpired')}}</span>
        ` : ((gWk && gWk.resetTs && pctWkInt < 100) ? `
          <span>⏳</span> <strong class="countdown-time mono" data-reset-ts="${{gWk.resetTs || 0}}">...</strong>
        ` : `
          <span style="color:#10b981">✓</span> <span>${{oq.available ? t('ready100Short') : t('pendingAuth')}}</span>
        `))));

        // 2. Gemini 5H Capsule (ROW 2: 5H)
        let fill5hClass = 'fill-green';
        let track5hClass = 'track-green';
        if (isAccountDisabled) {{
          fill5hClass = 'fill-disabled';
          track5hClass = 'track-disabled';
        }} else if (show5hAsDisabled) {{
          // Weekly quota exhausted → show red (not gray) to signal exhaustion, not "not authenticated"
          fill5hClass = 'fill-red';
          track5hClass = 'track-red';
        }} else if (pct5hInt <= 10) {{
          fill5hClass = 'fill-red';
          track5hClass = 'track-red';
        }} else if (pct5hInt <= 25) {{
          fill5hClass = 'fill-yellow';
          track5hClass = 'track-yellow';
        }}

        const cd5hCapsuleHtml = isRegion ? `
          <span>${{t('statusRegion')}}</span>
        ` : (isVerificationRequired ? `
          <span>${{t('statusVerification')}}</span>
        ` : (isNotAuth ? `
          <span>${{t('statusNotAuth')}}</span>
        ` : (isTokenExpired ? `
          <span>${{t('relayDisabledExpired')}}</span>
        ` : (show5hAsDisabled ? `
          <span>🚫</span> <span>${{t('disabledStatus')}}</span>
        ` : (g5h && g5h.resetTs && pct5hInt < 100 ? `
          <span>⏳</span> <strong class="countdown-time mono" data-reset-ts="${{g5h.resetTs || 0}}">...</strong>
        ` : `
          <span style="color:#10b981">✓</span> <span>${{oq.available ? t('ready100Short') : t('pendingAuth')}}</span>
        `)))));

        // 3. Claude & GPT Weekly Capsule (ROW 1: WEEKLY)
        let fillClaudeWkClass = 'fill-green';
        let trackClaudeWkClass = 'track-green';
        if (isAccountDisabled) {{
          fillClaudeWkClass = 'fill-disabled';
          trackClaudeWkClass = 'track-disabled';
        }} else if (isClaudeWkExhausted || pctClaudeWkInt <= 10) {{
          fillClaudeWkClass = 'fill-red';
          trackClaudeWkClass = 'track-red';
        }} else if (pctClaudeWkInt <= 25) {{
          fillClaudeWkClass = 'fill-yellow';
          trackClaudeWkClass = 'track-yellow';
        }} else if (!oq.available) {{
          fillClaudeWkClass = 'fill-disabled';
          trackClaudeWkClass = 'track-disabled';
        }}

        const cdClaudeWkCapsuleHtml = isRegion ? `
          <span>${{t('statusRegion')}}</span>
        ` : (isVerificationRequired ? `
          <span>${{t('statusVerification')}}</span>
        ` : (isNotAuth ? `
          <span>${{t('statusNotAuth')}}</span>
        ` : (isTokenExpired ? `
          <span>${{t('relayDisabledExpired')}}</span>
        ` : (isClaudeWkExhausted ? `
          <span>⏳</span> <strong class="countdown-time mono" style="color:#fb7185" data-reset-ts="${{cWk ? cWk.resetTs : 0}}">...</strong>
        ` : (!isClaudeWkExhausted && cWk && cWk.resetTs && pctClaudeWkInt < 100 ? `
          <span>⏳</span> <strong class="countdown-time mono" data-reset-ts="${{cWk.resetTs || 0}}">...</strong>
        ` : `
          <span style="color:${{oq.available ? '#10b981' : 'var(--text-muted)'}}">✓</span> <span>${{oq.available ? t('ready100Short') : t('needLogin')}}</span>
        `)))));

        // 4. Claude & GPT 5H Capsule (ROW 2: 5H)
        let fillClaude5hClass = 'fill-green';
        let trackClaude5hClass = 'track-green';
        if (isAccountDisabled) {{
          fillClaude5hClass = 'fill-disabled';
          trackClaude5hClass = 'track-disabled';
        }} else if (showClaude5hAsDisabled) {{
          // Weekly quota exhausted or 5h disabled → show red (not gray) to signal exhaustion, not "not authenticated"
          fillClaude5hClass = 'fill-red';
          trackClaude5hClass = 'track-red';
        }} else if (pctClaude5hInt <= 10) {{
          fillClaude5hClass = 'fill-red';
          trackClaude5hClass = 'track-red';
        }} else if (pctClaude5hInt <= 25) {{
          fillClaude5hClass = 'fill-yellow';
          trackClaude5hClass = 'track-yellow';
        }} else if (!oq.available) {{
          fillClaude5hClass = 'fill-disabled';
          trackClaude5hClass = 'track-disabled';
        }}

        const cdClaude5hCapsuleHtml = isRegion ? `
          <span>${{t('statusRegion')}}</span>
        ` : (isVerificationRequired ? `
          <span>${{t('statusVerification')}}</span>
        ` : (isNotAuth ? `
          <span>${{t('statusNotAuth')}}</span>
        ` : (isTokenExpired ? `
          <span>${{t('relayDisabledExpired')}}</span>
        ` : (showClaude5hAsDisabled ? `
          <span>🚫</span> <span>${{t('disabledStatus')}}</span>
        ` : (c5h && c5h.resetTs && pctClaude5hInt < 100 ? `
          <span>⏳</span> <strong class="countdown-time mono" data-reset-ts="${{c5h.resetTs || 0}}">...</strong>
        ` : `
          <span style="color:${{oq.available ? '#10b981' : 'var(--text-muted)'}}">✓</span> <span>${{oq.available ? t('ready100Short') : t('needLogin')}}</span>
        `)))));

        // PID label localization
        let pidText = t('pidIdle');
        if (acc.active_pids && acc.active_pids.length > 1) {{
          pidText = `${{t('pidRunning')}} (${{acc.active_pids.length}})`;
        }} else if (acc.active_pids && acc.active_pids.length === 1) {{
          pidText = `${{t('pidSingle')}} ${{acc.active_pids[0]}}`;
        }}

        let canInitiateRelay = true;
        let relayDisabledReason = '';

        if (!acc.auth || !acc.auth.is_valid) {{
          canInitiateRelay = false;
          relayDisabledReason = t('relayDisabledNotAuth');
        }} else if (usability.code === 'TOKEN_EXPIRED') {{
          canInitiateRelay = false;
          relayDisabledReason = t('relayDisabledExpired');
        }} else if (usability.code === 'REGION_PENDING') {{
          canInitiateRelay = false;
          relayDisabledReason = t('relayDisabledRegion');
        }} else if (isVerificationRequired) {{
          canInitiateRelay = false;
          relayDisabledReason = t('relayDisabledVerification');
        }} else if (!acc.active_pids || acc.active_pids.length === 0) {{
          canInitiateRelay = false;
          relayDisabledReason = t('relayDisabledIdle');
        }} else if ((!acc.active_sessions || !acc.active_sessions.some(s => s && s.conversation_id)) && (!acc.conversations || acc.conversations.length === 0)) {{
          canInitiateRelay = false;
          relayDisabledReason = t('relayDisabledNoConvo');
        }}

        const relayCardBtnHtml = canInitiateRelay
          ? `<button class="btn-relay-card" onclick="openAccountRelay('${{acc.name}}')" title="${{t('accountRelayTip')}}">${{t('btnRelayAccount')}}</button>`
          : `<button class="btn-relay-card disabled" disabled title="${{relayDisabledReason}}">${{t('btnRelayAccount')}}</button>`;

        let modelQuotasHtml = '';
        let modelsToRender = (oq.models && oq.models.length > 0) ? oq.models.slice() : null;
        if (!modelsToRender || modelsToRender.length === 0) {{
          const subObjFallback = acc.subscription || {{}};
          const gDescLower = ((gGroup && gGroup.description) || '').toLowerCase();
          const cDescLower = ((cGroup && cGroup.description) || '').toLowerCase();
          const aGroup = (oq.groups && oq.groups.argon) ? oq.groups.argon : null;
          const hasArgonGroup = !!aGroup;
          const isSharedClaude55 = cDescLower.includes('5.5');
          const isNonJioPro = subObjFallback.tier === 'PRO'
            && subObjFallback.variant !== 'JIO'
            && String(subObjFallback.label || '').toUpperCase() !== 'JIO';
          const isSharedGeminiPool = !hasArgonGroup && (
            gDescLower.includes('carbon')
            || gDescLower.includes('argon')
            || gDescLower.includes('neon')
            || gDescLower.includes('helium')
            || gDescLower.includes('hydrogen')
            || subObjFallback.tier === 'ULTRA'
            || isNonJioPro
            || isSharedClaude55
          );
          const hasGemini5h = !gGroup || !!g5h;
          const includeClaudeFallback = !!cGroup || (!gGroup && subObjFallback.tier !== 'FREE');
          const defWkTs = (cWk && cWk.resetTs) ? cWk.resetTs : ((gWk && gWk.resetTs) ? gWk.resetTs : 0);
          if (hasArgonGroup) {{
            const aBuckets = aGroup.buckets || {{}};
            const aWk = aBuckets['gemini-argon-wtu-weekly']
              || Object.values(aBuckets).find(b => b && (String(b.window || '').toLowerCase() === 'weekly' || String(b.bucketId || '').toLowerCase().includes('weekly')))
              || null;
            const argonWkPct = aWk && aWk.remainingPct !== undefined ? Math.round(aWk.remainingPct) : (gWk ? pctWkInt : 100);
            const argonWkTs = (aWk && aWk.resetTs) ? aWk.resetTs : defWkTs;
            modelsToRender = [
              {{
                id: 'gemini-4-argon',
                displayName: 'Gemini 4 Argon',
                provider: 'Google Gemini',
                providerCode: 'gemini',
                sortOrder: 1,
                has5h: false,
                hasWeekly: true,
                remainingWkPct: argonWkPct,
                resetWkTs: argonWkTs,
                tagTitle: 'New',
                supportsThinking: true
              }},
              {{
                id: 'gemini-3.8-flash',
                displayName: 'Gemini',
                provider: 'Google Gemini',
                providerCode: 'gemini',
                sortOrder: 2,
                has5h: hasGemini5h,
                hasWeekly: true,
                remainingWkPct: (gWk ? pctWkInt : 100),
                resetWkTs: defWkTs,
                remaining5hPct: hasGemini5h ? (g5h ? pct5hInt : 100) : null,
                reset5hTs: hasGemini5h && g5h ? g5h.resetTs : null,
                tagDescription: (gGroup && gGroup.description) || 'Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)',
                supportsThinking: true
              }}
            ];
            if (includeClaudeFallback) {{
              modelsToRender.push({{
                id: isSharedClaude55 ? 'claude-models-5-5' : 'claude-models-4-6',
                displayName: isSharedClaude55 ? 'Claude Models (Opus 5.5 / Sonnet 5.5)' : 'Claude Models (Opus 4.6 / Sonnet 4.6)',
                provider: 'Anthropic Claude',
                providerCode: 'anthropic',
                sortOrder: 3,
                has5h: true,
                hasWeekly: true,
                remainingWkPct: (cWk ? pctClaudeWkInt : 0),
                resetWkTs: (cWk ? cWk.resetTs : defWkTs),
                remaining5hPct: (c5h ? pctClaude5hInt : 0),
                reset5hTs: (c5h ? c5h.resetTs : 0),
                tagTitle: isSharedClaude55 ? 'New' : null,
                supportsThinking: true
              }});
            }}
          }} else if (isSharedGeminiPool) {{
            modelsToRender = [
              {{
                id: 'gemini-models',
                displayName: 'Gemini',
                provider: 'Google Gemini',
                providerCode: 'gemini',
                sortOrder: 1,
                has5h: hasGemini5h,
                hasWeekly: true,
                remainingWkPct: (gWk ? pctWkInt : 100),
                resetWkTs: defWkTs,
                remaining5hPct: hasGemini5h ? (g5h ? pct5hInt : 100) : null,
                reset5hTs: hasGemini5h && g5h ? g5h.resetTs : null,
                tagTitle: 'New',
                tagDescription: (gGroup && gGroup.description) || 'Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)',
                supportsThinking: true
              }}
            ];
            if (includeClaudeFallback) {{
              modelsToRender.push({{
                id: isSharedClaude55 ? 'claude-models-5-5' : 'claude-models-4-6',
                displayName: isSharedClaude55 ? 'Claude Models (Opus 5.5 / Sonnet 5.5)' : 'Claude Models (Opus 4.6 / Sonnet 4.6)',
                provider: 'Anthropic Claude',
                providerCode: 'anthropic',
                sortOrder: 2,
                has5h: true,
                hasWeekly: true,
                remainingWkPct: (cWk ? pctClaudeWkInt : 0),
                resetWkTs: (cWk ? cWk.resetTs : defWkTs),
                remaining5hPct: (c5h ? pctClaude5hInt : 0),
                reset5hTs: (c5h ? c5h.resetTs : 0),
                tagTitle: isSharedClaude55 ? 'New' : null,
                supportsThinking: true
              }});
            }}
          }} else {{
            modelsToRender = [
              {{
                id: 'gemini-3.8-flash',
                displayName: 'Gemini 3.8 Flash',
                provider: 'Google Gemini',
                providerCode: 'gemini',
                sortOrder: 1,
                has5h: hasGemini5h,
                hasWeekly: true,
                remainingWkPct: (gWk ? pctWkInt : 100),
                resetWkTs: defWkTs,
                remaining5hPct: hasGemini5h ? (g5h ? pct5hInt : 100) : null,
                reset5hTs: hasGemini5h && g5h ? g5h.resetTs : null,
                supportsThinking: true
              }}
            ];
            if (includeClaudeFallback) {{
              modelsToRender.push({{
                id: 'claude-models-4-6',
                displayName: 'Claude Models (Opus 4.6 / Sonnet 4.6)',
                provider: 'Anthropic Claude',
                providerCode: 'anthropic',
                sortOrder: 2,
                has5h: true,
                hasWeekly: true,
                remainingWkPct: (cWk ? pctClaudeWkInt : 0),
                resetWkTs: (cWk ? cWk.resetTs : defWkTs),
                remaining5hPct: (c5h ? pctClaude5hInt : 0),
                reset5hTs: (c5h ? c5h.resetTs : 0),
                supportsThinking: true
              }});
            }}
          }}
        }}

        // Strict display order: 1. Gemini 4 Ultra/Argon, 2. Gemini 3.8 Flash, 3. Claude Models
        modelsToRender.sort((a, b) => {{
          const getOrder = (m) => {{
            const id = (m.id || '').toLowerCase();
            const dn = (m.displayName || '').toLowerCase();
            if (id === 'gemini-models' || id === 'gemini-models-ultra' || id.includes('carbon') || dn.includes('carbon')) return 1;
            if (id.includes('argon') || dn.includes('argon')) return 1;
            if (id.includes('flash') || dn.includes('flash') || dn === 'gemini' || dn === 'gemini models') return 2;
            if (id.includes('claude') || dn.includes('claude') || dn.includes('opus') || dn.includes('sonnet')) return 3;
            return m.sortOrder || 99;
          }};
          return getOrder(a) - getOrder(b);
        }});

        const renderCapsule = (label, pctVal, rtsVal, isClaude5h, isWeeklyExhausted) => {{
          const pctInt = Math.round(pctVal !== undefined && pctVal !== null ? pctVal : 100);
          let fillClass = 'fill-green';
          let trackClass = 'track-green';
          if (isAccountDisabled) {{
            fillClass = 'fill-disabled';
            trackClass = 'track-disabled';
          }} else if (isClaude5h && showClaude5hAsDisabled) {{
            fillClass = 'fill-red';
            trackClass = 'track-red';
          }} else if (pctInt <= 10) {{
            fillClass = 'fill-red';
            trackClass = 'track-red';
          }} else if (pctInt <= 25) {{
            fillClass = 'fill-yellow';
            trackClass = 'track-yellow';
          }} else if (!oq.available) {{
            fillClass = 'fill-disabled';
            trackClass = 'track-disabled';
          }}

          let cdHtml = '';
          if (isRegion) {{
            cdHtml = `<span>${{t('statusRegion')}}</span>`;
          }} else if (isVerificationRequired) {{
            cdHtml = `<span>${{t('statusVerification')}}</span>`;
          }} else if (isNotAuth) {{
            cdHtml = `<span>${{t('statusNotAuth')}}</span>`;
          }} else if (isTokenExpired) {{
            cdHtml = `<span>${{t('relayDisabledExpired')}}</span>`;
          }} else if (isClaude5h && showClaude5hAsDisabled) {{
            cdHtml = `<span>🚫</span> <span>${{t('disabledStatus')}}</span>`;
          }} else if (pctInt <= 0 || isWeeklyExhausted) {{
            cdHtml = `<span>⏳</span> <strong class="countdown-time mono" style="color:#fb7185" data-reset-ts="${{rtsVal || 0}}">...</strong>`;
          }} else if (rtsVal && pctInt < 100) {{
            cdHtml = `<span>⏳</span> <strong class="countdown-time mono" data-reset-ts="${{rtsVal}}">...</strong>`;
          }} else {{
            cdHtml = `<span style="color:${{oq.available ? '#10b981' : 'var(--text-muted)'}}">✓</span> <span>${{oq.available ? t('ready100Short') : t('needLogin')}}</span>`;
          }}

          const fillWidth = isAccountDisabled ? 0 : ((isClaude5h && showClaude5hAsDisabled) ? 0 : (isWeeklyExhausted ? 0 : (oq.available ? pctInt : 0)));
          const pctDisplay = isAccountDisabled ? '-' : ((isClaude5h && showClaude5hAsDisabled) ? '0%' : (isWeeklyExhausted ? '0%' : (oq.available ? pctInt + '%' : '-')));
          const title = `${{label}}: ${{isAccountDisabled ? '-' : (showClaude5hAsDisabled ? t('disabledStatus') : pctDisplay)}}${{rtsVal ? ' • ' + t('exactReleaseTime') + formatExactTime(rtsVal) : ''}}`;

          return `
            <div class="capsule-meter" title="${{title}}">
              <div class="capsule-track ${{trackClass}}">
                <div class="capsule-fill ${{fillClass}}" style="width: ${{fillWidth}}%"></div>
                <div class="capsule-content">
                  <span class="capsule-tag">${{label}}</span>
                  <div class="capsule-center">${{cdHtml}}</div>
                  <span class="capsule-pct mono">${{pctDisplay}}</span>
                </div>
              </div>
            </div>
          `;
        }};

        let blocksHtml = '';
        modelsToRender.forEach(m => {{
          const isClaude = (m.providerCode === 'anthropic' || (m.id && m.id.includes('claude')));
          const isArgon = (m.id && m.id.includes('argon')) || (m.displayName && m.displayName.includes('Argon'));
          const icon = isClaude ? '🟣' : '♊';
          const titleColor = isClaude ? 'var(--accent-purple)' : 'var(--accent-blue)';

          // Badges
          const tagHtml = (m.tagTitle && m.tagTitle.toLowerCase() !== 'thinking')
            ? `<span class="model-badge tag-${{m.tagTitle.toLowerCase()}}">${{m.tagTitle}}</span>`
            : '';

          // 7D Quota is always rendered
          const wkPct = m.remainingWkPct !== undefined ? m.remainingWkPct : (isClaude ? (cWk ? pctClaudeWkInt : 100) : pctWkInt);
          const wkRts = m.resetWkTs || (isClaude ? (cWk ? cWk.resetTs : null) : (gWk ? gWk.resetTs : null)) || (m.resetTs || (cWk ? cWk.resetTs : null));
          const isWkExhausted = isClaude
            ? isClaudeWkExhausted
            : (wkPct <= 1);

          let capsulesHtml = renderCapsule(t('labelWeekly') || '7D', wkPct, wkRts, false, isWkExhausted);

          // 5H is rendered for all models with has5h !== false
          const has5h = m.has5h !== false;
          if (has5h) {{
            const h5Pct = m.remaining5hPct !== undefined ? m.remaining5hPct : (isClaude ? (c5h ? pctClaude5hInt : 100) : pct5hInt);
            const nowSeconds = Date.now() / 1000;
            const h5Rts = (m.reset5hTs !== undefined)
              ? m.reset5hTs
              : ((isClaude && c5h && c5h.resetTs)
                ? c5h.resetTs
                : ((!isClaude && g5h && g5h.resetTs && (g5h.resetTs - nowSeconds <= 5.5 * 3600))
                  ? g5h.resetTs
                  : ((m.resetTs && (m.resetTs - nowSeconds <= 5.5 * 3600)) ? m.resetTs : null)));
            capsulesHtml += renderCapsule(t('label5h') || '5H', h5Pct, h5Rts, isClaude, isWkExhausted);
          }}

          const modelTitleTip = m.tagDescription && m.tagDescription !== m.displayName
            ? `${{m.displayName}} — ${{m.tagDescription}}`
            : m.displayName;

          blocksHtml += `
            <div class="model-quota-block">
              <div class="model-header">
                <div class="model-name-group">
                  <span class="model-icon">${{icon}}</span>
                  <span class="model-name" style="color:${{titleColor}}" title="${{escAttr(modelTitleTip)}}">${{m.displayName}}</span>
                  ${{tagHtml}}
                </div>
              </div>
              <div class="model-capsules">
                ${{capsulesHtml}}
              </div>
            </div>
          `;
        }});

        modelQuotasHtml = `
          <div class="models-container">
            ${{blocksHtml}}
          </div>
        `;

        const subObj = acc.subscription || {{}};
        const isUltraAcc = (subObj.tier === 'ULTRA');
        const tierBadgeHtml = renderTierBadge(subObj);
        const dispEmail = formatEmail(acc.email);
        const emailTip = emailMasked ? `${{dispEmail}} (${{t('emailMaskedTip')}})` : (acc.email || '');
        const card = document.createElement('div');
        card.className = `account-card ${{isExhausted ? 'card-exhausted' : (isUltraAcc ? 'card-ultra' : '')}}`;
        card.innerHTML = `
          <div class="acc-header">
            <div class="acc-title-area">
              <div class="acc-id-badge">${{acc.id}}</div>
              <div style="min-width:0;flex:1">
                <div class="acc-name">${{acc.name}}</div>
                <div class="acc-email" title="${{escAttr(emailTip)}}">${{escAttr(dispEmail)}}</div>
              </div>
            </div>
            ${{tierBadgeHtml}}
          </div>
          ${{isAnomalyState ? `<div class="acc-status-row">
            <span class="status-tag ${{badgeClass}}" title="${{usability.reason || ''}}">${{statusLabel}}</span>
          </div>` : ''}}

          ${{modelQuotasHtml}}

          <!-- Local Token Stats Block -->
          <div class="metric-block">
            <div style="font-size:0.75rem;font-weight:700;color:#cbd5e1;margin-bottom:0.5rem;display:flex;align-items:center;justify-content:space-between">
              <span>${{t('localHistory')}}</span>
              <span class="mono" style="font-size:0.75rem;color:#fff">${{formatNumber(acc.stats_all.total_tokens)}} <span style="font-size:0.6875rem;color:var(--text-muted)">${{t('totalTokens')}}</span></span>
            </div>
            <div class="breakdown-chips">
              <div class="chip">${{t('chip5hTok')}} <strong>${{formatNumber(acc.stats_5h.total_tokens)}}</strong></div>
              <div class="chip">${{t('chip5hReq')}} <strong>${{acc.stats_5h.requests}}</strong></div>
              <div class="chip">${{t('chip7dTok')}} <strong>${{formatNumber(acc.stats_7d.total_tokens)}}</strong></div>
              <div class="chip">${{t('chip7dReq')}} <strong>${{acc.stats_7d.requests}}</strong></div>
            </div>
            <div class="chart-container" style="height:36px;margin-top:0.5rem">
              ${{sparklineBars}}
            </div>
          </div>

          ${{usability.code === 'COOLDOWN_5H' ? `
          <div style="margin-top:0.6rem;padding:0.45rem 0.65rem;background:rgba(234,179,8,0.08);border:1px dashed rgba(234,179,8,0.3);border-radius:8px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.4rem">
            <span style="font-size:0.6875rem;color:#fef08a;display:flex;align-items:center;gap:4px">
              <span>⚡</span> <span>${{t('relayCooldownHint')}}</span>
            </span>
            ${{canInitiateRelay ? `
            <button class="btn-relay-quick" onclick="openAccountRelay('${{acc.name}}')">${{t('btnRelay')}} ➔</button>
            ` : `
            <button class="btn-relay-quick disabled" disabled title="${{relayDisabledReason}}">${{t('btnRelay')}} ➔</button>
            `}}
          </div>
          ` : ''}}

          <!-- Footer with PID, Shortcut, and Account Relay -->
          <div class="acc-footer">
            <div style="display:flex;align-items:center;gap:0.4rem;min-width:0;overflow:hidden">
              <span class="pid-tag ${{acc.active_pids && acc.active_pids.length ? 'active' : ''}}" title="${{acc.active_pids && acc.active_pids.length ? 'PID: ' + acc.active_pids.join(', ') : ''}}">
                ${{pidText}}
              </span>
              <span class="alias-pill mono" title="${{t('aliasTitle')}}agy-${{acc.id}} / agy-${{acc.name}}">agy-${{acc.id}}</span>
            </div>
            ${{relayCardBtnHtml}}
          </div>
        `;
        container.appendChild(card);
      }});

      // Render Remote Peers Status Bar (only when remote peers are configured)
      const remotePeers = Array.isArray(data.remote_peers) ? data.remote_peers : [];
      const peersBar = document.getElementById('remote-peers-bar');
      if (peersBar) {{
        if (remotePeers.length > 0) {{
          peersBar.style.display = 'flex';
          let pillsHtml = `<div class="remote-peers-list"><span style="color:#7dd3fc;font-weight:700">${{t('remoteHostsLabel')}}</span>`;
          remotePeers.forEach(p => {{
            const isOnline = p.status === 'online';
            const cls = isOnline ? 'online' : 'offline';
            const srcParts = (p.sources || []).map(s => `${{s.kind === 'desktop' ? 'Desktop' : (s.kind === 'ide' ? 'IDE' : (s.kind === 'cli' ? 'CLI' : s.label))}} ${{s.conversation_count || 0}}`);
            const srcText = srcParts.length ? ` · ${{srcParts.join(' / ')}}` : '';
            const syncLabel = isOnline
              ? `${{t('peerOnline')}}${{p.last_sync_at ? ' · ' + p.last_sync_at.slice(11, 16) : ''}}`
              : (p.last_sync_at ? `${{t('peerOfflineCached')}} ${{p.last_sync_at.slice(5, 16)}}` : t('peerOfflineNoData'));
            const titleAttr = p.error ? ` title="${{escAttr(p.error)}}"` : '';
            pillsHtml += `<span class="peer-pill ${{cls}}"${{titleAttr}}><span class="peer-dot ${{cls}}"></span><strong>${{escAttr(p.label || p.id)}}</strong><span style="opacity:0.78">${{escAttr(syncLabel)}}${{escAttr(srcText)}}</span></span>`;
          }});
          pillsHtml += `</div><button class="peer-sync-btn" id="btn-sync-peers" onclick="syncRemotePeers()">${{t('syncPeersBtn')}}</button>`;
          peersBar.innerHTML = pillsHtml;
        }} else {{
          peersBar.style.display = 'none';
          peersBar.innerHTML = '';
        }}
      }}

      // Setup Combined Activity Tabs (Heatmap + Trend Chart)
      const heatmapTabs = document.getElementById('heatmap-tabs');
      const allLabel = remotePeers.length > 0 ? t('allHostsCombined') : t('allCombined');
      heatmapTabs.innerHTML = `<button class="tab-btn" id="btn-tab-all" data-tab-key="all" onclick="switchAccountView('all', this)">${{allLabel}}</button>`;
      if (remotePeers.length > 0) {{
        const localBtn = document.createElement('button');
        localBtn.className = 'tab-btn';
        localBtn.setAttribute('data-tab-key', 'local');
        localBtn.innerText = t('localHostOnly');
        localBtn.onclick = () => switchAccountView('local', localBtn);
        heatmapTabs.appendChild(localBtn);

        remotePeers.forEach(p => {{
          const key = `peer:${{p.id}}`;
          const btn = document.createElement('button');
          btn.className = 'tab-btn';
          btn.setAttribute('data-tab-key', key);
          const dot = p.status === 'online' ? '●' : '○';
          btn.innerText = `${{dot}} ${{p.label || p.id}}`;
          btn.onclick = () => switchAccountView(key, btn);
          heatmapTabs.appendChild(btn);
        }});
      }}
      boardAccounts.forEach(acc => {{
        const btn = document.createElement('button');
        btn.className = 'tab-btn';
        btn.setAttribute('data-tab-key', acc.name);
        btn.innerText = `${{t('accTabPrefix')}} ${{acc.id}} (${{acc.name}})`;
        btn.onclick = () => switchAccountView(acc.name, btn);
        heatmapTabs.appendChild(btn);
      }});

      // Render Initial Activity Views (Heatmap & Trend Chart)
      switchAccountView(currentAccount || 'all');

      // Setup Table Tabs
      const tabsContainer = document.getElementById('account-tabs');
      tabsContainer.innerHTML = `<button class="tab-btn active" id="btn-tab-table-all" onclick="filterTable('all', this)">${{t('allAccTab')}}</button>`;
      boardAccounts.forEach(acc => {{
        const btn = document.createElement('button');
        btn.className = 'tab-btn';
        btn.innerText = `${{t('accTabPrefix')}} ${{acc.id}} (${{acc.name}})`;
        btn.onclick = () => filterTable(acc.name, btn);
        tabsContainer.appendChild(btn);
      }});

      // Render Detailed Table
      renderTable(currentTableAccount || 'all');
      renderAccountAdmin();
      applyAccountAdminVisibility();
    }}

    let currentTrendDimension = 'total';

    function setTrendDimension(dim, clickedBtn) {{
      currentTrendDimension = dim;
      document.querySelectorAll('#dimension-selector .range-btn').forEach(b => b.classList.remove('active'));
      if (clickedBtn) {{
        clickedBtn.classList.add('active');
      }}
      renderTrendChart(currentAccount, currentTrendRange);
    }}

    function setTrendScale(scale, clickedBtn) {{
      currentTrendScale = scale;
      document.querySelectorAll('#scale-selector .range-btn').forEach(b => b.classList.remove('active'));
      if (clickedBtn) {{
        clickedBtn.classList.add('active');
      }}
      renderTrendChart(currentAccount, currentTrendRange);
    }}

    function resolveActivitySource(accountName) {{
      const todayDate = data.today_date || new Date().toISOString().slice(0, 10);
      let sourceCalendar = {{}};
      let sourceTodayHourly = {{}};
      let todayStat = {{ total_tokens: 0, requests: 0 }};

      if (accountName === 'all') {{
        sourceCalendar = data.totals_calendar || {{}};
        sourceTodayHourly = data.totals_today_hourly || {{}};
        todayStat = (data.totals && data.totals.today) ? data.totals.today : (sourceCalendar[todayDate] || todayStat);
      }} else if (accountName === 'local') {{
        sourceCalendar = data.local_totals_calendar || data.totals_calendar || {{}};
        sourceTodayHourly = data.local_totals_today_hourly || data.totals_today_hourly || {{}};
        todayStat = (data.local_totals && data.local_totals.today) ? data.local_totals.today : (sourceCalendar[todayDate] || todayStat);
      }} else if (String(accountName || '').startsWith('peer:')) {{
        const pid = String(accountName).slice(5);
        const peer = (data.remote_peers || []).find(p => p.id === pid);
        sourceCalendar = peer ? (peer.calendar_stats || {{}}) : {{}};
        sourceTodayHourly = peer ? (peer.today_hourly || {{}}) : {{}};
        todayStat = (peer && peer.today_stats) ? peer.today_stats : (sourceCalendar[todayDate] || todayStat);
      }} else {{
        const acc = (data.accounts || []).find(a => a.name === accountName);
        sourceCalendar = acc ? (acc.calendar_stats || {{}}) : {{}};
        sourceTodayHourly = acc ? (acc.today_hourly || {{}}) : {{}};
        todayStat = (acc && acc.today_stats) ? acc.today_stats : (sourceCalendar[todayDate] || todayStat);
      }}
      return {{ sourceCalendar, sourceTodayHourly, todayStat, todayDate }};
    }}

    function switchAccountView(accountName, clickedBtn) {{
      currentAccount = accountName;
      document.querySelectorAll('#heatmap-tabs .tab-btn').forEach(b => b.classList.remove('active'));
      if (clickedBtn) {{
        clickedBtn.classList.add('active');
      }} else {{
        const matchedTab = Array.from(document.querySelectorAll('#heatmap-tabs .tab-btn')).find(
          b => b.getAttribute('data-tab-key') === accountName
        ) || document.querySelector('#heatmap-tabs .tab-btn');
        if (matchedTab) matchedTab.classList.add('active');
      }}
      renderHeatmap(accountName, currentHeatmapRange);
      renderTrendChart(accountName, currentTrendRange);
    }}

    function setTrendRange(rangeKey, clickedBtn) {{
      currentTrendRange = rangeKey;
      document.querySelectorAll('#trend-range-selector .range-btn').forEach(b => b.classList.remove('active'));
      if (clickedBtn) {{
        clickedBtn.classList.add('active');
      }}
      renderTrendChart(currentAccount, rangeKey);
    }}

    function setHeatmapRange(rangeKey, clickedBtn) {{
      currentHeatmapRange = rangeKey;
      document.querySelectorAll('#heatmap-range-selector .range-btn').forEach(b => b.classList.remove('active'));
      if (clickedBtn) {{
        clickedBtn.classList.add('active');
      }}
      renderHeatmap(currentAccount, rangeKey);
    }}

    function renderHeatmap(accountName, rangeKey) {{
      if (!rangeKey) rangeKey = currentHeatmapRange;
      const {{ sourceCalendar, todayStat, todayDate }} = resolveActivitySource(accountName);

      const allDays = Object.values(sourceCalendar);
      if (!allDays.length) return;

      const firstDate = new Date(allDays[0].date);
      let firstDow = (firstDate.getUTCDay() + 6) % 7; // Mon=0, Sun=6

      let currentWeek = new Array(firstDow).fill(null);
      const allWeeks = [];

      allDays.forEach(d => {{
        currentWeek.push(d);
        if (currentWeek.length === 7) {{
          allWeeks.push(currentWeek);
          currentWeek = [];
        }}
      }});
      if (currentWeek.length > 0) {{
        while (currentWeek.length < 7) {{
          currentWeek.push(null);
        }}
        allWeeks.push(currentWeek);
      }}

      let weeks = allWeeks;
      if (rangeKey === 'current') {{
        weeks = allWeeks.slice(-1);
      }} else if (rangeKey === '4w') {{
        weeks = allWeeks.slice(-4);
      }}

      const displayedDays = weeks.flat().filter(d => d !== null);
      const activeDays = displayedDays.filter(d => d.total_tokens > 0);
      const totalTokens = displayedDays.reduce((sum, d) => sum + d.total_tokens, 0);
      const totalRequests = displayedDays.reduce((sum, d) => sum + d.requests, 0);
      const maxDay = displayedDays.reduce((prev, curr) => (curr.total_tokens > prev.total_tokens ? curr : prev), {{ total_tokens: 0, date: '-' }});

      const summaryContainer = document.getElementById('heatmap-summary-chips');
      if (summaryContainer) {{
        summaryContainer.innerHTML = `
          <div class="metric-chip highlight-cyan">${{t('todayUsage')}} <strong>${{formatNumber(todayStat.total_tokens)}}</strong> <span class="chip-sub">(${{todayStat.requests}}${{t('unitTimes')}})</span></div>
          <div class="metric-chip">${{t('activeDays')}} <strong>${{activeDays.length}} / ${{displayedDays.length}} ${{t('unitDays')}}</strong></div>
          <div class="metric-chip">${{t('rangeTotal')}} <strong>${{formatNumber(totalTokens)}}</strong></div>
          <div class="metric-chip">${{t('totalCalls')}} <strong>${{formatNumber(totalRequests)}}</strong></div>
          <div class="metric-chip">${{t('peakDay')}} <strong>${{formatNumber(maxDay.total_tokens)}}</strong> <span class="chip-sub">(${{maxDay.date}})</span></div>
        `;
      }}

      const nonZeroVals = activeDays.map(d => d.total_tokens).sort((a, b) => a - b);
      const maxTok = nonZeroVals.length ? nonZeroVals[nonZeroVals.length - 1] : 0;
      let q1, q2, q3;
      if (nonZeroVals.length >= 4) {{
        q1 = nonZeroVals[Math.floor(nonZeroVals.length * 0.25)];
        q2 = nonZeroVals[Math.floor(nonZeroVals.length * 0.5)];
        q3 = nonZeroVals[Math.floor(nonZeroVals.length * 0.75)];
      }} else if (maxTok > 0) {{
        q1 = Math.round(maxTok * 0.15);
        q2 = Math.round(maxTok * 0.40);
        q3 = Math.round(maxTok * 0.75);
      }} else {{
        q1 = 10000; q2 = 50000; q3 = 200000;
      }}

      function getLevel(tok) {{
        if (!tok || tok <= 0) return 0;
        if (tok <= q1) return 1;
        if (tok <= q2) return 2;
        if (tok <= q3) return 3;
        return 4;
      }}

      const gridContainer = document.getElementById('heatmap-grid-container');
      if (gridContainer) {{
        gridContainer.innerHTML = '';

        let bodyHtml = `
          <div class="heatmap-body">
            <div class="heatmap-days-labels">
              <span>${{t('dayMon')}}</span>
              <span></span>
              <span>${{t('dayWed')}}</span>
              <span></span>
              <span>${{t('dayFri')}}</span>
              <span></span>
              <span>${{t('daySun')}}</span>
            </div>
            <div class="heatmap-weeks-container">
        `;

        weeks.forEach((week, wIdx) => {{
          bodyHtml += `<div class="heatmap-week-col">`;
          week.forEach((day, dIdx) => {{
            if (!day) {{
              bodyHtml += `<div class="heatmap-cell level-0" style="opacity:0.2;pointer-events:none"></div>`;
            }} else {{
              const isToday = (day.date === todayDate);
              const lvl = getLevel(day.total_tokens);
              bodyHtml += `
                <div class="heatmap-cell level-${{lvl}} ${{isToday ? 'today-cell' : ''}}" 
                     data-date="${{day.date}}" 
                     data-tokens="${{day.total_tokens}}"
                     data-prompt="${{day.prompt_tokens}}"
                     data-cached="${{day.cached_tokens || 0}}"
                     data-candidate="${{day.candidate_tokens || 0}}"
                     data-thinking="${{day.thinking_tokens}}"
                     data-output="${{day.output_tokens}}"
                     data-reqs="${{day.requests}}"
                     data-models="${{encodeURIComponent(JSON.stringify(day.models || {{}}))}}"
                     data-istoday="${{isToday ? '1' : '0'}}"
                     onmouseenter="showHeatmapTooltip(event, this)"
                     onmousemove="moveHeatmapTooltip(event)"
                     onmouseleave="hideHeatmapTooltip()">
                </div>
              `;
            }}
          }});
          bodyHtml += `</div>`;
        }});

        bodyHtml += `</div></div>`;
        gridContainer.innerHTML = bodyHtml;
      }}
    }}

    // ==========================================
    // Token Trend Curve Chart Renderer
    // ==========================================
    function renderTrendChart(accountName, rangeKey) {{
      const {{ sourceCalendar, sourceTodayHourly, todayStat, todayDate }} = resolveActivitySource(accountName);
      const isHourly = (rangeKey === 'today');
      const rawCurrentHour = (typeof data.current_hour === 'number') ? data.current_hour : new Date().getHours();
      const currentHour = Math.max(0, Math.min(23, rawCurrentHour));
      const currentHourKey = String(currentHour).padStart(2, '0') + ':00';

      let chartDays = [];
      if (isHourly) {{
        const allHours = [];
        let lastNonZeroHour = 0;
        for (let h = 0; h < 24; h++) {{
          const hKey = String(h).padStart(2, '0') + ':00';
          const bucket = (sourceTodayHourly && sourceTodayHourly[hKey]) ? sourceTodayHourly[hKey] : {{
            date: `${{todayDate}} ${{hKey}}`,
            hour: hKey,
            requests: 0,
            prompt_tokens: 0,
            candidate_tokens: 0,
            cached_tokens: 0,
            thinking_tokens: 0,
            output_tokens: 0,
            total_tokens: 0,
            models: {{}},
          }};
          const normalized = Object.assign({{ date: `${{todayDate}} ${{hKey}}`, hour: hKey }}, bucket);
          if ((normalized.total_tokens || 0) > 0) lastNonZeroHour = h;
          allHours.push(normalized);
        }}
        const endHour = Math.max(currentHour, lastNonZeroHour);
        chartDays = allHours.slice(0, endHour + 1);
      }} else {{
        const allDays = Object.values(sourceCalendar);
        if (!allDays.length) return;

        chartDays = allDays;
        if (rangeKey === '7d') {{
          chartDays = allDays.slice(-7);
        }} else if (rangeKey === '14d') {{
          chartDays = allDays.slice(-14);
        }} else if (rangeKey === 'sep') {{
          chartDays = allDays.filter(d => d.date >= '2026-09-01');
        }}
      }}
      if (!chartDays.length) return;

      const totalTok = chartDays.reduce((sum, d) => sum + (d.total_tokens || 0), 0);
      const totalReq = chartDays.reduce((sum, d) => sum + (d.requests || 0), 0);
      const avgTok = chartDays.length ? Math.round(totalTok / chartDays.length) : 0;
      const maxDay = chartDays.reduce((prev, curr) => ((curr.total_tokens || 0) > (prev.total_tokens || 0) ? curr : prev), {{ total_tokens: 0, date: '-', hour: '-' }});

      const MODEL_COLORS = {{
        'Gemini 4 Neon': '#2dd4bf',
        'Gemini 4 Carbon': '#22d3ee',
        'Gemini 4 Argon': '#38bdf8',
        'Gemini Helium': '#f472b6',
        'Gemini 4 Hydrogen': '#818cf8',
        'Gemini 3.8 Flash': '#10b981',
        'Claude Models': '#c084fc',
        'Gemini Pro': '#f59e0b',
        'GPT Models': '#06b6d4',
        'Other': '#94a3b8'
      }};

      const activeModelsSet = new Set();
      chartDays.forEach(d => {{
        if (d.models) {{
          Object.keys(d.models).forEach(m => {{
            if (d.models[m] > 0) activeModelsSet.add(m);
          }});
        }}
      }});
      const canonicalOrder = ['Gemini 4 Neon', 'Gemini 4 Carbon', 'Gemini 4 Argon', 'Gemini Helium', 'Gemini 4 Hydrogen', 'Gemini 3.8 Flash', 'Claude Models', 'Gemini Pro', 'GPT Models', 'Other'];
      let activeModels = canonicalOrder.filter(m => activeModelsSet.has(m));
      activeModelsSet.forEach(m => {{
        if (!activeModels.includes(m)) activeModels.push(m);
      }});
      if (!activeModels.length) {{
        activeModels = ['Gemini 3.8 Flash'];
      }}

      // Update Trend Footer Stats
      const footer = document.getElementById('trend-stats-footer') || document.getElementById('trend-summary-chips');
      if (footer) {{
        if (currentTrendDimension === 'models') {{
          let modelChips = `
            <div class="metric-chip highlight-cyan">${{t('todayUsage')}} <strong>${{formatNumber(todayStat.total_tokens)}}</strong> <span class="chip-sub">(${{todayStat.requests}}${{t('unitTimes')}})</span></div>
          `;
          activeModels.forEach(m => {{
            const col = MODEL_COLORS[m] || '#94a3b8';
            const mTotal = chartDays.reduce((sum, d) => sum + ((d.models && d.models[m]) ? d.models[m] : 0), 0);
            const mPct = totalTok > 0 ? Math.round((mTotal / totalTok) * 100) : 0;
            modelChips += `
              <div class="metric-chip" style="border-color:${{col}}55">
                <span style="color:${{col}};margin-right:2px">●</span> ${{m}} <strong>${{formatNumber(mTotal)}}</strong> <span class="chip-sub">(${{mPct}}%)</span>
              </div>
            `;
          }});
          const tailSummaryChips = isHourly
            ? `
              <div class="metric-chip">${{t('peakHour')}} <strong>${{formatNumber(maxDay.total_tokens)}}</strong> <span class="chip-sub">(${{maxDay.total_tokens > 0 ? (maxDay.hour || '-') : '-'}})</span></div>
              <div class="metric-chip">${{t('hourlyAvg')}} <strong>${{formatNumber(avgTok)}}</strong></div>
            `
            : `
              <div class="metric-chip">${{t('rangeTotal')}} <strong>${{formatNumber(totalTok)}}</strong></div>
              <div class="metric-chip">${{t('dailyAvg')}} <strong>${{formatNumber(avgTok)}}</strong></div>
            `;
          modelChips += tailSummaryChips;
          footer.innerHTML = modelChips;
        }} else {{
          const todayPrompt = todayStat.prompt_tokens || 0;
          const todayCached = todayStat.cached_tokens || 0;
          const todayOut = (todayStat.candidate_tokens || 0) || ((todayStat.thinking_tokens || 0) + (todayStat.output_tokens || 0));
          const tailSummaryChips = isHourly
            ? `
              <div class="metric-chip">${{t('peakHour')}} <strong>${{formatNumber(maxDay.total_tokens)}}</strong> <span class="chip-sub">(${{maxDay.total_tokens > 0 ? (maxDay.hour || '-') : '-'}})</span></div>
              <div class="metric-chip">${{t('hourlyAvg')}} <strong>${{formatNumber(avgTok)}}</strong></div>
            `
            : `
              <div class="metric-chip">${{t('rangeTotal')}} <strong>${{formatNumber(totalTok)}}</strong></div>
              <div class="metric-chip">${{t('dailyAvg')}} <strong>${{formatNumber(avgTok)}}</strong></div>
            `;
          footer.innerHTML = `
            <div class="metric-chip highlight-cyan">${{t('todayUsage')}} <strong>${{formatNumber(todayStat.total_tokens)}}</strong> <span class="chip-sub">(${{todayStat.requests}}${{t('unitTimes')}})</span></div>
            <div class="metric-chip" style="border-color:rgba(56,189,248,0.35)">读 <strong>${{formatNumber(todayPrompt)}}</strong></div>
            <div class="metric-chip" style="border-color:rgba(168,85,247,0.35)">缓存 <strong>${{formatNumber(todayCached)}}</strong></div>
            <div class="metric-chip" style="border-color:rgba(52,211,153,0.35)">写 <strong>${{formatNumber(todayOut)}}</strong></div>
            ${{tailSummaryChips}}
          `;
        }}
      }}

      // Render SVG Chart
      const wrapper = document.getElementById('trend-chart-wrapper') || document.getElementById('trend-chart-container');
      if (!wrapper) return;

      const svgW = 540;
      const svgH = 160;
      const padL = 48;
      const padR = 15;
      const padT = 18;
      const padB = 25;
      const plotW = svgW - padL - padR;
      const plotH = svgH - padT - padB;

      let maxVal = 1000;
      if (currentTrendDimension === 'total') {{
        maxVal = Math.max(...chartDays.map(d => d.total_tokens || 0), 1000);
      }} else if (currentTrendDimension === 'models') {{
        maxVal = Math.max(...chartDays.map(d => Math.max(...Object.values(d.models || {{}}), d.total_tokens || 0, 0)), 1000);
      }} else if (currentTrendDimension === 'breakdown') {{
        maxVal = Math.max(...chartDays.map(d => Math.max(d.total_tokens || 0, d.prompt_tokens || 0, d.cached_tokens || 0, d.candidate_tokens || 0)), 1000);
      }} else {{
        maxVal = Math.max(...chartDays.map(d => Math.max(d.prompt_tokens || 0, d.thinking_tokens || 0, d.output_tokens || 0)), 1000);
      }}
      const yMax = Math.ceil(maxVal * 1.15);
      const minLift = 8; // minimum visual height in px for days with tokens > 0

      function getY(val) {{
        if (!val || val <= 0) return padT + plotH;
        if (currentTrendScale === 'log') {{
          const logVal = Math.log10(Math.max(1, val));
          const logMax = Math.log10(Math.max(10, yMax));
          const ratio = Math.max(0, Math.min(1, logVal / logMax));
          return padT + plotH - (minLift + (plotH - minLift) * ratio);
        }} else {{
          const ratio = val / yMax;
          return padT + plotH - (minLift + (plotH - minLift) * ratio);
        }}
      }}

      const points = chartDays.map((d, i) => {{
        const x = chartDays.length > 1 ? padL + (i * (plotW / (chartDays.length - 1))) : padL + plotW / 2;
        const yTotal = getY(d.total_tokens || 0);
        const yPrompt = getY(d.prompt_tokens || 0);
        const yCached = getY(d.cached_tokens || 0);
        const yCandidate = getY((d.candidate_tokens || 0) || ((d.thinking_tokens || 0) + (d.output_tokens || 0)));
        const yThinking = getY(d.thinking_tokens || 0);
        const yOutput = getY(d.output_tokens || 0);
        const yModels = {{}};
        activeModels.forEach(m => {{
          yModels[m] = getY((d.models && d.models[m]) ? d.models[m] : 0);
        }});
        return {{ x, yTotal, yPrompt, yCached, yCandidate, yThinking, yOutput, yModels, d }};
      }});

      window._trendPoints = points;

      function formatYLabel(num) {{
        if (num >= 1000000) return (num / 1000000).toFixed(1) + 'M';
        if (num >= 1000) return (num / 1000).toFixed(0) + 'k';
        return String(Math.round(num));
      }}

      function buildSmoothPath(pts, yKey) {{
        if (!pts || !pts.length) return '';
        if (pts.length === 1) return `M ${{pts[0].x}} ${{pts[0][yKey]}}`;
        let path = `M ${{pts[0].x}} ${{pts[0][yKey]}}`;
        for (let i = 0; i < pts.length - 1; i++) {{
          const p0 = pts[i];
          const p1 = pts[i + 1];
          const cpX = (p0.x + p1.x) / 2;
          path += ` C ${{cpX}} ${{p0[yKey]}}, ${{cpX}} ${{p1[yKey]}}, ${{p1.x}} ${{p1[yKey]}}`;
        }}
        return path;
      }}

      function buildSmoothPathForModel(pts, modelName) {{
        if (!pts || !pts.length) return '';
        if (pts.length === 1) return `M ${{pts[0].x}} ${{pts[0].yModels[modelName]}}`;
        let path = `M ${{pts[0].x}} ${{pts[0].yModels[modelName]}}`;
        for (let i = 0; i < pts.length - 1; i++) {{
          const p0 = pts[i];
          const p1 = pts[i + 1];
          const cpX = (p0.x + p1.x) / 2;
          path += ` C ${{cpX}} ${{p0.yModels[modelName]}}, ${{cpX}} ${{p1.yModels[modelName]}}, ${{p1.x}} ${{p1.yModels[modelName]}}`;
        }}
        return path;
      }}

      let linesSvg = '';
      let legendSvg = '';

      if (currentTrendDimension === 'total') {{
        const pathTotal = buildSmoothPath(points, 'yTotal');
        const areaTotal = points.length ? `${{pathTotal}} L ${{points[points.length - 1].x}} ${{padT + plotH}} L ${{points[0].x}} ${{padT + plotH}} Z` : '';
        linesSvg = `
          ${{areaTotal ? `<path d="${{areaTotal}}" fill="url(#trendAreaGrad)"/>` : ''}}
          ${{pathTotal ? `<path d="${{pathTotal}}" fill="none" stroke="#38bdf8" stroke-width="2.5" stroke-linecap="round" filter="url(#glow)"/>` : ''}}
        `;
        legendSvg = `
          <g class="chart-legend" transform="translate(${{padL + 6}}, ${{padT - 6}})">
            <circle cx="4" cy="4" r="3.5" fill="#38bdf8"/>
            <text x="12" y="7" fill="#94a3b8" font-size="9" font-family="'JetBrains Mono', monospace">${{t('dimTotal')}} (Total)</text>
          </g>
        `;
      }} else if (currentTrendDimension === 'models') {{
        const pathTotal = buildSmoothPath(points, 'yTotal');
        let modelPathsHtml = '';
        activeModels.forEach(m => {{
          const col = MODEL_COLORS[m] || '#94a3b8';
          const pathM = buildSmoothPathForModel(points, m);
          if (pathM) {{
            modelPathsHtml += `<path d="${{pathM}}" fill="none" stroke="${{col}}" stroke-width="2.2" stroke-linecap="round" filter="url(#glow)"/>`;
          }}
        }});
        linesSvg = `
          ${{pathTotal ? `<path d="${{pathTotal}}" fill="none" stroke="#64748b" stroke-width="1.2" stroke-dasharray="3,3"/>` : ''}}
          ${{modelPathsHtml}}
        `;

        let legendItems = '';
        let curX = 4;
        activeModels.forEach(m => {{
          const col = MODEL_COLORS[m] || '#94a3b8';
          legendItems += `
            <circle cx="${{curX}}" cy="4" r="3" fill="${{col}}"/>
            <text x="${{curX + 6}}" y="7" fill="${{col}}" font-size="8.5" font-family="'JetBrains Mono', monospace">${{m}}</text>
          `;
          curX += m.length * 6.0 + 16;
        }});
        legendItems += `
          <line x1="${{curX}}" y1="4" x2="${{curX + 12}}" y2="4" stroke="#64748b" stroke-dasharray="2,2"/>
          <text x="${{curX + 16}}" y="7" fill="#94a3b8" font-size="8.5" font-family="'JetBrains Mono', monospace">${{t('dimTotal') || '总计'}}</text>
        `;
        legendSvg = `
          <g class="chart-legend" transform="translate(${{padL + 6}}, ${{padT - 6}})">
            ${{legendItems}}
          </g>
        `;
      }} else if (currentTrendDimension === 'breakdown') {{
        const pathPrompt = buildSmoothPath(points, 'yPrompt');
        const pathCached = buildSmoothPath(points, 'yCached');
        const pathCandidate = buildSmoothPath(points, 'yCandidate');
        const pathTotal = buildSmoothPath(points, 'yTotal');
        linesSvg = `
          ${{pathTotal ? `<path d="${{pathTotal}}" fill="none" stroke="#64748b" stroke-width="1.2" stroke-dasharray="3,3"/>` : ''}}
          ${{pathPrompt ? `<path d="${{pathPrompt}}" fill="none" stroke="#38bdf8" stroke-width="2.2" stroke-linecap="round" filter="url(#glow)"/>` : ''}}
          ${{pathCached ? `<path d="${{pathCached}}" fill="none" stroke="#a855f7" stroke-width="2.2" stroke-linecap="round" filter="url(#glow)"/>` : ''}}
          ${{pathCandidate ? `<path d="${{pathCandidate}}" fill="none" stroke="#34d399" stroke-width="2.2" stroke-linecap="round" filter="url(#glow)"/>` : ''}}
        `;
        legendSvg = `
          <g class="chart-legend" transform="translate(${{padL + 6}}, ${{padT - 6}})">
            <circle cx="4" cy="4" r="3" fill="#38bdf8"/>
            <text x="11" y="7" fill="#38bdf8" font-size="8.5" font-family="'JetBrains Mono', monospace">读 Prompt</text>
            <circle cx="76" cy="4" r="3" fill="#a855f7"/>
            <text x="83" y="7" fill="#c084fc" font-size="8.5" font-family="'JetBrains Mono', monospace">缓存 Cache</text>
            <circle cx="152" cy="4" r="3" fill="#34d399"/>
            <text x="159" y="7" fill="#34d399" font-size="8.5" font-family="'JetBrains Mono', monospace">写 Output</text>
            <line x1="225" y1="4" x2="237" y2="4" stroke="#64748b" stroke-dasharray="2,2"/>
            <text x="241" y="7" fill="#94a3b8" font-size="8.5" font-family="'JetBrains Mono', monospace">总计 Total</text>
          </g>
        `;
      }} else {{
        const pathPrompt = buildSmoothPath(points, 'yPrompt');
        const pathThinking = buildSmoothPath(points, 'yThinking');
        const pathOutput = buildSmoothPath(points, 'yOutput');
        linesSvg = `
          ${{pathPrompt ? `<path d="${{pathPrompt}}" fill="none" stroke="#38bdf8" stroke-width="1.5" stroke-dasharray="2,2"/>` : ''}}
          ${{pathThinking ? `<path d="${{pathThinking}}" fill="none" stroke="#c084fc" stroke-width="2.2" stroke-linecap="round" filter="url(#glow)"/>` : ''}}
          ${{pathOutput ? `<path d="${{pathOutput}}" fill="none" stroke="#34d399" stroke-width="2.2" stroke-linecap="round" filter="url(#glow)"/>` : ''}}
        `;
        legendSvg = `
          <g class="chart-legend" transform="translate(${{padL + 6}}, ${{padT - 6}})">
            <circle cx="4" cy="4" r="3" fill="#c084fc"/>
            <text x="11" y="7" fill="#c084fc" font-size="8.5" font-family="'JetBrains Mono', monospace">思考 Thinking</text>
            <circle cx="92" cy="4" r="3" fill="#34d399"/>
            <text x="99" y="7" fill="#34d399" font-size="8.5" font-family="'JetBrains Mono', monospace">纯输出 Output</text>
            <line x1="185" y1="4" x2="197" y2="4" stroke="#38bdf8" stroke-dasharray="2,2"/>
            <text x="201" y="7" fill="#38bdf8" font-size="8.5" font-family="'JetBrains Mono', monospace">输入 Prompt</text>
          </g>
        `;
      }}

      const yMid = padT + plotH / 2;
      const yBottom = padT + plotH;
      const yTop = padT;

      let xLabelsSvg = '';
      if (isHourly) {{
        const step = Math.max(1, Math.ceil((chartDays.length - 1) / 5));
        const highlightIdx = chartDays.findIndex(item => item.hour === currentHourKey);
        chartDays.forEach((d, i) => {{
          const isHighlight = (d.hour === currentHourKey);
          const pt = points[i];
          if (isHighlight) {{
            const anchor = pt.x > (svgW - 35) ? 'end' : (pt.x < 55 ? 'start' : 'middle');
            xLabelsSvg += `<text x="${{pt.x}}" y="${{yBottom + 16}}" fill="#06b6d4" font-weight="700" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="${{anchor}}">${{d.hour}}(${{t('nowSubLabel')}})</text>`;
          }} else if ((i % step === 0 || i === chartDays.length - 1) && (highlightIdx < 0 || Math.abs(i - highlightIdx) >= Math.max(1, Math.ceil(step / 2)))) {{
            xLabelsSvg += `<text x="${{pt.x}}" y="${{yBottom + 16}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="middle">${{d.hour}}</text>`;
          }}
        }});
      }} else {{
        const step = Math.max(1, Math.floor(chartDays.length / 5));
        chartDays.forEach((d, i) => {{
          const isToday = (d.date === todayDate);
          if (isToday) {{
            const pt = points[i];
            const label = d.date.slice(5); // MM-DD
            xLabelsSvg += `<text x="${{pt.x}}" y="${{yBottom + 16}}" fill="#06b6d4" font-weight="700" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="middle">${{label}}(${{t('todaySubLabel')}})</text>`;
          }} else if (i % step === 0 || i === chartDays.length - 1) {{
            const pt = points[i];
            const label = d.date.slice(5); // MM-DD
            xLabelsSvg += `<text x="${{pt.x}}" y="${{yBottom + 16}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="middle">${{label}}</text>`;
          }}
        }});
      }}

      let yLabelsSvg = '';
      if (currentTrendScale === 'log') {{
        yLabelsSvg = `
          <text x="${{padL - 8}}" y="${{yTop + 4}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="end">${{formatYLabel(yMax)}}</text>
          <text x="${{padL - 8}}" y="${{padT + plotH * 0.45 + 3}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="end">100k</text>
          <text x="${{padL - 8}}" y="${{padT + plotH * 0.75 + 3}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="end">1k</text>
          <text x="${{padL - 8}}" y="${{yBottom + 3}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="end">0</text>
        `;
      }} else {{
        yLabelsSvg = `
          <text x="${{padL - 8}}" y="${{yTop + 4}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="end">${{formatYLabel(yMax)}}</text>
          <text x="${{padL - 8}}" y="${{yMid + 3}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="end">${{formatYLabel(yMax / 2)}}</text>
          <text x="${{padL - 8}}" y="${{yBottom + 3}}" fill="#64748b" font-size="9" font-family="'JetBrains Mono', monospace" text-anchor="end">0</text>
        `;
      }}

      let circlesSvg = '';
      let todayBadgeSvg = '';
      points.forEach(p => {{
        const isHighlight = isHourly ? (p.d.hour === currentHourKey) : (p.d.date === todayDate);
        const hasData = (p.d.total_tokens > 0);
        const mDataAttr = encodeURIComponent(JSON.stringify(p.d.models || {{}}));
        const hourAttr = isHourly ? ` data-hour="${{p.d.hour || ''}}"` : '';
        if (isHighlight) {{
          circlesSvg += `
            <circle cx="${{p.x}}" cy="${{p.yTotal}}" r="5" fill="#06b6d4" stroke="#ffffff" stroke-width="2" class="trend-point today-point"
                    data-date="${{p.d.date}}"${{hourAttr}}
                    data-tokens="${{p.d.total_tokens}}"
                    data-reqs="${{p.d.requests}}"
                    data-prompt="${{p.d.prompt_tokens}}"
                    data-cached="${{p.d.cached_tokens || 0}}"
                    data-candidate="${{p.d.candidate_tokens || 0}}"
                    data-thinking="${{p.d.thinking_tokens}}"
                    data-output="${{p.d.output_tokens}}"
                    data-models="${{mDataAttr}}"
                    data-istoday="1"
                    onmouseenter="showHeatmapTooltip(event, this)"
                    onmousemove="moveHeatmapTooltip(event)"
                    onmouseleave="hideHeatmapTooltip()">
            </circle>
          `;
          const badgeX = Math.min(svgW - 25, Math.max(50, p.x));
          const textAnchor = p.x > (svgW - 70) ? 'end' : (p.x < 70 ? 'start' : 'middle');
          const badgeY = Math.max(14, p.yTotal - 10);
          todayBadgeSvg = `
            <text x="${{badgeX}}" y="${{badgeY}}" fill="#06b6d4" font-size="10" font-weight="700" font-family="'JetBrains Mono', monospace" text-anchor="${{textAnchor}}" filter="url(#glow)">${{isHourly ? t('nowDot') : t('todayDot')}}${{formatNumber(p.d.total_tokens)}}</text>
          `;
        }} else if (hasData) {{
          circlesSvg += `
            <circle cx="${{p.x}}" cy="${{p.yTotal}}" r="4" fill="#38bdf8" stroke="#090d16" stroke-width="2" class="trend-point has-data"
                    data-date="${{p.d.date}}"${{hourAttr}}
                    data-tokens="${{p.d.total_tokens}}"
                    data-reqs="${{p.d.requests}}"
                    data-prompt="${{p.d.prompt_tokens}}"
                    data-cached="${{p.d.cached_tokens || 0}}"
                    data-candidate="${{p.d.candidate_tokens || 0}}"
                    data-thinking="${{p.d.thinking_tokens}}"
                    data-output="${{p.d.output_tokens}}"
                    data-models="${{mDataAttr}}"
                    data-istoday="0"
                    onmouseenter="showHeatmapTooltip(event, this)"
                    onmousemove="moveHeatmapTooltip(event)"
                    onmouseleave="hideHeatmapTooltip()">
            </circle>
          `;
        }} else {{
          circlesSvg += `
            <circle cx="${{p.x}}" cy="${{p.yTotal}}" r="2" fill="rgba(148, 163, 184, 0.35)" stroke="#090d16" stroke-width="1" class="trend-point no-data"
                    data-date="${{p.d.date}}"${{hourAttr}}
                    data-tokens="${{p.d.total_tokens}}"
                    data-reqs="${{p.d.requests}}"
                    data-prompt="${{p.d.prompt_tokens}}"
                    data-cached="${{p.d.cached_tokens || 0}}"
                    data-candidate="${{p.d.candidate_tokens || 0}}"
                    data-thinking="${{p.d.thinking_tokens}}"
                    data-output="${{p.d.output_tokens}}"
                    data-models="${{mDataAttr}}"
                    data-istoday="0"
                    onmouseenter="showHeatmapTooltip(event, this)"
                    onmousemove="moveHeatmapTooltip(event)"
                    onmouseleave="hideHeatmapTooltip()">
            </circle>
          `;
        }}
      }});

      wrapper.innerHTML = `
        <svg class="trend-chart-svg" viewBox="0 0 ${{svgW}} ${{svgH}}" preserveAspectRatio="none"
             onmousemove="handleTrendChartHover(event)" onmouseleave="handleTrendChartLeave()">
          <defs>
            <linearGradient id="trendAreaGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.3"/>
              <stop offset="100%" stop-color="#38bdf8" stop-opacity="0.0"/>
            </linearGradient>
            <filter id="glow" x="-20%" y="-20%" width="140%" height="140%">
              <feGaussianBlur stdDeviation="3" result="coloredBlur"/>
              <feMerge>
                <feMergeNode in="coloredBlur"/>
                <feMergeNode in="SourceGraphic"/>
              </feMerge>
            </filter>
          </defs>

          <!-- Grid Lines -->
          <line x1="${{padL}}" y1="${{yTop}}" x2="${{padL + plotW}}" y2="${{yTop}}" stroke="rgba(255,255,255,0.06)" stroke-dasharray="3,3"/>
          <line x1="${{padL}}" y1="${{yMid}}" x2="${{padL + plotW}}" y2="${{yMid}}" stroke="rgba(255,255,255,0.06)" stroke-dasharray="3,3"/>
          <line x1="${{padL}}" y1="${{yBottom}}" x2="${{padL + plotW}}" y2="${{yBottom}}" stroke="rgba(255,255,255,0.1)"/>

          <!-- Y-Axis Labels -->
          ${{yLabelsSvg}}

          <!-- X-Axis Labels -->
          ${{xLabelsSvg}}

          <!-- Legend -->
          ${{legendSvg}}

          <!-- Area & Line Curves -->
          ${{linesSvg}}

          <!-- Vertical Hover Tracking Guide Line -->
          <line id="trend-hover-line" x1="0" y1="${{padT}}" x2="0" y2="${{padT + plotH}}" stroke="rgba(56, 189, 248, 0.5)" stroke-width="1.5" stroke-dasharray="2,2" style="opacity:0;pointer-events:none;transition:opacity 0.15s ease"/>

          <!-- Data Points & Today Badge -->
          ${{circlesSvg}}
          ${{todayBadgeSvg}}
        </svg>
      `;
    }}

    function handleTrendChartHover(event) {{
      if (!window._trendPoints || !window._trendPoints.length) return;
      const svg = event.currentTarget;
      const rect = svg.getBoundingClientRect();
      const mouseX = ((event.clientX - rect.left) / rect.width) * 540;
      let closest = window._trendPoints[0];
      let minDiff = Math.abs(mouseX - closest.x);
      for (let i = 1; i < window._trendPoints.length; i++) {{
        const diff = Math.abs(mouseX - window._trendPoints[i].x);
        if (diff < minDiff) {{
          minDiff = diff;
          closest = window._trendPoints[i];
        }}
      }}
      const hoverLine = document.getElementById('trend-hover-line');
      if (hoverLine) {{
        hoverLine.setAttribute('x1', closest.x);
        hoverLine.setAttribute('x2', closest.x);
        hoverLine.style.opacity = '1';
      }}
      const pt = document.querySelector(`.trend-point[data-date="${{closest.d.date}}"]`);
      if (pt) {{
        showHeatmapTooltip(event, pt);
      }}
    }}

    function handleTrendChartLeave() {{
      const hoverLine = document.getElementById('trend-hover-line');
      if (hoverLine) hoverLine.style.opacity = '0';
      hideHeatmapTooltip();
    }}

    // Heatmap Tooltip
    const tooltip = document.getElementById('heatmap-tooltip');
    function showHeatmapTooltip(event, el) {{
      const d = el.getAttribute('data-date');
      const hourKey = el.getAttribute('data-hour') || '';
      const isHourly = Boolean(hourKey);
      const isToday = el.getAttribute('data-istoday') === '1';
      const headerText = isHourly ? `${{d}}–${{hourKey.slice(0, 2)}}:59` : d;
      const subLabel = isHourly ? t('nowSubLabel') : t('todaySubLabel');
      const dateHeader = isToday ? `${{headerText}} <span style="color:var(--accent-cyan);font-weight:700">(${{subLabel}})</span>` : headerText;
      const tok = parseInt(el.getAttribute('data-tokens') || '0', 10);
      const req = parseInt(el.getAttribute('data-reqs') || '0', 10);
      const prompt = parseInt(el.getAttribute('data-prompt') || '0', 10);
      const cached = parseInt(el.getAttribute('data-cached') || '0', 10);
      const candidate = parseInt(el.getAttribute('data-candidate') || '0', 10);
      const think = parseInt(el.getAttribute('data-thinking') || '0', 10);
      const out = parseInt(el.getAttribute('data-output') || '0', 10);

      let modelsData = null;
      try {{
        const rawM = el.getAttribute('data-models');
        if (rawM) {{
          modelsData = JSON.parse(decodeURIComponent(rawM));
        }}
      }} catch (e) {{}}
      if (!modelsData && window._trendPoints) {{
        const ptMatch = window._trendPoints.find(p => p.d.date === d);
        if (ptMatch && ptMatch.d && ptMatch.d.models) {{
          modelsData = ptMatch.d.models;
        }}
      }}

      let modelsHtml = '';
      if (modelsData) {{
        const mEntries = Object.entries(modelsData).filter(([_, v]) => v > 0).sort((a, b) => b[1] - a[1]);
        if (mEntries.length > 0) {{
          modelsHtml += `<div style="margin-top:0.35rem;padding-top:0.25rem;border-top:1px solid rgba(255,255,255,0.08)">`;
          modelsHtml += `<div style="font-size:0.75rem;color:var(--text-muted);margin-bottom:2px">${{t('modelDist') || '模型分布'}}:</div>`;
          const mColors = {{
            'Gemini 4 Neon': '#2dd4bf',
            'Gemini 4 Carbon': '#22d3ee',
            'Gemini 4 Argon': '#38bdf8',
            'Gemini Helium': '#f472b6',
            'Gemini 4 Hydrogen': '#818cf8',
            'Gemini 3.8 Flash': '#10b981',
            'Claude Models': '#c084fc',
            'Gemini Pro': '#f59e0b',
            'GPT Models': '#06b6d4',
            'Other': '#94a3b8'
          }};
          mEntries.forEach(([mName, mVal]) => {{
            const col = mColors[mName] || '#94a3b8';
            const mPct = tok > 0 ? Math.round((mVal / tok) * 100) : 0;
            modelsHtml += `
              <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px">
                <span style="color:${{col}};display:flex;align-items:center;gap:4px">
                  <span style="width:6px;height:6px;border-radius:50%;background:${{col}};display:inline-block"></span>${{mName}}:
                </span>
                <span><strong style="color:${{col}}">${{formatNumber(mVal)}}</strong> <span style="color:var(--text-muted);font-size:0.72rem">(${{mPct}}%)</span></span>
              </div>
            `;
          }});
          modelsHtml += `</div>`;
        }}
      }}

      let hostsHtml = '';
      if (currentAccount === 'all' && Array.isArray(data.remote_peers) && data.remote_peers.length > 0 && tok > 0) {{
        const hostRows = [];
        const localDay = isHourly
          ? ((data.local_totals_today_hourly && data.local_totals_today_hourly[hourKey]) ? data.local_totals_today_hourly[hourKey] : null)
          : ((data.local_totals_calendar && data.local_totals_calendar[d]) ? data.local_totals_calendar[d] : null);
        if (localDay && localDay.total_tokens > 0) {{
          hostRows.push([t('localHostLabel'), localDay.total_tokens, '#38bdf8']);
        }}
        data.remote_peers.forEach(p => {{
          const pDay = isHourly
            ? ((p.today_hourly && p.today_hourly[hourKey]) ? p.today_hourly[hourKey] : null)
            : ((p.calendar_stats && p.calendar_stats[d]) ? p.calendar_stats[d] : null);
          if (pDay && pDay.total_tokens > 0) {{
            hostRows.push([p.label || p.id, pDay.total_tokens, '#34d399']);
          }}
        }});
        if (hostRows.length > 0) {{
          hostsHtml += `<div style="margin-top:0.35rem;padding-top:0.25rem;border-top:1px solid rgba(255,255,255,0.08)">`;
          hostsHtml += `<div style="font-size:0.75rem;color:var(--text-muted);margin-bottom:2px">${{t('hostDist')}}:</div>`;
          hostRows.forEach(([hName, hVal, hCol]) => {{
            const hPct = tok > 0 ? Math.round((hVal / tok) * 100) : 0;
            hostsHtml += `
              <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px">
                <span style="color:${{hCol}};display:flex;align-items:center;gap:4px">
                  <span style="width:6px;height:6px;border-radius:50%;background:${{hCol}};display:inline-block"></span>${{escAttr(hName)}}:
                </span>
                <span><strong style="color:${{hCol}}">${{formatNumber(hVal)}}</strong> <span style="color:var(--text-muted);font-size:0.72rem">(${{hPct}}%)</span></span>
              </div>
            `;
          }});
          hostsHtml += `</div>`;
        }}
      }}

      tooltip.innerHTML = `
        <div style="font-weight:700;color:#fff;margin-bottom:0.35rem;border-bottom:1px solid rgba(255,255,255,0.1);padding-bottom:0.25rem">${{dateHeader}}</div>
        <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px">
          <span style="color:var(--text-muted)">${{t('thTotal')}}:</span>
          <strong style="color:var(--accent-blue)">${{formatNumber(tok)}}</strong>
        </div>
        <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px">
          <span style="color:var(--text-muted)">${{t('thRequests')}}:</span>
          <strong>${{req}}</strong>
        </div>
        <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px">
          <span style="color:var(--text-muted);display:flex;align-items:center;gap:4px"><span style="width:6px;height:6px;border-radius:50%;background:#38bdf8;display:inline-block"></span>${{t('thPrompt')}}:</span>
          <span>${{formatNumber(prompt)}}</span>
        </div>
        <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px">
          <span style="color:var(--text-muted);display:flex;align-items:center;gap:4px"><span style="width:6px;height:6px;border-radius:50%;background:#a855f7;display:inline-block"></span>${{t('thCached')}}:</span>
          <span style="color:#c084fc;font-weight:600">${{formatNumber(cached)}}</span>
        </div>
        <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px">
          <span style="color:var(--text-muted);display:flex;align-items:center;gap:4px"><span style="width:6px;height:6px;border-radius:50%;background:#34d399;display:inline-block"></span>${{t('thOutput')}}:</span>
          <span>${{formatNumber(candidate || (think + out))}}</span>
        </div>
        <div style="display:flex;justify-content:space-between;gap:1.2rem;margin-bottom:2px;padding-left:10px">
          <span style="color:var(--text-muted)">└ ${{t('thThinking')}}:</span>
          <span style="color:#c084fc">${{formatNumber(think)}}</span>
        </div>
        <div style="display:flex;justify-content:space-between;gap:1.2rem;padding-left:10px">
          <span style="color:var(--text-muted)">└ 纯输出 (Out):</span>
          <span>${{formatNumber(out)}}</span>
        </div>
        ${{hostsHtml}}
        ${{modelsHtml}}
      `;
      tooltip.style.display = 'block';
      moveHeatmapTooltip(event);
    }}

    function moveHeatmapTooltip(event) {{
      const pad = 14;
      const tipWidth = tooltip.offsetWidth || 230;
      const tipHeight = tooltip.offsetHeight || 200;

      let left = event.clientX + pad;
      let top = event.clientY + pad;

      // Flip horizontally if overflowing right edge
      if (left + tipWidth > window.innerWidth - 12) {{
        left = event.clientX - tipWidth - pad;
      }}
      // Clamp to left screen edge
      if (left < 12) {{
        left = 12;
      }}

      // Flip vertically if overflowing bottom edge
      if (top + tipHeight > window.innerHeight - 12) {{
        top = event.clientY - tipHeight - pad;
      }}
      // Clamp to top screen edge
      if (top < 12) {{
        top = 12;
      }}

      tooltip.style.left = left + 'px';
      tooltip.style.top = top + 'px';
    }}

    function hideHeatmapTooltip() {{
      tooltip.style.display = 'none';
    }}

    // ==========================================
    // Table Filtering & Pagination
    // ==========================================
    let tableExpanded = false;

    function toggleTableExpand() {{
      tableExpanded = !tableExpanded;
      renderTable(currentTableAccount);
    }}

    function filterTable(filterAcc, clickedBtn) {{
      currentTableAccount = filterAcc;
      tableExpanded = false;
      document.querySelectorAll('#account-tabs .tab-btn').forEach(b => b.classList.remove('active'));
      if (clickedBtn) {{
        clickedBtn.classList.add('active');
      }} else {{
        const firstTab = document.querySelector('#account-tabs .tab-btn');
        if (firstTab) firstTab.classList.add('active');
      }}
      renderTable(filterAcc);
    }}

    function renderTable(filterAcc) {{
      currentTableAccount = filterAcc || 'all';
      const tbody = document.getElementById('detailed-table-body');
      if (!tbody) return;
      tbody.innerHTML = '';

      let allConvos = [];
      data.accounts.forEach(acc => {{
        if (acc.show_on_dashboard === false) return;
        if (filterAcc !== 'all' && acc.name !== filterAcc) return;

        (acc.conversations || []).forEach(c => {{
          allConvos.push({{
            accName: acc.name,
            accId: acc.id,
            ...c
          }});
        }});
      }});

      // Sort by last_modified descending (most recent first)
      allConvos.sort((a, b) => {{
        const ta = a.last_modified || '';
        const tb = b.last_modified || '';
        return tb.localeCompare(ta);
      }});

      const totalCount = allConvos.length;
      const displayConvos = tableExpanded ? allConvos : allConvos.slice(0, 10);

      displayConvos.forEach(c => {{
        const tr = document.createElement('tr');
        tr.innerHTML = `
          <td><strong style="color:var(--accent-blue)">${{c.accName}}</strong> <span style="font-size:0.75rem;color:var(--text-muted)">(ID:${{c.accId}})</span></td>
          <td>
            <div style="font-weight:600;color:#fff">${{c.title || 'Untitled'}}</div>
            <div class="mono" style="font-size:0.6875rem;color:var(--text-muted)">${{c.id}}</div>
          </td>
          <td class="mono" style="font-size:0.75rem">${{c.last_modified ? c.last_modified.slice(0, 19).replace('T', ' ') : '-'}}</td>
          <td class="mono"><strong>${{c.requests || 0}}</strong></td>
          <td class="mono">${{formatNumber(c.prompt_tokens || 0)}}</td>
          <td class="mono" style="color:#c084fc">${{formatNumber(c.cached_tokens || 0)}}</td>
          <td class="mono" style="color:var(--accent-purple)">${{formatNumber(c.thinking_tokens || 0)}}</td>
          <td class="mono" style="color:var(--accent-green)">${{formatNumber(c.output_tokens || 0)}}</td>
          <td class="mono"><strong style="color:#fff">${{formatNumber(c.total_tokens || 0)}}</strong></td>
        `;
        tbody.appendChild(tr);
      }});

      if (totalCount === 0) {{
        const tr = document.createElement('tr');
        tr.innerHTML = `<td colspan="9" style="text-align:center;padding:2rem;color:var(--text-muted)">${{t('noRecords')}}</td>`;
        tbody.appendChild(tr);
      }}

      // Expand / Collapse button handling
      const expandWrapper = document.getElementById('table-expand-wrapper');
      const expandBtnText = document.getElementById('btn-table-expand-text');
      if (expandWrapper) {{
        if (totalCount > 10) {{
          expandWrapper.style.display = 'block';
          if (tableExpanded) {{
            const label = t('showLessConvos') || '收起会话 (仅保留最近 10 条) ▲';
            if (expandBtnText) expandBtnText.innerText = label;
          }} else {{
            const template = t('showMoreConvos') || '展开更多会话 (已展示 10 / 共 {{total}} 条) ▼';
            if (expandBtnText) expandBtnText.innerText = template.replace('{{total}}', totalCount);

          }}
        }} else {{
          expandWrapper.style.display = 'none';
        }}
      }}
    }}


    // ==========================================
    // Real-Time Countdowns Ticker
    // ==========================================
    function formatExactTime(ts) {{
      if (!ts || ts <= 0) return t('noPending');
      const d = new Date(ts * 1000);
      const Y = d.getFullYear();
      const M = String(d.getMonth() + 1).padStart(2, '0');
      const D = String(d.getDate()).padStart(2, '0');
      const h = String(d.getHours()).padStart(2, '0');
      const m = String(d.getMinutes()).padStart(2, '0');
      const s = String(d.getSeconds()).padStart(2, '0');
      return `${{Y}}-${{M}}-${{D}} ${{h}}:${{m}}:${{s}}`;
    }}

    function formatCountdown(totalSecs) {{
      if (totalSecs <= 0) return t('released');
      const d = Math.floor(totalSecs / 86400);
      const h = Math.floor((totalSecs % 86400) / 3600);
      const m = Math.floor((totalSecs % 3600) / 60);
      const s = totalSecs % 60;
      if (d > 0) {{
        return `${{d}}${{t('dayUnit')}}${{String(h).padStart(2, '0')}}:${{String(m).padStart(2, '0')}}:${{String(s).padStart(2, '0')}}`;
      }}
      return `${{String(h).padStart(2, '0')}}:${{String(m).padStart(2, '0')}}:${{String(s).padStart(2, '0')}}`;
    }}

    function updateCountdowns() {{
      const now = Math.floor(Date.now() / 1000);
      document.querySelectorAll('.countdown-time[data-reset-ts]').forEach(el => {{
        const resetTs = parseInt(el.getAttribute('data-reset-ts'), 10);
        if (!resetTs || resetTs <= 0) {{
          el.innerText = t('releasedExact');
          el.title = t('noPending');
          return;
        }}
        const diff = resetTs - now;
        const exactTimeStr = formatExactTime(resetTs);
        const titleText = `${{t('exactReleaseTime')}}${{exactTimeStr}}${{t('localTimeSuffix')}}`;
        el.title = titleText;
        if (el.parentElement && (el.parentElement.classList.contains('quota-cd-pill') || el.parentElement.classList.contains('reset-countdown'))) {{
          el.parentElement.title = titleText;
        }}
        if (diff <= 0) {{
          el.innerText = `00:00:00 (${{t('releasedExact')}})`;
          el.style.color = "var(--accent-green)";
        }} else {{
          el.innerText = formatCountdown(diff);
        }}
      }});
    }}

    // ==========================================
    // Quota Relay Controller
    // ==========================================
    let currentRelayFrom = '';
    let currentRelayCid = '';
    let selectedTargetName = '';
    let selectedTargetId = '';

    function onRelayConvoSelectChange(val) {{
      if (val) currentRelayCid = val;
    }}

    function openRelayModal(srcName, cid, encodedTitle, sessionChoices) {{
      currentRelayFrom = srcName;
      currentRelayCid = cid;
      const title = decodeURIComponent(encodedTitle || '');
      document.getElementById('modal-relay-from-text').innerText = srcName;
      const convoTextEl = document.getElementById('modal-relay-convo-text');
      const convoSelectEl = document.getElementById('modal-relay-convo-select');
      const choices = Array.isArray(sessionChoices) ? sessionChoices.filter(c => c && c.id) : [];
      if (convoSelectEl && choices.length > 1) {{
        convoSelectEl.innerHTML = '';
        choices.forEach(ch => {{
          const opt = document.createElement('option');
          opt.value = ch.id;
          opt.textContent = ch.label || `${{ch.title || 'Session'}} (${{ch.id.slice(0, 8)}}...)`;
          if (ch.id === cid) opt.selected = true;
          convoSelectEl.appendChild(opt);
        }});
        currentRelayCid = convoSelectEl.value || cid;
        convoSelectEl.style.display = 'block';
        if (convoTextEl) convoTextEl.style.display = 'none';
      }} else {{
        if (convoSelectEl) convoSelectEl.style.display = 'none';
        if (convoTextEl) {{
          convoTextEl.style.display = 'inline';
          convoTextEl.innerText = (choices.length === 1 && choices[0].label)
            ? choices[0].label
            : (cid ? `${{title}} (${{cid.slice(0, 8)}}...)` : title);
        }}
      }}
      document.getElementById('relay-result-box').style.display = 'none';
      const animBox = document.getElementById('relay-anim-container');
      if (animBox) {{
        animBox.style.display = 'none';
        const prog = document.getElementById('relay-beam-progress');
        const spark = document.getElementById('relay-beam-spark');
        const dstNode = document.getElementById('relay-node-dst');
        if (prog) prog.style.width = '0%';
        if (spark) spark.style.left = '0%';
        if (dstNode) dstNode.classList.remove('active');
      }}
      const cmdContainer = document.getElementById('relay-cmd-container');
      if (cmdContainer) cmdContainer.style.display = 'flex';
      const submitBtn = document.getElementById('btn-relay-submit');
      submitBtn.style.display = 'inline-block';
      submitBtn.disabled = false;


      // Populate candidate accounts (only accounts visible on dashboard)
      const listContainer = document.getElementById('modal-relay-candidates-list');
      listContainer.innerHTML = '';

      const candidates = data.accounts.filter(a => a.name !== srcName && a.show_on_dashboard !== false);
      if (!candidates.length) {{
        listContainer.innerHTML = `<div style="padding:1.5rem;text-align:center;color:var(--text-muted);font-size:0.8rem">${{t('noOtherAccounts')}}</div>`;
        submitBtn.disabled = true;
        submitBtn.style.opacity = '0.4';
        submitBtn.style.cursor = 'not-allowed';
        submitBtn.innerText = t('relayNoTargetBtn');
        document.getElementById('relay-modal').style.display = 'flex';
        return;
      }}

      // Check eligibility for each candidate
      function checkEligibility(a) {{
        if (!a.auth || !a.auth.is_valid) {{
          return {{ eligible: false, reason: t('relayReasonNotAuth') }};
        }}
        const u = a.usability || {{}};
        if (u.code === 'TOKEN_EXPIRED') {{
          return {{ eligible: false, reason: t('relayReasonExpired') }};
        }}
        if (u.code === 'REGION_PENDING') {{
          return {{ eligible: false, reason: t('relayReasonRegion') }};
        }}
        if (u.code === 'VERIFICATION_REQUIRED') {{
          return {{ eligible: false, reason: t('relayReasonVerification') }};
        }}
        if (u.is_target_eligible === false) {{
          return {{ eligible: false, reason: u.target_ineligible_reason || u.reason || t('relayReasonIneligible') }};
        }}
        if (!u.is_usable) {{
          return {{ eligible: false, reason: u.reason || t('relayReasonIneligible') }};
        }}
        const oq = a.official_quota || {{}};
        if (oq.available === false) {{
          return {{ eligible: false, reason: oq.reason || t('relayReasonQuotaUnavail') }};
        }}
        const g5h = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-5h'] : null;
        if (g5h && g5h.disabled) {{
          return {{ eligible: false, reason: t('relayReasonCooldown') }};
        }}
        if (g5h && g5h.remainingFraction === 0) {{
          return {{ eligible: false, reason: t('relayReasonCooldown') }};
        }}
        return {{ eligible: true, reason: '' }};
      }}

      // Pick best candidate among ELIGIBLE candidates only
      let bestCandidate = null;
      let bestScore = -999;
      candidates.forEach(a => {{
        const check = checkEligibility(a);
        if (!check.eligible) return;

        let score = 0;
        const uCode = a.usability ? a.usability.code : '';
        if (uCode === 'READY') score += 500;
        else if (uCode === 'COOLDOWN_5H') score -= 300;
        const oq = a.official_quota || {{}};
        const g5h = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-5h'] : null;
        const gWk = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-weekly'] : null;
        if (gWk) score += (gWk.remainingPct || 0) * 2;
        if (g5h) score += (g5h.remainingPct || 0);
        if (!a.active_pids || a.active_pids.length === 0) score += 100;
        if (score > bestScore) {{
          bestScore = score;
          bestCandidate = a;
        }}
      }});

      if (bestCandidate) {{
        selectedTargetName = bestCandidate.name;
        selectedTargetId = bestCandidate.id;
        submitBtn.disabled = false;
        submitBtn.style.opacity = '1';
        submitBtn.style.cursor = 'pointer';
        submitBtn.innerText = t('relayBtnSubmit');
      }} else {{
        selectedTargetName = '';
        selectedTargetId = '';
        submitBtn.disabled = true;
        submitBtn.style.opacity = '0.4';
        submitBtn.style.cursor = 'not-allowed';
        submitBtn.innerText = t('relayNoTargetBtn');

        // Render prominent warning banner
        const banner = document.createElement('div');
        banner.className = 'relay-warning-banner';
        banner.style = 'margin-bottom:0.8rem;padding:0.65rem 0.85rem;background:rgba(239,68,68,0.1);border:1px solid rgba(239,68,68,0.3);border-radius:8px;font-size:0.75rem;color:#fca5a5;line-height:1.4;';
        banner.innerHTML = `⚠️ <strong>${{t('relayNoTargetTitle')}}</strong><br><span style="color:#e2e8f0;font-size:0.7rem">${{t('relayNoTargetMsg')}}</span>`;
        listContainer.appendChild(banner);
      }}

      candidates.forEach(a => {{
        const check = checkEligibility(a);
        const isEligible = check.eligible;
        const isBest = (bestCandidate && a.name === bestCandidate.name);
        const item = document.createElement('div');
        item.className = `relay-item ${{isEligible ? (isBest ? 'selected' : '') : 'disabled'}}`;
        item.id = `relay-item-${{a.name}}`;

        if (isEligible) {{
          item.onclick = () => selectRelayTarget(a.name, a.id);
        }} else {{
          item.title = `${{t('relayIneligiblePrefix')}}${{check.reason}}`;
        }}

        const oq = a.official_quota || {{}};
        const g5h = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-5h'] : null;
        const gWk = oq.groups && oq.groups.gemini && oq.groups.gemini.buckets ? oq.groups.gemini.buckets['gemini-weekly'] : null;
        const pct5h = (oq.available && g5h) ? `${{g5h.remainingPct}}%` : '-';
        const pctWk = (oq.available && gWk) ? `${{gWk.remainingPct}}%` : '-';

        let badgeHtml = '';
        if (isEligible) {{
          if (isBest) {{
            badgeHtml = `<span style="font-size:0.6875rem;color:var(--accent-green);font-weight:600">★ ${{t('relayAutoPick')}}</span>`;
          }}
        }} else {{
          badgeHtml = `<span style="font-size:0.6875rem;color:#f87171;font-weight:600;background:rgba(239,68,68,0.15);padding:2px 6px;border-radius:4px;border:1px solid rgba(239,68,68,0.3)">🚫 ${{check.reason}}</span>`;
        }}

        item.innerHTML = `
          <div>
            <div style="font-weight:700;color:#fff;display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap">
              <span style="${{!isEligible ? 'color:#94a3b8' : ''}}">[${{a.id}}] ${{a.name}}</span>
              ${{renderTierBadge(a.subscription)}}
              ${{badgeHtml}}
            </div>
            <div style="font-size:0.6875rem;color:var(--text-muted);margin-top:2px">${{escAttr(formatEmail(a.email))}}</div>
          </div>
          <div style="text-align:right;flex-shrink:0">
            <div style="font-size:0.75rem;font-weight:700;color:${{isEligible ? 'var(--accent-blue)' : 'var(--text-muted)'}}">${{t('labelWeekly') || '周'}}: ${{pctWk}}</div>
            <div style="font-size:0.6875rem;color:var(--text-muted)">5H: ${{pct5h}}</div>
          </div>
        `;
        listContainer.appendChild(item);
      }});

      document.getElementById('relay-modal').style.display = 'flex';
    }}

    function selectRelayTarget(targetName, targetId) {{
      selectedTargetName = targetName;
      selectedTargetId = targetId;
      document.querySelectorAll('.relay-item').forEach(el => el.classList.remove('selected'));
      const activeEl = document.getElementById(`relay-item-${{targetName}}`);
      if (activeEl) activeEl.classList.add('selected');
    }}

    function closeRelayModal() {{
      document.getElementById('relay-modal').style.display = 'none';
    }}

    function openAccountRelay(srcName) {{
      const acc = data.accounts.find(a => a.name === srcName);
      if (!acc || !acc.active_pids || acc.active_pids.length === 0) return;

      const otherRunningCids = new Set();
      (data.accounts || []).forEach(other => {{
        if (!other || other.name === srcName) return;
        (other.active_sessions || []).forEach(s => {{
          if (s && s.conversation_id) otherRunningCids.add(s.conversation_id);
        }});
      }});

      const choices = [];
      const seenChoiceIds = new Set();
      const liveSessions = (acc.active_sessions || []).filter(s => s && s.conversation_id);
      liveSessions.forEach(s => {{
        if (seenChoiceIds.has(s.conversation_id)) return;
        seenChoiceIds.add(s.conversation_id);
        const tags = [];
        if (s.project) tags.push(s.project);
        if (s.pane_id) tags.push(s.pane_id);
        const prefix = tags.length ? `[${{tags.join(' · ')}}] ` : '';
        const sTitle = s.title || 'Active Session';
        choices.push({{
          id: s.conversation_id,
          title: sTitle,
          label: `${{prefix}}${{sTitle}} (${{s.conversation_id.slice(0, 8)}}...)`
        }});
      }});

      if (!choices.length) {{
        const convos = acc.conversations || [];
        const byId = new Map(convos.map(c => [c.id, c]));
        const fallbackChoices = [];
        convos.forEach(c => {{
          let root = c;
          if (c.is_subagent && c.parent_conversation_id) {{
            const visited = new Set();
            while (root && root.is_subagent && root.parent_conversation_id && !visited.has(root.id)) {{
              visited.add(root.id);
              root = byId.get(root.parent_conversation_id);
            }}
          }}
          if (!root || root.is_subagent || seenChoiceIds.has(root.id)) return;
          seenChoiceIds.add(root.id);
          const prefix = root.project ? `[${{root.project}}] ` : '';
          const rTitle = root.title || 'Active Session';
          fallbackChoices.push({{
            id: root.id,
            title: rTitle,
            label: `${{prefix}}${{rTitle}} (${{root.id.slice(0, 8)}}...)`,
            runningElsewhere: otherRunningCids.has(root.id)
          }});
        }});
        const nonConflicting = fallbackChoices.filter(item => !item.runningElsewhere);
        (nonConflicting.length ? nonConflicting : fallbackChoices).forEach(item => choices.push(item));
      }}

      const primary = choices[0] || null;
      const cid = primary ? primary.id : '';
      const title = primary ? (primary.title || 'Active Session') : 'Current Task';
      openRelayModal(srcName, cid, encodeURIComponent(title), choices);
    }}

    function openQuickRelay(srcName) {{
      openAccountRelay(srcName);
    }}

    async function executeRelay() {{
      if (!selectedTargetName) return;
      const submitBtn = document.getElementById('btn-relay-submit');
      submitBtn.disabled = true;
      submitBtn.innerText = currentLang === 'zh' ? '正在接力...' : 'Relaying...';

      const animBox = document.getElementById('relay-anim-container');
      const progressEl = document.getElementById('relay-beam-progress');
      const sparkEl = document.getElementById('relay-beam-spark');
      const msgEl = document.getElementById('relay-beam-msg');
      const dstNode = document.getElementById('relay-node-dst');
      const dstIcon = document.getElementById('relay-anim-dst-icon');

      if (animBox) {{
        document.getElementById('relay-anim-src-name').innerText = currentRelayFrom;
        document.getElementById('relay-anim-dst-name').innerText = selectedTargetName;
        dstNode.classList.remove('active');
        dstIcon.innerText = '🎯';
        animBox.style.display = 'block';
        progressEl.style.width = '25%';
        sparkEl.style.left = '25%';
        msgEl.innerText = currentLang === 'zh' ? '1/3: 正在同步会话上下文与历史脑图 (SQLite & Brain)...' : '1/3: Syncing conversation context & brain index...';

        setTimeout(() => {{
          if (progressEl && progressEl.style.width !== '100%') {{
            progressEl.style.width = '65%';
            sparkEl.style.left = '65%';
            msgEl.innerText = currentLang === 'zh' ? '2/3: 正在向终端分屏派发温和交接信号与续跑指令...' : '2/3: Dispatching handoff signal & auto-resume prompt...';
          }}
        }}, 200);
      }}

      try {{
        const resp = await fetch('/api/relay', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            from: currentRelayFrom,
            to: selectedTargetName,
            conversation_id: currentRelayCid,
            sync_brain: true
          }})
        }});
        const json = await resp.json();
        if (json.success) {{
          if (animBox) {{
            progressEl.style.width = '100%';
            sparkEl.style.left = '100%';
            dstNode.classList.add('active');
            dstIcon.innerText = '✓';
            msgEl.innerText = currentLang === 'zh' ? '3/3: 接力交接已完成！目标账号已就绪接管。' : '3/3: Handover complete! Target profile ready.';
          }}

          const resBox = document.getElementById('relay-result-box');
          resBox.style.display = 'block';
          const cmdText = `agy-${{selectedTargetId}} --conversation ${{currentRelayCid}}`;
          document.getElementById('relay-cmd-text').innerText = cmdText;
          const cmdContainer = document.getElementById('relay-cmd-container');

          if (json.auto_switched) {{
            const paneId = (json.supervisor && json.supervisor.pane_id) ||
                           (json.supervisor && json.supervisor.pane_info && (json.supervisor.pane_info.herdr_pane_id || json.supervisor.pane_info.tmux_pane)) ||
                           '';
            const paneNotice = paneId ? ` [分屏: ${{paneId}}]` : '';
            const subMsg = (json.supervisor && json.supervisor.type === 'multiplexer')
              ? (currentLang === 'zh' ? '终端多路复用器已就地注入接力启动指令并刷新分屏标签。' : 'Multiplexer injected relay command and refreshed pane label.')
              : t('relayAutoSwitchedSub');
            document.getElementById('relay-status-msg').innerHTML =
              `<div style="font-weight:600;font-size:0.85rem;color:#34d399;margin-bottom:4px;">⚡ ${{t('relayAutoSwitchedMsg')}}${{paneNotice}}</div>` +
              `<div style="color:#94a3b8;font-size:0.75rem;line-height:1.4;">${{subMsg}}</div>`;
            if (cmdContainer) cmdContainer.style.display = 'none';
          }} else {{
            document.getElementById('relay-status-msg').innerHTML = `✓ ${{t('relaySuccess')}}<br><span style="color:#cbd5e1">${{t('relayResumePrompt')}}</span>`;
            if (cmdContainer) cmdContainer.style.display = 'flex';
          }}
          submitBtn.style.display = 'none';
        }} else {{
          if (animBox) animBox.style.display = 'none';
          alert('Relay failed: ' + (json.error || 'Unknown error'));
          submitBtn.disabled = false;
          submitBtn.innerText = t('relayBtnSubmit');
        }}
      }} catch (err) {{
        if (animBox) {{
          progressEl.style.width = '100%';
          sparkEl.style.left = '100%';
          dstNode.classList.add('active');
          dstIcon.innerText = '✓';
          msgEl.innerText = currentLang === 'zh' ? '离线模式：已就地生成接力启动指令。' : 'Offline mode: relay command generated.';
        }}
        // Fallback in static view: generate command
        const resBox = document.getElementById('relay-result-box');
        resBox.style.display = 'block';
        const cmdText = `agy-multi relay ${{currentRelayCid}} --from ${{currentRelayFrom}} --to ${{selectedTargetName}}`;
        document.getElementById('relay-cmd-text').innerText = cmdText;
        document.getElementById('relay-status-msg').innerHTML = `ℹ️ ${{t('relayResumePrompt')}}`;
        const cmdContainer = document.getElementById('relay-cmd-container');
        if (cmdContainer) cmdContainer.style.display = 'flex';
        submitBtn.style.display = 'none';
      }}
    }}

    function copyRelayCmd() {{
      const text = document.getElementById('relay-cmd-text').innerText;
      if (!text) return;
      navigator.clipboard.writeText(text).then(() => {{
        const btn = document.getElementById('btn-copy-text');
        btn.innerText = 'Copied!';
        setTimeout(() => {{ btn.innerText = (currentLang === 'zh' ? '复制' : 'Copy'); }}, 1500);
      }});
    }}

    // ==========================================
    // Real-Time Auto-Refresh Poller
    // ==========================================
    const AUTO_REFRESH_SECONDS = 60;
    let autoRefreshTimer = null;
    let autoRefreshCountdown = AUTO_REFRESH_SECONDS;
    let lastUsageFetchTs = Date.now();
    let isAutoRefreshEnabled = true;

    let accountAdminOpen = false;

    function applyAccountAdminVisibility() {{
      const admin = document.getElementById('account-admin');
      const quota = document.getElementById('quota-view');
      if (admin) admin.style.display = accountAdminOpen ? 'block' : 'none';
      if (quota) quota.style.display = accountAdminOpen ? 'none' : '';
      const btn = document.getElementById('txt-accounts-btn');
      if (btn) btn.innerText = accountAdminOpen ? t('backToBoard') : t('accountsBtn');
    }}

    function toggleAccountAdmin() {{
      accountAdminOpen = !accountAdminOpen;
      applyAccountAdminVisibility();
    }}

    function renderAccountAdmin() {{
      const body = document.getElementById('account-admin-body');
      if (!body) return;
      body.innerHTML = '';
      data.accounts.forEach(acc => {{
        const sub = acc.subscription || {{}};
        const tierBadge = renderTierBadge(sub) || `<span class="tier-badge tier-free">${{t('tierUnknown')}}</span>`;
        const restricted = !!(acc.region_restricted || (sub.ineligible || []).indexOf('UNSUPPORTED_LOCATION') >= 0);
        const code = (acc.usability || {{}}).code;
        const expInfo = (acc.token_expiry || (acc.auth || {{}}).expiry_info) || {{}};
        let login = t('loggedIn');
        if (code === 'NOT_AUTH') login = t('statusNotAuth');
        else if (code === 'TOKEN_EXPIRED' || expInfo.state === 'expired') login = `<span class="status-tag status-exhausted">${{t('statusExpired')}}</span>`;
        else if (code === 'VERIFICATION_REQUIRED') login = `<span class="status-tag status-warning">${{t('statusVerification')}}</span>`;
        else if (expInfo.state === 'expiring_soon') login = `<span class="status-tag status-warning">${{t('statusExpiringSoon')}} (${{expInfo.days_remaining}}d)</span>`;
        else if (expInfo.state === 'refreshable') login = `<span class="status-tag status-ready">${{t('statusAutoRefresh')}}</span>`;
        else if (code === 'REGION_PENDING') login = t('statusRegion');
        const tr = document.createElement('tr');
        const checked = acc.show_on_dashboard !== false ? 'checked' : '';
        tr.innerHTML = `
          <td><strong>${{acc.name}}</strong> <span class="mono" style="color:var(--text-muted)">#${{acc.id}}</span></td>
          <td class="mono" style="font-size:0.75rem">${{escAttr(formatEmail(acc.email))}}</td>
          <td>${{tierBadge}}</td>
          <td>${{login}}</td>
          <td>${{restricted ? t('regionYes') : t('regionNo')}}</td>
          <td><input type="checkbox" ${{checked}} aria-label="${{acc.name}}" onchange="setDashboardVisibility('${{acc.name}}', this.checked)"></td>
        `;
        body.appendChild(tr);
      }});
    }}

    async function setDashboardVisibility(name, shown) {{
      try {{
        const resp = await fetch('/api/account-visibility', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ name, show_on_dashboard: shown }}),
        }});
        const res = await resp.json();
        if (!res.success) return;
        await fetchUsageUpdate();
      }} catch (err) {{
        // Leave the checkbox; the next refresh reconciles it.
      }}
    }}

    async function syncRemotePeers() {{
      const btn = document.getElementById('btn-sync-peers');
      if (btn) {{
        btn.disabled = true;
        btn.innerText = t('syncingPeers');
      }}
      try {{
        const resp = await fetch('/api/peers/sync', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{}}),
        }});
        if (resp.ok) {{
          const res = await resp.json();
          if (res && res.data) {{
            Object.assign(data, res.data);
            updateStaticTexts();
            initDashboard();
            updateCountdowns();
          }}
        }}
      }} catch (err) {{
        // Silent fallback
      }} finally {{
        const b2 = document.getElementById('btn-sync-peers');
        if (b2) {{
          b2.disabled = false;
          b2.innerText = t('syncPeersBtn');
        }}
      }}
    }}

    async function fetchUsageUpdate() {{
      try {{
        lastUsageFetchTs = Date.now();
        const resp = await fetch('/api/usage', {{ cache: 'no-store' }});
        if (!resp.ok) return;
        const freshData = await resp.json();
        Object.assign(data, freshData);
        updateStaticTexts();
        initDashboard();
        updateCountdowns();
      }} catch (err) {{
        // Silent catch during background poll
      }}
    }}

    function startAutoRefresh() {{
      if (autoRefreshTimer) clearInterval(autoRefreshTimer);
      autoRefreshCountdown = AUTO_REFRESH_SECONDS;
      autoRefreshTimer = setInterval(() => {{
        if (!isAutoRefreshEnabled) return;
        autoRefreshCountdown--;
        const timerEl = document.getElementById('txt-refresh-timer');
        if (timerEl) timerEl.innerText = `(${{autoRefreshCountdown}}s)`;
        if (autoRefreshCountdown <= 0) {{
          autoRefreshCountdown = AUTO_REFRESH_SECONDS;
          fetchUsageUpdate();
        }}
      }}, 1000);
    }}

    function toggleAutoRefresh() {{
      isAutoRefreshEnabled = !isAutoRefreshEnabled;
      const dot = document.querySelector('.badge-live .dot');
      const timerEl = document.getElementById('txt-refresh-timer');
      if (!isAutoRefreshEnabled) {{
        if (dot) dot.style.background = 'var(--text-muted)';
        if (timerEl) timerEl.innerText = `(${{t('relayAutoRefreshPaused')}})`;
      }} else {{
        if (dot) dot.style.background = 'var(--accent-green)';
        autoRefreshCountdown = AUTO_REFRESH_SECONDS;
        if (timerEl) timerEl.innerText = `(${{AUTO_REFRESH_SECONDS}}s)`;
      }}
    }}

    document.addEventListener('visibilitychange', () => {{
      if (document.visibilityState === 'visible' && isAutoRefreshEnabled) {{
        if (Date.now() - lastUsageFetchTs >= 30000) {{
          fetchUsageUpdate();
        }}
        autoRefreshCountdown = AUTO_REFRESH_SECONDS;
      }}
    }});

    function openConfigModal() {{
      const cfg = data.config || {{}};
      const bufVal = cfg.min_buffer_pct !== undefined ? cfg.min_buffer_pct : 5.0;
      const isAuto = cfg.auto_relay !== false;
      const fallback = cfg.on_no_target || 'pause';

      document.getElementById('cfg-buffer-slider').value = bufVal;
      document.getElementById('cfg-buffer-display').innerText = `${{parseFloat(bufVal).toFixed(1)}}%`;
      document.getElementById('cfg-auto-relay-checkbox').checked = isAuto;
      document.getElementById('cfg-fallback-select').value = fallback;
      document.getElementById('cfg-save-toast').style.display = 'none';

      document.getElementById('config-modal').style.display = 'flex';
    }}

    function closeConfigModal() {{
      document.getElementById('config-modal').style.display = 'none';
    }}

    function updateBufferSlider(val) {{
      document.getElementById('cfg-buffer-display').innerText = `${{parseFloat(val).toFixed(1)}}%`;
    }}

    async function saveDashboardConfig() {{
      const bufVal = parseFloat(document.getElementById('cfg-buffer-slider').value);
      const isAuto = document.getElementById('cfg-auto-relay-checkbox').checked;
      const fallback = document.getElementById('cfg-fallback-select').value;
      const btn = document.getElementById('btn-cfg-save');

      btn.disabled = true;
      btn.innerText = t('saving');

      try {{
        const resp = await fetch('/api/config', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            min_buffer_pct: bufVal,
            auto_relay: isAuto,
            on_no_target: fallback
          }})
        }});
        const res = await resp.json();
        if (res.success) {{
          data.config = res.config;
          // Refresh usage to update UI with latest usability ratings under new buffer threshold
          await fetchUsageUpdate();
          const toast = document.getElementById('cfg-save-toast');
          if (toast) {{
            toast.innerText = t('configSavedToast');
            toast.style.display = 'block';
          }}
          setTimeout(() => {{
            closeConfigModal();
          }}, 1200);
        }} else {{
          alert('保存失败: ' + (res.error || '未知错误'));
        }}
      }} catch (e) {{
        alert('请求失败: ' + e);
      }} finally {{
        btn.disabled = false;
        btn.innerText = t('btnSaveConfig');
      }}
    }}

    function openPolicyModal() {{
      document.getElementById('policy-modal').style.display = 'flex';
    }}

    function closePolicyModal() {{
      document.getElementById('policy-modal').style.display = 'none';
    }}


    window.onload = async () => {{
      // 1. Immediately render using embedded snapshot data so UI is instantly visible (0ms)
      initDashboard();
      updateCountdowns();
      setInterval(updateCountdowns, 1000);
      startAutoRefresh();

      // 2. Background fetch fresh data to reconcile if newer
      try {{
        const resp = await fetch('/api/usage', {{ cache: 'no-store' }});
        if (resp.ok) {{
          const freshData = await resp.json();
          Object.assign(data, freshData);
          updateStaticTexts();
          initDashboard();
          updateCountdowns();
        }}
      }} catch(e) {{ /* fallback to embedded snapshot data */ }}
    }};
  </script>

  <!-- Quota Relay Handover Modal -->
  <div id="relay-modal" class="modal-overlay" onclick="if(event.target === this) closeRelayModal()">
    <div class="modal-card">
      <div class="modal-header">
        <div class="modal-title">
          <span>🚀</span>
          <span id="txt-relay-modal-title">会话流量/算力接力</span>
        </div>
        <button class="modal-close-btn" onclick="closeRelayModal()">&times;</button>
      </div>

      <div style="margin-bottom: 1.25rem; font-size: 0.8125rem;">
        <div style="margin-bottom: 0.5rem; display: flex; gap: 0.5rem;">
          <span style="color: var(--text-muted);" id="lbl-relay-from">源账号:</span>
          <strong id="modal-relay-from-text" style="color: var(--accent-blue);">--</strong>
        </div>
        <div style="display: flex; gap: 0.5rem; align-items: center;">
          <span style="color: var(--text-muted); flex-shrink: 0;" id="lbl-relay-convo">接力会话:</span>
          <span id="modal-relay-convo-text" class="mono" style="color: #fff; word-break: break-all;">--</span>
          <select id="modal-relay-convo-select" class="mono" onchange="onRelayConvoSelectChange(this.value)" style="display: none; flex: 1; min-width: 0; padding: 0.35rem 0.5rem; border-radius: 6px; background: #0f172a; color: #f8fafc; border: 1px solid rgba(56, 189, 248, 0.4); font-size: 0.75rem;"></select>
        </div>
      </div>

      <div style="font-size: 0.75rem; font-weight: 700; color: #cbd5e1; margin-bottom: 0.5rem;" id="lbl-relay-target">
        选择接力目标账号:
      </div>
      <div id="modal-relay-candidates-list" style="max-height: 220px; overflow-y: auto; margin-bottom: 1rem;">
        <!-- Injected by JS -->
      </div>

      <!-- High-tech Relay Beam Animation -->
      <div id="relay-anim-container" class="relay-anim-container">
        <div class="relay-anim-flex">
          <div class="relay-node relay-node-src">
            <div class="relay-node-badge" id="relay-anim-src-icon">🏃</div>
            <div class="relay-node-name" id="relay-anim-src-name">--</div>
            <div class="relay-node-sub" id="relay-anim-src-sub">交出现场</div>
          </div>
          <div class="relay-beam-wrapper">
            <div class="relay-beam-track">
              <div class="relay-beam-progress" id="relay-beam-progress"></div>
              <div class="relay-beam-spark" id="relay-beam-spark">⚡</div>
            </div>
            <div class="relay-beam-msg" id="relay-beam-msg">准备接力传输...</div>
          </div>
          <div class="relay-node relay-node-dst" id="relay-node-dst">
            <div class="relay-node-badge" id="relay-anim-dst-icon">🎯</div>
            <div class="relay-node-name" id="relay-anim-dst-name">--</div>
            <div class="relay-node-sub" id="relay-anim-dst-sub">等待接棒</div>
          </div>
        </div>
      </div>

      <div id="relay-result-box" style="display: none; margin-bottom: 1rem;">
        <div style="padding: 0.75rem; background: rgba(16, 185, 129, 0.1); border: 1px solid rgba(16, 185, 129, 0.3); border-radius: 8px; font-size: 0.75rem; color: var(--accent-green); margin-bottom: 0.5rem;" id="relay-status-msg">
          ✓ 接力成功！
        </div>
        <div class="relay-cmd-box" id="relay-cmd-container">
          <span id="relay-cmd-text" class="mono"></span>
          <button class="btn-copy-cmd" onclick="copyRelayCmd()" id="btn-copy-text">复制</button>
        </div>
      </div>

      <div style="display: flex; justify-content: flex-end; gap: 0.75rem; margin-top: 1.25rem;">
        <button class="btn" onclick="closeRelayModal()" id="btn-relay-cancel">关闭</button>
        <button class="btn btn-primary" id="btn-relay-submit" onclick="executeRelay()">⚡ 确认接力</button>
      </div>
    </div>
  </div>

  <!-- Settings & Buffer Modal -->
  <div id="config-modal" class="modal-overlay" onclick="if(event.target === this) closeConfigModal()">
    <div class="modal-card" style="max-width: 520px;">
      <div class="modal-header">
        <div class="modal-title">
          <span>⚙️</span>
          <span id="txt-config-modal-title">策略与接管设置</span>
        </div>
        <button class="modal-close-btn" onclick="closeConfigModal()">&times;</button>
      </div>

      <!-- 1. Buffer pct slider -->
      <div style="margin-bottom: 1.5rem;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.5rem;">
          <label style="font-weight: 700; color: #fff; font-size: 0.875rem;" id="lbl-cfg-buffer">5H 配额保底余量比例</label>
          <span id="cfg-buffer-display" class="mono" style="color: var(--accent-cyan); font-weight: 800; font-size: 1.125rem;">5.0%</span>
        </div>
        <input type="range" id="cfg-buffer-slider" min="0" max="50" step="0.5" value="5.0" style="width: 100%; accent-color: var(--accent-cyan); cursor: pointer;" oninput="updateBufferSlider(this.value)">
        <p style="font-size: 0.75rem; color: var(--text-muted); margin-top: 0.35rem;" id="desc-cfg-buffer">
          当账号 5H 剩余配额低于此阈值时，自动触发接力迁移或保护性挂起，防止把当前账号额度完全打光。
        </p>
      </div>

      <!-- 2. Auto Relay switch -->
      <div style="margin-bottom: 1.5rem; padding: 1rem; background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.08); border-radius: 10px;">
        <div style="display: flex; justify-content: space-between; align-items: center;">
          <div>
            <div style="font-weight: 700; color: #fff; font-size: 0.875rem;" id="lbl-cfg-auto-relay">自动接管开关 (Auto Takeover)</div>
            <div style="font-size: 0.75rem; color: var(--text-muted); margin-top: 0.25rem;" id="desc-cfg-auto-relay">
              开启时额度不足自动迁移至其他可用账号；关闭时仅温和暂停现场，不自动切换账号。
            </div>
          </div>
          <label class="switch" style="margin-left: 1rem; flex-shrink: 0;">
            <input type="checkbox" id="cfg-auto-relay-checkbox" checked>
            <span class="toggle-slider"></span>
          </label>
        </div>
      </div>

      <!-- 3. Fallback action -->
      <div style="margin-bottom: 1.5rem;">
        <label style="font-weight: 700; color: #fff; font-size: 0.875rem; display: block; margin-bottom: 0.5rem;" id="lbl-cfg-fallback">无替代账号可用时策略</label>
        <select id="cfg-fallback-select" style="width: 100%; padding: 0.6rem 0.75rem; background: #020617; border: 1px solid rgba(255,255,255,0.15); border-radius: 8px; color: #fff; font-size: 0.8125rem;">
          <option value="pause" id="opt-pause">挂起倒计时等待（推荐，等账号配额刷新自动唤醒）</option>
          <option value="burn_buffer" id="opt-burn">继续消耗保底余量（直至 0% 彻底耗尽）</option>
        </select>
      </div>

      <!-- Save Toast -->
      <div id="cfg-save-toast" style="display: none; padding: 0.6rem; background: rgba(16,185,129,0.15); border: 1px solid var(--accent-green); border-radius: 8px; color: var(--accent-green); font-size: 0.75rem; margin-bottom: 1rem; text-align: center;">
        ✓ 设置已保存并在所有终端实时生效！
      </div>

      <div style="display: flex; justify-content: flex-end; gap: 0.75rem;">
        <button class="btn" onclick="closeConfigModal()" id="btn-cfg-cancel">取消</button>
        <button class="btn btn-primary" onclick="saveDashboardConfig()" id="btn-cfg-save">💾 保存设置</button>
      </div>
    </div>
  </div>

  <!-- Policy Guide & Flowchart Modal -->
  <div id="policy-modal" class="modal-overlay" onclick="if(event.target === this) closePolicyModal()">
    <div class="modal-card modal-lg">
      <div class="modal-header">
        <div class="modal-title">
          <span>📖</span>
          <span id="txt-policy-modal-title">多账号接管策略与生命周期流程图</span>
        </div>
        <button class="modal-close-btn" onclick="closePolicyModal()">&times;</button>
      </div>

      <div style="font-size: 0.8125rem; color: var(--text-muted); margin-bottom: 1rem; line-height: 1.5;">
        agy-multi 采用“保底余量守护 + 温和存盘迁移 + 智能挂起唤醒 + 防并发主动退场”全生命周期策略，确保多账号无缝切换与任务连续性。
      </div>

      <div class="policy-flow">
        <!-- Phase 1 -->
        <div class="policy-card">
          <div class="policy-card-header">
            <span class="policy-badge badge-p1">Phase 1</span>
            <span class="policy-title">会话启动与就绪选优 (Launch & Readiness Check)</span>
          </div>
          <div class="policy-desc">
            启动会话时自动检测当前账号的 5H 剩余配额与周配额：
            <ul>
              <li><strong>5H 配额 &gt; 保底阈值</strong>：直接以该账号启动 Antigravity 会话。</li>
              <li><strong>5H 配额 &le; 保底阈值</strong>：
                <ul>
                  <li><strong>开启自动接管</strong>：智能推荐并无感切换至配额最高且空闲（无运行进程）的账号启动。</li>
                  <li><strong>关闭自动接管</strong>：停止切换，提示额度触碰保底并进入当前账号保护性挂起。</li>
                </ul>
              </li>
            </ul>
          </div>
        </div>

        <div class="policy-arrow">↓</div>

        <!-- Phase 2 -->
        <div class="policy-card">
          <div class="policy-card-header">
            <span class="policy-badge badge-p2">Phase 2</span>
            <span class="policy-title">运行期后台静默守护 (Runtime Watchdog Monitoring)</span>
          </div>
          <div class="policy-desc">
            会话运行期间，后台守护线程以 10 秒为周期静默监听官方 Quota API：
            <ul>
              <li><strong>余量充裕</strong>：静默伴随，终端前台完全无干扰。</li>
              <li><strong>触碰保底</strong>（例如余量 &le; 5%）：守护线程介入，向前台发送一次温和中断信号（<code>SIGINT</code>），触发 Antigravity CLI 正常结算当前轮次回合，安全存盘。</li>
            </ul>
          </div>
        </div>

        <div class="policy-arrow">↓</div>

        <!-- Phase 3 -->
        <div class="policy-card">
          <div class="policy-card-header">
            <span class="policy-badge badge-p3">Phase 3</span>
            <span class="policy-title">温和存盘与事务级接力 (Graceful Save & SQLite WAL Backup)</span>
          </div>
          <div class="policy-desc">
            前台 CLI 退出并恢复标准终端模式后，执行接力迁移：
            <ul>
              <li><strong>开启自动接管</strong>：
                <ul>
                  <li>通过 SQLite Online Backup API 对会话数据库（<code>conversations/&lt;cid&gt;.db</code>）进行事务级热备份，WAL 零损坏。</li>
                  <li>同步 <code>conversation_summaries.db</code> 会话元数据与 <code>brain/&lt;cid&gt;</code> 记忆/工件现场。</li>
                  <li>原地唤起目标账号 <code>agy --conversation &lt;cid&gt;</code>，实现<strong>无缝就地接续</strong>！</li>
                </ul>
              </li>
              <li><strong>关闭自动接管</strong>：不寻找新账号，保留当前会话现场，直接进入安全挂起等待。</li>
            </ul>
          </div>
        </div>

        <div class="policy-arrow">↓</div>

        <!-- Phase 4 -->
        <div class="policy-card">
          <div class="policy-card-header">
            <span class="policy-badge badge-p4">Phase 4</span>
            <span class="policy-title">保护性挂起与动态唤醒 (Suspend & Smart Auto-Wakeup)</span>
          </div>
          <div class="policy-desc">
            当暂无可用空闲账号时，任务进入静默倒计时挂起，无需按 Ctrl+C：
            <ul>
              <li><strong>动态就绪监听</strong>：每 5 秒轮询，若有其他账号完成任务变为空闲且配额充足，立即自动唤醒接管！</li>
              <li><strong>配额刷新唤醒</strong>：倒计时归零时（最早解冻账号配额释放），自动唤醒并重新拉起任务。</li>
            </ul>
          </div>
        </div>

        <div class="policy-arrow">↓</div>

        <!-- Phase 5 -->
        <div class="policy-card">
          <div class="policy-card-header">
            <span class="policy-badge badge-p5">Phase 5</span>
            <span class="policy-title">并发防护与主动退场 (Anti-Conflict & Safe Auto-Exit)</span>
          </div>
          <div class="policy-desc">
            防止外部接管后原挂起进程几小时后唤醒造成“脑裂双跑”：
            <ul>
              <li>挂起等待轮询期间，实时扫描系统底层进程与文件描述符（FD）。</li>
              <li>一旦检测到当前会话已在其他终端或账号中运行，本挂起进程<strong>立即自动安全退出（退出码 0）</strong>，彻底杜绝额度恢复后的冲突重试！</li>
            </ul>
          </div>
        </div>
      </div>

      <div style="display: flex; justify-content: flex-end; margin-top: 1.25rem;">
        <button class="btn btn-primary" onclick="closePolicyModal()">了解并关闭</button>
      </div>
    </div>
  </div>
</body>
</html>
"""
    return html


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
