"""API v1 扫描管理端点"""

import asyncio

from fastapi import APIRouter, Depends, Query, Request
from loguru import logger
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.v1.deps import limiter, require_api_admin, require_api_super_admin
from backend.api.v1.responses import (
    error_response,
    paginated_response,
    success_response,
)
from backend.core.time_service import format_rfc3339
from backend.models.scan_models import RepoScan, ScanFinding
from backend.services.database_reset_runtime_service import (
    create_registered_background_task,
)
from backend.webui.deps import get_db, paginate

router = APIRouter(prefix="/scans", tags=["Scans"])

_active_scan_tasks: dict[int, asyncio.Task] = {}


def get_active_scan_count() -> int:
    """获取当前活跃的扫描任务数量"""
    return len(_active_scan_tasks)


@router.get("")
async def list_scans(
    # 扫描记录不按用户权限过滤（管理员需要查看所有仓库的扫描状态）
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_admin),
    search: str = Query("", description="搜索关键词"),
    repo_name: str = Query("", description="按仓库过滤"),
    status: str = Query("", description="按状态过滤"),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
):
    """扫描列表"""
    query = select(RepoScan)
    count_query = select(func.count(RepoScan.id))

    if search:
        escaped = search.replace("%", r"\%").replace("_", r"\_")
        search_filter = or_(
            RepoScan.repo_name.ilike(f"%{escaped}%", escape="\\"),
        )
        query = query.where(search_filter)
        count_query = count_query.where(search_filter)

    if repo_name:
        query = query.where(RepoScan.repo_name == repo_name)
        count_query = count_query.where(RepoScan.repo_name == repo_name)
    if status:
        query = query.where(RepoScan.status == status)
        count_query = count_query.where(RepoScan.status == status)

    query = query.order_by(desc(RepoScan.created_at))

    scans, total, total_pages, page = await paginate(
        db, query, count_query, page, per_page
    )

    items = [
        {
            "id": s.id,
            "repo_name": s.repo_name,
            "repo_owner": s.repo_owner,
            "trigger_type": s.trigger_type,
            "status": s.status,
            "progress": s.progress,
            "total_findings": s.total_findings,
            "overall_health_score": s.overall_health_score,
            "created_at": format_rfc3339(s.created_at) if s.created_at else None,
            "completed_at": format_rfc3339(s.completed_at) if s.completed_at else None,
        }
        for s in scans
    ]

    return paginated_response(items, total, page, total_pages, per_page)


@router.get("/stats")
async def scan_stats(
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_admin),
):
    """扫描统计"""
    status_counts = (
        await db.execute(
            select(RepoScan.status, func.count(RepoScan.id)).group_by(RepoScan.status)
        )
    ).all()

    by_status = {row[0]: row[1] for row in status_counts}

    avg_score_result = await db.execute(
        select(func.avg(RepoScan.overall_health_score)).where(
            RepoScan.status == "completed", RepoScan.overall_health_score.isnot(None)
        )
    )
    avg_score = avg_score_result.scalar()

    return success_response(
        data={
            "total": sum(by_status.values()),
            "by_status": by_status,
            "avg_health_score": float(round(avg_score, 1))
            if avg_score is not None
            else None,
        }
    )


@router.get("/{scan_id}")
async def get_scan(
    scan_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_admin),
):
    """扫描详情（含 findings）"""
    result = await db.execute(select(RepoScan).where(RepoScan.id == scan_id))
    scan = result.scalar_one_or_none()
    if not scan:
        return error_response("扫描记录不存在", status_code=404)

    # 关联 findings
    findings_result = await db.execute(
        select(ScanFinding)
        .where(ScanFinding.scan_id == scan_id)
        .order_by(ScanFinding.severity, ScanFinding.created_at)
    )
    findings = findings_result.scalars().all()

    data = {
        "id": scan.id,
        "repo_name": scan.repo_name,
        "repo_owner": scan.repo_owner,
        "trigger_type": scan.trigger_type,
        "triggered_by": scan.triggered_by,
        "commit_sha": scan.commit_sha,
        "status": scan.status,
        "progress": scan.progress,
        "current_phase": scan.current_phase,
        "error_message": scan.error_message,
        "file_count": scan.file_count,
        "code_file_count": scan.code_file_count,
        "total_findings": scan.total_findings,
        "critical_count": scan.critical_count,
        "major_count": scan.major_count,
        "minor_count": scan.minor_count,
        "suggestion_count": scan.suggestion_count,
        "overall_health_score": scan.overall_health_score,
        "summary": scan.summary,
        "scan_rounds": scan.scan_rounds,
        "prompt_tokens": scan.prompt_tokens,
        "completion_tokens": scan.completion_tokens,
        "report_issue_number": scan.report_issue_number,
        "report_issue_url": scan.report_issue_url,
        "created_at": format_rfc3339(scan.created_at) if scan.created_at else None,
        "started_at": format_rfc3339(scan.started_at) if scan.started_at else None,
        "completed_at": format_rfc3339(scan.completed_at)
        if scan.completed_at
        else None,
        "findings": [
            {
                "id": f.id,
                "file_path": f.file_path,
                "line_start": f.line_start,
                "line_end": f.line_end,
                "severity": f.severity,
                "category": f.category,
                "title": f.title,
                "description": f.description,
                "suggestion": f.suggestion,
                "code_snippet": f.code_snippet,
                "confidence": f.confidence,
            }
            for f in findings
        ],
    }

    return success_response(data=data)


@router.post("/trigger")
@limiter.limit("3/minute")
async def trigger_scan(
    request: Request,
    user: dict = Depends(require_api_super_admin),
):
    """手动触发扫描（超级管理员）"""
    from backend.workers.scan_worker import ScanWorker

    try:
        worker = ScanWorker()
        result = await worker.get_scan_candidates()
        candidates = result["candidates"]

        if not candidates:
            total_active = result["total_active"]
            if total_active == 0:
                message = "当前无已安装的仓库，请确保 GitHub App 已安装到目标仓库"
            else:
                cooldown_hours = result["cooldown_hours"]
                message = (
                    f"所有 {total_active} 个仓库均在冷却期内"
                    f"（{cooldown_hours} 小时），请稍后重试"
                )
            return error_response(message, status_code=400)

        triggered = []
        for repo_name in candidates:
            try:
                scan_id = await worker.create_scan_record(
                    repo_name=repo_name,
                    trigger_type="manual_api",
                    triggered_by=f"api:{user.get('user_id') or user['sub']}",
                )
                task = create_registered_background_task(
                    worker.process_scan(scan_id), "scan_manual_api"
                )
                _active_scan_tasks[scan_id] = task
                task.add_done_callback(
                    lambda t, sid=scan_id: _active_scan_tasks.pop(sid, None)
                )
                triggered.append({"repo": repo_name, "scan_id": scan_id})
            except Exception as e:
                logger.error(f"触发扫描失败 ({repo_name}): {e}")

        return success_response(
            data={"triggered": triggered, "count": len(triggered)},
            message=f"已触发 {len(triggered)} 个仓库扫描",
        )
    except Exception as e:
        logger.error(f"触发扫描失败: {e}")
        return error_response("触发扫描失败", status_code=500)


@router.post("/{scan_id}/retry")
async def retry_scan(
    scan_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_super_admin),
):
    """重试失败的扫描"""
    from backend.workers.scan_worker import ScanWorker

    result = await db.execute(
        select(RepoScan)
        .where(RepoScan.id == scan_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    scan = result.scalar_one_or_none()
    if not scan:
        return error_response("扫描记录不存在", status_code=404)
    if scan.status != "failed":
        return error_response("只能重试失败的扫描", status_code=400)

    # 重置状态并重新执行
    scan.status = "pending"
    scan.error_message = None
    # An explicit authenticated retry is a new execution. Preserve the old
    # operation, provider costs and financial evidence under its original ID.
    scan.trigger_type = "manual"
    scan.triggered_by = f"api:{user['user_id']}"
    scan.commit_sha = None
    from backend.services.billing_context import admit_scan_billing

    await admit_scan_billing(db, scan)
    await db.commit()

    try:
        worker = ScanWorker()
        task = create_registered_background_task(
            worker.process_scan(scan_id), "scan_retry_api"
        )
        _active_scan_tasks[scan_id] = task
        task.add_done_callback(lambda t, sid=scan_id: _active_scan_tasks.pop(sid, None))
        return success_response(message="扫描已重新触发")
    except Exception as e:
        logger.error(f"重试扫描失败 ({scan_id}): {e}")
        return error_response("重试扫描失败", status_code=500)


@router.post("/{scan_id}/cancel")
async def cancel_scan(
    scan_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(require_api_super_admin),
):
    """取消正在进行的扫描"""
    result = await db.execute(select(RepoScan).where(RepoScan.id == scan_id))
    scan = result.scalar_one_or_none()
    if not scan:
        return error_response("扫描记录不存在", status_code=404)

    active_statuses = ("pending", "indexing", "analyzing", "reporting")
    if scan.status not in active_statuses:
        return error_response("只能取消进行中的扫描", status_code=400)

    scan.status = "cancelled"
    scan.error_message = "用户手动取消"
    await db.commit()

    # 尝试取消正在运行的后台任务
    task = _active_scan_tasks.get(scan_id)
    if task and not task.done():
        task.cancel()

    return success_response(message="扫描已取消")
