"""Setup Wizard legacy 数据路由（/setup/api/*）

SPA 迁移后本模块仅保留路径含 ``/api/`` 的数据端点（backend/main.py 按路径
过滤挂载）；HTML 页面路由已由 React SPA 与 /api/v1/setup 端点取代。
``inspect_config_backup`` 与 ``complete_setup`` 亦被 backend/api/v1/setup.py 复用。
"""

from collections.abc import Mapping

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from loguru import logger
from pydantic import ValidationError

from backend.api.v1.deps import limiter
from backend.core.bootstrap import (
    clear_bootstrap_cache,
    get_current_step,
    get_missing_fields,
    is_bootstrap_mode,
    write_connection_config,
)
from backend.core.config import get_settings
from backend.core.setup_ai import SetupAIAccount
from backend.core.setup_database import (
    DatabaseSetupError,
    check_database,
    has_setup_database_token,
    setup_database_status,
)
from backend.core.setup_service import setup_service
from backend.services.config_backup_service import (
    ConfigBackupError,
    parse_config_backup,
)

router = APIRouter(prefix="/setup", tags=["Setup Wizard"])

_AI_CONFIG_MIGRATION = {
    "success": False,
    "message": "Setup 已移除旧的 LLM supplier 配置流程，请使用 AI 账号与角色绑定配置。",
    "migration": {
        "accounts": "ai_account.*",
        "role_bindings": "ai_role_bindings",
    },
}


def _legacy_ai_migration_response() -> JSONResponse:
    """明确告知旧 Setup AI API 的迁移入口，不触发旧 supplier 流程。"""
    return JSONResponse(_AI_CONFIG_MIGRATION, status_code=410)


def _config_validation_message(values: object) -> str:
    """构造不含异常细节的配置校验失败提示，并定位首个失败字段。

    ValueError 消息不直接回传客户端；对请求值逐键复用同一纯校验路径，
    找出失败字段名帮助用户定位需要修正的配置项，异常细节留在服务端日志。
    """
    if isinstance(values, Mapping):
        for env_key, env_value in values.items():
            # 与批量校验一致：非字符串键与 None 值会被校验路径跳过。
            if not isinstance(env_key, str) or env_value is None:
                continue
            try:
                setup_service.validate_config_values({env_key: env_value})
            except ValueError:
                return f"配置校验失败: {env_key}"
    return "配置校验失败"


@router.get("/api/state")
async def get_setup_state(request: Request):
    """返回当前 Setup 状态"""
    if not is_bootstrap_mode():
        return JSONResponse({"state": "completed", "current_step": -1})

    return JSONResponse(
        {
            "state": "in_progress",
            "current_step": await get_current_step(),
            "missing_fields": await get_missing_fields(),
        }
    )


@router.post("/api/test-connection")
async def test_connection(request: Request):
    """测试各类连接"""
    if not is_bootstrap_mode():
        return JSONResponse(
            {"success": False, "message": "Setup 已完成"}, status_code=403
        )

    body = await request.json()
    test_type = body.get("type", "")

    if test_type == "database":
        return await setup_service.test_database_connection(body.get("url", ""))
    elif test_type == "redis":
        return await setup_service.test_redis_connection(body.get("url", ""))
    elif test_type == "github":
        return await setup_service.test_github_app(
            body.get("app_id", ""), body.get("private_key", "")
        )
    elif test_type == "openai":
        return _legacy_ai_migration_response()
    elif test_type == "telegram":
        return await setup_service.test_telegram_bot(body.get("token", ""))
    else:
        return JSONResponse(
            {"success": False, "message": f"未知的测试类型: {test_type}"}
        )


@router.get("/api/ai-providers")
async def get_ai_providers(request: Request):
    """返回内置 AI 厂商列表。"""
    if not is_bootstrap_mode():
        return JSONResponse(
            {"success": False, "message": "Setup 已完成"}, status_code=403
        )
    return _legacy_ai_migration_response()


@router.post("/api/database-preflight")
@limiter.limit("10/minute")
async def database_preflight(request: Request):
    if not is_bootstrap_mode() or not has_setup_database_token(request):
        return JSONResponse(
            {"success": False, "message": "Setup authorization required"},
            status_code=403,
        )
    body = await request.json()
    result = await check_database(body.get("url", ""))
    return JSONResponse(result, status_code=setup_database_status(result))


@router.post("/api/ai-models")
async def get_ai_models(request: Request):
    """旧供应商模型 API 的迁移响应。"""
    if not is_bootstrap_mode():
        return JSONResponse(
            {"success": False, "message": "Setup 已完成"}, status_code=403
        )
    return _legacy_ai_migration_response()


@router.post("/api/backup/inspect")
async def inspect_config_backup(request: Request):
    """校验配置备份，并返回 Setup 表单可预填的字段与分类摘要。"""
    if not is_bootstrap_mode():
        return JSONResponse(
            {"success": False, "message": "Setup 已完成"}, status_code=403
        )

    try:
        body = await request.json()
        content = body.get("content") if isinstance(body, dict) else None
        if not isinstance(content, str):
            raise ConfigBackupError("缺少备份文件内容")

        sections = parse_config_backup(content.encode("utf-8"))
        counts = {section: len(records) for section, records in sections.items()}
        setup_values = setup_service.get_backup_setup_values(sections)
        return JSONResponse(
            {
                "success": True,
                "sections": list(sections),
                "counts": counts,
                "total_count": sum(counts.values()),
                "setup_values": setup_values,
                "has_ai_configuration": any(
                    record.key == "ai_role_bindings"
                    for records in sections.values()
                    for record in records
                ),
                # 备份是否含连接地址：前端据此决定是否展示"用备份覆盖当前部署"选项。
                "backup_has_connection": bool(
                    setup_values.get("database_url", "").strip()
                    or setup_values.get("redis_url", "").strip()
                ),
                # 是否需手动提供 database_url：当前部署已预填或备份已提供时均可省略。
                "requires_database_url": not bool(
                    (get_settings().database_url or "").strip()
                    or setup_values.get("database_url", "").strip()
                ),
            }
        )
    except ConfigBackupError as exc:
        # 异常消息可能插值备份文件内容（配置键名等），不回传客户端；
        # 具体原因记录在服务端日志，与下方未知异常分支同一处理策略。
        logger.warning("Setup 备份校验失败: {}", exc)
        return JSONResponse(
            {"success": False, "message": "备份文件无效"},
            status_code=400,
        )
    except Exception as exc:
        logger.opt(exception=True).error("Setup 备份校验失败: {}", exc)
        return JSONResponse(
            {"success": False, "message": "备份文件校验失败"},
            status_code=400,
        )


@router.post("/api/save-step")
async def save_step(request: Request):
    """保存单步配置

    Step 1（含 DATABASE_URL）：写入 connection.json + 初始化 DB + 存入 DB
    其他步骤：直写 DB
    """
    if not is_bootstrap_mode():
        return JSONResponse(
            {"success": False, "message": "Setup 已完成"}, status_code=403
        )

    body = await request.json()
    values = body.get("values", {})

    if not values:
        return JSONResponse({"success": False, "message": "没有配置需要保存"})

    try:
        # Step 1 initializes the database below, so run the pure shared
        # validation before connection tests or any initialization side
        # effect.  This also covers notification/SMTP numeric boundaries.
        setup_service.validate_config_values(values)
        database_url = values.get("DATABASE_URL", "").strip()

        if database_url:
            # Step 1: 数据库配置 — 先验证连接，再初始化 DB，最后写 connection.json
            # 先验证数据库连接可用
            test_result = await setup_service.test_database_connection(database_url)
            if not test_result["success"]:
                return JSONResponse(test_result, status_code=400)

            # 初始化 DB 引擎并创建表
            await setup_service.init_database(database_url)

            # 将当前步的所有配置写入 DB
            await setup_service.save_configs_to_db(values)

            # 全部成功后才写入 connection.json
            write_connection_config(database_url)
        else:
            # 其他步骤：直写 DB（DB 已在 Step 1 初始化）
            from backend.models import database as db_module

            if db_module.async_engine is None:
                return JSONResponse(
                    {"success": False, "message": "数据库尚未配置，请先完成数据库配置"}
                )
            await setup_service.save_configs_to_db(values)

        clear_bootstrap_cache()
        result = {"success": True, "message": "配置已保存"}
        if database_url:
            result.update(
                stage="initialized", connected=True, schema_ready=True, initialized=True
            )
        return JSONResponse(result)
    except DatabaseSetupError as exc:
        return JSONResponse(exc.report, status_code=setup_database_status(exc.report))
    except ValueError as exc:
        logger.warning("Setup 配置校验失败: {}", exc)
        return JSONResponse(
            {"success": False, "message": _config_validation_message(values)},
            status_code=400,
        )
    except Exception:
        logger.exception("保存配置失败")
        return JSONResponse(
            {"success": False, "message": "保存失败，请检查输入或服务日志"},
            status_code=500,
        )


@router.post("/api/complete")
async def complete_setup(request: Request):
    """完成 Setup 全流程"""
    if not is_bootstrap_mode():
        return JSONResponse(
            {"success": False, "message": "Setup 已完成"}, status_code=403
        )

    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(
            {"success": False, "message": "请求内容必须是对象"}, status_code=400
        )

    backup_sections = None
    submitted_account = body.pop("AI_ACCOUNT", None)
    try:
        ai_account = (
            SetupAIAccount.model_validate(submitted_account)
            if submitted_account is not None
            else None
        )
    except ValidationError:
        return JSONResponse(
            {
                "success": False,
                "code": "invalid_ai_account",
                "message": "无效的 AI 账号配置",
            },
            status_code=400,
        )
    backup_content = body.pop("CONFIG_BACKUP", None)
    if backup_content is not None:
        if not isinstance(backup_content, str):
            return JSONResponse(
                {"success": False, "message": "备份文件内容无效"}, status_code=400
            )
        try:
            # 完成时重新校验浏览器保留的原始内容，不能依赖预检结果。
            backup_sections = parse_config_backup(backup_content.encode("utf-8"))
        except ConfigBackupError as exc:
            # 同 inspect_config_backup：异常消息不回传客户端，细节留在服务端日志。
            logger.warning("Setup 备份校验失败: {}", exc)
            return JSONResponse(
                {"success": False, "message": "备份文件无效"},
                status_code=400,
            )

    result = await setup_service.complete_setup(
        body,
        backup_sections=backup_sections,
        **({"ai_account": ai_account} if ai_account is not None else {}),
    )

    if result["success"]:
        # 异步触发重启（给前端时间接收响应）
        import asyncio

        async def _delayed_restart():
            await asyncio.sleep(2)
            setup_service.trigger_restart()

        asyncio.create_task(_delayed_restart())

    return JSONResponse(
        result,
        status_code=setup_database_status(result)
        if result.get("stage")
        else (200 if result["success"] else 400),
    )
