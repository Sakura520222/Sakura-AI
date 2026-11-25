"""Issue 管理服务"""

import asyncio
import json
import threading
from collections.abc import Callable
from typing import Any

from loguru import logger
from sqlalchemy import and_, delete, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.config import (
    get_dynamic_config,
    get_label_config,
    get_settings,
    get_strategy_config,
)
from backend.core.config_sections import get_section_defaults
from backend.core.github_app import GitHubAppClient
from backend.core.time_service import now_utc
from backend.models.database import (
    IssueAnalysis,
    IssueAnalysisQueue,
    IssueAnalysisStatus,
    PRIssueLink,
)
from backend.services.notification_business import (
    emit_task_event,
    notification_outbox_enabled,
)


def _apply_scope_filter(query, scope_filter):
    """应用用户数据范围过滤"""
    if scope_filter is not None:
        return query.where(scope_filter)
    return query


def _repo_name_candidates(*repo_names: str | None) -> tuple[str, ...]:
    """Return the short/full repository spellings used by Issue records.

    Webhook payloads use the short repository name while older records and
    related tables may use ``owner/repository``.  Keep this compatibility
    local to the Issue lifecycle queries instead of changing the persisted
    representation globally.
    """
    candidates: set[str] = set()
    for value in repo_names:
        if not value:
            continue
        normalized = str(value).strip()
        if not normalized:
            continue
        candidates.add(normalized)
        if "/" in normalized:
            candidates.add(normalized.rsplit("/", 1)[-1])
    return tuple(candidates)


def _issue_analysis_identity(
    repo_owner: str | None,
    repo_name: str | None,
    issue_number: int,
) -> list[Any]:
    """Build an owner-scoped identity for IssueAnalysis lifecycle updates.

    Issue records exist in both the historical short ``repo_name`` spelling
    and the newer ``owner/repo`` spelling.  The owner predicate is mandatory
    here: a short name alone must never allow one owner's Issue to mutate
    another owner's same-named repository.
    """
    owner = str(repo_owner or "").strip()
    name = str(repo_name or "").strip()
    if not owner or not name:
        return []

    short_name = name.rsplit("/", 1)[-1].strip()
    if not short_name:
        return []

    repo_names = _repo_name_candidates(short_name, f"{owner}/{short_name}")
    return [
        IssueAnalysis.repo_name.in_(repo_names),
        IssueAnalysis.repo_owner == owner,
        IssueAnalysis.issue_number == issue_number,
    ]


class IssueService:
    """Issue 管理服务（单例模式）"""

    _instance = None
    _lock = threading.Lock()
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self.github_app = GitHubAppClient()
            self._issue_embedding_service = None
            self.__class__._initialized = True

    @property
    def issue_embedding_service(self):
        """懒加载 IssueEmbeddingService"""
        if self._issue_embedding_service is None:
            from backend.services.issue_embedding_service import (
                IssueEmbeddingService,
            )

            self._issue_embedding_service = IssueEmbeddingService()
        return self._issue_embedding_service

    async def save_analysis_result(
        self,
        analysis_data: dict[str, Any],
        issue_info: dict[str, Any],
        db: AsyncSession,
        *,
        analysis_id: int | None = None,
    ) -> IssueAnalysis | None:
        """保存分析结果到数据库（更新已有的 PENDING 记录，而非创建新记录）

        The final write is conditional on the record still being active.  A
        close webhook can therefore win the race and mark the record
        ``cancelled`` without a stale worker changing it back to
        ``completed``.

        ``analysis_id`` is supplied by the worker that created the row.  It is
        intentionally preferred over an issue/version lookup because concurrent
        analyses for one Issue must never update each other's result.
        """

        # Prefer the immutable task-bound id.  The fallback keeps direct legacy
        # callers working, but remains owner-scoped whenever a webhook supplies
        # the repository owner.
        if analysis_id is not None:
            conditions = [IssueAnalysis.id == analysis_id]
        else:
            repo_names = _repo_name_candidates(
                issue_info.get("repo_name"),
                issue_info.get("repo_full_name"),
                (
                    f"{issue_info.get('repo_owner', '')}/{issue_info.get('repo_name', '')}"
                    if issue_info.get("repo_owner") and issue_info.get("repo_name")
                    else None
                ),
            )
            if not repo_names:
                return None
            conditions = [
                IssueAnalysis.repo_name.in_(repo_names),
                IssueAnalysis.issue_number == issue_info["issue_number"],
            ]
            if issue_info.get("repo_owner"):
                conditions.append(IssueAnalysis.repo_owner == issue_info["repo_owner"])
            if "analysis_version" in issue_info:
                conditions.append(
                    IssueAnalysis.analysis_version == issue_info["analysis_version"]
                )

        conditions.extend(
            [
                IssueAnalysis.status.in_(
                    [
                        IssueAnalysisStatus.PENDING.value,
                        IssueAnalysisStatus.ANALYZING.value,
                    ]
                ),
                or_(
                    IssueAnalysis.issue_state.is_(None),
                    IssueAnalysis.issue_state != "closed",
                ),
            ]
        )
        result = await db.execute(
            select(IssueAnalysis)
            .where(and_(*conditions))
            .order_by(IssueAnalysis.created_at.desc())
            .limit(1)
        )
        record = result.scalar_one_or_none()

        if not record:
            return None

        # Update only while the selected row is still active.  This second
        # conditional boundary is intentional: the close webhook may commit
        # between the select above and this write.
        update_result = await db.execute(
            update(IssueAnalysis)
            .where(
                and_(
                    IssueAnalysis.id == record.id,
                    (
                        IssueAnalysis.repo_owner == issue_info["repo_owner"]
                        if issue_info.get("repo_owner")
                        else True
                    ),
                    IssueAnalysis.status.in_(
                        [
                            IssueAnalysisStatus.PENDING.value,
                            IssueAnalysisStatus.ANALYZING.value,
                        ]
                    ),
                    or_(
                        IssueAnalysis.issue_state.is_(None),
                        IssueAnalysis.issue_state != "closed",
                    ),
                )
            )
            .values(
                category=analysis_data.get("category"),
                priority=analysis_data.get("priority"),
                summary=analysis_data.get("summary"),
                feasibility=analysis_data.get("feasibility"),
                suggested_title=analysis_data.get("suggested_title"),
                suggested_assignees=json.dumps(
                    analysis_data.get("suggested_assignees", []), ensure_ascii=False
                ),
                suggested_labels=json.dumps(
                    analysis_data.get("suggested_labels", []), ensure_ascii=False
                ),
                suggested_milestone=analysis_data.get("suggested_milestone"),
                duplicate_of=analysis_data.get("duplicate_of"),
                issue_relations=(
                    json.dumps(analysis_data["issue_relations"], ensure_ascii=False)
                    if analysis_data.get("issue_relations") is not None
                    else None
                ),
                related_prs=json.dumps(
                    analysis_data.get("related_prs", []), ensure_ascii=False
                ),
                analysis_detail=json.dumps(analysis_data, ensure_ascii=False),
                status=IssueAnalysisStatus.COMPLETED.value,
                prompt_tokens=analysis_data.get("prompt_tokens", 0),
                completion_tokens=analysis_data.get("completion_tokens", 0),
                estimated_cost=analysis_data.get("estimated_cost", 0),
                completed_at=now_utc(),
            )
        )

        if getattr(update_result, "rowcount", None) != 0:
            # The conditional write holds the row lock until this transaction
            # commits. Read the persisted result metadata for the event snapshot.
            await emit_task_event(db, "issue", record, "completed", refresh=True)
        await db.commit()
        if getattr(update_result, "rowcount", None) == 0:
            # The row was cancelled/closed by another transaction after the
            # lookup.  Treat that as a normal stale-worker outcome.
            return None

        await db.refresh(record)
        return record

    async def get_analysis(
        self, repo_name: str, issue_number: int, db: AsyncSession
    ) -> IssueAnalysis | None:
        """获取 Issue 的最新分析记录"""
        repo_names = _repo_name_candidates(repo_name)
        result = await db.execute(
            select(IssueAnalysis)
            .where(
                and_(
                    IssueAnalysis.repo_name.in_(repo_names),
                    IssueAnalysis.issue_number == issue_number,
                    IssueAnalysis.status != "archived",
                )
            )
            .order_by(desc(IssueAnalysis.analysis_version))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_analysis_history(
        self, repo_name: str, issue_number: int, db: AsyncSession
    ) -> list[IssueAnalysis]:
        """获取 Issue 的所有分析版本历史"""
        repo_names = _repo_name_candidates(repo_name)
        result = await db.execute(
            select(IssueAnalysis)
            .where(
                and_(
                    IssueAnalysis.repo_name.in_(repo_names),
                    IssueAnalysis.issue_number == issue_number,
                )
            )
            .order_by(desc(IssueAnalysis.analysis_version))
        )
        return list(result.scalars().all())

    async def get_analyses(
        self,
        db: AsyncSession,
        repo_name: str | None = None,
        category: str | None = None,
        priority: str | None = None,
        status: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> tuple[list[IssueAnalysis], int]:
        """获取分析记录列表（带分页和过滤）"""
        query = select(IssueAnalysis)
        count_query = select(func.count(IssueAnalysis.id))

        if repo_name:
            repo_names = _repo_name_candidates(repo_name)
            query = query.where(IssueAnalysis.repo_name.in_(repo_names))
            count_query = count_query.where(IssueAnalysis.repo_name.in_(repo_names))
        if category:
            query = query.where(IssueAnalysis.category == category)
            count_query = count_query.where(IssueAnalysis.category == category)
        if priority:
            query = query.where(IssueAnalysis.priority == priority)
            count_query = count_query.where(IssueAnalysis.priority == priority)
        if status:
            query = query.where(IssueAnalysis.status == status)
            count_query = count_query.where(IssueAnalysis.status == status)

        total_result = await db.execute(count_query)
        total = total_result.scalar() or 0

        query = query.order_by(desc(IssueAnalysis.created_at))
        query = query.offset((page - 1) * per_page).limit(per_page)
        result = await db.execute(query)
        items = result.scalars().all()

        return list(items), total

    async def mark_issue_closed(
        self,
        repo_owner: str,
        repo_name: str,
        issue_number: int,
        db: AsyncSession,
    ) -> dict[str, int]:
        """Persist a GitHub Issue close without reviving completed results.

        Active analysis rows are transitioned to ``cancelled``.  Completed
        rows retain their terminal analysis status, while every matching row
        receives the GitHub lifecycle state ``closed``.  The two updates run
        in one transaction so a result save cannot observe a half-applied
        close.
        """
        identity = _issue_analysis_identity(repo_owner, repo_name, issue_number)
        if not identity:
            return {"cancelled": 0, "state_updated": 0}

        active_conditions = [*identity, IssueAnalysis.status.in_(
            [IssueAnalysisStatus.PENDING.value, IssueAnalysisStatus.ANALYZING.value]
        )]
        cancelled_records = []
        outbox = notification_outbox_enabled(db)
        returning = outbox and db.get_bind().dialect.update_returning
        if outbox and not returning:
            # MySQL lacks UPDATE RETURNING. Lock the active snapshot so each
            # event describes a transition performed by this transaction.
            cancelled_records = (await db.execute(select(IssueAnalysis).where(
                and_(*active_conditions)
            ).with_for_update())).scalars().all()
        cancel_statement = (
            update(IssueAnalysis)
            .where(and_(*active_conditions))
            .values(
                status=IssueAnalysisStatus.CANCELLED.value,
                issue_state="closed",
            )
        )
        if returning:
            # RETURNING describes the rows actually transitioned, including
            # tasks inserted after an earlier lifecycle read on PostgreSQL.
            cancelled_result = await db.execute(cancel_statement.returning(IssueAnalysis))
            cancelled_records = cancelled_result.scalars().all()
            cancelled_count = len(cancelled_records)
        else:
            cancelled_result = await db.execute(cancel_statement)
            cancelled_count = int(getattr(cancelled_result, "rowcount", 0) or 0)
        state_result = await db.execute(
            update(IssueAnalysis).where(and_(*identity)).values(issue_state="closed")
        )
        for record in cancelled_records:
            await emit_task_event(db, "issue", record, "cancelled")
        await db.commit()

        return {
            "cancelled": cancelled_count,
            "state_updated": int(getattr(state_result, "rowcount", 0) or 0),
        }

    async def mark_issue_reopened(
        self,
        repo_owner: str,
        repo_name: str,
        issue_number: int,
        db: AsyncSession,
    ) -> dict[str, int]:
        """Restore the GitHub lifecycle state for one owner's Issue.

        ``IssueAnalysis.status`` represents the analysis outcome and is left
        untouched.  Only the independent GitHub lifecycle field is restored,
        and both short and full repository spellings are matched under the
        supplied owner.
        """
        identity = _issue_analysis_identity(repo_owner, repo_name, issue_number)
        if not identity:
            return {"state_updated": 0}

        state_result = await db.execute(
            update(IssueAnalysis).where(and_(*identity)).values(issue_state="open")
        )
        await db.commit()

        return {
            "state_updated": int(getattr(state_result, "rowcount", 0) or 0),
        }

    async def post_analysis_comment(
        self,
        repo_owner: str,
        repo_name: str,
        issue_number: int,
        analysis: IssueAnalysis,
        db: AsyncSession,
    ) -> bool:
        """发布分析评论到 Issue"""
        body = self.build_analysis_comment(analysis)
        if not body:
            return False

        success = await asyncio.to_thread(
            self.github_app.create_issue_comment,
            repo_owner,
            repo_name,
            issue_number,
            body,
        )

        if success:
            analysis.comment_posted = 1
            comment_url = success.get("html_url") if isinstance(success, dict) else None
            if isinstance(comment_url, str) and comment_url:
                analysis.comment_url = comment_url
            await db.commit()

        return bool(success)

    async def record_analysis_github_effects(
        self,
        db: AsyncSession,
        analysis_id: int,
        *,
        comment_posted: bool = False,
        comment_url: str | None = None,
        applied_label_names: list[str] | None = None,
    ) -> bool:
        """Project confirmed GitHub writes onto the completed analysis that issued them."""
        values: dict[str, int | str] = {}
        if comment_posted:
            values["comment_posted"] = 1
            if comment_url:
                values["comment_url"] = comment_url
        if applied_label_names:
            values["labels_applied"] = 1
            values["applied_label_names"] = json.dumps(
                applied_label_names, ensure_ascii=False
            )
        if not values:
            return False
        result = await db.execute(
            update(IssueAnalysis)
            .where(
                IssueAnalysis.id == analysis_id,
                IssueAnalysis.status == IssueAnalysisStatus.COMPLETED.value,
            )
            .values(**values)
        )
        await db.commit()
        return result.rowcount == 1

    def build_analysis_comment(self, analysis: IssueAnalysis) -> str | None:
        """Render the Issue comment body without performing an external write."""
        config = get_strategy_config().get_issue_analysis_config()
        # 根据 output_language 选择模板 / Select template based on output_language
        is_english = get_settings().output_language == "en"
        if is_english:
            template = config.get("comment_template_en", "")
            if not template:
                template = config.get("comment_template", "")
        else:
            template = config.get("comment_template", "")

        if not template:
            return None

        labels = []
        try:
            labels_data = (
                json.loads(analysis.suggested_labels)
                if analysis.suggested_labels
                else []
            )
            labels = [
                f"`{label['name'].strip()}`"
                for label in labels_data[:5]
                if isinstance(label, dict)
                and isinstance(label.get("name"), str)
                and label["name"].strip()
            ]
        except json.JSONDecodeError, TypeError:
            pass

        assignees = []
        try:
            assignees_data = (
                json.loads(analysis.suggested_assignees)
                if analysis.suggested_assignees
                else []
            )
            assignees = [
                f"@{a['username'].strip()}"
                for a in assignees_data[:3]
                if isinstance(a, dict)
                and isinstance(a.get("username"), str)
                and a["username"].strip()
            ]
        except json.JSONDecodeError, TypeError:
            pass

        if is_english:
            no_feasibility = "No assessment"
            no_summary = "No summary"
            no_suggestion = "No suggestions"
            duplicate_hint = "\n⚠️ Verified open duplicate of #{}\n"
            related_prs_label = "Related PRs"
            suggested_title_label = "Suggested title"
        else:
            no_feasibility = "暂无评估"
            no_summary = "暂无摘要"
            no_suggestion = "无建议"
            duplicate_hint = "\n⚠️ 已验证与开放 Issue #{} 重复\n"
            related_prs_label = "相关 PR"
            suggested_title_label = "建议标题"

        related_info = ""
        if analysis.duplicate_of:
            related_info += duplicate_hint.format(analysis.duplicate_of)
        relation_section = ""
        try:
            from backend.webui.i18n import i18n

            raw = getattr(analysis, "issue_relations", None)
            relations = json.loads(raw) if raw else {}
            if isinstance(relations, dict):
                language = "en" if is_english else "zh-CN"
                entries = (
                    [relations["primary"]] if relations.get("primary") else []
                ) + relations.get("related", [])
                if entries:
                    relation_section = (
                        "\n### " + i18n.t("issue.relations", lang=language) + "\n"
                    )
                    for relation in entries:
                        label = i18n.t(
                            "issue.relation_" + relation["relation"], lang=language
                        )
                        relation_section += f"- **{label} #{relation['number']}**: {relation['reason']}\n"
                    related_info += relation_section
        except json.JSONDecodeError, TypeError, KeyError:
            pass
        try:
            prs = json.loads(analysis.related_prs) if analysis.related_prs else []
            if prs:
                related_info += f"\n🔗 {related_prs_label}: {', '.join('#' + str(p.get('number', '')) for p in prs[:5])}\n"
        except json.JSONDecodeError, TypeError:
            pass

        suggested_title_section = ""
        if analysis.suggested_title:
            suggested_title_section = (
                f"\n- **{suggested_title_label}**: `{analysis.suggested_title}`"
            )

        values = {
            "category": analysis.category or "unknown",
            "priority": analysis.priority or "unknown",
            "feasibility": analysis.feasibility or no_feasibility,
            "summary": analysis.summary or no_summary,
            "labels": ", ".join(labels) if labels else no_suggestion,
            "assignees": ", ".join(assignees) if assignees else no_suggestion,
            "related_info": related_info,
            "suggested_title_section": suggested_title_section,
        }
        defaults = get_section_defaults("strategy.issue_analysis")
        if template in (defaults["comment_template"], defaults["comment_template_en"]):
            # Conditional layout belongs to the built-in templates. Historical
            # custom templates keep their exact formatting and fallback values.
            values.update(
                summary=(analysis.summary or "").strip(),
                feasibility=(analysis.feasibility or "").strip()
                or ("Unable to assess yet" if is_english else "暂无法评估"),
                labels=", ".join(labels),
                assignees=", ".join(assignees),
                related_info=related_info.strip(),
                suggested_title_section=suggested_title_section.strip()
                if (analysis.suggested_title or "").strip()
                else "",
            )
            empty_fields = {name for name, value in values.items() if not value}
            lines = []
            for line in template.splitlines():
                if any("{" + name + "}" in line for name in empty_fields):
                    continue
                if not line.strip() and lines and not lines[-1].strip():
                    continue
                lines.append(line)
            # Normalize only the layout before substitution: code fences and
            # intentional whitespace inside the analysis must remain intact.
            template = "\n".join(lines)

        rendered = template.format(**values)
        if "{related_info}" not in template:
            rendered += relation_section
        return rendered

    async def apply_suggested_labels(
        self,
        repo_owner: str,
        repo_name: str,
        issue_number: int,
        suggested_labels: list,
        db: AsyncSession,
        *,
        cancellation_checkpoint: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """应用建议标签到 Issue（集成 LabelService，支持自动创建和置信度过滤）

        Args:
            repo_owner: 仓库所有者
            repo_name: 仓库名称
            issue_number: Issue 编号
            suggested_labels: AI 建议的标签列表 [{"name": str, "confidence": float, "reason": str}]
            db: 数据库会话

        Returns:
            应用结果字典
        """
        result = {"applied": [], "suggested": [], "created": [], "failed": []}

        def checkpoint() -> None:
            if cancellation_checkpoint is not None:
                cancellation_checkpoint()

        if not suggested_labels:
            return result

        # PR 与 Issue 标签统一读取推荐设置（label.recommendation 节）。
        recommendation = get_label_config().get_recommendation_settings()
        if not recommendation.get("enabled", True):
            logger.info(f"Issue #{issue_number} 标签推荐已禁用，跳过应用")
            return result

        threshold = recommendation.get("confidence_threshold", 0.7)
        auto_create = recommendation.get("auto_create", True)

        # 使用 LabelService 获取仓库现有标签（带缓存）
        from backend.services.label_service import label_service

        existing_labels = await label_service.get_repo_labels(repo_owner, repo_name)
        existing_labels_lower = {k.lower(): k for k in existing_labels}
        # A read-only label fetch may complete after cancellation was
        # requested.  Re-check before entering the mutation loop.
        checkpoint()

        for label in suggested_labels:
            label_name = label.get("name", "")
            confidence = label.get("confidence", 0)

            if not label_name:
                continue

            # 大小写不敏感匹配
            matched_name = existing_labels_lower.get(label_name.lower())

            if not matched_name:
                if not auto_create:
                    result["failed"].append(label_name)
                    logger.info(
                        f"Issue #{issue_number} 自动创建标签已禁用，跳过不存在的标签: "
                        f"{label_name}"
                    )
                    continue

                # 标签不存在：使用 LabelService 默认标签信息自动创建
                default_info = label_service.DEFAULT_LABELS.get(
                    label_name, {"color": "0366d6", "description": ""}
                )
                # ``to_thread`` cannot be cancelled once GitHub has received
                # the request.  Check immediately before each mutation so a
                # later suggested label is never started after cancellation.
                checkpoint()
                success = await asyncio.to_thread(
                    self.github_app.create_label,
                    repo_owner,
                    repo_name,
                    label_name,
                    default_info["color"],
                    default_info["description"],
                )
                if success:
                    result["created"].append(label_name)
                    logger.info(f"Issue #{issue_number} 自动创建标签: {label_name}")
                else:
                    result["failed"].append(label_name)
                    logger.warning(f"Issue #{issue_number} 创建标签失败: {label_name}")
                    continue
            else:
                label_name = matched_name

            # 根据置信度决定是否自动应用
            if confidence >= threshold:
                # Creation above and applying the label are independent
                # mutations; cancellation must be checked between them too.
                checkpoint()
                success = await asyncio.to_thread(
                    self.github_app.add_labels_to_issue,
                    repo_owner,
                    repo_name,
                    issue_number,
                    [label_name],
                )
                if success:
                    result["applied"].append(
                        {
                            "name": label_name,
                            "confidence": confidence,
                            "reason": label.get("reason", ""),
                        }
                    )
                else:
                    result["failed"].append(label_name)
                    logger.warning(f"Issue #{issue_number} 应用标签失败: {label_name}")
            else:
                result["suggested"].append(
                    {
                        "name": label_name,
                        "confidence": confidence,
                        "reason": label.get("reason", ""),
                    }
                )

        return result

    async def apply_suggested_assignees(
        self,
        repo_owner: str,
        repo_name: str,
        issue_number: int,
        suggested_assignees: list[dict[str, Any]],
        *,
        cancellation_checkpoint: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """应用建议指派人到 Issue（支持置信度过滤）

        Args:
            suggested_assignees: AI 建议的指派人列表
                [{"username": str, "confidence": float, "reason": str}]

        Returns:
            {"applied": [], "suggested": [], "failed": []}
        """

        def checkpoint() -> None:
            if cancellation_checkpoint is not None:
                cancellation_checkpoint()

        threshold = await get_dynamic_config("issue_assignee_confidence_threshold")
        max_assign = await get_dynamic_config("issue_auto_assign_max")
        result: dict[str, Any] = {"applied": [], "suggested": [], "failed": []}

        if not suggested_assignees:
            return result

        # 获取仓库协作者列表，验证 username 有效性
        collaborators = await asyncio.to_thread(
            self.github_app.get_repo_collaborators, repo_owner, repo_name
        )
        # Collaborator discovery is read-only; after it returns, do not begin
        # an assignment mutation if the lifecycle cancellation arrived while
        # the lookup was in flight.
        checkpoint()
        if not collaborators:
            logger.warning(
                f"Issue #{issue_number} 协作者列表为空，可能是权限不足，自动指派将降级为仅建议"
            )
        collaborators_lower = {c.lower(): c for c in collaborators}

        processed: set[str] = set()

        for assignee in suggested_assignees:
            username = assignee.get("username", "")
            confidence = float(assignee.get("confidence", 0))

            if not username:
                continue

            username_lower = username.lower()
            if username_lower in processed:
                continue

            # 验证是否为仓库协作者（大小写不敏感匹配）
            matched_username = collaborators_lower.get(username_lower)
            if not matched_username:
                result["suggested"].append(
                    {
                        "username": username,
                        "confidence": confidence,
                        "reason": assignee.get("reason", "") + " (非仓库协作者)",
                    }
                )
                logger.debug(
                    f"Issue #{issue_number} 指派人 {username} 非仓库协作者，跳过"
                )
                continue

            processed.add(username_lower)

            # 根据置信度决定是否自动指派
            if confidence >= threshold and len(result["applied"]) < max_assign:
                # Check immediately before every add_assignees mutation in the
                # loop, including after any previous mutation has completed.
                checkpoint()
                success = await asyncio.to_thread(
                    self.github_app.add_assignees_to_issue,
                    repo_owner,
                    repo_name,
                    issue_number,
                    [matched_username],
                )
                if success:
                    result["applied"].append(
                        {
                            "username": matched_username,
                            "confidence": confidence,
                            "reason": assignee.get("reason", ""),
                        }
                    )
                else:
                    result["failed"].append(
                        {
                            "username": matched_username,
                            "confidence": confidence,
                            "reason": assignee.get("reason", ""),
                        }
                    )
                    logger.warning(
                        f"Issue #{issue_number} 指派 {matched_username} 失败"
                    )
            else:
                reason = assignee.get("reason", "")
                if len(result["applied"]) >= max_assign:
                    reason += " (已达最大指派数量)"
                elif confidence < threshold:
                    reason += " (置信度不足)"
                result["suggested"].append(
                    {
                        "username": matched_username,
                        "confidence": confidence,
                        "reason": reason,
                    }
                )

        return result

    async def detect_duplicates(
        self,
        repo_owner: str,
        repo_name: str,
        title: str,
        body: str,
        current_issue_number: int,
    ) -> list[dict[str, Any]]:
        """Return only a verified open duplicate for an existing Issue.

        A positive Issue number is required for source hydration and revalidation;
        missing or invalid identity is a caller error, not a negative decision.
        """
        if type(current_issue_number) is not int or current_issue_number <= 0:
            raise ValueError("current_issue_number must be a positive integer")

        from backend.services.issues.candidate_retriever import IssueCandidateRetriever
        from backend.services.issues.relation_analyzer import IssueRelationAnalyzer

        result = await IssueRelationAnalyzer(
            retriever=IssueCandidateRetriever(self.issue_embedding_service)
        ).analyze(
            repo_owner,
            repo_name,
            {
                "issue_number": current_issue_number,
                "title": title,
                "body": body or "",
                "state": "open",
            },
        )
        if result.duplicate_of is None:
            return []
        return [{**result.primary, "issue_number": result.duplicate_of}]

    async def find_related_prs(
        self,
        repo_owner: str,
        repo_name: str,
        issue_number: int,
    ) -> list[dict[str, Any]]:
        """查找与 Issue 相关的 PRs"""
        query = f"fixes #{issue_number}"
        results = await asyncio.to_thread(
            self.github_app.search_issues,
            repo_owner,
            repo_name,
            query,
            "open",
            10,
            search_type="pr",
        )
        prs = []
        for item in results:
            prs.append(
                {
                    "number": item.number,
                    "title": item.title,
                    "state": item.state,
                }
            )
        return prs

    async def get_issue_stats(
        self, db: AsyncSession, scope_filter=None
    ) -> dict[str, Any]:
        """获取 Issue 统计数据

        Args:
            db: 数据库会话
            scope_filter: 可选的用户数据范围过滤条件
        """

        total_result = await db.execute(
            _apply_scope_filter(select(func.count(IssueAnalysis.id)), scope_filter)
        )
        total = total_result.scalar() or 0

        total_cost_result = await db.execute(
            _apply_scope_filter(
                select(func.coalesce(func.sum(IssueAnalysis.estimated_cost), 0)),
                scope_filter,
            )
        )
        total_cost = total_cost_result.scalar() or 0

        total_prompt_result = await db.execute(
            _apply_scope_filter(
                select(func.coalesce(func.sum(IssueAnalysis.prompt_tokens), 0)),
                scope_filter,
            )
        )
        total_prompt_tokens = total_prompt_result.scalar() or 0

        total_completion_result = await db.execute(
            _apply_scope_filter(
                select(func.coalesce(func.sum(IssueAnalysis.completion_tokens), 0)),
                scope_filter,
            )
        )
        total_completion_tokens = total_completion_result.scalar() or 0

        category_stats = {}
        for cat in [
            "bug",
            "feature",
            "question",
            "documentation",
            "enhancement",
            "performance",
            "security",
            "refactor",
            "other",
        ]:
            result = await db.execute(
                _apply_scope_filter(
                    select(func.count(IssueAnalysis.id)).where(
                        IssueAnalysis.category == cat
                    ),
                    scope_filter,
                )
            )
            category_stats[cat] = result.scalar() or 0

        priority_stats = {}
        for pri in ["critical", "high", "medium", "low"]:
            result = await db.execute(
                _apply_scope_filter(
                    select(func.count(IssueAnalysis.id)).where(
                        IssueAnalysis.priority == pri
                    ),
                    scope_filter,
                )
            )
            priority_stats[pri] = result.scalar() or 0

        return {
            "total": total,
            "total_cost": total_cost,
            "total_prompt_tokens": total_prompt_tokens,
            "total_completion_tokens": total_completion_tokens,
            "by_category": category_stats,
            "by_priority": priority_stats,
        }

    @staticmethod
    async def _safe_db_delete(
        db: AsyncSession,
        model,
        filters: list,
        label: str,
    ) -> int:
        """安全执行 DELETE 操作，失败时仅记录 warning 不抛出异常

        幂等: 是 — 对不存在的记录 DELETE 返回 0 行受影响。
        使用 savepoint (begin_nested) 隔离每次删除，失败时仅回滚当前 savepoint，
        不影响前序已成功的操作。

        Args:
            db: 数据库会话
            model: SQLAlchemy 模型类
            filters: WHERE 条件列表
            label: 操作描述（用于日志）

        Returns:
            受影响的行数；异常时返回 -1（用于区分"不存在"和"执行失败"）
        """
        try:
            async with db.begin_nested():  # savepoint: 失败时仅回滚当前操作
                db_result = await db.execute(delete(model).where(and_(*filters)))
                return db_result.rowcount
        except Exception as e:
            logger.warning(f"删除 {label} 记录失败: {e}")
            return -1

    async def delete_issue_data(
        self,
        repo_owner: str,
        repo_name: str,
        issue_number: int,
        db: AsyncSession,
    ) -> dict[str, Any]:
        """删除 Issue 相关的所有数据库记录和向量索引

        当 GitHub Issue 被删除时调用，清理:
        - ChromaDB 向量索引
        - IssueAnalysis 分析记录
        - PRIssueLink 关联记录
        - IssueAnalysisQueue 排队记录

        幂等: 是 — 重复调用结果相同，删除不存在的记录返回 0 行受影响。
        使用 savepoint 隔离每次 DB 删除，单步失败不影响前序已成功的步骤。

        Args:
            repo_owner: 仓库所有者
            repo_name: 仓库名称
            issue_number: Issue 编号
            db: 数据库会话

        Returns:
            清理结果字典
        """
        result = {
            "vector_deleted": False,
            "analysis_deleted": 0,
            "links_deleted": 0,
            "queue_deleted": 0,
        }

        # Full repo name for DB queries / 数据库查询用的完整仓库名
        full_repo_name = f"{repo_owner}/{repo_name}"
        repo_names = _repo_name_candidates(full_repo_name, repo_name)
        issue_label = f"{full_repo_name}#{issue_number}"

        # 1. Remove from ChromaDB vector index / 从 ChromaDB 向量索引中删除
        try:
            result["vector_deleted"] = await self.issue_embedding_service.remove_issue(
                repo_owner, repo_name, issue_number
            )
        except Exception as e:
            logger.warning(f"删除 issue 向量失败 {issue_label}: {e}")

        # 2-4. Delete DB records / 删除数据库记录
        db_filters = [
            (
                IssueAnalysis,
                [
                    IssueAnalysis.repo_name.in_(repo_names),
                    IssueAnalysis.repo_owner == repo_owner,
                    IssueAnalysis.issue_number == issue_number,
                ],
                "IssueAnalysis",
            ),
            (
                PRIssueLink,
                [
                    # These legacy tables have no owner column; only the full
                    # owner/name spelling is safe for destructive cleanup.
                    PRIssueLink.repo_name == full_repo_name,
                    PRIssueLink.issue_number == issue_number,
                ],
                "PRIssueLink",
            ),
            (
                IssueAnalysisQueue,
                [
                    # See PRIssueLink above: never delete another owner's
                    # short-name queue row.
                    IssueAnalysisQueue.repo_name == full_repo_name,
                    IssueAnalysisQueue.issue_number == issue_number,
                ],
                "IssueAnalysisQueue",
            ),
        ]
        result_keys = ["analysis_deleted", "links_deleted", "queue_deleted"]

        for (model, filters, label), key in zip(db_filters, result_keys):
            # 每次删除使用 savepoint 隔离，单步失败仅回滚当前 savepoint，
            # 前序已成功的删除不受影响，最终 commit 会提交所有成功的操作。
            result[key] = await self._safe_db_delete(db, model, filters, label)

        await db.commit()

        # Check partial failure for observability / 检查部分失败以便排查
        db_errors = [k for k, v in result.items() if isinstance(v, int) and v < 0]
        if result["vector_deleted"] and db_errors:
            logger.warning(
                f"向量索引已删除但数据库清理部分失败 {issue_label}: {result}"
            )

        logger.info(f"已清理已删除 Issue 数据 {issue_label}: {result}")
        return result


# 全局单例
issue_service = IssueService()
