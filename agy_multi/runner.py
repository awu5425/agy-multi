"""
agy_multi.runner
Intelligent session runner with quota-buffer watchdog, graceful intervention,
and seamless in-place relay resumption across isolated profiles.
"""

import os
import sys
import json
import time
import signal
import threading
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional, List

from .manager import ProfileManager
from .usage import bucket_is_depleted, get_profile_usage
from .utils import (
    extract_cid_from_args,
    inspect_agy_process_conversations,
    find_process_running_conversation,
    resolve_herdr_context,
    format_terminal_title,
    set_terminal_pane_title,
    build_profile_env,
    restore_terminal,
    find_agy_binary,
    sync_global_gemini_config,
    BOLD, GREEN, YELLOW, RED, CYAN, RESET
)


class SessionRunner:
    """
    Supervises an active agy CLI process, watching for 5H quota exhaustion or buffer thresholds.
    Intervenes gracefully (SIGINT -> save state -> relay -> in-place resume) or pauses with countdown.
    """

    def __init__(
        self,
        manager: ProfileManager,
        profile_identifier: Optional[str] = None,
        extra_args: Optional[List[str]] = None,
        on_no_target: Optional[str] = None,
        poll_interval: float = 10.0,
        quota_poll_interval: Optional[float] = None,
    ):
        self.manager = manager
        self.profile_identifier = profile_identifier
        self.extra_args = list(extra_args or [])
        self.poll_interval = poll_interval
        if quota_poll_interval is None:
            self.quota_poll_interval = max(poll_interval, 180.0) if poll_interval >= 5.0 else poll_interval
        else:
            self.quota_poll_interval = quota_poll_interval

        config = self.manager.get_config() if self.manager else {}
        self.min_buffer_pct = float(config.get("min_buffer_pct", 0.0))
        self.on_no_target = on_no_target or config.get("on_no_target", "pause")
        self.auto_relay = bool(config.get("auto_relay", True))

        self.child_proc: Optional[subprocess.Popen] = None
        self._stop_watchdog = threading.Event()
        self._relay_requested = False
        self._next_profile: Optional[Dict[str, Any]] = None
        self._external_relay_target: Optional[Dict[str, Any]] = None
        self._external_relay_cid: Optional[str] = None
        self._last_child_cid: Optional[str] = None
        self._curr_profile_name: Optional[str] = None
        try:
            self._cwd = os.getcwd()
        except Exception:
            self._cwd = ""
        self._pane_info: Dict[str, Any] = {}

    def _sync_supervisor_registration(
        self,
        curr_profile: Optional[Dict[str, Any]],
        cid: Optional[str],
        *,
        update_title: bool = True,
    ) -> None:
        """Persists live supervisor state (conversation_id, cwd, child_pid, pane_info) and pane title."""
        if not self.manager or not curr_profile:
            return
        child_pid = None
        proc = self.child_proc
        if proc is not None:
            poll_fn = getattr(proc, "poll", None)
            if not callable(poll_fn) or poll_fn() is None:
                child_pid = getattr(proc, "pid", None)
        self.manager.register_active_supervisor(
            pid=os.getpid(),
            profile_name=curr_profile["name"],
            profile_id=curr_profile["id"],
            conversation_id=cid,
            pane_info=self._pane_info,
            cwd=self._cwd,
            child_pid=child_pid,
        )
        if update_title:
            title_suffix = f" • {cid[:8]}" if cid else ""
            set_terminal_pane_title(
                format_terminal_title(
                    curr_profile["name"],
                    curr_profile["id"],
                    suffix=title_suffix,
                    real_home=self.manager.real_home,
                )
            )

    def _detect_child_conversation_id(self, profile_name: Optional[str]) -> Optional[str]:
        """
        Inspects open conversation DB fds of child_proc (Linux /proc) and resolves to
        the top-level (non-subagent) root conversation ID, preferring the current workspace.
        """
        proc = self.child_proc
        pid = getattr(proc, "pid", None)
        poll_fn = getattr(proc, "poll", None)
        if not proc or not pid or not profile_name or not self.manager:
            return None
        if callable(poll_fn) and poll_fn() is not None:
            return None

        open_cids = inspect_agy_process_conversations(pid)
        if not open_cids:
            return None

        summary_cache = self.manager._load_conversation_summary_rows(profile_name)
        _, by_id, _ = summary_cache
        resolved_roots: List[str] = []
        seen_roots = set()
        for cid in open_cids:
            info = self.manager.resolve_root_conversation(
                profile_name, cid, _summary_cache=summary_cache
            )
            root_id = cid if not info["is_subagent"] else (
                info["id"] if (info["root_db_exists"] and info["id"]) else ""
            )
            if root_id and root_id not in seen_roots:
                seen_roots.add(root_id)
                resolved_roots.append(root_id)

        if not resolved_roots:
            return None
        if len(resolved_roots) > 1 and self._cwd:
            for rid in resolved_roots:
                meta = by_id.get(rid)
                if meta and self.manager._workspace_uris_match(meta.get("workspace_uris"), self._cwd):
                    return rid
        return resolved_roots[0]

    def _interrupt_child(self) -> None:
        """Cross-platform gentle interrupt or termination of child_proc."""
        proc = self.child_proc
        if not proc or proc.poll() is not None:
            return
        detected = self._detect_child_conversation_id(self._curr_profile_name)
        if detected:
            self._last_child_cid = detected
        try:
            if sys.platform == "win32":
                # Terminate child process tree to release console handles cleanly
                pid = proc.pid
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                        check=False,
                        timeout=2.0
                    )
                except Exception:
                    proc.terminate()
            else:
                proc.send_signal(signal.SIGINT)
                # Interactive TUI prompts often require a second SIGINT (or SIGTERM) to exit;
                # escalate non-blockingly via daemon timers scoped to this exact child process.
                def _escalate_term(target_proc=proc):
                    try:
                        if target_proc.poll() is None:
                            target_proc.terminate()
                    except Exception:
                        pass

                def _escalate_second_sigint(target_proc=proc):
                    try:
                        if target_proc.poll() is None:
                            target_proc.send_signal(signal.SIGINT)
                            t_term = threading.Timer(1.5, _escalate_term)
                            t_term.daemon = True
                            t_term.start()
                    except Exception:
                        pass

                t_int = threading.Timer(1.5, _escalate_second_sigint)
                t_int.daemon = True
                t_int.start()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _check_relay_sentinel(self) -> bool:
        """Checks for external relay Sentinel IPC file (relay_cmd_{pid}.json)."""
        cmd_file = self.manager.base_dir / f"relay_cmd_{os.getpid()}.json"
        if not cmd_file.is_file():
            return False

        try:
            data = json.loads(cmd_file.read_text(encoding="utf-8"))
            try:
                cmd_file.unlink(missing_ok=True)
            except Exception:
                pass

            target_name = data.get("target_profile")
            target_p = self.manager.find_profile(target_name)
            if target_p:
                cid = data.get("conversation_id")
                self._external_relay_target = target_p
                self._external_relay_cid = cid
                self._relay_requested = True
                self._next_profile = target_p
                self._relay_notice = (
                    f"⚡ 接收到外部接管指令：由 Web 看板调度接力至账号 "
                    f"[{target_p['name']} (ID: {target_p['id']})]"
                )
                self._interrupt_child()
                return True
        except Exception:
            try:
                cmd_file.unlink(missing_ok=True)
            except Exception:
                pass
        return False

    def _handle_sigusr1(self, signum, frame):
        """Handles external relay dispatch from Web Dashboard or IPC."""
        self._check_relay_sentinel()

    def _extract_conversation_id(self, args: List[str]) -> Optional[str]:
        """Extracts --conversation <cid> or -c <cid> from args if present."""
        return extract_cid_from_args(args)

    def _watchdog_loop(self, curr_profile: Dict[str, Any]):
        """Background loop monitoring 5H quota and intervening when buffer is breached."""
        burned_buffer = False
        first_pass = True
        # _run_loop already checks quota before launch; wait a full quota_poll_interval in normal runs.
        last_quota_poll_ts = time.monotonic() if self.quota_poll_interval >= 5.0 else 0.0
        while not self._stop_watchdog.is_set():
            # Fast initial FD detection (~0.5s after launch), then poll_interval slices
            wait_secs = min(0.5, self.poll_interval) if first_pass else self.poll_interval
            steps = max(1, int(wait_secs / 0.25))
            interrupted_by_sentinel = False
            for _ in range(steps):
                if self._stop_watchdog.is_set():
                    break
                if self._check_relay_sentinel():
                    interrupted_by_sentinel = True
                    break
                time.sleep(0.25)

            if interrupted_by_sentinel or self._stop_watchdog.is_set():
                break

            if not self.child_proc or self.child_proc.poll() is not None:
                break

            detected = self._detect_child_conversation_id(curr_profile["name"])
            if detected and detected != self._last_child_cid:
                self._last_child_cid = detected
                self._sync_supervisor_registration(curr_profile, detected)

            if first_pass:
                first_pass = False
                if self.poll_interval > 0.5:
                    continue

            now_mono = time.monotonic()
            if now_mono - last_quota_poll_ts < self.quota_poll_interval:
                continue
            last_quota_poll_ts = now_mono

            # Poll official quota
            try:
                usage = get_profile_usage(curr_profile, min_buffer_pct=self.min_buffer_pct)
                oq = usage.get("official_quota", {})
                gemini_q = oq.get("groups", {}).get("gemini", {}).get("buckets", {})
                g_5h = gemini_q.get("gemini-5h")
                g_wk = gemini_q.get("gemini-weekly")
                if (g_5h and g_5h.get("disabled")) or bucket_is_depleted(g_wk):
                    g_5h_rem = 0.0
                else:
                    g_5h_rem = float(g_5h.get("remainingPct", 100)) if g_5h else 100.0
            except Exception:
                continue

            # Check if quota breached buffer threshold
            if g_5h_rem <= self.min_buffer_pct:
                if burned_buffer:
                    continue  # Already burning buffer, let it run until 0% / 429

                if not self.auto_relay:
                    self._relay_requested = True
                    self._next_profile = None
                    self._relay_notice = f"账号 [{curr_profile['name']}] 5H 配额触碰保底 ({g_5h_rem:.1f}%)。自动接管已关闭，温和暂停现场。"
                    self._interrupt_child()
                    break

                # Try finding an idle relay candidate
                best_target = self.manager.get_best_relay_target(
                    curr_profile["name"],
                    min_buffer_pct=self.min_buffer_pct,
                    require_idle=True
                )

                if best_target:
                    self._relay_requested = True
                    self._next_profile = best_target
                    self._relay_notice = f"账号 [{curr_profile['name']}] 5H 配额触碰保底余量 ({g_5h_rem:.1f}% <= {self.min_buffer_pct:.1f}%)"
                    self._interrupt_child()
                    break
                else:
                    # No target available
                    if self.on_no_target == "burn_buffer" and g_5h_rem > 0:
                        burned_buffer = True
                    else:
                        self._relay_requested = True
                        self._next_profile = None  # None indicates pause with countdown
                        self._relay_notice = f"账号 [{curr_profile['name']}] 触碰保底 ({g_5h_rem:.1f}%)，且当前无可用空闲账号"
                        self._interrupt_child()
                        break

    def run(self) -> int:
        """Main execution loop for supervising and relaying sessions."""
        # 1. Determine starting profile
        if self.profile_identifier:
            curr_profile = self.manager.find_profile(self.profile_identifier)
            if not curr_profile:
                print(f"{RED}Error: Profile '{self.profile_identifier}' not found.{RESET}")
                return 1
        else:
            curr_profile = self.manager.get_active_or_recent_profile()
            if not curr_profile:
                profiles = self.manager.list_profiles()
                if not profiles:
                    print(f"{RED}Error: No profiles configured yet. Run 'agy-multi add' first.{RESET}")
                    return 1
                curr_profile = profiles[0]

        current_args = list(self.extra_args)

        old_sigusr1 = None
        try:
            old_sigusr1 = signal.signal(signal.SIGUSR1, self._handle_sigusr1)
        except (ValueError, AttributeError):
            pass

        try:
            return self._run_loop(curr_profile, current_args)
        finally:
            restore_terminal()
            self.manager.unregister_active_supervisor(os.getpid())
            p_name = curr_profile.get("name", "") if curr_profile else ""
            p_id = curr_profile.get("id", "") if curr_profile else ""
            set_terminal_pane_title(
                format_terminal_title(
                    p_name,
                    p_id,
                    suffix="[idle]",
                    real_home=self.manager.real_home if self.manager else None,
                )
            )
            if old_sigusr1 is not None and hasattr(signal, "SIGUSR1"):
                try:
                    signal.signal(signal.SIGUSR1, old_sigusr1)
                except Exception:
                    pass

    def _run_loop(self, curr_profile: Dict[str, Any], current_args: List[str]) -> int:
        while True:
            self._stop_watchdog.clear()
            self._relay_requested = False
            self._next_profile = None
            self._relay_notice = None
            self._last_child_cid = None
            self._curr_profile_name = curr_profile["name"]

            # Check if current profile is already exhausted before starting
            try:
                usage = get_profile_usage(curr_profile, min_buffer_pct=self.min_buffer_pct)
                oq = usage.get("official_quota", {})
                gemini_q = oq.get("groups", {}).get("gemini", {}).get("buckets", {})
                g_5h = gemini_q.get("gemini-5h")
                g_wk = gemini_q.get("gemini-weekly")
                if (g_5h and g_5h.get("disabled")) or bucket_is_depleted(g_wk):
                    g_5h_rem = 0.0
                else:
                    g_5h_rem = float(g_5h.get("remainingPct", 100)) if g_5h else 100.0

                if g_5h_rem <= self.min_buffer_pct:
                    if not self.auto_relay:
                        print(f"{YELLOW}[agy-multi] 账号 [{curr_profile['name']}] 配额不足 ({g_5h_rem:.1f}% <= {self.min_buffer_pct:.1f}%)。自动接管已关闭，暂停启动。{RESET}")
                        self._relay_requested = True
                        self._next_profile = None
                    else:
                        print(f"{YELLOW}[agy-multi] 账号 [{curr_profile['name']}] 配额不足 ({g_5h_rem:.1f}% <= {self.min_buffer_pct:.1f}%)，正在查找就绪账号...{RESET}")
                        alt = self.manager.get_best_relay_target(curr_profile["name"], min_buffer_pct=self.min_buffer_pct, require_idle=True)
                        if alt:
                            curr_profile = alt
                            self._curr_profile_name = curr_profile["name"]
                            print(f"{GREEN}[agy-multi] 自动切换至就绪账号 [{curr_profile['name']}] (ID: {curr_profile['id']}){RESET}")
                        else:
                            if self.on_no_target == "burn_buffer" and g_5h_rem > 0:
                                print(f"{YELLOW}[agy-multi] ⚠️ 当前无可用空闲账号，策略为 burn_buffer，继续使用保底余量 ({g_5h_rem:.1f}%)...{RESET}")
                            else:
                                print(f"{YELLOW}[agy-multi] ⚠️ 当前无可用空闲账号，无法启动已耗尽的账号 [{curr_profile['name']}]。{RESET}")
                                self._relay_requested = True
                                self._next_profile = None
            except Exception:
                pass

            # Only spawn child process if relay countdown was not triggered immediately
            if not (self._relay_requested and not self._next_profile):
                # Proactively refresh token if expired or expiring soon (< 5m)
                try:
                    self.manager.refresh_profile_token(curr_profile["name"])
                except Exception:
                    pass

                pdir = self.manager.get_profile_dir(curr_profile["name"])
                self.manager._ensure_profile_links(pdir)
                sync_global_gemini_config(pdir, self.manager.real_home)

                env = build_profile_env(curr_profile, pdir, self.manager.real_home)

                agy_binary = find_agy_binary(self.manager.real_home if self.manager else None)
                cmd = [agy_binary] + current_args

                # Register active supervisor & set terminal pane title
                cid = getattr(self, "_external_relay_cid", None) or self._extract_conversation_id(current_args)
                herdr_pane_id, herdr_tab_id = resolve_herdr_context()
                self._pane_info = {
                    "herdr_pane_id": herdr_pane_id,
                    "herdr_tab_id": herdr_tab_id,
                    "hc_terminal_id": os.environ.get("HC_TERMINAL_ID"),
                    "tmux_pane": os.environ.get("TMUX_PANE"),
                    "orca_terminal_handle": os.environ.get("ORCA_TERMINAL_HANDLE"),
                    "orca_tab_id": os.environ.get("ORCA_TAB_ID"),
                }
                self._sync_supervisor_registration(curr_profile, cid, update_title=True)

                print(f"{CYAN}==================================================================={RESET}")
                print(f"{BOLD}🚀 正在启动 Antigravity 会话 [账号: {curr_profile['name']} (ID: {curr_profile['id']})]{RESET}")
                print(f"{CYAN}   - 保底余量阈值: {self.min_buffer_pct}% | 守护监听: 已激活{RESET}")
                print(f"{CYAN}==================================================================={RESET}\n", flush=True)

                # Spawn child process
                try:
                    self.child_proc = subprocess.Popen(cmd, env=env)
                except FileNotFoundError:
                    print(f"{RED}Error: 'agy' command not found in PATH.{RESET}")
                    restore_terminal()
                    return 1

                self._sync_supervisor_registration(curr_profile, cid, update_title=False)

                # Start watchdog thread
                watchdog_thread = threading.Thread(
                    target=self._watchdog_loop,
                    args=(curr_profile,),
                    daemon=True
                )
                watchdog_thread.start()

                # Wait for child process to exit
                try:
                    exit_code = self.child_proc.wait()
                except KeyboardInterrupt:
                    print(f"\n{YELLOW}[agy-multi] 接收到用户中断 (Ctrl+C)，正在退出...{RESET}")
                    if self.child_proc:
                        try:
                            self._interrupt_child()
                            self.child_proc.wait(timeout=3)
                        except Exception:
                            self.child_proc.kill()
                    restore_terminal()
                    return 130
                finally:
                    self._stop_watchdog.set()
                    restore_terminal()

                # Detect user interruption from exit code (Windows 0xC000013A, Unix SIGINT 130, SIGTERM 143).
                # Never mistake SessionRunner's own relay-initiated interrupt (_relay_requested=True) for user Ctrl+C!
                is_user_interrupt = (not self._relay_requested) and (exit_code in (
                    130,
                    3221225786,   # 0xC000013A (STATUS_CONTROL_C_EXIT)
                    -1073741510,  # 0xC000013A signed 32-bit int
                    143,          # SIGTERM
                    getattr(signal, "SIGINT", 2),
                    -(getattr(signal, "SIGINT", 2)),
                    -(getattr(signal, "SIGTERM", 15)),
                ))
                if is_user_interrupt:
                    print(f"\n{YELLOW}[agy-multi] 接收到用户中断，会话已安全退出。{RESET}")
                    restore_terminal()
                    return 130

                # Print clean notice after terminal mode is restored
                if self._relay_requested and self._relay_notice:
                    print(f"\n{YELLOW}[agy-multi] ⚠️ {self._relay_notice}{RESET}")
                    if self._next_profile:
                        print(f"{CYAN}[agy-multi] 🔄 正在温和存盘并准备接力至空闲账号 [{self._next_profile['name']}]...{RESET}", flush=True)
                    else:
                        print(f"{CYAN}[agy-multi] 🛑 为保护保底额度，正在温和暂停任务并安全保留现场...{RESET}", flush=True)

                # Case A: Normal clean exit without relay request
                if not self._relay_requested:
                    if exit_code == 0:
                        restore_terminal()
                        return 0
                    else:
                        # Non-zero exit: check if caused by quota exhaustion (429)
                        try:
                            usage = get_profile_usage(curr_profile, min_buffer_pct=0.0)
                            oq = usage.get("official_quota", {})
                            gemini_q = oq.get("groups", {}).get("gemini", {}).get("buckets", {})
                            g_5h = gemini_q.get("gemini-5h")
                            if g_5h and g_5h.get("remainingFraction", 1.0) == 0:
                                print(f"\n{RED}[agy-multi] 账号 [{curr_profile['name']}] 5H 配额已完全耗尽 (0%){RESET}")
                                target = self.manager.get_best_relay_target(curr_profile["name"], require_idle=True)
                                if target:
                                    self._relay_requested = True
                                    self._next_profile = target
                        except Exception:
                            pass

                    if not self._relay_requested:
                        restore_terminal()
                        return exit_code

            # Case C: Relay requested but no target available yet (Pause & Wait for idle account or reset)
            if self._relay_requested and not self._next_profile:
                # Prefer live child FD conversation over stale initial --conversation CLI arg
                target_cid = (
                    getattr(self, "_external_relay_cid", None)
                    or self._last_child_cid
                    or self._extract_conversation_id(current_args)
                )
                if target_cid:
                    resolved = self.manager.resolve_root_conversation(curr_profile["name"], target_cid)
                    if resolved["is_subagent"]:
                        target_cid = resolved["id"] if (resolved["id"] and resolved["root_db_exists"]) else None
                if not target_cid:
                    recent = self.manager.get_most_recent_conversation(
                        curr_profile["name"], workspace_path=self._cwd
                    )
                    target_cid = recent["id"] if recent else None
                self._sync_supervisor_registration(curr_profile, target_cid)
                wait_start_ts = time.time()

                def _sleep_with_sentinel(seconds: float) -> bool:
                    remaining = float(seconds)
                    while remaining > 0:
                        if self._check_relay_sentinel() or self._next_profile is not None:
                            return True
                        step = min(0.25, remaining)
                        time.sleep(step)
                        remaining -= step
                    return bool(self._check_relay_sentinel() or self._next_profile is not None)

                earliest = self.manager.get_earliest_cooldown_reset()
                if earliest:
                    rem_secs = earliest["remaining_seconds"]
                    hours = rem_secs // 3600
                    mins = (rem_secs % 3600) // 60
                    secs = rem_secs % 60
                    exact_str = datetime.fromtimestamp(earliest["reset_ts"]).strftime("%H:%M:%S")

                    print(f"\n{YELLOW}==================================================================={RESET}")
                    print(f"{YELLOW}⏳ 最早解冻账号: [{earliest['name']}] (ID: {earliest['id']}){RESET}")
                    print(f"{YELLOW}   - 预计释放时间: {exact_str} (剩余约 {hours}小时{mins}分{secs}秒){RESET}")
                    print(f"{CYAN}💤 任务已挂起等待，若有其他账号空闲或配额刷新将自动唤醒接管...{RESET}")
                    print(f"{CYAN}   (可随时按 Ctrl+C 安全退出){RESET}")
                    print(f"{YELLOW}==================================================================={RESET}\n", flush=True)

                    try:
                        # Sleep until reset with periodic check for external dispatch or newly idle accounts
                        while rem_secs > 0:
                            sleep_chunk = min(5, rem_secs)
                            if _sleep_with_sentinel(sleep_chunk):
                                break
                            rem_secs -= sleep_chunk

                            # 1. Check if the conversation has already been taken over elsewhere
                            if target_cid:
                                running_info = find_process_running_conversation(
                                    target_cid,
                                    exclude_pids=[self.child_proc.pid] if self.child_proc else []
                                )
                                if running_info:
                                    print(f"\n{CYAN}[agy-multi] ℹ️ 检测到会话 [{target_cid[:8]}...] 已在其他终端/进程 (PID: {running_info['pid']}) 中被接管运行。{RESET}")
                                    print(f"{GREEN}[agy-multi] 本等待进程安全退出，避免后续额度恢复产生并发冲突。{RESET}\n", flush=True)
                                    return 0

                                relay_info = self.manager.get_last_relay_info(target_cid)
                                if relay_info and relay_info.get("timestamp", 0) > wait_start_ts:
                                    if relay_info.get("from_profile") == curr_profile["name"]:
                                        to_p = relay_info.get("to_profile", "其他账号")
                                        print(f"\n{CYAN}[agy-multi] ℹ️ 检测到会话 [{target_cid[:8]}...] 已被接管迁移至账号 [{to_p}]。{RESET}")
                                        print(f"{GREEN}[agy-multi] 本等待进程安全退出，避免后续额度恢复产生并发冲突。{RESET}\n", flush=True)
                                        return 0

                            # 2. Check if another account became idle with quota (if auto_relay enabled)
                            if self.auto_relay:
                                alt = self.manager.get_best_relay_target(
                                    curr_profile["name"],
                                    min_buffer_pct=self.min_buffer_pct,
                                    require_idle=True
                                )
                                if alt:
                                    print(f"\n{GREEN}[agy-multi] 🔔 检测到账号 [{alt['name']}] 已空闲且配额充裕，自动唤醒接管！{RESET}\n", flush=True)
                                    self._next_profile = alt
                                    break
                        else:
                            # Countdown reached 0: final check before wake up
                            if target_cid:
                                running_info = find_process_running_conversation(
                                    target_cid,
                                    exclude_pids=[self.child_proc.pid] if self.child_proc else []
                                )
                                if running_info:
                                    print(f"\n{CYAN}[agy-multi] ℹ️ 检测到会话 [{target_cid[:8]}...] 已在其他终端/进程 (PID: {running_info['pid']}) 中被接管运行。{RESET}")
                                    print(f"{GREEN}[agy-multi] 本等待进程安全退出，取消恢复启动。{RESET}\n", flush=True)
                                    return 0

                            print(f"\n{GREEN}[agy-multi] 🔔 账号 [{earliest['name']}] 配额已释放，自动唤醒启动！{RESET}\n", flush=True)
                            self._next_profile = self.manager.find_profile(earliest["name"])
                    except KeyboardInterrupt:
                        print(f"\n{YELLOW}[agy-multi] 用户取消等待。{RESET}")
                        restore_terminal()
                        return 0
                else:
                    print(f"\n{YELLOW}[agy-multi] 当前无可用账号且暂无刷新时间，正在等待其他账号释放空闲...{RESET}")
                    print(f"{CYAN}   (可随时按 Ctrl+C 安全退出){RESET}\n", flush=True)
                    try:
                        while True:
                            if _sleep_with_sentinel(5):
                                break
                            # 1. Check if the conversation has already been taken over elsewhere
                            if target_cid:
                                running_info = find_process_running_conversation(
                                    target_cid,
                                    exclude_pids=[self.child_proc.pid] if self.child_proc else []
                                )
                                if running_info:
                                    print(f"\n{CYAN}[agy-multi] ℹ️ 检测到会话 [{target_cid[:8]}...] 已在其他终端/进程 (PID: {running_info['pid']}) 中被接管运行。{RESET}")
                                    print(f"{GREEN}[agy-multi] 本等待进程安全退出，避免后续额度恢复产生并发冲突。{RESET}\n", flush=True)
                                    restore_terminal()
                                    return 0

                                relay_info = self.manager.get_last_relay_info(target_cid)
                                if relay_info and relay_info.get("timestamp", 0) > wait_start_ts:
                                    if relay_info.get("from_profile") == curr_profile["name"]:
                                        to_p = relay_info.get("to_profile", "其他账号")
                                        print(f"\n{CYAN}[agy-multi] ℹ️ 检测到会话 [{target_cid[:8]}...] 已被接管迁移至账号 [{to_p}]。{RESET}")
                                        print(f"{GREEN}[agy-multi] 本等待进程安全退出，避免后续额度恢复产生并发冲突。{RESET}\n", flush=True)
                                        restore_terminal()
                                        return 0

                            # 2. Check if another account became idle with quota (if auto_relay enabled)
                            if self.auto_relay:
                                alt = self.manager.get_best_relay_target(
                                    curr_profile["name"],
                                    min_buffer_pct=self.min_buffer_pct,
                                    require_idle=True
                                )
                                if alt:
                                    print(f"\n{GREEN}[agy-multi] 🔔 检测到账号 [{alt['name']}] 已空闲且配额充裕，自动唤醒接管！{RESET}\n", flush=True)
                                    self._next_profile = alt
                                    break
                    except KeyboardInterrupt:
                        print(f"\n{YELLOW}[agy-multi] 用户取消等待。{RESET}")
                        restore_terminal()
                        return 0

            # Case B: Relay requested to a target profile (migrates conversation if needed)
            if self._relay_requested and self._next_profile:
                target_p = self._next_profile
                self._relay_requested = False

                if target_p["name"] != curr_profile["name"]:
                    # Determine conversation ID to relay:
                    # 1. Explicit external dispatch cid
                    # 2. Live open FD cid from child_proc (overrides stale initial --conversation arg after TUI /new)
                    # 3. Initial --conversation arg
                    # 4. Workspace-strict most recent conversation for self._cwd
                    cid = (
                        getattr(self, "_external_relay_cid", None)
                        or self._last_child_cid
                        or self._extract_conversation_id(current_args)
                    )
                    if not cid:
                        recent = self.manager.get_most_recent_conversation(
                            curr_profile["name"], workspace_path=self._cwd
                        )
                        cid = recent["id"] if recent else None

                    if cid:
                        try:
                            res = self.manager.relay_conversation(
                                curr_profile["name"],
                                target_p["name"],
                                cid,
                                sync_brain=True
                            )
                            cid = res["conversation_id"]
                            if res.get("resolved_from_subagent"):
                                print(
                                    f"\n{YELLOW}[agy-multi] ℹ️ 检测到子代理会话 [{res['resolved_from_subagent'][:8]}...]，"
                                    f"已自动解析为主会话 [{cid[:8]}...] 进行接力。{RESET}"
                                )
                            print(f"\n{GREEN}[agy-multi] ✅ 会话已成功迁移至账号 [{target_p['name']}] (ID: {target_p['id']}){RESET}")
                            print(f"{CYAN}[agy-multi] ⚡ 正在无缝接续会话 [{cid[:8]}...] 继续工作...{RESET}\n", flush=True)

                            # Update args to continue the same conversation and auto-resume execution
                            clean_args = []
                            skip_flag = False
                            for a in current_args:
                                if skip_flag:
                                    skip_flag = False
                                    continue
                                if a in ("--conversation", "-c", "-i", "--prompt-interactive", "-p", "--print", "--prompt"):
                                    skip_flag = True
                                    continue
                                if a.startswith(("--conversation=", "--prompt-interactive=", "--prompt=", "--print=")):
                                    continue
                                clean_args.append(a)

                            relay_prompt = (
                                f"【系统接力就绪】会话已由系统平滑接力至账号 [{target_p['name']}] (ID: {target_p['id']})。"
                                f"请检查上一棒执行状态并自动继续推进完成当前任务。"
                            )
                            current_args = ["--conversation", cid, "-i", relay_prompt] + clean_args
                        except Exception as e:
                            print(f"{RED}[agy-multi] 接力迁移失败: {e}{RESET}")
                            return 1
                    else:
                        print(f"{YELLOW}[agy-multi] 未找到可迁移的历史会话，切换至新账号启动。{RESET}")

                curr_profile = target_p
                self._external_relay_target = None
                self._external_relay_cid = None
                self._last_child_cid = None
                time.sleep(1.0)
                continue


