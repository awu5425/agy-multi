# agy-multi

> 告别 5 小时配额墙，会话永不中断。

专为 Google Antigravity CLI (`agy`) 打造的并发多账号隔离与实时用量看板。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://python.org)
[![Platform: Linux | Windows | macOS](https://img.shields.io/badge/Platform-Linux%20%7C%20Windows%20%7C%20macOS-green.svg)](https://github.com/awu5425/agy-multi)
[![Release](https://img.shields.io/github/v/release/awu5425/agy-multi?color=green)](https://github.com/awu5425/agy-multi/releases)
[![Tests](https://img.shields.io/badge/tests-158%20passed-brightgreen.svg)](tests)
[![GitHub stars](https://img.shields.io/github/stars/awu5425/agy-multi?style=social)](https://github.com/awu5425/agy-multi)

[English](README.md) | [简体中文](README_zh.md)

---

![agy-multi 看板预览](docs/assets/dashboard_preview.png)

> 🎬 **演示**: *配额耗尽瞬间，`agy-auto` 秒级无缝交接活跃会话至下一个账号 — 30 秒演示动图制作中。*

---

## 核心痛点

你正沉浸在长达 40 分钟的深度代码重构中。Gemini 突然撞上了 5 小时滚动配额墙。此时你只有两个选择：干等倒计时结束，或者新开一个会话把所有上下文重新解释一遍。

**agy-multi 给你第三种选择。** 让每个 `agy` 会话运行在独立的账号沙箱中。一旦当前账号配额耗尽，看门狗会优雅地将你的活跃会话 — 对话历史、上下文、Brain 产物全部完整保留 — 自动交接给下一个账号。同一个终端窗口，零上下文丢失。

---

## 核心特性

- 🔄 **配额看门狗 + 自动接力** — 后台监控官方 5 小时滚动配额；配额耗尽瞬间安全中断，利用 SQLite 官方 Online Backup API 逐页备份，并在同一终端自动唤醒最空闲账号继续执行。
- 📊 **实时用量监控看板** — 5 小时 / 周配额进度条与精确到秒的重置倒计时，包含 Read / Write / Cache / Thinking 多维视角的 Token 消耗趋势，GitHub 风格活跃度日历，中英文一键切换。
- 🔒 **真正的单账号隔离沙箱** — 每个 Profile 拥有独立的 OAuth Token、会话日志与 SQLite 数据库（Windows 同步重定向 `USERPROFILE` 与 `HOME`）；多终端并发绝无锁冲突。默认严格排除敏感目录（`.ssh`, `.gnupg`, `.aws`, `.azure`, `.kube`, `.docker`）。
- 🪟 **原生 Windows、Windows Terminal 与 Orca 客户端深度集成** — 无需管理员权限的 NTFS 目录联接 Junction (`_winapi.CreateJunction`)、Win32 原生进程监控、跨平台 Sentinel 哨兵文件 IPC、终端分屏/新建标签 (`agy-multi split` / `wt`)、分屏标题全自动打标 (`agy-multi use` / `title`) 与 `.cmd` 快捷脚本生成。
- 🖥️ **兼容任意终端与多路复用器** — 原生适配 Orca 客户端、Windows Terminal、Herdr、Tmux、PowerShell、CMD、VS Code 内置终端等。

*独立的社区开源项目 — 与 Google 无官方关联。详见 [免责与合规声明](#免责与合规声明)。*

---

## 快速上手 (2 分钟)

### 1. 安装与初始化

**Linux / macOS:**
```bash
git clone https://github.com/awu5425/agy-multi.git
cd agy-multi
./install.sh && agy-multi init
```

**Windows (PowerShell / 命令提示符 CMD / Windows Terminal / Orca):**
```powershell
git clone https://github.com/awu5425/agy-multi.git
cd agy-multi
pip install -e .
agy-multi init
```

向导会自动将你现有的 Antigravity 登录态导入为 Profile 1（主账号），引导添加副账号，并在 `~/.local/bin` 中注册全局快捷别名（Linux/macOS 下为 `agy-1`, `agy-2`, `agy-auto`，Windows 下同步生成原生 `.cmd` 脚本）。

### 2. 启动带看门狗守护的会话

```bash
agy-auto                                            # 推荐：自动选取最空闲账号启动，配额耗尽自动接力
agy-1                                               # 启动指定 profile
agy-coder -p "审查本仓库中未解决的 TODO"              # 原生 agy 参数均可透传
```

**Windows Terminal / Orca 客户端快速分屏与新建标签页：**
```powershell
agy-multi split coder --split v    # 垂直分屏打开 coder 账号（自适应 Orca 或 Windows Terminal）
agy-multi split coder --split h    # 水平分屏打开 coder 账号
agy-multi split coder --tab        # 在新标签页打开 coder 账号
agy-multi use                      # 为当前终端分屏/标签页自动打上活跃账号名称（Orca/Herdr/Tmux/ANSI）
```

### 3. 查看配额与用量

```bash
agy-multi status    # 查看各账号配额、看门狗策略与下一个接力候选
agy-multi serve     # 本地 Web 看板 → http://127.0.0.1:8989
```

### 4. 24/7 后台自动续期与凭证守护 (`agy-multi creds`)

Google OAuth 访问令牌默认有效期为 1 小时。当账号处于空闲静置状态时，Token 到期会导致看板提示“凭证已到期”。`agy-multi` 提供了开箱即用的零配置解决方案：

```bash
agy-multi creds           # 检查当前凭据状态，或测试从本地 agy 二进制自动提取
agy-multi creds --save    # 自动提取官方 OAuth 凭据并写入 ~/.config/agy-multi/env 与 ~/.bashrc
```

- **无需手动申请 GCP 项目**：直接复用本地 Antigravity 客户端内置的官方凭据。
- **纯净开源、零密钥泄露**：Git 仓库内零硬编码密钥，所有凭据提取与配置均在用户本地运行（文件权限 `0600`）。
- **全链路自动加载**：CLI 命令行、快捷脚本（`agy-auto`, `agy-1` 等）、Web 看板以及 systemd 守护进程均会自动加载 `~/.config/agy-multi/env`，实现全天候静默刷新。

---

## 接力机制工作原理

1. **启动与就绪** — `agy-auto` 依据可用配额综合评分，自动选出最优空闲账号启动。
2. **运行时看门狗** — 后台监控以 **180s** 间隔轮询配额（与 **10s** 的本地 FD/标题/哨兵文件检测解耦）；当剩余配额 ≤ 设定的保留缓冲值（默认 0%，推荐 5%）时触发交接。若关闭自动接管（`agy-multi config --no-auto-relay` 或在看板设置关闭），则会彻底跳过启动前与后台配额轮询，避免冷启 `agy -p /usage` 诱发风控，同时保留本地会话追踪、标题更新与看板手动接力。
3. **防风控配额缓存与熔断退避** — 配额查询跨进程共享原子写入（`0600`）的 `.agy_multi_quota_cache.json`（**180s TTL**），配合按账号 single-flight 锁、`max_workers=2` 并发上限、`loadCodeAssist` **6 小时**订阅缓存，以及 CLI `/usage` 返回完整组别时跳过冗余 `fetchAvailableModels`。一旦触发 `VALIDATION_REQUIRED`（`403`）或 `HTTP 429`，立即熔断后续 host/endpoint 请求并分别退避 **10 分钟** / **5 分钟**（状态标为 `VERIFICATION_REQUIRED`，自动排除出接力目标，重新登录刷新 Token 后自动解除）。Web 看板自动刷新周期为 **60s**（标签页切回 `visibilitychange` 30s 内节流）。
4. **优雅保存** — 进程安全中断保存，随后通过 SQLite 官方 Online Backup API 逐页备份数据库。绝无 WAL 损坏，拒绝粗暴的文件直接复制。
5. **智能目标优选** — 仅筛选当前活跃 PID 为 0、在看板可见（`show_on_dashboard`）且未处于安全验证/地区受限状态的空闲账号；正在其他终端忙碌的账号绝不会被误选。
6. **无缝重载与跨项目隔离** — 会话数据库、元数据与 Brain 产物平滑迁移并在同一终端窗口直接拉起；通过常驻 `/presence/<cid>.lock` 会话锁与工作区路径严格绑定当前进程会话，杜绝多项目并发或 5H 停顿时误切其他项目会话或跨分屏劫持。若最近活跃记录为只读子代理（如 `research` subagent），接力会自动沿 `parent_conversation_id` 回溯至顶层主会话。
7. **安全退出** — 在等待冷却期间，若发现会话已在其他地方被接管，supervisor 将以状态码 0 干净退出，杜绝脑裂。

> 每次接力均获取排他性跨平台文件锁（Windows 下基于 `msvcrt.locking`，POSIX 下基于 `fcntl.flock` 控制 `relay.lock`），即使多个触发源同时激活也绝不发生竞态。

---

## 监控看板

```bash
agy-multi serve                                        # 仅限本地访问 (默认 127.0.0.1:8989)
agy-multi serve --port 8989
agy-multi serve --host 0.0.0.0 --port 8989 --token YOUR_SECURE_TOKEN  # 局域网 / 远程访问
```

- **配额一览（官方顺序对齐）** — 严格对齐官方展示逻辑：优先显示 **5 小时滚动配额**，随后显示 **周配额**，精确到秒的重置倒计时；🧠 Claude & GPT 周配额进度与耗尽预警。
- **高密度紧凑布局** — 重置倒计时胶囊气泡（Countdown Pill）深度融合至配额进度条（Quota Meter）内部，消除独立多余高度，卡片垂直信息密度显著提升。
- **智能预警机制** — 当周配额低于 20% 时，状态栏呈现醒目的黄色预警徽标（`LOW_WEEKLY`），兼具低额度提醒与自动接力兜底能力。
- **Token 深度分析** — 趋势曲线支持总计 / 按模型 / 读·写·缓存 / 思考·输出视图，线性 ↔ 对数刻度自由切换，GitHub 风格活跃度日历支持悬浮查看明细（Prompt / 缓存 / Thinking / Output / 主机分布 / 请求次数）。
- **跨主机用量聚合（主动 Pull）** — 支持通过局域网、Tailscale、WireGuard 或 SSH 隧道主动拉取其他主机（Windows / macOS / Linux 上的 Antigravity Desktop、IDE 或 CLI）的本地只读用量统计，在看板提供全主机合并视图、单机标签与悬停主机分布。
- **一键接力** — 点击任意活跃账号卡片上的 🚀 接力 按钮即可立即迁移当前运行中的项目会话（同一账号并发运行多个项目时支持在弹窗内按 `[项目 · 分屏]` 选择目标会话）。
- **设置面板** — 配额保留缓冲滑块（0–50%，步长 0.5%）、自动接管开关、实时保存生效。
- **接力生命周期图** — 全屏查看 5 阶段交接时序流程图。
- **终端导出** — `agy-multi usage`，支持 `--csv`、`--html`、`--json` 静态导出。

### 跨主机用量聚合（Desktop + CLI）

如果你的账号同时在另一台机器上消耗（例如 Windows PC 上运行 Antigravity Desktop），可以把该机器的真实 Token 消耗主动拉取到主看板合并展示，无需同步任何账号凭证或对话正文：

```bash
# 1. 在远端主机（如运行 Antigravity Desktop / CLI 的 Windows PC）上：
agy-multi peer export                                              # 预览本机自动识别的 Desktop / IDE / CLI 统计
agy-multi serve --host <远端内网或Tailscale_IP> --port 8989 --token <随机TOKEN> -d  # 仅绑定内网 IP 后台运行

# 2. 在主看板主机上登记并拉取：
agy-multi peer add win-pc http://<远端IP>:8989 --label "Windows PC" --token <同上TOKEN>
agy-multi peer sync                                                # 随时手动触发立即同步
```

- **只读且隐私安全**：`GET /api/usage/export` 以只读模式扫描本地 SQLite（带 mtime/WAL 增量缓存），仅返回按天聚合的 Token 与模型计数——不传对话原文、不读 OAuth 凭证、不调用 Google 外部接口。
- **休眠/离线不丢数**：主看板将每个远端节点的最新快照原子落盘缓存（`0600`）；远端 PC 关机或休眠时无缝沿用缓存，历史曲线不塌陷，且过期的 5 小时窗口会自动归零衰减。

> 🔐 **安全性**：默认仅监听本地回环地址；一旦绑定非 127.0.0.1 地址，所有端点（包括 GET）均强制要求鉴权。未指定 `--token` 时将自动生成高强度 Token 并打印在控制台。OAuth 凭据与远端缓存文件权限为 `0600`，目录权限为 `0700`；远端 Token 强制脱敏，绝不出现在 `/api/usage`、`/api/peers`、`/api/config` 或看板 HTML 中。


---

<details>
<summary><b>🧩 多终端并发工作流示例</b></summary>

在任意终端环境中多开会话（普通标签页、IDE 分屏终端、Windows Terminal、tmux / zellij）：
- **终端 1** — `agy-1`：核心代码编写与重构
- **终端 2** — `agy-2`：并发运行测试与 Code Review
- **终端 3** — `agy-3`：技术调研与系统架构设计

每个会话独立消耗各自账号的 Pro 配额，拥有独立的 SQLite 数据库 — 彻底杜绝锁冲突与跨账号速率限制拥堵。

</details>

<details>
<summary><b>⌨️ 完整命令速查</b></summary>

```bash
agy-multi list | ls                  # 查看所有 profile、鉴权状态与活跃 PID
agy-multi login 1                     # 针对指定账号执行 Google OAuth 授权
agy-multi add coder coder@ex.com -d "重构负责人"
agy-multi edit 2 --name coder-pro --email newcoder@ex.com
agy-multi clone 1 newcoder           # 克隆 Profile 配置（skills/mcp/settings，采用免提权 Junction 或软链）
agy-multi inherit 2 --from host      # 向已有 Profile 同步 skills/mcp/plugins/settings（保留已有 OAuth Token）
agy-multi remove 2 [--delete-data]   # 从注册表安全移除账号并刷新快捷脚本（别名 rm/del）
agy-multi run [profile]               # 启动账号会话（等同于 agy-auto）
agy-multi tab [profile] [-p DIR]       # 在 Orca 或 Windows Terminal 新建项目独立标签页启动
agy-multi split [profile] [--split v|h] # 在 Orca 或 Windows Terminal 分屏窗格中启动
agy-multi use [profile]               # 将当前终端分屏/标签页重命名为指定账号（别名 title/switch）
agy-multi relay                       # 智能自动接力当前活跃会话
agy-multi relay --to 2                # 定向接力至指定账号
agy-multi relay <cid> --from 1 --to 2 # 显式跨账号迁移指定会话
agy-multi relay --no-exec             # 仅同步会话与 Brain 数据，不启动 agy
agy-multi relay --list-candidates     # 列出各候选账号的配额得分、5H 状态与空闲情况
agy-multi refresh [id] [-f]           # 检查 Token 健康度并主动刷新即将过期的凭据
agy-multi config                      # 查看当前配置
agy-multi config --min-buffer 5       # 设置保留缓冲配额 % (0–50)；达到阈值即触发交接
agy-multi config --auto-relay         # 开启自动接管与后台配额轮询（默认）
agy-multi config --no-auto-relay      # 关闭自动接管并停止后台配额轮询（仅保留本地追踪与手动接力）
agy-multi config --on-no-target pause # 无可用账号策略：pause (默认：打印倒计时并自动唤醒) | burn_buffer (消耗缓冲至 429)
agy-multi creds [--save]              # 检查或自动发现并保存 OAuth 客户端凭证（支持 7×24h 后台静默续期）
agy-multi server [-d] [--status] [--stop] # 启动看板服务（支持 Linux 与 Windows 脱机后台常驻）
                                           # 说明：Tailscale CGNAT (100.64.0.0/10) 自动信任；
                                           # 如通过 MagicDNS (*.ts.net) 访问，请设置 AGY_MULTI_TAILNET=your-tailnet.ts.net
agy-multi peer add <id> <url> [--label 名称] [--token T] # 添加远端主机用于跨机主动 Pull 聚合
agy-multi peer list | sync [id] | remove <id>            # 查看、立即同步或移除远端主机
agy-multi peer export [--json]                           # 预览本机 Desktop / IDE / CLI 导出用量
agy-multi usage | dash [--csv] [--html PATH] [--json] # 终端用量概览与 HTML 看板（别名 dash）
```

</details>

<details>
<summary><b>🖥️ 平台支持矩阵</b></summary>

| 功能 / 特性 | Linux (主力平台) | Windows 原生 | macOS (CLI) | 桌面 GUI 客户端 |
| :--- | :---: | :---: | :---: | :---: |
| Profile 与 Token 沙箱隔离 | ✅ 完全支持 | ✅ 完全支持 (`USERPROFILE` + NTFS 目录联接) | ⚠️ 基础支持 | ❌ 不支持 |
| 进程状态与 PID 追踪 | ✅ 原生 (/proc) | ✅ 原生 (Win32 OpenProcess) | ⚠️ 基础 (ps/pgrep, 受 TCC 限制) | — |
| 5H 配额看门狗与自动接力 | ✅ 完全支持 | ✅ 完全支持 (Sentinel 哨兵文件 IPC) | ⚠️ 基础支持 | ❌ 不支持 |
| Orca 客户端分屏与自动改名 | ✅ 完全支持 | ✅ 完全支持 (`orca terminal rename / split`) | ✅ 完全支持 | — |
| Windows Terminal 原生分屏 | — | ✅ 完全支持 (`agy-multi wt / split`) | — | — |
| Web 实时用量看板 | ✅ 完全支持 | ✅ 完全支持 | ✅ 完全支持 | ✅ 支持只读 Token 导出与跨机聚合 |
| 后台守护进程 | ✅ systemd / server -d | ✅ 原生支持 (server -d) / 任务计划程序 | ⚠️ server -d / launchd | ❌ 不支持 |

> Windows 原生环境与 Orca 客户端已获得全面支持，零额外第三方依赖（通过无须提权的 NTFS 目录联接、Win32 API、Sentinel 哨兵文件以及 Orca / Windows Terminal 原生集成）。macOS CLI 支持为实验性。桌面 GUI 客户端（Antigravity 2.0 / IDE）不在支持范围内 — 其凭据保存在系统钥匙串中，无法通过终端 `$HOME` 沙箱隔离。

</details>

---

## 常见问题 (FAQ)

### 这是否违反 Google 服务条款？
`agy-multi` 是一款独立的本地工具，直接调用 Google 官方 API — 绝无反向代理、无中间人、无流量劫持。本工具专为管理自己正当合法账号（个人、企业、客户）的开发者打造。用户须自行遵守 Google 服务条款；本项目不鼓励或纵容滥用配额或未授权的多账号行为。

### 为什么不直接注销重新登录？
因为重新登录会导致当前工作区状态和对话上下文丢失 — 且两个并发会话在同一个 Profile 下会发生 SQLite 写锁冲突。`agy-multi` 为每个账号分配独立沙箱，并将活跃会话无缝迁移。

### 是否支持 macOS / Windows？
- **Windows 原生**：完全原生支持（支持 PowerShell、CMD、Windows Terminal 分屏与独立窗口，无需 WSL2）。
- **macOS 终端**：实验性社区支持。

### 是否支持 Antigravity 桌面应用 / IDE？
多账号沙箱隔离与自动接力仅限 CLI — GUI 桌面端将凭据保存在系统钥匙串中，无法通过终端 `$HOME` 沙箱或进程信号进行控制。但 **只读 Token 用量分析与跨主机聚合**（`agy-multi peer export` / `GET /api/usage/export`）已支持自动读取本地 Antigravity Desktop / IDE 的 SQLite 会话日志（`~/.gemini/antigravity/conversations/*.db`），可将其消耗完整纳入看板趋势统计。

### 如果所有账号配额都耗尽了怎么办？
由兜底策略决定：`pause`（默认）会打印最早重置的账号倒计时并自动挂起等待唤醒；`burn_buffer` 则会继续消耗预留缓冲直至触发 429。

---

## 开发规划

- [ ] Claude / GPT 多日配额自动接力（看板已支持用量追踪）
- [ ] 社区共建的 macOS 深度支持
- [ ] 欢迎提交 Issue 与 PR 分享你的需求

---

## 免责与合规声明

### 法律与合规声明

1. **独立项目**：`agy-multi` 为独立的社区开源开发者工具，与 Google LLC、Alphabet Inc. 或其任何子公司无任何关联、授权、维护、赞助或认可。所有 Google 商标、服务标识和徽标均为 Google LLC 的资产。
2. **合法开发者用途**：本工具严格面向在本地开发环境中管理自身多个正当合法 Google 账号（如个人、企业 Workspace 及客户项目账号）的个人开发者或经授权的工程团队。
3. **服务条款合规**：用户应全权负责确保其使用多个 Google 账号的行为符合 [Google 服务条款](https://policies.google.com/terms)、[生成式 AI 附加条款](https://policies.google.com/terms/generative-ai) 及适用的可接受使用政策。项目维护者不鼓励或纵容任何滥用配额、绕过速率限制或未授权的多账号行为。
4. **责任限制**：本软件按“现状”提供，不提供任何明示或暗示的保证。在任何情况下，作者或版权持有人均不对因使用本软件而引起的任何索赔、损害、账号封禁或服务中断承担责任。

---

## 开源协议

本项目采用 [MIT 许可证](LICENSE)。
