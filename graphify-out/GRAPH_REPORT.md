# Graph Report - gemini-switch  (2026-12-09)

## Corpus Check
- 26 files · ~108,527 words
- Verdict: corpus is large enough that graph structure adds value.

## Summary
- 688 nodes · 1616 edges · 29 communities (26 shown, 3 thin omitted)
- Extraction: 97% EXTRACTED · 3% INFERRED · 0% AMBIGUOUS · INFERRED: 44 edges (avg confidence: 0.51)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `5a357775`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- ProfileManager
- cli.py
- UsageDashboardHandler
- agy-multi
- Changelog
- test_runner.py
- test_usage.py
- usage.py
- test_manager.py
- test_audit_fixes.py
- 产品需求与架构设计文档 (PRD)
- ._run_loop
- file_lock
- test_remote_peers.py
- manager.py
- test_windows.py
- 项目协作约定
- test_principal_hardening.py
- is_process_alive
- HANDOFF
- Security Policy
- Contributing to agy-multi
- __init__.py
- install.sh
- agy-multi
- fetch_official_quota
- get_profile_usage
- Path
- render_html_dashboard

## God Nodes (most connected - your core abstractions)
1. `ProfileManager` - 148 edges
2. `UsageDashboardHandler` - 43 edges
3. `get_profile_usage()` - 28 edges
4. `main()` - 27 edges
5. `SessionRunner` - 24 edges
6. `format_terminal_title()` - 23 edges
7. `fetch_official_quota()` - 21 edges
8. `set_terminal_pane_title()` - 21 edges
9. `get_all_usage()` - 20 edges
10. `render_html_dashboard()` - 18 edges

## Surprising Connections (you probably didn't know these)
- `test_cookie_httponly_and_redirect_strip_query_token()` --uses--> `UsageDashboardHandler`  [INFERRED]
  tests/test_audit_fixes.py → agy_multi/server.py
- `test_read_json_body_malformed_and_size_limit()` --uses--> `UsageDashboardHandler`  [INFERRED]
  tests/test_audit_fixes.py → agy_multi/server.py
- `test_tailnet_suffix_opt_in()` --uses--> `UsageDashboardHandler`  [INFERRED]
  tests/test_audit_fixes.py → agy_multi/server.py
- `test_relay_rejects_bad_conversation_id()` --uses--> `ProfileManager`  [INFERRED]
  tests/test_audit_fixes.py → agy_multi/manager.py
- `test_conversation_relay()` --calls--> `ProfileManager`  [EXTRACTED]
  tests/test_manager.py → agy_multi/manager.py

## Import Cycles
- None detected.

## Communities (29 total, 3 thin omitted)

### Community 0 - "ProfileManager"
Cohesion: 0.06
Nodes (37): _get_registry_thread_lock(), ProfileManager, Any, Path, Serialize registry read-modify-write across both threads and OS processes., Resolves a conversation_id to its top-level (non-subagent) root conversation…, Retrieves the most recently active top-level (non-subagent) conversation in the…, Finds the currently running or most recently active profile, scoped to current… (+29 more)

### Community 1 - "cli.py"
Cohesion: 0.09
Nodes (53): cmd_add(), cmd_clone(), cmd_config(), cmd_creds(), cmd_edit(), cmd_inherit(), cmd_init(), cmd_install_helpers() (+45 more)

### Community 2 - "UsageDashboardHandler"
Cohesion: 0.06
Nodes (33): Any, Hostnames trusted for Origin/Host: localhost, loopback IPs, Tailscale CGNAT…, Hostnames trusted for incoming Host header (DNS-rebinding guard): All trusted…, DNS-rebinding guard: without a token, Host must be an IP literal, trusted name,…, CSRF guard: JSON content-type forces a CORS preflight; Origin (if sent) must be…, Redact token query parameter before writing any request path to logs., GET/HTML also require auth when non-loopback or a server token is configured., _sanitize_path_for_log() (+25 more)

### Community 3 - "agy-multi"
Cohesion: 0.04
Nodes (45): 1. Install & initialize, 2. Launch with auto-watchdog, 3. Watch your quotas, 4. 24/7 Background token refresh & credential keeper (`agy-multi creds`), agy-multi, Configuration and safe local use, Dashboard, Developer onboarding (+37 more)

### Community 4 - "Changelog"
Cohesion: 0.04
Nodes (45): [1.0.0] - 2026-09-20, [1.1.0] - 2026-09-21, [1.1.1] - 2026-09-21, [1.2.0] - 2026-09-23, [1.3.0] - 2026-09-24, [1.4.0] - 2026-09-25, [1.5.0] - 2026-09-25, [1.5.1] - 2026-09-25 (+37 more)

### Community 5 - "test_runner.py"
Cohesion: 0.07
Nodes (40): Any, Inspects open conversation DB fds of child_proc (Linux /proc) and resolves to…, Cross-platform gentle interrupt or termination of child_proc., Checks for external relay Sentinel IPC file (relay_cmd_{pid}.json)., Handles external relay dispatch from Web Dashboard or IPC., Background loop monitoring 5H quota and intervening when buffer is breached., Supervises an active agy CLI process, watching for 5H quota exhaustion or…, Persists live supervisor state (conversation_id, cwd, child_pid, pane_info) and… (+32 more)

### Community 6 - "test_usage.py"
Cohesion: 0.11
Nodes (24): decode_varint(), extract_model_resolver(), normalize_model_family(), normalize_subscription_tier(), parse_step_metadata(), profile_on_dashboard(), Whether this profile's quota belongs on the dashboard. An explicit…, Map a loadCodeAssist tier id or display name to FREE, PRO, or ULTRA. (+16 more)

### Community 7 - "usage.py"
Cohesion: 0.16
Nodes (31): cmd_peer(), Manage remote peers for cross-host usage aggregation (active pull + disk cache)., _add_stats_bucket(), _build_peer_view(), collect_host_usage_export(), _db_file_signature(), _empty_stats_bucket(), _extract_project_from_workspace_uris() (+23 more)

### Community 8 - "test_manager.py"
Cohesion: 0.10
Nodes (30): evaluate_token_expiry(), format_terminal_title(), inspect_token_file(), parse_jwt_payload(), Any, Formats terminal pane/tab titles as '<project> · agy: <profile>…, Extracts payload claims from JWT without signature verification (for display…, Evaluates token expiry timestamp or ISO string without external libraries.… (+22 more)

### Community 9 - "test_audit_fixes.py"
Cohesion: 0.12
Nodes (25): Safely and atomically writes binary data ensuring strict permissions (default…, Safely writes text to file ensuring strict permissions (default 0o600) without…, Safely writes json data to file ensuring strict permissions (default 0o600)…, secure_write_bytes(), secure_write_json(), secure_write_text(), parametrize, _handler() (+17 more)

### Community 11 - "产品需求与架构设计文档 (PRD)"
Cohesion: 0.10
Nodes (20): 1.1 研发背景, 1.2 产品定位, 1.3 适用范围与边界 (Scope & Non-Goals), 1. 文档概述与产品定位, 2.1 隔离架构原理, 2.2 核心技术机制, 2. 系统总体架构与隔离设计, 3.1 数据逆向工程与采集方案 (+12 more)

### Community 12 - "._run_loop"
Cohesion: 0.12
Nodes (15): Starts agy in interactive login mode for the specified profile., Extracts --conversation <cid> or -c <cid> from args if present., Main execution loop for supervising and relaying sessions., build_profile_env(), find_agy_binary(), Restores terminal to normal cooked mode, shows cursor, and exits alternate…, Finds the real agy binary executable path, preferring .exe over .cmd on…, Constructs the fully isolated runtime environment for a profile across all… (+7 more)

### Community 13 - "file_lock"
Cohesion: 0.50
Nodes (4): file_lock(), Cross-platform advisory file lock (fcntl on Unix, msvcrt on Windows)., Verifies file_lock prevents concurrent access with timeout., test_file_lock_concurrency()

### Community 14 - "test_remote_peers.py"
Cohesion: 0.16
Nodes (20): _create_convo_db(), _encode_len_delim(), _encode_varint(), _encode_varint_field(), _make_gen_metadata(), _make_step_metadata(), Path, Tests for cross-host usage export, active pull aggregation, disk caching, and… (+12 more)

### Community 15 - "manager.py"
Cohesion: 0.19
Nodes (16): agy_multi.manager ProfileManager handles lifecycle, authentication status, and…, agy_multi.runner Intelligent session runner with quota-buffer watchdog,…, extract_cid_from_args(), find_orca_binary(), find_process_running_conversation(), inspect_agy_process_conversations(), agy_multi.utils Utility functions for token inspection, symlink…, Finds the Orca CLI binary executable path. (+8 more)

### Community 16 - "test_windows.py"
Cohesion: 0.11
Nodes (23): cmd_wt(), Launches or splits a session in Windows Terminal (wt.exe) or Orca client., is_orca_terminal(), launch_orca_terminal(), launch_windows_terminal(), Detects whether running inside Orca terminal client., Launches or splits a pane in Orca client (orca.exe terminal split / create)., Launches or splits a pane in Windows Terminal (wt.exe). Supports: - Native… (+15 more)

### Community 17 - "项目协作约定"
Cohesion: 0.17
Nodes (11): Changelog 规范, CI / 发布流程, Dashboard 服务运维约定, 分支策略, 协作规则, 工作区洁净, 敏感信息与不入库规则, 最小正确改动 (+3 more)

### Community 18 - "test_principal_hardening.py"
Cohesion: 0.33
Nodes (10): _ld(), Principal-Engineer hardening tests: - 5 sneakiest production miscalculation…, test_concurrent_registry_mutations_zero_lost_updates(), test_corner1_protobuf_fixed_wire_types_and_corrupt_varint_flood(), test_corner2_ms_and_overflow_timestamps_safe_in_scan(), test_corner4_update_config_rejects_bool_nan_null_and_bad_strings(), test_corner5_bisect_model_resolver_accuracy_and_speed(), test_corrupted_registry_refuses_silent_overwrite() (+2 more)

### Community 19 - "is_process_alive"
Cohesion: 0.20
Nodes (10): get_profile_active_pids(), interrupt_process(), is_process_alive(), Safely checks whether a process is running without terminating it. CRITICAL…, Cross-platform gentle interrupt or termination for a process., Finds all running agy processes whose HOME is set to profile_dir., Verifies is_process_alive operates safely on Windows without terminating target., Verifies get_profile_active_pids detects active sessions via… (+2 more)

### Community 20 - "HANDOFF"
Cohesion: 0.25
Nodes (7): HANDOFF, 下一步, 安装、构建与测试入口 / 验收环境, 已完成与验证结果, 文件清单与结构, 既有部署（历史状态，仅 ops 按需核验）, 未完成、待合并、风险

### Community 21 - "Security Policy"
Cohesion: 0.33
Nodes (5): Credential rotation after history exposure, Reporting a Vulnerability, Security Architecture & Design, Security Policy, Supported Versions

### Community 22 - "Contributing to agy-multi"
Cohesion: 0.40
Nodes (4): Code of Conduct, Contributing to agy-multi, Development Setup, Pull Request Guidelines

### Community 26 - "fetch_official_quota"
Cohesion: 0.12
Nodes (17): fetch_official_quota(), fetch_subscription(), get_next_monday_utc(), get_oauth_client_credentials(), Subscription tier from loadCodeAssist. Failure leaves the tier unknown., Read OAuth client credentials from environment only (no built-in secrets).…, Calculates the UNIX timestamp for the next Monday at 00:00 UTC., Fetches real-time official model quota from Google Antigravity prediction… (+9 more)

### Community 27 - "get_profile_usage"
Cohesion: 0.18
Nodes (11): agy_multi.server Lightweight HTTP server for real-time usage dashboard and JSON…, bucket_is_depleted(), get_profile_usage(), True when a bucket is disabled or its remaining percent is below threshold_pct.…, Extracts usage statistics for a single profile including calendar heatmap and…, test_corner3_bucket_is_depleted_and_null_remaining_pct_guards(), 0.37% weekly still displays as 0% and must not be labeled available., Weekly quota depletion (< 1%) must trigger 5H disabled display in both HTML and… (+3 more)

### Community 28 - "Path"
Cohesion: 0.16
Nodes (17): create_cross_platform_link(), detect_project_name(), inherit_profile_config(), is_link_or_junction(), Path, Returns the current project directory basename for terminal titles, or '' for…, Checks whether a filesystem path is a symlink or an NTFS directory junction., Creates a directory junction or symlink with graceful copy fallback. On… (+9 more)

### Community 29 - "render_html_dashboard"
Cohesion: 0.13
Nodes (15): Renders a modern, responsive single-page HTML usage dashboard with calendar…, render_html_dashboard(), Verify that under g1-pro-tier: - An account with a dedicated 'Gemini 4 Argon'…, Verify one-click email masking button, JS syntax, and maskEmailStr redaction…, Verify Pro accounts on the merged 2-pool layout (Gemini 4…, Verify today's steps are bucketed per hour and rendered cleanly in the trend…, Verify that specific targeted models (Gemini 4 Argon, Gemini 3.8 Flash, Claude…, Verify that Ultra 20x (g1-ultra-tier) and Ultra 5x (g1-ultra-lite-tier)… (+7 more)

## Knowledge Gaps
- **100 isolated node(s):** `install.sh script`, `agy-multi`, `协作规则`, `敏感信息与不入库规则`, `最小正确改动` (+95 more)
  These have ≤1 connection - possible missing edges or undocumented components.
- **3 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `ProfileManager` connect `ProfileManager` to `cli.py`, `UsageDashboardHandler`, `test_runner.py`, `test_usage.py`, `usage.py`, `test_manager.py`, `test_audit_fixes.py`, `._run_loop`, `test_remote_peers.py`, `manager.py`, `test_windows.py`, `test_principal_hardening.py`, `get_profile_usage`?**
  _High betweenness centrality (0.294) - this node is a cross-community bridge._
- **Why does `UsageDashboardHandler` connect `UsageDashboardHandler` to `test_audit_fixes.py`, `test_principal_hardening.py`, `get_profile_usage`, `test_remote_peers.py`?**
  _High betweenness centrality (0.061) - this node is a cross-community bridge._
- **Why does `SessionRunner` connect `test_runner.py` to `ProfileManager`, `cli.py`, `._run_loop`, `manager.py`, `test_windows.py`?**
  _High betweenness centrality (0.028) - this node is a cross-community bridge._
- **Are the 26 inferred relationships involving `ProfileManager` (e.g. with `cmd_add()` and `cmd_clone()`) actually correct?**
  _`ProfileManager` has 26 INFERRED edges - model-reasoned connections that need verification._
- **Are the 14 inferred relationships involving `UsageDashboardHandler` (e.g. with `_handler()` and `test_cookie_httponly_and_redirect_strip_query_token()`) actually correct?**
  _`UsageDashboardHandler` has 14 INFERRED edges - model-reasoned connections that need verification._
- **What connects `install.sh script`, `agy-multi`, `协作规则` to the rest of the system?**
  _100 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `ProfileManager` be split into smaller, more focused modules?**
  _Cohesion score 0.06077606358111267 - nodes in this community are weakly interconnected._