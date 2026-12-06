"""Principal-Engineer hardening tests:
- 5 sneakiest production miscalculation corners
- Concurrency races, corrupted state, network jitter, and fail-fast API contracts
"""

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from agy_multi.manager import ProfileManager
from agy_multi.server import UsageDashboardHandler, _sanitize_path_for_log
from agy_multi.usage import (
    _CONVO_DB_CACHE,
    _QUOTA_CACHE,
    bucket_is_depleted,
    decode_varint,
    extract_model_resolver,
    fetch_official_quota,
    get_profile_usage,
    parse_step_metadata,
    scan_conversations_dir,
)


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        out.append(b | 0x80 if val else b)
        if not val:
            return bytes(out)


def _ld(fn: int, payload: bytes) -> bytes:
    return _varint((fn << 3) | 2) + _varint(len(payload)) + payload


def _vf(fn: int, val: int) -> bytes:
    return _varint((fn << 3) | 0) + _varint(val)


# ---------------------------------------------------------------------------
# Corner 1: Protobuf fixed64/fixed32 fields + corrupt >10-byte varint flood
# ---------------------------------------------------------------------------
def test_corner1_protobuf_fixed_wire_types_and_corrupt_varint_flood():
    # Embed a wire_type=1 (fixed64, 8 bytes) and wire_type=5 (fixed32, 4 bytes)
    # BEFORE real fields inside both timestamp(1) and token(9) sub-messages.
    # Previously these bytes were misparsed as bogus field keys, corrupting token counts.
    fake_fixed64 = _varint((4 << 3) | 1) + b"\x10\xff\xff\x01\x18\xff\xff\x01"
    fake_fixed32 = _varint((6 << 3) | 5) + b"\x10\x7f\x18\x7f"
    ts_container = fake_fixed64 + _vf(1, 1796544000) + fake_fixed32
    tok_container = fake_fixed64 + _vf(2, 1234) + fake_fixed32 + _vf(3, 567) + _vf(5, 89)
    blob = _ld(1, ts_container) + _ld(9, tok_container)

    parsed = parse_step_metadata(blob)
    assert parsed["timestamp"] == 1796544000
    assert parsed["prompt_tokens"] == 1234
    assert parsed["candidate_tokens"] == 567
    assert parsed["cached_tokens"] == 89

    # Malformed 10KB flood of 0x80 continuation bytes must terminate instantly without OOM/hang
    flood = b"\x80" * 10000
    val, pos = decode_varint(flood, 0)
    assert pos == len(flood)
    assert parse_step_metadata(flood) == {}


# ---------------------------------------------------------------------------
# Corner 2: Millisecond & overflow timestamps must never crash or misbucket
# ---------------------------------------------------------------------------
def test_corner2_ms_and_overflow_timestamps_safe_in_scan(tmp_path):
    now_dt = datetime(2026, 12, 6, 14, 30, 0)
    now_ts = now_dt.timestamp()
    ts_10_sec = int(datetime(2026, 12, 6, 10, 15, 0).timestamp())
    ts_10_ms = ts_10_sec * 1000  # millisecond epoch
    ts_overflow = 1 << 60        # bogus huge varint that crashes datetime.fromtimestamp

    db = tmp_path / "conversations" / "bad_ts.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    conn.execute("INSERT INTO steps VALUES (?, ?)", (0, _ld(1, _vf(1, ts_10_ms)) + _ld(9, _vf(2, 1000) + _vf(3, 200))))
    conn.execute("INSERT INTO steps VALUES (?, ?)", (1, _ld(1, _vf(1, ts_overflow)) + _ld(9, _vf(2, 500) + _vf(3, 50))))
    conn.commit()
    conn.close()

    _CONVO_DB_CACHE.clear()
    res = scan_conversations_dir(tmp_path, current_ts=now_ts, include_conversations=True)
    # Millisecond step must land accurately in 10:00 bucket; overflow step must not crash or pollute today
    assert res["today_hourly"]["10:00"]["total_tokens"] == 1200
    assert res["stats_all"]["total_tokens"] == 1750
    assert res["conversations"][0]["steps"][1]["time_str"] == "-"


# ---------------------------------------------------------------------------
# Corner 3: Null / bool / NaN remainingPct must never crash usability calc
# ---------------------------------------------------------------------------
def test_corner3_bucket_is_depleted_and_null_remaining_pct_guards(tmp_path, monkeypatch):
    assert bucket_is_depleted({"remainingPct": False}) is False
    assert bucket_is_depleted({"remainingPct": True}) is False
    assert bucket_is_depleted({"remainingPct": float("nan")}) is False
    assert bucket_is_depleted({"remainingPct": None, "remainingFraction": None}) is False
    assert bucket_is_depleted({"remainingPct": 0.37}) is True
    assert bucket_is_depleted({"remainingPct": 1.0}) is False

    import agy_multi.usage as usage_mod

    pdir = tmp_path / "p1"
    (pdir / ".gemini" / "antigravity-cli").mkdir(parents=True)
    monkeypatch.setattr(
        usage_mod,
        "fetch_official_quota",
        lambda _pdir: {
            "available": True,
            "groups": {
                "gemini": {
                    "buckets": {
                        "gemini-5h": {"remainingPct": None, "remainingFraction": None, "disabled": False},
                        "gemini-weekly": {"remainingPct": 50.0, "remainingFraction": 0.5, "disabled": False},
                    }
                }
            },
            "models": [],
        },
    )
    profile = {
        "id": "1",
        "name": "p1",
        "email": "p1@example.com",
        "profile_dir": str(pdir),
        "auth": {"is_valid": True},
        "active_pids": [],
    }
    # Previously raised TypeError: '<=' not supported between NoneType and float
    u = get_profile_usage(profile, current_ts=time.time(), min_buffer_pct=10.0)
    assert u["usability"]["is_usable"] is True


# ---------------------------------------------------------------------------
# Corner 4: update_config bool-as-int / NaN / invalid-string silent corruption
# ---------------------------------------------------------------------------
def test_corner4_update_config_rejects_bool_nan_null_and_bad_strings(tmp_path):
    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=tmp_path)

    with pytest.raises(ValueError, match="At least one configuration key"):
        mgr.update_config()
    with pytest.raises(ValueError, match="got bool"):
        mgr.update_config(min_buffer_pct=True)
    with pytest.raises(ValueError, match="between 0.0 and 100.0"):
        mgr.update_config(min_buffer_pct=float("nan"))
    with pytest.raises(ValueError, match="between 0.0 and 100.0"):
        mgr.update_config(min_buffer_pct=float("inf"))
    with pytest.raises(ValueError, match="cannot be null"):
        mgr.update_config(min_buffer_pct=None)
    with pytest.raises(ValueError, match="Expected boolean"):
        mgr.update_config(auto_relay="maybe")
    with pytest.raises(ValueError, match="Allowed keys"):
        mgr.update_config(unknown_key=1)


# ---------------------------------------------------------------------------
# Corner 5: O(log G) bisect model resolver accuracy with tie-breaking & speed
# ---------------------------------------------------------------------------
def test_corner5_bisect_model_resolver_accuracy_and_speed():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    # Two rows with same ref_idx=10 -> later row (Claude) must win; then idx=20 -> Argon
    conn.execute("INSERT INTO gen_metadata VALUES (?, ?)", (10, _ld(1, _ld(19, b"gemini-4-neon"))))
    conn.execute("INSERT INTO gen_metadata VALUES (?, ?)", (11, _ld(1, _ld(19, b"claude-sonnet") + _ld(20, b"last_step_index: 10"))))
    conn.execute("INSERT INTO gen_metadata VALUES (?, ?)", (20, _ld(1, _ld(19, b"gemini-4-argon"))))
    resolver = extract_model_resolver(conn)
    assert resolver(10) == "Claude Models"
    assert resolver(15) == "Claude Models"
    assert resolver(25) == "Gemini 4 Argon"
    conn.close()


# ---------------------------------------------------------------------------
# Concurrency Race + Corrupted Registry Protection (never silently wipe data!)
# ---------------------------------------------------------------------------
def test_concurrent_registry_mutations_zero_lost_updates(tmp_path):
    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=tmp_path)
    for i in range(6):
        mgr.add_profile(f"acc{i}", f"acc{i}@example.com", custom_id=str(i + 1))

    errors = []

    def worker(idx: int):
        try:
            mgr.set_show_on_dashboard(f"acc{idx % 6}", idx % 2 == 0)
            mgr.add_remote_peer(f"peer{idx}", f"http://100.64.0.{idx + 1}:8989")
            mgr.update_config(min_buffer_pct=float(idx % 50))
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=12) as ex:
        list(ex.map(worker, range(12)))

    assert not errors
    peers = mgr.list_remote_peers()
    assert len(peers) == 12
    assert len(mgr.list_profiles()) == 6


def test_corrupted_registry_refuses_silent_overwrite(tmp_path):
    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=tmp_path)
    mgr.add_profile("keepme", "keep@example.com", custom_id="1")

    # Simulate partial/corrupt disk file
    corrupt_bytes = "{broken json"
    mgr.registry_file.write_text(corrupt_bytes, encoding="utf-8")

    # Any mutation MUST refuse to wipe the corrupted file
    with pytest.raises(RuntimeError, match="Refusing to overwrite unreadable registry"):
        mgr.update_config(min_buffer_pct=5.0)
    assert mgr.registry_file.read_text(encoding="utf-8") == corrupt_bytes


# ---------------------------------------------------------------------------
# Concurrent Quota Fetch Under Network Jitter
# ---------------------------------------------------------------------------
def test_concurrent_fetch_official_quota_under_jitter(tmp_path, monkeypatch):
    _QUOTA_CACHE.clear()
    pdir = tmp_path / "prof_jitter"
    tfile = pdir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    tfile.parent.mkdir(parents=True)
    tfile.write_text(
        json.dumps({"token": {"access_token": "tok-abc", "expiry": "2099-01-01T00:00:00Z"}}),
        encoding="utf-8",
    )

    calls = {"n": 0}
    lock = threading.Lock()

    class _FakeResp:
        def __init__(self, payload):
            self._b = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def flaky_urlopen(req, timeout=6):
        with lock:
            calls["n"] += 1
            n = calls["n"]
        if n % 3 == 0:
            raise TimeoutError("simulated network jitter")
        if "retrieveUserQuotaSummary" in req.full_url:
            return _FakeResp({"groups": [{"groupId": "gemini", "buckets": [{"bucketId": "gemini-5h", "remainingFraction": 0.8}]}]})
        return _FakeResp({})

    monkeypatch.setattr(urllib.request, "urlopen", flaky_urlopen)

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: fetch_official_quota(pdir, use_cache=True), range(16)))
    assert len(results) == 16
    assert all(isinstance(r, dict) and "available" in r for r in results)


# ---------------------------------------------------------------------------
# Fail-Fast Self-Explanatory API & Log Redaction
# ---------------------------------------------------------------------------
def test_fail_fast_api_errors_and_log_token_redaction(tmp_path):
    assert _sanitize_path_for_log("/api/usage?token=supersecret&local_only=1") == "/api/usage?token=%5BREDACTED%5D&local_only=1"

    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=tmp_path)
    UsageDashboardHandler.manager = mgr
    UsageDashboardHandler.auth_token = "tok-api-test"
    UsageDashboardHandler.allow_remote = False
    if hasattr(UsageDashboardHandler, "_auth_limiter"):
        UsageDashboardHandler._auth_limiter.reset()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), UsageDashboardHandler)
    host, port = srv.server_address
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://{host}:{port}"

    try:
        # GET /api/peers/sync -> 405 Method Not Allowed with Allow: POST
        req_405 = urllib.request.Request(f"{base}/api/peers/sync", headers={"Authorization": "Bearer tok-api-test"})
        with pytest.raises(urllib.error.HTTPError) as exc_405:
            urllib.request.urlopen(req_405)
        assert exc_405.value.code == 405
        assert exc_405.value.headers.get("Allow") == "POST"
        assert "POST /api/peers/sync" in exc_405.value.read().decode("utf-8")

        # Unknown /api/nope -> 404 JSON listing available endpoints
        req_404 = urllib.request.Request(f"{base}/api/nope", headers={"Authorization": "Bearer tok-api-test"})
        with pytest.raises(urllib.error.HTTPError) as exc_404:
            urllib.request.urlopen(req_404)
        assert exc_404.value.code == 404
        body_404 = json.loads(exc_404.value.read().decode("utf-8"))
        assert "GET /api/usage" in body_404["available_endpoints"]
    finally:
        srv.shutdown()
        srv.server_close()
        if hasattr(UsageDashboardHandler, "_auth_limiter"):
            UsageDashboardHandler._auth_limiter.reset()
