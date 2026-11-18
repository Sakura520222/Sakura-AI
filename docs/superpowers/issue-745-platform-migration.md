# Issue #745 平台迁移与验收

## 存储和执行契约

| 领域 | 权威状态与迁移 |
| --- | --- |
| GitHub 接入 | GitHub App 安装与用户仓库授权决定任务作用域。Webhook 原始事件、PR 和 Issue 的数据库业务记录保有各自 ID。 |
| 执行 | `AgentTeamTask`、任务迭代和 Activity 保存业务生命周期及执行证据。已提交任务的恢复复用相同任务 ID、工作区锁、执行轮次、租约和 fencing。 |
| 并发 | GitHub 工作任务之间独立调度。保留单个资源的重复任务保护、扣费准入、沙箱资源预算和通知 Provider 预算。旧全站任务容量字段退出配置入口和准入路径。 |
| 发布 | 当前授权和目标提交身份决定能否推送。云端任务默认通过独立分支和 Draft PR 交付，由仓库维护者审阅。 |
| 项目记忆 | `repository_memories` 以 GitHub 仓库 ID 隔离项目，版本记录保存在 `repository_memory_revisions`。候选引用原任务和具体证据，核实后才进入上下文。旧 `.sakura` 记忆文件与 `sakura_memory_states` 保留历史状态，起始数据库记忆为空。 |
| 模型 | Setup 验证实际模型调用和工具能力，沿用统一账号及角色绑定。已有连接配置和账号历史继续由既有存储读取。 |
| 计量 | `ai_usage_service` 记录调用证据，现有 Billing Ledger 保留余额、订单、权益及冻结价格。后续 Token-only 迁移必须覆盖 Embedding、Rerank 和后端原生用量，保留历史价格记录。 |

## 测试部署证据

- `ssh server` 的隔离实例运行在 `127.0.0.1:18045`，使用独立的 MySQL、Redis、sandboxd 和工作区。测试套件通过签名重放把 GitHub 事件交给该实例，实际源数据、评论、Review 和 Check Runs 使用测试仓库的 GitHub App。
- 首次 Setup 缺少 AI 时返回 `400 missing_ai_account`。通过 `spark-x2.6` 的真实工具调用后完成初始化，重启后继续使用已持久化的模型配置。OpenAI 兼容同步调用与 SSE 都取得工具调用和供应商 Usage。
- Issue #26 已分析并发布评论，记录 14,963 输入和 1,620 输出 token。[测试 Issue](https://github.com/Sakura520222/sakura-ai-test/issues/26)
- PR #27 的 Review 和两个 Check Runs 已发布，Review 带双语模板对应的中文文案与可操作标签。[测试 PR](https://github.com/Sakura520222/sakura-ai-test/pull/27)
- 对 Issue #26 的已保存摘要执行记忆提取，`spark-x2.6` 返回的候选通过原文证据校验并存入 MySQL。浏览器回归用隔离测试数据覆盖来源、核实、刷新后持久化、删除和修订记录。
- 云端任务 #2 从 Issue #26 固定基准 SHA，执行仓库测试并创建草稿 PR。重复提交返回同一任务 ID。沙箱中的 `pytest -q` 显示 10 项通过，草稿只有新增的 `docs/cloud-task-smoke.md`。[测试草稿 PR](https://github.com/Sakura520222/sakura-ai-test/pull/28)
- 初次云端实测发现主模型之外的角色没有默认路由，以及发布器漏掉新目录中的文件。已分别通过跟随主模型和展开未跟踪文件修复。最终实例的健康响应报告代码修订 `fbb5e8c142be84f2711aebc084bd25f03abceda6`。
- 26 项 Playwright、129 项 Vitest 和 MySQL、PostgreSQL 各 26 项通知数据库回归通过。数据库回归使用隔离数据库和模拟通知 Provider。

### 原生运行时阶段

- 隔离部署的 `485c9e39` 使用容器内的 Pi 1.5.2。真实 `spark-x2.6` 对话收到 13 个文本增量，仓库对话调用 `github_issue` 成功读取测试 Issue #26，两条会话均持久化。实际生成的 PR 正文首行是 `## Summary`，来源链接、验证信息和任务审计各由对应的发布边界保存。
- 签名重放同一条真实 GitHub 失败 Status，测试 PR #29 只创建了一个修复任务。沙箱从 1 个失败、10 个通过修复到 11 个通过。候选含白名单外改动，发布被拒绝，PR 保持原提交。[CI 测试草稿](https://github.com/Sakura520222/sakura-ai-test/pull/29)
- 独立 MySQL 容器从升级前备份恢复，迁移后表数从 116 增至 122。历史用户、审查、Issue、任务、Usage、计费尝试和操作的行数及 ID 指纹一致，重复迁移无变化。升级后再导出和恢复也保留了这些数据与当前 schema checkpoint。
- 前端 27 项 Playwright、129 项 Vitest 通过。真实数据库通知和价格标识回归在 MySQL 通过 32 项，在 PostgreSQL 通过 31 项并跳过 1 项 MySQL 专用场景。
- 隔离部署 `04dc52ac` 将 PR 与 Issue 的工具轮次接入 Pi。测试 Issue #26 的第二次分析完成，固定到本地 SHA `736d9fe21e53f19fa34e566143fc7e8df03f7225`，供应商报告 12,325 输入和 1,477 输出 Token。独立审批复核用真实模型检查了测试 PR #27 的完整单文件补丁，结果为 `clear`。Chat 实测创建了待确认的 GitHub 写入提案，拒绝后再次提交仍保持拒绝状态。
- 第二次 CI 试验使用独立草稿 PR #30 和当时的 120 秒模型预算。真实失败 Status 经签名重放后，无须预先重放 PR-open 事件即可关联到唯一 PR。Agent 的候选变更通过 11 项沙箱测试，但期限内未调用 `finish_task`。平台阻止了对 GitHub 的写入，草稿 #29、#30 的原始 head 均保留。[有预算上限的测试草稿](https://github.com/Sakura520222/sakura-ai-test/pull/30)

### 流响应空闲超时阶段

- 隔离实例 `719d2d40` 移除了任务、单次推理和重试链的累计时限。模型连接的 `ai_api_timeout_seconds` 从首包开始前及每次读入间隔分别计时。模型持续发送数据时，生成继续。旧任务时限字段退出 WebUI 和 API 配置，旧备份可直接导入。
- 该实例的套接字夹具将读取空闲阈值设为 1 秒，连续分包的流约 1.8 秒后完成。后台汇总路径保留报告的 Token 用量。停发的流触发实际 HTTP 读超时，收到正文后未重试或切换供应商。
- 使用默认 120 秒空闲阈值时，独立套接字夹具每 21 秒发送一段正文。请求在 126.14 秒后正常完成，六段正文和实际报告的 Token 用量均保留。
- 真实 `spark-x2.6` Chat 流收到 15 个文本增量。仓库 Chat 成功调用 `github_issue`，真实生成的 Agent PR 正文仍以 `## Summary` 开始。
- Chat、仓库记忆和扫描的执行续租与账务恢复共享同一所有权记录。回收已过账务预留时限的操作时，会跳过仍在续租的实例。Sandbox 命令、Git 与网络连接保留各自的故障控制。
- 测试 PR #31 的真实失败 Status 通过签名重放触发任务 #5。Agent 自主生成修复并结束任务，平台在独立沙箱复验后推送单文件修复 `10a405eaa36a5ce015a0043e6c4854acab451c79`。独立读取 GitHub 上的精确提交并复测，11 项通过。经签名重放这个提交的真实成功 Status 后，任务从 `waiting_ci` 进入 `completed`。临时仓库策略已恢复为 `{}`。[CI 修复草稿与检查](https://github.com/Sakura520222/sakura-ai-test/pull/31)
- 同一部署版本在隔离 MySQL 上通过 32 项通知和价格标识回归，在隔离 PostgreSQL 上通过 31 项并跳过 1 项 MySQL 专用场景。

## 尚待端到端验收的里程碑

- M1 的容器内置 Pi Agent Core 1.5.2。Agent、扫描、Chat 和记忆提炼复用它的原生轮次调度，模型访问和工具权限仍由 Sakura AI 执行。Claude Code、OpenCode 和 Codex CLI 的适配与管理、源码兼容路径退役仍需完成。
- M2 的项目记忆以数据库执行，并对每个来源保存提炼租约、去重和补偿状态。用户画像、全局经验、跨会话检索和冲突合并仍需实现。
- M3 的模型中心统一 Chat、Embedding 和 Rerank 的账号、凭据及能力。启用收费时，新模型调用按供应商实际报告的 Token 结算，历史报价快照保留。检索适配器使用隔离供应商夹具测试，真实检索模型与非兼容协议的验收尚待完成。
- M4 已提供持久会话、图片能力检查、GitHub 查询及人工确认的写入。全工作流共用工具定义、完整 CI 日志查询，以及所有协议下工具交互期间的流式输出仍需完成。
- M5 的扫描和 Issue 代码工具已固定在本地 Git SHA。PR 已接入 Pi 并在自动批准前复核完整补丁。PR 增量换头时仍需将授权快照、diff 缓存、行内评论行号和审批证据绑定至同一个 head，历史深度审查样例也仍需验收。旧执行循环仍服务源码兼容入口。
- M6 已实测 Issue-to-Draft-PR、CI 修复成功回执、去重和自动发布范围。恢复服务可续跑发布前中断的任务，并按准备好的提交核对不明确的发布结果。CI 修复绑定仓库、PR、精确 SHA、触发事件和仓库策略。真实事件的数据由签名夹具转发，公开 Webhook 入口和多副本恢复尚待验收。
- M7 仍需复核 MySQL 与 PostgreSQL 全量升级和备份恢复，以及真实供应商计费与多副本故障恢复。
