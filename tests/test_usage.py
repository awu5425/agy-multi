"""
Unit tests for agy_multi.usage module.
"""

import pytest
from pathlib import Path
from agy_multi.usage import decode_varint, parse_step_metadata, render_html_dashboard, get_all_usage
from agy_multi.manager import ProfileManager


def test_decode_varint():
    # 300 in varint is 0xAC 0x02
    data = bytes([0xAC, 0x02])
    val, pos = decode_varint(data, 0)
    assert val == 300
    assert pos == 2


def test_parse_step_metadata_empty():
    assert parse_step_metadata(b"") == {}


def test_render_html_dashboard():
    mock_data = {
        "generated_at": "2026-09-19 12:00:00 UTC",
        "timestamp": 1789800000,
        "accounts": [
            {
                "id": "1",
                "name": "test1",
                "email": "test1@gmail.com",
                "auth": {"is_valid": True},
                "active_pids": [],
                "stats_5h": {"requests": 5, "prompt_tokens": 1000, "candidate_tokens": 100, "thinking_tokens": 80, "output_tokens": 20, "total_tokens": 1100},
                "stats_7d": {"requests": 10, "prompt_tokens": 2000, "candidate_tokens": 200, "thinking_tokens": 160, "output_tokens": 40, "total_tokens": 2200},
                "stats_all": {"requests": 10, "prompt_tokens": 2000, "candidate_tokens": 200, "thinking_tokens": 160, "output_tokens": 40, "total_tokens": 2200},
                "daily_stats": {"2026-09-19": {"requests": 10, "prompt_tokens": 2000, "candidate_tokens": 200, "total_tokens": 2200}},
                "conversations": []
            }
        ],
        "totals": {
            "stats_5h": {"requests": 5, "prompt_tokens": 1000, "candidate_tokens": 100, "thinking_tokens": 80, "output_tokens": 20, "total_tokens": 1100},
            "stats_7d": {"requests": 10, "prompt_tokens": 2000, "candidate_tokens": 200, "thinking_tokens": 160, "output_tokens": 40, "total_tokens": 2200},
            "stats_all": {"requests": 10, "prompt_tokens": 2000, "candidate_tokens": 200, "thinking_tokens": 160, "output_tokens": 40, "total_tokens": 2200},
        }
    }
    html = render_html_dashboard(mock_data)
    assert "<!DOCTYPE html>" in html
    assert "test1@gmail.com" in html
    assert "agy-multi" in html
    assert "多账号监控看板" in html
    assert "dimension-selector" in html
    assert "th-cached" in html
    assert "showClaude5hAsDisabled = isClaude5hDisabled || isClaudeWkExhausted;" in html
    assert "fillClaude5hClass = 'fill-red'" in html
    assert "table-expand-wrapper" in html
    assert "toggleTableExpand" in html
    assert "displayConvos = tableExpanded ? allConvos : allConvos.slice(0, 10);" in html
    assert "showMoreConvos" in html
    assert "relayDisabledIdle" in html
    assert "!acc.active_pids || acc.active_pids.length === 0" in html
    assert "btn-relay-quick.disabled" in html
    assert "relay-anim-container" in html
    assert "relay-beam-track" in html
    assert "relay-beam-spark" in html

    # Validate JavaScript syntax in the generated HTML dashboard
    import re
    import shutil
    import subprocess
    import tempfile

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1, "Dashboard must contain at least one <script> block"
    node_bin = shutil.which("node")
    if node_bin:
        for idx, script_content in enumerate(scripts):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                res = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert res.returncode == 0, f"Script block {idx} syntax error:\n{res.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)



def test_parse_step_metadata_with_cached_tokens():
    def encode_varint(val: int) -> bytes:
        res = bytearray()
        while True:
            b = val & 0x7F
            val >>= 7
            if val:
                res.append(b | 0x80)
            else:
                res.append(b)
                break
        return bytes(res)

    def encode_tag(fn: int, wt: int) -> bytes:
        return encode_varint((fn << 3) | wt)

    # Build submessage for field 9 (Token usage)
    sub = bytearray()
    # sfn 1: 1318 (system_tokens)
    sub += encode_tag(1, 0) + encode_varint(1318)
    # sfn 2: 5909 (prompt_tokens)
    sub += encode_tag(2, 0) + encode_varint(5909)
    # sfn 3: 430 (candidate_tokens)
    sub += encode_tag(3, 0) + encode_varint(430)
    # sfn 5: 8127 (cached_tokens)
    sub += encode_tag(5, 0) + encode_varint(8127)
    # sfn 9: 378 (thinking_tokens)
    sub += encode_tag(9, 0) + encode_varint(378)
    # sfn 10: 52 (output_tokens)
    sub += encode_tag(10, 0) + encode_varint(52)

    # Outer message: fn 9, wt 2
    raw = encode_tag(9, 2) + encode_varint(len(sub)) + sub

    parsed = parse_step_metadata(raw)
    assert parsed.get("system_tokens") == 1318
    assert parsed.get("prompt_tokens") == 5909
    assert parsed.get("candidate_tokens") == 430
    assert parsed.get("cached_tokens") == 8127
    assert parsed.get("thinking_tokens") == 378
    assert parsed.get("output_tokens") == 52


def test_usability_and_relay_target_eligibility(tmp_path):
    import json
    from agy_multi.usage import get_profile_usage

    pdir = tmp_path / "test_profile"
    pdir.mkdir(parents=True, exist_ok=True)
    cli_dir = pdir / ".gemini" / "antigravity-cli"
    cli_dir.mkdir(parents=True, exist_ok=True)

    # 1. Not authenticated
    p_unauth = {
        "id": "4",
        "name": "unauth_acc",
        "email": "unauth@example.com",
        "auth": {"is_valid": False},
        "active_pids": [],
        "profile_dir": str(pdir),
    }
    u_unauth = get_profile_usage(p_unauth)
    assert u_unauth["usability"]["code"] == "NOT_AUTH"
    assert u_unauth["usability"]["is_usable"] is False
    assert u_unauth["usability"]["is_target_eligible"] is False

    # 2. Expired token
    tok_file = cli_dir / "antigravity-oauth-token"
    tok_file.write_text(json.dumps({
        "token": {
            "access_token": "ya29.expired",
            "refresh_token": "1//refresh",
            "expiry": "2020-01-01T00:00:00Z"
        }
    }), encoding="utf-8")
    p_expired = {
        "id": "1",
        "name": "expired_acc",
        "email": "expired@example.com",
        "auth": {"is_valid": True},
        "active_pids": [],
        "profile_dir": str(pdir),
    }
    u_expired = get_profile_usage(p_expired)
    assert u_expired["usability"]["code"] == "TOKEN_EXPIRED"
    assert u_expired["usability"]["is_usable"] is False
    assert u_expired["usability"]["is_target_eligible"] is False
    assert "过期" in u_expired["usability"]["target_ineligible_reason"]

    # 3. Region restricted
    p_region = {
        "id": "2",
        "name": "region_acc",
        "email": "region@example.com",
        "auth": {"is_valid": True},
        "active_pids": [],
        "profile_dir": str(pdir),
        "region_restricted": True,
    }
    u_region = get_profile_usage(p_region)
    assert u_region["usability"]["code"] == "REGION_PENDING"
    assert u_region["usability"]["is_usable"] is False
    assert u_region["usability"]["is_target_eligible"] is False
    assert "地区受限" in u_region["usability"]["target_ineligible_reason"]


def test_near_zero_weekly_is_not_available(tmp_path, monkeypatch):
    """0.37% weekly still displays as 0% and must not be labeled available."""
    import json
    from agy_multi.usage import get_profile_usage

    pdir = tmp_path / "myway"
    cli_dir = pdir / ".gemini" / "antigravity-cli"
    cli_dir.mkdir(parents=True)
    (cli_dir / "antigravity-oauth-token").write_text(json.dumps({
        "token": {"access_token": "ya29.ok", "expiry": "2099-01-01T00:00:00Z"}
    }), encoding="utf-8")

    def fake_quota(_pdir):
        return {
            "available": True,
            "groups": {
                "gemini": {"buckets": {
                    "gemini-weekly": {"remainingFraction": 0.0036693, "remainingPct": 0.37, "disabled": False},
                    "gemini-5h": {"remainingFraction": 1.0, "remainingPct": 100.0, "disabled": False},
                }},
                "claude_gpt": {"buckets": {
                    "3p-weekly": {"remainingFraction": 0.000654, "remainingPct": 0.07, "disabled": False},
                    "3p-5h": {"remainingFraction": 0.0, "remainingPct": 0.0, "disabled": False},
                }},
            },
        }

    monkeypatch.setattr("agy_multi.usage.fetch_official_quota", fake_quota)
    usage = get_profile_usage({
        "id": "3",
        "name": "myway",
        "email": "myway@example.com",
        "auth": {"is_valid": True},
        "active_pids": [],
        "profile_dir": str(pdir),
    })
    assert usage["usability"]["code"] == "WEEKLY_EXHAUSTED"
    assert usage["usability"]["is_usable"] is False
    assert usage["usability"]["is_target_eligible"] is False
    assert "可用" not in usage["usability"]["label"]

    def fake_low_but_usable(_pdir):
        data = fake_quota(_pdir)
        data["groups"]["gemini"]["buckets"]["gemini-weekly"] = {
            "remainingFraction": 0.05, "remainingPct": 5.0, "disabled": False,
        }
        data["groups"]["claude_gpt"]["buckets"]["3p-weekly"] = {
            "remainingFraction": 0.5, "remainingPct": 50.0, "disabled": False,
        }
        return data

    monkeypatch.setattr("agy_multi.usage.fetch_official_quota", fake_low_but_usable)
    still_low = get_profile_usage({
        "id": "3",
        "name": "myway",
        "email": "myway@example.com",
        "auth": {"is_valid": True},
        "active_pids": [],
        "profile_dir": str(pdir),
    })
    assert still_low["usability"]["code"] == "LOW_WEEKLY"
    assert still_low["usability"]["is_usable"] is True


def test_subscription_tier_and_dashboard_visibility():
    from agy_multi.usage import profile_on_dashboard, subscription_from_load_code_assist

    assert profile_on_dashboard({}) is True
    assert profile_on_dashboard({"region_restricted": True}) is False
    assert profile_on_dashboard({"region_restricted": True, "show_on_dashboard": True}) is True
    assert profile_on_dashboard({"show_on_dashboard": False}) is False

    pro_sub = subscription_from_load_code_assist({
        "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
        "currentTier": {"id": "free-tier"},
    })
    assert pro_sub["tier"] == "PRO"
    assert pro_sub["label"] == "Pro"
    assert pro_sub["multiplier"] == "1x"

    assert subscription_from_load_code_assist({
        "currentTier": {"id": "free-tier", "name": "Antigravity Starter Quota"},
    })["tier"] == "FREE"

    ultra_20x = subscription_from_load_code_assist({
        "paidTier": {"id": "g1-ultra-tier", "name": "Google AI Ultra"},
    })
    assert ultra_20x["tier"] == "ULTRA"
    assert ultra_20x["label"] == "Ultra 20x"
    assert ultra_20x["multiplier"] == "20x"

    ultra_5x = subscription_from_load_code_assist({
        "paidTier": {
            "id": "g1-ultra-lite-tier",
            "name": "Google AI Ultra",
            "upgradeSubscriptionText": "You can upgrade to a higher Google AI Ultra plan to receive the highest rate limits.",
        },
    })
    assert ultra_5x["tier"] == "ULTRA"
    assert ultra_5x["label"] == "Ultra 5x"
    assert ultra_5x["multiplier"] == "5x"

    assert subscription_from_load_code_assist({})["tier"] == "FREE"
    assert subscription_from_load_code_assist(None)["tier"] is None
    blocked = subscription_from_load_code_assist({
        "currentTier": {"id": "free-tier"},
        "ineligibleTiers": [{"reasonCode": "UNSUPPORTED_LOCATION"}],
    })
    assert "UNSUPPORTED_LOCATION" in blocked["ineligible"]


def test_hidden_account_skipped_in_dashboard_totals(tmp_path, monkeypatch):
    from agy_multi.manager import ProfileManager
    from agy_multi.usage import get_all_usage

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=mock_home)
    mgr.add_profile("shown", "shown@example.com")
    mgr.add_profile("hidden", "hidden@example.com")
    mgr.set_show_on_dashboard("hidden", False)

    zeros = {
        "requests": 0, "prompt_tokens": 0, "candidate_tokens": 0, "cached_tokens": 0,
        "thinking_tokens": 0, "output_tokens": 0, "total_tokens": 0,
    }

    def fake_usage(profile, current_ts=None, min_buffer_pct=0.0):
        shown = profile.get("show_on_dashboard", True)
        stats = dict(zeros)
        stats["requests"] = 2 if shown else 9
        return {
            "name": profile["name"],
            "usability": {"is_usable": True, "code": "READY"},
            "stats_5h": stats,
            "stats_7d": dict(zeros),
            "stats_all": dict(zeros),
            "calendar_stats": {},
            "show_on_dashboard": shown,
        }

    monkeypatch.setattr("agy_multi.usage.get_profile_usage", fake_usage)
    data = get_all_usage(mgr)
    assert data["totals"]["usable_accounts"] == 1
    assert data["totals"]["stats_5h"]["requests"] == 2
    names = {a["name"]: a["show_on_dashboard"] for a in data["accounts"]}
    assert names == {"shown": True, "hidden": False}


def test_no_builtin_oauth_secrets():
    """Repository must not ship built-in OAuth client id/secret material."""
    import agy_multi.usage as usage_mod

    src = Path(usage_mod.__file__).read_text(encoding="utf-8")
    assert "_B64_CID" not in src
    assert "_B64_SEC" not in src
    assert "DEFAULT_CLIENT_ID" not in src
    assert "DEFAULT_CLIENT_SECRET" not in src
    assert not hasattr(usage_mod, "_B64_CID")
    assert not hasattr(usage_mod, "_B64_SEC")
    assert not hasattr(usage_mod, "DEFAULT_CLIENT_ID")
    assert not hasattr(usage_mod, "DEFAULT_CLIENT_SECRET")

    cid, csec = usage_mod.get_oauth_client_credentials()
    # Without env, credentials must be empty (never a baked-in fallback)
    import os
    if not (os.environ.get("AGY_OAUTH_CLIENT_ID") or os.environ.get("GOOGLE_OAUTH_CLIENT_ID")):
        assert cid == ""
    if not (os.environ.get("AGY_OAUTH_CLIENT_SECRET") or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")):
        assert csec == ""


def test_fetch_official_quota_refresh_missing_env(tmp_path, monkeypatch):
    """Expired token + missing OAuth env → clear failure, no crash."""
    import json
    from agy_multi.usage import fetch_official_quota

    for key in (
        "AGY_OAUTH_CLIENT_ID",
        "AGY_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_CLIENT_ID",
        "GOOGLE_OAUTH_CLIENT_SECRET",
    ):
        monkeypatch.delenv(key, raising=False)

    pdir = tmp_path / "prof"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({
            "token": {
                "access_token": "ya29.expired",
                "refresh_token": "1//refresh-placeholder",
                "expiry": "2020-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )

    result = fetch_official_quota(pdir)
    assert result["available"] is False
    reason = result.get("reason", "")
    assert "AGY_OAUTH_CLIENT" in reason
    assert "环境变量" in reason or "缺少" in reason


def test_claude_and_gemini_5h_disabled_when_weekly_depleted():
    """Weekly quota depletion (< 1%) must trigger 5H disabled display in both HTML and CLI logic."""
    from agy_multi.usage import bucket_is_depleted, render_html_dashboard

    # Depleted test cases (< 1% threshold or disabled flag)
    assert bucket_is_depleted({"remainingPct": 0.8, "disabled": False}) is True
    assert bucket_is_depleted({"remainingPct": 0.37, "disabled": False}) is True
    assert bucket_is_depleted({"remainingPct": 0.0, "disabled": False}) is True
    assert bucket_is_depleted({"remainingPct": 100.0, "disabled": True}) is True
    assert bucket_is_depleted({"remainingPct": 1.0, "disabled": False}) is False
    assert bucket_is_depleted({"remainingPct": 99.0, "disabled": False}) is False
    assert bucket_is_depleted(None) is False

    # HTML dashboard logic must contain Claude 5H disabling & red fill
    html = render_html_dashboard({"accounts": [], "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}}})
    assert "showClaude5hAsDisabled = isClaude5hDisabled || isClaudeWkExhausted;" in html
    assert "fillClaude5hClass = 'fill-red'" in html
    assert "showClaude5hAsDisabled ? t('disabledStatus')" in html


def test_granular_model_quotas_render_and_groups_synthesis():
    """Verify that specific targeted models (Gemini 4 Argon, Gemini 3.8 Flash, Claude Models)
    are rendered in strict order with compact dual/single capsule meters."""
    from agy_multi.usage import render_html_dashboard

    mock_data = {
        "accounts": [
            {
                "id": "3",
                "name": "martin",
                "email": "martin@example.com",
                "auth": {"is_valid": True},
                "active_pids": [],
                "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
                "official_quota": {
                    "available": True,
                    "models": [
                        {
                            "id": "gemini-4-argon",
                            "displayName": "Gemini 4 Argon",
                            "provider": "Google Gemini",
                            "providerCode": "gemini",
                            "sortOrder": 1,
                            "has5h": False,
                            "hasWeekly": True,
                            "remainingWkPct": 88.7,
                            "resetWkTs": 1793284966.0,
                            "tagTitle": "New",
                            "supportsThinking": True,
                        },
                        {
                            "id": "gemini-3.8-flash",
                            "displayName": "Gemini 3.8 Flash",
                            "provider": "Google Gemini",
                            "providerCode": "gemini",
                            "sortOrder": 2,
                            "has5h": True,
                            "hasWeekly": True,
                            "remaining5hPct": 88.7,
                            "reset5hTs": 1793284966.0,
                            "remainingWkPct": 100.0,
                            "resetWkTs": 1793284966.0,
                            "supportsThinking": True,
                        },
                        {
                            "id": "claude-models-5-5",
                            "displayName": "Claude Models (Opus 5.5 / Sonnet 5.5)",
                            "provider": "Anthropic Claude",
                            "providerCode": "anthropic",
                            "sortOrder": 3,
                            "has5h": True,
                            "hasWeekly": True,
                            "remaining5hPct": 100.0,
                            "reset5hTs": 1793284966.0,
                            "remainingWkPct": 100.0,
                            "resetWkTs": 1793284966.0,
                            "tagTitle": "New",
                            "supportsThinking": True,
                        }
                    ],
                    "groups": {
                        "gemini": {"buckets": {"gemini-5h": {"remainingPct": 88.7}, "gemini-weekly": {"remainingPct": 100.0}}},
                        "claude_gpt": {"buckets": {"3p-5h": {"remainingPct": 100.0}, "3p-weekly": {"remainingPct": 100.0}}},
                    }
                },
                "stats_5h": {"requests": 1, "total_tokens": 1000},
                "stats_7d": {"requests": 2, "total_tokens": 2000},
                "stats_all": {"requests": 2, "total_tokens": 2000},
                "daily_stats": {},
            },
            {
                "id": "1",
                "name": "panya",
                "email": "panya@example.com",
                "auth": {"is_valid": True},
                "active_pids": [],
                "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
                "official_quota": {
                    "available": True,
                    "models": [
                        {
                            "id": "gemini-3.8-flash",
                            "displayName": "Gemini 3.8 Flash",
                            "provider": "Google Gemini",
                            "providerCode": "gemini",
                            "sortOrder": 1,
                            "has5h": True,
                            "hasWeekly": True,
                            "remaining5hPct": 100.0,
                            "reset5hTs": 1793284966.0,
                            "remainingWkPct": 100.0,
                            "resetWkTs": 1793284966.0,
                            "supportsThinking": True,
                        },
                        {
                            "id": "claude-models-4-6",
                            "displayName": "Claude Models (Opus 4.6 / Sonnet 4.6)",
                            "provider": "Anthropic Claude",
                            "providerCode": "anthropic",
                            "sortOrder": 2,
                            "has5h": True,
                            "hasWeekly": True,
                            "remaining5hPct": 100.0,
                            "reset5hTs": 1793284966.0,
                            "remainingWkPct": 100.0,
                            "resetWkTs": 1793284966.0,
                            "tagTitle": "Thinking",
                            "supportsThinking": True,
                        }
                    ],
                    "groups": {
                        "gemini": {"buckets": {"gemini-5h": {"remainingPct": 100.0}, "gemini-weekly": {"remainingPct": 100.0}}},
                        "claude_gpt": {"buckets": {"3p-5h": {"remainingPct": 100.0}, "3p-weekly": {"remainingPct": 100.0}}},
                    }
                },
                "stats_5h": {"requests": 0, "total_tokens": 0},
                "stats_7d": {"requests": 0, "total_tokens": 0},
                "stats_all": {"requests": 0, "total_tokens": 0},
                "daily_stats": {},
            }
        ],
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}}
    }

    html = render_html_dashboard(mock_data)
    assert "dual-gauges" in html
    assert "gauge-pool" in html
    assert "arc-outer" in html
    assert "arc-inner" in html
    assert "Gemini 4 Argon" in html
    assert "Gemini 3.8 Flash" in html
    assert "Claude Models (Opus 5.5 / Sonnet 5.5)" in html
    assert "Claude Models (Opus 4.6 / Sonnet 4.6)" in html
    assert "labelWeekly" in html or "7D" in html


def test_normalize_model_family():
    from agy_multi.usage import normalize_model_family

    assert normalize_model_family("gemini-4-neon-high") == "Gemini 4 Neon"
    assert normalize_model_family("gemini-4-neon-xhigh") == "Gemini 4 Neon"
    assert normalize_model_family("Gemini Neon (High)") == "Gemini 4 Neon"
    assert normalize_model_family("gemini-pro-orchestrator-neon") == "Gemini 4 Neon"
    assert normalize_model_family("gemini-4-carbon-high") == "Gemini 4 Carbon"
    assert normalize_model_family("Gemini Carbon (High)") == "Gemini 4 Carbon"
    assert normalize_model_family("gemini-pro-orchestrator") == "Gemini 4 Carbon"
    assert normalize_model_family("gemini-4-argon") == "Gemini 4 Argon"
    assert normalize_model_family("gemini-4-argon-thinking") == "Gemini 4 Argon"
    assert normalize_model_family("gemini-pro-orchestrator-g1-pro") == "Gemini 4 Argon"
    assert normalize_model_family("gemini-helium") == "Gemini Helium"
    assert normalize_model_family("gemini-helium-high") == "Gemini Helium"
    assert normalize_model_family("gemini-helium-xhigh") == "Gemini Helium"
    assert normalize_model_family("gemini-4-helium") == "Gemini Helium"
    assert normalize_model_family("Gemini Helium (High)") == "Gemini Helium"
    assert normalize_model_family("gemini-4-hydrogen-high") == "Gemini 4 Hydrogen"
    assert normalize_model_family("Gemini Hydrogen (High)") == "Gemini 4 Hydrogen"
    assert normalize_model_family("gemini-3.8-flash-high") == "Gemini 3.8 Flash"
    assert normalize_model_family("gemini-3.8-flash") == "Gemini 3.8 Flash"
    assert normalize_model_family("claude-opus-5-5-high") == "Claude Models"
    assert normalize_model_family("claude-sonnet-5-5") == "Claude Models"
    assert normalize_model_family("claude-opus-4-6-thinking") == "Claude Models"
    assert normalize_model_family("gemini-2.5-pro") == "Gemini Pro"
    assert normalize_model_family("gpt-oss-120b") == "GPT Models"
    assert normalize_model_family(None) == "Gemini 3.8 Flash"
    assert normalize_model_family("") == "Gemini 3.8 Flash"
    assert normalize_model_family("custom-unknown-engine") == "Other"


def test_extract_model_resolver_and_token_curve_rendering(tmp_path):
    import sqlite3
    from agy_multi.usage import extract_model_resolver, render_html_dashboard

    # Create a mock sqlite DB with gen_metadata
    db_file = tmp_path / "test_convo.db"
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()
    cur.execute("CREATE TABLE gen_metadata (idx integer, data blob, size integer NOT NULL DEFAULT 0, PRIMARY KEY (idx));")
    
    # Empty DB fallback
    resolver_empty = extract_model_resolver(conn)
    assert resolver_empty(0) == "Gemini 3.8 Flash"
    conn.close()

    # Test dashboard HTML rendering includes the new 'By Model' dimension & curve assets
    mock_data = {
        "timestamp": 1700000000.0,
        "accounts": [],
        "totals": {
            "stats_5h": {"requests": 10, "total_tokens": 1000, "models": {"Gemini 3.8 Flash": 1000}},
            "stats_7d": {"requests": 50, "total_tokens": 5000, "models": {"Gemini 3.8 Flash": 5000}},
            "stats_all": {"requests": 100, "total_tokens": 10000, "models": {"Gemini 3.8 Flash": 10000}},
        },
        "totals_calendar": {
            "2026-10-29": {
                "date": "2026-10-29",
                "total_tokens": 10000,
                "requests": 5,
                "prompt_tokens": 8000,
                "cached_tokens": 1000,
                "candidate_tokens": 1000,
                "thinking_tokens": 500,
                "output_tokens": 500,
                "models": {"Gemini 4 Argon": 6000, "Gemini 3.8 Flash": 4000},
            }
        }
    }
    html = render_html_dashboard(mock_data)
    assert 'id="btn-dim-models"' in html
    assert 'dimModels' in html
    assert 'setTrendDimension(\'models\'' in html
    assert 'buildSmoothPathForModel' in html
    assert 'MODEL_COLORS' in html
    assert 'data-models=' in html


def test_argon_quota_extraction_and_weekly_exhaustion(tmp_path, monkeypatch):
    """Verify that Gemini 4 Argon shares true Gemini quota (both 5H and weekly),
    and correctly reflects Gemini quota consumption and weekly reset."""
    import json
    import io
    import urllib.request
    from agy_multi.usage import fetch_official_quota

    pdir = tmp_path / "martin"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({
            "token": {
                "access_token": "ya29.valid_token",
                "refresh_token": "1//refresh",
                "expiry": "2099-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )

    class MockHTTPResponse:
        def __init__(self, data_dict):
            self._data = json.dumps(data_dict).encode("utf-8")
        def read(self):
            return self._data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def mock_urlopen(req, *args, **kwargs):
        url = req.full_url
        if "retrieveUserQuotaSummary" in url:
            return MockHTTPResponse({
                "groups": [
                    {
                        "displayName": "Claude and GPT models",
                        "buckets": [
                            {
                                "bucketId": "3p-weekly",
                                "window": "weekly",
                                "resetTime": "2026-11-05T17:01:17Z",
                                "remainingFraction": 0,
                            },
                            {
                                "bucketId": "3p-5h",
                                "window": "5h",
                                "resetTime": "2026-10-30T04:35:29Z",
                                "remainingFraction": 0,
                                "disabled": True,
                            }
                        ]
                    }
                ]
            })
        elif "fetchAvailableModels" in url:
            return MockHTTPResponse({
                "models": {
                    "gemini-4-argon": {
                        "displayName": "Gemini 4 Argon",
                        "quotaInfo": {
                            "remainingFraction": 0.941,
                            "resetTime": "2026-10-30T04:35:29Z",
                        }
                    },
                    "gemini-2.5-pro": {
                        "displayName": "Gemini 2.5 Pro",
                        "quotaInfo": {
                            "remainingFraction": 0.941,
                            "resetTime": "2026-10-30T04:35:29Z",
                        }
                    },
                    "gemini-3.8-flash-tiered": {
                        "displayName": "Gemini 3.8 Flash",
                        "quotaInfo": {
                            "remainingFraction": 0.941,
                            "resetTime": "2026-10-30T04:35:29Z",
                        }
                    },
                    "claude-opus-5-5-high": {
                        "displayName": "Claude Opus 5.5",
                        "quotaInfo": {
                            "resetTime": "2026-11-05T17:01:17Z",
                        }
                    }
                }
            })
        return MockHTTPResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = fetch_official_quota(pdir)
    assert res["available"] is True
    models = {m["id"]: m for m in res["models"]}
    assert "gemini-4-argon" in models
    assert "gemini-3.8-flash" in models
    assert "claude-models-5-5" in models

    argon = models["gemini-4-argon"]
    assert argon["has5h"] is False
    assert argon["hasWeekly"] is True
    assert argon["remaining5hPct"] is None
    assert argon["remainingWkPct"] == 100.0
    assert argon["resetTime"] == argon["resetWkTime"]

    flash = models["gemini-3.8-flash"]
    assert flash["has5h"] is True
    assert flash["remainingPct"] == 94.1
    assert flash["remaining5hPct"] == 94.1
    assert flash["remainingWkPct"] == 100.0
    assert flash["resetTime"] == "2026-10-30T04:35:29Z"

    # Claude 3P exhaustion must NOT exhaust Gemini models
    claude = models["claude-models-5-5"]
    assert claude["remainingWkPct"] == 0.0

    # Groups synthesis properly creates gemini-5h
    g_5h = res["groups"]["gemini"]["buckets"]["gemini-5h"]
    assert g_5h["remainingPct"] == 94.1


def test_gemini_weekly_quota_detection(tmp_path, monkeypatch):
    """
    Ensure that when Google returns a multi-day reset time for Gemini models (e.g. weekly tier limit),
    the quota is attributed to weekly (7D) rather than misattributed as 5H with a multi-day countdown.
    """
    import json
    import time
    from datetime import datetime, timezone, timedelta
    import urllib.request
    from agy_multi.usage import fetch_official_quota

    pdir = tmp_path / "martin_weekly"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({
            "token": {
                "access_token": "ya29.test_token",
                "refresh_token": "1//refresh",
                "expiry": "2099-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )

    now = time.time()
    weekly_reset_dt = datetime.fromtimestamp(now + 2.5 * 86400, tz=timezone.utc)
    weekly_reset_str = weekly_reset_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    class MockHTTPResponse:
        def __init__(self, data_dict):
            self._data = json.dumps(data_dict).encode("utf-8")
        def read(self):
            return self._data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def mock_urlopen(req, *args, **kwargs):
        url = req.full_url
        if "retrieveUserQuotaSummary" in url:
            return MockHTTPResponse({"groups": []})
        elif "fetchAvailableModels" in url:
            return MockHTTPResponse({
                "models": {
                    "gemini-3.8-flash-tiered": {
                        "displayName": "Gemini 3.8 Flash",
                        "quotaInfo": {
                            "remainingFraction": 0.0696,
                            "resetTime": weekly_reset_str,
                        }
                    }
                }
            })
        return MockHTTPResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = fetch_official_quota(pdir)
    assert res["available"] is True
    models = {m["id"]: m for m in res["models"]}
    assert "gemini-3.8-flash" in models
    flash = models["gemini-3.8-flash"]

    # 7D / Weekly must receive the 7.0% quota and the weekly reset
    assert flash["remainingWkPct"] == 7.0
    assert flash["resetWkTs"] is not None
    # 5H must NOT have a multi-day reset timestamp and reflects 100% capacity (not in cooldown)
    assert flash["reset5hTs"] is None
    assert flash["remaining5hPct"] == 100.0

    # Synthesized gemini group
    g_wk = res["groups"]["gemini"]["buckets"]["gemini-weekly"]
    assert g_wk["remainingPct"] == 7.0
    assert g_wk["resetTs"] is not None
    assert g_wk["disabled"] is False

    g_5h = res["groups"]["gemini"]["buckets"]["gemini-5h"]
    assert g_5h["remainingPct"] == 100.0
    assert g_5h["resetTs"] is None
    assert g_5h["disabled"] is False

    # Also test complete weekly exhaustion (<= 1%)
    def mock_urlopen_exhausted(req, *args, **kwargs):
        url = req.full_url
        if "retrieveUserQuotaSummary" in url:
            return MockHTTPResponse({"groups": []})
        elif "fetchAvailableModels" in url:
            return MockHTTPResponse({
                "models": {
                    "gemini-3.8-flash-tiered": {
                        "displayName": "Gemini 3.8 Flash",
                        "quotaInfo": {
                            "remainingFraction": 0.0,
                            "resetTime": weekly_reset_str,
                        }
                    }
                }
            })
        return MockHTTPResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen_exhausted)
    res_ex = fetch_official_quota(pdir)
    models_ex = {m["id"]: m for m in res_ex["models"]}
    flash_ex = models_ex["gemini-3.8-flash"]
    assert flash_ex["remainingWkPct"] == 0.0
    assert flash_ex["remaining5hPct"] == 0.0
    assert res_ex["groups"]["gemini"]["buckets"]["gemini-weekly"]["disabled"] is True
    assert res_ex["groups"]["gemini"]["buckets"]["gemini-5h"]["disabled"] is True


def test_argon_dedicated_weekly_quota_bucket(tmp_path, monkeypatch):
    """
    Ensure that when official quota groups contain the dedicated 'Gemini 4 Argon' group
    and 'gemini-argon-wtu-weekly' bucket (e.g. 12.5% remaining on paid Pro plan),
    it is correctly extracted into res['groups']['argon'] and model_list['gemini-4-argon'].
    """
    import json
    import urllib.request
    from agy_multi.usage import fetch_official_quota

    pdir = tmp_path / "martin"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({
            "token": {
                "access_token": "ya29.test_token",
                "refresh_token": "1//refresh",
                "expiry": "2099-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )

    class MockHTTPResponse:
        def __init__(self, data_dict):
            self._data = json.dumps(data_dict).encode("utf-8")
        def read(self):
            return self._data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def mock_urlopen(req, *args, **kwargs):
        url = req.full_url
        if "retrieveUserQuotaSummary" in url:
            return MockHTTPResponse({
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "bucketId": "gemini-weekly",
                                "displayName": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remainingFraction": 0.9942,
                                "resetTime": "2026-11-14T01:19:31Z",
                            },
                            {
                                "bucketId": "gemini-5h",
                                "displayName": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remainingFraction": 0.9946,
                                "resetTime": "2026-11-07T13:58:44Z",
                            }
                        ]
                    },
                    {
                        "displayName": "Claude and GPT models",
                        "buckets": [
                            {
                                "bucketId": "3p-weekly",
                                "displayName": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-11-13T13:51:06Z",
                            },
                            {
                                "bucketId": "3p-5h",
                                "displayName": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-11-07T17:44:29Z",
                            }
                        ]
                    },
                    {
                        "displayName": "Gemini 4 Argon",
                        "description": "For paid Pro plans, Argon quota is separate.",
                        "buckets": [
                            {
                                "bucketId": "gemini-argon-wtu-weekly",
                                "displayName": "Gemini 4 Argon Weekly Limit",
                                "window": "weekly",
                                "remainingFraction": 0.1248,
                                "resetTime": "2026-11-14T08:46:18Z",
                            }
                        ]
                    }
                ]
            })
        elif "fetchAvailableModels" in url:
            return MockHTTPResponse({"models": {}})
        return MockHTTPResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = fetch_official_quota(pdir)
    assert res["available"] is True
    assert "argon" in res["groups"]
    assert "gemini" in res["groups"]
    assert "claude_gpt" in res["groups"]

    argon_b = res["groups"]["argon"]["buckets"]["gemini-argon-wtu-weekly"]
    assert argon_b["remainingPct"] == 12.48
    assert argon_b["window"] == "weekly"

    models = {m["id"]: m for m in res["models"]}
    assert "gemini-4-argon" in models
    argon = models["gemini-4-argon"]

    assert argon["has5h"] is False
    assert argon["hasWeekly"] is True
    assert argon["remaining5hPct"] is None
    assert argon["remainingWkPct"] == 12.5
    assert argon["remainingPct"] == 12.5
    assert argon["resetTime"] == "2026-11-14T08:46:18Z"


def test_ultra_20x_and_5x_shared_pool_and_tier_badges(tmp_path, monkeypatch):
    """
    Verify that Ultra 20x (g1-ultra-tier) and Ultra 5x (g1-ultra-lite-tier) accounts:
    1) Parse subscription multiplier/label accurately;
    2) Produce 2 shared pool blocks ('Gemini' and Claude 4.6)
       without synthesizing a fake res['groups']['argon'] group;
    3) Render ULTRA 20x / ULTRA 5x / card-ultra and valid JS in HTML dashboard.
    """
    import json
    import re
    import shutil
    import subprocess
    import tempfile
    import urllib.request
    from agy_multi.usage import fetch_official_quota, render_html_dashboard

    class MockHTTPResponse:
        def __init__(self, data_dict):
            self._data = json.dumps(data_dict).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    accounts_payload = []
    for idx, (pname, tier_id, wk_frac, h5_frac) in enumerate([
        ("ultra20", "g1-ultra-tier", 0.9554, 0.8462),
        ("ultra5", "g1-ultra-lite-tier", 0.9900, 0.9799),
    ], start=1):
        pdir = tmp_path / pname
        cli = pdir / ".gemini" / "antigravity-cli"
        cli.mkdir(parents=True)
        (cli / "antigravity-oauth-token").write_text(
            json.dumps({
                "token": {
                    "access_token": f"ya29.test_{pname}",
                    "refresh_token": "1//refresh",
                    "expiry": "2099-01-01T00:00:00Z",
                }
            }),
            encoding="utf-8",
        )

        def make_mock_urlopen(cur_tier_id, cur_wk, cur_h5):
            def mock_urlopen(req, *args, **kwargs):
                url = req.full_url
                if "retrieveUserQuotaSummary" in url:
                    return MockHTTPResponse({
                        "groups": [
                            {
                                "displayName": "Gemini Models",
                                "description": "Models within this group: Gemini 4 Neon, Gemini 4 Argon, Gemini 4 Hydrogen, Orchestrator (Neon), Orchestrator (Argon), Gemini 3.8 Flash",
                                "buckets": [
                                    {
                                        "bucketId": "gemini-weekly",
                                        "displayName": "Weekly Limit Remaining",
                                        "window": "weekly",
                                        "remainingFraction": cur_wk,
                                        "resetTime": "2026-11-24T16:43:15Z",
                                    },
                                    {
                                        "bucketId": "gemini-5h",
                                        "displayName": "Five Hour Limit Remaining",
                                        "window": "5h",
                                        "remainingFraction": cur_h5,
                                        "resetTime": "2026-11-17T21:43:15Z",
                                    },
                                ],
                            },
                            {
                                "displayName": "Claude and GPT models",
                                "description": "Models within this group: Claude Sonnet 4.6, Claude Opus 4.6, GPT-OSS 120B",
                                "buckets": [
                                    {
                                        "bucketId": "3p-weekly",
                                        "displayName": "Weekly Limit Remaining",
                                        "window": "weekly",
                                        "remainingFraction": 1.0,
                                        "resetTime": "2026-11-24T18:50:32Z",
                                    },
                                    {
                                        "bucketId": "3p-5h",
                                        "displayName": "Five Hour Limit Remaining",
                                        "window": "5h",
                                        "remainingFraction": 1.0,
                                        "resetTime": "2026-11-17T23:50:32Z",
                                    },
                                ],
                            },
                        ]
                    })
                if "fetchAvailableModels" in url:
                    return MockHTTPResponse({
                        "models": {
                            "gemini-3.8-flash-tiered": {
                                "quotaInfo": {
                                    "remainingFraction": cur_h5,
                                    "resetTime": "2026-11-17T21:43:15Z",
                                }
                            },
                            "claude-sonnet-4-6": {
                                "displayName": "Claude Sonnet 4.6 (Thinking)",
                                "quotaInfo": {
                                    "remainingFraction": 1.0,
                                    "resetTime": "2026-11-17T23:50:32Z",
                                },
                            },
                        }
                    })
                if "loadCodeAssist" in url:
                    return MockHTTPResponse({
                        "paidTier": {"id": cur_tier_id, "name": "Google AI Ultra"},
                        "currentTier": {"id": "free-tier"},
                    })
                return MockHTTPResponse({})

            return mock_urlopen

        monkeypatch.setattr(urllib.request, "urlopen", make_mock_urlopen(tier_id, wk_frac, h5_frac))
        res = fetch_official_quota(pdir)
        assert res["available"] is True
        expected_label = "Ultra 20x" if tier_id == "g1-ultra-tier" else "Ultra 5x"
        expected_mult = "20x" if tier_id == "g1-ultra-tier" else "5x"
        assert res["subscription"]["tier"] == "ULTRA"
        assert res["subscription"]["label"] == expected_label
        assert res["subscription"]["multiplier"] == expected_mult

        assert len(res["models"]) == 2
        assert [m["id"] for m in res["models"]] == ["gemini-models", "claude-models-4-6"]
        g_model = res["models"][0]
        assert g_model["displayName"] == "Gemini"
        assert g_model["remainingWkPct"] == round(wk_frac * 100, 1)
        assert g_model["remaining5hPct"] == round(h5_frac * 100, 1)

        assert "argon" not in res["groups"]

        accounts_payload.append({
            "id": str(idx),
            "name": pname,
            "email": f"{pname}@example.com",
            "auth": {"is_valid": True},
            "active_pids": [],
            "subscription": res["subscription"],
            "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
            "official_quota": res,
            "stats_5h": {"requests": 0, "total_tokens": 0},
            "stats_7d": {"requests": 0, "total_tokens": 0},
            "stats_all": {"requests": 0, "total_tokens": 0},
            "daily_stats": {},
        })

    html = render_html_dashboard({
        "accounts": accounts_payload,
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}},
    })
    assert "ULTRA 20x" in html
    assert "ULTRA 5x" in html
    assert "tier-ultra-20x" in html
    assert "tier-ultra-5x" in html
    assert "card-ultra" in html
    assert '"id": "gemini-models"' in html
    assert '"displayName": "Gemini"' in html
    assert "Gemini Models (Neon / Argon / Flash)" not in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)


def test_pro_argon_vs_jio_without_argon(tmp_path, monkeypatch):
    """
    Verify that under g1-pro-tier:
    - An account with a dedicated 'Gemini 4 Argon' quota group keeps label 'Pro'.
    - An account without an Argon pool (Flash + Claude 4.6 only) gets label 'JIO' and variant 'JIO'.
    - Dashboard HTML renders tier-pro / tier-jio / >PRO< / >JIO< and passes JS syntax check.
    """
    import json
    import re
    import shutil
    import subprocess
    import tempfile
    import urllib.request
    from agy_multi.usage import fetch_official_quota, render_html_dashboard

    class MockHTTPResponse:
        def __init__(self, data_dict):
            self._data = json.dumps(data_dict).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def make_pro_urlopen(with_argon: bool):
        def mock_urlopen(req, *args, **kwargs):
            url = req.full_url
            if "retrieveUserQuotaSummary" in url:
                groups = [
                    {
                        "displayName": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Hydrogen, Gemini 3.8 Flash" if with_argon else "Models within this group: Gemini 3.8 Flash",
                        "buckets": [
                            {
                                "bucketId": "gemini-weekly",
                                "window": "weekly",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-11-24T18:50:26Z",
                            },
                            {
                                "bucketId": "gemini-5h",
                                "window": "5h",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-11-17T23:50:26Z",
                            },
                        ],
                    },
                    {
                        "displayName": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5" if with_argon else "Models within this group: Claude Sonnet 4.6, Claude Opus 4.6, GPT-OSS 120B",
                        "buckets": [
                            {
                                "bucketId": "3p-weekly",
                                "window": "weekly",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-11-24T18:50:26Z",
                            },
                            {
                                "bucketId": "3p-5h",
                                "window": "5h",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-11-17T23:50:26Z",
                            },
                        ],
                    },
                ]
                if with_argon:
                    groups.append({
                        "displayName": "Gemini 4 Argon",
                        "description": "For paid Pro plans, Argon quota is separate.",
                        "buckets": [
                            {
                                "bucketId": "gemini-argon-wtu-weekly",
                                "window": "weekly",
                                "remainingFraction": 0.5,
                                "resetTime": "2026-11-22T03:11:09Z",
                            }
                        ],
                    })
                return MockHTTPResponse({"groups": groups})
            if "fetchAvailableModels" in url:
                return MockHTTPResponse({"models": {}})
            if "loadCodeAssist" in url:
                return MockHTTPResponse({
                    "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
                    "currentTier": {"id": "free-tier"},
                })
            return MockHTTPResponse({})

        return mock_urlopen

    accounts_payload = []
    for idx, (pname, has_argon) in enumerate([("pro_argon", True), ("pro_jio", False)], start=1):
        pdir = tmp_path / pname
        cli = pdir / ".gemini" / "antigravity-cli"
        cli.mkdir(parents=True)
        (cli / "antigravity-oauth-token").write_text(
            json.dumps({
                "token": {
                    "access_token": f"ya29.test_{pname}",
                    "refresh_token": "1//refresh",
                    "expiry": "2099-01-01T00:00:00Z",
                }
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(urllib.request, "urlopen", make_pro_urlopen(has_argon))
        res = fetch_official_quota(pdir)
        assert res["available"] is True
        assert res["subscription"]["tier"] == "PRO"
        if has_argon:
            assert res["subscription"]["label"] == "Pro"
            assert res["subscription"].get("variant") is None
            assert res["models"][0]["id"] == "gemini-4-argon"
            assert res["models"][0]["has5h"] is False
            assert res["models"][0]["remaining5hPct"] is None
            assert res["models"][1]["displayName"] == "Gemini"
        else:
            assert res["subscription"]["label"] == "JIO"
            assert res["subscription"].get("variant") == "JIO"
            assert res["models"][0]["displayName"] == "Gemini 3.8 Flash"
            assert res["models"][1]["tagTitle"] is None

        accounts_payload.append({
            "id": str(idx),
            "name": pname,
            "email": f"{pname}@example.com",
            "auth": {"is_valid": True},
            "active_pids": [],
            "subscription": res["subscription"],
            "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
            "official_quota": res,
            "stats_5h": {"requests": 0, "total_tokens": 0},
            "stats_7d": {"requests": 0, "total_tokens": 0},
            "stats_all": {"requests": 0, "total_tokens": 0},
            "daily_stats": {},
        })

    html = render_html_dashboard({
        "accounts": accounts_payload,
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}},
    })
    assert "tier-pro" in html
    assert "tier-jio" in html
    assert ">PRO<" in html
    assert ">JIO<" in html
    assert '"label": "JIO"' in html
    assert '"variant": "JIO"' in html
    assert '"label": "Pro"' in html
    assert '<span class="model-badge tag-thinking' not in html
    assert "thinkHtml" not in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)


def test_dashboard_email_masking_toggle():
    """Verify one-click email masking button, JS syntax, and maskEmailStr redaction output."""
    import re
    import shutil
    import subprocess
    import tempfile
    from agy_multi.usage import render_html_dashboard

    html = render_html_dashboard({
        "accounts": [
            {
                "id": "1",
                "name": "tester",
                "email": "alice@example.com",
                "auth": {"is_valid": True},
                "active_pids": [],
                "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
                "stats_5h": {"requests": 0, "total_tokens": 0},
                "stats_7d": {"requests": 0, "total_tokens": 0},
                "stats_all": {"requests": 0, "total_tokens": 0},
                "daily_stats": {},
            }
        ],
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}},
    })

    for token in (
        'id="mask-email-btn"',
        "toggleEmailMask",
        "maskEmailStr",
        "formatEmail",
        "btn-active-mask",
    ):
        assert token in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)

        m = re.search(r"function maskEmailStr\(raw\)\s*\{.*?\n    \}", scripts[0], re.DOTALL)
        assert m, "maskEmailStr helper not found in dashboard script"
        js_eval = (
            m.group(0)
            + "\nconst assert = require('assert');"
            + "\nassert.strictEqual(maskEmailStr('alice@example.com'), 'al****@e***.com');"
            + "\nassert.strictEqual(maskEmailStr('ab@test.org'), 'a****@t***.org');"
            + "\nassert.strictEqual(maskEmailStr('-'), '-');"
        )
        res = subprocess.run([node_bin, "-e", js_eval], capture_output=True, text=True)
        assert res.returncode == 0, f"maskEmailStr runtime check failed:\n{res.stderr}"


def test_pro_shared_gemini_pool_with_carbon_and_argon(tmp_path, monkeypatch):
    """
    Verify Pro accounts on the merged 2-pool layout (Gemini 4 Neon/Carbon/Argon/Hydrogen + Flash
    in one Gemini pool, Claude 5.5 in the second pool, and no separate argon group):
    1) Remain tier PRO (label 'Pro', not misclassified as JIO);
    2) Emit ['gemini-models', 'claude-models-5-5'] with displayName 'Gemini';
    3) Do not synthesize a fake 'argon' group;
    4) Render 'Gemini' cleanly in HTML dashboard without old parenthesized titles.
    """
    import json
    import re
    import shutil
    import subprocess
    import tempfile
    import urllib.request
    from agy_multi.usage import fetch_official_quota, render_html_dashboard

    class MockHTTPResponse:
        def __init__(self, data_dict):
            self._data = json.dumps(data_dict).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    pdir = tmp_path / "pro_merged"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({
            "token": {
                "access_token": "ya29.test_pro_merged",
                "refresh_token": "1//refresh",
                "expiry": "2099-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )

    def mock_urlopen(req, *args, **kwargs):
        url = req.full_url
        if "retrieveUserQuotaSummary" in url:
            return MockHTTPResponse({
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "description": (
                            "Models within this group: Gemini 4 Neon, Gemini 4 Carbon, "
                            "Gemini 4 Argon, Gemini 4 Hydrogen, Orchestrator (Neon), "
                            "Orchestrator (Carbon), Orchestrator (Argon), Gemini 3.8 Flash"
                        ),
                        "buckets": [
                            {
                                "bucketId": "gemini-weekly",
                                "window": "weekly",
                                "remainingFraction": 0.96,
                                "resetTime": "2026-12-01T03:23:54Z",
                            },
                            {
                                "bucketId": "gemini-5h",
                                "window": "5h",
                                "remainingFraction": 0.92,
                                "resetTime": "2026-11-24T08:23:54Z",
                            },
                        ],
                    },
                    {
                        "displayName": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B",
                        "buckets": [
                            {
                                "bucketId": "3p-weekly",
                                "window": "weekly",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-12-01T03:24:27Z",
                            },
                            {
                                "bucketId": "3p-5h",
                                "window": "5h",
                                "remainingFraction": 1.0,
                                "resetTime": "2026-11-24T08:24:27Z",
                            },
                        ],
                    },
                ]
            })
        if "fetchAvailableModels" in url:
            return MockHTTPResponse({
                "models": {
                    "gemini-3.8-flash-tiered": {
                        "quotaInfo": {"remainingFraction": 0.92, "resetTime": "2026-11-24T08:23:54Z"}
                    },
                    "gemini-4-hydrogen-sonar": {
                        "quotaInfo": {"remainingFraction": 0.92, "resetTime": "2026-11-24T08:23:54Z"}
                    },
                    "claude-opus-5-5-high": {
                        "displayName": "Claude Opus 5.5 (High)",
                        "quotaInfo": {"remainingFraction": 1.0, "resetTime": "2026-11-24T08:24:27Z"},
                    },
                }
            })
        if "loadCodeAssist" in url:
            return MockHTTPResponse({
                "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
                "currentTier": {"id": "free-tier"},
            })
        return MockHTTPResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)
    res = fetch_official_quota(pdir)
    assert res["available"] is True
    assert res["subscription"]["tier"] == "PRO"
    assert res["subscription"]["label"] == "Pro"
    assert res["subscription"].get("variant") is None
    assert [m["id"] for m in res["models"]] == ["gemini-models", "claude-models-5-5"]
    assert res["models"][0]["displayName"] == "Gemini"
    assert res["models"][0]["remaining5hPct"] == 92.0
    assert res["models"][0]["remainingWkPct"] == 96.0
    assert "argon" not in res["groups"]

    html = render_html_dashboard({
        "accounts": [{
            "id": "1",
            "name": "pro_merged",
            "email": "pro@example.com",
            "auth": {"is_valid": True},
            "active_pids": [],
            "subscription": res["subscription"],
            "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
            "official_quota": res,
            "stats_5h": {"requests": 0, "total_tokens": 0},
            "stats_7d": {"requests": 0, "total_tokens": 0},
            "stats_all": {"requests": 0, "total_tokens": 0},
            "daily_stats": {},
        }],
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}},
    })
    assert '"id": "gemini-models"' in html
    assert '"displayName": "Gemini"' in html
    assert "Gemini Models (Neon / Argon / Flash)" not in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)


def test_cmd_usage_hides_argon_column_when_merged(tmp_path, monkeypatch, capsys):
    """Verify cmd_usage omits 'Argon Wk Rem' when no account has a separate argon bucket."""
    import argparse
    from agy_multi.cli import cmd_usage
    from agy_multi.manager import ProfileManager
    import agy_multi.usage as usage_mod

    monkeypatch.setattr(ProfileManager, "_detect_real_home", lambda self: tmp_path)
    mgr = ProfileManager()
    args = argparse.Namespace(json=False, csv=False, html=None, models=False)
    monkeypatch.setattr(usage_mod, "save_html_dashboard", lambda _mgr: tmp_path / "dash.html")

    base_acc = {
        "id": "1",
        "name": "panya",
        "usability": {"code": "READY", "label": "● 可用"},
        "stats_5h": {"total_tokens": 100},
        "stats_7d": {"total_tokens": 500},
        "active_pids": [],
        "official_quota": {
            "available": True,
            "groups": {
                "gemini": {"buckets": {"gemini-5h": {"remainingPct": 95.0}, "gemini-weekly": {"remainingPct": 99.0}}},
                "claude_gpt": {"buckets": {"3p-weekly": {"remainingPct": 100.0}}},
            },
            "models": [],
        },
    }
    totals_stub = {
        "stats_5h": {"total_tokens": 100, "requests": 1, "thinking_tokens": 0},
        "stats_7d": {"total_tokens": 500, "requests": 5, "thinking_tokens": 0},
        "stats_all": {"total_tokens": 1000, "requests": 10, "thinking_tokens": 0},
    }
    monkeypatch.setattr(usage_mod, "get_all_usage", lambda _mgr: {"accounts": [base_acc], "totals": totals_stub})
    assert cmd_usage(mgr, args) == 0
    out_merged = capsys.readouterr().out
    assert "Argon Wk Rem" not in out_merged

    acc_with_argon = {
        **base_acc,
        "official_quota": {
            **base_acc["official_quota"],
            "groups": {
                **base_acc["official_quota"]["groups"],
                "argon": {"buckets": {"gemini-argon-wtu-weekly": {"remainingPct": 50.0}}},
            },
        },
    }
    monkeypatch.setattr(usage_mod, "get_all_usage", lambda _mgr: {"accounts": [acc_with_argon], "totals": totals_stub})
    assert cmd_usage(mgr, args) == 0
    out_argon = capsys.readouterr().out
    assert "Argon Wk Rem" in out_argon


def test_today_hourly_aggregation_and_dashboard_rendering(tmp_path):
    """Verify today's steps are bucketed per hour and rendered cleanly in the trend chart."""
    import re
    import shutil
    import sqlite3
    import subprocess
    import tempfile
    from datetime import datetime, timedelta
    from agy_multi.usage import scan_conversations_dir, render_html_dashboard

    def _varint(val: int) -> bytes:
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

    def _ld(field_num: int, payload: bytes) -> bytes:
        return _varint((field_num << 3) | 2) + _varint(len(payload)) + payload

    def _vf(field_num: int, val: int) -> bytes:
        return _varint((field_num << 3) | 0) + _varint(val)

    def _meta(ts: int, p: int, c: int, cached: int, th: int, out_tok: int) -> bytes:
        return _ld(1, _vf(1, ts)) + _ld(
            9,
            _vf(2, p) + _vf(3, c) + _vf(5, cached) + _vf(9, th) + _vf(10, out_tok),
        )

    base_day = datetime(2026, 12, 6, 14, 30, 0)
    current_ts = base_day.timestamp()
    ts_09 = int(datetime(2026, 12, 6, 9, 15, 0).timestamp())
    ts_09b = int(datetime(2026, 12, 6, 9, 45, 0).timestamp())
    ts_14 = int(datetime(2026, 12, 6, 14, 5, 0).timestamp())
    ts_yesterday = int((datetime(2026, 12, 6, 9, 0, 0) - timedelta(days=1)).timestamp())

    convo_db = tmp_path / "conversations" / "hourly_test.db"
    convo_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(convo_db))
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    conn.execute(
        "INSERT INTO gen_metadata (idx, data) VALUES (?, ?)",
        (0, _ld(1, _ld(19, b"gemini-4-neon-high"))),
    )
    conn.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (0, _meta(ts_yesterday, 5000, 100, 0, 0, 100)))
    conn.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (1, _meta(ts_09, 1000, 200, 300, 120, 80)))
    conn.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (2, _meta(ts_09b, 400, 100, 0, 40, 60)))
    conn.execute("INSERT INTO steps (idx, metadata) VALUES (?, ?)", (3, _meta(ts_14, 2000, 500, 1000, 300, 200)))
    conn.commit()
    conn.close()

    scanned = scan_conversations_dir(tmp_path, current_ts=current_ts, include_conversations=False)
    hourly = scanned["today_hourly"]
    assert len(hourly) == 24
    assert hourly["09:00"]["hour"] == "09:00"
    assert hourly["09:00"]["date"] == "2026-12-06 09:00"
    assert hourly["09:00"]["requests"] == 2
    assert hourly["09:00"]["total_tokens"] == 2000  # (1000+200+300) + (400+100+0)
    assert hourly["09:00"]["models"]["Gemini 4 Neon"] == 2000
    assert hourly["14:00"]["requests"] == 1
    assert hourly["14:00"]["total_tokens"] == 3500
    assert hourly["08:00"]["total_tokens"] == 0
    assert hourly["15:00"]["total_tokens"] == 0
    # Yesterday's step must not leak into today's hourly buckets
    assert sum(b["total_tokens"] for b in hourly.values()) == 5500

    html = render_html_dashboard({
        "today_date": "2026-12-06",
        "current_hour": 14,
        "accounts": [],
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}, "today": scanned["today_stats"]},
        "totals_calendar": scanned["calendar_stats"],
        "totals_today_hourly": hourly,
        "local_totals_today_hourly": hourly,
    })
    assert 'id="btn-trend-today"' in html
    assert "setTrendRange('today', this)" in html
    assert "rangeTodayHourly" in html
    assert "totals_today_hourly" in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)


def test_api_fallback_claude_55_never_synthesizes_fake_argon(tmp_path, monkeypatch):
    """When CLI quota fetch falls back to retrieveUserQuotaSummary (which only returns
    Claude 5.5 without a Gemini or Argon group), a Pro account must NOT fabricate a
    Gemini 4 Argon bar/group or get misclassified as JIO."""
    import json
    import re
    import shutil
    import subprocess
    import tempfile
    import urllib.request
    from agy_multi.usage import fetch_official_quota, render_html_dashboard

    pdir = tmp_path / "myway"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({
            "token": {
                "access_token": "ya29.test_myway",
                "refresh_token": "1//refresh",
                "expiry": "2099-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )

    class MockHTTPResponse:
        def __init__(self, data_dict):
            self._data = json.dumps(data_dict).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def mock_urlopen(req, *args, **kwargs):
        url = req.full_url
        if "retrieveUserQuotaSummary" in url:
            return MockHTTPResponse({
                "groups": [
                    {
                        "displayName": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                        "buckets": [
                            {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1.0},
                            {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0},
                        ],
                    }
                ]
            })
        if "fetchAvailableModels" in url:
            return MockHTTPResponse({
                "models": {
                    "gemini-3.8-flash-tiered": {
                        "quotaInfo": {"remainingFraction": 0.85, "resetTime": "2026-12-09T12:00:00Z"}
                    },
                    "gemini-4-hydrogen-sonar": {
                        "quotaInfo": {"remainingFraction": 0.85, "resetTime": "2026-12-09T12:00:00Z"}
                    },
                    "claude-opus-5-5-high": {
                        "displayName": "Claude Opus 5.5 (High)",
                        "quotaInfo": {"remainingFraction": 1.0, "resetTime": "2026-12-09T12:00:00Z"},
                    },
                }
            })
        if "loadCodeAssist" in url:
            return MockHTTPResponse({
                "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
                "currentTier": {"id": "free-tier"},
            })
        return MockHTTPResponse({})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = fetch_official_quota(pdir)
    assert res["available"] is True
    assert res["subscription"]["tier"] == "PRO"
    assert res["subscription"]["label"] == "Pro"
    assert res["subscription"].get("variant") is None
    assert "argon" not in res["groups"]
    model_ids = [m["id"] for m in res["models"]]
    assert "gemini-4-argon" not in model_ids
    assert model_ids == ["gemini-3.8-flash", "claude-models-5-5"]
    assert res["models"][0]["displayName"] == "Gemini"

    # Frontend fallback must also only emit gemini-4-argon when oq.groups.argon exists
    html = render_html_dashboard({
        "accounts": [{
            "id": "2",
            "name": "myway",
            "email": "myway@example.com",
            "auth": {"is_valid": True},
            "active_pids": [],
            "subscription": res["subscription"],
            "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
            "official_quota": {"available": True, "groups": res["groups"], "models": []},
            "stats_5h": {"requests": 0, "total_tokens": 0},
            "stats_7d": {"requests": 0, "total_tokens": 0},
            "stats_all": {"requests": 0, "total_tokens": 0},
            "daily_stats": {},
        }],
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}},
    })
    assert "if (hasArgonGroup) {" in html
    assert "const is55 =" not in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)


def test_validation_required_circuit_breaker_and_cross_process_cache(tmp_path, monkeypatch):
    """VALIDATION_REQUIRED from CLI or HTTP 403 must stop all follow-up API calls immediately
    and persist a cross-process backoff cache shared across server/runner processes."""
    import io
    import json
    import urllib.error
    import urllib.request
    import agy_multi.usage as usage_mod
    from agy_multi.runner import SessionRunner

    usage_mod._QUOTA_CACHE.clear()
    pdir = tmp_path / "martin"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({
            "token": {
                "access_token": "mock-access",
                "refresh_token": "1//refresh",
                "expiry": "2099-01-01T00:00:00Z",
            }
        }),
        encoding="utf-8",
    )

    cli_calls = {"n": 0}
    http_calls = []

    def fake_cli(_pdir):
        cli_calls["n"] += 1
        return {"_validation_required": True}

    def fail_if_called(req, *args, **kwargs):
        http_calls.append(req.full_url)
        raise AssertionError(f"Should not call HTTP after CLI VALIDATION_REQUIRED: {req.full_url}")

    monkeypatch.setattr(usage_mod, "_fetch_via_cli", fake_cli)
    monkeypatch.setattr(urllib.request, "urlopen", fail_if_called)

    res1 = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res1["available"] is False
    assert res1["validation_required"] is True
    assert cli_calls["n"] == 1
    assert http_calls == []
    assert (cli / usage_mod._QUOTA_DISK_CACHE_FILENAME).is_file()

    # Clear in-memory cache to simulate a separate OS process (e.g. server.py vs agy-multi run)
    usage_mod._QUOTA_CACHE.clear()
    res2 = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res2["validation_required"] is True
    assert cli_calls["n"] == 1  # Still 1: served from cross-process disk backoff cache!

    # Usability must map to VERIFICATION_REQUIRED (never REGION_PENDING) and exclude from relay
    monkeypatch.setattr(usage_mod, "fetch_official_quota", lambda _p: res2)
    u = usage_mod.get_profile_usage({
        "id": "3",
        "name": "martin",
        "email": "martin@example.com",
        "auth": {"is_valid": True},
        "active_pids": [],
        "profile_dir": str(pdir),
    })
    assert u["usability"]["code"] == "VERIFICATION_REQUIRED"
    assert u["usability"]["is_usable"] is False
    assert u["usability"]["is_target_eligible"] is False

    # Also verify HTTP 403 VALIDATION_REQUIRED stops after the very first host (no second-host retry)
    pdir2 = tmp_path / "myway_403"
    cli2 = pdir2 / ".gemini" / "antigravity-cli"
    cli2.mkdir(parents=True)
    (cli2 / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "ya29.test", "expiry": "2099-01-01T00:00:00Z"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(usage_mod, "_fetch_via_cli", lambda _p: None)
    monkeypatch.setattr(usage_mod, "fetch_official_quota", usage_mod.fetch_official_quota)
    rest_urls = []

    def mock_403(req, *args, **kwargs):
        rest_urls.append(req.full_url)
        body = json.dumps({"error": {"code": 403, "message": "Verify your account to continue.", "details": [{"reason": "VALIDATION_REQUIRED"}]}}).encode()
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", mock_403)
    res_403 = usage_mod._fetch_official_quota_locked(
        pdir2,
        cli2 / "antigravity-oauth-token",
        str(pdir2.resolve()),
        cli2 / usage_mod._QUOTA_DISK_CACHE_FILENAME,
        True,
    )
    assert res_403["validation_required"] is True
    assert len(rest_urls) == 1  # Stopped immediately on first host, no fallback host / fetchAvailableModels / loadCodeAssist

    # Verify SessionRunner decouples quota polling (180s) from fast local FD/sentinel poll (10s)
    runner_default = SessionRunner(manager=None)
    assert runner_default.poll_interval == 10.0
    assert runner_default.quota_poll_interval == 180.0
    runner_fast = SessionRunner(manager=None, poll_interval=0.5)
    assert runner_fast.quota_poll_interval == 0.5


def test_cli_quota_skips_redundant_models_and_caches_subscription(tmp_path, monkeypatch):
    """When _fetch_via_cli returns complete Gemini + Claude groups, skip fetchAvailableModels
    and reuse cached subscription tier across quota refreshes."""
    import json
    import urllib.request
    import agy_multi.usage as usage_mod

    usage_mod._QUOTA_CACHE.clear()
    pdir = tmp_path / "myway_fast"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "ya29.test", "expiry": "2099-01-01T00:00:00Z"}}),
        encoding="utf-8",
    )

    cli_calls = {"n": 0}
    urls_called = []

    def fake_cli(_pdir):
        cli_calls["n"] += 1
        return {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon, Orchestrator (Argon)",
                    "buckets": [
                        {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.5},
                        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.8},
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                    "buckets": [
                        {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1.0},
                        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0},
                    ],
                },
            ]
        }

    class MockResp:
        def __init__(self, obj):
            self._b = json.dumps(obj).encode()

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    tier_payload = {"paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"}}

    def mock_urlopen(req, *args, **kwargs):
        urls_called.append(req.full_url)
        if "loadCodeAssist" in req.full_url:
            return MockResp(tier_payload)
        raise AssertionError(f"Unexpected redundant REST call: {req.full_url}")

    monkeypatch.setattr(usage_mod, "_fetch_via_cli", fake_cli)
    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res1 = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res1["available"] is True
    assert res1["subscription"]["label"] == "Pro"
    assert [m["id"] for m in res1["models"]] == ["gemini-models", "claude-models-5-5"]
    assert cli_calls["n"] == 1
    assert len(urls_called) == 1 and "loadCodeAssist" in urls_called[0]

    # Expire quota TTL in both memory and disk cache while keeping subscription_ts fresh
    usage_mod._QUOTA_CACHE.clear()
    cache_file = cli / usage_mod._QUOTA_DISK_CACHE_FILENAME
    disk_data = json.loads(cache_file.read_text(encoding="utf-8"))
    orig_sub_ts = disk_data["subscription_ts"]
    disk_data["cached_ts"] = 1.0
    cache_file.write_text(json.dumps(disk_data), encoding="utf-8")

    res2 = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res2["available"] is True
    assert res2["subscription"]["label"] == "Pro"
    assert cli_calls["n"] == 2
    assert len(urls_called) == 1  # No extra loadCodeAssist OR fetchAvailableModels!
    assert json.loads(cache_file.read_text(encoding="utf-8"))["subscription_ts"] == orig_sub_ts

    # Expire both quota TTL and 6h subscription TTL while memory cache is STILL populated
    # (regression check: long-running processes must refresh tier instead of extending forever)
    cache_key = str(pdir.resolve())
    cached_ts, cached_mtime, backoff_until, _mem_sub_ts, cached_val = usage_mod._QUOTA_CACHE[cache_key]
    expired_sub_ts = cached_ts - usage_mod._SUBSCRIPTION_CACHE_TTL - 10.0
    usage_mod._QUOTA_CACHE[cache_key] = (1.0, cached_mtime, backoff_until, expired_sub_ts, cached_val)
    disk_data = json.loads(cache_file.read_text(encoding="utf-8"))
    disk_data["cached_ts"] = 1.0
    disk_data["subscription_ts"] = expired_sub_ts
    cache_file.write_text(json.dumps(disk_data), encoding="utf-8")
    tier_payload["paidTier"] = {"id": "g1-ultra-tier", "name": "Google AI Ultra"}

    res3 = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res3["available"] is True
    assert res3["subscription"]["tier"] == "ULTRA"
    assert res3["subscription"]["label"].startswith("Ultra")
    assert cli_calls["n"] == 3
    assert len(urls_called) == 2 and "loadCodeAssist" in urls_called[1]


def test_fetch_subscription_validation_required_and_429_circuit_break(tmp_path, monkeypatch):
    """fetch_subscription must circuit-break on HTTP 403 VALIDATION_REQUIRED and HTTP 429
    without retrying the second host, and _fetch_official_quota_locked must persist backoff."""
    import io
    import json
    import urllib.error
    import urllib.request
    import agy_multi.usage as usage_mod

    usage_mod._QUOTA_CACHE.clear()

    # 1. Direct fetch_subscription 403 VALIDATION_REQUIRED -> single host call
    urls_403 = []

    def mock_403(req, *args, **kwargs):
        urls_403.append(req.full_url)
        body = json.dumps({
            "error": {
                "code": 403,
                "message": "Verify your account to continue.",
                "details": [{"reason": "VALIDATION_REQUIRED"}],
            }
        }).encode("utf-8")
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", mock_403)
    state_403 = {"validation_required": False, "rate_limited": False}
    sub_403 = usage_mod.fetch_subscription("tok-1", api_state=state_403)
    assert sub_403["tier"] is None
    assert state_403["validation_required"] is True
    assert state_403["rate_limited"] is False
    assert len(urls_403) == 1

    # 2. Direct fetch_subscription HTTP 429 -> single host call
    urls_429 = []

    def mock_429(req, *args, **kwargs):
        urls_429.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", mock_429)
    state_429 = {"validation_required": False, "rate_limited": False}
    sub_429 = usage_mod.fetch_subscription("tok-2", api_state=state_429)
    assert sub_429["tier"] is None
    assert state_429["rate_limited"] is True
    assert state_429["validation_required"] is False
    assert len(urls_429) == 1

    # 3. End-to-end inside fetch_official_quota when CLI succeeds but loadCodeAssist returns 403 VALIDATION_REQUIRED
    pdir = tmp_path / "sub_verify"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "ya29.sub", "expiry": "2099-01-01T00:00:00Z"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        usage_mod,
        "_fetch_via_cli",
        lambda _p: {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [{"bucketId": "gemini-5h", "remainingFraction": 0.9}],
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [{"bucketId": "3p-weekly", "remainingFraction": 1.0}],
                },
            ]
        },
    )
    urls_403.clear()
    monkeypatch.setattr(urllib.request, "urlopen", mock_403)
    res = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res["available"] is False
    assert res["validation_required"] is True
    assert len(urls_403) == 1
    assert (cli / usage_mod._QUOTA_DISK_CACHE_FILENAME).is_file()


def test_dashboard_renders_verification_required_state():
    """Dashboard HTML/JS must handle VERIFICATION_REQUIRED across cards, relay guards, admin table, and i18n."""
    import re
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path
    from agy_multi.usage import render_html_dashboard

    mock_data = {
        "generated_at": 1700000000.0,
        "config": {"min_buffer_pct": 5.0, "auto_relay": False, "on_no_target": "pause"},
        "totals": {
            "stats_5h": {"requests": 0, "total_tokens": 0},
            "stats_7d": {"requests": 0, "total_tokens": 0},
            "stats_all": {"requests": 0, "total_tokens": 0, "thinking_tokens": 0, "output_tokens": 0},
            "daily_stats": {},
            "calendar_stats": {},
        },
        "accounts": [
            {
                "id": "1",
                "name": "verify-acc",
                "email": "verify@example.com",
                "auth": {"is_valid": True, "expiry_info": {"state": "refreshable"}},
                "usability": {
                    "code": "VERIFICATION_REQUIRED",
                    "label": "⚠️ 需账号验证",
                    "is_usable": False,
                    "is_target_eligible": False,
                },
                "official_quota": {"available": False, "validation_required": True, "reason": "VALIDATION_REQUIRED"},
                "stats_5h": {"requests": 0, "total_tokens": 0},
                "stats_7d": {"requests": 0, "total_tokens": 0},
                "stats_all": {"requests": 0, "total_tokens": 0},
                "daily_stats": {},
                "active_pids": [1234],
                "conversations": [],
            }
        ],
    }

    html = render_html_dashboard(mock_data)
    for token in (
        "statusVerification",
        "relayDisabledVerification",
        "relayReasonVerification",
        "VERIFICATION_REQUIRED",
        "isVerificationRequired",
        "停止后台配额轮询",
        "stops background quota polling",
    ):
        assert token in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)


def test_free_tier_helium_weekly_only_no_fake_claude_or_5h(tmp_path, monkeypatch):
    """Free-tier CLI /usage returns only Gemini Models (Helium + Hydrogen) with gemini-weekly only.
    Must skip fetchAvailableModels, avoid fabricating Claude or 5H buckets/rows, format usability
    without '5H:', include 'Gemini Helium' in dashboard chart colors/order, and emit valid JS."""
    import json
    import re
    import shutil
    import subprocess
    import tempfile
    import urllib.request
    from pathlib import Path
    import agy_multi.usage as usage_mod

    usage_mod._QUOTA_CACHE.clear()
    pdir = tmp_path / "free_helium"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "mock-access-free", "expiry": "2099-01-01T00:00:00Z"}}),
        encoding="utf-8",
    )

    urls_called = []

    def fake_cli(_pdir):
        return {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "description": "Models within this group: Gemini Helium, Gemini Hydrogen",
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "displayName": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remainingFraction": 0.72,
                            "resetTime": "2026-12-27T15:23:55Z",
                        }
                    ],
                }
            ]
        }

    class MockResp:
        def __init__(self, obj):
            self._b = json.dumps(obj).encode()

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def mock_urlopen(req, *args, **kwargs):
        urls_called.append(req.full_url)
        if "loadCodeAssist" in req.full_url:
            return MockResp({"currentTier": {"id": "free-tier"}})
        raise AssertionError(f"Unexpected REST call for Free CLI /usage: {req.full_url}")

    monkeypatch.setattr(usage_mod, "_fetch_via_cli", fake_cli)
    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res["available"] is True
    assert res["subscription"]["tier"] == "FREE"
    assert len(urls_called) == 1 and "loadCodeAssist" in urls_called[0]
    assert "claude_gpt" not in res["groups"]
    assert "gemini-5h" not in res["groups"]["gemini"]["buckets"]
    assert len(res["models"]) == 1
    g_model = res["models"][0]
    assert g_model["displayName"] == "Gemini"
    assert g_model["has5h"] is False
    assert g_model["remaining5hPct"] is None
    assert g_model["remainingWkPct"] == 72.0
    assert g_model["tagDescription"] == "Models within this group: Gemini Helium, Gemini Hydrogen"

    monkeypatch.setattr(usage_mod, "fetch_official_quota", lambda _p: res)
    u = usage_mod.get_profile_usage({
        "id": "1",
        "name": "free_helium",
        "email": "free@example.com",
        "auth": {"is_valid": True},
        "active_pids": [],
        "profile_dir": str(pdir),
    })
    assert "5H:" not in u["usability"]["label"]
    assert "5小时" not in u["usability"]["reason"]
    assert "72%" in u["usability"]["label"]

    html = usage_mod.render_html_dashboard({
        "accounts": [u],
        "totals": {"stats_5h": {}, "stats_7d": {}, "stats_all": {}},
    })
    assert "'Gemini Helium': '#f472b6'" in html
    assert "'Gemini Helium', 'Gemini 4 Hydrogen'" in html
    assert "hasGemini5h" in html
    assert "includeClaudeFallback" in html

    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) >= 1
    node_bin = shutil.which("node")
    if node_bin:
        for script_content in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)


def test_pro_tier_2026_12_helium_shared_pool(tmp_path, monkeypatch):
    """Live 2026-12 Pro CLI /usage layout (Neon/Carbon/Helium/Hydrogen + Claude 5.5) yields
    ['gemini-models', 'claude-models-5-5'], has5h True, Pro label, and preserves live tagDescription."""
    import json
    import urllib.request
    import agy_multi.usage as usage_mod

    usage_mod._QUOTA_CACHE.clear()
    pdir = tmp_path / "pro_helium"
    cli = pdir / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "mock-access-pro", "expiry": "2099-01-01T00:00:00Z"}}),
        encoding="utf-8",
    )

    live_desc = (
        "Models within this group: Gemini Neon, Gemini Carbon, Gemini Helium, "
        "Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)"
    )

    def fake_cli(_pdir):
        return {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "description": live_desc,
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "window": "weekly",
                            "remainingFraction": 0.22,
                            "resetTime": "2026-12-21T04:14:30Z",
                        },
                        {
                            "bucketId": "gemini-5h",
                            "window": "5h",
                            "remainingFraction": 0.56,
                            "resetTime": "2026-12-20T16:26:36Z",
                        },
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                    "buckets": [
                        {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1.0},
                        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0},
                    ],
                },
            ]
        }

    class MockResp:
        def __init__(self, obj):
            self._b = json.dumps(obj).encode()

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def mock_urlopen(req, *args, **kwargs):
        if "loadCodeAssist" in req.full_url:
            return MockResp({"paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"}})
        raise AssertionError(f"Unexpected REST call: {req.full_url}")

    monkeypatch.setattr(usage_mod, "_fetch_via_cli", fake_cli)
    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    res = usage_mod.fetch_official_quota(pdir, use_cache=True)
    assert res["available"] is True
    assert res["subscription"]["tier"] == "PRO"
    assert res["subscription"]["label"] == "Pro"
    assert [m["id"] for m in res["models"]] == ["gemini-models", "claude-models-5-5"]
    g_model = res["models"][0]
    assert g_model["has5h"] is True
    assert g_model["remaining5hPct"] == 56.0
    assert g_model["remainingWkPct"] == 22.0
    assert g_model["tagDescription"] == live_desc
    assert "argon" not in res["groups"]


def test_dashboard_liquid_glass_dual_theme_and_semi_arcs():
    """Verify dual-theme tokens, concentric semi-arcs, spring sliders, dialog accessibility,
    motion hygiene, and </script> JSON escaping in render_html_dashboard()."""
    import re
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path
    from agy_multi.usage import render_html_dashboard

    evil_title = "demo </script><script>alert(1)</script>"
    html = render_html_dashboard({
        "generated_at": "2027-01-01 20:00:00",
        "config": {"min_buffer_pct": 5.0, "auto_relay": True, "on_no_target": "pause"},
        "accounts": [
            {
                "id": "1",
                "name": "main",
                "email": "main@example.com",
                "auth": {"is_valid": True},
                "active_pids": [1001],
                "usability": {"code": "READY", "label": "● 可用", "is_usable": True},
                "stats_5h": {"requests": 1, "total_tokens": 100},
                "stats_7d": {"requests": 2, "total_tokens": 200},
                "stats_all": {"requests": 3, "total_tokens": 300},
                "daily_stats": {},
                "conversations": [
                    {
                        "id": "cid-xss-check",
                        "title": evil_title,
                        "last_modified": "2027-01-01T20:00:00",
                        "requests": 1,
                        "total_tokens": 100,
                    }
                ],
            }
        ],
        "totals": {
            "stats_5h": {"requests": 1, "total_tokens": 100},
            "stats_7d": {"requests": 2, "total_tokens": 200},
            "stats_all": {"requests": 3, "total_tokens": 300},
        },
    })

    # Dual theme & FOUC script separation
    assert '<meta name="color-scheme" content="light dark">' in html
    assert "light-dark(" in html
    assert '<script id="theme-init">' in html

    # Liquid glass semi-arc gauges, spring sliders, morphing spline, top-layer dialogs
    for token in (
        "dual-gauges",
        "gauge-pool",
        "arc-outer",
        "arc-inner",
        "arc-buffer-tick",
        "createSpringSlider",
        "monotoneSplinePath",
        'closedby="any"',
        "canTransitionDisplay",
        "closeTopLayer",
    ):
        assert token in html

    assert "acc-status-row" not in html
    assert ".acc-head .status-tag" in html
    assert "statusLowQuota" in html
    assert "--track-exhausted" in html
    assert ".gauge-track-outer.is-exhausted" in html
    assert 'data-prefix="7D "' in html
    assert "--pool-gemini: light-dark(#2A6F8E, #5BB4E5);" in html

    # CSS motion hygiene
    style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
    assert style_match
    style = style_match.group(1)
    assert not re.search(r"transition\s*:\s*all\b", style)
    assert not re.search(r"\bease-in\b(?!-out)", style)
    assert not re.search(r"scale\(\s*0\s*\)", style)

    # </script> escaping prevents breaking out of embedded JSON data script
    assert "demo </script>" not in html
    assert r"demo <\/script>" in html

    all_scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
    assert len(all_scripts) == 2
    node_bin = shutil.which("node")
    if node_bin:
        for idx, script_content in enumerate(all_scripts):
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(script_content)
                tf_path = tf.name
            try:
                chk = subprocess.run([node_bin, "--check", tf_path], capture_output=True, text=True)
                assert chk.returncode == 0, f"Script block {idx} syntax error:\n{chk.stderr}"
            finally:
                Path(tf_path).unlink(missing_ok=True)












