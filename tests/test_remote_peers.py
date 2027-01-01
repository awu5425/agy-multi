"""Tests for cross-host usage export, active pull aggregation, disk caching, and peer security."""

import argparse
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from agy_multi.cli import cmd_peer
from agy_multi.manager import ProfileManager
from agy_multi.server import UsageDashboardHandler
from agy_multi.usage import (
    collect_host_usage_export,
    get_all_usage,
    pull_remote_peer,
    render_html_dashboard,
)


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _encode_len_delim(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def _encode_varint_field(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _make_step_metadata(
    ts: int,
    prompt_tokens: int = 1000,
    candidate_tokens: int = 200,
    cached_tokens: int = 500,
    thinking_tokens: int = 120,
    output_tokens: int = 80,
) -> bytes:
    ts_container = _encode_varint_field(1, ts)
    tok_container = (
        _encode_varint_field(2, prompt_tokens)
        + _encode_varint_field(3, candidate_tokens)
        + _encode_varint_field(5, cached_tokens)
        + _encode_varint_field(9, thinking_tokens)
        + _encode_varint_field(10, output_tokens)
    )
    return _encode_len_delim(1, ts_container) + _encode_len_delim(9, tok_container)


def _make_gen_metadata(model_name: str) -> bytes:
    inner = _encode_len_delim(19, model_name.encode("utf-8"))
    return _encode_len_delim(1, inner)


def _create_convo_db(
    db_path: Path,
    steps: list[tuple[int, int, int, int, int, int, int]],
    model_name: str = "gemini-4-neon-high",
) -> None:
    """Create a minimal Antigravity conversation SQLite DB matching Desktop & CLI schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (0, _make_gen_metadata(model_name)))
    for idx, ts, p_tok, c_tok, cached_tok, th_tok, out_tok in steps:
        blob = _make_step_metadata(ts, p_tok, c_tok, cached_tok, th_tok, out_tok)
        conn.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (idx, blob))
    conn.commit()
    conn.close()


def _start_ephemeral_server(manager: ProfileManager, auth_token: str | None = None):
    class BoundHandler(UsageDashboardHandler):
        pass

    BoundHandler.manager = manager
    BoundHandler.auth_token = auth_token
    BoundHandler.allow_remote = bool(auth_token)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), BoundHandler)
    host, port = srv.server_address
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://{host}:{port}"


def test_collect_host_usage_export_desktop_and_cli_dedup(tmp_path):
    """Host export scans Desktop + CLI dirs and deduplicates shared conversation IDs."""
    pc_home = tmp_path / "pc_home"
    pc_profiles = tmp_path / "pc_profiles"
    now_ts = int(time.time())
    yesterday_ts = int((datetime.fromtimestamp(now_ts) - timedelta(days=1)).timestamp())

    # Desktop DB (antigravity/conversations)
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "conv-desktop-1.db",
        [(1, now_ts - 60, 4000, 500, 1500, 300, 200)],
        model_name="gemini-4-neon-high",
    )
    # Historical day in Desktop
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "conv-desktop-2.db",
        [(1, yesterday_ts, 2000, 400, 600, 100, 300)],
        model_name="claude-opus-5-5-high",
    )
    # Standalone CLI DB + duplicate cid already in Desktop (must not double-count!)
    _create_convo_db(
        pc_home / ".gemini" / "antigravity-cli" / "conversations" / "conv-cli-1.db",
        [(1, now_ts - 120, 1000, 200, 300, 50, 150)],
        model_name="gemini-3.8-flash-high",
    )
    _create_convo_db(
        pc_home / ".gemini" / "antigravity-cli" / "conversations" / "conv-desktop-1.db",
        [(1, now_ts - 60, 4000, 500, 1500, 300, 200)],
        model_name="gemini-4-neon-high",
    )

    mgr = ProfileManager(base_dir=pc_profiles, real_home=pc_home)
    exported = collect_host_usage_export(mgr, current_ts=float(now_ts))

    assert exported["schema_version"] == 1
    src_map = {s["source_id"]: s for s in exported["sources"]}
    assert "antigravity-desktop" in src_map
    assert "antigravity-cli" in src_map
    assert src_map["antigravity-desktop"]["conversation_count"] == 2
    assert src_map["antigravity-cli"]["conversation_count"] == 1  # duplicate skipped

    # Desktop today (6000) + Desktop yesterday (3000) + CLI today (1500) = 10500
    assert exported["totals"]["stats_all"]["total_tokens"] == 10500
    assert exported["totals"]["today"]["total_tokens"] == 7500
    assert exported["totals"]["stats_5h"]["total_tokens"] == 7500
    assert exported["totals"]["stats_all"]["models"]["Gemini 4 Neon"] == 6000
    assert exported["totals"]["stats_all"]["models"]["Claude Models"] == 3000
    assert exported["totals"]["stats_all"]["models"]["Gemini 3.8 Flash"] == 1500


def test_peer_validation_and_token_redaction(tmp_path):
    """Peer registry rejects path traversal / invalid schemes and never leaks raw tokens."""
    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=tmp_path / "home")

    for bad_id in ("../escape", "bad id", "", "-leading", "a/b"):
        with pytest.raises(ValueError):
            mgr.add_remote_peer(bad_id, "http://100.64.1.2:8989")

    for bad_url in ("file:///etc/passwd", "ftp://100.64.1.2:8989", ""):
        with pytest.raises(ValueError):
            mgr.add_remote_peer("win-pc", bad_url)

    saved = mgr.add_remote_peer(
        "win-pc",
        "http://100.64.1.2:8989/api/usage/export/",
        label="Windows PC",
        token="super-secret-peer-tok",
    )
    assert saved["url"] == "http://100.64.1.2:8989"
    assert saved["has_token"] is True
    assert "token" not in saved

    # Public listing redacts token; internal listing provides it
    pub = mgr.list_remote_peers(include_tokens=False)
    assert len(pub) == 1
    assert "token" not in pub[0]
    assert pub[0]["has_token"] is True

    priv = mgr.list_remote_peers(include_tokens=True)
    assert priv[0]["token"] == "super-secret-peer-tok"

    # Config stays isolated and never exposes peer tokens
    cfg = mgr.get_config()
    assert "super-secret-peer-tok" not in json.dumps(cfg)


def test_active_pull_online_merge_and_offline_cache_fallback(tmp_path, monkeypatch):
    """End-to-end Hub active pull from PC peer, disk cache fallback when PC sleeps, and stale 5h decay."""
    now_ts = int(time.time())
    yesterday_str = (datetime.fromtimestamp(now_ts) - timedelta(days=1)).strftime("%Y-%m-%d")
    yesterday_ts = int((datetime.fromtimestamp(now_ts) - timedelta(days=1)).timestamp())

    # 1. Setup PC peer (Desktop + CLI, protected by Bearer token)
    pc_home = tmp_path / "pc_home"
    pc_profiles = tmp_path / "pc_profiles"
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "pc-desktop-today.db",
        [(1, now_ts - 300, 10000, 2000, 3000, 500, 1500)],  # 15,000 tokens today
        model_name="gemini-4-neon-high",
    )
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "pc-desktop-yday.db",
        [(1, yesterday_ts, 5000, 1000, 2000, 400, 600)],  # 8,000 tokens yesterday
        model_name="gemini-4-argon-high",
    )
    pc_mgr = ProfileManager(base_dir=pc_profiles, real_home=pc_home)
    peer_secret = "pc-tailscale-secret-xyz"
    pc_srv, pc_url = _start_ephemeral_server(pc_mgr, auth_token=peer_secret)

    # 2. Setup Linux Hub with 1 local profile
    hub_home = tmp_path / "hub_home"
    hub_home.mkdir()
    hub_profiles = tmp_path / "hub_profiles"
    hub_mgr = ProfileManager(base_dir=hub_profiles, real_home=hub_home)
    hub_mgr.add_profile(name="main", email="dev@example.com", custom_id="1")
    _create_convo_db(
        hub_profiles / "main" / ".gemini" / "antigravity-cli" / "conversations" / "hub-local-1.db",
        [(1, now_ts - 180, 1000, 200, 300, 50, 150)],  # 1,500 tokens today
        model_name="gemini-3.8-flash-high",
    )
    hub_mgr.add_remote_peer("win-pc", pc_url, label="Windows PC", token=peer_secret, timeout=3.0)

    # Avoid network calls to Google official quota API
    monkeypatch.setattr("agy_multi.usage.fetch_official_quota", lambda *a, **kw: {"available": False, "reason": "mock"})

    try:
        # Unauthorized direct request to PC export must fail with 401
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{pc_url}/api/usage/export", timeout=2)
        assert exc_info.value.code == 401

        # Hub pulls PC online
        combined = get_all_usage(hub_mgr, include_remote=True, force_remote_sync=True)
        assert combined["local_totals"]["today"]["total_tokens"] == 1500
        assert combined["totals"]["today"]["total_tokens"] == 16500
        assert combined["totals"]["stats_5h"]["total_tokens"] == 16500
        assert combined["totals"]["stats_all"]["total_tokens"] == 24500
        assert combined["totals_calendar"][yesterday_str]["total_tokens"] == 8000

        assert len(combined["remote_peers"]) == 1
        peer_info = combined["remote_peers"][0]
        assert peer_info["id"] == "win-pc"
        assert peer_info["status"] == "online"
        assert peer_info["stale"] is False
        assert peer_info["totals"]["today"]["total_tokens"] == 15000

        # Disk cache must exist on Hub
        cache_file = hub_mgr.get_remote_cache_dir() / "win-pc.json"
        assert cache_file.is_file()

        # Token must NEVER leak into usage JSON or rendered HTML
        assert peer_secret not in json.dumps(combined)
        html = render_html_dashboard(combined)
        assert peer_secret not in html
        assert "remote-peers-bar" in html
        assert "syncRemotePeers" in html

        # local_only mode excludes remote peers
        local_only = get_all_usage(hub_mgr, include_remote=False)
        assert local_only["totals"]["today"]["total_tokens"] == 1500
        assert local_only["remote_peers"] == []
    finally:
        # 3. Shut down PC server to simulate PC going to sleep / powered off
        pc_srv.shutdown()
        pc_srv.server_close()

    # Hub still returns cached PC totals seamlessly when PC is offline!
    offline_combined = get_all_usage(hub_mgr, include_remote=True, force_remote_sync=True)
    assert offline_combined["totals"]["today"]["total_tokens"] == 16500
    assert offline_combined["totals"]["stats_all"]["total_tokens"] == 24500
    assert offline_combined["remote_peers"][0]["status"] == "offline"
    assert offline_combined["remote_peers"][0]["stale"] is True
    assert offline_combined["remote_peers"][0]["last_sync_at"] is not None

    # 4. Simulate 8 hours passing while PC stays asleep -> stale 5h window decays to 0, history preserved!
    future_ts = float(now_ts + 8 * 3600)
    peers_priv = hub_mgr.list_remote_peers(include_tokens=True)
    decayed = pull_remote_peer(peers_priv[0], hub_mgr.get_remote_cache_dir(), current_ts=future_ts, force=True)
    assert decayed["status"] == "offline"
    assert decayed["totals"]["stats_5h"]["total_tokens"] == 0
    assert decayed["totals"]["stats_all"]["total_tokens"] == 23000


def test_server_peers_endpoints_and_cli_peer_commands(tmp_path, monkeypatch):
    """Verify /api/peers, POST /api/peers/sync auth+CSRF, and CLI peer subcommands."""
    now_ts = int(time.time())
    pc_home = tmp_path / "pc_home"
    pc_mgr = ProfileManager(base_dir=tmp_path / "pc_profiles", real_home=pc_home)
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "c1.db",
        [(1, now_ts - 60, 2000, 500, 500, 100, 400)],
    )
    pc_srv, pc_url = _start_ephemeral_server(pc_mgr, auth_token="peer-tok")

    hub_mgr = ProfileManager(base_dir=tmp_path / "hub_profiles", real_home=tmp_path / "hub_home")
    monkeypatch.setattr("agy_multi.usage.fetch_official_quota", lambda *a, **kw: {"available": False, "reason": "mock"})

    try:
        # CLI add + sync + list + export
        assert cmd_peer(
            hub_mgr,
            argparse.Namespace(
                peer_action="add",
                peer_id="win-pc",
                url=pc_url,
                label="Win PC",
                token="peer-tok",
                timeout=3.0,
                no_sync=False,
            ),
        ) == 0
        assert cmd_peer(hub_mgr, argparse.Namespace(peer_action="list")) == 0
        assert cmd_peer(hub_mgr, argparse.Namespace(peer_action="sync", peer_id="win-pc")) == 0
        assert cmd_peer(pc_mgr, argparse.Namespace(peer_action="export", json=True)) == 0

        # Hub HTTP server endpoints
        hub_srv, hub_url = _start_ephemeral_server(hub_mgr, auth_token="hub-tok")
        try:
            # GET /api/peers requires auth & redacts peer token
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"{hub_url}/api/peers", timeout=2)
            assert exc.value.code == 401

            req = urllib.request.Request(
                f"{hub_url}/api/peers",
                headers={"Authorization": "Bearer hub-tok"},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            assert body["success"] is True
            assert len(body["peers"]) == 1
            assert "token" not in body["peers"][0]
            assert body["peers"][0]["has_token"] is True

            # POST /api/peers/sync enforces CSRF Content-Type and auth
            bad_req = urllib.request.Request(
                f"{hub_url}/api/peers/sync",
                data=b"{}",
                headers={"Content-Type": "text/plain", "Authorization": "Bearer hub-tok"},
            )
            with pytest.raises(urllib.error.HTTPError) as exc2:
                urllib.request.urlopen(bad_req, timeout=2)
            assert exc2.value.code == 403

            sync_req = urllib.request.Request(
                f"{hub_url}/api/peers/sync",
                data=b"{}",
                headers={"Content-Type": "application/json", "Authorization": "Bearer hub-tok"},
            )
            with urllib.request.urlopen(sync_req, timeout=3) as resp:
                sync_body = json.loads(resp.read().decode("utf-8"))
            assert sync_body["success"] is True
            assert sync_body["remote_peers"][0]["status"] == "online"
            assert sync_body["data"]["totals"]["today"]["total_tokens"] == 3000
            assert "peer-tok" not in json.dumps(sync_body)
        finally:
            hub_srv.shutdown()
            hub_srv.server_close()

        # CLI remove purges cache
        assert cmd_peer(
            hub_mgr,
            argparse.Namespace(peer_action="remove", peer_id="win-pc", keep_cache=False),
        ) == 0
        assert hub_mgr.list_remote_peers() == []
        assert not (hub_mgr.get_remote_cache_dir() / "win-pc.json").exists()
    finally:
        pc_srv.shutdown()
        pc_srv.server_close()


def test_remote_peer_today_hourly_merge_and_stale_day_isolation(tmp_path):
    """Remote peer today_hourly merges into hub totals for today, but stale yesterday caches do not."""
    from agy_multi.usage import _build_peer_view

    today_dt = datetime(2026, 12, 6, 15, 0, 0)
    today_ts = today_dt.timestamp()
    ts_10 = int(datetime(2026, 12, 6, 10, 20, 0).timestamp())

    pc_home = tmp_path / "pc_home"
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "c_hour.db",
        [(0, ts_10, 1200, 300, 500, 100, 200)],
        model_name="gemini-4-neon-high",
    )
    pc_mgr = ProfileManager(base_dir=tmp_path / "pc_profiles")
    pc_mgr.real_home = pc_home

    exported = collect_host_usage_export(pc_mgr, current_ts=today_ts)
    assert exported["totals_today_hourly"]["10:00"]["total_tokens"] == 2000
    assert exported["totals_today_hourly"]["11:00"]["total_tokens"] == 0

    peer_meta = {"id": "win-pc", "label": "Windows PC"}
    # Same day -> hourly stats merged
    view_same_day = _build_peer_view(
        peer_meta,
        payload=exported,
        current_ts=today_ts,
        status="online",
        stale=False,
        synced_at_ts=today_ts,
    )
    assert view_same_day["today_hourly"]["10:00"]["total_tokens"] == 2000

    # Next day with stale snapshot -> yesterday's hourly data must NOT leak into new day's hourly buckets
    next_day_ts = (today_dt + timedelta(days=1)).timestamp()
    view_next_day = _build_peer_view(
        peer_meta,
        payload=exported,
        current_ts=next_day_ts,
        status="offline",
        stale=True,
        synced_at_ts=today_ts,
    )
    assert view_next_day["today_hourly"]["10:00"]["total_tokens"] == 0
    assert sum(b["total_tokens"] for b in view_next_day["today_hourly"].values()) == 0


def test_remote_peer_merges_into_matching_account_7d_and_default_account(tmp_path, monkeypatch):
    """Remote profile-* merges by email into matching account; unlabelled Desktop merges only with default_account."""
    from agy_multi.usage import _build_peer_view

    now_ts = int(time.time())
    today_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d")
    two_days_ago_ts = int((datetime.fromtimestamp(now_ts) - timedelta(days=2)).timestamp())
    two_days_ago_str = datetime.fromtimestamp(two_days_ago_ts).strftime("%Y-%m-%d")

    # Setup PC peer with unlabelled Desktop (6000 tokens 2d ago) + profile-martin (3000 tokens today)
    pc_home = tmp_path / "pc_home"
    pc_profiles = tmp_path / "pc_profiles"
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "pc-desktop.db",
        [(1, two_days_ago_ts, 4000, 1000, 1000, 200, 300)],  # 6,000 tokens
        model_name="gemini-4-neon-high",
    )
    pc_mgr = ProfileManager(base_dir=pc_profiles, real_home=pc_home)
    pc_mgr.add_profile(name="martin", email="martin@example.com", custom_id="1")
    _create_convo_db(
        pc_profiles / "martin" / ".gemini" / "antigravity-cli" / "conversations" / "pc-martin.db",
        [(1, now_ts - 120, 2000, 500, 500, 100, 200)],  # 3,000 tokens
        model_name="gemini-3.8-flash-high",
    )
    pc_srv, pc_url = _start_ephemeral_server(pc_mgr, auth_token="peer-tok-m")

    # Setup Hub with local martin (1000 tokens today) + other user
    hub_home = tmp_path / "hub_home"
    hub_home.mkdir()
    hub_profiles = tmp_path / "hub_profiles"
    hub_mgr = ProfileManager(base_dir=hub_profiles, real_home=hub_home)
    hub_mgr.add_profile(name="martin", email="martin@example.com", custom_id="1")
    hub_mgr.add_profile(name="other", email="other@example.com", custom_id="2")
    _create_convo_db(
        hub_profiles / "martin" / ".gemini" / "antigravity-cli" / "conversations" / "hub-martin.db",
        [(1, now_ts - 60, 600, 200, 200, 50, 100)],  # 1,000 tokens
        model_name="gemini-3.8-flash-high",
    )
    monkeypatch.setattr("agy_multi.usage.fetch_official_quota", lambda *a, **kw: {"available": False, "reason": "mock"})

    try:
        # 1. Without default_account: profile-martin merges by email; unlabelled Desktop does NOT
        hub_mgr.add_remote_peer("win-pc", pc_url, label="Windows PC", token="peer-tok-m", timeout=3.0)
        res_no_default = get_all_usage(hub_mgr, include_remote=True, force_remote_sync=True)
        m_no_default = next(a for a in res_no_default["accounts"] if a["name"] == "martin")
        o_no_default = next(a for a in res_no_default["accounts"] if a["name"] == "other")

        assert m_no_default["stats_5h"]["total_tokens"] == 4000
        assert m_no_default["stats_7d"]["total_tokens"] == 4000
        assert m_no_default["stats_all"]["total_tokens"] == 4000
        assert m_no_default["daily_stats"][today_str]["total_tokens"] == 4000
        assert m_no_default["daily_stats"][two_days_ago_str]["total_tokens"] == 0
        assert o_no_default["stats_7d"]["total_tokens"] == 0
        # Totals must NOT double-count (local 1000 + pc desktop 6000 + pc martin 3000 = 10000)
        assert res_no_default["totals"]["stats_7d"]["total_tokens"] == 10000
        assert res_no_default["totals"]["stats_5h"]["total_tokens"] == 4000

        # 2. With default_account="martin": unlabelled Desktop also merges into martin without double-counting totals
        saved = hub_mgr.add_remote_peer(
            "win-pc", pc_url, label="Windows PC", timeout=3.0, default_account="martin"
        )
        assert saved["default_account"] == "martin"
        assert hub_mgr.list_remote_peers()[0]["default_account"] == "martin"
        res_with_default = get_all_usage(hub_mgr, include_remote=True, force_remote_sync=True)
        m_with_default = next(a for a in res_with_default["accounts"] if a["name"] == "martin")
        assert m_with_default["stats_5h"]["total_tokens"] == 4000
        assert m_with_default["stats_7d"]["total_tokens"] == 10000
        assert m_with_default["stats_all"]["total_tokens"] == 10000
        assert m_with_default["daily_stats"][today_str]["total_tokens"] == 4000
        assert m_with_default["daily_stats"][two_days_ago_str]["total_tokens"] == 6000
        assert res_with_default["totals"]["stats_7d"]["total_tokens"] == 10000
        assert res_with_default["totals"]["stats_all"]["total_tokens"] == 10000
    finally:
        pc_srv.shutdown()
        pc_srv.server_close()

    # 3. Legacy peer payload lacking per-source daily_stats falls back when single active 7D source exists
    legacy_payload = {
        "schema_version": 1,
        "today_date": today_str,
        "timestamp": float(now_ts),
        "totals": {
            "stats_5h": {"total_tokens": 0, "requests": 0},
            "stats_7d": {"total_tokens": 5000, "requests": 2},
            "stats_all": {"total_tokens": 5000, "requests": 2},
        },
        "totals_calendar": {
            two_days_ago_str: {"total_tokens": 5000, "requests": 2},
        },
        "sources": [
            {
                "source_id": "antigravity-desktop",
                "kind": "desktop",
                "label": "Antigravity Desktop",
                "email": None,
                "conversation_count": 1,
                "stats_5h": {"total_tokens": 0, "requests": 0},
                "stats_7d": {"total_tokens": 5000, "requests": 2},
                "stats_all": {"total_tokens": 5000, "requests": 2},
                "today_stats": {"total_tokens": 0, "requests": 0},
            },
            {
                "source_id": "profile-martin",
                "kind": "profile",
                "label": "Profile martin",
                "email": "martin@example.com",
                "conversation_count": 1,
                "stats_5h": {"total_tokens": 0, "requests": 0},
                "stats_7d": {"total_tokens": 0, "requests": 0},
                "stats_all": {"total_tokens": 0, "requests": 0},
                "today_stats": {"total_tokens": 0, "requests": 0},
            },
        ],
    }
    legacy_view = _build_peer_view(
        {"id": "win-pc", "label": "Windows PC", "default_account": "martin"},
        payload=legacy_payload,
        current_ts=float(now_ts),
        status="offline",
        stale=True,
        synced_at_ts=float(now_ts),
    )
    desk_src = next(s for s in legacy_view["sources"] if s["source_id"] == "antigravity-desktop")
    assert desk_src["daily_stats"][two_days_ago_str]["total_tokens"] == 5000
    assert desk_src["stats_7d"]["total_tokens"] == 5000
    assert desk_src["calendar_stats"][two_days_ago_str]["total_tokens"] == 5000


def test_peer_push_ingest_and_fresh_push_skips_pull(tmp_path, monkeypatch):
    """Authenticated POST /api/peers/push persists mode=push cache, skips dead pull URL, and merges into default_account."""
    import sys

    now_ts = int(time.time())
    two_days_ago_ts = int((datetime.fromtimestamp(now_ts) - timedelta(days=2)).timestamp())
    two_days_ago_str = datetime.fromtimestamp(two_days_ago_ts).strftime("%Y-%m-%d")

    hub_home = tmp_path / "hub_home"
    hub_home.mkdir()
    hub_profiles = tmp_path / "hub_profiles"
    hub_mgr = ProfileManager(base_dir=hub_profiles, real_home=hub_home)
    hub_mgr.add_profile(name="martin", email="martin@example.com", custom_id="1")
    _create_convo_db(
        hub_profiles / "martin" / ".gemini" / "antigravity-cli" / "conversations" / "hub-m.db",
        [(1, now_ts - 60, 600, 200, 200, 50, 100)],  # 1,000 tokens
        model_name="gemini-3.8-flash-high",
    )
    hub_mgr.add_remote_peer(
        "win-pc", "http://127.0.0.1:1", label="Windows PC", timeout=1.0, default_account="martin"
    )
    hub_secret = "hub-secret-tok"
    hub_srv, hub_url = _start_ephemeral_server(hub_mgr, auth_token=hub_secret)

    pc_home = tmp_path / "pc_home"
    _create_convo_db(
        pc_home / ".gemini" / "antigravity" / "conversations" / "pc-desktop.db",
        [(1, two_days_ago_ts, 4000, 1000, 1000, 200, 300)],  # 6,000 tokens
        model_name="gemini-4-neon-high",
    )
    pc_mgr = ProfileManager(base_dir=tmp_path / "pc_profiles", real_home=pc_home)
    monkeypatch.setattr("agy_multi.usage.fetch_official_quota", lambda *a, **kw: {"available": False, "reason": "mock"})

    try:
        # Unauthenticated push must be rejected with 401
        unauth_req = urllib.request.Request(
            f"{hub_url}/api/peers/push",
            data=json.dumps({"peer_id": "win-pc", "payload": {"totals_calendar": {}}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(unauth_req, timeout=2)
        assert exc_info.value.code == 401

        # Authenticated push via CLI saves push_target.json (0600) and succeeds
        rc = cmd_peer(
            pc_mgr,
            argparse.Namespace(
                peer_action="push",
                hub_url=hub_url,
                peer_id="win-pc",
                label="Windows PC",
                token=hub_secret,
                timeout=5.0,
                save=True,
                install_schedule=None,
            ),
        )
        assert rc == 0

        push_cfg_file = pc_mgr.base_dir / "push_target.json"
        assert push_cfg_file.is_file()
        cache_file = hub_mgr.get_remote_cache_dir() / "win-pc.json"
        assert cache_file.is_file()
        if sys.platform != "win32":
            assert (push_cfg_file.stat().st_mode & 0o777) == 0o600
            assert (cache_file.stat().st_mode & 0o777) == 0o600

        cache_env = json.loads(cache_file.read_text(encoding="utf-8"))
        assert cache_env["mode"] == "push"

        # Fresh push skips dead pull URL (127.0.0.1:1), stays online, and merges into martin without double-counting totals
        combined = get_all_usage(hub_mgr, include_remote=True, force_remote_sync=True)
        peer_view = combined["remote_peers"][0]
        assert peer_view["id"] == "win-pc"
        assert peer_view["status"] == "online"
        assert peer_view["stale"] is False

        martin = next(a for a in combined["accounts"] if a["name"] == "martin")
        assert martin["stats_7d"]["total_tokens"] == 7000
        assert martin["daily_stats"][two_days_ago_str]["total_tokens"] == 6000
        assert combined["totals"]["stats_7d"]["total_tokens"] == 7000
        assert combined["totals"]["stats_all"]["total_tokens"] == 7000

        assert hub_secret not in json.dumps(combined)
        html = render_html_dashboard(combined)
        assert hub_secret not in html

        # 6h pull TTL + 7h push online TTL (5h-old push stays online without dialing dead pull URL)
        from agy_multi.usage import _REMOTE_PULL_TTL, _REMOTE_PUSH_ONLINE_TTL
        assert _REMOTE_PULL_TTL == 21600.0
        assert _REMOTE_PUSH_ONLINE_TTL == 25200.0
        later_view = pull_remote_peer(
            hub_mgr.list_remote_peers(include_tokens=True)[0],
            hub_mgr.get_remote_cache_dir(),
            current_ts=float(now_ts + 5 * 3600),
            force=True,
        )
        assert later_view["status"] == "online"
        assert later_view["stale"] is False
    finally:
        hub_srv.shutdown()
        hub_srv.server_close()
