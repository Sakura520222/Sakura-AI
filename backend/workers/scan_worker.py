"""仓库扫描 Worker"""

import asyncio
import json as _json
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import InterfaceError, OperationalError

from backend.core.config import (
    get_dynamic_config,
    get_settings,
    get_user_dynamic_config,
)
from backend.core.log_context import (
    invocation_log_fields,
    task_logging,
    update_log_context,
)
from backend.core.log_sanitizer import sanitize_exception_text, sensitive_log_scope
from backend.core.time_service import now_utc
from backend.models.scan_models import RepoScan, ScanFinding, ScanStatus
from backend.services.agent_team.execution import TrustedGitRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.ai_reviewer.token_tracker import TokenTracker
from backend.services.billing_context import billable_record, get_billing_context
from backend.services.service_execution_capacity import (
    ServiceExecutionCapacityError,
    current_service_execution_failure,
    service_execution_scope,
)

_report_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


@dataclass(frozen=True)
class ScanCheckout:
    directory: Path
    path: Path


async def _db_retry(func, max_retries=3, delay=1):
    """数据库操作重试"""
    for attempt in range(max_retries):
        try:
            return await func()
        except (OperationalError, InterfaceError) as e:
            error_str = str(e).lower()
            is_connection_error = any(
                kw in error_str
                for kw in [
                    "lost connection",
                    "server has gone away",
                    "connection was killed",
                    "timeout",
                    "pool exhausted",
                    "can't connect",
                ]
            )
            if is_connection_error and attempt < max_retries - 1:
                logger.warning(f"数据库连接异常，第{attempt + 1}次重试: {e}")
                await asyncio.sleep(delay * (attempt + 1))
                continue
            raise


def _parse_trigger_user_id(triggered_by: str | None) -> int | None:
    """从 triggered_by 解析触发用户数字 ID（"webui:123" → 123）。

    无法解析（scheduled / username / api 名）返回 None，读取语言时回退全局。
    """
    if not triggered_by or ":" not in triggered_by:
        return None
    value = triggered_by.rsplit(":", 1)[-1]
    try:
        return int(value)
    except ValueError:
        return None


class ScanWorker:
    """仓库扫描 Worker"""

    def __init__(self):
        from backend.core.github_app import GitHubAppClient

        self.github_app = GitHubAppClient()
        from backend.services.activity_observability.integration_service import (
            ActivityIntegrationService,
        )

        self.activity_integration = ActivityIntegrationService()

    async def get_scan_candidates(self) -> dict:
        """获取待扫描仓库列表（GitHub App 安装仓库 + 冷却期内未扫描）"""

        from backend.models.database import async_session

        # 从 GitHub App 安装获取仓库列表
        installations = await asyncio.to_thread(
            self.github_app.get_all_installations_with_repos
        )
        active_repos = []
        for inst in installations:
            for repo in inst["repos"]:
                active_repos.append(repo["full_name"])

        settings = get_settings()

        if not active_repos:
            return {
                "candidates": [],
                "total_active": 0,
                "cooldown_count": 0,
                "cooldown_hours": settings.scan_cooldown_hours,
            }

        async with async_session() as session:
            # 排除冷却期内已成功扫描的仓库
            cutoff = now_utc() - timedelta(hours=settings.scan_cooldown_hours)
            recent_result = await session.execute(
                select(RepoScan.repo_name).where(
                    RepoScan.status == ScanStatus.COMPLETED.value,
                    RepoScan.completed_at >= cutoff,
                )
            )
            recent_repo_set = {r[0] for r in recent_result.all()}

            candidates = [r for r in active_repos if r not in recent_repo_set]
            logger.info(
                f"扫描候选仓库: {len(candidates)}/{len(active_repos)} "
                f"({len(recent_repo_set)} 个在冷却期内)"
            )
            return {
                "candidates": candidates,
                "total_active": len(active_repos),
                "cooldown_count": len(recent_repo_set),
                "cooldown_hours": settings.scan_cooldown_hours,
            }

    async def create_scan_record(
        self, repo_name: str, trigger_type: str, triggered_by: str | None = None
    ) -> int:
        """创建扫描记录"""
        from backend.models.database import async_session

        repo_owner = repo_name.split("/")[0] if "/" in repo_name else ""

        async def _create():
            async with async_session() as session:
                scan = RepoScan(
                    repo_name=repo_name,
                    repo_owner=repo_owner,
                    trigger_type=trigger_type,
                    triggered_by=triggered_by,
                    status=ScanStatus.PENDING.value,
                )
                session.add(scan)
                from backend.services.billing_context import admit_scan_billing

                await admit_scan_billing(session, scan)
                await session.commit()
                await session.refresh(scan)
                return scan.id

        return await _db_retry(_create)

    @task_logging("scan")
    @billable_record("repo_scan")
    async def process_scan(self, scan_id: int, *, resume: bool = False):
        """执行扫描主流程"""
        update_log_context(task_id=scan_id)
        # Only trusted checkpoint recovery passes resume; explicit user retries
        # receive a fresh operation at admission. The billing decorator restores
        # and validates the original operation before entering any provider call.
        await self._process_scan_inner(scan_id)

    async def _claim_scan(
        self, scan_id: int
    ) -> tuple[str, str | None, str | None] | None:
        """Start one scan record atomically while preserving its ORM outbox."""
        from backend.models.database import async_session

        async def _claim():
            async with async_session() as session:
                scan = await session.get(RepoScan, scan_id, with_for_update=True)
                if scan is None or scan.status not in (
                    ScanStatus.PENDING.value,
                    ScanStatus.FAILED.value,
                ):
                    return None
                reference = (scan.repo_name, scan.triggered_by, scan.commit_sha)
                scan.status = ScanStatus.INDEXING.value
                scan.current_phase = "indexing"
                scan.progress = 10
                scan.started_at = now_utc()
                await session.commit()
                return reference

        return await _db_retry(_claim)

    async def _pin_scan_head(self, scan_id: int, commit_sha: str) -> bool:
        from backend.models.database import async_session

        context = get_billing_context()

        async def pin():
            async with async_session() as session:
                scan = await session.get(RepoScan, scan_id, with_for_update=True)
                if (
                    scan is None
                    or scan.status != ScanStatus.INDEXING.value
                    or (
                        context is not None
                        and scan.billing_operation_id != context.operation_id
                    )
                ):
                    return False
                if scan.commit_sha and scan.commit_sha != commit_sha:
                    raise RuntimeError("扫描工作区与已登记提交不一致")
                scan.commit_sha = commit_sha
                await session.commit()
                return True

        return await _db_retry(pin)

    async def _start_threaded_execution(self, scan_id: int, repo_name: str):
        """接入活动观测（threaded）：失败降级为 None，不阻断扫描。"""
        try:
            return await self.activity_integration.start_scan_threaded_execution(
                {
                    "task_id": str(scan_id),
                    "delivery_id": str(scan_id),
                    "repo_full_name": repo_name,
                },
                task_id=scan_id,
            )
        except Exception as observability_exc:
            logger.warning(
                "扫描 observability admission skipped: {}", observability_exc
            )
            return None

    @task_logging("scan")
    async def _process_scan_inner(
        self,
        scan_id: int,
    ):
        """扫描内部逻辑"""
        update_log_context(task_id=scan_id)
        # Claim before observability, clone or provider work. A failed
        # claim must never write an outcome over another worker's scan.
        claimed = await self._claim_scan(scan_id)
        if claimed is None:
            logger.info("扫描 {} 不存在或已由其他执行处理", scan_id)
            return
        try:
            async with service_execution_scope("repo_scan", admit_billing=False):
                await self._run_claimed_scan(scan_id, *claimed)
        except ServiceExecutionCapacityError:
            context = get_billing_context()
            if context is not None:
                await self._update_scan(
                    scan_id,
                    active_operation_id=context.operation_id,
                    status=ScanStatus.FAILED.value,
                    error_message="Scan execution ownership was lost",
                )
            raise

    async def _run_claimed_scan(
        self,
        scan_id: int,
        repo_name: str,
        triggered_by: str | None,
        pinned_commit: str | None,
    ) -> None:
        # 轮次与 token 均不设上限，由模型自然停止（与 Issue 分析一致）
        tracker = TokenTracker()
        checkout = None
        execution = None
        execution_status: str | None = None
        execution_target_status: str | None = None

        async def _finish_execution(
            status: str, *, error_message: str | None = None
        ) -> None:
            """Best-effort terminal convergence for the observability bundle."""
            nonlocal execution_status, execution_target_status
            if execution is None or execution_status == status:
                return
            execution_target_status = status
            try:
                await execution.finish(status, error_message=error_message)
            except Exception as finish_exc:
                logger.warning(
                    "扫描 {} observability finish 失败（status={}）: {}",
                    scan_id,
                    status,
                    finish_exc,
                )
                return
            execution_status = status

        try:
            logger.info(f"开始扫描仓库: {repo_name} (scan_id={scan_id})")

            # 2. 观测接入（threaded：对话流实时可见；失败降级继续）
            execution = await self._start_threaded_execution(scan_id, repo_name)
            update_log_context(
                **invocation_log_fields(getattr(execution, "invocation_context", None))
            )

            # 4. Clone 仓库到临时目录
            checkout = await self._clone_repo(repo_name, pinned_commit)
            if checkout is None:
                await self._update_scan(
                    scan_id,
                    status=ScanStatus.FAILED.value,
                    error_message="克隆仓库失败",
                )
                if execution is not None:
                    await _finish_execution(
                        "failed",
                        error_message="克隆仓库失败",
                    )
                return
            repo_path = str(checkout.path)

            # 获取 commit SHA
            commit_sha = await self._get_commit_sha(repo_path)
            if commit_sha is None:
                raise RuntimeError("无法验证扫描工作区的提交 SHA")
            if not await self._pin_scan_head(scan_id, commit_sha):
                if execution is not None:
                    await _finish_execution("cancelled")
                return

            # 5. 索引代码（仅用于语义检索工具；失败不影响扫描，只记日志）
            index_result = await self._index_repository(
                repo_name, repo_path, commit_sha
            )
            indexed_chunks = index_result.get("total_chunks", 0) or 0
            logger.info(
                f"仓库 {repo_name} 索引完成: "
                f"{index_result.get('indexed', 0)} 文件, {indexed_chunks} 代码块"
            )

            # 6. 收集真实代码文件列表（code_file_count 的单一事实来源）
            from backend.services.scan_prompt_builder import collect_code_files

            file_list = collect_code_files(repo_path)
            if not file_list:
                message = "仓库中无代码文件"
                logger.warning(f"仓库 {repo_name} 中无代码文件")
                await self._update_scan(
                    scan_id,
                    status=ScanStatus.FAILED.value,
                    file_count=0,
                    code_file_count=0,
                    indexed_chunks=indexed_chunks,
                    error_message=message,
                )
                if execution is not None:
                    await _finish_execution("failed", error_message=message)
                return

            await self._update_scan(
                scan_id,
                file_count=len(file_list),
                code_file_count=len(file_list),
                indexed_chunks=indexed_chunks,
            )

            # 7. 更新状态为 ANALYZING
            await self._update_scan(
                scan_id,
                status=ScanStatus.ANALYZING.value,
                current_phase="analyzing",
                progress=25,
            )

            # 8. 解析输出语言（用户自定义优先，回退全局）
            user_id = _parse_trigger_user_id(triggered_by)
            output_language = await get_user_dynamic_config("output_language", user_id)

            # 9. 使用 AIReviewer 工具链进行全仓扫描
            scan_result, scan_rounds = await self._full_scan_with_tools(
                scan_id=scan_id,
                repo_name=repo_name,
                repo_path=repo_path,
                commit_sha=commit_sha,
                tracker=tracker,
                file_list=file_list,
                execution=execution,
                output_language=output_language or "zh-CN",
            )
            all_findings = scan_result.get("findings", [])
            ai_health_score = scan_result.get("overall_score")
            ai_summary = scan_result.get("summary", "")

            # A protocol repair exhaustion is an explicit scan failure, not an
            # empty healthy repository.  Do not persist findings, generate a
            # report, close an old report Issue, or mark the scan completed.
            if scan_result.get("parse_source") == "scan_protocol_error":
                error_message = str(
                    scan_result.get("summary") or "扫描输出未通过协议校验"
                )[:2000]
                await self._update_scan(
                    scan_id,
                    status=ScanStatus.FAILED.value,
                    current_phase=None,
                    error_message=error_message,
                    scan_rounds=scan_rounds,
                    prompt_tokens=tracker.prompt_tokens,
                    completion_tokens=tracker.completion_tokens,
                )
                if execution is not None:
                    await _finish_execution("failed", error_message=error_message)
                logger.error(
                    "扫描 {} 协议解析失败，终止报告流程: {}", scan_id, error_message
                )
                return

            # 10. 聚合结果（使用 AI 评估的健康评分）
            aggregated = self._aggregate_findings(
                all_findings, ai_health_score=ai_health_score
            )

            # 11. 写入 ScanFinding 记录
            await self._save_findings(scan_id, aggregated["findings"])

            # 12. 更新状态为 REPORTING
            await self._update_scan(
                scan_id,
                status=ScanStatus.REPORTING.value,
                current_phase="reporting",
                progress=95,
                total_findings=aggregated["total_findings"],
                critical_count=aggregated["critical_count"],
                major_count=aggregated["major_count"],
                minor_count=aggregated["minor_count"],
                suggestion_count=aggregated["suggestion_count"],
                overall_health_score=aggregated["health_score"],
                summary=ai_summary or None,
                scan_rounds=scan_rounds,
                prompt_tokens=tracker.prompt_tokens,
                completion_tokens=tracker.completion_tokens,
            )

            # 13. 生成报告（直接传递聚合数据，避免 DB 读取时序问题）
            report_data = {
                "code_file_count": len(file_list),
                "indexed_chunks": indexed_chunks,
                "total_findings": aggregated["total_findings"],
                "critical_count": aggregated["critical_count"],
                "major_count": aggregated["major_count"],
                "minor_count": aggregated["minor_count"],
                "suggestion_count": aggregated["suggestion_count"],
                "overall_health_score": aggregated["health_score"],
                "summary": ai_summary or None,
                "scan_rounds": scan_rounds,
                "prompt_tokens": tracker.prompt_tokens,
                "completion_tokens": tracker.completion_tokens,
                "output_language": output_language or "zh-CN",
            }
            # 14. 计算 estimated_cost
            s = get_settings()
            estimated_cost = tracker.calculate_cost(
                s.review_price_per_1k_prompt,
                s.review_price_per_1k_completion,
            )

            # The next report from this repository must see the outcome of
            # the current publication, even when their analyses ran together.
            async with _report_locks.setdefault(repo_name.casefold(), asyncio.Lock()):
                report_info = await self._generate_reports(scan_id, report_data)
                await self._update_scan(
                    scan_id,
                    status=ScanStatus.COMPLETED.value,
                    current_phase=None,
                    progress=100,
                    report_issue_number=report_info.get("issue_number"),
                    report_issue_url=report_info.get("issue_url"),
                    estimated_cost=estimated_cost,
                    completed_at=now_utc(),
                )

            logger.info(
                "扫描完成: {} | 轮数={}, tokens={}+{}, cost={} | "
                "发现 {} 个问题, 健康评分 {}/100",
                repo_name,
                scan_rounds,
                tracker.prompt_tokens,
                tracker.completion_tokens,
                estimated_cost,
                aggregated["total_findings"],
                aggregated["health_score"],
            )
            if execution is not None:
                await _finish_execution("completed")

        except asyncio.CancelledError:
            if current_service_execution_failure() is not None:
                await _finish_execution(
                    "failed", error_message="Scan execution ownership was lost"
                )
            else:
                logger.warning("扫描 {} 被取消，执行 observability 取消收尾", scan_id)
                await _finish_execution("cancelled")
            raise
        except Exception as e:
            reason = sanitize_exception_text(e)[:2000]
            logger.exception("扫描 {} 执行失败: {}", scan_id, reason)
            if execution is not None:
                await _finish_execution("failed", error_message=reason)
            await self._update_scan(
                scan_id,
                status=ScanStatus.FAILED.value,
                error_message=reason,
            )
        finally:
            if execution is not None and execution_status is None:
                await _finish_execution(
                    execution_target_status or "failed",
                    error_message=(
                        "Scan terminated without a terminal status"
                        if execution_target_status is None
                        else None
                    ),
                )
            # 清理临时目录
            if checkout is not None:
                await asyncio.to_thread(
                    shutil.rmtree, checkout.directory, ignore_errors=True
                )

    async def _clone_repo(
        self, repo_name: str, pinned_commit: str | None
    ) -> ScanCheckout | None:
        """克隆仓库到临时目录"""
        directory: Path | None = None
        cloned = False
        try:
            owner, name = repo_name.split("/")
            if (
                not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_name)
                or owner in {".", ".."}
                or name in {".", ".."}
            ):
                raise ValueError("Invalid repository name")
            if pinned_commit is not None and not _COMMIT_SHA.fullmatch(pinned_commit):
                raise ValueError("Invalid pinned scan commit")
            token = await asyncio.to_thread(
                self.github_app.get_repository_git_token, owner, name
            )

            directory = Path(tempfile.mkdtemp(prefix="sakura_scan_"))
            workspace_service = AgentTeamWorkspaceService(directory)
            workspace = workspace_service.ensure_base_workspace(owner, name)
            runner = TrustedGitRunner(workspace, workspace_service)
            remote = f"https://github.com/{repo_name}.git"
            with sensitive_log_scope(token):
                if pinned_commit is not None:
                    initialized = await runner.run_args(["git", "init", "--quiet"])
                    if initialized.returncode != 0:
                        raise RuntimeError("无法初始化扫描工作区")
                    git_args = [
                        "git",
                        "fetch",
                        "--depth=1",
                        "--no-tags",
                        remote,
                        pinned_commit,
                    ]
                else:
                    git_args = ["git", "clone", "--depth=1", "--no-tags", remote, "."]
                result = await runner.run_args(
                    git_args,
                    timeout_seconds=90,
                    credential_token=token,
                    trusted_expected_remote=remote,
                )
                if result.returncode != 0:
                    logger.error("克隆仓库失败: {}", result.stderr[:500])
                    return None
                if pinned_commit is not None:
                    verified = await runner.run_args(
                        ["git", "rev-parse", "FETCH_HEAD^{commit}"]
                    )
                    if (
                        verified.returncode != 0
                        or verified.stdout.strip() != pinned_commit
                    ):
                        raise RuntimeError("扫描工作区与所需提交不一致")
                    checkout = await runner.run_args(
                        ["git", "checkout", "--detach", pinned_commit]
                    )
                    if checkout.returncode != 0:
                        raise RuntimeError("无法检出扫描提交")

            logger.info("仓库 {} 克隆完成", repo_name)
            cloned = True
            return ScanCheckout(directory, workspace)
        except Exception:
            logger.exception("克隆仓库异常: {}", repo_name)
            return None
        finally:
            if directory is not None and not cloned:
                await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)

    async def _get_commit_sha(self, repo_path: str) -> str | None:
        """获取仓库最新 commit SHA"""
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                repo_path,
                "rev-parse",
                "HEAD",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                commit = stdout.decode("ascii").strip()
                if _COMMIT_SHA.fullmatch(commit):
                    return commit
        except Exception:
            pass
        return None

    async def _index_repository(
        self, repo_name: str, repo_path: str, commit_sha: str
    ) -> dict:
        """调用 CodeIndexService 索引仓库代码"""
        try:
            from backend.services.code_index_service import CodeIndexService

            service = CodeIndexService()
            result = await service.index_repository_code(
                repo_full_name=repo_name,
                repo_path=repo_path,
                commit_sha=commit_sha or "unknown",
            )
            return result
        except Exception as e:
            logger.warning(f"索引仓库失败（继续分析）: {e}")
            return {"indexed": 0, "total_chunks": 0}

    async def _full_scan_with_tools(
        self,
        scan_id: int,
        repo_name: str,
        repo_path: str,
        commit_sha: str | None,
        tracker: TokenTracker,
        file_list: list[dict],
        execution: Any = None,
        output_language: str = "zh-CN",
    ) -> tuple[dict, int]:
        """使用 AIReviewer 工具链进行全仓扫描

        让 AI 自主使用 read_file / list_directory / search_code_context
        浏览整个仓库，真正实现全量扫描。

        Returns:
            (scan_result, iteration) 二元组。
            scan_result 含 findings / overall_score / summary（协议解析产物）。
            iteration 为实际执行的轮次数。
        """
        from backend.services.ai_reviewer.reviewer import AIReviewer
        from backend.services.ai_reviewer.tools.pinned_repo_adapter import (
            PinnedRepoAdapter,
        )
        from backend.services.global_memory_service import global_experience_for_model
        from backend.services.platform_runtime import (
            TRUNCATED_STOP_REASONS,
            RuntimeReply,
            RuntimeToolReply,
            get_platform_runtime,
        )
        from backend.services.protocol_repair import (
            run_protocol_repair_loop,
        )
        from backend.services.scan_prompt_builder import (
            SCAN_CATEGORIES,
            build_sakura_knowledge_section,
            build_scan_context,
            build_scan_system_prompt,
            build_scan_user_message,
            log_sakura_injection,
        )
        from backend.services.scan_protocol import (
            SCAN_REPAIR_INSTRUCTION,
            ScanProtocolError,
            TaggedScanParser,
            safe_scan_protocol_failure,
        )
        from backend.utils.message_utils import tool_call_from_dict, tool_call_to_dict

        # 1. 构建扫描上下文（与 AIReviewer 的 PR context 结构对齐）
        scan_context = build_scan_context(
            repo_name=repo_name,
            repo_path=repo_path,
            file_list=file_list,
            commit_sha=commit_sha,
        )
        global_reference = global_experience_for_model(
            " ".join((*SCAN_CATEGORIES, scan_context["languages"]))
        )

        # 2. 构建消息（英文强化 system + 不可信证据边界的 user）
        messages = [
            {
                "role": "system",
                "content": build_scan_system_prompt(
                    repo_name,
                    len(file_list),
                    language=output_language,
                ),
            },
            {"role": "user", "content": ""},
        ]

        # 3. 获取工具列表（复用 AIReviewer 的工具管理）
        reviewer = AIReviewer()
        repo_full_name = repo_name
        try:
            enabled_tools = await reviewer.tool_manager.get_enabled_tools(
                repo_full_name
            )
        except Exception as e:
            logger.warning(f"获取工具列表失败: {e}，使用基础工具")
            from backend.services.ai_reviewer.constants import (
                BASE_TOOLS,
                CODE_INDEX_TOOLS,
            )

            enabled_tools = []
            tool_defs = BASE_TOOLS + CODE_INDEX_TOOLS
            for tool_def in tool_defs:
                enabled_tools.append(tool_def)

        # Repository evidence comes entirely from the selected local commit.
        # Semantic indexes may represent a different snapshot.
        enabled_tools = [
            tool
            for tool in enabled_tools
            if (tool.get("function") or {}).get("name")
            in {
                "read_file",
                "list_directory",
                "search_in_files",
            }
        ]
        _scan_repo = await asyncio.to_thread(
            PinnedRepoAdapter, repo_path, repo_name, commit_sha
        )

        # GitHub metadata is only consulted for the scoped database memory ID.
        _owner, _name = repo_name.split("/", 1) if "/" in repo_name else ("", repo_name)

        # 5. 注入 .sakura/ 记忆上下文（放进 user 消息的不可信证据边界内）
        sakura_section = ""
        try:
            from backend.services.sakura_memory_service import get_sakura_memory_service

            github_client = await asyncio.to_thread(
                self.github_app.get_installation_client, _owner, _name
            )
            memory_repo = (
                await asyncio.to_thread(github_client.get_repo, repo_name)
                if github_client
                else None
            )
            sakura_memory_service = get_sakura_memory_service()
            sakura_context = await sakura_memory_service.get_sakura_context(
                repo=memory_repo,
                repo_full_name=repo_full_name,
            )
            if sakura_context:
                sakura_md = sakura_context.get("sakura_md", "")
                memory_md = sakura_context.get("memory_md", "")
                sakura_section = build_sakura_knowledge_section(sakura_md, memory_md)
                log_sakura_injection(sakura_md, memory_md)
        except Exception as e:
            logger.opt(exception=True).warning(
                f".sakura/ 记忆上下文注入失败（不影响扫描）: {e}",
            )

        messages[1]["content"] = build_scan_user_message(
            scan_context, project_knowledge=sakura_section
        )

        # 6. 对话流回调：assistant/tool 消息写入活动观测 thread（实时监控）
        async def _event_callback(event_type, data):
            if event_type != "message" or execution is None:
                return
            if execution.thread is None:
                return
            try:
                origin_attempt_id = (
                    getattr(execution.observer, "last_attempt_id", None)
                    if data.get("role") in {"assistant", "tool"}
                    else None
                )
                await execution.tool_service.append_conversation_message(
                    thread_id=execution.thread.id,
                    work_unit_id=execution.work_unit.id,
                    message=data,
                    origin_attempt_id=origin_attempt_id,
                    lease=execution.lease,
                )
                if data.get("role") == "tool" and data.get("tool_call_id"):
                    if execution.tool_service.is_failed_tool_result(data):
                        await execution.tool_service.mark_tool_execution_failed(
                            execution.work_unit.id, data["tool_call_id"]
                        )
                    else:
                        await execution.tool_service.mark_tool_execution_completed(
                            execution.work_unit.id, data["tool_call_id"]
                        )
            except Exception as exc:
                logger.warning("scan event callback failed: {}", exc)

        for initial_message in messages:
            await _event_callback("message", initial_message)

        # 7. 多轮工具调用（模型由 main 角色绑定解析）
        (
            role_model,
            role_context_tokens,
        ) = await reviewer.api_client.resolve_role_model_context("main")
        logger.info(
            "扫描使用 main 角色绑定: model={}, context_tokens={}",
            role_model or "<role metadata>",
            role_context_tokens or "<conservative fallback>",
        )

        invocation_context = execution.invocation_context if execution else None
        observer = execution.observer if execution else None

        try:
            max_attempts = int(
                await get_dynamic_config("protocol_repair_max_attempts") or 3
            )
        except ValueError, TypeError:
            max_attempts = 3

        # 不设轮次与 token 上限，依赖模型自然停止（无工具调用即交付最终结果）
        iteration = 0

        async def model_turn(_history, tools):
            nonlocal iteration
            iteration += 1
            await self._update_scan(scan_id, progress=min(25 + iteration * 3, 90))
            try:
                response = await reviewer.api_client.call_with_retry(
                    model="",
                    messages=messages,
                    tools=tools,
                    tool_choice="auto",
                    role="main",
                    context=invocation_context,
                    observer=observer,
                    transient_context=global_reference,
                )
            except Exception:
                logger.exception("全仓扫描 AI 调用失败")
                raise
            tracker.accumulate(response)
            tracker.log_context_usage(response, role_context_tokens, iteration)
            answer = response.choices[0].message
            message = {"role": "assistant", "content": answer.content or ""}
            reasoning = getattr(answer, "reasoning_content", None)
            if reasoning:
                message["reasoning_content"] = reasoning
            calls = getattr(answer, "tool_calls", None) or []
            raw_stop = getattr(response, "stop_reason", None)
            stop_reason = getattr(raw_stop, "value", raw_stop)
            reminder = None
            if calls and stop_reason in TRUNCATED_STOP_REASONS:
                reminder = {
                    "role": "user",
                    "content": "Continue from the prior evidence. Reissue complete tool calls or return the scan result.",
                }
                messages.extend((message, reminder))
                await _event_callback("message", message)
                await _event_callback("message", reminder)
            elif calls:
                message["tool_calls"] = [tool_call_to_dict(call) for call in calls]
            return RuntimeReply(
                message, stop_reason=stop_reason, continue_with=reminder
            )

        admitted_tool_names = {tool["function"]["name"] for tool in enabled_tools}

        async def invoke_tool(call):
            name = call["function"]["name"]
            if name not in admitted_tool_names:
                result = {"error": "scan_tool_unavailable"}
            else:
                try:
                    result = await reviewer.tool_handler.handle_tool_call(
                        tool_call_from_dict(call),
                        _scan_repo,
                        None,
                    )
                except Exception:
                    logger.exception("处理固定提交扫描工具失败")
                    result = {"error": "scan_tool_failed"}
            return RuntimeToolReply(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": _json.dumps(result, ensure_ascii=False),
                },
                is_error=isinstance(result, dict) and "error" in result,
            )

        async def persist_message(message):
            messages.append(message)
            await _event_callback("message", message)

        async def persist_native_event(event):
            if event["type"] == "tool_result":
                await persist_message(
                    {
                        **event["message"],
                        "name": event["call"]["function"]["name"],
                    }
                )
            elif event["type"] == "assistant" and event["message"].get("tool_calls"):
                await persist_message(event["message"])

        native_runtime = get_platform_runtime()
        if native_runtime.available():
            outcome = await native_runtime.run(
                messages=messages,
                tools=enabled_tools,
                invoke_model=model_turn,
                invoke_tool=invoke_tool,
                on_event=persist_native_event,
            )
            final_message = next(
                message
                for message in reversed(outcome.messages)
                if message["role"] == "assistant"
            )
        else:
            # Source installations without the Pi bundle use the same
            # model, pinned tools and Activity callbacks.
            while True:
                reply = await model_turn(messages, enabled_tools)
                calls = reply.message.get("tool_calls", [])
                if calls:
                    await persist_message(reply.message)
                    for call in calls:
                        tool_reply = await invoke_tool(call)
                        await persist_message(
                            {
                                **tool_reply.message,
                                "name": call["function"]["name"],
                            }
                        )
                elif reply.continue_with is None:
                    final_message = reply.message
                    break

        final_text = final_message.get("content") or ""
        await _event_callback("message", {"role": "assistant", "content": final_text})
        result = await run_protocol_repair_loop(
            parse_fn=TaggedScanParser().parse,
            error_type=ScanProtocolError,
            base_messages=messages,
            final_text=final_text,
            repair_instruction=SCAN_REPAIR_INSTRUCTION,
            api_client=reviewer.api_client,
            tracker=tracker,
            max_attempts=max_attempts,
            fallback_result_fn=safe_scan_protocol_failure,
            log_label="扫描",
            sse_channel="scan:protocol_repair",
            invocation_context=invocation_context,
            observer=observer,
            event_callback=_event_callback,
        )
        return result, iteration

    def _aggregate_findings(
        self, all_findings: list[dict], ai_health_score: int | None = None
    ) -> dict:
        """聚合并去重 findings，计算健康评分

        Args:
            all_findings: AI 返回的 findings 列表
            ai_health_score: AI 直接评估的健康评分（优先使用）
        """
        # 去重：同一 file_path + title 视为重复
        seen = set()
        deduplicated = []
        for f in all_findings:
            key = (f.get("file_path", ""), f.get("title", ""))
            if key not in seen:
                seen.add(key)
                deduplicated.append(f)

        # 按严重性统计
        severity_counts = {"critical": 0, "major": 0, "minor": 0, "suggestion": 0}
        for f in deduplicated:
            sev = f.get("severity", "minor")
            severity_counts[sev] = severity_counts.get(sev, 0) + 1

        # 健康评分：优先使用 AI 评估值，回退到公式计算
        if ai_health_score is not None and 0 <= ai_health_score <= 100:
            health_score = ai_health_score
        else:
            health_score = max(
                0,
                100
                - severity_counts["critical"] * 20
                - severity_counts["major"] * 10
                - severity_counts["minor"] * 3
                - severity_counts["suggestion"] * 1,
            )

        return {
            "total_findings": len(deduplicated),
            "critical_count": severity_counts["critical"],
            "major_count": severity_counts["major"],
            "minor_count": severity_counts["minor"],
            "suggestion_count": severity_counts["suggestion"],
            "health_score": health_score,
            "findings": deduplicated,
        }

    async def _save_findings(self, scan_id: int, findings: list[dict]):
        """保存 findings 到数据库"""
        from backend.models.database import async_session

        if not findings:
            return

        async def _save():
            async with async_session() as session:
                for f in findings:
                    finding = ScanFinding(
                        scan_id=scan_id,
                        file_path=f.get("file_path"),
                        line_start=f.get("line_start"),
                        line_end=f.get("line_end"),
                        severity=f.get("severity", "minor"),
                        category=f.get("category", "maintainability"),
                        title=f.get("title", ""),
                        description=f.get("description", ""),
                        suggestion=f.get("suggestion"),
                        code_snippet=None,
                        confidence=f.get("confidence", 50),
                    )
                    session.add(finding)
                await session.commit()

        await _db_retry(_save)
        logger.info(f"已保存 {len(findings)} 个 findings (scan_id={scan_id})")

    async def _generate_reports(
        self, scan_id: int, report_data: dict | None = None
    ) -> dict:
        """生成报告（GitHub Issue + Telegram 通知）

        Args:
            scan_id: 扫描记录 ID
            report_data: 直接传递的聚合数据，绕过 DB 读取时序问题
        """
        report_info = {}

        try:
            from backend.services.scan_report_service import ScanReportService

            report_service = ScanReportService()
            report_info = await report_service.generate_and_deliver(
                scan_id, report_data
            )
        except Exception as e:
            logger.opt(exception=True).error(f"生成报告失败: {type(e).__name__}: {e}")

        return report_info

    async def _update_scan(
        self, scan_id: int, *, active_operation_id: str | None = None, **kwargs
    ):
        """更新扫描记录"""
        from backend.models.database import async_session

        async def _update():
            async with async_session() as session:
                lock = (
                    {"with_for_update": True, "populate_existing": True}
                    if active_operation_id is not None
                    else {}
                )
                scan = await session.get(RepoScan, scan_id, **lock)
                if scan:
                    if active_operation_id is not None and (
                        scan.billing_operation_id != active_operation_id
                        or scan.status
                        not in (
                            ScanStatus.INDEXING.value,
                            ScanStatus.ANALYZING.value,
                            ScanStatus.REPORTING.value,
                        )
                    ):
                        return
                    for key, value in kwargs.items():
                        if hasattr(scan, key):
                            setattr(scan, key, value)
                    if "status" not in kwargs:
                        scan.updated_at = now_utc()
                    await session.commit()

        try:
            await _db_retry(_update)
        except Exception as e:
            logger.error(f"更新扫描记录失败 (scan_id={scan_id}): {e}")
            raise
