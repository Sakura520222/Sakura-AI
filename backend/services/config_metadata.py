"""Configuration centre contract, independent of its HTML/React consumer.

Registries and model definitions own defaults. Runtime Settings never do.
Arrays and extensible maps are atomic; fixed dictionaries expose their leaves.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal, get_args, get_origin

from backend.core.ai_protocol.role_config import (
    ALL_ROLES,
    AUXILIARY_ROLES,
    FOLLOW_MAIN_BY_DEFAULT,
)
from backend.core.config import (
    AI_STRATEGY_CONFIG_KEYS,
    DYNAMIC_CONFIG_GROUPS,
    DYNAMIC_CONFIG_RANGES,
    DYNAMIC_CONFIG_SELECT_OPTIONS,
    DYNAMIC_CONFIG_SENSITIVE_KEYS,
    Settings,
    _get_field_type,
)
from backend.core.config_sections import SECTION_REGISTRY
from backend.services.system_config_service import (
    RESTART_REQUIRED_KEYS,
    SYSTEM_CONFIG_GROUPS,
    SYSTEM_SENSITIVE_KEYS,
)

CATEGORIES = (
    "personal",
    "ai",
    "review",
    "issue",
    "agent",
    "labels",
    "system",
    "backup",
)
PERSONAL_DEFAULTS = {"language": "zh-CN", "items_per_page": 20, "theme": "system"}
PERSONAL_OPTIONS = {
    "language": ["zh-CN", "en"],
    "items_per_page": [10, 20, 50, 100],
    "theme": ["system", "light", "dark"],
    "output_language": ["", "zh-CN", "en"],
}
AI_STRATEGY_RANGES = {
    "ai_api_timeout_seconds": (1.0, 3600.0),
    "ai_api_max_retries": (0, 20),
    "ai_api_initial_retry_delay_seconds": (0.0, 60.0),
    "ai_fallback_max_candidates": (0, 10),
    "context_compression_threshold": (0.1, 1.0),
    "activity_artifact_retention_days": (1, 3650),
}
SENSITIVE_KEYS = (
    DYNAMIC_CONFIG_SENSITIVE_KEYS
    | SYSTEM_SENSITIVE_KEYS
    | {
        "database_url",
        "redis_url",
        "embedding_base_url",
        "rerank_base_url",
    }
)
# These objects have a domain-specific editor and must never enter generic writes.
DEDICATED_KEYS = {
    "agent_team_harness_plugins",
    "agent_team_permission_profile",
    "agent_team_mcp_io_timeout_seconds",
}
DEPLOYMENT_KEYS = frozenset({"database_url", "redis_url"})
RESTART_KEYS = RESTART_REQUIRED_KEYS
GROUP_CATEGORY = {
    "review_basic": "review",
    "review_strategy": "review",
    "pr_summary": "review",
    "pr_dependency_graph": "review",
    "semantic_issue_linking": "review",
    "issue_analysis": "issue",
    "repo_scan": "labels",
    "agent_team": "agent",
    "web_search": "agent",
    "fetch_url": "agent",
    "embedding": "ai",
    "rerank": "ai",
    "rag": "ai",
    "code_index": "review",
}
SECTION_CATEGORY = {
    "strategy.issue_analysis": "issue",
    "strategy.scan": "labels",
    "label.definitions": "labels",
    "label.recommendation": "labels",
    "label.conflict_rules": "labels",
}
ATOMIC_MAPS = {("strategy.review_policy", ("repo_overrides",))}

# Static, value-free bilingual search aliases for high-frequency user intents.
SEARCH_ALIASES: dict[str, str] = {
    "bindings": "主模型 备用模型 故障转移 回退链 优先级 role binding fallback chain priority model assignment",
    "ai_fallback_enabled": "故障转移 自动切换 备用模型 failover fallback switch",
    "ai_fallback_max_candidates": "回退上限 候选数 max candidates fallback limit",
    "ai_fallback_sticky_candidate": "粘性候选 记住成功模型 sticky candidate",
    "ai_api_timeout_seconds": "流响应 空闲 超时 stream response read idle timeout latency",
    "ai_api_max_retries": "重试次数 retry attempts",
    "enable_context_compression": "上下文压缩 Token 压缩 compression",
    "enable_rag": "知识库 向量检索 代码检索 vector search rag",
    "chroma_persist_dir": "向量数据库目录 chromadb vector directory",
    "embedding_model": "向量模型 embedding vector",
    "rerank_model": "重排模型 reranker",
    "service_execution_lease_seconds": "工作进程 心跳 恢复 worker heartbeat recovery",
    "enable_check_runs": "GitHub Check Checks 状态检查",
    "enable_inline_comments": "行内评论 代码行评论 diff inline comment",
    "enable_pr_summary": "PR 总结 摘要变更 summary",
    "enable_pr_dependency_graph": "依赖关系图 模块图 dependency graph",
    "strategy.review_policy": "批准 拦截 阻止 请求修改 approve request changes block policy threshold",
    "strategy.strategies": "快速 标准 深度 大型 分级 提示词 quick standard deep large prompt tier",
    "strategy.file_filters": "忽略文件 排除目录 黑名单 ignore exclude filter",
    "strategy.context_enhancement": "仓库记忆 上下文 搜索 sakura memory tools",
    "agent_team_execution_backend": "自动修复 代理 沙箱 容器 隔离 coding agent docker sandboxd local",
    "agent_team_network_policy": "网络隔离 联网 egress firewall proxy",
    "web_search_enabled": "联网搜索 搜索引擎 tavily brave serper",
    "fetch_url_enabled": "网页抓取 链接读取 http fetch",
    "enable_repo_scan": "定时扫描 安全扫描 代码体检 repository scan",
    "label.definitions": "GitHub 标签 颜色 label color tag",
    "label.recommendation": "自动打标 标签推荐 auto label",
    "label.conflict_rules": "互斥标签 冲突标签 mutually exclusive labels",
    "app_host": "监听地址 绑定 IP loopback 0.0.0.0 127.0.0.1 bind host",
    "app_port": "监听端口 HTTP 端口 listen port 8000",
    "app_domain": "域名 外部访问地址 public url domain callback",
    "app_timezone": "时区 时间 上海 timezone shanghai UTC",
    "log_level": "日志级别 调试排障 debug info warning logging",
    "database_url": "MySQL PostgreSQL SQLite 数据库连接串 connection.json",
    "redis_url": "缓存 队列 连接地址 redis connection.json",
    "github_app_id": "GitHub 应用 接入 webhook private key",
    "github_oauth_client_id": "登录 OAuth 回调 sign in",
    "email_enabled": "邮件 邮箱 SMTP 发信 mail",
    "telegram_enabled": "电报 机器人 TG bot",
    "notification_webhook_enabled": "通知回调 外部 Webhook receiver",
    "payment_enabled": "计费 充值 订阅 支付 商店 billing credits checkout",
    "star_aid_enabled": "Star 互助 社区 开关 community",
    "language": "中文 英文 语言切换 locale english chinese",
    "theme": "深色 浅色 暗黑模式 亮色外观 dark light appearance",
    "output_language": "回复语言 评论语言 AI 输出语言 review language",
    "items_per_page": "分页 每页条数 page size",
}


def builtin_value(key: str) -> Any:
    return deepcopy(Settings.model_fields[key].get_default(call_default_factory=True))


def value_type(value: Any) -> str:
    return {
        bool: "boolean",
        int: "integer",
        float: "number",
        list: "array",
        dict: "object",
    }.get(type(value), "string")


def leaf_items(node: dict, path: tuple[str, ...] = ()):
    for key, value in node.items():
        child = (*path, key)
        if isinstance(value, dict) and value:
            yield from leaf_items(value, child)
        else:
            yield child, value


@dataclass(frozen=True)
class ConfigField:
    id: str
    key: str
    path: tuple[str, ...]
    category: str
    group: str
    type: str
    default: Any
    scope: str = "global"
    storage: str = "app"
    sensitive: bool = False
    requires_restart: bool = False
    resettable: bool = True
    advanced: bool = False
    constraints: dict = field(default_factory=dict)

    @property
    def permission(self) -> str:
        return "authenticated" if self.scope == "user" else "super_admin"


def _setting_field(key: str, category: str, group: str) -> ConfigField:
    definition = Settings.model_fields[key]
    constraints = {}
    for metadata in definition.metadata:
        for name in ("ge", "gt", "le", "lt", "min_length", "max_length"):
            limit = getattr(metadata, name, None)
            if limit is not None:
                constraints[name] = limit
    ranges = {**DYNAMIC_CONFIG_RANGES, **AI_STRATEGY_RANGES}
    if key in ranges:
        constraints["ge"], upper = ranges[key]
        if upper is not None:
            constraints["le"] = upper
    options = DYNAMIC_CONFIG_SELECT_OPTIONS.get(key)
    if options:
        constraints["enum"] = [option["value"] for option in options]
    if get_origin(definition.annotation) is Literal:
        constraints["enum"] = list(get_args(definition.annotation))
    if key == "smtp_security":
        constraints["enum"] = ["ssl", "starttls", "none"]
    if key == "log_level":
        constraints["enum"] = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    if key == "app_port":
        constraints.update(ge=1, le=65535)
    default = builtin_value(key)
    sensitive = key in SENSITIVE_KEYS
    kind = {bool: "boolean", int: "integer", float: "number"}.get(
        _get_field_type(key), "string"
    )
    return ConfigField(
        id=f"global/{key}",
        key=key,
        path=(),
        category=category,
        group=group,
        type=kind,
        default=default,
        sensitive=sensitive,
        resettable=not sensitive,
        requires_restart=key in RESTART_KEYS,
        advanced=group
        not in {"review_basic", "issue_analysis", "ai_strategy", "application"},
        constraints=constraints,
    )


_PROJECT_MEMORY_SETTING_PATHS = frozenset(
    {
        ("sakura_memory", "enabled"),
        ("sakura_memory", "reflection", "enabled"),
        ("sakura_memory", "issue_reflection", "enabled"),
    }
)


def field_catalog() -> dict[str, ConfigField]:
    fields = {}
    for group, spec in DYNAMIC_CONFIG_GROUPS.items():
        for key in spec["keys"]:
            if key not in DEDICATED_KEYS:
                item = _setting_field(key, GROUP_CATEGORY.get(group, "system"), group)
                fields[item.id] = item
    for key in AI_STRATEGY_CONFIG_KEYS:
        item = _setting_field(key, "ai", "ai_strategy")
        fields[item.id] = item
    for group in SYSTEM_CONFIG_GROUPS:
        for key in group["keys"]:
            item = _setting_field(key, "system", group["id"])
            fields[item.id] = item
    for key, section in SECTION_REGISTRY.items():
        for path, default in leaf_items(section["defaults"]):
            # Historical file-memory options still round-trip through section
            # backups. The Settings editor exposes the database worker controls.
            if (
                key == "strategy.context_enhancement"
                and path[0] == "sakura_memory"
                and path not in _PROJECT_MEMORY_SETTING_PATHS
            ):
                continue
            item = ConfigField(
                id="section/" + key + "/" + "/".join(path),
                key=key,
                path=path,
                category=SECTION_CATEGORY.get(key, "review"),
                group=key,
                type=value_type(default),
                default=deepcopy(default),
                storage="section",
                advanced=len(path) > 1
                or "prompt" in path[-1]
                or "template" in path[-1],
            )
            fields[item.id] = item
        # Extensible maps retain a whole-map editor for adding/removing entries.
        if key in {"label.definitions", "label.conflict_rules", "strategy.strategies"}:
            item = ConfigField(
                id=f"section/{key}",
                key=key,
                path=(),
                category=SECTION_CATEGORY.get(key, "review"),
                group=key,
                type="object",
                default=deepcopy(section["defaults"]),
                storage="section",
                advanced=True,
            )
            fields[item.id] = item
    # mode is historically resolved from a flat setting when the section omits it.
    item = _setting_field("pr_dependency_graph_mode", "review", "pr_dependency_graph")
    fields[item.id] = item
    for key in (*PERSONAL_DEFAULTS, "output_language"):
        item = ConfigField(
            id=f"personal/{key}",
            key=key,
            path=(),
            category="personal",
            group="preferences",
            type="integer" if key == "items_per_page" else "string",
            default=PERSONAL_DEFAULTS.get(key, builtin_value("output_language")),
            scope="user",
            storage="preference",
            constraints={"enum": PERSONAL_OPTIONS[key]},
        )
        fields[item.id] = item
    for role in ALL_ROLES:
        item = ConfigField(
            id=f"binding/{role}",
            key="ai_role_bindings",
            path=(role,),
            category="ai",
            group="bindings",
            type="object",
            default=(
                {"primary": {"account": "main", "model": "follow"}, "fallback": []}
                if role in FOLLOW_MAIN_BY_DEFAULT
                else {}
            ),
            storage="binding",
            resettable=role in AUXILIARY_ROLES,
        )
        fields[item.id] = item
    return fields


def model_fields(provider: str, model: str) -> dict[str, ConfigField]:
    from dataclasses import asdict
    from urllib.parse import quote

    from backend.core.ai_protocol.role_config import _build_metadata
    from backend.core.ai_providers import BUILTIN_PROVIDERS

    key = f"ai_model_override.{provider}.{model}"
    if provider not in BUILTIN_PROVIDERS or not model.strip() or len(key) > 100:
        raise ValueError("Invalid provider or model")
    metadata = asdict(_build_metadata(provider, model))
    defaults = {
        name: metadata[name]
        for name in (
            "context_window_tokens",
            "max_output_tokens",
            "capabilities",
            "embedding_dimensions",
            "rerank_path",
            "reasoning_params",
        )
    }
    result = {}
    for path, value in leaf_items(defaults):
        if path == ("reasoning_params", "max_output_tokens"):
            continue  # Runtime derives this from the top-level output limit.
        kind = value_type(value)
        constraints = {}
        if path[0] != "capabilities" and path[-1] in {
            "context_window_tokens",
            "max_output_tokens",
            "top_k",
        }:
            kind, constraints = "integer", {"ge": 1}
        elif path == ("embedding_dimensions",):
            kind, constraints = "integer", {"ge": 0, "le": 65_536}
        elif path[0] != "capabilities" and path[-1] in {"temperature", "top_p"}:
            kind, constraints = "number", {"ge": 0}
        if path == ("reasoning_params", "thinking"):
            kind = "object"
        if path[-1] == "effort" and path[0] == "reasoning_params":
            constraints = {
                "enum": ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
            }
        item = ConfigField(
            id=f"model/{provider}/{quote(model, safe='')}/" + "/".join(path),
            key=key,
            path=path,
            category="ai",
            group="model",
            type=kind,
            default=value,
            storage="model",
            constraints=constraints,
        )
        result[item.id] = item
    return result


def lookup_path(node: Any, path: tuple[str, ...], fallback=None):
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return fallback
        node = node[part]
    return deepcopy(node)


def replace_path(
    node: dict, path: tuple[str, ...], value: Any, *, remove=False
) -> dict:
    result = deepcopy(node)
    if not path:
        return {} if remove else deepcopy(value)
    current = result
    parents = []
    for part in path[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        parents.append((current, part))
        current = child
    if remove:
        current.pop(path[-1], None)
        for parent, part in reversed(parents):
            if not parent[part]:
                parent.pop(part)
    else:
        current[path[-1]] = deepcopy(value)
    return result
