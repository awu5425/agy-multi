"""
Unit tests for SessionRunner, watchdog intervention, and SQLite backup safety.
"""

import os
import sys
import json
import sqlite3
import pytest

from pathlib import Path
from agy_multi.manager import ProfileManager
from agy_multi.runner import SessionRunner
from agy_multi.utils import format_terminal_title, set_terminal_pane_title, resolve_herdr_context



def test_session_runner_extract_cid():
    runner = SessionRunner(manager=None, extra_args=["--conversation", "abc-123", "--model", "pro"])
    assert runner._extract_conversation_id(runner.extra_args) == "abc-123"

    runner2 = SessionRunner(manager=None, extra_args=["-c", "xyz-789"])
    assert runner2._extract_conversation_id(runner2.extra_args) == "xyz-789"

    runner3 = SessionRunner(manager=None, extra_args=["--conversation=foo-bar"])
    assert runner3._extract_conversation_id(runner3.extra_args) == "foo-bar"

    runner4 = SessionRunner(manager=None, extra_args=["--model", "pro"])
    assert runner4._extract_conversation_id(runner4.extra_args) is None


def test_sqlite_online_backup_in_relay(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("src", "src@example.com", custom_id="1")
    mgr.add_profile("dst", "dst@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("src") / ".gemini" / "antigravity-cli"
    dst_cli = mgr.get_profile_dir("dst") / ".gemini" / "antigravity-cli"

    cid = "cid-sqlite-backup-test"
    src_convos = src_cli / "conversations"
    src_convos.mkdir(parents=True, exist_ok=True)
    src_convo_db = src_convos / f"{cid}.db"

    # Create dummy database and enable WAL mode to simulate active CLI writing
    conn = sqlite3.connect(src_convo_db)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, content TEXT);")
    for i in range(10):
        conn.execute("INSERT INTO steps VALUES (?, ?);", (i, f"Step content {i}"))
    conn.commit()
    # Keep connection open or close it
    conn.close()

    # Perform relay (uses SQLite Online Backup API)
    res = mgr.relay_conversation("src", "dst", cid, sync_brain=False)
    assert res["success"] is True

    # Verify destination database has all 10 steps intact
    dst_convo_db = dst_cli / "conversations" / f"{cid}.db"
    assert dst_convo_db.is_file()

    dst_conn = sqlite3.connect(f"file:{dst_convo_db.resolve()}?mode=ro", uri=True)
    cur = dst_conn.cursor()
    cur.execute("SELECT COUNT(*) FROM steps;")
    count = cur.fetchone()[0]
    dst_conn.close()

    assert count == 10


def test_candidate_selection_require_idle(tmp_path, monkeypatch):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    p_src = mgr.add_profile("src", "src@example.com", custom_id="1")
    p_busy = mgr.add_profile("busy_acc", "busy@example.com", custom_id="2")
    p_idle = mgr.add_profile("idle_acc", "idle@example.com", custom_id="3")

    # Mock token file validity
    for name in ["busy_acc", "idle_acc"]:
        tok_file = mgr.get_token_path(name)
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(json.dumps({
            "token": {
                "access_token": "valid_token",
                "refresh_token": "valid_refresh",
                "expiry": "2099-01-01T00:00:00Z"
            }
        }), encoding="utf-8")

    # Mock get_profile_active_pids: busy_acc has [1234], idle_acc has []
    def mock_active_pids(profile_dir):
        if "busy_acc" in str(profile_dir):
            return [1234]
        return []

    monkeypatch.setattr("agy_multi.manager.get_profile_active_pids", mock_active_pids)

    # When require_idle=True, busy_acc should be skipped, idle_acc selected!
    best = mgr.get_best_relay_target("src", require_idle=True)
    assert best is not None
    assert best["name"] == "idle_acc"

    # When idle_acc is also busy, require_idle=True should return None!
    def mock_all_busy(profile_dir):
        return [9999]

    monkeypatch.setattr("agy_multi.manager.get_profile_active_pids", mock_all_busy)
    best_all_busy = mgr.get_best_relay_target("src", require_idle=True)
    assert best_all_busy is None


def test_find_process_running_conversation_and_relay_record(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("src", "src@example.com", custom_id="1")
    mgr.add_profile("dst", "dst@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("src") / ".gemini" / "antigravity-cli"
    cid = "cid-takeover-test-999"
    src_convos = src_cli / "conversations"
    src_convos.mkdir(parents=True, exist_ok=True)
    src_convo_db = src_convos / f"{cid}.db"
    src_convo_db.touch()

    # Perform relay and check that last_relay.json is recorded
    res = mgr.relay_conversation("src", "dst", cid, sync_brain=False)
    assert res["success"] is True

    last_relay = mgr.get_last_relay_info(cid)
    assert last_relay is not None
    assert last_relay["conversation_id"] == cid
    assert last_relay["from_profile"] == "src"
    assert last_relay["to_profile"] == "dst"


def test_set_terminal_pane_title_herdr_tmux_ansi(monkeypatch, capsys):
    calls = []

    def mock_run(cmd, check=False, stdout=None, stderr=None, timeout=None):
        calls.append(cmd)

    monkeypatch.setattr("subprocess.run", mock_run)
    monkeypatch.setattr("shutil.which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    # 1. Herdr environment
    monkeypatch.setenv("HERDR_PANE_ID", "wC:p2")
    monkeypatch.setenv("HERDR_TAB_ID", "wC:t2")
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    set_terminal_pane_title("test-title-herdr")
    assert ["/usr/bin/herdr", "pane", "rename", "wC:p2", "test-title-herdr"] in calls
    assert ["/usr/bin/herdr", "tab", "rename", "wC:t2", "test-title-herdr"] in calls

    # 2. Tmux environment
    calls.clear()
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.delenv("HERDR_TAB_ID", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.setenv("TMUX", "1")
    monkeypatch.setenv("TMUX_PANE", "%5")
    set_terminal_pane_title("test-title-tmux")
    assert ["/usr/bin/tmux", "select-pane", "-t", "%5", "-T", "test-title-tmux"] in calls

    # 3. ANSI OSC 2 escape sequence
    calls.clear()
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.delenv("HERDR_TAB_ID", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    set_terminal_pane_title("test-title-ansi")
    captured = capsys.readouterr()
    assert "\033]2;test-title-ansi\007" in captured.out


def test_resolve_herdr_context_and_set_title_via_hc_terminal_id(monkeypatch):
    import subprocess

    calls = []
    panes_payload = json.dumps({
        "result": {
            "panes": [
                {
                    "pane_id": "wM:p1",
                    "tab_id": "wM:t1",
                    "focused": True,
                    "tokens": {"hc_addr": "t1p"},
                },
                {
                    "pane_id": "wE:p1",
                    "tab_id": "wE:t1",
                    "focused": False,
                    "tokens": {"hc_addr": "t8"},
                },
            ]
        }
    })
    pane_get_payload = json.dumps({
        "result": {"pane": {"pane_id": "wC:p2", "tab_id": "wC:t9"}}
    })

    def mock_run(cmd, *args, **kwargs):
        calls.append(cmd)
        if cmd == ["/usr/bin/herdr", "pane", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=panes_payload, stderr="")
        if cmd == ["/usr/bin/herdr", "pane", "get", "wC:p2"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=pane_get_payload, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", mock_run)
    monkeypatch.setattr("shutil.which", lambda cmd: f"/usr/bin/{cmd}" if cmd == "herdr" else None)

    # 1. Resolve and rename via HC_TERMINAL_ID even when another pane is focused
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.delenv("HERDR_TAB_ID", raising=False)
    monkeypatch.setenv("HC_TERMINAL_ID", "t8")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)

    assert resolve_herdr_context() == ("wE:p1", "wE:t1")
    calls.clear()
    set_terminal_pane_title("agy: panya [P1]")
    assert ["/usr/bin/herdr", "pane", "rename", "wE:p1", "agy: panya [P1]"] in calls
    assert ["/usr/bin/herdr", "tab", "rename", "wE:t1", "agy: panya [P1]"] in calls
    assert not any("wM:p1" in c or "wM:t1" in c for c in calls)

    # 2. Standalone hc terminal (not bound to any Herdr pane) -> no Herdr rename calls
    calls.clear()
    monkeypatch.setenv("HC_TERMINAL_ID", "t999")
    assert resolve_herdr_context() == (None, None)
    calls.clear()
    set_terminal_pane_title("agy: standalone [P2]")
    assert not any(c[1:3] in (["pane", "rename"], ["tab", "rename"]) for c in calls)

    # 3. Direct HERDR_PANE_ID without HERDR_TAB_ID -> resolves tab via `herdr pane get`
    calls.clear()
    monkeypatch.setenv("HERDR_PANE_ID", "wC:p2")
    monkeypatch.delenv("HERDR_TAB_ID", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    assert resolve_herdr_context() == ("wC:p2", "wC:t9")


def test_cmd_use_and_login_pane_title(tmp_path, monkeypatch):
    import argparse
    from agy_multi.cli import cmd_use, cmd_login

    base_dir = tmp_path / "profiles"
    mgr = ProfileManager(base_dir=base_dir, real_home=tmp_path)
    mgr.add_profile("test_user", "test@example.com", custom_id="3")

    titles_set = []
    monkeypatch.setattr("agy_multi.cli.set_terminal_pane_title", lambda t: titles_set.append(t))
    monkeypatch.setattr("agy_multi.manager.set_terminal_pane_title", lambda t: titles_set.append(t))

    # Test cmd_use (includes project directory name + agent profile)
    project_dir = tmp_path / "chewitup"
    project_dir.mkdir()
    monkeypatch.chdir(project_dir)

    args = argparse.Namespace(identifier="3")
    ret = cmd_use(mgr, args)
    assert ret == 0
    assert any("chewitup · agy: test_user [P3]" in t for t in titles_set)

    # Test cmd_login title flow (mock login_profile returning True)
    titles_set.clear()
    monkeypatch.setattr(mgr, "login_profile", lambda ident: True)
    args_login = argparse.Namespace(identifier="test_user")
    ret_login = cmd_login(mgr, args_login)
    assert ret_login == 0
    assert "chewitup · agy: test_user [P3] (authenticating)" in titles_set
    assert "chewitup · agy: test_user [P3]" in titles_set


def test_format_terminal_title_includes_project_and_omits_home(tmp_path):
    fake_home = tmp_path / "home"
    proj = fake_home / "workspace" / "chewitup"
    proj.mkdir(parents=True)

    assert (
        format_terminal_title("myway", "2", cwd=proj, real_home=fake_home)
        == "chewitup · agy: myway [P2]"
    )
    assert (
        format_terminal_title("myway", "2", suffix="• c78491fd", cwd=proj, real_home=fake_home)
        == "chewitup · agy: myway [P2] • c78491fd"
    )
    assert (
        format_terminal_title("myway", "2", suffix="[idle]", cwd=proj, real_home=fake_home)
        == "chewitup · agy: myway [P2] [idle]"
    )
    # Directly in home directory -> omits home username prefix
    assert (
        format_terminal_title("myway", "2", cwd=fake_home, real_home=fake_home)
        == "agy: myway [P2]"
    )


def test_supervisor_registry_and_ipc_dispatch(tmp_path, monkeypatch):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("src", "src@example.com", custom_id="1")
    mgr.add_profile("dst", "dst@example.com", custom_id="2")

    current_pid = 999888
    cid = "cid-super-test-123"

    kill_signals = []
    def mock_kill(pid, sig):
        kill_signals.append((pid, sig))
        return 0

    monkeypatch.setattr("os.kill", mock_kill)

    # Register supervisor
    mgr.register_active_supervisor(
        pid=current_pid,
        profile_name="src",
        profile_id=1,
        conversation_id=cid,
        pane_info={"herdr_pane_id": "wC:p2"}
    )

    # Find active supervisor by cid
    sup = mgr.find_active_supervisor(conversation_id=cid)
    assert sup is not None
    assert sup["pid"] == current_pid
    assert sup["profile_name"] == "src"
    assert sup["pane_info"]["herdr_pane_id"] == "wC:p2"

    # Find active supervisor by profile
    sup2 = mgr.find_active_supervisor(profile_identifier="src")
    assert sup2 is not None
    assert sup2["pid"] == current_pid

    # Dispatch relay to supervisor
    import signal
    ok = mgr.dispatch_relay_to_supervisor(
        target_pid=current_pid,
        target_profile="dst",
        conversation_id=cid
    )
    assert ok is True
    if hasattr(signal, "SIGUSR1"):
        assert (current_pid, signal.SIGUSR1) in kill_signals

    cmd_file = mgr.base_dir / f"relay_cmd_{current_pid}.json"
    assert cmd_file.is_file()
    cmd_data = json.loads(cmd_file.read_text(encoding="utf-8"))
    assert cmd_data["target_profile"] == "dst"
    assert cmd_data["conversation_id"] == cid

    # Unregister supervisor
    mgr.unregister_active_supervisor(current_pid)
    assert mgr.find_active_supervisor(conversation_id=cid) is None
    assert not cmd_file.exists()


def test_session_runner_run_loop_spawn(tmp_path, monkeypatch):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    p = mgr.add_profile("test_user", "user@example.com", custom_id="1")

    runner = SessionRunner(mgr, profile_identifier="1")

    spawned_cmds = []

    class DummyProc:
        def __init__(self, cmd, **kwargs):
            spawned_cmds.append(cmd)
        def wait(self):
            return 0

    monkeypatch.setattr("agy_multi.runner.resolve_herdr_context", lambda: (None, None))
    monkeypatch.setattr("agy_multi.runner.set_terminal_pane_title", lambda t: None)
    monkeypatch.setattr("subprocess.Popen", DummyProc)
    monkeypatch.setattr(runner, "_watchdog_loop", lambda p: None)

    ret = runner._run_loop(p, ["--test-arg"])
    assert ret == 0
    assert any("--test-arg" in cmd for cmd in spawned_cmds)


def _create_convo_db(convos_dir: Path, cid: str) -> Path:
    convos_dir.mkdir(parents=True, exist_ok=True)
    db_path = convos_dir / f"{cid}.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, content TEXT);")
    conn.execute("INSERT INTO steps VALUES (1, ?);", (f"step for {cid}",))
    conn.commit()
    conn.close()
    return db_path


def _init_summaries_db(cli_dir: Path, rows: list) -> Path:
    db_path = cli_dir / "conversation_summaries.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            last_modified_time TEXT NOT NULL,
            workspace_uris TEXT NOT NULL DEFAULT "",
            agent_name TEXT NOT NULL DEFAULT "",
            parent_conversation_id TEXT NOT NULL DEFAULT "",
            nesting_depth INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?);",
        rows,
    )
    conn.commit()
    conn.close()
    return db_path


def test_subagent_conversation_resolves_to_root_in_recent_and_relay(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("panya", "panya@example.com", custom_id="1")
    mgr.add_profile("awuawu", "awuawu@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("panya") / ".gemini" / "antigravity-cli"
    src_convos = src_cli / "conversations"
    root_cid = "c78491fd-b0c0-448f-bc84-ac00a841afb9"
    other_root_cid = "11111111-2222-3333-4444-555555555555"
    sub1_cid = "f585a9ac-9085-421e-86e8-1c2c8099eb7b"
    sub2_cid = "22222222-3333-4444-5555-666666666666"

    for cid in (root_cid, other_root_cid, sub1_cid, sub2_cid):
        _create_convo_db(src_convos, cid)

    (src_cli / "brain" / root_cid).mkdir(parents=True, exist_ok=True)
    (src_cli / "brain" / root_cid / "notes.md").write_text("root notes", encoding="utf-8")

    # Subagent (depth 2 -> depth 1 -> root) is newer than both root_cid and other_root_cid
    _init_summaries_db(
        src_cli,
        [
            (root_cid, "代码重构与深度审查", "2026-12-08 10:12:47+00:00", '["file:///data/chewitup"]', "", "", 0),
            (other_root_cid, "Other Project", "2026-12-08 10:13:00+00:00", '["file:///data/other"]', "", "", 0),
            (sub1_cid, "", "2026-12-08 10:13:22+00:00", '["file:///data/chewitup"]', "research", root_cid, 1),
            (sub2_cid, "", "2026-12-08 10:13:30+00:00", '["file:///data/chewitup"]', "research", sub1_cid, 2),
        ],
    )

    # 1. Most recent conversation resolves nested subagent up to its active root conversation
    recent = mgr.get_most_recent_conversation("panya")
    assert recent is not None
    assert recent["id"] == root_cid
    assert recent["title"] == "代码重构与深度审查"

    # 2. Workspace preference picks matching root conversation when specified
    other_recent = mgr.get_most_recent_conversation("panya", workspace_path="/data/other")
    assert other_recent is not None
    assert other_recent["id"] == other_root_cid

    # 3. Explicit relay of a subagent ID automatically resolves and relays the root conversation
    res = mgr.relay_conversation("panya", "awuawu", conversation_id=sub1_cid, sync_brain=True)
    assert res["success"] is True
    assert res["conversation_id"] == root_cid
    assert res["resolved_from_subagent"] == sub1_cid
    assert res["title"] == "代码重构与深度审查"

    dst_cli = mgr.get_profile_dir("awuawu") / ".gemini" / "antigravity-cli"
    assert (dst_cli / "conversations" / f"{root_cid}.db").is_file()
    assert not (dst_cli / "conversations" / f"{sub1_cid}.db").exists()
    assert (dst_cli / "brain" / root_cid / "notes.md").read_text(encoding="utf-8") == "root notes"


def test_orphaned_subagent_skipped_in_recent_and_rejected_in_relay(tmp_path):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("awuawu", "awuawu@example.com", custom_id="1")
    mgr.add_profile("myway", "myway@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("awuawu") / ".gemini" / "antigravity-cli"
    src_convos = src_cli / "conversations"
    missing_root_cid = "c78491fd-b0c0-448f-bc84-ac00a841afb9"
    orphan_sub_cid = "f585a9ac-9085-421e-86e8-1c2c8099eb7b"
    real_root_cid = "99999999-aaaa-bbbb-cccc-dddddddddddd"

    _create_convo_db(src_convos, orphan_sub_cid)
    _create_convo_db(src_convos, real_root_cid)

    _init_summaries_db(
        src_cli,
        [
            (orphan_sub_cid, "", "2026-12-08 10:19:30+00:00", '["file:///data/chewitup"]', "research", missing_root_cid, 1),
            (real_root_cid, "Real Root", "2026-12-08 09:00:00+00:00", '["file:///data/chewitup"]', "", "", 0),
        ],
    )

    # Orphaned subagent must be skipped in favor of the real root conversation
    recent = mgr.get_most_recent_conversation("awuawu")
    assert recent is not None
    assert recent["id"] == real_root_cid

    # Explicitly relaying an orphaned subagent must fail clearly instead of propagating it
    with pytest.raises(ValueError, match=missing_root_cid):
        mgr.relay_conversation("awuawu", "myway", conversation_id=orphan_sub_cid, sync_brain=False)


def test_session_runner_auto_relay_resolves_subagent_to_root(tmp_path, monkeypatch):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    p_src = mgr.add_profile("src", "src@example.com", custom_id="1")
    p_dst = mgr.add_profile("dst", "dst@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("src") / ".gemini" / "antigravity-cli"
    root_cid = "c78491fd-b0c0-448f-bc84-ac00a841afb9"
    sub_cid = "f585a9ac-9085-421e-86e8-1c2c8099eb7b"
    _create_convo_db(src_cli / "conversations", root_cid)
    _create_convo_db(src_cli / "conversations", sub_cid)
    _init_summaries_db(
        src_cli,
        [
            (root_cid, "Main Task", "2026-12-08 10:12:47+00:00", '["file:///data/chewitup"]', "", "", 0),
            (sub_cid, "", "2026-12-08 10:13:22+00:00", '["file:///data/chewitup"]', "research", root_cid, 1),
        ],
    )

    runner = SessionRunner(mgr, profile_identifier="1")
    spawned_cmds = []

    class DummyProc:
        def __init__(self, cmd, **kwargs):
            spawned_cmds.append(list(cmd))
            self.pid = None

        def poll(self):
            return 0

        def wait(self):
            # First run triggers automatic relay to dst; second run exits cleanly
            if len(spawned_cmds) == 1:
                runner._relay_requested = True
                runner._next_profile = p_dst
                runner._external_relay_cid = sub_cid
                return 1
            return 0

    monkeypatch.setattr("agy_multi.runner.resolve_herdr_context", lambda: (None, None))
    monkeypatch.setattr("agy_multi.runner.set_terminal_pane_title", lambda t: None)
    monkeypatch.setattr("subprocess.Popen", DummyProc)
    monkeypatch.setattr(runner, "_watchdog_loop", lambda p: None)
    monkeypatch.setattr("agy_multi.runner.get_profile_usage", lambda p, min_buffer_pct=0.0: {})
    monkeypatch.setattr("time.sleep", lambda s: None)

    ret = runner._run_loop(p_src, [])
    assert ret == 0
    assert len(spawned_cmds) == 2
    resumed_cmd = spawned_cmds[1]
    assert "--conversation" in resumed_cmd
    cid_idx = resumed_cmd.index("--conversation") + 1
    assert resumed_cmd[cid_idx] == root_cid
    assert sub_cid not in resumed_cmd


def test_usage_scan_tags_subagent_conversations(tmp_path):
    from agy_multi.usage import scan_conversations_dir

    data_dir = tmp_path / "antigravity-cli"
    convos_dir = data_dir / "conversations"
    convos_dir.mkdir(parents=True, exist_ok=True)

    root_cid = "root-usage-1111"
    sub_cid = "sub-usage-2222"

    # Build minimal protobuf step metadata with timestamp (field 1 -> submessage field 1 = seconds)
    # and token usage so scan_conversations_dir includes both conversations.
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

    def _encode_field_bytes(field_num: int, payload: bytes) -> bytes:
        return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload

    def _encode_field_varint(field_num: int, val: int) -> bytes:
        return _encode_varint((field_num << 3) | 0) + _encode_varint(val)

    ts_msg = _encode_field_varint(1, 1733650000)
    usage_msg = _encode_field_varint(2, 100) + _encode_field_varint(3, 50)
    meta_blob = _encode_field_bytes(1, ts_msg) + _encode_field_bytes(9, usage_msg)

    for cid in (root_cid, sub_cid):
        conn = sqlite3.connect(convos_dir / f"{cid}.db")
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB);")
        conn.execute("INSERT INTO steps VALUES (1, ?);", (meta_blob,))
        conn.commit()
        conn.close()

    _init_summaries_db(
        data_dir,
        [
            (root_cid, "Root Session", "2026-12-08 10:12:47+00:00", '["file:///w"]', "", "", 0),
            (sub_cid, "", "2026-12-08 10:13:22+00:00", '["file:///w"]', "research", root_cid, 1),
        ],
    )

    scanned = scan_conversations_dir(data_dir, current_ts=1733650100, include_conversations=True)
    convos_by_id = {c["id"]: c for c in scanned["conversations"]}
    assert root_cid in convos_by_id
    assert sub_cid in convos_by_id
    assert convos_by_id[root_cid]["is_subagent"] is False
    assert convos_by_id[sub_cid]["is_subagent"] is True
    assert convos_by_id[sub_cid]["parent_conversation_id"] == root_cid
    # Token stats must still aggregate both root and subagent conversations
    assert scanned["stats_all"]["requests"] == 2


def test_auto_relay_and_cooldown_exclude_hidden_profiles_by_default(tmp_path, monkeypatch):
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("src", "src@example.com", custom_id="1")
    mgr.add_profile("hidden_acc", "hidden@example.com", custom_id="5")
    mgr.add_profile("visible_acc", "visible@example.com", custom_id="2")
    mgr.set_show_on_dashboard("hidden_acc", False)

    for name in ("hidden_acc", "visible_acc"):
        tok_file = mgr.get_token_path(name)
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(json.dumps({
            "token": {
                "access_token": "valid_token",
                "refresh_token": "valid_refresh",
                "expiry": "2099-01-01T00:00:00Z",
            }
        }), encoding="utf-8")

    monkeypatch.setattr("agy_multi.manager.get_profile_active_pids", lambda _d: [])

    # Hidden account has higher quota & earlier reset, yet default selectors must exclude it
    reset_by_name = {
        "hidden_acc": 4102444800.0,
        "visible_acc": 4102446000.0,
        "src": 4102448400.0,
    }

    def mock_usage(p, min_buffer_pct=0.0):
        is_hidden = p["name"] == "hidden_acc"
        return {
            "usability": {"code": "READY", "is_usable": True, "is_target_eligible": True},
            "official_quota": {
                "groups": {
                    "gemini": {
                        "buckets": {
                            "gemini-5h": {
                                "remainingPct": 100.0 if is_hidden else 50.0,
                                "resetTs": reset_by_name[p["name"]],
                            },
                            "gemini-weekly": {"remainingPct": 100.0 if is_hidden else 50.0},
                        }
                    }
                }
            },
        }

    monkeypatch.setattr("agy_multi.usage.get_profile_usage", mock_usage)

    best_default = mgr.get_best_relay_target("src", require_idle=True)
    assert best_default is not None
    assert best_default["name"] == "visible_acc"

    # Explicit opt-in can still consider hidden profiles
    best_with_hidden = mgr.get_best_relay_target("src", require_idle=True, require_visible_on_dashboard=False)
    assert best_with_hidden is not None
    assert best_with_hidden["name"] == "hidden_acc"

    # Cooldown reset wakeup must also skip hidden profiles by default
    earliest = mgr.get_earliest_cooldown_reset()
    assert earliest is not None
    assert earliest["name"] == "visible_acc"


def test_remove_profile_and_cmd_remove(tmp_path, monkeypatch):
    import argparse
    from agy_multi.cli import cmd_install_helpers, cmd_remove

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("keep_acc", "keep@example.com", custom_id="1")
    mgr.add_profile("rm_acc5", "rm5@example.com", custom_id="5")
    mgr.add_profile("rm_acc6", "rm6@example.com", custom_id="6")

    cmd_install_helpers(mgr, argparse.Namespace(), quiet=True)
    local_bin = mock_home / ".local" / "bin"
    assert (local_bin / "agy-5").is_file()
    assert (local_bin / "agy-rm_acc5").is_file()
    assert (local_bin / "agy-6").is_file()

    # Refuse removal while active process is running
    monkeypatch.setattr(
        "agy_multi.manager.get_profile_active_pids",
        lambda pdir: [4242] if "rm_acc5" in str(pdir) else [],
    )
    with pytest.raises(ValueError, match="active processes"):
        mgr.remove_profile("5")

    # Once idle, cmd_remove removes both 5 and 6 and refreshes shortcuts
    monkeypatch.setattr("agy_multi.manager.get_profile_active_pids", lambda _d: [])
    ret = cmd_remove(mgr, argparse.Namespace(identifiers=["5", "6"], delete_data=False))
    assert ret == 0
    remaining_ids = [p["id"] for p in mgr.list_profiles()]
    assert remaining_ids == ["1"]
    assert not (local_bin / "agy-5").exists()
    assert not (local_bin / "agy-rm_acc5").exists()
    assert not (local_bin / "agy-6").exists()
    assert (local_bin / "agy-1").is_file()
    # On-disk directory preserved unless --delete-data is set
    assert (base_dir / "rm_acc5").is_dir()


def test_cross_project_relay_isolation_chewitup_vs_agy_multi(tmp_path, monkeypatch):
    """
    Regression test reproducing cross-project session hijacking:
    Source profile 'martin' has a newer historical conversation from 'agy-multi' (5c217a9f)
    AND a live/paused supervisor running inside '/data/chewitup' (09542dad + subagent).
    Switching accounts must strictly bind to '09542dad' (/data/chewitup) and must NEVER
    hijack the '/data/chewitup' supervisor or Herdr pane with '5c217a9f' (agy-multi).
    """
    import subprocess

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"
    chewitup_dir = tmp_path / "chewitup"
    agy_multi_dir = tmp_path / "agy-multi"
    fresh_dir = tmp_path / "fresh-proj"
    for d in (chewitup_dir, agy_multi_dir, fresh_dir):
        d.mkdir()

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("martin", "martin@example.com", custom_id="3")
    mgr.add_profile("myway", "myway@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("martin") / ".gemini" / "antigravity-cli"
    src_convos = src_cli / "conversations"
    chew_root_cid = "09542dad-b34a-4fff-a7dd-c86c3b4d1018"
    chew_sub_cid = "fcd3dd6c-b25a-4fee-9619-fe63c9776aa9"
    other_proj_cid = "5c217a9f-1ac1-481b-90d0-b40c6b5ef514"

    for cid in (chew_root_cid, chew_sub_cid, other_proj_cid):
        _create_convo_db(src_convos, cid)

    # Note: other_proj_cid (agy-multi) has a NEWER last_modified_time than chew_sub_cid & chew_root_cid!
    _init_summaries_db(
        src_cli,
        [
            (other_proj_cid, "Audit And 427 Issues", "2026-12-08 15:26:32+00:00", json.dumps([f"file://{agy_multi_dir}"]), "", "", 0),
            (chew_sub_cid, "", "2026-12-08 15:26:26+00:00", json.dumps([f"file://{chewitup_dir}"]), "self", chew_root_cid, 1),
            (chew_root_cid, "Continue Previous Discussion", "2026-12-08 15:24:09+00:00", json.dumps([f"file://{chewitup_dir}"]), "", "", 0),
        ],
    )

    # 1. Workspace-scoped recent lookup picks chewitup (even from subdirectory) and NEVER leaks agy-multi into fresh_dir
    sub_dir = chewitup_dir / "backend"
    sub_dir.mkdir()
    recent_chew = mgr.get_most_recent_conversation("martin", workspace_path=str(sub_dir))
    assert recent_chew is not None
    assert recent_chew["id"] == chew_root_cid

    recent_fresh = mgr.get_most_recent_conversation("martin", workspace_path=str(fresh_dir))
    assert recent_fresh is None

    # 2. Active supervisor in chewitup_dir (even with empty initial conversation_id) binds strictly to chew_root_cid
    fake_sup_pid = 884422
    monkeypatch.setattr("agy_multi.manager.is_process_alive", lambda pid: pid == fake_sup_pid)
    monkeypatch.setattr("agy_multi.manager.get_profile_active_pids", lambda pdir: [fake_sup_pid] if "martin" in str(pdir) else [])

    mgr.register_active_supervisor(
        pid=fake_sup_pid,
        profile_name="martin",
        profile_id="3",
        conversation_id="",
        pane_info={"herdr_pane_id": "wJ:p1"},
        cwd=str(chewitup_dir),
    )

    sessions = mgr.get_active_profile_sessions("martin")
    assert len(sessions) == 1
    assert sessions[0]["conversation_id"] == chew_root_cid
    assert sessions[0]["project"] == "chewitup"
    assert sessions[0]["pane_id"] == "wJ:p1"

    # 3. relay_conversation without explicit cid picks the live chewitup session, NOT agy-multi's 5c217a9f
    relayed = mgr.relay_conversation("martin", "myway", sync_brain=False)
    assert relayed["conversation_id"] == chew_root_cid

    # 4. find_active_supervisor REFUSES to hijack chewitup's supervisor for agy-multi's conversation
    assert mgr.find_active_supervisor(profile_identifier="martin", conversation_id=other_proj_cid) is None
    matched_chew = mgr.find_active_supervisor(profile_identifier="martin", conversation_id=chew_root_cid)
    assert matched_chew is not None
    assert matched_chew["pid"] == fake_sup_pid

    # 5. Multiplexer fallback REFUSES to inject agy-multi's conversation into chewitup's Herdr pane
    panes_json = json.dumps({
        "result": {
            "panes": [
                {
                    "pane_id": "wJ:p1",
                    "tab_id": "wJ:t1",
                    "cwd": str(chewitup_dir),
                    "foreground_cwd": str(chewitup_dir),
                    "label": "chewitup · agy: martin [P3]",
                    "terminal_title": "chewitup · agy: martin [P3]",
                    "focused": True,
                }
            ]
        }
    })
    sent_cmds = []

    def mock_mux_run(cmd, *args, **kwargs):
        sent_cmds.append(cmd)
        if cmd[:3] == ["herdr", "pane", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=panes_json, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("agy_multi.manager.find_process_running_conversation", lambda cid, **kw: None)
    monkeypatch.setattr("agy_multi.manager.find_orca_binary", lambda: None)
    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}" if b == "herdr" else None)
    monkeypatch.setattr("subprocess.run", mock_mux_run)

    mux_hijack = mgr.dispatch_relay_to_multiplexer("martin", "myway", other_proj_cid)
    assert mux_hijack is None
    assert not any("send-text" in c for c in sent_cmds)


def test_session_runner_live_child_cid_overrides_stale_cli_arg(tmp_path, monkeypatch):
    """
    If SessionRunner was launched with --conversation <old_cid> and the user switched to <new_cid>
    inside the TUI (via /new or /resume), auto-relay must relay <new_cid> (live child FD), not <old_cid>.
    """
    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    p_src = mgr.add_profile("src", "src@example.com", custom_id="1")
    p_dst = mgr.add_profile("dst", "dst@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("src") / ".gemini" / "antigravity-cli"
    old_cid = "5c217a9f-1ac1-481b-90d0-b40c6b5ef514"
    new_cid = "9ed9f8b1-b177-4912-b28a-d09a06f6e7e9"
    _create_convo_db(src_cli / "conversations", old_cid)
    _create_convo_db(src_cli / "conversations", new_cid)
    _init_summaries_db(
        src_cli,
        [
            (old_cid, "Old Project Session", "2026-12-08 15:26:32+00:00", '["file:///work/agy-multi"]', "", "", 0),
            (new_cid, "Current Active Session", "2026-12-09 01:38:08+00:00", '["file:///data/chewitup"]', "", "", 0),
        ],
    )

    runner = SessionRunner(mgr, profile_identifier="1", extra_args=["--conversation", old_cid])
    spawned_cmds = []

    class DummyProc:
        def __init__(self, cmd, **kwargs):
            spawned_cmds.append(list(cmd))
            self.pid = 777111

        def poll(self):
            return 0

        def wait(self):
            if len(spawned_cmds) == 1:
                runner._last_child_cid = new_cid
                runner._relay_requested = True
                runner._next_profile = p_dst
                return 1
            return 0

    monkeypatch.setattr("agy_multi.runner.resolve_herdr_context", lambda: (None, None))
    monkeypatch.setattr("agy_multi.runner.set_terminal_pane_title", lambda t: None)
    monkeypatch.setattr("subprocess.Popen", DummyProc)
    monkeypatch.setattr(runner, "_watchdog_loop", lambda p: None)
    monkeypatch.setattr("agy_multi.runner.get_profile_usage", lambda p, min_buffer_pct=0.0: {})
    monkeypatch.setattr("time.sleep", lambda s: None)

    ret = runner._run_loop(p_src, ["--conversation", old_cid])
    assert ret == 0
    assert len(spawned_cmds) == 2
    resumed_cmd = spawned_cmds[1]
    cid_idx = resumed_cmd.index("--conversation") + 1
    assert resumed_cmd[cid_idx] == new_cid
    assert old_cid not in resumed_cmd


def test_cli_relay_and_ambiguous_multi_project_guard(tmp_path, monkeypatch):
    """
    1. Running `agy-multi relay --no-exec` inside /data/chewitup picks the profile & conversation
       belonging to /data/chewitup even when another profile (panya) is actively running in /work/agy-multi.
    2. If one profile is running TWO distinct conversations concurrently in two projects,
       calling relay_conversation() without conversation_id or workspace_path refuses to guess.
    """
    import argparse
    from agy_multi.cli import cmd_relay

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"
    chew_dir = tmp_path / "chewitup"
    agy_dir = tmp_path / "agy-multi"
    chew_dir.mkdir()
    agy_dir.mkdir()

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("panya", "panya@example.com", custom_id="1")
    mgr.add_profile("myway", "myway@example.com", custom_id="2")
    mgr.add_profile("martin", "martin@example.com", custom_id="3")

    for name in ("panya", "myway", "martin"):
        tok = mgr.get_token_path(name)
        tok.parent.mkdir(parents=True, exist_ok=True)
        tok.write_text(json.dumps({
            "token": {"access_token": "tok", "refresh_token": "ref", "expiry": "2099-01-01T00:00:00Z"}
        }), encoding="utf-8")

    panya_cli = mgr.get_profile_dir("panya") / ".gemini" / "antigravity-cli"
    martin_cli = mgr.get_profile_dir("martin") / ".gemini" / "antigravity-cli"
    agy_cid = "5c217a9f-1ac1-481b-90d0-b40c6b5ef514"
    chew_cid = "09542dad-b34a-4fff-a7dd-c86c3b4d1018"
    _create_convo_db(panya_cli / "conversations", agy_cid)
    _create_convo_db(martin_cli / "conversations", agy_cid)
    _create_convo_db(martin_cli / "conversations", chew_cid)

    _init_summaries_db(
        panya_cli,
        [(agy_cid, "AGY Multi Session", "2026-12-08 16:00:00+00:00", json.dumps([f"file://{agy_dir}"]), "", "", 0)],
    )
    _init_summaries_db(
        martin_cli,
        [
            (agy_cid, "Old AGY Session", "2026-12-08 15:26:32+00:00", json.dumps([f"file://{agy_dir}"]), "", "", 0),
            (chew_cid, "Chewitup Session", "2026-12-08 15:24:09+00:00", json.dumps([f"file://{chew_dir}"]), "", "", 0),
        ],
    )

    # Simulate panya active in agy_dir while martin's process in chew_dir already exited on 5H quota
    panya_sup_pid = 910001
    monkeypatch.setattr("agy_multi.manager.is_process_alive", lambda pid: pid in (panya_sup_pid, 920001, 920002))
    monkeypatch.setattr(
        "agy_multi.manager.get_profile_active_pids",
        lambda pdir: [panya_sup_pid] if pdir.name == "panya" else [],
    )
    monkeypatch.delenv("AGY_PROFILE_NAME", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)

    mgr.register_active_supervisor(
        pid=panya_sup_pid,
        profile_name="panya",
        profile_id="1",
        conversation_id=agy_cid,
        pane_info={"herdr_pane_id": "wE:p1"},
        cwd=str(agy_dir),
    )

    monkeypatch.chdir(chew_dir)
    args = argparse.Namespace(
        list_candidates=False,
        from_profile=None,
        to_profile="myway",
        conversation_id=None,
        no_exec=True,
        min_buffer=0.0,
    )
    rc = cmd_relay(mgr, args, [])
    assert rc == 0
    last = mgr.get_last_relay_info()
    assert last["from_profile"] == "martin"
    assert last["to_profile"] == "myway"
    assert last["conversation_id"] == chew_cid

    # Now register TWO concurrent active sessions under martin (chew_dir + agy_dir)
    mgr.register_active_supervisor(
        pid=920001,
        profile_name="martin",
        profile_id="3",
        conversation_id=chew_cid,
        pane_info={"herdr_pane_id": "wJ:p1"},
        cwd=str(chew_dir),
    )
    mgr.register_active_supervisor(
        pid=920002,
        profile_name="martin",
        profile_id="3",
        conversation_id=agy_cid,
        pane_info={"herdr_pane_id": "wE:p2"},
        cwd=str(agy_dir),
    )
    monkeypatch.setattr(
        "agy_multi.manager.get_profile_active_pids",
        lambda pdir: [920001, 920002] if pdir.name == "martin" else [],
    )

    with pytest.raises(ValueError, match="multiple active conversations"):
        mgr.relay_conversation("martin", "myway", sync_brain=False)


def test_inspect_agy_process_conversations_prioritizes_presence_lock(tmp_path, monkeypatch):
    """
    Antigravity CLI closes /conversations/<cid>.db between turns or after 5H 429 pauses,
    while keeping /presence/<cid>.lock open for the entire TUI session lifetime.
    inspect_agy_process_conversations must detect /presence/<cid>.lock and prioritize it.
    """
    from agy_multi.utils import inspect_agy_process_conversations

    fake_proc = tmp_path / "proc" / "424242" / "fd"
    fake_proc.mkdir(parents=True)
    presence_lock = tmp_path / "presence" / "09542dad-b34a-4fff-a7dd-c86c3b4d1018.lock"
    presence_lock.parent.mkdir(parents=True)
    presence_lock.touch()

    sub_db = tmp_path / "conversations" / "fcd3dd6c-b25a-4fee-9619-fe63c9776aa9.db"
    sub_db.parent.mkdir(parents=True)
    sub_db.touch()

    (fake_proc / "10").symlink_to(sub_db)
    (fake_proc / "17").symlink_to(presence_lock)

    orig_path = Path

    def mock_path(arg):
        if str(arg) == "/proc/424242/fd":
            return fake_proc
        return orig_path(arg)

    monkeypatch.setattr("agy_multi.utils.Path", mock_path)
    cids = inspect_agy_process_conversations(424242)
    assert cids[0] == "09542dad-b34a-4fff-a7dd-c86c3b4d1018"
    assert "fcd3dd6c-b25a-4fee-9619-fe63c9776aa9" in cids


def test_session_runner_relay_not_aborted_on_child_sigint_exit(tmp_path, monkeypatch):
    """
    When SessionRunner itself interrupts child_proc for manual or automatic relay
    (_relay_requested=True), child_proc typically exits with 130 / -SIGINT / -SIGTERM.
    SessionRunner must proceed with the relay rather than mistaking it for user Ctrl+C.
    """
    import signal as _sig

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    p_src = mgr.add_profile("panya", "panya@example.com", custom_id="1")
    p_dst = mgr.add_profile("myway", "myway@example.com", custom_id="2")

    src_cli = mgr.get_profile_dir("panya") / ".gemini" / "antigravity-cli"
    cid = "9ed9f8b1-b177-4912-b28a-d09a06f6e7e9"
    _create_convo_db(src_cli / "conversations", cid)
    _init_summaries_db(
        src_cli,
        [(cid, "Live Session", "2026-12-09 02:25:00+00:00", json.dumps([f"file://{tmp_path}"]), "", "", 0)],
    )

    def _run_case(relay_exit_code: int) -> None:
        runner = SessionRunner(mgr, profile_identifier="1")
        spawned_cmds = []

        class DummyProc:
            def __init__(self, cmd, **kwargs):
                spawned_cmds.append(list(cmd))
                self.pid = 555000 + len(spawned_cmds)

            def poll(self):
                return 0

            def wait(self):
                if len(spawned_cmds) == 1:
                    runner._relay_requested = True
                    runner._next_profile = p_dst
                    runner._external_relay_cid = cid
                    return relay_exit_code
                return 0

        monkeypatch.setattr("agy_multi.runner.resolve_herdr_context", lambda: (None, None))
        monkeypatch.setattr("agy_multi.runner.set_terminal_pane_title", lambda t: None)
        monkeypatch.setattr("subprocess.Popen", DummyProc)
        monkeypatch.setattr(runner, "_watchdog_loop", lambda p: None)
        monkeypatch.setattr("agy_multi.runner.get_profile_usage", lambda p, min_buffer_pct=0.0: {})
        monkeypatch.setattr("time.sleep", lambda s: None)

        ret = runner._run_loop(p_src, [])
        assert ret == 0, f"Relay aborted prematurely on child exit_code={relay_exit_code}"
        assert len(spawned_cmds) == 2
        assert "--conversation" in spawned_cmds[1]
        assert spawned_cmds[1][spawned_cmds[1].index("--conversation") + 1] == cid

    for code in (130, -getattr(_sig, "SIGINT", 2), 143):
        _run_case(code)


@pytest.mark.skipif(
    sys.platform == "win32" or not Path("/proc").is_dir(),
    reason="Real /proc + SIGUSR1/SIGINT subprocess integration test requires Linux/POSIX",
)
def test_real_subprocess_sigusr1_presence_lock_and_sigint_escalation_e2e(tmp_path):
    """
    Zero-mock OS-level integration test exercising the real relay chain end-to-end:
    1. Real SessionRunner subprocess launches a real fake `agy` executable in `chewitup_dir`
       with a STALE `--conversation <other_proj_cid>` CLI arg.
    2. Fake `agy` #1 holds a real open FD to `presence/<chew_cid>.lock` (with `.db` closed,
       matching real Antigravity CLI between turns / after 5H 429), swallows the 1st SIGINT
       (matching TUI "Press Ctrl+C again to exit"), and flushes SQLite WAL + exits 130 on 2nd SIGINT.
    3. Real `ProfileManager` verifies live `/proc/<pid>/fd` presence-lock discovery, rejects
       cross-project hijack for `<other_proj_cid>`, and dispatches a real OS SIGUSR1 + sentinel
       file to the SessionRunner PID.
    4. Real SessionRunner escalates SIGINT, survives child exit code 130, runs real SQLite
       Online Backup to `myway`, and relaunches fake `agy` #2 on `myway` with `--conversation <chew_cid>`.
    """
    import signal as _sig
    import subprocess
    import time

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    base_dir = tmp_path / "profiles"
    chewitup_dir = tmp_path / "chewitup"
    agy_multi_dir = tmp_path / "agy-multi"
    fake_bin = tmp_path / "bin"
    for d in (chewitup_dir, agy_multi_dir, fake_bin):
        d.mkdir()

    mgr = ProfileManager(base_dir=base_dir, real_home=mock_home)
    mgr.add_profile("panya", "panya@example.com", custom_id="1")
    mgr.add_profile("myway", "myway@example.com", custom_id="2")

    panya_cli = mgr.get_profile_dir("panya") / ".gemini" / "antigravity-cli"
    chew_cid = "09542dad-b34a-4fff-a7dd-c86c3b4d1018"
    other_proj_cid = "5c217a9f-1ac1-481b-90d0-b40c6b5ef514"

    _create_convo_db(panya_cli / "conversations", chew_cid)
    _create_convo_db(panya_cli / "conversations", other_proj_cid)
    _init_summaries_db(
        panya_cli,
        [
            (other_proj_cid, "AGY Multi Old Task", "2026-12-08 15:26:32+00:00", json.dumps([f"file://{agy_multi_dir}"]), "", "", 0),
            (chew_cid, "Chewitup Live Task", "2026-12-08 15:24:09+00:00", json.dumps([f"file://{chewitup_dir}"]), "", "", 0),
        ],
    )

    trace_file = tmp_path / "invocations.jsonl"
    ready_file = tmp_path / "agy_ready.flag"
    fake_agy = fake_bin / "agy"
    fake_agy.write_text(
        f"""#!{sys.executable}
import json, os, signal, sqlite3, sys, time
from pathlib import Path

home = Path(os.environ["HOME"])
profile = os.environ.get("AGY_PROFILE_NAME", "")
trace = Path({str(trace_file)!r})
ready = Path({str(ready_file)!r})
chew_cid = {chew_cid!r}

with open(trace, "a", encoding="utf-8") as tf:
    tf.write(json.dumps({{
        "profile": profile,
        "home": str(home),
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "pid": os.getpid(),
    }}) + "\\n")

if profile == "panya":
    presence_dir = home / ".gemini" / "antigravity-cli" / "presence"
    presence_dir.mkdir(parents=True, exist_ok=True)
    lock_path = presence_dir / f"{{chew_cid}}.lock"
    lock_fh = open(lock_path, "w", encoding="utf-8")
    lock_fh.write(str(os.getpid()))
    lock_fh.flush()

    sigints = [0]
    def on_sigint(signum, frame):
        sigints[0] += 1
        # Simulate real agy TUI swallowing 1st SIGINT ("Press Ctrl+C again to exit")
        if sigints[0] >= 2:
            # Flush a final step into WAL-mode SQLite DB before exiting with 130
            db_path = home / ".gemini" / "antigravity-cli" / "conversations" / f"{{chew_cid}}.db"
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("INSERT OR REPLACE INTO steps VALUES (99, 'flushed-before-relay');")
            conn.commit()
            conn.close()
            lock_fh.close()
            sys.exit(130)

    signal.signal(signal.SIGINT, on_sigint)
    ready.write_text(str(os.getpid()), encoding="utf-8")
    deadline = time.time() + 20.0
    while time.time() < deadline:
        time.sleep(0.1)
    lock_fh.close()
    sys.exit(2)

# Second invocation (on target profile 'myway'): verify relayed DB arrived intact, then exit 0
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    repo_root = Path(__file__).resolve().parent.parent
    runner_script = tmp_path / "run_supervisor.py"
    runner_script.write_text(
        f"""import sys
from pathlib import Path
from agy_multi.manager import ProfileManager
from agy_multi.runner import SessionRunner

mgr = ProfileManager(base_dir=Path({str(base_dir)!r}), real_home=Path({str(mock_home)!r}))
runner = SessionRunner(
    manager=mgr,
    profile_identifier="panya",
    extra_args=["--conversation", {other_proj_cid!r}],
    poll_interval=0.5,
)
sys.exit(runner.run())
""",
        encoding="utf-8",
    )

    child_env = os.environ.copy()
    for k in (
        "HERDR_PANE_ID", "HERDR_TAB_ID", "HC_TERMINAL_ID",
        "TMUX", "TMUX_PANE", "RMUX",
        "ORCA_TERMINAL_HANDLE", "ORCA_TAB_ID", "ORCA_PANE_KEY", "ORCA_WORKSPACE_ID",
        "AGY_PROFILE_NAME", "AGY_PROFILE_ID", "AGY_PROFILE_EMAIL",
    ):
        child_env.pop(k, None)
    child_env["PATH"] = f"{fake_bin}{os.pathsep}{child_env.get('PATH', '')}"
    child_env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{child_env.get('PYTHONPATH', '')}"
    child_env["AGY_REAL_HOME"] = str(mock_home)

    sup_proc = subprocess.Popen(
        [sys.executable, str(runner_script)],
        cwd=str(chewitup_dir),
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # 1. Wait for fake `agy` #1 to open presence/<chew_cid>.lock
        deadline = time.time() + 10.0
        while time.time() < deadline and not ready_file.is_file():
            assert sup_proc.poll() is None, f"Supervisor exited early: {sup_proc.communicate()}"
            time.sleep(0.1)
        assert ready_file.is_file(), "Fake agy #1 failed to start"

        # 2. Wait for real SessionRunner watchdog to detect presence/<chew_cid>.lock via /proc/<pid>/fd
        #    and sync active_supervisors.json with chew_cid (overriding stale CLI arg other_proj_cid!)
        sup_synced = None
        deadline = time.time() + 8.0
        while time.time() < deadline:
            sessions = mgr.get_active_profile_sessions("panya")
            if sessions and sessions[0].get("conversation_id") == chew_cid:
                sup_synced = mgr.find_active_supervisor(profile_identifier="panya", conversation_id=chew_cid)
                if sup_synced and sup_synced.get("conversation_id") == chew_cid:
                    break
            time.sleep(0.15)

        assert sup_synced is not None, (
            f"Supervisor failed to sync live presence lock cid; active_sessions={mgr.get_active_profile_sessions('panya')}"
        )
        assert sup_synced["pid"] == sup_proc.pid

        # 3. Cross-project guard: find_active_supervisor MUST refuse to match for other_proj_cid
        assert mgr.find_active_supervisor(profile_identifier="panya", conversation_id=other_proj_cid) is None

        # 4. Dispatch real OS SIGUSR1 + sentinel IPC file to SessionRunner
        ok = mgr.dispatch_relay_to_supervisor(
            target_pid=sup_proc.pid,
            target_profile="myway",
            conversation_id=chew_cid,
        )
        assert ok is True

        # 5. Wait for full real escalation (1st SIGINT swallowed -> 1.5s timer -> 2nd SIGINT -> exit 130
        #    -> SQLite Online Backup -> relaunch fake agy #2 on myway -> exit 0)
        stdout, stderr = sup_proc.communicate(timeout=15.0)
        assert sup_proc.returncode == 0, f"Expected rc=0, got {sup_proc.returncode}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"

        # 6. Verify both real invocations and final relayed SQLite DB integrity
        records = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(records) == 2, f"Expected 2 agy invocations, got {records}"
        assert records[0]["profile"] == "panya"
        assert records[1]["profile"] == "myway"
        assert "--conversation" in records[1]["argv"]
        relayed_cid = records[1]["argv"][records[1]["argv"].index("--conversation") + 1]
        assert relayed_cid == chew_cid
        assert other_proj_cid not in records[1]["argv"]

        dst_db = mgr.get_profile_dir("myway") / ".gemini" / "antigravity-cli" / "conversations" / f"{chew_cid}.db"
        assert dst_db.is_file()
        conn = sqlite3.connect(dst_db)
        rows = conn.execute("SELECT idx, content FROM steps ORDER BY idx;").fetchall()
        conn.close()
        assert (99, "flushed-before-relay") in rows
    finally:
        if sup_proc.poll() is None:
            try:
                sup_proc.send_signal(_sig.SIGTERM)
                sup_proc.wait(timeout=3.0)
            except Exception:
                sup_proc.kill()


def test_session_runner_skips_quota_polling_when_auto_relay_disabled(tmp_path, monkeypatch):
    """When auto_relay=False, SessionRunner must not call get_profile_usage (zero background agy -p /usage probes)."""
    import agy_multi.runner as runner_mod

    mock_home = tmp_path / "home"
    mock_home.mkdir()
    mgr = ProfileManager(base_dir=tmp_path / "profiles", real_home=mock_home)
    mgr.add_profile("solo", "solo@example.com")
    mgr.update_config(auto_relay=False)

    quota_calls = []

    def fail_if_quota_polled(*args, **kwargs):
        quota_calls.append((args, kwargs))
        raise AssertionError("get_profile_usage must not be called when auto_relay=False")

    monkeypatch.setattr(runner_mod, "get_profile_usage", fail_if_quota_polled)

    class _FakeProc:
        pid = 999999
        def __init__(self):
            self.checks = 0
        def poll(self):
            self.checks += 1
            return None if self.checks <= 3 else 0

    runner = SessionRunner(mgr, profile_identifier="solo", poll_interval=0.1, quota_poll_interval=0.1)
    assert runner.auto_relay is False
    runner.child_proc = _FakeProc()
    curr = mgr.find_profile("solo")
    monkeypatch.setattr(runner, "_detect_child_conversation_id", lambda _name: "cid-local-1")

    runner._watchdog_loop(curr)

    assert quota_calls == []
    assert runner._last_child_cid == "cid-local-1"

    # Also verify pre-launch _run_loop() skips get_profile_usage() when auto_relay=False
    class _CleanSpawnProc:
        pid = 999998
        def poll(self):
            return 0
        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(runner_mod.subprocess, "Popen", lambda *a, **kw: _CleanSpawnProc())
    monkeypatch.setattr(runner_mod, "find_agy_binary", lambda *_a, **_kw: "agy")
    monkeypatch.setattr(runner_mod, "set_terminal_pane_title", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner_mod, "restore_terminal", lambda: None)
    monkeypatch.setattr(runner_mod, "sync_global_gemini_config", lambda *_a, **_kw: None)

    rc = runner._run_loop(curr, [])
    assert rc == 0
    assert quota_calls == []
