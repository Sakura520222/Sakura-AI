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

## 尚待端到端验收的里程碑

- M1 和 M5 需要原生 Pi 运行时、Claude Code/OpenCode/Codex CLI 适配和共用工作流切换。迁移期间保留现有业务任务表、Activity、权限与沙箱边界。
- M2 的项目记忆以数据库执行，用户画像、全局经验、跨会话检索、冲突合并与失败后补偿仍需实现。
- M3 的首次 AI 验证和实际用量回归独立验收。Embedding/Rerank 配置并入同一模型目录、Token-only 切换及账单迁移仍需完成。
- M4 的对话、共享平台工具及副作用授权仍需接入统一运行时。
- M6 已验证实际 Issue-to-Draft-PR。运行中断后的自动恢复、发布结果不明的自动核对及 CI 自动修复仍需实现。CI 修复应按仓库、PR、精确 head SHA 和失败事件绑定。
- M7 需要 MySQL 与 PostgreSQL 备份恢复、真实 GitHub 与 AI 调用、并发和多副本故障恢复的交付证据。
