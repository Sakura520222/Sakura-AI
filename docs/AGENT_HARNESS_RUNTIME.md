# Agent Harness 2.0 运行行为

`/agent` 在配置和凭据就绪后默认无人值守。它可持续读取、搜索、修改、执行测试和创建只读子 Agent，直到明确完成、用户取消或遇到真实故障。模型轮次、累计工具调用及任务步数没有新增硬预算，不会因次数达到阈值强制总结或切换模型。重复相同操作仅触发自主策略自检，详见[仓库规则与 Skills](AGENT_REPOSITORY_CONTEXT.md)。

## Pi 编排

Docker 镜像内置锁定的 [Pi Agent Core 1.5.2](https://github.com/earendil-works/pi/tree/v1.5.2/packages/agent)。Pi 调度新会话轮次、工具调用和继续消息。模型调用仍经 Sakura 的 Provider 和用量服务，实际工具由平台校验权限并交给现有执行器。Pi 子进程的文件读取权限限于安装目录，模型和仓库无法向它传入可执行脚本、进程参数或凭据。符合条件的连续只读调用仍由平台并行执行，写入有各自的工作区屏障。

源码调试可用 Node.js 22.19 或更新版本在仓库根目录执行 `npm ci --ignore-scripts --prefix backend/runtime/pi`。已安装 Pi 后，Agent 会话审计记录 Backend 和版本。已持久化的消息、工具账本与用量仍由 Sakura 管理。省略源码安装步骤时，原有 Agent 任务使用兼容驱动。

Pi 仓库对话的「替我批准」会把用户近期消息、已送达的引导和完整的写入提案交给当前主模型审核。审核是独立的流式调用，沿用本轮已选择的模型配置和计量操作。模型审核期间释放数据库锁。AI 判断可以继续时，服务端重新核对仓库、会话租约和审批模式，再提交执行。高风险或需要明确授权的操作会显示人工审批及原因。审核超时、内容无效或证据不足时，操作保留失败回执，可重新发起。同一轮的相同操作复用已有回执。

仓库记忆提炼也通过同一编排入口调用计量后的摘要模型。每项提炼以仓库 ID、来源类型和来源记录 ID 唯一入库。过期执行权可由实例重启后的恢复任务接管，只有当前执行权能同时提交候选和结束状态。模型提供的证据须与已保存来源原文相符；管理员核实前，候选不会进入后续上下文。完成或耗尽后，仅保留必要的任务来源和诊断字段。

Issue 分析默认使用 Pi 调度模型和工具轮次。关系证据、图片附件、Activity 消息顺序、超时收尾及协议修复沿用 Issue 分析服务，结果由同一发布协调器提交。Issue 的标签、评论与关系证据沿用授权的 GitHub App。第一次请求代码时，按投递或重分析身份记录经授权仓库的 SHA，后续重试使用同一提交。文件读取、目录和搜索仅访问该提交的本地 Git 对象。没有代码需求时无需拉取；无法取得所需快照时终止本轮分析。源码部署未安装 Pi 时，Issue 分析使用兼容驱动并共用相同的模型、工具和发布回调。

PR 审查同样使用 Pi 调度模型和工具轮次。每轮模型调用继续消费增量指导和压缩后的有效历史；工具结果按原顺序写入 Activity，阶段进度继续发送给 Check Run。协议修复与最终发布沿用已有流程。PR 仓库证据继续使用 GitHub App 授权的工具接口。源码安装缺少 Pi 时，兼容驱动共用相同的模型、工具和结果回调。

## Claude Code 协议验证

`ClaudeCodeAdapter` 通过官方 `stream-json` 协议执行受管文本轮次。Sakura 分配会话 UUID，校验初始化、模型消息、`assistant` 分片与正常结束。CLI 使用安全模式，工具与 MCP 清单保持为空。固定版本仍报告的内置组件清单仅用于验证版本行为。原生工作容器使用空工作目录、只读根文件系统和隔离网络。 [CLI 参考](https://code.claude.com/docs/en/cli-reference)

启动器仅通过私有模型套接字转发一条本轮 Messages 请求。App 验证活跃租约和原生会话，按已获授权的模型重建请求，使用实际供应商流结束时报告的用量结算。原生 `result.usage`、`modelUsage` 和 `total_cost_usd` 只保留在协议边界内。收到的上游字节刷新流的空闲计时。 [流式用量](https://platform.claude.com/docs/en/build-with-claude/streaming)

受管诊断可以初始化官方 Claude Agent SDK 0.2.185 wheel 内的 Claude Code CLI 2.1.328。可选的 `claude-enrollment.json` 沿用 OpenCode 控制目录、身份和字段约束，`schema` 为 `sakura-claude-code-init-v1`，`release` 为 `0.2.185`。探针持有已授权工作区的租约，镜像内使用空的 `/workspace` 和独立配置目录。sandboxd 只接受一次固定初始化并核对清理结果。隔离测试验证了只读根文件系统、禁用网络、非 root 和无挂载。

断网 SDK 夹具提供单个 MCP 工具。`default` 场景验证人工批准执行一次、人工拒绝时执行零次。`bypassPermissions` 场景直接执行一次，审批回调触发零次。三种场景都核对原生模式回执、工具调用 ID、参数和用量，模型流由夹具提供。[Claude Agent SDK 审批模式](https://code.claude.com/docs/en/agent-sdk/permissions)

普通 Chat 已接入受管文本轮次，沿用会话归属、历史、记忆、流式回复、队列和账单。仓库写入、原生工具审批和通用云端任务调度仍需联合验收。

## 完成、并发与取消

普通 assistant 文本不是成功事件。只有运行时认可的 `finish_task` 才能正常完成；必需的 `before_finish` 检查失败时，模型收到失败证据并可继续修正。其他工具的返回值不能伪造终态。取消、不可恢复错误和无法安全继续的 blocked 状态保留各自原因；blocked 不表示等待人工授权。

同批安全读取并行执行，结果按模型调用顺序持久化。文件修改、Shell、Skill 状态变更和完成检查独占工作区；命令 Hook 和它所验证的工具处于同一个屏障中。进程内使用写入优先的读写屏障；进程间对共享工作区目录使用内核 advisory lock，读取共享、写入独占。锁等待不设任务预算，取消释放等待状态，进程退出释放锁；不在仓库内创建可替换的锁文件。

进程间锁要求各 worker 访问同一支持 `flock` 的文件系统目录。它不提供跨机器独立副本协调，也不等于任务/session 的分布式所有权租约。数据库行锁和子会话唯一约束不能被描述为完整的跨 worker 所有权保证。

POSIX 锁能力不会成为整个后端的导入依赖。Windows 等缺少 `fcntl` 或安全目录打开能力的宿主仍可导入/启动普通后端；若实际执行 Harness 工作区操作，则明确返回 `workspace_lock_unavailable`，不会默默退回仅进程内互斥。这不代表已实现 Windows 原生 Harness 工作区执行。

取消会通知并等待并行工具、命令进程和子 Agent 清理，再释放工作区屏障。崩溃恢复不会盲目重放可能已经执行的写入；工具和 Hook 的 admitted/completed 副作用账本用于识别不确定操作。已有任务恢复入口用于故障处置，正常工作不需要点击继续。

通过任务事件发出的取消保留结构化 `cancelled` 结果；宿主直接调用 `Task.cancel()` 时，协程清理后继续抛出取消，供服务关闭和上层 worker 识别。后续清理错误有安全日志，不覆盖已收到的外部取消。审计记录使用独立角色并保留历史 metadata，不占用 Live View 的会话消息页；界面继续补读后续页和加载期间到达的 SSE 更新。

## 只读子 Agent

主 Agent 使用 `spawn_agent(task=...)` 创建独立的 durable session，通过 `wait_agent(agent_id=...)` 取回结构化结果，通过 `cancel_agent(agent_id=...)` 取消。任务和父会话身份由数据库验证，不能等待或取消另一任务的子会话。关闭父会话会取消并等待尚未完成的后代。

`agent_team_subagent_concurrency` 默认 `4`，表示同时运行的子 Agent 数；其余任务排队，完成后释放运行位置。它不是累计调用次数上限。子 Agent 使用现有 `agent_team` 模型配置，没有根据角色或累计次数切换便宜模型。

子 Agent 只能使用运行时允许的读取、目录、搜索、diff、项目识别、Web 和经部署配置标记为只读的 MCP 工具。不能写文件、运行 Shell、修改 Git、激活 Skill 或递归创建 Agent。只读范围和继承的 Skill 限制随父子映射一起持久化；直接恢复子会话也无法移除限制。已创建子 Agent 的等待、取消和清理不会因撤销新建权限而失效。

搜索和 Git 检查使用 `READ_ONLY` 执行域。Sandbox 挂载工作区/Git 元数据为只读且禁止网络；本地源码模式要求 Linux x86_64/arm64、Landlock ABI ≥ 3 和 libseccomp，通过系统边界拒绝文件修改和网络。后端不支持只读域时明确失败，不回退到可写执行。macOS 本地进程的只读执行域尚不支持；应使用具备 `read_only` 能力的 Sandbox。升级时需同时部署支持该 profile 的 sandboxd/runner，旧 daemon 不会被当作只读后端使用。

`check_changes` 还要求所选后端的 Git 支持 `--no-lazy-fetch`（上游 Git **2.45+**），以禁止检查过程中隐式获取缺失对象。旧版本在读取配置的前置检查中返回非终止 `GIT_READ_ONLY_UNSUPPORTED` 错误；不会继续执行 status/diff，也不会去掉保护选项重试。可以升级该后端 Git 或选用兼容的 Sandbox runner，其他工具仍可继续使用。该最低依赖要求同样适用于源码部署的系统 Git。

内容搜索先在选定 runner 枚举文本候选，再通过与普通读取一致的描述符边界重读并生成匹配。符号链接、硬链接和特殊文件不参与结果；返回内容/统计不采用未验证的 grep 输出。关键词是固定字符串，换行分隔的关键词作为备选；忽略大小写使用统一的 Unicode casefold。候选输出不完整时标记截断，取消会等当前读取退出，不留下继续扫描的线程。runner 失败时不会改走宿主搜索。

## 配置与边界

[插件管理](AGENT_PLUGINS.md)统一提供现有 Skills 管理入口及 MCP/Hooks 的部署配置。默认 permission profile 是 `autonomous`；常规工作没有新增逐工具批准。

| Profile | 行为 |
|---|---|
| `read_only` | 仅只读工具与被允许的外部读取；禁止写入及 Shell |
| `workspace_write` | 工作区读写和断网 Shell；禁止外部工具/发布/依赖出网 |
| `autonomous` | 普通自主开发、子 Agent、已配置 MCP、现有依赖和发布流程；继续服从部署网络设置 |
| `full_access` | 管理员配置的最大 capability 集合；仍不关闭 Sandbox、路径或秘密边界 |

`workspace_write` 的断网要求在执行器中强制收窄，即使部署网络设置是 `full_access` 也不会获得出网。本地源码 runner 无法兑现该网络隔离时明确拒绝，使用 Sandbox 可执行断网 Shell。主会话的默认 `autonomous` 保持已有网络设置语义：默认 `web_tools` 下普通 Shell 断网，依赖命令按 #604 获取执行级临时出网；#627 继续处理 bootstrap 重试和降级诊断。没有第二套网络授权系统。

能力和插件策略在真实调用时重新读取。模型/仓库不能选择 Docker 网络、挂载、宿主命名空间、环境秘密或关闭 Sandbox。MCP 的只读分类来自部署配置，远端服务自己的 hint 不能扩权；应只将可信、确实只读的远端操作标为只读。

Hook 的独立参数 `{workspace}` 由所选执行后端展开：本地是实际工作区路径，Sandbox 是容器中的 `/workspace`。仓库内容不能安装命令 Hook。Hook 依赖已有 runner 的单次执行/进程清理设置，没有新增任务累计预算。

## 持久化、压缩与用量

数据库新增 `agent_team_subagents`（父子会话与历史范围）和 `agent_team_usage`（provider usage receipt）表，沿用现有模型建表流程；不重写已有历史列或推算旧任务用量。插件设置在 `app_config` 中，现有配置备份导入/导出尚不包含插件专用设置；迁移部署时应独立保存插件配置及部署凭据。

主/子 Agent 和摘要请求的实际 provider usage 在模型返回后、执行它选定的工具前持久化，并与任务统计增量在同一事务提交。重复 receipt 不重复计数；这里记录用量和估算费用，不新增扣款。provider 已产生回复但本进程在首次持久化前崩溃的极小窗口无法凭本地 receipt 重建，也不虚构 token 数。

每次实际压缩记录压缩前后 token **估计**和保留证据标识，保留当前任务、真实用户指导、最近完整工具批次和未解决错误。审计不存放秘密、原始工具参数或完整正文，也不成为新的模型/用户消息。usage 持久化失败不会被压缩 fallback 吞掉后继续请求模型。

本地和模拟验证的确切边界见[验收记录](https://github.com/Sakura520222/Sakura-AI/blob/develop/docs/AGENT_HARNESS_2_ACCEPTANCE.md)。真实 provider 完成率、生产 MySQL 竞争、多主机执行和实际 Docker 部署不能由 SQLite、HTTP fixture 或生成的容器命令推断。

## 云端任务恢复与 CI 修复

云端任务沿用 Agent 的任务 ID、工作区、活动记录与账单。Worker 中断后，服务会确认原执行租约已过期，再从已保存的工作区和检查点继续。恢复沿用同一个计费操作。准备发布时会先保存具体的 GitHub 提交 SHA。服务只会核对或继续已验证 SHA 的草稿 PR 发布，无法确认的远端状态保留为待人工核对。

管理员可在 Agent 设置的「CI 自动修复策略」中按仓库授权。下面的例子允许已授权的 `maintainer` 为指定同仓库 PR 修复名为 `tests` 的检查，发布范围限于 `src/`，并使用隔离工作区执行配置中的测试。每个 PR 最多获得一次自动修复。修复通过本地验证并推送后，任务会等待同一检查提供方对新提交回报结果。再次失败或无法确认时交由人工处理。

```json
{
  "owner/repository": {
    "administrator": "maintainer",
    "base_branches": ["main"],
    "head_prefixes": ["feature/"],
    "checks": ["tests"],
    "allowed_paths": ["src/"],
    "test_argv": ["python", "-m", "pytest", "-q"],
    "test_timeout_seconds": 300
  }
}
```

可以使用 Check Run 名、Actions Job 或 Workflow 名、状态 Context，或 `suite:<app-slug>`。GitHub App 需要订阅对应事件，并能查询该检查及更新获准的 PR 分支。服务会复核失败记录、PR、head SHA、运行尝试与当前策略，执行测试后也会确认待提交文件内容保持一致。

对于漏送的 Actions Workflow Run 事件，可在同一仓库规则中填写 `"recovery": {"installation_id": 12345, "workflows": {"tests": 67890}}`。填写当前 GitHub App 安装 ID，并把 `checks` 中的 Workflow 名映射到其数字 ID。服务每 15 分钟最多扫描该仓库一次，每个允许的 base 分支读取最近更新的 4 个开放 PR，每仓最多核对 6 个符合规则的同仓库 PR。查询限定到各 PR 当前 head SHA 上指定 Workflow 的最新运行。发现一小时内的失败时，单独记录经鉴权的 GitHub API 观察证据并走原有准入流程。已经自动修复过的 PR 仍受单次上限约束。其他检查类型仍由签名 webhook 接入。

模型流有有效响应时，自动修复可持续运行。发布前的沙箱测试由 `test_timeout_seconds` 单独限时。测试超时后，任务保留执行证据和工作区供人工检查。

### GitHub 只读工具

Chat 与云端任务共享分支、Issue、PR、Check Run、Actions run/job 和 Commit Status 的查询定义。查询使用宿主任务当前授权的仓库。PR 相关结果携带具体 head SHA，指定 SHA、run 或尝试编号时会核对对应关系。云端任务工具还受当前 Agent 网络策略和运行权限约束。

`github_ci_diagnostics` 返回同一 PR 和 head SHA 已记录的检查输出、标注和失败步骤，超出体积限制的诊断会计入省略数。`github_workflow_job` 提供对应 GitHub 作业的日志链接。`github_workflow_job_logs` 核对 head、run、attempt 和 job 后读取日志开头最多 64 KiB，返回最多 16 KiB 的脱敏文本并标出是否省略。返回前复核仓库权限和 PR head。安装令牌仅用于 GitHub API，独立下载连接只访问允许的 GitHub Actions 存储主机。审计保留查询范围、结果及预览长度。完整日志由 GitHub 按访问权限展示。

## Codex CLI 外部后端

管理员可通过 `GET /api/v1/agent/runtime` 查询 Codex CLI 适配状态。协议客户端目前通过模拟 JSONL 双工通道验证握手、消息流、取消和空闲会话恢复。每次恢复都核对原线程身份及空闲状态，历史输入由线程持有，恢复请求不提交新任务。适配器拒绝提升权限、读取凭据及未接入的平台工具请求。 [Codex App Server](https://learn.chatgpt.com/docs/app-server)

Codex 由受保护的部署登记和运行时目录提供。仓库 Chat 的只读查询和云端任务的原生文件编辑按各自的模型、工具与任务权限准入。供应商调用与用量由同一账本记录。[Codex 工具配置](https://learn.chatgpt.com/docs/config-file/config-basic)

### sandboxd 受管双工协议

受管端点与一次性执行端点共享由 daemon 保护的 Unix socket 和受信运行时适配器。启动请求只提供后端标识、请求 ID 与工作区 key。镜像来自已校验的不可变 daemon 配置，Codex argv、只读模式及网络配置由服务端固定。工作区身份变化会撤销会话。

Docker 适配器核对本地 Linux 镜像摘要后，使用固定参数启动无 TTY 的 stdin/stdout 会话。镜像声明额外环境变量或数据卷时启动失败。容器断网、以非 root 运行、工作区只读且不包含嵌套挂载。Docker 不保存受管会话输出。受管会话与一次性执行使用同一工作区锁，确认关闭 CLI 附着进程且销毁容器后才释放锁。 [Docker 启动与附着](https://docs.docker.com/reference/cli/docker/container/start/)

- `POST /v1/runtime-sessions` 返回一次性的会话令牌和帧上限。
- `POST /v1/runtime-sessions/{id}/stdin/{seq}` 写入一行 JSONL。仅接受获准的握手、只读 turn、interrupt 和拒绝权限的响应。
- `GET /v1/runtime-sessions/{id}/stdout/{seq}` 返回一帧或等待状态。收发序号从 0 开始，同一序号的最近一次结果可以重试。
- `POST /v1/runtime-sessions/{id}/cancel` 停止会话并收尾。各会话操作通过 `X-Sakura-Session-Token` 核对归属。

轮询与重放不延长会话，实际输入或输出进度续期。未知写入结果会关闭会话，清理结果不明时工作区保持锁定。受管通道等待持久线程所有权验证后再开放 resume。

### Responses 计量契约

Codex App Server 的模型请求走独立的 Responses SSE 接口。JSON-RPC 通道的 `thread/tokenUsage/updated` 只用于诊断。受管 Docker 运行时可以通过显式的内部绑定，为当前容器附加一个独占且只读的 Unix socket 目录。只允许固定的本地 `POST /v1/responses`，由 Linux peer UID/GID、私有父目录和 socket 文件身份约束访问。容器继续断网，socket 不包含任何上游凭据。实例取消时关闭该 socket 和活动流。固定启动器仅监听容器内 `127.0.0.1:7445`，将唯一许可的 HTTP 路径转到上述 Unix socket。启动器启动固定的 App Server 进程，提供商设置指向本地代理，透传 App Server 的 JSONL stdin/stdout，并丢弃 stderr。此阶段的单请求文本夹具无模型网络调用。 [Codex Gateway 兼容要求](https://learn.chatgpt.com/docs/enterprise/gateway-compatibility)

内部计量契约绑定 Agent 任务、会话、服务端分配的调用身份及已选账号和模型，先持久化实际调用记录，再开始读取提供商事件。同一调用不可重发。读空闲窗口随事件推进，撤销权限或取消会停止事件转发。仅使用 `response.created` 和 `response.completed` 相互对应的提供商响应计量，缺失或不完整用量进入待对账。此契约目前通过 SQLite 和进程内提供商夹具验证。 [Responses 流式事件](https://developers.openai.com/api/reference/resources/responses/streaming-events)

跨进程登记夹具通过现有 App 到 sandboxd 的私有 Unix 控制协议交换单次请求和有序 SSE 帧。App 先核对 SQL 中仍存活的 Agent 租约、任务执行轮次和工作区，再提交固定镜像摘要与冻结模型。sandboxd 需要注入独立登记授权器，并用同一会话令牌核对后续读写。原生进程只拥有其私有 provider socket。会话和调用 ID 在同一任务执行轮次内保持稳定。已持有令牌的控制端可重读当前请求，也可重试最近一帧的相同回执。daemon 重启会终止旧会话。账本继续拦截已有或结果未知的发送，保留待对账证据。正式入口当前未安装登记授权器与控制路由。

登记授权由 App 通过独立 Unix socket 委托给 sandboxd。App 主动发放与同一任务租约、镜像和模型绑定的承诺，sandboxd 定期复核。双端核对 Linux `SO_PEERCRED`、文件 UID/GID 与模式，sandboxd 钉住已连接授权端点的 inode。授权端点消失、租约撤回或身份变化会关闭已有会话。容器只看到自己的 provider socket。普通 App 和 sandboxd 工厂都不创建这条授权链。

可复现的 Linux 验证入口使用 Python 3.14 及已安装的 sandboxer 测试依赖。测试监督器以 root 启动仓库内夹具的两个独立无特权 UID，运行期间无供应商连接。它验证结构化文本、调用重放、租约撤销及 App 授权进程失联时的断流。

```sh
sudo env "PYTHONPATH=$PWD:$PWD/sandboxer/src" "$VIRTUAL_ENV/bin/python" -m pytest -q \
  sandboxer/tests/integration/test_provider_registration_ipc.py
```

隔离接入需要 App 在部署指定的私有目录中显式启动 `CodexRegistrationAuthority.serve()`，将同一授权对象交给 `CodexProviderControl`。sandboxd 在授权器就绪后用 `UnixProviderAuthorizer` 钉住该目录，并将其交给 `create_app(authorize_provider_registration=...)`。目录和 socket 分别要求 `0750` 和 `0660`，双方使用部署固定的 UID 与共同组。App 重启后旧的 inode 与授权不复用，已有调用仍受持久账本去重约束。

### Codex 专用 runner 制品

构建脚本固定 Codex v0.170.0。它先将压缩发布资产复制到私有目录，校验发布页面给出的 SHA256 和大小，再提取预期架构的静态 ELF。随后用本地 Go 工具链离线编译启动器并产出 scratch 根文件系统。应将制品导入为专用镜像并记录对应镜像 ID。 [OpenAI Codex v0.170.0 官方发布](https://github.com/openai/codex/releases/tag/rust-v0.170.0)

```sh
python sandboxer/scripts/build_codex_runner.py --platform linux/amd64 \
  --asset codex-x86_64-unknown-linux-musl.tar.gz --output codex-runner.tar
docker image import --platform linux/amd64 \
  --change 'LABEL ai.sakura.codex.release=0.170.0' \
  --change 'LABEL ai.sakura.codex.schema=sakura-codex-text-v1' \
  codex-runner.tar sakura-codex-runner:0.170.0
docker image inspect --format '{{.Id}}' sakura-codex-runner:0.170.0
```

Linux amd64 已验证官方 App Server 的初始化、纯文本轮次和只读工具续接。`CODEX_HOME` 是空 tmpfs。容器无网络、以 UID 65532 运行，根文件系统及工作区只读。App 和 sandboxd 经私有 Unix 连接登记。模型计量使用上游 Responses 流实际用量。CLI 累计用量用于诊断。 [App Server 初始化](https://learn.chatgpt.com/docs/app-server#initialization)

## OpenCode ACP 协议验证

OpenCode 的测试适配固定官方不可变版本 `1.19.6` 与 ACP v1。它使用标准 JSON-RPC 请求和流事件，校验隔离实例身份、会话 ID、模型与只读模式，客户端不声明文件或终端能力，启动配置拒绝全部工具。接收的权限请求会明确取消。可见文本之外的分片、命令清单与汇总用量不会成为任务输出或结算证据。 [OpenCode 1.19.6](https://github.com/anomalyco/opencode/releases/tag/v1.19.6) [ACP v1 提示轮次](https://agentclientprotocol.com/protocol/v1/prompt-turn)

取消以匹配的请求结果为准。若流中断且上一轮结果未知，会丢弃旧的续接凭据。已明确结束的轮次可以用 `session/load` 读取历史，逐条核对会话、消息 ID 和文本摘要。校验通过后，调用者才可发送新的请求。ACP v1 的 `session/resume` 不回放历史，此适配使用 `session/load` 完成核验。 [ACP v1 会话恢复](https://agentclientprotocol.com/protocol/v1/session-setup#loading-sessions)

AMD64 原生验收使用生产启动器和宿主私有 Socket，在断网、只读、非 root 容器完成单次流式请求及 `session/load`。App 以已授权账号调用统一适配器。合成上游报告 19 输入和 5 输出 Token，隔离账本按明确计价结算一次。后台标题与摘要生成由启动配置关闭。OpenCode 的 loopback HTTP 服务留在隔离容器内。管理员目录当前提供 ACP 探测，产品任务调度仍待接入。[OpenCode 1.19.6 ACP 实现](https://github.com/anomalyco/opencode/blob/v1.19.6/packages/opencode/src/cli/cmd/acp.ts)

构建器校验两个架构的固定官方发布文件和 ELF 架构，离线构建 Go 启动器。构建上下文包含 Dockerfile、OpenCode 和启动器。Dockerfile 固定基础镜像摘要及 `opencode acp` 探测入口。

```sh
python -m sandboxer.scripts.build_opencode_runner --platform linux/amd64 \
  --asset opencode-linux-x64.tar.gz --output opencode-runner-context.tar
docker build --platform linux/amd64 -t sakura-opencode-acceptance:1.19.6 - < opencode-runner-context.tar
docker image inspect --format '{{.Id}}' sakura-opencode-acceptance:1.19.6
```

Claude Agent SDK 0.2.185 也通过了官方 AMD64 wheel 的制品校验及无网络容器中的结构化初始化。该探针没有发送模型输入。[Claude Agent SDK](https://pypi.org/project/claude-agent-sdk/0.2.185/)

完整端到端夹具使用上面已校验的本地镜像。v0.170.0 的注册 turn 使用 `readOnly` 和 `networkAccess: false`，并保留外层 Docker 只读/无网边界。代理只投影已知版本的原生请求为纯文本，丢弃工具声明和会话元数据，拒绝工具调用、工具结果和附件。合成供应商的完成事件在 App 持久化用量并封尾后才发送，避免原生进程读到终态后过早关闭 HTTP 导致丢失 turn 通知。

```sh
sudo env "PYTHONPATH=$PWD:$PWD/sandboxer/src" \
  "SAKURA_CODEX_TEXT_FIXTURE_IMAGE=$(docker image inspect --format '{{.Id}}' sakura-codex-runner:0.170.0)" \
  "$VIRTUAL_ENV/bin/python" -m pytest -q -s sandboxer/tests/integration/test_codex_native_text_turn.py
```

### 显式真实 Responses 上游验收

已在隔离验证服务器用部署账号完成官方 Codex 纯文本轮次。实际网关收到一次请求，隔离账本记录 4,939 输入、41 输出 Token 和一次收费。测试角色原配置为 OpenAI-compatible，使用同账号的显式 Responses 投影。

同一夹具另有独立的真实上游验收入口。普通测试保持合成上游。真实验收在授权的独立 Linux 源码环境中运行，从现有 App 连接配置以只读会话解析指定角色的首个有效候选。进程内恢复现有账号解密设置与读取空闲配置，只向该冻结账号发起一次无工具文本请求。用量、尝试和收费凭证写入 pytest 的临时 SQLite 审计账本。服务实例、角色配置和正式账本不参与写入。

使用已经核验摘要的 v0.170.0 本地镜像，在正常可读的 App 连接配置与解密环境中调用下列单个用例。`SAKURA_CONNECTION_CONFIG_PATH` 仅在需要指定已有连接文件时设置为该文件路径。命令不接收供应商密钥或地址。用例只输出验证状态、请求次数与测试用量，不输出原始回复、请求正文或端点资料。

```sh
env "PYTHONPATH=$PWD:$PWD/sandboxer/src" \
  "SAKURA_CODEX_TEXT_FIXTURE_IMAGE=$(docker image inspect --format '{{.Id}}' sakura-codex-runner:0.170.0)" \
  SAKURA_CODEX_TEXT_LIVE_ROLE=agent_team \
  "$VIRTUAL_ENV/bin/python" -m pytest -q -s --tb=no --show-capture=no \
  sandboxer/tests/integration/test_codex_native_text_turn.py::test_pinned_codex_text_turn_with_configured_provider
```

若授权验收的同一 HTTPS 网关已验证支持 Responses，而已有角色仍配置为 OpenAI-compatible，可在上述单次验收命令中显式增加 `SAKURA_CODEX_TEXT_PROJECT_RESPONSES=1`。夹具保留解析后的账号、模型、凭据与 HTTPS 基础路径，只通过现有端点解析器选择 `responses` 操作。该投影仅存在于验收进程，未设置时仍要求账号已明确配置 Responses。

验收失败时仍输出 `native_diagnostics`。它只包含控制、套接字、供应商发送和账本的阶段计数，已知字段的名称和类型，以及固定的错误类别/状态码。未知字段只计数。App Server 的错误描述、请求和响应正文、配置值与凭据不会出现在该输出里。

固定版 v0.170.0 对内置目录之外的模型可能附加 `multi_agent_v1` 声明。纯文本适配层只识别这个已观测命名空间及其固定的五条声明形状，并在计量发送前整体丢弃，输出 `tools: []`。工具调用、工具结果、附件和其他命名空间仍被拒绝。

### 受信部署登记

App 与 sandboxd 从同一 Unix 控制目录读取受保护的 `codex-enrollment.json`。目录应为 `root:<socket_group>`、权限 `0750`，manifest 应为同一所有者、权限 `0640`。App 在正常引导后启动授权服务。进程有效 UID/GID 必须与声明一致。共享文件组单独核验。目录缺失、文件变更、身份失配或授权 socket 失联都会拒绝登记或撤销既有会话。

授权 socket 位于同一控制目录下的 `codex-authority/`，该子目录应由 `app_uid:<socket_group>` 持有并使用 `0750`。容器部署若需要写入，只给 App 单独挂载该专用子目录为可写，原有 sandboxd 控制目录继续只读。sandboxd 等到 App socket 就绪，再按实际对端身份固定该端点。App 授权 socket 换代后，旧 sandboxd 实例拒绝复用。

以下 manifest 开启 Chat 只读查询。镜像填写已核验的专用镜像不可变 ID，模型填写此部署允许的精确模型 ID。省略 `read_tools` 或 `chat_read_tools` 时对应能力关闭。UID/GID 示例适用于两服务实际都以 root 有效身份运行的隔离环境。

```json
{
  "schema": "sakura-codex-text-v1",
  "release": "0.170.0",
  "image_digest": "sha256:<verified dedicated image ID>",
  "model_id": "gpt-5.5",
  "app_uid": 0,
  "app_gid": 0,
  "daemon_uid": 0,
  "daemon_gid": 0,
  "socket_group": 9473,
  "read_tools": true,
  "chat_read_tools": true
}
```

登记时核对本地镜像 ID、平台、标签、环境与数据卷。普通 `/exec` 使用原有任务镜像。Codex 只挂载自己的只读 provider socket，使用容器内空只读 `/workspace`，以固定非 root UID 断网运行。会话空闲租约按实际 I/O 或 provider 帧更新。

在「设置 → AI」中为主角色配置同一 ID 的 OpenAI Responses 模型。账号可以选择官方 OpenAI 或支持 Responses 的自定义端点，模型需支持 Chat、流式响应、工具和 Token 用量。在关联仓库的对话中，能力检查通过便会显示「运行时」选项。选择「Codex 只读查询」后，可按任务编号查阅本人在当前仓库中的云端任务发布证据。该轮仅收文本，返回已核对的 PR 和提交。对话默认使用 Pi。请求 ID 重放返回已登记的回合，由已有账本去重。

隔离工厂验收从空测试账本生成 manifest 并走实际 App、sandboxd 工厂。使用上述带标签的专用镜像，执行下列 Linux 用例。它检查只挂 provider socket、宿主工作区未被挂载或改权，以及 App 授权服务关闭后登记失效。

```sh
env "PYTHONPATH=$PWD:$PWD/sandboxer/src" \
  "SAKURA_CODEX_ENROLLED_FIXTURE_IMAGE=$(docker image inspect --format '{{.Id}}' sakura-codex-runner:0.170.0)" \
  "$VIRTUAL_ENV/bin/python" -m pytest -q -s \
  sandboxer/tests/integration/test_codex_native_text_turn.py::test_enrolled_deployment_factories_keep_container_unmounted_and_revoke
```

## Codex 动态工具协议边界

固定的 `codex-cli 0.170.0` 已通过独立断网夹具验证实验型 `dynamicTools`。夹具使用空的容器工作目录，只挂载合成 provider 的 Unix 套接字。原生服务器发出 `item/started`、`item/tool/call` 和 `item/completed`。夹具按相同线程、轮次和 `callId` 返回单个固定符号查询结果，随后收到了带原 `call_id` 的 `function_call`、`function_call_output` 及最终回复。这里的响应和用量来自合成 provider。 [Codex App Server 动态工具](https://learn.chatgpt.com/docs/app-server#dynamic-tool-calls-experimental)

生产文本通路的请求只包含文本。登记只读工具后可追加一次 Responses 请求，按已登记的函数、调用 ID、精确参数和已验证的工具结果复核续接。两段请求分别使用平台生成的身份和同一授权账号计量。 [Responses 函数调用](https://developers.openai.com/api/docs/guides/function-calling)

原生夹具在第二次合成响应之前校验首段的原始消息前缀、模型和工具声明、线程与轮次元数据。续接只允许追加已观察到的那条函数调用，以及同一 `call_id` 下此前批准的确切文本结果。原生生成的 `fco_…` 仅作线协议字段。测试覆盖重复提交、篡改及撤权。

有本地校验过的官方 amd64 镜像时，可在 Linux 隔离主机通过 `SAKURA_CODEX_DYNAMIC_FIXTURE_IMAGE=sha256:…` 运行 `sandboxer/tests/integration/test_codex_native_dynamic_tool_contract.py`。该测试使用合成响应，并验证容器结束。

## Pi 工作区审批

WebUI 新建 Pi 云端任务默认使用「替我批准」。Pi 执行会改变工作区的工具前，由独立的模型调用核对用户目标、已收到的引导和此次工具参数。常规修改和测试可直接执行。审核识别到明确风险或授权缺口时，任务详情显示具体操作和原因，等待任务拥有者或管理员决定。模型审核中断或结论不明确时，该次工具会被阻止，Agent 可调整操作后再尝试。

「请求批准」在相关工作区操作前等待用户决定。「完全访问」直接执行工作区操作。三种模式都由任务的仓库授权、执行租约和隔离策略约束。每项决定只适用于当次工具，暂停、取消或续跑会使旧决定失效。Chat 切换到「替我批准」后，Pi 重新提出同一待批操作时会使用 AI 审核，审核通过后复用原操作回执。

## Codex 原生工作区

受管 App 与 sandboxd 可为已有 SQL 执行租约的任务登记原生工作区轮次。部署登记追加 `workspace_modes`，列出此镜像支持的 `ask`、`auto` 或 `bypass`，并使用带 `ai.sakura.codex.schema=sakura-codex-workspace-v1` 标签的已验证镜像。App 在首个模型请求前保存实际会话 ID、轮次 ID 和镜像绑定。请求批准交给原生 App Server，替我批准使用原生审查器，完全访问在登记的工具范围内直接执行，跳过人工和自动审批。 [Codex App Server 审批协议](https://learn.chatgpt.com/docs/app-server#approvals)

在登记文件中使用本地已安装的 `仓库@sha256:摘要`，然后在管理员运行时目录登记并激活该制品。为 Agent 角色配置与登记匹配的 OpenAI Responses 模型，保留流式响应、工具和 Token 用量能力。部署的执行后端需为 Docker sandboxd，权限策略需允许工作区读写。创建云端任务时可以选择 Codex，并从部署提供的「请求批准」「替我批准」和「完全访问」中选择。优先选中可用的「请求批准」。提交会固定制品摘要、审批模式、模型路由和仓库基准提交。

sandboxd 使用已绑定的模型 ID 和上下文大小，为每个工作区轮次生成只读 Codex 启动档案。自定义模型名也能在原生客户端声明 `apply_patch`。中继向 Responses 供应商发送标准 JSON 函数定义，核对完整参数和用量后才向 Codex 转发原生补丁事件。续接请求带上已执行函数的结果，保留网关提供的不透明推理标识。Codex 保留的空文本注释会被清理，续接中的非空注释仍会被拒绝。账本按实际请求中的模型 ID 核对用量。[Codex 0.170.0 启动配置](https://github.com/openai/codex/blob/rust-v0.170.0/codex-rs/config/src/config_toml.rs)

「请求批准」让 Codex 从只读策略开始。文件写入触发它的原生审批请求，任务拥有者或管理员可以在任务详情审阅补丁，批准一次、拒绝或取消本轮。决定只对当前轮次和仍有效的执行租约生效。等待用户决定期间，模型流空闲超时不会结束该审批。

在任务详情提交的引导通过 `turn/steer` 发给正在运行的原生轮次。等待人工审批时，引导保留在队列中。收到当前轮次的原生回执后才标记为已送达。已发送且未收到有效回执的消息显示为「送达未确认」。这类消息由用户判断是否重发。如果原生引导切换了模型流，后续请求继续使用当前任务租约，并独立记录用量。

Docker 以固定非 root UID 断网运行，根文件系统只读。文件编辑部署挂载任务的独立 Git worktree，容器中的 `.git` 指针被只读遮盖。每次 Responses 请求分别计量，确认用量回执后才放行原生工具事件。Git 校验、提交和草稿 PR 发布由宿主任务处理。

部署原生命令时，使用已验证的 Codex runner 根文件系统，并在导入时设定 `ai.sakura.codex.schema=sakura-codex-workspace-exec-v1`。借助 `docker/Dockerfile.codex-executor` 从同版 Codex 和可信 Agent runner 构建独立执行镜像，将其不可变摘要写入受保护登记的 `executor_image_digest`。App Server 只持有私有模型通道，命令执行器只挂载任务 worktree。两个容器通过 sandboxd 的私有通道交换原生执行请求，按同一租约回收。命令结束后，宿主 Git 核对实际变更。配置需要允许 `shell.execute`。

发布前，Codex 任务通过现有隔离执行器运行管理员配置的 `before_finish` 验证钩子。仓库和模型内容无法选择这些命令。必需检查失败或检查改变了待提交内容时，任务进入等待反馈。通过的命令钩子写入草稿 PR 的验证段落，记录关联到同一个任务的审计时间线。新云端任务的分支名包含持久化操作标识的摘要，独立部署创建相同任务编号时也能各自发布。

Linux 隔离夹具通过真实 App、sandboxd 和固定 Codex 镜像执行补丁。用 `SAKURA_CODEX_ENROLLED_WORKSPACE_FIXTURE_IMAGE=sha256:…` 指定带工作区标签的镜像，运行 `sandboxer/tests/integration/test_codex_native_workspace_approval.py::test_enrolled_workspace_uses_native_workspace_approval`。该用例使用合成 Responses，核对批准、拒绝、直接文件写入及实时引导，并验证实际轮次与用量回执。

## 替代运行时版本目录

管理员可通过 `/api/v1/agent/runtime/catalog/{backend}` 读取已登记制品。登记使用 `backend`、`version`、`protocol` 和 OCI manifest 的 `sha256` 摘要。App 对照受保护的部署 manifest、现有 sandboxd Unix 套接字身份和 daemon 的只读镜像检查验证制品。Docker 本地镜像配置 ID 单独用于诊断。目录枚举读取已安装镜像，不启动容器。

OpenCode 的主机登记文件位于同一控制目录下的 `opencode-enrollment.json`。目录由 root 和套接字组持有，权限为 `0750`。文件由相同身份持有，权限为 `0640`。文件字段为 `schema`、`release`、`image_digest`、`app_uid`、`app_gid`、`daemon_uid`、`daemon_gid` 和 `socket_group`，当前 schema 为 `sakura-opencode-acp-v1`，版本为 `1.19.6`。显式探测可确认 ACP v1 握手。

要启用 OpenCode 文本对话，将 `image_digest` 指向宿主机已安装的 `仓库@sha256:摘要`，并填写与已配置主模型匹配的 `model_id`。创建 `opencode-authority` 子目录，由登记的 App UID 和套接字组持有，权限为 `0750`。Docker 部署需要把此子目录以可写方式单独挂载到 App 使用的控制目录。重启 App 与 sandboxd 后，管理员可在运行时目录登记并激活该版本。停用阻止新轮次接入，显式启用会重新核验镜像。聊天中选择 OpenCode 后可使用多轮文本、记忆、流式输出和排队，图片和仓库工具可在 Pi 中使用。

Claude Code 文本对话使用 `claude-enrollment.json` 的 `sakura-claude-code-metered-v1` schema。按同一身份和权限约束登记包含 Messages 启动器的新镜像摘要、`release: 0.2.185` 和 `model_id`。主模型须使用 Anthropic Messages 协议，支持文本、流式响应和供应商用量。将 App 持有的 `claude-authority` 子目录按 `0750` 权限单独挂载为可写，重启 App 与 sandboxd 后在管理员目录激活。Chat 的 Claude Code 轮次保留文本历史和队列，图片、仓库工具和审批可在 Pi 中使用。

每次更改在事务内校验目录修订并记录管理员审计。停用活动制品会清除新任务的选择指针。回滚仅指向上一次选择且仍可由主机运行的制品。已有会话仍使用原工件。后续工厂应在任务准入事务中调用 `pin_active_runtime`，随任务保存其精确绑定。恢复时调用 `resolve_pinned_runtime` 复核同一制品，失败时保留原绑定和诊断。数据库目录本身不负责启动进程或下载制品。

## English summary

New Pi Cloud Tasks in the WebUI default to **Approve for me**. Pi runs a separate model review before workspace mutations and commands. The review sees the requested goal, received guidance, and exact tool arguments. Routine actions proceed automatically. A specific risk or authorization gap asks the task owner or an administrator to decide. An interrupted or inconclusive review blocks that invocation, and Pi can revise the action. **Request approval** waits for the user. **Full access** executes directly within the admitted sandbox. The current workspace, repository scope, and lease apply in every mode. Changing an active Chat to **Approve for me** lets Pi re-propose a previously unreviewed action and obtain an AI verdict on the same receipt.

Codex supports a scoped Chat query when the protected deployment manifest enables both `read_tools` and `chat_read_tools`. The main role needs a matching OpenAI Responses model with streaming, tools, and token usage. In a repository conversation, choose **Codex read-only** and ask for the published evidence of one of your Cloud Tasks. The runner uses a private provider socket in a networkless, read-only container. The App verifies the conversation owner and current repository access, and meters the initial request and tool continuation separately. Pi remains the default and handles general coding tasks. [Codex gateway requirements](https://learn.chatgpt.com/docs/enterprise/gateway-compatibility)

Cloud Tasks offer Codex for native file edits when an administrator activates an enrolled workspace image and configures a matching Agent-role Responses model. Submission pins the version, model route, approval mode, and base commit. sandboxd generates a read-only native catalog from the enrolled model ID and configured context window. The relay sends the patch as a standard JSON function and restores the native patch event after it verifies the full arguments and meters the response. Continuation requests carry the function result and preserve opaque reasoning IDs. Request approval shows the patch in task details and binds each decision to the active execution lease. Full access edits files in the task workspace without manual approval or automatic review. The worker validates the Git changes and handles draft PR publication. [Codex 0.170.0 startup configuration](https://github.com/openai/codex/blob/rust-v0.170.0/codex-rs/config/src/config_toml.rs)

Task guidance uses native `turn/steer`. Guidance waits while a manual approval is open. The task records delivery on acknowledgement from the active turn and marks an unanswered send as unconfirmed for the user to resolve. A replacement Responses stream uses the same task lease with separately metered usage. Before publication, the worker runs administrator-configured `before_finish` checks through the existing sandbox. A required failure or a change to the prepared files leaves the task waiting for feedback. Passed command checks appear in the draft PR and task audit.

To enroll native commands, import the verified controller as `sakura-codex-workspace-exec-v1` and set `executor_image_digest` to the separate executor built from `docker/Dockerfile.codex-executor`. The deployment policy must allow `shell.execute`. The controller holds the private model channel, and the networkless executor holds the worktree. The shared lease governs both containers. Linux integration tests use the actual App Server and executor with synthetic Responses.

The OpenCode 1.19.6 host profile supports ACP probes and metered text chat. To enable chat, set `image_digest` to the installed `repository@sha256:digest` and add the `model_id` of a matching configured main model. Create an `opencode-authority` directory with mode `0750`, owned by the registered App UID and socket group. In Docker, bind that subdirectory read-write inside the App's control directory. Restart the App and sandboxd, then register and activate the verified artifact in the administrator catalog. Disabling blocks new turns, and explicitly enabling the version verifies it again. OpenCode Chat supports text history, memory, streaming replies, and queued messages. Pi supports images and repository tools.

Claude Code text chat uses `claude-enrollment.json` with schema `sakura-claude-code-metered-v1`, release `0.2.185`, and a runner digest that includes the Messages launcher. Set `model_id` to the matching main model on an Anthropic Messages account with streaming and reported token usage. Mount an App-owned `claude-authority` directory with mode `0750` as writable using the registered socket group. Restart the App and sandboxd and activate the verified image in the administrator catalog. The App pins the model and native session for each text turn, meters the provider stream, and uses the shared Chat history and queue.

Cloud Tasks reuse the Agent record, workspace, activity and billing operation. Workers resume interrupted pre-publication work after the previous ownership expires. GitHub publication records the intended commit SHA before updating a ref. A recovered draft must be tied to that SHA and the original task.

Chat and Cloud Tasks share read-only GitHub tools scoped to the currently authorized repository. PR results identify the head SHA and validate any requested run or attempt against it. Stored CI diagnostics return bounded Check output, annotations and failed steps. The dedicated job log tool reads up to 64 KiB from the start and returns a redacted preview of at most 16 KiB after rechecking access and PR head. Audit logs record the job identity and read outcome.

The Agent settings field **CI repair policy** accepts the repository map above. It authorizes one automatic repair per matching same-repository pull request. The configured administrator must retain repository access. The repair can continue while the model stream makes progress. `test_timeout_seconds` applies to the sandbox verification command. With the approved paths and verification satisfied, the worker updates the exact PR head without force. The task waits for a result from the same configured check producer on the repair commit. A failed or unconfirmed result returns the task to human review. Configure the GitHub App subscriptions for the check, suite, workflow, job or status event used by the policy.

To recover a missed Actions Workflow Run event, add `"recovery": {"installation_id": 12345, "workflows": {"tests": 67890}}` to the repository rule. Use the current GitHub App installation ID and map a Workflow name already listed in `checks` to its numeric ID. At most once every 15 minutes per repository, the service looks at the four most recently updated open PRs per configured base branch and checks up to six eligible same-repository PRs for the pinned Workflow's latest run on their current head. It records failures from the past hour as authenticated API observations and uses the existing admission process and one-repair limit. Other check types use signed webhooks.

The unattended Agent has no new model-round, cumulative tool-call or task-step budgets. Only an accepted `finish_task` completes normally; required pre-finish hooks can return actionable failures. Repeated identical work prompts autonomous strategy review without terminating the task or changing models.

Safe reads run concurrently. Mutations and completion validation are exclusive. An event-loop barrier and advisory lock on the shared workspace directory coordinate local processes without repository lock files or time budgets. This requires shared filesystem `flock` semantics and is not distributed task/session ownership. Cancellation drains child tasks/processes before releasing exclusion; uncertain historical mutations require reconciliation instead of blind replay.

Backend import/startup does not require the optional POSIX locking module. Hosts without `fcntl` or safe directory-open support can start the general backend, but actual Harness workspace operations fail explicitly with `workspace_lock_unavailable`; they never silently drop process exclusion. Native Windows Harness workspace execution is not implemented by this import compatibility fix.

Event cancellation returns a structured cancelled outcome. Owning-task `Task.cancel()` propagates after resource cleanup so shutdown and worker callers observe cancellation; later cleanup failures have safe diagnostics and do not replace it. Durable audit metadata has a separate message role, remains available to recovery, and does not occupy conversation pages. Live View drains subsequent pages and retains SSE updates received while loading.

Subagents have isolated durable sessions, immutable readonly/Skill ceilings, scoped wait/cancel/results and parent cleanup. `agent_team_subagent_concurrency` defaults to four live children with queued work; there is no lifetime call cap. Main and child sessions retain the configured `agent_team` model. Readonly search/diff uses readonly, offline Sandbox mounts or Linux Landlock ABI ≥ 3 plus libseccomp. Unsupported backends fail explicitly; macOS local readonly execution is not implemented. Deploy compatible sandboxd/runner versions together.

`check_changes` requires Git with `--no-lazy-fetch` support (upstream **2.45+**) in the selected backend, including source-local system Git. Older binaries receive a nonterminal `GIT_READ_ONLY_UNSUPPORTED` prerequisite error before status/diff. The runtime never retries without the protection; other tools remain available.

Content search requires the selected runner to enumerate query-independent text candidates, then builds matches only from descriptor-admitted regular single-link files. Links/special files and raw grep contents never become results. Newline-separated literal patterns are alternatives; case-insensitive matching uses Unicode casefold. Incomplete enumeration reports truncation. Cancellation drains the current read and stops later candidates; runner failure never falls back to host search.

Profiles intersect existing execution boundaries. `workspace_write` enforces offline Shell even if the deployment network setting is broader. A local runner unable to isolate networking rejects that profile. Default `autonomous` preserves existing configured networking and reuses #604/#627. Task approvals operate inside these capabilities. Trusted command Hooks use the selected backend's workspace namespace for `{workspace}`.

The additive subagent/usage tables preserve session identity and idempotent usage receipts. Provider usage settles before model-selected effects; no new balance charging is introduced. A crash before the first receipt commit remains an accounting boundary. Compaction audit records token estimates and retained task/tool/error evidence without promoting untrusted content. Plugin settings live in `app_config` but are not yet covered by generic configuration backup/import. See the linked plugin guide and acceptance record for setup and observed validation limits.
