<div align="center">

# 🌸 Sakura AI

<a href="res/cover-google.png"><img src="res/cover-google.png" alt="Sakura AI cover" width="936" height="468"></a>

GitHub PR reviews, Issue analysis and Agent-assisted fixes

[Try it online](https://ai.firefly520.top/) · [Documentation](https://sakura-ai.pyabunny.com/) · [Get started](https://sakura-ai.pyabunny.com/quick-start)

**English** | [中文](README.md)

[![Version](https://img.shields.io/badge/Version-3.2.7-blue.svg)](https://github.com/Sakura520222/Sakura-AI/releases)
[![CI](https://github.com/Sakura520222/Sakura-AI/actions/workflows/ci.yml/badge.svg)](https://github.com/Sakura520222/Sakura-AI/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.14+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-AGPLv3-yellow.svg)](LICENSE)
[![Stars](https://img.shields.io/github/stars/Sakura520222/Sakura-AI)](https://github.com/Sakura520222/Sakura-AI/stargazers)

</div>

Sakura AI connects to GitHub repositories to help with day-to-day PR and Issue maintenance. During a review, it reads related files, searches code and follows dependencies as needed. You can delegate fixes to an Agent, then review the Draft PR it creates.

Use the [hosted service](https://ai.firefly520.top/) with free trial credits after registration, or deploy your own instance.

## What it does

- Reviews PRs with change summaries, categorized findings and inline comments. New commits receive incremental reviews, with progress shown through Check Runs.
- Analyzes Issue feasibility and priority, recommends labels, investigates code and screenshots, and identifies duplicate reports and related PRs.
- Accepts Agent tasks from Issues or PRs. Each task gets an isolated workspace to edit code, install dependencies, run tests and create a Draft PR. It never auto-merges.
- Use Cloud tasks to submit a goal and a GitHub repository, with an optional branch or issue. Tasks pin the base commit, support pause, continue, and cancel, and publish changes to a draft PR on a dedicated branch. Pi is the default runtime. Deployments with a native workspace enrollment can choose Codex for file edits, respond to native approvals, and steer the active turn from task details. [Runtime configuration](docs/AGENT_HARNESS_RUNTIME.md#codex-原生工作区)
- Scans repositories periodically and publishes code quality and security findings as report Issues.
- Provides a WebUI for repositories, models and tasks, with AI conversations, tool calls, usage tracking and optional Email, Telegram or Webhook subscriptions.
- Choose the model and reasoning effort for the next turn in Chat. During a response, press Enter to steer the current turn or Ctrl+Enter to queue a new turn.
- Pi repository chats default to **Ask for approval**. Review the branch, exact head and file changes before approving a commit. **Approve for me** reviews each write with AI and executes it when allowed. It asks you to approve only when AI detects high risk or needs explicit authorization, and shows the reason. If AI review cannot complete, the action stops and can be retried. **Full access** runs permitted repository tools directly without manual approval or automatic review. Changes to the approval mode take effect on the current turn’s next tool call. Existing requests still need a decision, and queued messages start with the settings they were queued with.
- Chat offers OpenCode and Claude Code for text conversations after an administrator enables the registered image and configures a matching main model. Both support history, memory, streaming replies, and queued messages. Each turn records its verified runtime version and model, and billing uses provider-reported usage.
- Self-hosted deployments with Codex enrollment and a matching Responses model can look up published evidence for your Cloud Tasks in a repository chat, including the pull request and commit.
- Save excerpts from your own chat messages as private memory candidates. Once verified, relevant memories can inform your future chats in the same repository or general-chat scope. You can search, inspect the source, correct or remove a memory.
  Opt in to automatic suggestions per conversation. The summary model proposes candidates from your own new messages in the background, which may use Chat Credits on installations with billing enabled.
- Super admins can publish authorized general engineering experience from the repository memory page. Active entries can inform relevant pull request reviews, issue analysis, chats, Agent tasks and repository scans.

You can use multiple AI providers or custom compatible endpoints, choose separate models for reviews, summaries and Agent tasks, and reorder fallback chains by dragging. By default, calls try the complete chain in configured order; saved changes apply to the next call. Model capabilities are selected from configured accounts and models. Agents support repository instructions, Skills, MCP and Hooks. Production deployments run commands in a separate Linux container sandbox.

After you install the GitHub App and configure models, Sakura AI handles eligible PR and Issue events automatically. Authorized users can start Agent fixes, and administrators can run repository scans. Tasks run independently with any per-user limit set by the user's plan.

See the [feature guide](https://sakura-ai.pyabunny.com/features#english-summary) for details and limitations.

## Screenshots

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <p>Overview</p>
      <a href="docs/images/showcase/overview.jpg"><img src="docs/images/showcase/overview.jpg" alt="Overview: review status and activity trends" width="468" height="296"></a>
    </td>
    <td width="50%" align="center" valign="top">
      <p>Agent workspace</p>
      <a href="docs/images/showcase/agent.jpg"><img src="docs/images/showcase/agent.jpg" alt="Agent workspace: task management and execution" width="468" height="296"></a>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <p>AI & models</p>
      <a href="docs/images/showcase/ai-settings.jpg"><img src="docs/images/showcase/ai-settings.jpg" alt="AI and models: accounts, models and invocation settings" width="468" height="296"></a>
    </td>
    <td width="50%" align="center" valign="top">
      <p>Review settings</p>
      <a href="docs/images/showcase/review-settings.jpg"><img src="docs/images/showcase/review-settings.jpg" alt="Review settings: grouped fields and editing" width="468" height="296"></a>
    </td>
  </tr>
</table>

## Quick start

The [hosted service](https://ai.firefly520.top/) needs no server setup. A full self-hosted instance requires Linux x86_64/arm64, glibc ≥ 2.36, Docker and systemd running as PID 1. Debian 12+ or Ubuntu 24.04+ is recommended.

Read the [deployment requirements](https://sakura-ai.pyabunny.com/quick-start), inspect the installation script and confirm its administrator privileges before running:

```bash
curl -fsSL https://raw.githubusercontent.com/Sakura520222/Sakura-AI/main/start.sh | sudo bash -s -- --prod
```

This installs the stable channel with Web, PostgreSQL 17, Redis, Host Updater and the Agent sandbox. When installation finishes, follow the script's instructions to open `/setup` and initialize the instance using the verification token from its private local file. The token is never written to application logs.

The Compose deployment uses dedicated storage for logs, Skills, and the default workspace. Data from retired installations remains available to those installations.

On the first interactive run, choose Simplified Chinese or English. The launcher saves your choice in `$XDG_CONFIG_HOME/sakura-ai/start.language` (under `~/.config` by default). Override it for one run with `sudo env SAKURA_START_LANG=en ./start.sh --status`. The language prompt is skipped in CI and sessions without a terminal. Set `NO_COLOR=1` for plain terminal output.

During Setup, select an AI provider and verify a model that supports tool calling. Manage accounts, the primary model, and fallback chains in **Settings → AI**. AI account backups use the instance's encryption key material. Restore that key material when moving an existing configuration, or verify a new model during Setup.

Assign embedding and rerank models in **Settings → AI**. One account can serve multiple model capabilities. Each model call uses provider-reported tokens and records its tariff at admission. Pricing changes apply immediately to new calls.

See the [deployment guide](https://sakura-ai.pyabunny.com/DEPLOYMENT) for other installation options, the development channel, upgrades and uninstalling. For source development on Windows/macOS, use the [development guide](https://sakura-ai.pyabunny.com/development#english-summary). A Web-only container does not include the Linux Agent sandbox or Host Updater.

## Documentation and development

| Topic | Links |
| --- | --- |
| Features and usage | [Feature guide](https://sakura-ai.pyabunny.com/features#english-summary) · [PR reviews](https://sakura-ai.pyabunny.com/PR_FEATURES_GUIDE) · [Issue analysis](https://sakura-ai.pyabunny.com/issue-analysis#english-summary) |
| Instance configuration | [Configuration reference](https://sakura-ai.pyabunny.com/CONFIGURATION) · [Configuration centre](https://sakura-ai.pyabunny.com/configuration-center) |
| Running and extending Agents | [Runtime](https://sakura-ai.pyabunny.com/AGENT_HARNESS_RUNTIME) · [Repository instructions and Skills](https://sakura-ai.pyabunny.com/AGENT_REPOSITORY_CONTEXT) · [Plugins](https://sakura-ai.pyabunny.com/AGENT_PLUGINS) |
| Contributing or building a client | [Development guide](https://sakura-ai.pyabunny.com/development#english-summary) · [Architecture](https://sakura-ai.pyabunny.com/ARCHITECTURE) · [API](https://sakura-ai.pyabunny.com/api-v1-reference) |

The backend uses Python 3.14 and FastAPI, the frontend uses React and TypeScript, and the Docker deployment uses PostgreSQL 17, Redis and ChromaDB. Browse the [full documentation index](https://sakura-ai.pyabunny.com/README) or its Markdown sources in [docs/](docs/). Most detailed guides are in Chinese; the feature, Issue and development guides include English summaries.

Code, documentation and bug reports are welcome. Create feature branches from `develop` and target PRs at `develop`; see the [contributing guide](CONTRIBUTING_EN.md). An [Android client](https://github.com/Sakura520222/Sakura-AI-APP) is also in development.

## Security and license

Report vulnerabilities through [GitHub Private Vulnerability Reporting](https://github.com/Sakura520222/Sakura-AI/security/advisories/new) or <sakura520222@outlook.com>, rather than public Issues. See the [security policy](SECURITY.md).

Sakura AI is licensed under [GNU AGPLv3](LICENSE). You may use, modify and distribute it; if you run a modified version as a network service, you must provide the corresponding source under the license.

## Star History

<a href="https://star-history.com/#Sakura520222/Sakura-AI&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=Sakura520222/Sakura-AI&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=Sakura520222/Sakura-AI&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=Sakura520222/Sakura-AI&type=Date" />
 </picture>
</a>
