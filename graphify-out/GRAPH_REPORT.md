# Graph Report - gemini-switch  (2026-12-08)

## Corpus Check
- 26 files · ~103,392 words
- Verdict: corpus is large enough that graph structure adds value.

## Summary
- 657 nodes · 1489 edges · 30 communities (24 shown, 6 thin omitted)
- Extraction: 97% EXTRACTED · 3% INFERRED · 0% AMBIGUOUS · INFERRED: 43 edges (avg confidence: 0.51)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `a5345139`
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
- profile_on_dashboard
- 产品需求与架构设计文档 (PRD)
- manager.py
- test_windows.py
- test_creds.py
- set_terminal_pane_title
- utils.py
- 项目协作约定
- test_principal_hardening.py
- is_process_alive
- HANDOFF
- Security Policy
- Contributing to agy-multi
- __init__.py
- install.sh
- agy-multi
- _format_profile_shortcuts
- test_claude_and_gemini_5h_disabled_when_weekly_depleted
- test_find_agy_binary_prefers_exe
- test_build_profile_env

## God Nodes (most connected - your core abstractions)
1. `ProfileManager` - 134 edges
2. `UsageDashboardHandler` - 43 edges
3. `get_profile_usage()` - 28 edges
4. `main()` - 26 edges
5. `format_terminal_title()` - 23 edges
6. `SessionRunner` - 21 edges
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

## Communities (30 total, 6 thin omitted)

### Community 0 - "ProfileManager"
Cohesion: 0.06
Nodes (34): _get_registry_thread_lock(), ProfileManager, Any, Path, Retrieves the most recently active top-level (non-subagent) conversation in the…, Finds the currently running or most recently active profile., Intelligently finds the best target profile to relay a conversation to: 1. Must…, Finds the profile that will reset its 5H quota earliest in the future. Returns… (+26 more)

### Community 1 - "cli.py"
Cohesion: 0.25
Nodes (21): cmd_add(), cmd_clone(), cmd_config(), cmd_edit(), cmd_inherit(), cmd_init(), cmd_install_helpers(), cmd_list() (+13 more)

### Community 2 - "UsageDashboardHandler"
Cohesion: 0.06
Nodes (33): Any, Hostnames trusted for Origin/Host: localhost, loopback IPs, Tailscale CGNAT…, Hostnames trusted for incoming Host header (DNS-rebinding guard): All trusted…, DNS-rebinding guard: without a token, Host must be an IP literal, trusted name,…, CSRF guard: JSON content-type forces a CORS preflight; Origin (if sent) must be…, Redact token query parameter before writing any request path to logs., GET/HTML also require auth when non-loopback or a server token is configured., _sanitize_path_for_log() (+25 more)

### Community 3 - "agy-multi"
Cohesion: 0.04
Nodes (45): 1. Install & initialize, 2. Launch with auto-watchdog, 3. Watch your quotas, 4. 24/7 Background token refresh & credential keeper (`agy-multi creds`), agy-multi, Configuration and safe local use, Dashboard, Developer onboarding (+37 more)

### Community 4 - "Changelog"
Cohesion: 0.04
Nodes (44): [1.0.0] - 2026-09-20, [1.1.0] - 2026-09-21, [1.1.1] - 2026-09-21, [1.2.0] - 2026-09-23, [1.3.0] - 2026-09-24, [1.4.0] - 2026-09-25, [1.5.0] - 2026-09-25, [1.5.1] - 2026-09-25 (+36 more)

### Community 5 - "test_runner.py"
Cohesion: 0.07
Nodes (32): Any, Cross-platform gentle interrupt or termination of child_proc., Checks for external relay Sentinel IPC file (relay_cmd_{pid}.json)., Handles external relay dispatch from Web Dashboard or IPC., Extracts --conversation <cid> or -c <cid> from args if present., Background loop monitoring 5H quota and intervening when buffer is breached., Supervises an active agy CLI process, watching for 5H quota exhaustion or…, Inspects open conversation DB fds of child_proc (Linux /proc) and resolves to… (+24 more)

### Community 6 - "test_usage.py"
Cohesion: 0.08
Nodes (25): normalize_model_family(), Normalize model string into canonical model family display names: 'Gemini 4…, Unit tests for agy_multi.usage module., Verify one-click email masking button, JS syntax, and maskEmailStr redaction…, Verify cmd_usage omits 'Argon Wk Rem' when no account has a separate argon…, 0.37% weekly still displays as 0% and must not be labeled available., Repository must not ship built-in OAuth client id/secret material., Expired token + missing OAuth env → clear failure, no crash. (+17 more)

### Community 7 - "usage.py"
Cohesion: 0.06
Nodes (69): cmd_peer(), Manage remote peers for cross-host usage aggregation (active pull + disk cache)., agy_multi.server Lightweight HTTP server for real-time usage dashboard and JSON…, _add_stats_bucket(), _build_peer_view(), collect_host_usage_export(), _db_file_signature(), _empty_stats_bucket() (+61 more)

### Community 8 - "test_manager.py"
Cohesion: 0.08
Nodes (35): evaluate_token_expiry(), format_terminal_title(), inherit_profile_config(), inspect_token_file(), parse_jwt_payload(), Formats terminal pane/tab titles as '<project> · agy: <profile>…, Extracts payload claims from JWT without signature verification (for display…, Evaluates token expiry timestamp or ISO string without external libraries.… (+27 more)

### Community 9 - "test_audit_fixes.py"
Cohesion: 0.11
Nodes (29): start_server(), detect_project_name(), Path, Returns the current project directory basename for terminal titles, or '' for…, Safely and atomically writes binary data ensuring strict permissions (default…, Safely writes text to file ensuring strict permissions (default 0o600) without…, Safely writes json data to file ensuring strict permissions (default 0o600)…, secure_write_bytes() (+21 more)

### Community 10 - "profile_on_dashboard"
Cohesion: 0.29
Nodes (7): normalize_subscription_tier(), profile_on_dashboard(), Whether this profile's quota belongs on the dashboard. An explicit…, Map a loadCodeAssist tier id or display name to FREE, PRO, or ULTRA., Read paidTier, then currentTier, then the default allowed tier. A real response…, subscription_from_load_code_assist(), test_subscription_tier_and_dashboard_visibility()

### Community 11 - "产品需求与架构设计文档 (PRD)"
Cohesion: 0.10
Nodes (20): 1.1 研发背景, 1.2 产品定位, 1.3 适用范围与边界 (Scope & Non-Goals), 1. 文档概述与产品定位, 2.1 隔离架构原理, 2.2 核心技术机制, 2. 系统总体架构与隔离设计, 3.1 数据逆向工程与采集方案 (+12 more)

### Community 12 - "manager.py"
Cohesion: 0.15
Nodes (19): agy_multi.manager ProfileManager handles lifecycle, authentication status, and…, agy_multi.runner Intelligent session runner with quota-buffer watchdog,…, Main execution loop for supervising and relaying sessions., bucket_is_depleted(), get_profile_usage(), True when a bucket is disabled or its remaining percent is below threshold_pct.…, Extracts usage statistics for a single profile including calendar heatmap and…, build_profile_env() (+11 more)

### Community 13 - "test_windows.py"
Cohesion: 0.12
Nodes (19): cmd_wt(), Launches or splits a session in Windows Terminal (wt.exe) or Orca client., launch_windows_terminal(), Launches or splits a pane in Windows Terminal (wt.exe). Supports: - Native…, Dedicated unit tests for Windows platform support in agy-multi. Covers: - Safe…, Verifies file_lock prevents concurrent access with timeout., Verifies Windows Terminal argument formatting for split panes and tabs., Verifies cmd_install_helpers writes .cmd batch files on Windows. (+11 more)

### Community 14 - "test_creds.py"
Cohesion: 0.22
Nodes (16): cmd_creds(), extract_credentials_from_binary(), Inspects installed Antigravity CLI binary to extract built-in Google OAuth…, detect_real_home(), load_env_config(), Detect real user HOME even when running inside a .gemini-profiles or .agy-…, Loads key=value pairs from ~/.config/agy-multi/env into os.environ if not…, _make_dummy_cid() (+8 more)

### Community 15 - "set_terminal_pane_title"
Cohesion: 0.17
Nodes (13): cmd_use(), Explicitly sets the current terminal pane & tab title to represent a specific…, is_orca_terminal(), Sets terminal pane / window title across multiple multiplexers and standard…, Detects whether running inside Orca terminal client., set_terminal_pane_title(), test_cmd_use_and_login_pane_title(), Verifies set_terminal_pane_title executes safely without mutating host… (+5 more)

### Community 16 - "utils.py"
Cohesion: 0.15
Nodes (15): create_cross_platform_link(), find_orca_binary(), is_link_or_junction(), launch_orca_terminal(), agy_multi.utils Utility functions for token inspection, symlink…, Launches or splits a pane in Orca client (orca.exe terminal split / create)., Checks whether a filesystem path is a symlink or an NTFS directory junction., Creates a directory junction or symlink with graceful copy fallback. On… (+7 more)

### Community 17 - "项目协作约定"
Cohesion: 0.17
Nodes (11): Changelog 规范, CI / 发布流程, Dashboard 服务运维约定, 分支策略, 协作规则, 工作区洁净, 敏感信息与不入库规则, 最小正确改动 (+3 more)

### Community 18 - "test_principal_hardening.py"
Cohesion: 0.15
Nodes (21): decode_varint(), extract_model_resolver(), parse_step_metadata(), Extract model mappings from gen_metadata and return a callable…, Parses protobuf metadata blob from the steps table in conversation db., Connection, _ld(), Principal-Engineer hardening tests: - 5 sneakiest production miscalculation… (+13 more)

### Community 19 - "is_process_alive"
Cohesion: 0.17
Nodes (11): Dispatches an in-place relay command to an active SessionRunner supervisor via…, get_profile_active_pids(), interrupt_process(), is_process_alive(), Safely checks whether a process is running without terminating it. CRITICAL…, Cross-platform gentle interrupt or termination for a process., Finds all running agy processes whose HOME is set to profile_dir., Verifies is_process_alive operates safely on Windows without terminating target. (+3 more)

### Community 20 - "HANDOFF"
Cohesion: 0.25
Nodes (7): HANDOFF, 下一步, 安装、构建与测试入口 / 验收环境, 已完成与验证结果, 文件清单与结构, 既有部署（历史状态，仅 ops 按需核验）, 未完成、待合并、风险

### Community 21 - "Security Policy"
Cohesion: 0.33
Nodes (5): Credential rotation after history exposure, Reporting a Vulnerability, Security Architecture & Design, Security Policy, Supported Versions

### Community 22 - "Contributing to agy-multi"
Cohesion: 0.40
Nodes (4): Code of Conduct, Contributing to agy-multi, Development Setup, Pull Request Guidelines

### Community 26 - "_format_profile_shortcuts"
Cohesion: 0.67
Nodes (4): _format_profile_shortcuts(), _iter_profile_shortcut_suffixes(), Any, Return deduplicated, safe shortcut suffixes (ID and name) for a profile.

## Knowledge Gaps
- **99 isolated node(s):** `install.sh script`, `agy-multi`, `协作规则`, `敏感信息与不入库规则`, `最小正确改动` (+94 more)
  These have ≤1 connection - possible missing edges or undocumented components.
- **6 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `ProfileManager` connect `ProfileManager` to `cli.py`, `UsageDashboardHandler`, `test_runner.py`, `test_usage.py`, `usage.py`, `test_manager.py`, `test_audit_fixes.py`, `manager.py`, `test_windows.py`, `test_creds.py`, `set_terminal_pane_title`, `test_principal_hardening.py`, `is_process_alive`?**
  _High betweenness centrality (0.279) - this node is a cross-community bridge._
- **Why does `UsageDashboardHandler` connect `UsageDashboardHandler` to `test_audit_fixes.py`, `test_principal_hardening.py`, `usage.py`?**
  _High betweenness centrality (0.063) - this node is a cross-community bridge._
- **Why does `SessionRunner` connect `test_runner.py` to `ProfileManager`, `cli.py`, `manager.py`, `test_windows.py`?**
  _High betweenness centrality (0.027) - this node is a cross-community bridge._
- **Are the 25 inferred relationships involving `ProfileManager` (e.g. with `cmd_add()` and `cmd_clone()`) actually correct?**
  _`ProfileManager` has 25 INFERRED edges - model-reasoned connections that need verification._
- **Are the 14 inferred relationships involving `UsageDashboardHandler` (e.g. with `_handler()` and `test_cookie_httponly_and_redirect_strip_query_token()`) actually correct?**
  _`UsageDashboardHandler` has 14 INFERRED edges - model-reasoned connections that need verification._
- **What connects `install.sh script`, `agy-multi`, `协作规则` to the rest of the system?**
  _99 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `ProfileManager` be split into smaller, more focused modules?**
  _Cohesion score 0.06347340581839553 - nodes in this community are weakly interconnected._