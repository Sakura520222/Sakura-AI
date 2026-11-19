"""配置节注册表与进程级节存储。
Config section registry and process-level section store.

统一配置存储读取链（docs/plans/2026-08-16-unified-config-store.md §3.1/§3.2）：

    内置默认（config_section_defaults，单一事实源）
      ← app_config 节键 JSON 覆盖（叶子级深度合并）
      → 进程级 _section_store
      → StrategyConfig / LabelConfig facade（签名不变）

- 启动时由 lifespan 调用 ``await load_section_configs(db)`` 填充 store；
  store 未初始化（bootstrap/无 DB 环境）时读取方直接得到内置默认。
- 写侧（SectionConfigService）通过 update_section_store()/clear_section_store()
  在事务落库后同步本存储，保证单进程内热更新即时生效。
"""

import json
from collections import OrderedDict
from copy import deepcopy
from typing import Any

from loguru import logger

from backend.core.config_section_defaults import (
    LABEL_SECTION_DEFAULTS,
    STRATEGY_SECTION_DEFAULTS,
)

# 配置节注册表：app_config 键名 → 节描述
#   target: 归属 facade（"strategy" → StrategyConfig，"label" → LabelConfig）
#   section: 组装到 facade self.config 中的顶层节名
#   defaults: 内置默认值（引用常量，禁止原地修改）
SECTION_REGISTRY: OrderedDict[str, dict[str, Any]] = OrderedDict(
    [
        (
            "strategy.strategies",
            {
                "target": "strategy",
                "section": "strategies",
                "defaults": STRATEGY_SECTION_DEFAULTS["strategies"],
            },
        ),
        (
            "strategy.file_filters",
            {
                "target": "strategy",
                "section": "file_filters",
                "defaults": STRATEGY_SECTION_DEFAULTS["file_filters"],
            },
        ),
        (
            "strategy.context_enhancement",
            {
                "target": "strategy",
                "section": "context_enhancement",
                "defaults": STRATEGY_SECTION_DEFAULTS["context_enhancement"],
            },
        ),
        (
            "strategy.review_policy",
            {
                "target": "strategy",
                "section": "review_policy",
                "defaults": STRATEGY_SECTION_DEFAULTS["review_policy"],
            },
        ),
        (
            "strategy.issue_analysis",
            {
                "target": "strategy",
                "section": "issue_analysis",
                "defaults": STRATEGY_SECTION_DEFAULTS["issue_analysis"],
            },
        ),
        (
            "strategy.pr_summary",
            {
                "target": "strategy",
                "section": "pr_summary",
                "defaults": STRATEGY_SECTION_DEFAULTS["pr_summary"],
            },
        ),
        (
            "strategy.pr_dependency_graph",
            {
                "target": "strategy",
                "section": "pr_dependency_graph",
                "defaults": STRATEGY_SECTION_DEFAULTS["pr_dependency_graph"],
            },
        ),
        (
            "strategy.scan",
            {
                "target": "strategy",
                "section": "scan",
                "defaults": STRATEGY_SECTION_DEFAULTS["scan"],
            },
        ),
        (
            "label.definitions",
            {
                "target": "label",
                "section": "labels",
                "defaults": LABEL_SECTION_DEFAULTS["labels"],
            },
        ),
        (
            "label.recommendation",
            {
                "target": "label",
                "section": "recommendation",
                "defaults": LABEL_SECTION_DEFAULTS["recommendation"],
            },
        ),
        (
            "label.conflict_rules",
            {
                "target": "label",
                "section": "conflict_rules",
                "defaults": LABEL_SECTION_DEFAULTS["conflict_rules"],
            },
        ),
    ]
)

# 进程级节存储：app_config 键名 → 该节的用户覆盖值（原始覆盖，未合并默认）
_section_store: dict[str, dict[str, Any]] = {}


def deep_merge(defaults: dict, overrides: dict) -> dict:
    """叶子级深度合并 / Leaf-level deep merge.

    语义：
    - 双方均为 dict 的键递归合并（嵌套 dict 内新增/覆盖叶子互不影响）；
    - 其余类型（list、标量、None、类型不匹配的 dict）整体替换，不逐项合并；
    - 返回全新结构，不修改入参。

    升级语义：新版本新增的默认叶子会自动出现在合并结果中（覆盖不含该键），
    用户自定义叶子继续生效；「删除某个默认叶子」不支持，需整节 reset。
    """
    merged = deepcopy(defaults)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def get_section_defaults(section_key: str) -> dict:
    """获取某节的内置默认值（深拷贝，调用方可安全修改）。"""
    spec = SECTION_REGISTRY.get(section_key)
    if spec is None:
        raise KeyError(f"未注册的配置节: {section_key}")
    return deepcopy(spec["defaults"])


def get_section_config(section_key: str) -> dict:
    """获取某节的有效配置：内置默认 ← DB 覆盖深度合并。

    store 中无该键覆盖（未加载/无 DB/键缺失）时返回内置默认的深拷贝。
    """
    spec = SECTION_REGISTRY.get(section_key)
    if spec is None:
        raise KeyError(f"未注册的配置节: {section_key}")
    override = _section_store.get(section_key)
    if override is None:
        return deepcopy(spec["defaults"])
    return deep_merge(spec["defaults"], override)


def get_sections_for_target(target: str) -> dict[str, dict[str, Any]]:
    """组装某个 facade（"strategy"/"label"）的全部节，键为顶层节名。"""
    return {
        spec["section"]: get_section_config(key)
        for key, spec in SECTION_REGISTRY.items()
        if spec["target"] == target
    }


def update_section_store(section_key: str, data: dict) -> None:
    """写侧辅助：写入某节的覆盖值（应与 DB 落库同事务流程调用）。"""
    if section_key not in SECTION_REGISTRY:
        raise KeyError(f"未注册的配置节: {section_key}")
    if not isinstance(data, dict):
        raise ValueError(f"配置节 [{section_key}] 覆盖值必须是 dict")
    _section_store[section_key] = deepcopy(data)


def clear_section_store(section_key: str | None = None) -> None:
    """写侧辅助：清除节覆盖、回退内置默认（None = 全部清除）。"""
    if section_key is None:
        _section_store.clear()
        return
    _section_store.pop(section_key, None)


async def load_section_configs(db: Any) -> None:
    """启动时从 app_config 表读取各节键的 JSON 覆盖值填充 _section_store。

    键缺失、值为空或 JSON 非法（非 JSON / 非 dict）时跳过该键，
    读取方回退内置默认，不因脏数据阻塞启动。

    Args:
        db: 可执行 select 的 AsyncSession（由 lifespan 在 init_db 后传入）。
    """
    # 延迟导入避免 core.config_sections ↔ models.database 初始化阶段循环引用
    from sqlalchemy import select

    from backend.models.database import AppConfig

    _section_store.clear()
    result = await db.execute(
        select(AppConfig.key_name, AppConfig.key_value).where(
            AppConfig.key_name.in_(SECTION_REGISTRY)
        )
    )
    loaded_keys: list[str] = []
    for key_name, key_value in result.all():
        if key_value is None:
            continue
        try:
            data = json.loads(str(key_value))
        except (TypeError, ValueError) as exc:
            logger.warning(f"配置节 [{key_name}] JSON 解析失败，回退内置默认: {exc}")
            continue
        if not isinstance(data, dict):
            logger.warning(f"配置节 [{key_name}] 值不是 JSON 对象，回退内置默认")
            continue
        _section_store[key_name] = data
        loaded_keys.append(key_name)
    logger.info(
        f"配置节存储加载完成: {len(loaded_keys)}/{len(SECTION_REGISTRY)} 键存在 DB 覆盖"
        f"{loaded_keys if loaded_keys else ''}"
    )


# 剪枝哨兵：子树与内置默认无差异，无需落库
_PRUNED = object()


def _prune_default_equal_leaves(defaults: Any, value: Any) -> Any:
    """递归剔除与内置默认相同的叶子/子树，返回仅含差异的覆盖树。

    返回 ``_PRUNED`` 表示整棵子树与默认一致（或为其值等价子集），无需落库；
    DB 只存用户差异，升级变更默认值时未改动叶子自动跟随新默认，与
    SectionConfigService.save_section 的「无覆盖=用默认」语义保持一致。
    """
    if isinstance(defaults, dict) and isinstance(value, dict):
        pruned: dict[str, Any] = {}
        for key, child in value.items():
            if key in defaults:
                kept = _prune_default_equal_leaves(defaults[key], child)
                if kept is not _PRUNED:
                    pruned[key] = kept
            else:
                # 默认中不存在的键：用户自定义，整体保留
                pruned[key] = deepcopy(child)
        return pruned if pruned else _PRUNED
    if value == defaults:
        return _PRUNED
    return deepcopy(value)
