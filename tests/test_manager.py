"""
Unit tests for agy_multi manager and utils.
"""

import os
import sys
import json
import tempfile
import pytest
from pathlib import Path
from agy_multi.manager import ProfileManager
from agy_multi.utils import parse_jwt_payload, inspect_token_file


def _unsigned_jwt(claims):
    """Build an unsigned (alg=none) test JWT at runtime.

    Keeps literal JWT strings out of the source so secret scanners (gitleaks)
    don't flag fake fixtures. Not a credential: no signature, example.com emails.
    """
    import base64

    def _b64(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{_b64({'alg': 'none'})}.{_b64(claims)}."


def test_jwt_payload_decode():
    # Header: {"alg":"none"}, Payload: {"email":"test@example.com","sub":"123"}
    payload_jwt = _unsigned_jwt({"email": "test@example.com", "sub": "123"})
    claims = parse_jwt_payload(payload_jwt)
    assert claims.get("email") == "test@example.com"
    assert claims.get("sub") == "123"


def test_profile_manager_lifecycle(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    assert len(mgr.list_profiles()) == 0

    # Add profile
    p1 = mgr.add_profile("test1", "test1@gmail.com", "Test Account 1", custom_id="1")
    assert p1["id"] == "1"
    assert p1["name"] == "test1"

    # Find profile
    found = mgr.find_profile("1")
    assert found is not None
    assert found["name"] == "test1"

    found_by_name = mgr.find_profile("test1")
    assert found_by_name is not None

    found_by_email = mgr.find_profile("test1@gmail.com")
    assert found_by_email is not None

    # Check directories
    pdir = mgr.get_profile_dir("test1")
    assert pdir.exists()
    assert (pdir / ".gemini" / "antigravity-cli").exists()

    # Update profile
    updated = mgr.update_profile("1", new_name="test1_renamed", new_email="new@example.com")
    assert updated["name"] == "test1_renamed"
    assert updated["email"] == "new@example.com"
    assert mgr.get_profile_dir("test1_renamed").exists()


def test_detect_real_home(monkeypatch):
    # Case 1: AGY_REAL_HOME environment variable set
    monkeypatch.setenv("AGY_REAL_HOME", "/custom/real/home")
    assert ProfileManager._detect_real_home() == Path("/custom/real/home")

    # Case 2: HOME inside .gemini-profiles
    monkeypatch.delenv("AGY_REAL_HOME", raising=False)
    monkeypatch.setenv("HOME", "/home/developer/.gemini-profiles/profile1")
    assert ProfileManager._detect_real_home() == Path("/home/developer")


def test_conversation_relay(tmp_path):
    import sqlite3
    import json

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    p_src = mgr.add_profile("src_prof", "src@example.com", "Source", custom_id="1")
    p_dst = mgr.add_profile("dst_prof", "dst@example.com", "Target", custom_id="2")

    src_cli = mgr.get_profile_dir("src_prof") / ".gemini" / "antigravity-cli"
    dst_cli = mgr.get_profile_dir("dst_prof") / ".gemini" / "antigravity-cli"

    # Setup source conversation
    cid = "test-convo-uuid-1234"
    src_convos = src_cli / "conversations"
    src_convos.mkdir(parents=True, exist_ok=True)
    convo_db = src_convos / f"{cid}.db"

    # Create dummy conversation db
    conn = sqlite3.connect(convo_db)
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata TEXT);")
    conn.execute("INSERT INTO steps VALUES (1, ?);", (json.dumps({"prompt_tokens": 100, "total_tokens": 200, "timestamp": 1726000000}),))
    conn.commit()
    conn.close()

    # Create dummy conversation_summaries.db
    src_summaries_db = src_cli / "conversation_summaries.db"
    conn = sqlite3.connect(src_summaries_db)
    conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time TEXT, workspace_uris TEXT);")
    conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?);", (cid, "Test Conversation Title", "2026-09-20 01:00:00", "/workspace/test"))
    conn.commit()
    conn.close()

    # Create dummy brain artifacts
    src_brain = src_cli / "brain" / cid
    src_brain.mkdir(parents=True, exist_ok=True)
    (src_brain / "artifact.md").write_text("# Hello Relay", encoding="utf-8")

    # Test get_most_recent_conversation
    recent = mgr.get_most_recent_conversation("src_prof")
    assert recent is not None
    assert recent["id"] == cid
    assert recent["title"] == "Test Conversation Title"

    # Execute relay
    result = mgr.relay_conversation("src_prof", "dst_prof", cid, sync_brain=True)
    assert result["success"] is True
    assert result["conversation_id"] == cid
    assert result["from_profile"] == "src_prof"
    assert result["to_profile"] == "dst_prof"

    # Verify destination files
    dst_convo_db = dst_cli / "conversations" / f"{cid}.db"
    assert dst_convo_db.is_file()

    dst_summaries_db = dst_cli / "conversation_summaries.db"
    assert dst_summaries_db.is_file()
    dst_conn = sqlite3.connect(dst_summaries_db)
    cur = dst_conn.cursor()
    cur.execute("SELECT title, workspace_uris FROM conversation_summaries WHERE conversation_id = ?;", (cid,))
    row = cur.fetchone()
    dst_conn.close()
    assert row is not None
    assert row[0] == "Test Conversation Title"
    assert row[1] == "/workspace/test"

    # Verify brain sync
    dst_brain_file = dst_cli / "brain" / cid / "artifact.md"
    assert dst_brain_file.is_file()
    assert dst_brain_file.read_text(encoding="utf-8") == "# Hello Relay"


def test_find_best_relay_candidate(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("src", "src@example.com", custom_id="1")
    mgr.add_profile("target1", "target1@example.com", custom_id="2")

    # target1 not logged in yet -> should be None
    assert mgr.find_best_relay_candidate("src") is None


def test_manager_config(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    cfg = mgr.get_config()
    assert cfg.get("min_buffer_pct") == 0.0

    updated = mgr.update_config(min_buffer_pct=5.0)
    assert updated.get("min_buffer_pct") == 5.0
    assert mgr.get_config().get("min_buffer_pct") == 5.0

    # Whitelist checks
    with pytest.raises(ValueError, match="Unknown or unauthorized configuration key"):
        mgr.update_config(malicious_key="injected_value")

    with pytest.raises(ValueError, match="min_buffer_pct must be between"):
        mgr.update_config(min_buffer_pct=150.0)

    with pytest.raises(ValueError, match="on_no_target must be one of"):
        mgr.update_config(on_no_target="invalid_action")

    mgr.add_profile("board", "board@example.com")
    updated = mgr.set_show_on_dashboard("board", False)
    assert updated["show_on_dashboard"] is False
    assert mgr.find_profile("board")["show_on_dashboard"] is False


def test_sensitive_directories_excluded_from_symlink(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    (mock_home / ".ssh").mkdir()
    (mock_home / ".gnupg").mkdir()
    (mock_home / ".aws").mkdir()
    (mock_home / ".gitconfig").write_text("[user]\nname=test\n")

    pdir = tmp_path / "profile_test"
    from agy_multi.utils import sync_profile_environment
    sync_profile_environment(pdir, mock_home)

    # .gitconfig should be symlinked or linked
    assert (pdir / ".gitconfig").exists()
    if sys.platform != "win32":
        assert (pdir / ".gitconfig").is_symlink()

    # Sensitive credential dirs must NOT be symlinked
    assert not (pdir / ".ssh").exists()
    assert not (pdir / ".gnupg").exists()
    assert not (pdir / ".aws").exists()


def test_registry_and_profile_permissions(tmp_path):
    import stat
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    # Check directory permissions (0700 on Unix)
    if sys.platform != "win32":
        base_mode = stat.S_IMODE(base_dir.stat().st_mode)
        assert base_mode == 0o700

    # Check accounts.json permissions (0600 on Unix)
    reg_file = base_dir / "accounts.json"
    assert reg_file.is_file()
    if sys.platform != "win32":
        reg_mode = stat.S_IMODE(reg_file.stat().st_mode)
        assert reg_mode == 0o600


def test_import_existing_token_permissions(tmp_path):
    import json
    import stat
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    host_cli = mock_home / ".gemini" / "antigravity-cli"
    host_cli.mkdir(parents=True)
    host_tok = host_cli / "antigravity-oauth-token"
    host_tok.write_text(json.dumps({
        "token": {
            "access_token": "ya29.valid",
            "refresh_token": "1//r",
            "expiry": "2099-01-01T00:00:00Z",
        },
        "email": "user@example.com",
    }), encoding="utf-8")

    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("coder", "user@example.com")
    assert mgr.import_existing_token("coder") is True

    target = mgr.get_token_path("coder")
    assert target.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE(mgr.get_profile_dir("coder").stat().st_mode) == 0o700


def test_evaluate_token_expiry_states():
    from agy_multi.utils import evaluate_token_expiry
    now = 1000000.0

    # 1. Valid (> 7 days)
    res_valid = evaluate_token_expiry(now + 10 * 86400, has_refresh_token=False, now_ts=now)
    assert res_valid["state"] == "valid"
    assert res_valid["is_expired"] is False
    assert res_valid["days_remaining"] == 10.0
    assert res_valid["warning"] is None

    # 2. Expiring soon (3 days, no refresh token)
    res_soon = evaluate_token_expiry(now + 3 * 86400, has_refresh_token=False, now_ts=now)
    assert res_soon["state"] == "expiring_soon"
    assert res_soon["is_expired"] is False
    assert res_soon["days_remaining"] == 3.0
    assert "3.0" in res_soon["warning"]

    # 3. Expiring soon with refresh token (treated as valid/auto-refreshable)
    res_soon_ref = evaluate_token_expiry(now + 3 * 86400, has_refresh_token=True, now_ts=now)
    assert res_soon_ref["state"] == "valid"
    assert res_soon_ref["has_refresh_token"] is True

    # 4. Expired without refresh token
    res_exp = evaluate_token_expiry(now - 100, has_refresh_token=False, now_ts=now)
    assert res_exp["state"] == "expired"
    assert res_exp["is_expired"] is True
    assert "Token 已过期" in res_exp["warning"]

    # 5. Expired with refresh token
    res_exp_ref = evaluate_token_expiry(now - 100, has_refresh_token=True, now_ts=now)
    assert res_exp_ref["state"] == "expired"
    assert res_exp_ref["is_expired"] is True
    assert res_exp_ref["has_refresh_token"] is True
    assert "可自动刷新" in res_exp_ref["warning"]

    # 6. None / empty
    res_none = evaluate_token_expiry(None, has_refresh_token=True, now_ts=now)
    assert res_none["expiry_ts"] is None
    assert res_none["state"] == "refreshable"


def test_inspect_token_file_with_fallback(tmp_path):
    from agy_multi.utils import inspect_token_file
    import json
    import base64

    # Case 1: missing all tokens
    tok_path = tmp_path / "antigravity-oauth-token"
    res1 = inspect_token_file(tok_path)
    assert res1["status"] == "NOT_LOGGED_IN"
    assert res1["is_valid"] is False

    # Case 2: fallback to jetski-standalone-oauth-token JWT
    jetski_path = tmp_path / "jetski-standalone-oauth-token"
    payload = json.dumps({"email": "jetski@example.com", "exp": 2000000000})
    b64_p = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("utf-8").rstrip("=")
    fake_jwt = f"eyJhbGciOiJub25lIn0.{b64_p}."
    jetski_path.write_text(fake_jwt, encoding="utf-8")

    res2 = inspect_token_file(tok_path)
    assert res2["status"] == "VALID"
    assert res2["email"] == "jetski@example.com"
    assert res2["is_valid"] is True
    assert res2["expiry_info"]["is_expired"] is False


def test_sanitize_settings_json():
    from agy_multi.utils import sanitize_settings_json

    raw = {
        "theme": "dark",
        "toolPermission": "always-proceed",
        "mcpServers": {"github": {"command": "gh"}},
        "oauth_creds": {"client_id": "secret123"},
        "token": "sensitive_tok",
        "refreshToken": "refresh123",
        "trustedWorkspaces": ["/home/test"],
    }

    # Preserves mcpServers when allowed
    sanitized = sanitize_settings_json(raw, allow_mcp=True)
    assert sanitized["theme"] == "dark"
    assert sanitized["toolPermission"] == "always-proceed"
    assert "mcpServers" in sanitized
    assert "oauth_creds" not in sanitized
    assert "token" not in sanitized
    assert "refreshToken" not in sanitized
    assert sanitized["trustedWorkspaces"] == ["/home/test"]

    # Strips mcpServers when not allowed
    sanitized_no_mcp = sanitize_settings_json(raw, allow_mcp=False)
    assert "mcpServers" not in sanitized_no_mcp
    assert sanitized_no_mcp["theme"] == "dark"


def test_inherit_profile_config_and_security_boundary(tmp_path):
    from agy_multi.utils import inherit_profile_config
    import json
    import stat

    src_gemini = tmp_path / "src_gemini"
    src_cfg = src_gemini / "config"
    src_cli = src_gemini / "antigravity-cli"
    src_cfg.mkdir(parents=True)
    src_cli.mkdir(parents=True)

    # 1. Setup mock skills
    skills_dir = src_cfg / "skills" / "demo_skill"
    skills_dir.mkdir(parents=True)
    (skills_dir / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")

    # 2. Setup mock plugins
    plugins_dir = src_cfg / "plugins" / "demo_plugin"
    plugins_dir.mkdir(parents=True)
    (plugins_dir / "plugin.json").write_text("{}", encoding="utf-8")

    # 3. Setup mock mcp_config.json
    (src_cfg / "mcp_config.json").write_text(json.dumps({"mcpServers": {"local": {}}}), encoding="utf-8")

    # 4. Setup mock settings.json with secret that must be stripped
    (src_cli / "settings.json").write_text(json.dumps({
        "theme": "nord",
        "accessToken": "secret_leak",
        "mcpServers": {"fetch": {}}
    }), encoding="utf-8")

    # 5. Place forbidden credential in source to verify it never copies over
    (src_cli / "antigravity-oauth-token").write_text("leaked_token", encoding="utf-8")

    target_profile_dir = tmp_path / "target_profile"
    report = inherit_profile_config(
        target_profile_dir,
        src_gemini,
        inherit_mcp=True,
        inherit_skills=True,
        inherit_plugins=True,
        inherit_settings=True,
        inherit_hooks=True,
        copy_mode=True,
    )

    assert report["skills_inherited"] is True
    assert report["plugins_inherited"] is True
    assert report["mcp_inherited"] is True
    assert report["settings_inherited"] is True

    tgt_cfg = target_profile_dir / ".gemini" / "config"
    tgt_cli = target_profile_dir / ".gemini" / "antigravity-cli"

    # Verify skill copied and readable
    assert (tgt_cfg / "skills" / "demo_skill" / "SKILL.md").is_file()
    # Verify plugin copied
    assert (tgt_cfg / "plugins" / "demo_plugin" / "plugin.json").is_file()
    # Verify MCP config copied with 0o600 on Unix
    tgt_mcp = tgt_cfg / "mcp_config.json"
    assert tgt_mcp.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(tgt_mcp.stat().st_mode) == 0o600

    # Verify settings sanitized (sensitive token stripped)
    tgt_settings = tgt_cli / "settings.json"
    assert tgt_settings.is_file()
    s_data = json.loads(tgt_settings.read_text(encoding="utf-8"))
    assert s_data["theme"] == "nord"
    assert "accessToken" not in s_data
    assert "mcpServers" in s_data

    # Strict security boundary check: token file must NOT exist
    assert not (tgt_cli / "antigravity-oauth-token").exists()


def test_profile_manager_clone_and_inherit(tmp_path):
    import json
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    host_cfg = mock_home / ".gemini" / "config"
    host_cfg.mkdir(parents=True)
    (host_cfg / "mcp_config.json").write_text(json.dumps({"mcpServers": {"test": {}}}), encoding="utf-8")

    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)

    # 1. Add profile with inheritance from host
    p1 = mgr.add_profile("prof1", "p1@example.com", inherit_from="host")
    assert p1["inherited_from"] == "host"
    p1_mcp = mgr.get_profile_dir("prof1") / ".gemini" / "config" / "mcp_config.json"
    assert p1_mcp.is_file()

    # 2. Clone from prof1 into prof2
    p2 = mgr.clone_profile("prof1", "prof2", "p2@example.com")
    assert p2["name"] == "prof2"
    assert p2["inherited_from"] == "prof1"
    p2_mcp = mgr.get_profile_dir("prof2") / ".gemini" / "config" / "mcp_config.json"
    assert p2_mcp.is_file()

    # 3. Inherit on existing profile
    p3 = mgr.add_profile("prof3", "p3@example.com")
    p3_mcp = mgr.get_profile_dir("prof3") / ".gemini" / "config" / "mcp_config.json"
    assert not p3_mcp.exists()

    report = mgr.inherit_profile_config("prof3", source="prof1")
    assert report["mcp_inherited"] is True
    assert p3_mcp.is_file()


def test_dispatch_relay_to_multiplexer_herdr(tmp_path, monkeypatch):
    import shutil
    import subprocess
    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=tmp_path)
    mgr.add_profile("src_acc", "src@example.com")
    mgr.add_profile("dst_acc", "dst@example.com")

    cid = "test-cid-12345678-abcd"
    commands_run = []

    def mock_which(cmd):
        if cmd == "herdr":
            return "/usr/bin/herdr"
        if cmd == "agy-2":
            return "/usr/local/bin/agy-2"
        return None

    monkeypatch.setattr(shutil, "which", mock_which)

    herdr_output = json.dumps({
        "result": {
            "panes": [
                {
                    "pane_id": "wC:p2",
                    "agent_session": {"value": cid},
                    "label": f"agy: src_acc • {cid[:8]}",
                    "cwd": str(tmp_path),
                    "focused": True
                },
                {
                    "pane_id": "w8:p1",
                    "label": "bash",
                    "cwd": "/other/dir",
                    "focused": False
                }
            ]
        }
    })

    def mock_subprocess_run(cmd, *args, **kwargs):
        commands_run.append(cmd)
        if cmd == ["herdr", "pane", "list"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=herdr_output, stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)
    monkeypatch.setattr("time.sleep", lambda s: None)

    res = mgr.dispatch_relay_to_multiplexer("src_acc", "dst_acc", cid)
    assert res is not None
    assert res["multiplexer"] == "herdr"
    assert res["pane_id"] == "wC:p2"
    assert "agy-2 --conversation test-cid-12345678-abcd" in res["command"]
    assert "dst_acc" in res["title"]

    from agy_multi.utils import format_terminal_title
    expected_title = format_terminal_title("dst_acc", "2", suffix=f"• {cid[:8]}", real_home=tmp_path)
    assert ["herdr", "pane", "send-keys", "wC:p2", "C-c"] in commands_run
    assert ["herdr", "pane", "send-text", "wC:p2", f"agy-2 --conversation {cid}"] in commands_run
    assert ["herdr", "pane", "send-keys", "wC:p2", "enter"] in commands_run
    assert ["herdr", "pane", "rename", "wC:p2", expected_title] in commands_run


def test_dispatch_relay_to_multiplexer_herdr_via_hc_terminal_id(tmp_path, monkeypatch):
    import shutil
    import subprocess
    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=tmp_path)
    mgr.add_profile("src_acc", "src@example.com")
    mgr.add_profile("dst_acc", "dst@example.com")

    cid = "test-hc-cid-87654321-abcd"
    commands_run = []

    monkeypatch.setattr(
        shutil,
        "which",
        lambda cmd: "/usr/bin/herdr" if cmd == "herdr" else ("/usr/local/bin/agy-2" if cmd == "agy-2" else None),
    )
    monkeypatch.setattr("agy_multi.manager.find_process_running_conversation", lambda _cid: {"pid": 424242})
    monkeypatch.setattr("agy_multi.manager.interrupt_process", lambda _pid: True)
    monkeypatch.setattr(mgr, "_read_proc_environ", lambda _pid: {"HC_TERMINAL_ID": "t8"})

    herdr_output = json.dumps({
        "result": {
            "panes": [
                {
                    "pane_id": "wM:p1",
                    "tab_id": "wM:t1",
                    "label": "other",
                    "cwd": str(tmp_path),
                    "focused": True,
                    "tokens": {"hc_addr": "t1p"},
                },
                {
                    "pane_id": "wE:p1",
                    "tab_id": "wE:t1",
                    "label": "stale",
                    "cwd": "/unrelated",
                    "focused": False,
                    "tokens": {"hc_addr": "t8"},
                },
            ]
        }
    })

    def mock_subprocess_run(cmd, *args, **kwargs):
        commands_run.append(cmd)
        if cmd == ["herdr", "pane", "list"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=herdr_output, stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)
    monkeypatch.setattr("time.sleep", lambda s: None)

    res = mgr.dispatch_relay_to_multiplexer("src_acc", "dst_acc", cid)
    assert res is not None
    assert res["multiplexer"] == "herdr"
    assert res["pane_id"] == "wE:p1"
    from agy_multi.utils import format_terminal_title
    expected_title = format_terminal_title("dst_acc", "2", suffix=f"• {cid[:8]}", real_home=tmp_path)
    assert ["herdr", "pane", "rename", "wE:p1", expected_title] in commands_run
    assert ["herdr", "tab", "rename", "wE:t1", expected_title] in commands_run


def test_dispatch_relay_to_multiplexer_tmux(tmp_path, monkeypatch):
    import shutil
    import subprocess
    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=tmp_path)
    mgr.add_profile("src_acc", "src@example.com")
    mgr.add_profile("dst_acc", "dst@example.com")

    cid = "test-tmux-cid-87654321"
    commands_run = []

    def mock_which(cmd):
        if cmd == "herdr":
            return None
        if cmd == "tmux":
            return "/usr/bin/tmux"
        return None

    monkeypatch.setattr(shutil, "which", mock_which)

    tmux_output = f"%1\tmysess:0.0\t{tmp_path}\tagy: src_acc • {cid[:8]}\t1\n%2\tmysess:0.1\t/tmp\tbash\t0\n"

    def mock_subprocess_run(cmd, *args, **kwargs):
        commands_run.append(cmd)
        if len(cmd) > 1 and cmd[0] == "tmux" and cmd[1] == "list-panes":
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=tmux_output, stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)
    monkeypatch.setattr("time.sleep", lambda s: None)

    res = mgr.dispatch_relay_to_multiplexer("src_acc", "dst_acc", cid)
    assert res is not None
    assert res["multiplexer"] == "tmux"
    assert res["pane_id"] == "%1"
    assert f"agy-multi run 2 --conversation {cid}" in res["command"]

    from agy_multi.utils import format_terminal_title
    expected_title = format_terminal_title("dst_acc", "2", suffix=f"• {cid[:8]}", real_home=tmp_path)
    assert ["tmux", "send-keys", "-t", "%1", "C-c"] in commands_run
    assert ["tmux", "send-keys", "-t", "%1", f"agy-multi run 2 --conversation {cid}", "Enter"] in commands_run
    assert ["tmux", "select-pane", "-t", "%1", "-T", expected_title] in commands_run


def test_login_profile_interactive(tmp_path, monkeypatch):
    import shutil
    import subprocess
    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=tmp_path)
    p = mgr.add_profile("testlogin", "login@example.com", custom_id="1")
    pdir = mgr.get_profile_dir("testlogin")

    mock_agy = str(tmp_path / "fake_agy")
    monkeypatch.setattr(shutil, "which", lambda cmd: mock_agy if "agy" in cmd else None)
    monkeypatch.setattr("agy_multi.manager.set_terminal_pane_title", lambda t: None)

    executed_cmd = []
    executed_env = {}

    def mock_subprocess_run(cmd, env=None, *args, **kwargs):
        if cmd and cmd[0] == mock_agy:
            executed_cmd.extend(cmd)
            if env:
                executed_env.update(env)
            token_path = mgr.get_token_path("testlogin")
            token_path.parent.mkdir(parents=True, exist_ok=True)
            jwt = _unsigned_jwt({"email": "login@example.com", "exp": 2524608000})
            token_path.write_text(json.dumps({"token": {"id_token": jwt}}), encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)

    success = mgr.login_profile("1")
    assert success is True
    assert executed_cmd == [mock_agy]
    assert "-p" not in executed_cmd
    assert executed_env["AGY_PROFILE_NAME"] == "testlogin"
    assert executed_env["HOME"] == str(pdir.resolve())
    if sys.platform == "win32":
        assert executed_env["USERPROFILE"] == str(pdir.resolve())
        assert executed_env["SSH_CONNECTION"] == "127.0.0.1 0 127.0.0.1 0"
        assert executed_env["SSH_CLIENT"] == "127.0.0.1 0 0"


def test_login_profile_existing_credentials(tmp_path, monkeypatch):
    import shutil
    import subprocess
    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=tmp_path)
    mgr.add_profile("testreauth", "reauth@example.com", custom_id="2")

    token_path = mgr.get_token_path("testreauth")
    token_path.parent.mkdir(parents=True, exist_ok=True)
    jwt = _unsigned_jwt({"email": "reauth@example.com", "exp": 2524608000})
    token_path.write_text(json.dumps({"token": {"id_token": jwt}}), encoding="utf-8")

    mock_agy = str(tmp_path / "fake_agy")
    monkeypatch.setattr(shutil, "which", lambda cmd: mock_agy if "agy" in cmd else None)
    monkeypatch.setattr("agy_multi.manager.set_terminal_pane_title", lambda t: None)

    # 1. Decline re-auth
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    agy_called = []
    def mock_subprocess_run_decline(cmd, *a, **kw):
        if cmd and cmd[0] == mock_agy:
            agy_called.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run_decline)
    assert mgr.login_profile("2") is False
    assert len(agy_called) == 0
    assert token_path.is_file()

    # 2. Accept re-auth
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    def mock_subprocess_run(cmd, env=None, *args, **kwargs):
        if cmd and cmd[0] == mock_agy:
            assert not token_path.is_file()
            token_path.write_text(json.dumps({"token": {"id_token": jwt}}), encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)
    assert mgr.login_profile("2") is True


def test_cmd_add_and_clone_auto_install_shortcuts(tmp_path):
    import argparse
    from agy_multi.cli import cmd_add, cmd_clone

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    local_bin = mock_home / ".local" / "bin"

    # Simulate 99 existing profiles so next add lands on slot 100
    for idx in range(1, 100):
        mgr.add_profile(f"acc{idx}", f"acc{idx}@example.com")

    add_args = argparse.Namespace(
        name="hundredth",
        email="acc100@example.com",
        description="",
        custom_id=None,
        inherit=False,
        inherit_from=None,
        no_mcp=False,
        no_skills=False,
        no_plugins=False,
        no_settings=False,
        no_hooks=False,
        copy=False,
    )
    assert cmd_add(mgr, add_args) == 0

    assert (local_bin / "agy-100").is_file()
    assert (local_bin / "agy-hundredth").is_file()
    assert 'run "100"' in (local_bin / "agy-100").read_text(encoding="utf-8")
    assert 'run "hundredth"' in (local_bin / "agy-hundredth").read_text(encoding="utf-8")

    # Clone should also auto-generate shortcuts for slot 101
    clone_args = argparse.Namespace(
        source="100",
        name="cloned101",
        email="acc101@example.com",
        description="",
        custom_id=None,
        no_mcp=False,
        no_skills=False,
        no_plugins=False,
        no_settings=False,
        no_hooks=False,
        link=False,
    )
    assert cmd_clone(mgr, clone_args) == 0
    assert (local_bin / "agy-101").is_file()
    assert (local_bin / "agy-cloned101").is_file()

    # Numeric IDs >= 1000 still sort numerically ahead of non-numeric custom IDs
    mgr.add_profile("overflow", "overflow@example.com", custom_id="1000")
    mgr.add_profile("auto", "auto@example.com", custom_id="custom")
    ids = [p["id"] for p in mgr.list_profiles()]
    assert ids[-2:] == ["1000", "custom"]

    # Reserved name 'auto' must not overwrite agy-auto
    add_reserved = argparse.Namespace(
        name="safe102",
        email="safe102@example.com",
        description="",
        custom_id=None,
        inherit=False,
        inherit_from=None,
        no_mcp=False,
        no_skills=False,
        no_plugins=False,
        no_settings=False,
        no_hooks=False,
        copy=False,
    )
    assert cmd_add(mgr, add_reserved) == 0
    auto_content = (local_bin / "agy-auto").read_text(encoding="utf-8")
    assert 'run "$@"' in auto_content


def test_inherit_preserves_existing_profile_oauth_tokens_and_plugins(tmp_path):
    """Syncing config into an already logged-in profile must NOT delete its OAuth tokens."""
    import json
    from agy_multi.utils import inherit_profile_config, sync_global_gemini_config

    mock_home = tmp_path / "home"
    host_cfg = mock_home / ".gemini" / "config"
    host_cli = mock_home / ".gemini" / "antigravity-cli"
    (host_cfg / "skills" / "demo").mkdir(parents=True)
    (host_cfg / "skills" / "demo" / "SKILL.md").write_text("# Demo\n", encoding="utf-8")
    (host_cfg / "plugins" / "agy-fast").mkdir(parents=True)
    (host_cfg / "plugins" / "agy-fast" / "plugin.json").write_text("{}", encoding="utf-8")
    host_cli.mkdir(parents=True)
    (host_cfg / "mcp_config.json").write_text(json.dumps({"mcpServers": {"stitch": {}}}), encoding="utf-8")
    (host_cfg / "config.json").write_text(json.dumps({
        "plugins": {"agy-fast": {"enabled": True}},
        "userSettings": {
            "theme": "dark",
            "remoteControlHostname": "host-box",
            "remoteControlSecret": "host-only-secret",
        },
    }), encoding="utf-8")
    (host_cli / "antigravity-oauth-token").write_text("host-token-must-not-copy", encoding="utf-8")

    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=mock_home)
    mgr.add_profile("existing", "existing@example.com")
    pdir = mgr.get_profile_dir("existing")
    own_token = pdir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    own_jetski = pdir / ".gemini" / "antigravity-cli" / "jetski-standalone-oauth-token"
    own_token.write_text("existing-profile-own-token", encoding="utf-8")
    own_jetski.write_text("existing-profile-jetski-token", encoding="utf-8")

    # Inheriting from host must preserve target's own tokens & keep plugins config
    mgr.inherit_profile_config("existing", source="host")
    assert own_token.read_text(encoding="utf-8") == "existing-profile-own-token"
    assert own_jetski.read_text(encoding="utf-8") == "existing-profile-jetski-token"

    tgt_cfg_data = json.loads((pdir / ".gemini" / "config" / "config.json").read_text(encoding="utf-8"))
    assert tgt_cfg_data.get("plugins") == {"agy-fast": {"enabled": True}}
    assert tgt_cfg_data["userSettings"] == {"theme": "dark"}
    assert "remoteControlSecret" not in tgt_cfg_data["userSettings"]

    # sync_global_gemini_config links shared items and never touches OAuth tokens
    sync_global_gemini_config(pdir, mock_home)
    assert own_token.read_text(encoding="utf-8") == "existing-profile-own-token"
    assert (pdir / ".gemini" / "config" / "skills" / "demo" / "SKILL.md").is_file()
    assert (pdir / ".gemini" / "config" / "plugins" / "agy-fast" / "plugin.json").is_file()

    # Self-path guard: calling sync_global_gemini_config with profile_dir == real_home must be a no-op
    (host_cfg / "hooks").mkdir(exist_ok=True)
    sync_global_gemini_config(mock_home, mock_home)
    assert (host_cfg / "hooks").is_dir()
    assert not (host_cfg / "hooks").is_symlink()

    # Cross-linked credential pointing to source must still be unlinked
    if sys.platform != "win32":
        cross_pdir = tmp_path / "cross_profile"
        cross_cli = cross_pdir / ".gemini" / "antigravity-cli"
        cross_cli.mkdir(parents=True)
        (cross_cli / "antigravity-oauth-token").symlink_to(host_cli / "antigravity-oauth-token")
        inherit_profile_config(cross_pdir, mock_home / ".gemini")
        assert not (cross_cli / "antigravity-oauth-token").exists()
        assert not (cross_cli / "antigravity-oauth-token").is_symlink()

    # Explicit clean_existing_credentials=True still removes target credential files
    inherit_profile_config(pdir, mock_home / ".gemini", clean_existing_credentials=True)
    assert not own_token.exists()
    assert not own_jetski.exists()
