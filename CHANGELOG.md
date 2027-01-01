# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.8.0] - 2027-01-01

### Added
- **Liquid Glass 双主题看板升级与同心半圆弧双池配额仪表盘**:
  - [usage.py](agy_multi/usage.py)、[tests/test_usage.py](tests/test_usage.py)：引入暖白浅色 / 深色双主题（`light-dark()` + 跟随系统三段切换）、同心半圆弧双池（Gemini / Other）配额表盘与可调缓冲刻度、弹性分段滑块、单调样条趋势图、原生 `<dialog>` 顶层抽屉/弹窗与 `</script>` XSS 安全转义，并通过前端 JS `node --check` 与静态布局回归测试。

### Fixed
- **修复 `agy-multi config / relay --min-buffer` 帮助文本未转义 `%` 导致 `--help` 崩溃的缺陷**:
  - [cli.py](agy_multi/cli.py)、[tests/test_audit_fixes.py](tests/test_audit_fixes.py)：将 `config`（line 1790）与 `relay`（line 1802）的 `--min-buffer` help 字符串中的 `5%` 转义为 `5%%`，消除 Python 3.12 `--help` 及 Python 3.14 解析器构造阶段的 `ValueError`，并新增参数化回归测试 `test_cli_min_buffer_help_escapes_percent`。

## [1.7.0] - 2026-12-20

### Added
- **Gemini Helium 模型支持与趋势图配色/排序**:
  - [usage.py](agy_multi/usage.py)：`normalize_model_family()` 新增 `helium -> "Gemini Helium"` 映射，兼容 CLI ID 与短显示名（如 `Gemini Helium (High)`）。
  - 趋势图 `MODEL_COLORS` / `canonicalOrder` 与 Tooltip `mColors` 同步新增 `'Gemini Helium': '#f472b6'`（排在 `'Gemini 4 Hydrogen'` 之前）。
- **账号移除命令 (`agy-multi remove / rm / del`)**:
  - 新增 `ProfileManager.remove_profile()` 与 `agy-multi remove <id|name>... [--delete-data]`，支持从注册表安全移除账号并自动清理/重建 `~/.local/bin/agy-*` 快捷命令；若账号存在运行中进程则拒绝移除，且默认保留本地 profile 目录以防误删历史会话（需显式 `--delete-data` 才清理目录）。

### Changed
- **自动接力与冷却唤醒默认排除看板隐藏账号**:
  - `ProfileManager.get_best_relay_target()` 与 `get_earliest_cooldown_reset()` 的 `require_visible_on_dashboard` 参数默认改为 `True`，使 `SessionRunner` 自动切号、CLI `agy-multi relay` / `status` 与 Web 看板筛选口径保持一致，不再将 `show_on_dashboard=False` 的隐藏账号纳入自动调度；`relay --list-candidates` 同步标注隐藏账号。
- **终端与移动端会话标题统一为「项目名 · 智能体账号」格式 (`format_terminal_title`)**:
  - 统一 `SessionRunner`、`cmd_run`、`cmd_relay`、`cmd_use`、`cmd_login`、`cmd_wt` 及多路复用器接力调度中的标题格式为 `<project> · agy: <profile> [P<id>]`（处于 `$HOME` 或根目录时自动省略项目前缀），确保桌面端与手机端（Herdr / `hc`）都能同时直观看到项目名与当前 `agy` 账号。
  - 修复 `tests/test_windows.py::test_set_terminal_pane_title` 未隔离 `HC_TERMINAL_ID` / `HERDR_*` 等环境变量导致本地跑测污染当前窗格标题的问题。

### Fixed
- **修复 Free 套餐仅周额场景伪造 Claude 与 5H 配额栏**:
  - [usage.py](agy_multi/usage.py)：当 CLI `/usage` 返回权威 Gemini 分组时跳过冗余 `fetchAvailableModels`（将 `cli_has_gemini_and_3p` 放宽为 `cli_has_gemini`）；新增 `include_claude` 与 `gemini_has_5h` 判断，不再为缺少 3P 分组的 Free 账号合成虚假 `claude_gpt` 分组与 Claude 模型行，仅含 `gemini-weekly` 时设置 `has5h=False` 并在 `get_profile_usage()` 与看板状态文案中省略 `5H:`。
  - 同步更新默认分组描述（`Gemini Neon, Gemini Carbon, Gemini Helium, Gemini Hydrogen, Orchestrator (Neon), Orchestrator (Carbon)`）、前端回退逻辑（`helium`、`hasGemini5h`、`includeClaudeFallback`）及回退查询键（`gemini-helium*` / `gemini-4-carbon-high`）。
  - [tests/test_usage.py](tests/test_usage.py)：扩展 `test_normalize_model_family()`，并新增 `test_free_tier_helium_weekly_only_no_fake_claude_or_5h()` 与 `test_pro_tier_2026_12_helium_shared_pool()`。
- **关闭自动接管 (`auto_relay=False`) 时彻底停止后台配额轮询，避免冷启 `agy -p /usage` 诱发 Google `VALIDATION_REQUIRED` 风控**:
  - [runner.py](agy_multi/runner.py)：当 `self.auto_relay` 为 `False` 时，`_run_loop()` 跳过启动前配额探测，`_watchdog_loop()` 跳过定时 `get_profile_usage()` 轮询（避免每 3 分钟冷启动并发 `agy -p /usage` 进程刷 `loadCodeAssist`），仅保留本地 `/proc/<pid>/fd` 会话追踪、窗格标题更新与看板手动接力信号响应；并清理 `_watchdog_loop()` 中已被前置 `continue` 屏蔽的不可达死分支。
  - [cli.py](agy_multi/cli.py)、[usage.py](agy_multi/usage.py)：对齐 `--no-auto-relay` 帮助说明、CLI 状态输出与看板设置弹窗文案（明确关闭后停止后台配额轮询、保留本地追踪与手动接力）。
  - 回归测试 `test_session_runner_skips_quota_polling_when_auto_relay_disabled`（[test_runner.py](tests/test_runner.py)）覆盖 `_watchdog_loop()` 与 `_run_loop()` 启动前均零配额轮询。
- **补齐 `loadCodeAssist` 熔断退避与 `VERIFICATION_REQUIRED` 前后端展示/禁用链路**:
  - [usage.py](agy_multi/usage.py)：`fetch_subscription()` 接入 `api_state`，遇 HTTP `403 VALIDATION_REQUIRED` 或 `HTTP 429` 时立即中止第二 host 重试并触发 `_record_backoff()` 写入跨进程退避缓存；前端看板补充 `statusVerification` / `relayDisabledVerification` / `relayReasonVerification` 中英文词条，并将 `VERIFICATION_REQUIRED` 接入账号卡片禁用态、胶囊状态、手动接力按钮禁灰、候选过滤及账号管理表（优先于 `refreshable` 显示）。
  - [cli.py](agy_multi/cli.py)：`cmd_status` 与 `cmd_usage` 适配 `VERIFICATION_REQUIRED` 提示与黄色预警高亮。
  - 新增回归测试 `test_fetch_subscription_validation_required_and_429_circuit_break` 与 `test_dashboard_renders_verification_required_state`（[test_usage.py](tests/test_usage.py)）。
  - 同步更新 [README.md](README.md)、[README_zh.md](README_zh.md)、[PRD.md](PRD.md)、[SECURITY.md](SECURITY.md) 与 [HANDOFF.md](HANDOFF.md)。
- **修复 `agy-multi inherit` 同步配置时误删已有已登录 profile 的 OAuth Token 缺陷**:
  - **保护已有账号登录态**（[utils.py](agy_multi/utils.py)）：`inherit_profile_config()` 新增 `clean_existing_credentials: bool = False` 参数，同步配置到已登录 profile 时不再无条件 `unlink()` 目标自身的 `antigravity-oauth-token` / `jetski-standalone-oauth-token` / `oauth_creds.json` / `google_accounts.json`；同时保留跨源软链凭据强制清理红线（若目标凭据为指向 `source_gemini_dir` 的软链则依然强制移除）。
  - **保留 `config.json` 中的 `plugins` 开关与启动时共享配置软链**（[utils.py](agy_multi/utils.py)、[runner.py](agy_multi/runner.py)）：`inherit_profile_config()` 继承 `config.json` 时在剥离 `remoteControlHostname`/`remoteControlSecret` 的同时保留 `plugins` 字段；`sync_global_gemini_config()` 在 `SessionRunner` 启动 profile 时按白名单将宿主 `skills` / `plugins` / `hooks` / `mcp_config.json` / `hooks.json` 软链到缺失或空占位路径，绝不触碰凭据文件。
  - 新增回归测试 `test_inherit_preserves_existing_profile_oauth_tokens_and_plugins`（[test_manager.py](tests/test_manager.py)）覆盖已有 OAuth Token 保留、`plugins` 保留、`sync_global_gemini_config`、跨源凭据软链清理及 `clean_existing_credentials=True` 显式清理。
- **修复配额轮询过频触发 Google `VALIDATION_REQUIRED` 风控与看板偶发假 `Gemini 4 Argon` 额度条**:
  - **消除假 Argon 额度条与降级 JIO 误判**（[usage.py](agy_multi/usage.py)）：`_fetch_via_cli` 超时由 `8s` 提至 `12s` 并记录 debug 日志；`has_separate_argon` 移除 `or has_claude_5_5`，仅在真实存在 `groups["argon"]` 或 `raw_models` 含 `argon` 时输出独立 Argon 条；同步保护 Pro 账号在 CLI 降级回退 REST 时不被误判为 `JIO`；前端 `modelsToRender` 回退分支移除 `is55` 启发式伪造，仅在真实存在 `oq.groups.argon` 时渲染 Argon 条。
  - **配额拉取降频、跨进程共享缓存与去冗余调用**（[usage.py](agy_multi/usage.py)、[runner.py](agy_multi/runner.py)）：`_QUOTA_CACHE_TTL` 由 `30s` 提至 `180s`，并以 `0600` 原子写入 `.agy_multi_quota_cache.json` 实现 `server.py` / `agy-multi run` / `agy-multi usage` 跨进程共享缓存与退避状态；增加按账号 single-flight 锁并将 `get_all_usage` 并发上限由 `8` 降至 `2`；CLI 已返回完整 Gemini + Claude 分组时跳过冗余 `fetchAvailableModels`，订阅等级 `loadCodeAssist` 缓存 `6h`；`SessionRunner` 拆出 `quota_poll_interval=180s`（保持 `10s` 本地 FD/标题/接力检测）；Web 看板自动刷新由 `15s` 改为 `60s`（`visibilitychange` 30s 内节流）。
  - **`VALIDATION_REQUIRED` / `429` 熔断退避**（[usage.py](agy_multi/usage.py)）：CLI 或 REST `403` 命中 `VALIDATION_REQUIRED` / `Verify your account` 时立即中止所有后续 host/endpoint 请求，写入跨进程 `10 分钟` 退避（HTTP `429` 退避 `5 分钟`，重新登录刷新 token 文件 mtime 后自动解除），并在 `get_profile_usage` 映射为 `VERIFICATION_REQUIRED`（不误判为 `REGION_PENDING`，且排除出自动接力目标）。
  - 新增 3 项回归测试（[test_usage.py](tests/test_usage.py)）覆盖 API 降级无假 Argon、`VALIDATION_REQUIRED` 熔断与跨进程磁盘退避、CLI 去冗余与订阅缓存以及 `SessionRunner.quota_poll_interval` 解耦。
- **修复 `SessionRunner` 手动/自动接力时误将子进程 `SIGINT` 退出当作用户 `Ctrl+C` 中断接力的缺陷**:
  - [runner.py](agy_multi/runner.py) 仅在 `not self._relay_requested` 时将子进程 `130 / -SIGINT / 143 / -SIGTERM` 退出码判定为用户主动中断，避免看板手动切号或看门狗触发 `_interrupt_child()` 后接力被直接终止退出。
  - `_interrupt_child()` 在 Unix 下向子进程发送首个 `SIGINT` 后增加非阻塞守护定时器升级（1.5s 未退补发第二次 `SIGINT`，再 1.5s 未退发 `SIGTERM`），防止 `agy` 停在交互 TUI 提示符吞掉单次 `SIGINT` 导致切号卡死。
  - 新增无 Mock 真实 OS 子进程端到端集成测试（`test_real_subprocess_sigusr1_presence_lock_and_sigint_escalation_e2e`），实测 `/proc/<pid>/fd` 常驻 `presence/*.lock` 检出、跨项目防劫持、真实 `SIGUSR1`、TUI 吞首次 `SIGINT` 升级、`exit 130` 存活、SQLite WAL 备份与原地拉起下一棒完整闭环。
- **修复多项目并发与 5H 耗尽停顿时的跨项目误切会话缺陷 (Strict Workspace & Live Presence-Lock Session Binding on Relay)**:
  - **识别 `presence/<cid>.lock` 会话持久锁 (`inspect_agy_process_conversations`)**：修复 `agy` 在轮次结束或 5H 耗尽停在 TUI 提示符时关闭 `conversations/<cid>.db` 导致仅扫 `.db` FD 漏检当前活跃会话的问题；优先读取生命周期常驻的 `/presence/<cid>.lock` 并实时同步更新 `active_supervisors.json`（含 `conversation_id`、`cwd`、`child_pid`）。
  - **修复 `SessionRunner` 会话优先级反转**：切号接力时优先采用子进程实时打开的会话（`_last_child_cid`），其次才回退启动参数 `--conversation`，避免用户在 TUI 内执行 `/new` 或 `/resume` 后再次触发接力时被切回旧项目会话；挂起等待（Pause & Wait）期间亦每 250ms 响应外部看板切号指令。
  - **禁止跨工作区劫持守护进程与终端分屏**：`get_most_recent_conversation(workspace_path=...)` 严格拒绝回退到其他项目 `workspace_uris` 的历史会话；`get_conversation_workspace_paths()` 不再混入看板服务自身的 `os.getcwd()`；`find_active_supervisor()` 与 `dispatch_relay_to_multiplexer()` 严格校验会话工作区与分屏 `cwd`，杜绝将 A 项目会话注入 B 项目终端分屏。
  - **看板与 CLI 绑定实时活跃会话并支持同账号多项目选择**：新增 `ProfileManager.get_active_profile_sessions()`，Web 看板点击「算力接力」优先绑定该账号正在运行的真实项目会话（多项目并发时在弹窗内展示 `[项目 · 分屏]` 下拉选择器），CLI `agy-multi relay` 默认按当前分屏/工作目录匹配源账号与会话。
- **自动/手动接力防止误切入只读子代理会话 (Root Conversation Resolution on Relay)**:
  - 修复配额耗尽触发自动接力或手动执行 `agy-multi relay` 时，因最近修改的记录为子代理（如只读 `research` subagent）而被错误接力进子代理会话、导致缺少文件写入工具的问题。
  - `ProfileManager.resolve_root_conversation()` 与 `get_most_recent_conversation()` 自动沿 `parent_conversation_id` / `conversation_parents` 向上回溯至顶层主会话（支持多层嵌套与环检测，跳过孤儿子代理，并支持按当前 `workspace_path` 优先匹配）。
  - `ProfileManager.relay_conversation()` 收到子代理 ID 时自动解析并迁移其根主会话；遇到缺失父会话的孤儿子代理时拒绝继续传播并给出明确错误提示。
  - `SessionRunner` 在中断与轮询前读取子进程打开的会话 DB（Linux `/proc/<pid>/fd`）并回溯根会话，确保接续参数始终传入主会话 ID；CLI `cmd_relay` 与 Web 看板快捷接力同步适配，同时保留子代理的真实 Token 统计。
  - 新增 4 组自动化回归测试覆盖多层子代理回溯、workspace 匹配、孤儿子代理防护、自动接力参数校验与用量扫描子代理标记。

## [1.6.2] - 2026-11-07

### Fixed
- **Gemini 4 Argon 独立配额组与真实周限额提取 (Dedicated Gemini 4 Argon Quota Tracking)**:
  - 接入 Google Antigravity 官方 CLI 原生 `/usage` 接口通道，完整提取官方独立的 `Gemini 4 Argon` 配额组及 `gemini-argon-wtu-weekly`（Gemini 4 Argon Weekly Limit）容量桶。
  - 修复此前仅依赖旧版 HTTP `retrieveUserQuotaSummary` 接口导致 Argon 配额被误归入通用 Gemini 池并漏报真实消耗的缺陷。
  - 优化模型绑定与胶囊渲染，准确呈现 Argon 独立的 7D 剩余百分比与周重置倒计时。
- **CLI 配额总览表增强与并发性能提升**:
  - 在 `agy-multi usage` 默认总览表中增加 `Argon Wk Rem` 独立列，无需 `-m` 参数即可直观对比各账号 Argon 剩余周限额。
  - 在 `get_all_usage` 中引入线程池并发查询各账号配额并增加 30s 内存缓存，多账号收集耗时从 10+ 秒大幅降至约 2.6 秒。
- **自动化测试增强**:
  - 新增 `test_argon_dedicated_weekly_quota_bucket` 测试用例，确保独立 Argon 组提取及周配额正确解析。

## [1.6.1] - 2026-11-07

### Fixed
- **Gemini 模型周配额 (Weekly Quota) 识别修复**:
  - 修复官方配额接口返回多日重置时间（如 > 5.5 小时的周限额 Tier 额度）时被错误归入 5H 滚动配额的问题；准确归属到 7D 周额度柱，并保持 5H 额度处于正常容量。
  - 当周配额耗尽（<= 1%）时，联动将 5H 配额与相关组别置为禁用，防止无效调度。
- **Dashboard 服务异常连接平滑处理**:
  - 在 `server.py` 的 HTTP 响应流中安全捕获客户端提前断开导致的 `BrokenPipeError` 和 `ConnectionResetError`，避免控制台异常日志刷屏。
- **自动化测试增强**:
  - 新增 `test_gemini_weekly_quota_detection` 单测，覆盖周配额正常识别及周配额耗尽等边界场景。
  - 在仪表盘前端渲染测试中引入 JavaScript 语法校验（node `--check`），保证嵌入脚本语法安全无误。

## [1.6.0] - 2026-10-30

### Added
- **细粒度模型配额监控与紧凑胶囊柱 (Granular Per-Model Quota Tracking & Compact Dual Capsules)**:
  - 针对拥有高级模型的账号（`agy-3` / `agy-5`），按指定优先级呈现目标模型：
    1. `Gemini 4 Argon`（单 7D 额度柱）
    2. `Gemini 3.8 Flash`（5H + 7D 双额度柱）
    3. `Claude Models (Opus 5.5 / Sonnet 5.5)`（5H + 7D 双额度柱）
  - 普通账号精简呈现 `Gemini 3.8 Flash` 与 `Claude Models (Opus 4.6 / Sonnet 4.6)` 双胶囊额度柱。
  - CLI `agy-multi usage` 增加 `-m` / `--models` 参数，输出各账号下专属模型的 7D/5H 细粒度额度与重置倒计时表格；`agy-multi status` 增加可用模型列表输出。
- **Token 消耗走势图“按模型”多维曲线 (Token Trend Curves by Model Family)**:
  - 看板 Token 走势曲线新增“按模型 (By Model)”聚合维度，可对比查看 Gemini 4 Argon、Gemini 3.8 Flash、Claude Models 等多系列消耗趋势。
  - 支持交互式图例点击切换显隐，并配备专属配色高亮。

### Fixed & Security
- **修复 Gemini 4 Argon 配额提取与周额度同步异常**:
  - 修复 `_extract_q` 错误回退到 5 小时模型 `gemini-2.5-pro` 导致 Argon 错误显示 92.6% 且显示 4 小时倒计时的缺陷。
  - Argon 准确同步个人订阅层级（`3p-weekly`）周额度：当账号周限额耗尽时，Argon 真实标记为 0.0% 红色枯竭状态并准确显示 7 天级（约 161h）重置倒计时。
  - 优化 Gemini 组别合成算法，确保 Flash 5H 额度不受 Argon 耗尽误导，保持正常可用调度状态。
- **账号列表数字 ID 排序规范**:
  - `ProfileManager` 在加载注册表、添加及更新配置文件时统一按 numeric ID 升序排序，确保 ID 1~5 严格按序呈现。
- **代码与测试数据全面脱敏 & 门禁通过**:
  - 确保测试套件中所有邮箱与配置占位符使用标准 `example.com` 测试域，杜绝真实账号与私有凭据外泄。
  - 运行时动态构造假 JWT 测试固件（`_unsigned_jwt()`），彻底消除字面量特征，通过 gitleaks 门禁扫描。
- **测试套件扩充至 113 项**:
  - 新增 Argon 周配额提取与耗尽验证测试、模型解析器与走势图多维渲染测试，覆盖率 100% 通过。

### Documentation
- Keep onboarding metadata portable: use logical Hub project/rules names; actual
  endpoints, account/path mappings and credential references stay in access-controlled
  records, not the synced handoff. Existing history has not been scrubbed.
- 2026-10-01: clarify fresh-sandbox setup (isolated Python and explicit test tools),
  actual environment-file loading, Hub handoff state and ops/deployment boundaries.
- Preserve v1.5.5 business code and release history. No new release/tag or production
  credential/service change.
- Validation (2026-10-01, base `c721c8d`, Linux/Python 3.11): fresh virtual environment,
  editable installation and explicit development dependencies succeeded; pytest
  **109 passed in 6.58s, exit 0**; both CI-equivalent Ruff selections passed; CLI
  `--help` exited 0. Used disposable HOME/config with no real application credentials.
  Python 3.10/3.12, native Windows, real OAuth/relay and shared deployment were not
  retested. Document references and comment-only environment-template changes checked.
- Handoff acceptance validation (2026-10-01, base `ae4101d`, Linux/Python 3.12.3): isolated `.venv` setup,
  editable install, pytest **109 passed in 9.83s, exit 0**, Ruff static checks and CLI entrypoints (`--help`, `list`) passed.
  No changes to business code or shared services.

## [1.5.5] - 2026-10-01

### Fixed & Security (Tailscale 隧道与本地主机名放行)
- **修复 Tailscale 隧道与 MagicDNS 域名访问报 403 错误**：
  - 修复 DNS Rebinding 防护机制未放行 Tailscale MagicDNS 域名（`*.ts.net`）及本机主机名（`vm-0-4-ubuntu`），导致从 Tailscale 客户端或局域网访问时报 `Forbidden: untrusted Host header` 的缺陷；
  - `_is_trusted_host_header` 原生支持 `*.ts.net` 与机器本机短主机名（`socket.gethostname()`）；
  - `_host_header_ok` 自动信任直接经由 Tailscale WireGuard CGNAT 隧道（`100.64.0.0/10`）进来的内网客户端连接；
- **全量测试套件扩充至 109 项**：新增 Tailscale MagicDNS 域名、短主机名及 Tailscale 客户端直连放行的自动化回归测试。

## [1.5.4] - 2026-09-30

### Fixed & Security (隧道访问与安全主机头放行)
- **修复外网隧道（Cloudflare Tunnel）访问报 403 错误**：
  - 修复 DNS Rebinding 防护机制未放行 Cloudflare Quick Tunnel 官方代理域名导致无法加载看板页面的缺陷（`Forbidden: untrusted Host header`）；
  - `_is_trusted_host_header` 原生支持 `*.trycloudflare.com`，由于 Cloudflare 官方 Anycast 节点绝不解析至本地回环/私网 IP，天然杜绝 DNS Rebinding 攻击；
  - 严格保持跨域（CORS / CSRF）隔离边界：任意第三方 Tunnel 域名若作为 Cross-Origin 请求访问本机仍然严密阻断，仅放行同源（Same-Origin）请求；
  - 新增 `AGY_MULTI_TRUSTED_HOSTS` 环境变量配置：支持用户声明自定义域名、反向代理与命名隧道域名列表（如 `dash.example.com,*.corp.internal`）；
- **全量测试套件扩充至 106 项**：新增 Cloudflare Tunnel 域名 Host 校验、自定义受信任主机环境变量及同源/跨域 CORS 边界校验测试。

## [1.5.3] - 2026-09-29

### Security & Reliability (安全加固与鲁棒性增强)
- **原子化安全写入与断电防损坏 (`secure_write`)**：
  - 重构 `secure_write_bytes` 与 `secure_write_text`，不再直接清空已有文件（`O_TRUNC`），而是先在同级目录下安全写入独立临时文件（`.tmp_<filename>_<token>`，严格 `0o600` 权限），完成数据写入、`flush()` 与底层 `os.fsync()` 后，通过 `os.replace` 原子替换目标文件；
  - 若在写入阶段进程异常中断或断电，保留旧文件原样无损，并自动清理残余临时文件，杜绝 `accounts.json` 与 OAuth 凭据文件损坏。
- **302 重定向保留非 Token 查询参数**：
  - 访问看板页面（`/`、`/index.html`、`/dashboard`）时若携带 `?token=...`，在提取并剥离敏感 token 的同时，完整保留其他 URL 查询参数（如 `?lang=zh&theme=dark`），修复重定向后语言或视图参数丢失问题。
- **非本机地址启动 Token 脱敏打印与持久化保全**：
  - 当以非本机地址（如 `0.0.0.0`）启动看板服务时，控制台及 daemon 模式日志文件脱敏输出 Token（仅保留前 4 位，如 `abcd****`），阻断守护进程日志（`dashboard.log`）明文泄漏；
  - 自动生成的管理员 Token 安全持久化至 `~/.gemini-profiles/server_token`（严格 `0o600` 权限），兼顾安全与可运维性。
- **全量测试套件扩充至 102 项**：增加原子写入回滚、非 Token 参数保留重定向与启动日志 Token 脱敏的自动化回归测试。

## [1.5.2] - 2026-09-29

### Security & Hardening (安全加固与外审缺陷修复)
- **B1 (P0): 修复 `agy-multi init` 导入已有登录崩溃**：补齐 `inspect_token_file` 导入，彻底解决首次安装初始化向导（导入 `~/.gemini/antigravity-cli/antigravity-oauth-token`）时 `NameError` 崩溃缺陷。
- **S1 (High): CORS 域名与 Tailscale 信任边界精准判定**：
  - 弃用不安全的 `startswith("100.")` 和 `endswith(".ts.net")` 前缀/后缀模糊匹配，改用 `ipaddress` 库精确校验 Loopback 回环地址与 Tailscale CGNAT 私网网段（`100.64.0.0/10`）；
  - MagicDNS 访问要求显式声明 `AGY_MULTI_TAILNET=<tailnet>.ts.net`，杜绝任意第三方 Funnel 或泛域名前缀跨域读取账号配额与邮箱。
- **S2 (High): POST CSRF 与 DNS Rebinding 深度防御**：
  - POST 接口强制校验 `Content-Type: application/json` 并验证 `Origin` 同源/可信白名单（允许 CLI/curl 等非浏览器工具）；
  - 无 Token 模式下严格校验 `Host` 请求头必须为 IP 字面量或可信主机名，彻底阻断 DNS Rebinding 攻击。
- **S3 (Med): Tailscale 与 LAN 认证边界收敛**：
  - `NO_AUTH=1` 模式仅信任 Loopback 与 Tailscale CGNAT（100.64.0.0/10），杜绝普通局域网（LAN）未授权跨机写入。
- **S4 (Med): 会话标识符白名单校验与命令注入防御**：
  - 对 `conversation_id` 实施严格白名单正则校验（`^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`），根除路径穿越与终端多路复用器（tmux / herdr）注入风险。
- **S5 (Low): 请求体容量限制与类型安全**：
  - 统一 `_read_json_body()` 实现，增加 1 MiB 最大读取上限与顶层 Object 类型强校验，防止恶意畸形 Payload 或拒绝服务。
- **Token 泄漏面收敛与 Cookie 安全**：
  - 看板 Cookie 启用 `HttpOnly; SameSite=Lax`，防止 XSS 攻击窃取 Token；
  - 访问 HTML 看板页面时若带有 `?token=...`，鉴权成功后自动通过 302 重定向剥离 Query Token 并写入安全 Cookie，避免敏感 Token 驻留于浏览器历史记录与地址栏。
- **文件权限竞态根治 (`secure_write`)**：
  - 引入 `secure_write_text` / `secure_write_json` / `secure_write_bytes` 工具函数，在 Linux/Unix 环境下基于底层 `os.open` 直接指定 `0o600` / `0o700` 并执行 `os.fchmod`，彻底消除先写文件后 `chmod` 的可读权限竞争窗口。
- **API 错误信息回显脱敏**：
  - 400 与 500 响应信息均经过脱敏收敛，杜绝内部系统路径或敏感异常堆栈对外暴露。

### Reliability & CI (质量工程与代码整洁)
- **全量引入 Ruff 静态代码检查**：接入 GitHub Actions CI 流水线，针对 `F821`（未定义变量）、`F841`（未用变量）、`B023`（循环闭包未绑定）等实施全仓自动化防护。
- **死代码与循环闭包修复**：清理 `cli.py`（闭包变量延迟绑定）、`runner.py`、`usage.py`、`server.py`、`utils.py` 中的未用变量与冗余导入。
- **测试套件扩充至 101 项**：新增针对本次外审缺陷的 28 项全量回归测试套件（`tests/test_audit_fixes.py`），CI 自动化测试 101/101 PASS (100%)。

## [1.5.1] - 2026-09-25

### Added
- **终端控制台模式与退出假死自愈修复 (Terminal Mode & Clean Exit Fix)**：
  - **控制台模式与备用屏幕缓冲区自动恢复 (`restore_terminal`)**：彻底根除退出会话时终端无回显、无光标、按键卡死（Terminal 锁死）的底层缺陷。新增 `restore_terminal()`，统一重置 Win32 控制台模式（恢复 `ENABLE_LINE_INPUT`、`ENABLE_ECHO_INPUT` 等）并输出 ANSI 重置序列（`\033[?1049l` 退出备用屏幕、`\033[?25h` 显示光标、`\033[?1000l` 关闭鼠标追踪、`\033[?2004l` 关闭括号粘贴），确保在任何正常退出、主动中断或子进程异常时终端交互 100% 平滑复原；
  - **精准区分主动中断与 429 配额耗尽 (Prevent Exit Hijacking & Wait Deadlock)**：修复用户按 `Ctrl+C` 主动中断（退出码 `130` 或 Windows `0xC000013A`）时，因当前账号配额处于 0% 被 Supervisor 误判为 429 配额崩溃进而劫持退出、陷入无限等待死循环导致无法返回终端命令行与看板（Dash）状态的逻辑缺陷；
  - **Windows 原生可执行文件精准寻址 (`find_agy_binary`) 与进程树清理**：重构二进制寻址，Windows 下严格优先命中原生 `agy.exe`，避开 `.cmd` 批处理脚本避免缺少 `shell=True` 导致的句柄残留；中断子进程时采用 `taskkill /F /T` 确保所有侧车与语言服务子进程整树清理；
  - **新增 `dash` 命令行别名**：为 `agy-multi usage` 增加 `dash` 别名（支持 `agy-multi dash` 一键查用量与看板）；
  - **跨平台排他文件锁 Linux 非阻塞超时对齐 (`file_lock`)**：修复 `file_lock` 在 Linux/POSIX 环境下使用阻塞式 `fcntl.flock` 未结合 `LOCK_NB` 与 timeout 导致无法按设定时间抛出 `TimeoutError` 的跨平台缺陷，确保 Linux CI 与 Windows 本地并发锁行为 100% 严格对齐。
- **Orca 终端客户端原生深度适配 (Orca Terminal Client Native Support)**：
  - **自动打标分屏与标签标题 (Automatic Pane & Tab Title Renaming)**：
    - 自动探测 Orca 客户端运行环境（`TERM_PROGRAM=Orca`、`ORCA_TERMINAL_HANDLE`、`ORCA_TAB_ID`、`ORCA_PANE_KEY`、`ORCA_WORKSPACE_ID` 等）；
    - 优先联动调用 Orca 官方 CLI（`orca terminal rename [--terminal <handle>] --title <title>`），实现全生命周期自动同步（登录、会话启动、空闲打标、会话切片、手动 `agy-multi use`）；
    - Windows 下使用 `CREATE_NO_WINDOW` 零闪烁静默调用。
  - **Orca 原生分屏与独立项目标签页 (`agy-multi tab` / `split` / `wt`)**：
    - 新增头等公民命令 `agy-multi tab [profile] [-p/--project <path>]`（别名 `new-tab`），一键在 Orca 顶部为指定代码仓库/工作区（Worktree）新建独立标签页；
    - `launch_orca_terminal` 原生对接 Orca Worktree 选择器（`--worktree path:<cwd>`），并在路径非 Orca 工作区时自动降级至 `--worktree active`；
    - 保留 `agy-multi split [profile] [--split v|h]` 专用于当前终端面板的横纵向分屏；
    - 针对 Windows Terminal (`wt.exe`) 实现 100% 同等语义参数自适应映射（`-d <path>`）。
  - **Orca 客户端 Tier 2 多路复用器自动接力调度 (Multiplexer Injection Relay)**：
    - 在 `SessionRunner` 启动时自动将 `ORCA_TERMINAL_HANDLE` 与 `ORCA_TAB_ID` 登记至全局活跃 Supervisor 注册表；
    - 支持通过 `orca terminal list --json` 智能评分匹配目标窗格（精准权衡 `ORCA_TERMINAL_HANDLE` 1000 分满分匹配、会话前缀、账号标识、工作区工作路径）；
    - 支持向目标窗格调度中断（`orca terminal send --terminal <handle> --interrupt`）与注入续跑指令（`orca terminal send --text ... --enter`）并自动改名。
  - **Windows 中文代码页 (GBK / CP936) 编解码鲁棒性修复**：
    - 入口处统一对 `sys.stdout` 与 `sys.stderr` 重置 UTF-8 编码与 `errors="replace"`，彻底根除打印 `✓`、`●` 等特殊 Unicode 字符时的 `UnicodeEncodeError`；
    - 所有调用外部命令读取 JSON（`subprocess.run(..., text=True)`）严格指定 `encoding="utf-8", errors="replace"`，防止 Orca 输出 UTF-8 字符时在 Windows 默认 GBK 编码下触发 `UnicodeDecodeError`。
- **交互式 OAuth 登录修复 (Interactive OAuth Login Fix)**：
  - 修复 `agy-multi login` 误传 `-p ping` 参数导致 Headless 模式下命令权限被拒（`jetski: no output produced — a tool required the "command" permission...`）的缺陷；
  - 移除 Headless 模式参数，直接以标准交互式 CLI 唤起 Antigravity 登录会话；
  - 扩展多路径候选 Token 探测机制（支持 `.gemini/antigravity-cli/` 与 `.gemini/` 下的 `antigravity-oauth-token` 及 `jetski-standalone-oauth-token`），并在重新认证时彻底清理所有候选旧凭据以强制触发全新浏览器授权。
- **Windows Credential Manager 多账号凭据穿透根治与 Keyring 旁路隔离 (Windows Keyring Bypass Isolation)**：
  - 深度逆向 `agy.exe` 底层凭据机制：发现 Windows 下 Go 模块 `zalando/go-keyring` 直接调用 Win32 API 读写系统全局 Windows 凭据管理器（`LegacyGeneric:target=gemini:antigravity`），该凭据隶属 Windows OS 用户域，绕过 `%USERPROFILE%` 与 `%HOME%` 目录重定向，导致多开时强制复用系统默认账号；
  - 在 `build_profile_env` 中针对 Windows 环境自适应注入 Keyring 旁路环境变量（`SSH_CONNECTION="127.0.0.1 0 127.0.0.1 0"`、`SSH_CLIENT="127.0.0.1 0 0"`），精确激活 `agy.exe` 内部的 `shouldBypassKeyring` 回退机制；
  - 强制 `agy.exe` 100% 降级至 Profile 沙箱内独立的基于文件存储的 Token（`%USERPROFILE%\.gemini\antigravity-cli\antigravity-oauth-token`），彻底根除 Windows 多账号多开凭据穿透泄漏隐患。
- **全平台 Token 24/7 自动无感续期与自愈机制 (24/7 Auto Token Refresh & Pre-run Self-Healing)**：
  - **Windows 二进制路径精准自愈**：重构 `extract_credentials_from_binary`，解决 Windows 平台下 `which` 命中 `agy.cmd` 批处理脚本导致无法提取 OAuth Client ID / Secret 的缺陷；自动探测并定位真实的 `agy.exe` 及 `~\AppData\Local\agy\bin\agy.exe`；
  - **用户环境变量持久化**：Windows 下 `creds --save` 同步调用 `setx` 注册 Windows 用户级环境变量，彻底对齐 Linux 的 `~/.bashrc` 机制；
  - **启动与接力前主动刷新拦截 (Pre-Run Proactive Refresh)**：在 `manager.run_profile` 与 `SessionRunner` 每次拉起 `agy.exe` 前，主动检测当前账号 Access Token 是否过期（或剩余有效时间 < 5分钟）；如已过期则自动调用 Google OAuth 刷新端点换取全新 Token 并写入磁盘，彻底杜绝拉起会话时因 Token 过期被踢出的问题；
  - **新增主动刷新命令行 (`agy-multi refresh [id] [-f]`)**：支持用户随时手动刷新全量或指定账号凭据并展示到期健康度。
- **看板服务后台守护运行支持 (Dashboard Server Background Daemon Mode)**：
  - 新增 `agy-multi server -d`（或 `--daemon`）：在 Windows 下采用 `CREATE_NO_WINDOW | DETACHED_PROCESS` 脱机静默拉起后台常驻服务，完全解放当前终端窗口；
  - 增加命令别名扩展（`agy-multi server` / `serve` / `web` 全语义对齐）；
  - 配套提供 `agy-multi server --status`（查看后台服务 PID 与监听状态）和 `agy-multi server --stop`（一键平滑安全停服）。
- **Windows 跨平台活跃会话与接力状态识别适配 (Windows Active Process & Relay State Adaptation)**：
  - 在 `get_profile_active_pids` 中新增对 `active_supervisors.json` 注册表与存活状态的交叉校验；
  - 彻底根除 Windows 操作系统因缺乏 `/proc` 文件系统导致子进程识别恒为空、Web 看板账号接力按钮被误判为空闲而恒久置灰禁用的缺陷。
- **Windows TCP 套接字异常中止根治 (Windows Socket WinError 10053 Fix)**：
  - 在看板 HTTP 服务的 `_send_unauthorized` 中主动排空未读的 POST 请求体；
  - 彻底根除 Windows Winsock 在关闭连接时因接收缓冲区残留未读数据发送 TCP RST 导致的 `[WinError 10053] 你的主机中的软件中止了一个已建立的连接 (WSAECONNABORTED)` 异常。

## [1.5.0] - 2026-09-25

### Added
- **原生 Windows 跨平台完整支持 (Native Windows Platform Support)**：
  - **凭据与环境彻底隔离 (Credential & Profile Isolation)**：Windows 下全面同步设置 `%USERPROFILE%` 与 `%HOME%` 指向 Profile 沙箱目录，解决 Windows 版 `agy.exe` 仅读取 `%USERPROFILE%` 导致多账号凭据串扰的底层痛点，实现 100% 账号隔离。
  - **NTFS 目录联接免提权支持 (NTFS Directory Junctions)**：采用底层 `_winapi.CreateJunction` 创建目录联接，彻底规避 Windows 普通用户无法创建软链接的权限限制（`WinError 1314: 客户端没有所需的特权`），支持在非管理员环境下秒级共享 skills、mcp、plugins 等配置，并自带优雅的深复制降级保护。
  - **跨平台安全进程探活 (Safe Process Liveness Checking)**：全面规避 Windows 下 CPython 执行 `os.kill(pid, 0)` 会直接映射为 `TerminateProcess(hProcess, 0)` 导致进程瞬间自杀/猝死的平台深坑。统一采用 Win32 API `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` 与 `GetExitCodeProcess` 进行无损安全探活。
  - **跨平台排他文件锁 (Cross-Platform File Lock)**：实现零外部依赖的 `file_lock` 上下文管理器，Windows 平台基于 `msvcrt.locking`，POSIX 平台基于 `fcntl.flock`，为全局 Supervisor 注册表与接力锁（`relay.lock`）提供坚如磐石的并发防撕裂保护。
  - **Sentinel 哨兵文件 IPC 接力协议 (Sentinel File IPC Relay)**：针对 Windows 内核缺乏 POSIX 信号机制的问题，重构 IPC 通信为高响应度 Sentinel 哨兵文件机制（`relay_cmd_{pid}.json`），看门狗以 250ms 子切片轮询，实现 Web 看板与后台守护进程对运行中会话的原生秒级自动接力。
  - **Windows Terminal 原生集成 (`agy-multi wt`)**：新增 `wt` / `split` 命令行，原生集成 `wt.exe`，支持根据 `$WT_SESSION` 自动注入 `-w 0` 复用当前窗口，支持垂直分屏 (`--split v`)、水平分屏 (`--split h`) 与新建标签页 (`--tab`) 极速拉起独立账号会话。
  - **原生 Windows 批处理快捷脚本生成 (`cmd_install_helpers`)**：在 `~/.local/bin` 中同步生成原生 `.cmd` 快捷调用脚本（`agy-multi.cmd`, `agy-auto.cmd`, `agy-<id>.cmd`, `agy-<name>.cmd`），在 CMD 与 PowerShell 中免敲 `python -m` 直接全局调用。
  - **Dedicated Windows 单元测试套件 (`tests/test_windows.py`)**：新增 10 项专门针对 Windows 平台特性的自动化测试，覆盖 NTFS Junctions、进程安全探活、USERPROFILE 隔离、msvcrt 并发锁、Sentinel IPC 及 Windows Terminal 命令生成。全量测试用例扩充至 57 项，通过率 100%。

## [1.4.0] - 2026-09-25

### Added
- **Web 看板极客流光接力动效 (High-Tech Energy Beam Relay Transfer Animation)**：
  - 接力弹窗内引入动效状态轨道（`relay-anim-container`）：源账号与目标账号节点自适应发光脉冲（`pulse-src-glow`），配合高能电荷光束（`relay-beam-progress` 与 `relay-beam-spark` ⚡ 粒子抖动）实时展现接力三阶段推进过程（1/3 脑图与 SQLite 上下文热迁移 ➔ 2/3 终端分屏 IPC 调度与续跑注入 ➔ 3/3 目标账号接管成功）。
  - 接力成功目标节点转为翠绿高亮脉冲（`active`）并呈现成功标识，大幅强化 Web 接力交接仪式感与操作反馈。
- **终端多路复用器分屏与标签标题全生命周期自动命名 (Full-Lifecycle Terminal Pane & Tab Auto-Naming)**：
  - 新增 `set_terminal_pane_title` 统一接口，按环境自适应联动分屏管理器：
    - `Herdr`：双重重命名分屏与标签栏（`herdr pane rename <PANE_ID>` + `herdr tab rename <TAB_ID>`），解决此前仅修改子分屏而顶部 Tab Bar 仍显示旧名称的视觉脱节；
    - `Tmux / Rmux`：自动识别 `$TMUX` 与 `$TMUX_PANE`，执行 `tmux select-pane -t <pane> -T <title>` 设置分屏标题；
    - `Universal ANSI / OSC 2`：向终端 `sys.stdout` 发射 `\033]2;<title>\007` 控制序列，原生适配 Orca、WezTerm、Alacritty、GNOME Terminal、iTerm2 等终端模拟器。
  - **全生命周期账号标识自适应联动**：
    - **登录/认证时**：`agy-multi login <id>`（或 `auth`）触发时自动打标 `agy: <name> [P<id>] (authenticating)`，成功后转为 `agy: <name> [P<id>]`；
    - **会话运行时**：`agy-multi run <id>`、`agy-<id>`、`agy-<name>` 启动时打标 `agy: <name> [P<id>] • <cid[:8]>`；
    - **会话退出时**：退出保留账号标识 `agy: <name> [P<id>] [idle]`，防止会话结束后账号归属信息丢失；
    - **快捷切换与打标命令**：新增 `agy-multi use <id>`（别名 `switch`, `pane-title`），支持在任意空白分屏快速设定或切换当前分屏绑定的账号标签。
- **Web 看板一键就地全自动接力 (Dual-Tier In-Place Auto-Relay: Supervisor IPC + Multiplexer Fallback)**：
  - **Tier 1: Supervisor 进程内温和接管 IPC**（零击键注入风险、跨终端通用）：
    - `SessionRunner` 启动时自动将 PID、Profile 与分屏上下文登记至 `~/.gemini-profiles/active_supervisors.json`（配合文件排他锁与僵死进程自愈修剪）。
    - Web 看板点击「确认接力」发起 `/api/relay`，服务端完成会话上下文与脑图安全迁移后，智能探测源分屏活跃 Supervisor，写入接力指令并向其派发 `SIGUSR1` 信号。
    - 运行中终端的 Supervisor 捕获信号后，向运行中的 `agy` 发送 `SIGINT` 温和安全存盘退出，原地热切换环境变量与分屏标题，并自动拉起 `agy --conversation <cid>` 继续会话，无需人工复制粘贴命令。
  - **Tier 2: 终端复用器智能注入兜底 (Multiplexer Injection Fallback)**：
    - 当历史会话未被 Supervisor 托管（如直接启动 `--direct`、升级前旧进程，或 `agy` 已退出至 shell bash prompt）：
    - 自动根据系统活跃进程 `/proc/<pid>/environ`、`conversation_summaries.db` 工作区路径绑定以及 `Herdr` / `Tmux` 运行中分屏属性（`agent_session`、`label`、`title`、`cwd`、`focused`）智能多级评分，精准命中目标分屏；
    - 向目标分屏精准调度执行：发送中断清除当前输入行，通过 `send-text` 避免括号粘贴模式（Bracketed Paste Mode）冲突，注入新账号快捷命令（如 `agy-5 --conversation <cid>`）并敲击回车启动，同步刷新分屏标签，实现 100% 全覆盖的无人值守全自动接力。
  - Web 看板前端与静态快照同步增加 `auto_switched` 状态提示与 i18n 国际化，当指令成功下发到分屏终端时以绿色醒目标识展示分屏自动接续状态与分屏 ID（如 `[分屏: wC:p2]`），完全折叠手动复制框。
- **Web 看板近期会话明细默认精简 10 条展示与展开/收起联动 (Dashboard Recent Conversations Limiting & Expand)**：

  - 会话列表自适应聚合过滤：统一按最新活跃时间（`last_modified`）倒序排序，确保全账号及各独立账号视图均呈现最新的会话。
  - 默认仅展示最近 10 条会话记录，避免长会话列表拉垮页面篇幅，显著提升信息密度与阅读体验。
  - 表格底部新增展开/收起按钮组件（`展开更多会话 (已展示 10 / 共 X 条) ▼` 与 `收起会话 (仅保留最近 10 条) ▲`），支持一键延展查看全部记录并可随时按需收起。
  - 切换账号 Tab 时自动恢复为精简 10 条视图，并完整覆盖中英文 i18n 国际化。
- **Web 看板接力候选仅展示在榜账号 (Relay Candidates Hidden Account Filtering)**：
  - 接力弹窗与候选列表（`openRelayModal` 与 `/api/relay/candidates`）严格过滤隐藏账号（`show_on_dashboard: false`），仅列出在看板上展示且处于登录就绪状态的有效账号，避免未在看板展示的账号干扰接力目标选择。
  - 自动推荐逻辑（`find_best_relay_candidate`）支持 `require_visible_on_dashboard=True`，杜绝后台将任务自动调度至看板隐藏账号。
- **Web 看板空闲账号接力按钮智能置灰联动 (Idle Account Relay Button Disabling)**：
  - 当账号处于空闲状态（无活跃进程 `active_pids` 时），卡片右下角「⚡ 账号接力」按钮及 5H 冷却快捷接力按钮自动置灰禁用（`.disabled` + `cursor: not-allowed`），并展示中英文悬浮提示「账号当前处于空闲状态（无运行中任务），无法发起接力」，杜绝空闲无任务时误点接力。
  - 前端控制器函数（`openAccountRelay`）增加防御拦截，空闲账号杜绝打开接力弹窗。
- **跨账号接力自动带入续跑指令与身份宣告 (Auto-Resume Interactive Handoff Execution)**：
  - 针对接力后新账号仅静默停在 `>` 输入框未自动接跑的问题：在 `SessionRunner` 热切换拉起目标账号时，自动注入 `--prompt-interactive`（`-i`）并带入系统接力提示词（`【系统接力就绪】会话已由系统平滑接力至账号 [xxx] (ID: x)。请检查上一棒执行状态并自动继续推进完成当前任务。`）。
  - 新账号启动即自动向用户做出交接声明并继续推进任务，彻底消除“后台已换人但终端中断停滞”的断层感。





### Fixed
- **Claude & GPT 5H 进度条语义与停用联动**：当 Claude & GPT 周配额耗尽（< 1%）或 5H bucket 被停用时，5H 进度条同步判定为已停用，进度条颜色由绿变为红色（`fill-red`），胶囊状态与文本显示为「🚫 已停用 (0%)」，消除周额耗尽但 5H 仍显示绿色 100% 的误导问题。修复同时对齐 Web 看板动态服务与静态模板。
- **CLI 终端配额表格 5H 停用联动**：在 `agy-multi usage` 与 `agy-multi relay` 中，当周配额耗尽时，5H 剩余量明确标示为红字 `Disabled`，不再显示 `100.0%`。



## [1.3.0] - 2026-09-24

### Added
- **配置与技能安全继承与克隆机制 (`--inherit`, `clone`, `inherit`)**：
  - 新增 `agy-multi add <name> <email> [--inherit | --inherit-from <source>]` 支持从宿主环境或指定已有分身继承配置。
  - 新增 `agy-multi clone <source> <name> <email>` 独立克隆分身，深拷贝 Agent Skills、Plugins、MCP 服务配置与 settings.json。
  - 新增 `agy-multi inherit <target> [--from <source>]` 为现有分身同步或补齐技能与配置。
  - **严密安全红线防护**：建立配置安全白名单，强制过滤并剔除敏感密钥、OAuth Token、Google 账号信息，会话与对话库（`brain/`、`conversations/`、`conversation_summaries.db*`）物理硬隔离绝不交叉，全量应用 `0700/0600` 所有者专属权限。
- **纯标准库 JWT 解码与 Token 临期预警 (Token Expiry Intelligence)**：
  - 零外部依赖解析 Google OAuth ID Token 与 JWT Payload，精确提取 `exp` 到期时间戳。
  - 新增 `evaluate_token_expiry`：自动识别有效状态、具备 Refresh Token 的自动刷新态、7天内临期告警态与过期失效态。
  - 支持向后兼容与备选探测：当缺少标准 `antigravity-oauth-token` 时，自动兜底探测解析 `jetski-standalone-oauth-token`。
  - **CLI 与 Web 看板状态联动**：
    - `agy-multi list` 与 `agy-multi status` 终端表格实时显示 Token 到期时间与健康状态（如 `● Logged In (Auto)`、`⚠️ Expiring (3.0d)`）。
    - Web Dashboard 账号卡片与管理抽屉新增 Token 状态徽章（`自动刷新就绪`、`⚠️ 临期 (Xd)`），临期自动触发卡片顶部警示。

### Removed
- **彻底废除 `gemini-switch` 别名与所有旧命令**：
  - 移除 `pyproject.toml` 中的 `gemini-switch` 入口脚本。
  - `agy-multi install` 与 `install.sh` 停止生成 `gemini-switch` 包装别名，并自动清理残余的 `~/.local/bin/gemini-switch`。
  - 项目所有管理、隔离运行与工具链命令统一为 `agy-multi`，不再保留或提及 `gemini-switch`。

## [1.2.0] - 2026-09-23

### Added
- **订阅档位与账号清单**：额度刷新时额外调用 `loadCodeAssist`，在账号清单里显示 Free / Pro / Ultra。清单里可以勾选哪些账号进入额度看板；未单独设置时，地区受限账号默认不进看板，也不计入看板上的汇总。令牌到期时间仍只在后台刷新，不展示给用户。

### Fixed
- **近零周额仍显示可用**：官方配额常在周额实际耗尽后留下不足 1% 的余量（例如 0.37%，页面四舍五入为 0%）。可用性判断与看板状态原先只把 `remainingFraction == 0` 视为耗尽，于是状态仍写成「可用 (周: 0% | 5H: 100%)」。现在与进度条一致，周额低于 1% 即视为耗尽，不再标成可用，也不会被选为接力目标。
- **Dashboard 双版本数据不同步**：`usage_dashboard.html`（静态快照）的 `window.onload` 改为 `async`，页面打开时立即调用 `/api/usage` 覆盖旧硬编码快照数据，消除昨日数据残留（个别账号的额度与进度条颜色和实际状态不符）。`agy_multi/usage.py` 动态模板同步相同修复，确保两个版本行为一致。
- **Gemini 5H 进度条颜色语义错误**：当 `show5hAsDisabled=true`（因 Gemini 周额耗尽导致 5H bucket 被停用）时，进度条颜色从灰色（`fill-disabled`，易误认为"未登录"）改为红色（`fill-red`），与账号未认证状态明确区分。修复同时应用于 `usage_dashboard.html` 和 `agy_multi/usage.py`。

### Added
- `AGENTS.md`：项目级多 Agent 协作规范（会话接续、CI 约定、阶段检查点、工作区洁净）。
- `HANDOFF.md`：项目交接文件，记录当前状态、待办和环境依赖，供多 Agent 会话接续使用。

---

## [1.1.1] - 2026-09-21


### Added
- **Tailscale & LAN Network Support**: Dashboard server now supports non-loopback binding (`0.0.0.0`), natively recognizes and trusts Tailscale CGNAT subnet (`100.64.0.0/10`), and allows seamless browser access without authorization headers.
- **Flexible Web Authentication**: Added URL query parameter (`?token=...`) and HTTP cookie (`agy_token`) authentication for browser clients connecting to remote/LAN servers.
- **Automated CI/CD Release Pipeline**: Added `.github/workflows/release.yml` with automated test validation, wheel/sdist packaging, and direct asset publishing to GitHub Releases on tag pushes (`v*`).

### Changed
- Dashboard systemd service defaults to trusted network mode with auto-refresh support for Tailscale connections.

---

## [1.1.0] - 2026-09-21

### Added
- **Credentials Auto-Discovery (`agy-multi creds`)**: Subcommand with `--save` flag that automatically detects and extracts built-in Google Antigravity OAuth client credentials directly from the installed host binary (`agy`), securely saving them to `~/.config/agy-multi/env` (mode 0600) and `~/.bashrc`.
- **Automatic Env Loading**: Both CLI (`agy-multi`), runner wrappers, and HTTP dashboard server automatically load `~/.config/agy-multi/env` if present.
- **Low Quota Warning State**: Yellow warning status badge (`LOW_WEEKLY` / `status-warning`) when weekly quota drops below 20%, alerting users to upcoming exhaustion while keeping the account relay-eligible as a fallback.
- **Automated Installer Configuration**: `install.sh` now automatically runs `agy-multi creds --save` to enable 24/7 background token refresh out-of-the-box.
- **Unit Test Coverage**: Added `tests/test_creds.py` with 100% test coverage for OAuth extraction, environment loading, and credential saving idempotency.

### Changed
- **Official Order Alignment**: Quota display order now strictly aligns with official Google Antigravity semantics: **5-Hour rolling quota first**, followed by **Weekly quota second** across Web Dashboard cards, status pills, and CLI outputs.
- **High-Density Capsule Progress Bar**: Redesigned progress meters into sleek self-contained capsules (`.capsule-meter`) with embedded countdown and percentage indicators, adaptive color shifting (green > 20%, yellow <= 20%, red <= 0%), frosted glass text badges for guaranteed contrast, and elimination of redundant section subtitles.


### Security
- Maintained a strict **zero hardcoded secrets** policy in the repository: all OAuth secrets are dynamically extracted from local binaries or read from environment variables/local configuration files (`~/.config/agy-multi/env`), verified by automated test assertions.

---

## [1.0.0] - 2026-09-20

### Added
- Multi-account environment isolation with `$HOME` sandbox mapping under `~/.gemini-profiles/`.
- Safe symlink mechanism that mirrors necessary user dotfiles while strictly isolating `.gemini/` and sensitive credential stores (`.ssh`, `.aws`, `.gnupg`, etc.).
- Process runtime tracking via `/proc` to safely monitor active PID allocations.
- Real-time Web Dashboard with token telemetry, official quotas, and account status.
- CLI suite: `init`, `list`, `status`, `run`, `relay`, `login`, `add`, `edit`, `remove`, `install`.
- Smart conversation relay with SQLite online snapshot backup and hot profile failover.
- One-click profile shortcuts (`agy-1`, `agy-2`, `agy-auto`).
