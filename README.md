<div align="center">

# 🌸 Sakura AI

<a href="res/cover-google.png"><img src="res/cover-google.png" alt="Sakura AI 封面" width="936" height="468"></a>

GitHub PR 代码审查、Issue 分析与 Agent 修复

[在线体验](https://ai.firefly520.top/) · [文档站](https://sakura-ai.pyabunny.com/) · [快速开始](https://sakura-ai.pyabunny.com/quick-start)

[English](README_EN.md) | **中文**

[![Version](https://img.shields.io/badge/Version-3.2.7-blue.svg)](https://github.com/Sakura520222/Sakura-AI/releases)
[![CI](https://github.com/Sakura520222/Sakura-AI/actions/workflows/ci.yml/badge.svg)](https://github.com/Sakura520222/Sakura-AI/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.14+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-AGPLv3-yellow.svg)](LICENSE)
[![Stars](https://img.shields.io/github/stars/Sakura520222/Sakura-AI)](https://github.com/Sakura520222/Sakura-AI/stargazers)

</div>

Sakura AI 接入 GitHub 仓库，在 PR 和 Issue 中参与日常维护。审查时会按需查阅相关文件、搜索代码和追踪依赖；遇到需要修改的问题，可以委派给 Agent，生成 Draft PR 后继续审阅。

可以直接使用[在线服务](https://ai.firefly520.top/)，注册后领取免费体验额度，也可以部署自己的实例。

## 能做什么

- 审查 PR，给出变更摘要、分类问题和行内评论；新提交到来后继续增量审查，并通过 Check Runs 展示进度。
- 分析 Issue 的可行性与优先级，推荐标签，结合代码和截图调查问题，识别重复报告及关联 PR。
- 从 Issue 或 PR 委派 Agent 修复任务，在独立工作区中修改代码、安装依赖、运行测试并创建 Draft PR，不自动合并。
- 在「云端任务」中提交自然语言目标、GitHub 仓库及可选分支和 Issue。任务固定基准提交，支持暂停、继续和取消，并将工作结果提交到独立分支上的草稿 PR。Pi 为默认运行时。已配置原生工作区的实例可选择 Codex 编辑文件，在任务详情处理原生审批和实时引导当前轮次。[运行时配置](docs/AGENT_HARNESS_RUNTIME.md#codex-原生工作区)
- 定期扫描仓库，将发现的代码质量与安全问题整理为报告 Issue。
- 在 WebUI 中管理仓库、模型与任务，查看 AI 对话、工具调用和用量，并按需订阅邮件、Telegram 或 Webhook 通知。
- 在 Chat 输入区选择下一轮的模型和思考强度。运行中默认按 Enter 将后续消息发给当前回合，按 Ctrl+Enter 排到下一轮。
- Pi 仓库对话默认「请求批准」，可以在确认提交前查看目标分支、基准提交和文件变更。「替我批准」由 AI 逐项审核写入，获准后自动执行。AI 发现高风险或需要明确授权时，请你批准并显示原因。审核无法完成的操作会终止，可重新发起。「完全访问」直接执行仓库权限范围内的工具，跳过人工和自动审批。聊天中切换审批模式后，新模式从本轮下一次工具调用生效。已发出的审批仍需处理，已排队消息按入队时的设置启动。
- 管理员启用已登记的 OpenCode 或 Claude Code 镜像并配置匹配的主模型后，Chat 可选择相应的文本对话，支持历史、记忆、流式回复和排队。每轮记录核验后的运行时版本和模型，按供应商报告的用量计费。
- 自建实例登记 Codex 并配置匹配的 Responses 模型后，可以在仓库 Chat 中查询本人的云端任务发布证据，包括 PR 链接与提交。
- 将自己的对话消息摘录保存为私有记忆候选。验证后，后续对话可以按相关性使用同一仓库或无仓库范围的记忆。可以搜索、查看来源、更正或删除记忆。
  每段对话可选择开启自动建议。后台使用摘要模型从用户自己的新消息提取待验证候选，开启计费的实例可能产生 Chat Credits 用量。
- 超级管理员可在仓库记忆页录入并发布获准跨项目分享的通用经验。相关且仍有效的经验可供 PR 审查、Issue 分析、对话、Agent 任务和仓库扫描参考。

支持多家 AI 提供商与自定义兼容端点，可为审查、摘要和 Agent 分别选择模型，拖拽调整回退链。回退默认按配置顺序尝试完整链，保存后用于下一次调用；单模型能力从已配置账号和模型中选择。Agent 支持仓库规则、Skills、MCP 与 Hooks；生产部署使用独立的 Linux 容器沙箱执行命令。

为仓库安装 GitHub App 并完成模型配置后，符合条件的 PR 和 Issue 事件自动进入分析。授权用户可以发起 Agent 修复，管理员可以运行仓库扫描。各任务独立执行，套餐仍可约束单个用户的同时任务数。

功能细节与使用限制见[功能指南](https://sakura-ai.pyabunny.com/features)。

## 界面预览

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <p>控制台概览</p>
      <a href="docs/images/showcase/overview.jpg"><img src="docs/images/showcase/overview.jpg" alt="控制台概览：审查状态与运行趋势" width="468" height="296"></a>
    </td>
    <td width="50%" align="center" valign="top">
      <p>Agent 工作台</p>
      <a href="docs/images/showcase/agent.jpg"><img src="docs/images/showcase/agent.jpg" alt="Agent 工作台：任务管理与执行入口" width="468" height="296"></a>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <p>AI 与模型</p>
      <a href="docs/images/showcase/ai-settings.jpg"><img src="docs/images/showcase/ai-settings.jpg" alt="AI 与模型：账号、模型与调用配置" width="468" height="296"></a>
    </td>
    <td width="50%" align="center" valign="top">
      <p>审查配置</p>
      <a href="docs/images/showcase/review-settings.jpg"><img src="docs/images/showcase/review-settings.jpg" alt="审查配置：分类设置与字段编辑" width="468" height="296"></a>
    </td>
  </tr>
</table>

## 快速开始

使用[在线服务](https://ai.firefly520.top/)无需准备服务器。自建完整实例需要 Linux x86_64/arm64、glibc ≥ 2.36、Docker 与作为 PID 1 运行的 systemd，推荐 Debian 12+ 或 Ubuntu 24.04+。

先阅读[部署要求](https://sakura-ai.pyabunny.com/quick-start)，检查安装脚本内容并确认管理员权限，再执行：

```bash
curl -fsSL https://raw.githubusercontent.com/Sakura520222/Sakura-AI/main/start.sh | sudo bash -s -- --prod
```

默认部署 stable 频道，包含 Web、PostgreSQL 17、Redis、Host Updater 与 Agent 沙箱。完成后按脚本提示打开 `/setup`，使用本机私有文件中的验证 Token 初始化；Token 不会写入应用日志。

新版 Compose 为日志、Skills 和默认工作区使用独立存储。旧部署的同类数据会保留，新部署从自己的存储开始。

安装脚本首次在交互终端运行时会选择简体中文或 English，偏好保存在 `$XDG_CONFIG_HOME/sakura-ai/start.language`（默认在 `~/.config`）。单次运行可用 `sudo env SAKURA_START_LANG=en ./start.sh --status` 覆盖。CI 和无终端环境跳过语言提示，设置 `NO_COLOR=1` 可关闭终端颜色。

初始化时选择 AI 厂商和支持工具调用的模型，通过验证后再完成配置。后续在 **设置 → AI** 管理账号、主模型与回退链。AI 账号备份使用当前实例的密钥材料加密，跨实例恢复时需要对应的密钥材料，或者在 Setup 中验证一个新模型。

嵌入和重排模型也在 **设置 → AI** 分配，同一账号可管理多种模型能力。每次模型调用按供应商报告的 Token 结算，并在请求发出前记录费率。改价保存后立即适用于新调用。

其他安装方式、开发频道、升级与卸载见[部署指南](https://sakura-ai.pyabunny.com/DEPLOYMENT)。Windows/macOS 源码开发见[开发指南](https://sakura-ai.pyabunny.com/development)；仅运行 Web 容器不包含 Linux Agent 沙箱或 Host Updater。

## 文档与开发

| 想了解什么 | 入口 |
| --- | --- |
| 功能与使用方式 | [功能指南](https://sakura-ai.pyabunny.com/features) · [PR 审查](https://sakura-ai.pyabunny.com/PR_FEATURES_GUIDE) · [Issue 分析](https://sakura-ai.pyabunny.com/issue-analysis) |
| 配置自己的实例 | [配置参考](https://sakura-ai.pyabunny.com/CONFIGURATION) · [配置中心](https://sakura-ai.pyabunny.com/configuration-center) |
| 运行与扩展 Agent | [运行机制](https://sakura-ai.pyabunny.com/AGENT_HARNESS_RUNTIME) · [仓库规则与 Skills](https://sakura-ai.pyabunny.com/AGENT_REPOSITORY_CONTEXT) · [插件](https://sakura-ai.pyabunny.com/AGENT_PLUGINS) |
| 参与开发或接入客户端 | [开发指南](https://sakura-ai.pyabunny.com/development) · [技术架构](https://sakura-ai.pyabunny.com/ARCHITECTURE) · [API](https://sakura-ai.pyabunny.com/api-v1-reference) |

后端使用 Python 3.14 与 FastAPI，前端使用 React 与 TypeScript，Docker 部署使用 PostgreSQL 17、Redis 和 ChromaDB。完整目录可在[文档站](https://sakura-ai.pyabunny.com/README)浏览，Markdown 原文保存在 [docs/](docs/)。

欢迎提交代码、文档和问题反馈。贡献请从 `develop` 创建特性分支，PR 目标选择 `develop`，具体流程见[贡献指南](CONTRIBUTING.md)。另有 [Android 客户端](https://github.com/Sakura520222/Sakura-AI-APP)正在开发。

## 安全与许可

安全漏洞请通过 [GitHub 私密漏洞上报](https://github.com/Sakura520222/Sakura-AI/security/advisories/new)或 <sakura520222@outlook.com> 联系维护者，不要在公开 Issue 中披露细节。参阅[安全策略](SECURITY.md)。

本项目采用 [GNU AGPLv3](LICENSE)，允许使用、修改和分发；通过网络提供修改版服务时须按许可证提供对应源代码。

## Star History

<a href="https://star-history.com/#Sakura520222/Sakura-AI&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=Sakura520222/Sakura-AI&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=Sakura520222/Sakura-AI&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=Sakura520222/Sakura-AI&type=Date" />
 </picture>
</a>
