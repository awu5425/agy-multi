# Graph Report - gemini-switch  (2026-12-12)

## Corpus Check
- 28 files · ~84,486 words
- Verdict: corpus is large enough that graph structure adds value.
- Unclassified: 3 file(s) not represented in the graph (top: (none) 2, .example 1)

## Summary
- 852 nodes · 2221 edges · 62 communities (48 shown, 14 thin omitted)
- Extraction: 86% EXTRACTED · 14% INFERRED · 0% AMBIGUOUS · INFERRED: 308 edges (avg confidence: 0.87)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `5505974f`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- ProfileManager
- cli.py
- test_server.py
- agy-multi
- Changelog
- test_runner.py
- test_usage.py
- json
- test_manager.py
- UsageDashboardHandler
- _fetch_official_quota_locked
- 产品需求与架构设计文档 (PRD)
- manager.py
- .get_active_profile_sessions
- test_remote_peers.py
- utils.py
- test_windows.py
- 项目协作约定
- test_principal_hardening.py
- SessionRunner
- HANDOFF
- Security Policy
- Contributing to agy-multi
- install.sh
- agy-multi
- test_pro_shared_gemini_pool_with_carbon_and_argon
- get_profile_usage
- sync_profile_environment
- test_ultra_20x_and_5x_shared_pool_and_tier_badges
- test_cli_quota_skips_redundant_models_and_caches_subscription
- test_gemini_weekly_quota_detection
- test_api_fallback_claude_55_never_synthesizes_fake_argon
- test_argon_dedicated_weekly_quota_bucket
- .add_profile
- test_pro_argon_vs_jio_without_argon
- test_today_hourly_aggregation_and_dashboard_rendering
- server.py
- Fixed
- parse_step_metadata
- Any
- set_terminal_pane_title
- usage.py
- .dispatch_relay_to_multiplexer
- agy-multi
- test_fetch_subscription_validation_required_and_429_circuit_break
- secure_write_text
- FAQ
- 常见问题 (FAQ)
- test_session_runner_skips_quota_polling_when_auto_relay_disabled
- test_argon_quota_extraction_and_weekly_exhaustion
- fetch_official_quota
- Quick Start (2 minutes)
- 快速上手 (2 分钟)
- mock_urlopen
- [1.1.0] - 2026-09-21
- [1.2.0] - 2026-09-23
- [1.6.0] - 2026-10-30
- [1.3.0] - 2026-09-24
- [1.4.0] - 2026-09-25
- test_inspect_agy_process_conversations_prioritizes_presence_lock
- [Unreleased]

## God Nodes (most connected - your core abstractions)
1. `ProfileManager` - 150 edges
2. `UsageDashboardHandler` - 43 edges
3. `SessionRunner` - 33 edges
4. `main()` - 30 edges
5. `get_profile_usage()` - 29 edges
6. `Fixed` - 27 edges
7. `format_terminal_title()` - 25 edges
8. `cmd_relay()` - 24 edges
9. `set_terminal_pane_title()` - 24 edges
10. `get_all_usage()` - 23 edges

## Surprising Connections (you probably didn't know these)
- `文件清单与结构` --references--> `main()`  [INFERRED]
  HANDOFF.md → agy_multi/cli.py
- `Added` --references--> `evaluate_token_expiry()`  [INFERRED]
  CHANGELOG.md → agy_multi/utils.py
- `已完成与验证结果` --references--> `restore_terminal()`  [INFERRED]
  HANDOFF.md → agy_multi/utils.py
- `Configuration and safe local use` --references--> `load_env_config()`  [INFERRED]
  README.md → agy_multi/utils.py
- `Fixed` --references--> `cmd_status()`  [INFERRED]
  CHANGELOG.md → agy_multi/cli.py

## Import Cycles
- None detected.

## Communities (62 total, 14 thin omitted)

### Community 0 - "ProfileManager"
Cohesion: 0.16
Nodes (3): ProfileManager, test_manager_config(), test_hidden_account_skipped_in_dashboard_totals()

### Community 1 - "cli.py"
Cohesion: 0.07
Nodes (43): cmd_add(), cmd_clone(), cmd_config(), cmd_creds(), cmd_edit(), cmd_inherit(), cmd_init(), cmd_install_helpers() (+35 more)

### Community 2 - "test_server.py"
Cohesion: 0.07
Nodes (11): non_loopback_style_server(), open_loopback_server(), test_cli_server_alias(), test_cmd_serve_daemon_status_stop(), test_get_open_on_loopback_without_token(), test_get_requires_auth_when_token_configured(), test_non_loopback_get_without_token_401(), test_server() (+3 more)

### Community 3 - "agy-multi"
Cohesion: 0.15
Nodes (13): agy-multi, Configuration and safe local use, Dashboard, Developer onboarding, Disclaimer & Terms of Service, How the relay works, Isolated Python and test tools, Legal & Compliance Notice (+5 more)

### Community 4 - "Changelog"
Cohesion: 0.12
Nodes (16): [1.0.0] - 2026-09-20, [1.1.1] - 2026-09-21, [1.5.0] - 2026-09-25, [1.5.1] - 2026-09-25, [1.5.2] - 2026-09-29, [1.5.3] - 2026-09-29, [1.5.4] - 2026-09-30, [1.5.5] - 2026-10-01 (+8 more)

### Community 5 - "test_runner.py"
Cohesion: 0.11
Nodes (14): _create_convo_db(), _init_summaries_db(), test_cross_project_relay_isolation_chewitup_vs_agy_multi(), test_format_terminal_title_includes_project_and_omits_home(), test_orphaned_subagent_skipped_in_recent_and_rejected_in_relay(), test_real_subprocess_sigusr1_presence_lock_and_sigint_escalation_e2e(), test_session_runner_auto_relay_resolves_subagent_to_root(), test_session_runner_live_child_cid_overrides_stale_cli_arg() (+6 more)

### Community 6 - "test_usage.py"
Cohesion: 0.13
Nodes (12): normalize_model_family(), render_html_dashboard(), test_claude_and_gemini_5h_disabled_when_weekly_depleted(), test_dashboard_email_masking_toggle(), test_dashboard_renders_verification_required_state(), test_decode_varint(), test_extract_model_resolver_and_token_curve_rendering(), test_granular_model_quotas_render_and_groups_synthesis() (+4 more)

### Community 7 - "json"
Cohesion: 0.14
Nodes (17): cmd_peer(), _db_file_signature(), _fetch_official_quota_locked(), _build_claude_model(), _build_flash_model(), call_api(), _extract_q(), _record_backoff() (+9 more)

### Community 8 - "test_manager.py"
Cohesion: 0.09
Nodes (17): evaluate_token_expiry(), find_process_running_conversation(), inherit_profile_config(), inspect_token_file(), parse_jwt_payload(), sanitize_settings_json(), test_detect_real_home(), test_evaluate_token_expiry_states() (+9 more)

### Community 9 - "UsageDashboardHandler"
Cohesion: 0.18
Nodes (15): _handler(), test_cmd_init_import_existing_login(), test_cookie_httponly_and_redirect_strip_query_token(), test_get_allowed_origin_same_origin_and_tunnel(), test_host_header_guard_skipped_with_token(), test_host_header_guard_without_token(), test_host_header_local_hostname_and_tailscale_client(), test_post_csrf_allows_same_origin_and_cli() (+7 more)

### Community 11 - "产品需求与架构设计文档 (PRD)"
Cohesion: 0.10
Nodes (19): 1.1 研发背景, 1.2 产品定位, 1.3 适用范围与边界 (Scope & Non-Goals), 1. 文档概述与产品定位, 2.1 隔离架构原理, 2. 系统总体架构与隔离设计, 3.1 数据逆向工程与采集方案, 3.2 核心业务指标定义 (+11 more)

### Community 12 - "manager.py"
Cohesion: 0.13
Nodes (7): get_oauth_client_credentials(), build_profile_env(), file_lock(), find_agy_binary(), get_profile_active_pids(), restore_terminal(), Added

### Community 14 - "test_remote_peers.py"
Cohesion: 0.18
Nodes (11): _create_convo_db(), _encode_len_delim(), _encode_varint(), _encode_varint_field(), _make_gen_metadata(), _make_step_metadata(), _start_ephemeral_server(), test_active_pull_online_merge_and_offline_cache_fallback() (+3 more)

### Community 15 - "utils.py"
Cohesion: 0.16
Nodes (4): detect_project_name(), extract_cid_from_args(), inspect_agy_process_conversations(), resolve_herdr_context()

### Community 16 - "test_windows.py"
Cohesion: 0.08
Nodes (13): interrupt_process(), is_orca_terminal(), is_process_alive(), launch_windows_terminal(), test_build_profile_env(), test_dispatch_relay_to_multiplexer_orca(), test_file_lock_concurrency(), test_find_agy_binary_prefers_exe() (+5 more)

### Community 17 - "项目协作约定"
Cohesion: 0.17
Nodes (11): Changelog 规范, CI / 发布流程, Dashboard 服务运维约定, 分支策略, 协作规则, 工作区洁净, 敏感信息与不入库规则, 最小正确改动 (+3 more)

### Community 18 - "test_principal_hardening.py"
Cohesion: 0.20
Nodes (13): decode_varint(), extract_model_resolver(), get_model(), parse_step_metadata(), _ld(), test_concurrent_registry_mutations_zero_lost_updates(), test_corner1_protobuf_fixed_wire_types_and_corrupt_varint_flood(), test_corner2_ms_and_overflow_timestamps_safe_in_scan() (+5 more)

### Community 19 - "SessionRunner"
Cohesion: 0.09
Nodes (10): SessionRunner, _escalate_second_sigint(), _escalate_term(), _sleep_with_sentinel(), 安装、构建与测试入口 / 验收环境, 既有部署（历史状态，仅 ops 按需核验）, test_session_runner_extract_cid(), _run_case() (+2 more)

### Community 20 - "HANDOFF"
Cohesion: 0.40
Nodes (5): HANDOFF, 下一步, 已完成与验证结果, 文件清单与结构, 未完成、待合并、风险

### Community 21 - "Security Policy"
Cohesion: 0.22
Nodes (5): Credential rotation after history exposure, Reporting a Vulnerability, Security Architecture & Design, Security Policy, Supported Versions

### Community 22 - "Contributing to agy-multi"
Cohesion: 0.40
Nodes (4): Code of Conduct, Contributing to agy-multi, Development Setup, Pull Request Guidelines

### Community 27 - "get_profile_usage"
Cohesion: 0.11
Nodes (12): bucket_is_depleted(), get_profile_usage(), normalize_subscription_tier(), profile_on_dashboard(), subscription_from_load_code_assist(), test_corner3_bucket_is_depleted_and_null_remaining_pct_guards(), test_auto_relay_and_cooldown_exclude_hidden_profiles_by_default(), test_near_zero_weekly_is_not_available() (+4 more)

### Community 28 - "sync_profile_environment"
Cohesion: 0.19
Nodes (8): create_cross_platform_link(), is_link_or_junction(), sync_global_gemini_config(), sync_profile_environment(), 2.2 核心技术机制, test_sensitive_directories_excluded_from_symlink(), test_create_cross_platform_link_file(), test_create_cross_platform_link_junction()

### Community 31 - "test_gemini_weekly_quota_detection"
Cohesion: 0.20
Nodes (3): [1.6.1] - 2026-11-07, Fixed, test_gemini_weekly_quota_detection()

### Community 33 - "test_argon_dedicated_weekly_quota_bucket"
Cohesion: 0.22
Nodes (3): [1.6.2] - 2026-11-07, Fixed, test_argon_dedicated_weekly_quota_bucket()

### Community 34 - ".add_profile"
Cohesion: 0.14
Nodes (8): test_import_existing_token_permissions(), test_profile_manager_clone_and_inherit(), test_profile_manager_lifecycle(), test_candidate_selection_require_idle(), test_cli_relay_and_ambiguous_multi_project_guard(), test_cmd_use_and_login_pane_title(), test_find_process_running_conversation_and_relay_record(), test_session_runner_run_loop_spawn()

### Community 36 - "test_today_hourly_aggregation_and_dashboard_rendering"
Cohesion: 0.60
Nodes (5): test_today_hourly_aggregation_and_dashboard_rendering(), _ld(), _meta(), _varint(), _vf()

### Community 37 - "server.py"
Cohesion: 0.18
Nodes (4): _sanitize_path_for_log(), start_server(), test_server_token_masking_on_non_loopback(), test_fail_fast_api_errors_and_log_token_redaction()

### Community 38 - "Fixed"
Cohesion: 0.16
Nodes (4): Fixed, test_conversation_relay(), test_inherit_preserves_existing_profile_oauth_tokens_and_plugins(), test_sqlite_online_backup_in_relay()

### Community 39 - "parse_step_metadata"
Cohesion: 1.00
Nodes (3): test_parse_step_metadata_with_cached_tokens(), encode_tag(), encode_varint()

### Community 40 - "Any"
Cohesion: 0.25
Nodes (10): _add_stats_bucket(), _build_peer_view(), collect_host_usage_export(), _empty_stats_bucket(), _extract_project_from_workspace_uris(), get_all_usage(), _init_calendar_range(), _init_today_hourly() (+2 more)

### Community 41 - "set_terminal_pane_title"
Cohesion: 0.13
Nodes (9): find_orca_binary(), launch_orca_terminal(), set_terminal_pane_title(), test_resolve_herdr_context_and_set_title_via_hc_terminal_id(), test_set_terminal_pane_title_herdr_tmux_ansi(), mock_run(), test_launch_orca_terminal(), test_set_terminal_pane_title() (+1 more)

### Community 42 - "usage.py"
Cohesion: 0.15
Nodes (5): get_next_monday_utc(), _get_quota_fetch_lock(), _normalize_epoch_ts(), _safe_num(), save_html_dashboard()

### Community 43 - ".dispatch_relay_to_multiplexer"
Cohesion: 0.24
Nodes (6): test_dispatch_relay_to_multiplexer_herdr(), mock_subprocess_run(), mock_which(), test_dispatch_relay_to_multiplexer_herdr_via_hc_terminal_id(), test_dispatch_relay_to_multiplexer_tmux(), test_login_profile_interactive()

### Community 44 - "agy-multi"
Cohesion: 0.20
Nodes (10): agy-multi, 免责与合规声明, 开发规划, 开源协议, 接力机制工作原理, 核心特性, 核心痛点, 法律与合规声明 (+2 more)

### Community 45 - "test_fetch_subscription_validation_required_and_429_circuit_break"
Cohesion: 0.22
Nodes (4): test_fetch_subscription_validation_required_and_429_circuit_break(), test_validation_required_circuit_breaker_and_cross_process_cache(), fake_cli(), mock_403()

### Community 46 - "secure_write_text"
Cohesion: 0.36
Nodes (5): secure_write_bytes(), secure_write_text(), Security & Hardening (安全加固与外审缺陷修复), Security & Reliability (安全加固与鲁棒性增强), test_secure_write_helpers_and_atomic_rollback()

### Community 47 - "FAQ"
Cohesion: 0.33
Nodes (6): Does it work on macOS / Windows?, FAQ, Is this against Google's Terms of Service?, What about the Antigravity desktop app / IDE?, What if every account is out of quota?, Why not just log out and log back in as another account?

### Community 48 - "常见问题 (FAQ)"
Cohesion: 0.33
Nodes (6): 为什么不直接注销重新登录？, 如果所有账号配额都耗尽了怎么办？, 常见问题 (FAQ), 是否支持 Antigravity 桌面应用 / IDE？, 是否支持 macOS / Windows？, 这是否违反 Google 服务条款？

### Community 51 - "fetch_official_quota"
Cohesion: 0.40
Nodes (3): fetch_official_quota(), test_concurrent_fetch_official_quota_under_jitter(), test_fetch_official_quota_refresh_missing_env()

### Community 52 - "Quick Start (2 minutes)"
Cohesion: 0.40
Nodes (5): 1. Install & initialize, 2. Launch with auto-watchdog, 3. Watch your quotas, 4. 24/7 Background token refresh & credential keeper (`agy-multi creds`), Quick Start (2 minutes)

### Community 53 - "快速上手 (2 分钟)"
Cohesion: 0.40
Nodes (5): 1. 安装与初始化, 2. 启动带看门狗守护的会话, 3. 查看配额与用量, 4. 24/7 后台自动续期与凭证守护 (`agy-multi creds`), 快速上手 (2 分钟)

### Community 54 - "mock_urlopen"
Cohesion: 0.40
Nodes (3): mock_urlopen(), make_pro_urlopen(), make_mock_urlopen()

### Community 55 - "[1.1.0] - 2026-09-21"
Cohesion: 0.50
Nodes (4): [1.1.0] - 2026-09-21, Added, Changed, Security

### Community 56 - "[1.2.0] - 2026-09-23"
Cohesion: 0.50
Nodes (4): [1.2.0] - 2026-09-23, Added, Added, Fixed

### Community 57 - "[1.6.0] - 2026-10-30"
Cohesion: 0.50
Nodes (4): [1.6.0] - 2026-10-30, Added, Documentation, Fixed & Security

### Community 58 - "[1.3.0] - 2026-09-24"
Cohesion: 0.67
Nodes (3): [1.3.0] - 2026-09-24, Added, Removed

### Community 59 - "[1.4.0] - 2026-09-25"
Cohesion: 0.67
Nodes (3): [1.4.0] - 2026-09-25, Added, Fixed

## Knowledge Gaps
- **1 isolated node(s):** `agy-multi`
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 364 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **14 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `ProfileManager` connect `ProfileManager` to `cli.py`, `test_server.py`, `test_runner.py`, `test_usage.py`, `json`, `test_manager.py`, `UsageDashboardHandler`, `manager.py`, `.get_active_profile_sessions`, `test_remote_peers.py`, `utils.py`, `test_windows.py`, `test_principal_hardening.py`, `SessionRunner`, `get_profile_usage`, `.add_profile`, `server.py`, `Fixed`, `Any`, `.dispatch_relay_to_multiplexer`, `test_session_runner_skips_quota_polling_when_auto_relay_disabled`, `[1.6.0] - 2026-10-30`?**
  _High betweenness centrality (0.304) - this node is a cross-community bridge._
- **Are the 3 inferred relationships involving `ProfileManager` (e.g. with `Fixed & Security` and `test_relay_rejects_bad_conversation_id()`) actually correct?**
  _`ProfileManager` has 3 INFERRED edges - model-reasoned connections that need verification._
- **What connects `agy-multi` to the rest of the system?**
  _1 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `cli.py` be split into smaller, more focused modules?**
  _Cohesion score 0.0716297786720322 - nodes in this community are weakly interconnected._
- **Why does `UsageDashboardHandler` connect `_fetch_official_quota_locked` to `test_server.py`, `server.py`, `UsageDashboardHandler`, `secure_write_text`, `test_remote_peers.py`, `test_principal_hardening.py`?**
  _High betweenness centrality (0.057) - this node is a cross-community bridge._
- **Are the 14 inferred relationships involving `UsageDashboardHandler` (e.g. with `_handler()` and `test_cookie_httponly_and_redirect_strip_query_token()`) actually correct?**
  _`UsageDashboardHandler` has 14 INFERRED edges - model-reasoned connections that need verification._
- **Should `test_server.py` be split into smaller, more focused modules?**
  _Cohesion score 0.06653225806451613 - nodes in this community are weakly interconnected._