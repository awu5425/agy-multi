# agy-multi

> Never lose a session to the 5-hour quota wall again.

Concurrent multi-account isolation & real-time usage dashboard for Google Antigravity CLI (`agy`).

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://python.org)
[![Platform: Linux | Windows | macOS](https://img.shields.io/badge/Platform-Linux%20%7C%20Windows%20%7C%20macOS-green.svg)](https://github.com/awu5425/agy-multi)
[![Release](https://img.shields.io/github/v/release/awu5425/agy-multi?color=green)](https://github.com/awu5425/agy-multi/releases)
[![Tests](https://img.shields.io/badge/tests-158%20passed-brightgreen.svg)](tests)
[![GitHub stars](https://img.shields.io/github/stars/awu5425/agy-multi?style=social)](https://github.com/awu5425/agy-multi)

[English](README.md) | [简体中文](README_zh.md)

---

![agy-multi dashboard preview](docs/assets/dashboard_preview.png)

> 🎬 **Demo**: *`agy-auto` handing a live session to the next account the second quota hits zero — 30s GIF coming soon.*

---

## The problem

You're 40 minutes into a deep refactor. Gemini slams into the 5-hour rolling quota. Your options: stare at a countdown, or start a fresh session and re-explain everything.

**agy-multi gives you a third option.** Run your `agy` sessions in isolated per-account sandboxes. The moment one account's quota runs dry, a watchdog gracefully hands your live session — conversation, context, everything — to your next account. Same terminal window. Zero context lost.

---

## What you get

- 🔄 **Quota watchdog + auto-relay** — monitors the official 5-hour rolling quota in the background; on exhaustion it SIGINT-saves, backs up SQLite via the Online Backup API, and relaunches on the idlest account in the exact same terminal.
- 📊 **Real-time usage dashboard** — 5h/weekly quota bars with second-precision countdowns, token trends with Read / Write / Cache / Thinking breakdowns, GitHub-style activity calendar, one-click EN/中文.
- 🔒 **True per-account sandboxing** — isolated OAuth tokens, conversation logs and SQLite DB per profile (`USERPROFILE` and `HOME` redirection); concurrent terminals never fight over locks. Sensitive dirs (`.ssh`, `.gnupg`, `.aws`, `.azure`, `.kube`, `.docker`) excluded by default.
- 🪟 **Native Windows, Windows Terminal & Orca Client Deep Integration** — unprivileged NTFS directory junctions (`_winapi.CreateJunction`), Win32 process tracking, cross-platform Sentinel file IPC, split-pane & new-tab launcher (`agy-multi split` / `wt`), automatic pane & tab title naming (`agy-multi use` / `title`), and `.cmd` wrapper scripts.
- 🖥️ **Any terminal, any multiplexer** — Orca Client, Windows Terminal, Herdr, Tmux, PowerShell, CMD, VS Code integrated terminal…

*Independent community project — not affiliated with Google. See [Disclaimer](#disclaimer--terms-of-service).*

---

## Quick Start (2 minutes)

### 1. Install & initialize

**Linux / macOS:**
```bash
git clone https://github.com/awu5425/agy-multi.git
cd agy-multi
./install.sh && agy-multi init
```

**Windows (PowerShell / Command Prompt / Windows Terminal / Orca):**
```powershell
git clone https://github.com/awu5425/agy-multi.git
cd agy-multi
pip install -e .
agy-multi init
```

The wizard imports your existing Antigravity login as Profile 1 (main), walks you through adding secondary accounts, and registers global shortcuts (`agy-1`, `agy-2`, `agy-auto` on Linux/macOS, plus native `.cmd` wrappers on Windows) in `~/.local/bin`.

### 2. Launch with auto-watchdog

```bash
agy-auto                                            # recommended: auto-picks the best idle account, relays on quota exhaustion
agy-1                                               # a specific profile
agy-coder -p "Review unresolved TODOs in this repo"  # any native agy args pass through
```

**Windows Terminal / Orca Client split-pane / tab launching:**
```powershell
agy-multi split coder --split v    # launch in a vertical split pane (auto-detects Orca or Windows Terminal)
agy-multi split coder --split h    # launch in a horizontal split pane
agy-multi split coder --tab        # launch in a new tab
agy-multi use                      # rename current pane/tab to active profile (Orca/Herdr/Tmux/ANSI)
```

### 3. Watch your quotas

```bash
agy-multi status    # quota, watchdog policy, next relay candidate
agy-multi serve     # local web dashboard → http://127.0.0.1:8989
```

### 4. 24/7 Background token refresh & credential keeper (`agy-multi creds`)

Google OAuth access tokens expire every 60 minutes. When secondary accounts sit idle, expired tokens cause the dashboard to report "Credential expired". `agy-multi` provides an open-source, zero-configuration solution:

```bash
agy-multi creds           # inspect current OAuth credentials status or test auto-discovery
agy-multi creds --save    # auto-extract official credentials from local agy binary and save to ~/.config/agy-multi/env & ~/.bashrc
```

- **Zero GCP setup required**: Automatically reuses official client credentials embedded in your installed Antigravity binary.
- **Strictly open-source safe**: Zero hardcoded secrets in the git repository; all discovery and config happens locally on the user's host with `0600` permissions.
- **Universal automatic loading**: CLI commands, runner scripts (`agy-auto`, `agy-1`, etc.), Web dashboard, and systemd services automatically source `~/.config/agy-multi/env` for seamless background token refreshes.

---

## How the relay works

1. **Launch & readiness** — `agy-auto` scores every idle profile by available quota and starts on the best one.
2. **Runtime watchdog** — background monitor polls quota every **180s** (decoupled from the **10s** local FD/title/sentinel loop); when remaining quota ≤ your reserve buffer (default 0%, recommended 5%), handover triggers. When `auto_relay` is disabled (`agy-multi config --no-auto-relay` or Dashboard Settings), both pre-launch and background quota polling stop completely to avoid cold-starting `agy -p /usage` probes, while local session tracking, pane titles, and manual dashboard relays stay active.
3. **Anti-risk-control quota cache & circuit-breaker** — quota queries share an atomic `0600` cross-process disk cache (`.agy_multi_quota_cache.json`, **180s TTL**), per-account single-flight locks, `max_workers=2` concurrency, **6h** `loadCodeAssist` tier caching, and skip redundant `fetchAvailableModels` when CLI `/usage` returns complete Gemini + Claude groups. Any `VALIDATION_REQUIRED` (`403`) or `HTTP 429` immediately circuit-breaks follow-up host/endpoint calls for **10m** / **5m** (`VERIFICATION_REQUIRED`, excluded from auto-relay targets and auto-cleared on re-login). Dashboard auto-refresh defaults to **60s** (`30s` `visibilitychange` throttle).
4. **Graceful save** — the session is gracefully interrupted, then SQLite is backed up page-by-page via the official Online Backup API. No WAL corruption, no naive file copies.
5. **Smart target selection** — only profiles with zero active PIDs, visible on dashboard (`show_on_dashboard`), and not in verification/region restriction are eligible; an account busy in another terminal is never picked.
6. **Seamless relaunch & workspace isolation** — conversation DB, metadata and Brain artifacts transfer over; live active sessions are bound via `/presence/<cid>.lock` and workspace paths so switching accounts never crosses into another project's conversation or hijacks another project's terminal pane. If a subagent (such as a read-only `research` subagent) was the most recently active entry, relay automatically walks `parent_conversation_id` back to the top-level root conversation.
7. **Safe exit** — while waiting out a cooldown, the supervisor exits cleanly (code 0) if the session was taken over elsewhere. No split-brain.

> Every relay takes an exclusive cross-platform file lock (`relay.lock` via `msvcrt.locking` on Windows and `fcntl.flock` on POSIX), so even simultaneous triggers can't race each other.

---

## Dashboard

```bash
agy-multi serve                                        # localhost only (default 127.0.0.1:8989)
agy-multi serve --port 8989
agy-multi serve --host 0.0.0.0 --port 8989 --token YOUR_SECURE_TOKEN  # LAN / network
```

- **Quota at a glance (official order alignment)** — strictly adheres to official Google Antigravity order: **5-Hour rolling quota first**, followed by **Weekly quota second** with second-precision reset countdowns; 🧠 Claude & GPT weekly bars with exhaustion alerts.
- **High-density compact layout** — reset countdown pill (`.quota-cd-pill`) is cleanly merged inside the quota meter container (`.quota-meter`), eliminating redundant vertical height.
- **Low quota warning indicator** — accounts with weekly quota < 20% display a noticeable yellow warning badge (`LOW_WEEKLY`), providing early warning while remaining eligible for relay fallback.
- **Token analytics** — trend curves with Total / By Model / Read·Write·Cache / Thinking·Output views, linear↔log scale, GitHub-style daily calendar with hover breakdowns (Prompt / Thinking / Output / By Host / requests).
- **Multi-host usage aggregation (active pull)** — aggregate token usage from other machines (Windows / macOS / Linux running Antigravity Desktop, IDE, or CLI) over LAN, Tailscale, WireGuard, or SSH tunnels into one unified dashboard with per-host tabs and hover breakdowns.
- **One-click relay** — hit 🚀 Relay on any active account card to move its live project session immediately (with a built-in `[project · pane]` session selector when an account runs multiple projects concurrently).
- **Settings modal** — reserve-buffer slider (0–50%, 0.5% steps), auto-takeover toggle, instant persistence.
- **Relay lifecycle diagram** — full-screen flowchart of the 5-phase handover.
- **Terminal fallback** — `agy-multi usage`, plus `--csv`, `--html`, `--json` static exports.

### Multi-host usage aggregation (Desktop + CLI)

If your accounts are also consumed on another host (for example, Antigravity Desktop on a Windows PC), you can pull its local token analytics into your primary dashboard without sharing credentials or conversation text:

```bash
# 1. On the remote host (e.g. Windows PC running Antigravity Desktop / CLI):
agy-multi peer export                                              # preview detected Desktop / IDE / CLI stats
agy-multi serve --host <PEER_IP> --port 8989 --token <TOKEN> -d    # bind to LAN / Tailscale IP in background

# 2. On your primary dashboard host:
agy-multi peer add win-pc http://<PEER_IP>:8989 --label "Windows PC" --token <TOKEN>
agy-multi peer sync                                                # force an immediate pull anytime
```

- **Read-only & privacy-safe**: `GET /api/usage/export` scans local SQLite logs read-only (`?mode=ro`, mtime/WAL cached) and exports only aggregated daily token/model counters — never conversation contents, never OAuth tokens, and never calls external APIs.
- **Sleep & offline resilient**: The hub caches each peer's latest snapshot atomically on disk (`0600`), seamlessly preserving historical heatmaps and curves when a desktop PC sleeps or shuts down while decaying stale 5-hour windows automatically.

> 🔐 **Security**: localhost-only by default; on any non-loopback bind every endpoint (including GET) requires auth — an admin token is auto-generated and printed if you forget `--token`. OAuth token files and remote peer caches are `0600`, directories `0700`. Peer tokens are always redacted from `/api/usage`, `/api/peers`, `/api/config`, and rendered HTML.

---

<details>
<summary><b>🧩 Multi-terminal workflow example</b></summary>

Open sessions in any setup — regular tabs, IDE split terminals, tmux / zellij, Windows Terminal:
- **Terminal 1** — `agy-1`: core coding & refactoring
- **Terminal 2** — `agy-2`: concurrent test runs and code review
- **Terminal 3** — `agy-3`: deep research and system design

Each session draws from its own Pro quota and its own SQLite database — no lock contention, no cross-account rate-limit pileups.

</details>

<details>
<summary><b>⌨️ Full command reference</b></summary>

```bash
agy-multi list | ls                  # profiles, auth status, active PIDs
agy-multi login 1                     # one-time Google OAuth flow (token stored in the profile sandbox)
agy-multi add coder coder@ex.com -d "Refactoring lead"
agy-multi edit 2 --name coder-pro --email newcoder@ex.com
agy-multi clone 1 newcoder           # clone profile config (skills, mcp, settings) via safe junction/symlink
agy-multi inherit 2 --from host      # sync skills/mcp/plugins/settings into an existing profile (preserves OAuth tokens)
agy-multi remove 2 [--delete-data]   # remove profile(s) from registry & refresh shortcuts (alias rm/del)
agy-multi run [profile]               # same as agy-auto
agy-multi tab [profile] [-p DIR]       # launch inside a new Orca or Windows Terminal tab (worktree-aware)
agy-multi split [profile] [--split v|h] # launch inside Orca or Windows Terminal split pane
agy-multi use [profile]               # rename current terminal pane & tab to profile (alias title/switch)
agy-multi relay                       # smart auto-relay of the active session
agy-multi relay --to 2                # targeted relay
agy-multi relay <cid> --from 1 --to 2 # explicit conversation transfer
agy-multi relay --no-exec             # sync session & brain data without launching agy
agy-multi relay --list-candidates     # quota scores, 5H status, idle state of targets
agy-multi refresh [id] [-f]           # inspect token health and proactively refresh expired OAuth tokens
agy-multi config                      # view config
agy-multi config --min-buffer 5       # reserve buffer % (0–50); accounts at/below it trigger handover
agy-multi config --auto-relay         # enable automatic takeover & background quota polling (default)
agy-multi config --no-auto-relay      # disable auto-takeover & stop background quota polling (manual relay only)
agy-multi config --on-no-target pause # pause (default: exact countdown, auto-wake) | burn_buffer (spend to 429)
agy-multi creds [--save]              # inspect or auto-discover & save OAuth credentials for 24/7 background refresh
agy-multi server [-d] [--status] [--stop] # dashboard server (supports background daemon on Linux & Windows)
                                           # Note: Tailscale CGNAT (100.64.0.0/10) is auto-trusted.
                                           # For MagicDNS (*.ts.net), set AGY_MULTI_TAILNET=your-tailnet.ts.net
agy-multi peer add <id> <url> [--label L] [--token T] # register a remote peer for active pull aggregation
agy-multi peer list | sync [id] | remove <id>         # inspect, force-sync, or remove remote peers
agy-multi peer export [--json]                        # preview local Desktop / IDE / CLI usage export
agy-multi usage | dash [--csv] [--html PATH] [--json] # CLI summary & HTML dashboard (alias dash)
```

</details>

<details>
<summary><b>🖥️ Platform support</b></summary>

| Capability | Linux (primary) | Windows native | macOS (CLI) | Desktop GUI apps |
| :--- | :---: | :---: | :---: | :---: |
| Profile & token sandboxing | ✅ Full | ✅ Full (USERPROFILE & NTFS Junctions) | ⚠️ Basic | ❌ |
| Process & PID tracking | ✅ Native (/proc) | ✅ Native (Win32 OpenProcess) | ⚠️ Basic (ps/pgrep, TCC limits) | — |
| 5H quota watchdog & relay | ✅ Full | ✅ Full (Sentinel file IPC) | ⚠️ Basic | ❌ |
| Orca Client pane split & auto-rename | ✅ Full | ✅ Full (`orca terminal rename / split`) | ✅ Full | — |
| Windows Terminal split-pane | — | ✅ Full (`agy-multi wt / split`) | — | — |
| Web dashboard | ✅ Full | ✅ Full | ✅ Full | ✅ Read-only token export & pull |
| Background daemon | ✅ systemd / server -d | ✅ Native (server -d) / Task Scheduler | ⚠️ server -d / launchd | ❌ |

> Windows native and Orca client environments are fully supported with zero external dependencies (utilizing unprivileged NTFS junctions, Win32 API, Sentinel IPC, and Orca / Windows Terminal integration). macOS CLI support is experimental. Desktop GUI apps (Antigravity 2.0 / IDE) are out of scope — they keep secrets in OS keychains and can't be sandboxed via `$HOME`.

</details>

---

## FAQ

### Is this against Google's Terms of Service?
`agy-multi` is an independent tool that talks to Google's official APIs directly — strictly no reverse proxy, no MITM, no traffic interception. It's built for developers managing their own legitimate accounts (personal, workspace, client). You are responsible for complying with Google's ToS; the project does not encourage quota abuse or unauthorized multi-accounting.

### Why not just log out and log back in as another account?
Because you'd lose workspace state and conversation context — and two concurrent sessions on one profile collide on SQLite locks. `agy-multi` gives each account its own sandbox and moves the live conversation over.

### Does it work on macOS / Windows?
- **Windows native**: Fully supported out of the box (PowerShell, Command Prompt, and Windows Terminal split-panes).
- **macOS terminal**: Experimental community support.

### What about the Antigravity desktop app / IDE?
Account sandboxing and auto-relay are CLI-only — GUI apps store secrets in OS keychains and can't be controlled via terminal `$HOME` sandboxing or process signals. However, **read-only token usage analytics and multi-host aggregation** (`agy-multi peer export` / `GET /api/usage/export`) automatically read local Antigravity Desktop and IDE SQLite conversation logs (`~/.gemini/antigravity/conversations/*.db`) so their consumption is reflected accurately in your dashboard trends.

### What if every account is out of quota?
The fallback policy decides: `pause` (default) prints the exact countdown to the earliest reset and auto-wakes; `burn_buffer` spends the reserve down to the 429.

---

## Roadmap

- [ ] Automated relay for Claude / GPT multi-day quotas (tracking already live on the dashboard)
- [ ] Community-tested macOS support
- [ ] Your idea here — issues and PRs welcome

---

## Disclaimer & Terms of Service

### Legal & Compliance Notice

1. **Independent Project**: `agy-multi` is an independent, community-driven open-source developer tool. It is not affiliated with, authorized, maintained, sponsored, or endorsed by Google LLC, Alphabet Inc., or any of their subsidiaries. All Google trademarks, service marks, and logos are property of Google LLC.
2. **Legitimate Developer Use**: This tool is designed strictly for individual developers or authorized engineering teams managing their own multiple legitimate Google accounts (such as personal, corporate workspace, and client project accounts) within their local development environments.
3. **Terms of Service Compliance**: Users are solely responsible for ensuring that their usage of multiple Google accounts complies with Google's Terms of Service, Generative AI Additional Terms of Service, and applicable Acceptable Use Policies. The project maintainers do not encourage or condone quota abuse, rate limit circumvention, or unauthorized multi-accounting.
4. **Limitation of Liability**: This software is provided "as is", without warranty of any kind. Under no circumstances shall the authors or copyright holders be liable for any claims, damages, account suspensions, or service disruptions arising from the use of this software.

---

## License

This project is licensed under the [MIT License](LICENSE).


## Developer onboarding

This section is for a fresh development checkout, not production deployment.
Use the Hub repository and your own authorized machine account for a migrated
project; see HANDOFF.md for its integration branch and current work state.

### Isolated Python and test tools

Python 3.10+ is supported. There are no third-party **runtime** dependencies,
but tests and linting require development tools, matching `.github/workflows/ci.yml`.
From the repository root, create a virtual environment:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -m pip install pytest pytest-asyncio ruff
```

On Windows PowerShell, use `py -3 -m venv .venv` and then
`.\.venv\Scripts\Activate.ps1`; alternatively invoke the environment's Python
executable directly if activation is restricted. Do not disable system policy
or use `--break-system-packages` as the default workaround.

```bash
python -m pytest -v
ruff check --select F821,F841,B023 agy_multi tests/test_audit_fixes.py
ruff check --select F821,B023 tests
agy-multi --help
```

Report test counts, skipped/failed cases, exit status, environment and code
version separately. Run affected tests for a small code change, the full suite
for shared runtime/security changes. Pure documentation changes need document
and command consistency checks, not a fabricated business-test pass.

### Configuration and safe local use

`.env.example` lists variables; a root `.env` is **not automatically loaded**.
`load_env_config()` reads `~/.config/agy-multi/env`, falling back to `oauth.env`
when the default file is absent. Existing process environment variables win.
Ask authorized ops to provision only the test credentials needed by the task;
do not put real values in Git, chat, logs or handoff documents. The placeholder
`***` is not a working credential.

For a local dashboard in a disposable development environment, use an available
port and explicit binding, for example `agy-multi serve --host 127.0.0.1 --port 18989`.
The CLI supplies defaults for host/port, so do not assume a file variable overrides
a CLI argument. A fresh dashboard may have no account data; that is not proof of
real-account integration. Do not import existing user accounts just to smoke-test.

Real `login`, token refresh, quota queries or relay require authorized test
account state and, where needed, OAuth client configuration or a supported local
Antigravity installation. Offline tests use temporary fixtures/mocks and do not
prove these integrations. If access is missing, report it as not tested.

The shared systemd dashboard and public tunnels mentioned in historical notes
belong to a separate deployment. Starting/restarting them, changing authentication
or making services public is not part of ordinary local onboarding.
