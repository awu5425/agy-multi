# Graph Report - gemini-switch  (2026-12-10)

## Corpus Check
- 28 files · ~83,007 words
- Verdict: corpus is large enough that graph structure adds value.
- Unclassified: 3 file(s) not represented in the graph (top: (none) 2, .example 1)

## Summary
- 809 nodes · 1911 edges · 40 communities (28 shown, 12 thin omitted)
- Extraction: 94% EXTRACTED · 6% INFERRED · 0% AMBIGUOUS · INFERRED: 114 edges (avg confidence: 0.77)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `ffcdf174`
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
- usage.py
- test_manager.py
- test_audit_fixes.py
- UsageDashboardHandler
- 产品需求与架构设计文档 (PRD)
- test_server.py
- test_remote_peers.py
- utils.py
- test_windows.py
- 项目协作约定
- test_principal_hardening.py
- manager.py
- HANDOFF
- Security Policy
- Contributing to agy-multi
- install.sh
- agy-multi
- test_pro_shared_gemini_pool_with_carbon_and_argon
- test_near_zero_weekly_is_not_available
- sync_profile_environment
- test_ultra_20x_and_5x_shared_pool_and_tier_badges
- test_cli_quota_skips_redundant_models_and_caches_subscription
- test_gemini_weekly_quota_detection
- test_api_fallback_claude_55_never_synthesizes_fake_argon
- test_argon_dedicated_weekly_quota_bucket
- non_loopback_style_server
- test_pro_argon_vs_jio_without_argon
- test_today_hourly_aggregation_and_dashboard_rendering
- _sanitize_path_for_log
- test_cmd_serve_daemon_status_stop
- test_parse_step_metadata_with_cached_tokens

## God Nodes (most connected - your core abstractions)
1. `ProfileManager` - 148 edges
2. `UsageDashboardHandler` - 43 edges
3. `get_profile_usage()` - 28 edges
4. `SessionRunner` - 27 edges
5. `main()` - 27 edges
6. `format_terminal_title()` - 24 edges
7. `set_terminal_pane_title()` - 23 edges
8. `scan_conversations_dir()` - 20 edges
9. `get_all_usage()` - 20 edges
10. `render_html_dashboard()` - 20 edges

## Surprising Connections (you probably didn't know these)
- `已完成与验证结果` --references--> `restore_terminal()`  [INFERRED]
  HANDOFF.md → agy_multi/utils.py
- `安装、构建与测试入口 / 验收环境` --references--> `sync_global_gemini_config()`  [INFERRED]
  HANDOFF.md → agy_multi/utils.py
- `安装、构建与测试入口 / 验收环境` --references--> `format_terminal_title()`  [INFERRED]
  HANDOFF.md → agy_multi/utils.py
- `安装、构建与测试入口 / 验收环境` --references--> `SessionRunner`  [INFERRED]
  HANDOFF.md → agy_multi/runner.py
- `test_cookie_httponly_and_redirect_strip_query_token()` --uses--> `UsageDashboardHandler`  [INFERRED]
  tests/test_audit_fixes.py → agy_multi/server.py

## Import Cycles
- None detected.

## Communities (40 total, 12 thin omitted)

### Community 0 - "ProfileManager"
Cohesion: 0.05
Nodes (18): _get_registry_thread_lock(), ProfileManager, test_cmd_add_and_clone_auto_install_shortcuts(), test_conversation_relay(), test_dispatch_relay_to_multiplexer_herdr(), mock_subprocess_run(), mock_which(), test_dispatch_relay_to_multiplexer_herdr_via_hc_terminal_id() (+10 more)

### Community 1 - "cli.py"
Cohesion: 0.07
Nodes (44): cmd_add(), cmd_clone(), cmd_config(), cmd_creds(), cmd_edit(), cmd_inherit(), cmd_init(), cmd_install_helpers() (+36 more)

### Community 2 - "test_server.py"
Cohesion: 0.09
Nodes (7): test_cli_server_alias(), test_get_open_on_loopback_without_token(), test_get_requires_auth_when_token_configured(), test_non_loopback_get_without_token_401(), test_server_post_relay_auto_switched(), test_server_post_relay_multiplexer_fallback(), test_server_relay_candidates_excludes_hidden_accounts()

### Community 3 - "agy-multi"
Cohesion: 0.04
Nodes (45): 1. Install & initialize, 2. Launch with auto-watchdog, 3. Watch your quotas, 4. 24/7 Background token refresh & credential keeper (`agy-multi creds`), agy-multi, Configuration and safe local use, Dashboard, Developer onboarding (+37 more)

### Community 4 - "Changelog"
Cohesion: 0.04
Nodes (45): [1.0.0] - 2026-09-20, [1.1.0] - 2026-09-21, [1.1.1] - 2026-09-21, [1.2.0] - 2026-09-23, [1.3.0] - 2026-09-24, [1.4.0] - 2026-09-25, [1.5.0] - 2026-09-25, [1.5.1] - 2026-09-25 (+37 more)

### Community 5 - "test_runner.py"
Cohesion: 0.07
Nodes (23): SessionRunner, _create_convo_db(), _init_summaries_db(), test_auto_relay_and_cooldown_exclude_hidden_profiles_by_default(), test_candidate_selection_require_idle(), test_cli_relay_and_ambiguous_multi_project_guard(), test_cross_project_relay_isolation_chewitup_vs_agy_multi(), test_find_process_running_conversation_and_relay_record() (+15 more)

### Community 6 - "test_usage.py"
Cohesion: 0.12
Nodes (11): normalize_model_family(), render_html_dashboard(), test_claude_and_gemini_5h_disabled_when_weekly_depleted(), test_cmd_usage_hides_argon_column_when_merged(), test_dashboard_email_masking_toggle(), test_fetch_official_quota_refresh_missing_env(), test_granular_model_quotas_render_and_groups_synthesis(), test_no_builtin_oauth_secrets() (+3 more)

### Community 7 - "usage.py"
Cohesion: 0.06
Nodes (40): _add_stats_bucket(), bucket_is_depleted(), _build_peer_view(), collect_host_usage_export(), _db_file_signature(), _empty_stats_bucket(), _extract_project_from_workspace_uris(), fetch_official_quota() (+32 more)

### Community 8 - "test_manager.py"
Cohesion: 0.11
Nodes (15): evaluate_token_expiry(), find_process_running_conversation(), inherit_profile_config(), inspect_token_file(), parse_jwt_payload(), sanitize_settings_json(), test_detect_real_home(), test_evaluate_token_expiry_states() (+7 more)

### Community 9 - "test_audit_fixes.py"
Cohesion: 0.10
Nodes (19): start_server(), secure_write_text(), _handler(), test_cmd_init_import_existing_login(), test_cookie_httponly_and_redirect_strip_query_token(), test_get_allowed_origin_same_origin_and_tunnel(), test_host_header_guard_skipped_with_token(), test_host_header_guard_without_token() (+11 more)

### Community 11 - "产品需求与架构设计文档 (PRD)"
Cohesion: 0.10
Nodes (20): 1.1 研发背景, 1.2 产品定位, 1.3 适用范围与边界 (Scope & Non-Goals), 1. 文档概述与产品定位, 2.1 隔离架构原理, 2.2 核心技术机制, 2. 系统总体架构与隔离设计, 3.1 数据逆向工程与采集方案 (+12 more)

### Community 12 - "test_server.py"
Cohesion: 0.16
Nodes (5): build_profile_env(), find_agy_binary(), restore_terminal(), test_build_profile_env(), test_restore_terminal()

### Community 14 - "test_remote_peers.py"
Cohesion: 0.18
Nodes (11): _create_convo_db(), _encode_len_delim(), _encode_varint(), _encode_varint_field(), _make_gen_metadata(), _make_step_metadata(), _start_ephemeral_server(), test_active_pull_online_merge_and_offline_cache_fallback() (+3 more)

### Community 15 - "utils.py"
Cohesion: 0.19
Nodes (6): find_orca_binary(), launch_orca_terminal(), launch_windows_terminal(), resolve_herdr_context(), set_terminal_pane_title(), test_resolve_herdr_context_and_set_title_via_hc_terminal_id()

### Community 16 - "test_windows.py"
Cohesion: 0.11
Nodes (9): file_lock(), test_create_cross_platform_link_file(), test_dispatch_relay_to_multiplexer_orca(), test_file_lock_concurrency(), test_find_agy_binary_prefers_exe(), test_launch_orca_terminal(), test_set_terminal_pane_title(), test_set_terminal_pane_title_orca() (+1 more)

### Community 17 - "项目协作约定"
Cohesion: 0.17
Nodes (11): Changelog 规范, CI / 发布流程, Dashboard 服务运维约定, 分支策略, 协作规则, 工作区洁净, 敏感信息与不入库规则, 最小正确改动 (+3 more)

### Community 18 - "test_principal_hardening.py"
Cohesion: 0.15
Nodes (17): decode_varint(), extract_model_resolver(), get_model(), parse_step_metadata(), _ld(), test_concurrent_fetch_official_quota_under_jitter(), test_concurrent_registry_mutations_zero_lost_updates(), test_corner1_protobuf_fixed_wire_types_and_corrupt_varint_flood() (+9 more)

### Community 19 - "manager.py"
Cohesion: 0.11
Nodes (10): detect_project_name(), get_profile_active_pids(), inspect_agy_process_conversations(), interrupt_process(), is_process_alive(), secure_write_bytes(), 安装、构建与测试入口 / 验收环境, 既有部署（历史状态，仅 ops 按需核验） (+2 more)

### Community 20 - "HANDOFF"
Cohesion: 0.33
Nodes (5): HANDOFF, 下一步, 已完成与验证结果, 文件清单与结构, 未完成、待合并、风险

### Community 21 - "Security Policy"
Cohesion: 0.33
Nodes (5): Credential rotation after history exposure, Reporting a Vulnerability, Security Architecture & Design, Security Policy, Supported Versions

### Community 22 - "Contributing to agy-multi"
Cohesion: 0.40
Nodes (4): Code of Conduct, Contributing to agy-multi, Development Setup, Pull Request Guidelines

### Community 26 - "test_pro_shared_gemini_pool_with_carbon_and_argon"
Cohesion: 0.12
Nodes (4): test_argon_quota_extraction_and_weekly_exhaustion(), mock_urlopen(), make_pro_urlopen(), test_pro_shared_gemini_pool_with_carbon_and_argon()

### Community 27 - "test_near_zero_weekly_is_not_available"
Cohesion: 0.67
Nodes (3): test_near_zero_weekly_is_not_available(), fake_low_but_usable(), fake_quota()

### Community 28 - "sync_profile_environment"
Cohesion: 0.21
Nodes (7): create_cross_platform_link(), detect_real_home(), is_link_or_junction(), sync_global_gemini_config(), sync_profile_environment(), test_sensitive_directories_excluded_from_symlink(), test_create_cross_platform_link_junction()

### Community 30 - "test_cli_quota_skips_redundant_models_and_caches_subscription"
Cohesion: 0.15
Nodes (3): test_cli_quota_skips_redundant_models_and_caches_subscription(), test_validation_required_circuit_breaker_and_cross_process_cache(), fake_cli()

### Community 34 - "non_loopback_style_server"
Cohesion: 0.33
Nodes (3): non_loopback_style_server(), open_loopback_server(), test_server()

### Community 36 - "test_today_hourly_aggregation_and_dashboard_rendering"
Cohesion: 0.60
Nodes (5): test_today_hourly_aggregation_and_dashboard_rendering(), _ld(), _meta(), _varint(), _vf()

### Community 39 - "test_parse_step_metadata_with_cached_tokens"
Cohesion: 1.00
Nodes (3): test_parse_step_metadata_with_cached_tokens(), encode_tag(), encode_varint()

## Knowledge Gaps
- **1 isolated node(s):** `agy-multi`
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 357 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **12 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `ProfileManager` connect `ProfileManager` to `cli.py`, `test_server.py`, `non_loopback_style_server`, `test_runner.py`, `_sanitize_path_for_log`, `usage.py`, `test_manager.py`, `test_audit_fixes.py`, `test_cmd_serve_daemon_status_stop`, `test_usage.py`, `test_server.py`, `test_remote_peers.py`, `test_windows.py`, `test_principal_hardening.py`, `manager.py`?**
  _High betweenness centrality (0.281) - this node is a cross-community bridge._
- **Are the 22 inferred relationships involving `ProfileManager` (e.g. with `cmd_add()` and `cmd_clone()`) actually correct?**
  _`ProfileManager` has 22 INFERRED edges - model-reasoned connections that need verification._
- **What connects `agy-multi` to the rest of the system?**
  _1 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `ProfileManager` be split into smaller, more focused modules?**
  _Cohesion score 0.05292792792792793 - nodes in this community are weakly interconnected._
- **Why does `UsageDashboardHandler` connect `UsageDashboardHandler` to `test_server.py`, `non_loopback_style_server`, `_sanitize_path_for_log`, `test_audit_fixes.py`, `._is_trusted_hostname`, `test_remote_peers.py`, `test_principal_hardening.py`?**
  _High betweenness centrality (0.054) - this node is a cross-community bridge._
- **Are the 14 inferred relationships involving `UsageDashboardHandler` (e.g. with `_handler()` and `test_cookie_httponly_and_redirect_strip_query_token()`) actually correct?**
  _`UsageDashboardHandler` has 14 INFERRED edges - model-reasoned connections that need verification._
- **Should `cli.py` be split into smaller, more focused modules?**
  _Cohesion score 0.06971153846153846 - nodes in this community are weakly interconnected._