"""Persistent queue for PR review incremental synchronize events."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

from loguru import logger
from sqlalchemy import desc, select, update

from backend.core.config import get_dynamic_config
from backend.core.time_service import now_utc
from backend.models import database as db_module
from backend.models.activity_observability_models import (
    ActivityInvocationWorkUnit,
    ActivityObservabilitySession,
    ActivityResourceIdentity,
    ActivityThread,
    ActivityThreadLease,
)
from backend.models.database import PRReview, PRReviewIncrementalQueue, PRStatus
from backend.services.activity_observability.integration_service import (
    ActivityIntegrationService,
    AdmissionError,
)
from backend.services.activity_observability.service import ActivityObservabilityService
from backend.services.billing_context import context_for_payload
from backend.services.pr_diff_scope import PRDiffScope, load_pr_diff_scope

PENDING_QUEUE_STATES = ("pending", "dispatching", "running")


@dataclass
class PreparedIncrementalMessage:
    message: dict[str, Any]
    queue_ids: list[int]
    head_sha: str | None = None
    observability_session_id: int | None = None
    observability_trigger_ids: list[int] | None = None
    diff_scope: PRDiffScope | None = None


class PRReviewIncrementalQueueService:
    """Manage synchronize events that arrive while a PR review is active."""

    def __init__(
        self,
        task_active_checker: Callable[[str], bool] | None = None,
    ) -> None:
        """Create a queue service with an optional process-local activity probe.

        The webhook path normally uses the live ``ReviewWorker`` registry via a
        lazy lookup.  Tests and embedders may inject a read-only checker.  A
        missing registry defers to the persisted Activity lease.
        """
        self._task_active_checker = task_active_checker

    @staticmethod
    def _repo_full_name(pr_info: dict[str, Any]) -> str:
        repo_full_name = pr_info.get("repo_full_name")
        if repo_full_name:
            return str(repo_full_name)
        return f"{pr_info.get('repo_owner', '')}/{pr_info.get('repo_name', '')}"

    @staticmethod
    def _head_sha(pr_info: dict[str, Any]) -> str | None:
        head_sha = pr_info.get("head_sha") or pr_info.get("after")
        return str(head_sha) if head_sha else None

    @classmethod
    def _task_key(cls, pr_info: dict[str, Any]) -> str:
        return f"{cls._repo_full_name(pr_info)}#{pr_info.get('pr_number')}"

    def _is_task_active(self, task_key: str) -> bool:
        """Read the process-local worker registry without creating a worker."""
        if self._task_active_checker is not None:
            try:
                return bool(self._task_active_checker(task_key))
            except Exception as exc:
                logger.debug("PR 增量活动任务检查失败，检查持久租约: {}", exc)
                return False

        try:
            # Avoid importing/constructing ReviewWorker at module import time;
            # review_worker imports this service during task execution.
            from backend.workers import review_worker

            worker = getattr(review_worker, "_worker_instance", None)
            return bool(worker and worker.is_task_active(task_key))
        except Exception as exc:
            logger.debug("PR 增量活动任务注册不可用，检查持久租约: {}", exc)
            return False

    @staticmethod
    async def _has_live_review_lease(pr_info: dict[str, Any]) -> bool:
        """Only a renewed, resource-scoped Activity lease proves remote liveness."""
        try:
            identity = ActivityIntegrationService().normalize_resource(
                pr_info, resource_type="pr"
            )
        except AdmissionError:
            return False

        statement = (
            select(ActivityThreadLease.id)
            .join(ActivityThread, ActivityThread.id == ActivityThreadLease.thread_id)
            .join(
                ActivityObservabilitySession,
                ActivityObservabilitySession.id == ActivityThread.session_id,
            )
            .join(
                ActivityResourceIdentity,
                ActivityResourceIdentity.id
                == ActivityObservabilitySession.resource_identity_id,
            )
            .join(
                ActivityInvocationWorkUnit,
                ActivityInvocationWorkUnit.id == ActivityThreadLease.owner_work_unit_id,
            )
            .where(
                ActivityResourceIdentity.source_system_instance
                == identity.source_system_instance,
                ActivityResourceIdentity.repository_external_id
                == identity.repository_external_id,
                ActivityResourceIdentity.resource_type == "pr",
                ActivityResourceIdentity.resource_number == str(identity.number),
                ActivityInvocationWorkUnit.is_primary.is_(True),
                ActivityInvocationWorkUnit.status.in_(("queued", "running")),
                ActivityThreadLease.expires_at > now_utc(),
            )
            .limit(1)
        )
        async with db_module.async_session() as db:
            return (await db.scalar(statement)) is not None

    async def find_active_review(self, pr_info: dict[str, Any]) -> PRReview | None:
        """Find the latest pending/reviewing DB review for this PR."""
        repo_owner = pr_info.get("repo_owner")
        repo_name = pr_info.get("repo_name")
        pr_id = pr_info.get("pr_id")
        if not repo_owner or not repo_name or pr_id is None:
            return None

        async with db_module.async_session() as db:
            result = await db.execute(
                select(PRReview)
                .where(
                    PRReview.repo_owner == repo_owner,
                    PRReview.repo_name == repo_name,
                    PRReview.pr_id == pr_id,
                    PRReview.status.in_(
                        [PRStatus.PENDING.value, PRStatus.REVIEWING.value]
                    ),
                )
                .order_by(desc(PRReview.created_at), desc(PRReview.id))
            )
            return result.scalars().first()

    async def enqueue_from_webhook(
        self,
        pr_info: dict[str, Any],
        delivery_id: str | None = None,
    ) -> PRReviewIncrementalQueue | None:
        """Persist a synchronize event when an active review exists."""
        active_review = await self.find_active_review(pr_info)
        if active_review is None:
            return None

        # A crashed review row can remain PENDING/REVIEWING after its
        # owner disappeared. Use worker liveness, never the row's age.
        task_key = self._task_key(pr_info)
        if not self._is_task_active(task_key) and not await self._has_live_review_lease(
            pr_info
        ):
            logger.info(
                "PR 增量审查没有活动所有者 (review_id={}): {}",
                active_review.id,
                task_key,
            )
            return None

        head_sha = self._head_sha(pr_info)
        if not head_sha:
            logger.warning(
                "无法入队 PR 增量：缺少 head_sha repo={} pr={}",
                self._repo_full_name(pr_info),
                pr_info.get("pr_number"),
            )
            return None

        repo_full_name = self._repo_full_name(pr_info)
        pr_number = int(pr_info["pr_number"])
        observability_session_id = None
        observability_trigger_id = None
        if (
            pr_info.get("repository_external_id")
            and pr_info.get("source_system_instance")
            and delivery_id
        ):
            try:
                admission = await ActivityIntegrationService().admit_synchronize(
                    pr_info,
                    delivery_id=delivery_id,
                    base_sha=pr_info.get("before") or pr_info.get("base_sha"),
                    head_sha=head_sha,
                )
                observability_session_id = admission.session_id
                observability_trigger_id = admission.trigger_id
            except Exception as exc:
                logger.warning("PR 增量 observability admission skipped: {}", exc)
        async with db_module.async_session() as db:
            if delivery_id:
                existing_result = await db.execute(
                    select(PRReviewIncrementalQueue).where(
                        PRReviewIncrementalQueue.delivery_id == delivery_id
                    )
                )
                existing = existing_result.scalars().first()
                if existing:
                    return existing

            existing_result = await db.execute(
                select(PRReviewIncrementalQueue).where(
                    PRReviewIncrementalQueue.repo_full_name == repo_full_name,
                    PRReviewIncrementalQueue.pr_number == pr_number,
                    PRReviewIncrementalQueue.head_sha == head_sha,
                    PRReviewIncrementalQueue.status.in_(PENDING_QUEUE_STATES),
                )
            )
            existing = existing_result.scalars().first()
            # A new delivery already owns its own admission/reservation. Sharing
            # just a commit SHA must not silently discard that execution.
            if existing and (
                not isinstance(pr_info.get("billing_context"), dict)
                or (existing.billing_context or {}).get("operation_id")
                == pr_info["billing_context"].get("operation_id")
            ):
                return existing

            item = PRReviewIncrementalQueue(
                repo_owner=str(pr_info["repo_owner"]),
                repo_name=str(pr_info["repo_name"]),
                repo_full_name=repo_full_name,
                pr_number=pr_number,
                base_sha=pr_info.get("before") or pr_info.get("base_sha"),
                head_sha=head_sha,
                delivery_id=delivery_id,
                billing_context=context_for_payload(
                    {**pr_info, "delivery_id": delivery_id}, "pr_review"
                ).to_payload(),
                observability_session_id=observability_session_id,
                observability_trigger_id=observability_trigger_id,
                status="pending",
                active_review_id=active_review.id,
            )
            db.add(item)
            await db.commit()
            await db.refresh(item)
            logger.info(
                "PR 增量已入队: {}#{} {} -> {} active_review_id={}",
                repo_full_name,
                pr_number,
                item.base_sha,
                item.head_sha,
                active_review.id,
            )
            return item

    async def find_by_delivery_id(
        self, delivery_id: str | None
    ) -> PRReviewIncrementalQueue | None:
        """按 delivery_id 查找已入队的增量（用于配额扣费前去重）。

        GitHub 会重试 webhook 投递；同一 delivery_id 若已入队（任意状态），
        重试不应再次扣费或重复入队。
        """
        if not delivery_id:
            return None
        async with db_module.async_session() as db:
            result = await db.execute(
                select(PRReviewIncrementalQueue).where(
                    PRReviewIncrementalQueue.delivery_id == delivery_id
                )
            )
            return result.scalars().first()

    async def consume_pending_for_review(
        self,
        *,
        pr_info: dict[str, Any],
        review_id: int,
        session_id: int,
        repo: Any,
        consumed_message_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Merge pending increments into one user message and mark them consumed."""
        prepared = await self.prepare_pending_for_review(
            pr_info=pr_info,
            repo=repo,
        )
        if prepared is None:
            return None

        await self.mark_consumed(
            prepared.queue_ids,
            review_id=review_id,
            session_id=session_id,
            consumed_message_id=consumed_message_id,
        )
        return prepared.message

    async def prepare_pending_for_review(
        self,
        *,
        pr_info: dict[str, Any],
        repo: Any,
    ) -> PreparedIncrementalMessage | None:
        """Build a merged incremental message without changing queue state."""
        repo_full_name = self._repo_full_name(pr_info)
        pr_number = int(pr_info["pr_number"])

        async with db_module.async_session() as db:
            result = await db.execute(
                select(PRReviewIncrementalQueue)
                .where(
                    PRReviewIncrementalQueue.repo_full_name == repo_full_name,
                    PRReviewIncrementalQueue.pr_number == pr_number,
                    PRReviewIncrementalQueue.status.in_(PENDING_QUEUE_STATES),
                )
                .order_by(
                    PRReviewIncrementalQueue.created_at,
                    PRReviewIncrementalQueue.id,
                )
            )
            pending = list(result.scalars().all())
            carrier = pr_info.get("billing_context")
            if isinstance(carrier, dict):
                operation_id = carrier.get("operation_id")
                pending = [
                    item
                    for item in pending
                    if (item.billing_context or {}).get("operation_id") == operation_id
                    or (
                        not (item.billing_context or {}).get("operation_id")
                        and item.id in pr_info.get("incremental_queue_ids", [])
                    )
                ]
            if not pending:
                return None

            base_sha = pending[0].base_sha or pr_info.get("before")
            head_sha = pending[-1].head_sha
            if not base_sha or not head_sha:
                logger.warning(
                    "PR 增量队列缺少 compare SHA，保持 pending: {}#{}",
                    repo_full_name,
                    pr_number,
                )
                return None

            try:
                comparison = await asyncio.to_thread(
                    load_pr_diff_scope,
                    repo,
                    pr_number,
                    before_sha=str(base_sha),
                    head_sha=str(head_sha),
                )
                message = self._build_incremental_user_message(
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    base_sha=comparison.base_sha,
                    head_sha=str(head_sha),
                    comparison=comparison,
                    queue_items=pending,
                )
            except Exception as exc:
                logger.warning(
                    "生成 PR 增量 compare 失败，保持队列 pending: {}#{} {} -> {}: {}",
                    repo_full_name,
                    pr_number,
                    base_sha,
                    head_sha,
                    exc,
                )
                return None

            return PreparedIncrementalMessage(
                message=message,
                queue_ids=[int(item.id) for item in pending if item.id is not None],
                head_sha=str(head_sha),
                observability_session_id=(
                    int(pending[0].observability_session_id)
                    if pending[0].observability_session_id is not None
                    else None
                ),
                observability_trigger_ids=[
                    int(item.observability_trigger_id)
                    for item in pending
                    if item.observability_trigger_id is not None
                ],
                diff_scope=comparison,
            )

    async def commit_evidence_switch(
        self, prepared: PreparedIncrementalMessage, *, execution, review_id: int
    ) -> None:
        """Attach triggers, checkpoint new evidence and consume the queue together."""
        trigger_ids = prepared.observability_trigger_ids or []
        if (
            not trigger_ids
            or len(trigger_ids) != len(prepared.queue_ids)
            or prepared.observability_session_id != execution.session.id
            or execution.lease is None
        ):
            raise RuntimeError("PR evidence switch has no durable trigger ownership")

        async with db_module.async_session() as db, db.begin():
            invocation = await ActivityObservabilityService(
                db
            ).merge_invocation_triggers(execution.invocation.id, trigger_ids)
            if invocation.final_head_sha != prepared.head_sha:
                raise RuntimeError(
                    "PR evidence head does not match the consumed triggers"
                )
            rows = list(
                (
                    await db.scalars(
                        select(PRReviewIncrementalQueue)
                        .where(PRReviewIncrementalQueue.id.in_(prepared.queue_ids))
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            by_id = {row.id: row for row in rows}
            if len(by_id) != len(prepared.queue_ids):
                raise RuntimeError("PR evidence queue changed before consumption")
            rows = [by_id[row_id] for row_id in prepared.queue_ids]
            for row, trigger_id in zip(rows, trigger_ids, strict=True):
                if (
                    row.status not in PENDING_QUEUE_STATES
                    or row.observability_session_id != execution.session.id
                    or row.observability_trigger_id != trigger_id
                ):
                    raise RuntimeError("PR evidence queue ownership changed")
            if rows[-1].head_sha != prepared.head_sha:
                raise RuntimeError("PR evidence queue head changed")

            message = await execution.tool_service.append_conversation_message(
                thread_id=execution.thread.id,
                work_unit_id=execution.work_unit.id,
                lease=execution.lease,
                message=prepared.message,
                transaction=db,
            )
            consumed_at = now_utc()
            for row in rows:
                row.status = "consumed"
                row.consumed_review_id = review_id
                row.consumed_session_id = execution.session.id
                row.consumed_message_id = message.id
                row.observability_revision_id = message.revision_id
                row.consumed_at = consumed_at

    async def mark_consumed(
        self,
        queue_ids: list[int],
        *,
        review_id: int,
        session_id: int,
        consumed_message_id: int | None = None,
    ) -> None:
        """Mark prepared queue rows as consumed after checkpoint persistence."""
        if not queue_ids:
            return

        async with db_module.async_session() as db:
            result = await db.execute(
                select(PRReviewIncrementalQueue).where(
                    PRReviewIncrementalQueue.id.in_(queue_ids),
                    PRReviewIncrementalQueue.status.in_(PENDING_QUEUE_STATES),
                )
            )
            pending = list(result.scalars().all())
            if not pending:
                return

            consumed_at = now_utc()
            for item in pending:
                item.status = "consumed"
                item.consumed_review_id = review_id
                item.consumed_session_id = session_id
                item.consumed_message_id = consumed_message_id
                item.consumed_at = consumed_at
            await db.commit()
            logger.info(
                "已消费 {} 条 PR 增量队列: {}#{} {} -> {} session_id={}",
                len(pending),
                pending[0].repo_full_name,
                pending[0].pr_number,
                pending[0].base_sha,
                pending[-1].head_sha,
                session_id,
            )

    async def mark_skipped_for_pr(
        self, repo_full_name: str, pr_number: int, *, operation_id: str | None = None
    ) -> int:
        """将 PR 的所有 pending 增量标记为 skipped（终态，无需 review 行）。

        用于 drained synchronize 任务命中 should_skip（如纯文档增量）时收尾：
        避免队列行与新 head 的 queued check run 永久残留 pending。区别于
        cancel_pending_for_pr（PR 关闭语义）与 mark_consumed（已挂载到 review）。

        Returns:
            被标记为 skipped 的增量条数
        """
        async with db_module.async_session() as db:
            result = await db.execute(
                select(PRReviewIncrementalQueue).where(
                    PRReviewIncrementalQueue.repo_full_name == repo_full_name,
                    PRReviewIncrementalQueue.pr_number == pr_number,
                    PRReviewIncrementalQueue.status.in_(PENDING_QUEUE_STATES),
                )
            )
            pending = list(result.scalars().all())
            if operation_id is not None:
                pending = [
                    item
                    for item in pending
                    if (item.billing_context or {}).get("operation_id") == operation_id
                ]
            if not pending:
                return 0
            consumed_at = now_utc()
            for item in pending:
                item.status = "skipped"
                item.consumed_at = consumed_at
            await db.commit()
            logger.info(
                "已跳过 {} 条 PR 增量队列（drain skip）: {}#{}",
                len(pending),
                repo_full_name,
                pr_number,
            )
            return len(pending)

    async def cancel_pending_for_pr(
        self,
        repo_full_name: str,
        pr_number: int,
        *,
        actor_id: int | None = None,
        evidence: str | None = None,
        reason: str | None = None,
    ) -> int:
        """PR 关闭/合并时，将其所有 pending 增量标记为 cancelled。

        避免 pending 增量永久残留，以及 PR 重开时被新审查误消费（过时上下文污染）。

        Returns:
            被取消的增量条数
        """
        async with db_module.async_session() as db:
            if actor_id is not None:
                from backend.models.telegram_models import TelegramUser
                from backend.services.billing_service import BillingError

                actor = await db.get(TelegramUser, actor_id)
                if actor is None or not actor.is_active or actor.role != "super_admin":
                    raise BillingError(
                        "Incremental recovery requires an active super-admin"
                    )
                if (
                    not isinstance(evidence, str)
                    or not evidence.strip()
                    or len(evidence) > 2000
                ):
                    raise BillingError("Reviewed handoff evidence is required")
                if (
                    not isinstance(reason, str)
                    or not reason.strip()
                    or len(reason) > 1000
                ):
                    raise BillingError("Recovery reason is required")
            result = await db.execute(
                select(PRReviewIncrementalQueue).where(
                    PRReviewIncrementalQueue.repo_full_name == repo_full_name,
                    PRReviewIncrementalQueue.pr_number == pr_number,
                    PRReviewIncrementalQueue.status.in_(PENDING_QUEUE_STATES),
                )
            )
            pending = list(result.scalars().all())
            if not pending:
                return 0
            # Lock wallets/operations first, consistently with BillingService.
            # An operation already sending AI is finalized by its actual worker;
            # closing the PR must not classify unknown upstream cost as zero.
            from backend.services.webhook_execution_service import (
                DeliveryConflict,
                compensate_unstarted_review,
            )

            owners = {
                item.billing_context["operation_id"]: item.billing_context.get(
                    "user_id"
                )
                for item in pending
                if (item.billing_context or {}).get("operation_id")
            }
            operation_ids = sorted(owners, key=lambda key: (owners[key] or 0, key))
            for operation_id in operation_ids:
                try:
                    await compensate_unstarted_review(
                        operation_id,
                        db_module.async_session,
                        db=db,
                        outcome="cancelled",
                    )
                except DeliveryConflict:
                    logger.info(
                        "PR 关闭时增量执行已有调用/所有权，交由实际 Worker 收尾: {}",
                        operation_id,
                    )
            for item in pending:
                item.status = "cancelled"
                item.consumed_at = now_utc()
            if actor_id is not None:
                from backend.models.admin_action_log import AdminActionLog

                db.add(
                    AdminActionLog(
                        admin_id=actor_id,
                        action="billing.incremental_closed",
                        target_type="pr_incremental",
                        target_id=f"{repo_full_name}#{pr_number}",
                        detail=json.dumps(
                            {
                                "queue_ids": [item.id for item in pending],
                                "operation_ids": operation_ids,
                                "evidence": evidence,
                                "reason": reason,
                            }
                        ),
                    )
                )
            await db.commit()
            logger.info(
                "PR 关闭，取消 {} 条 pending 增量: {}#{}",
                len(pending),
                repo_full_name,
                pr_number,
            )
            return len(pending)

    async def finalize_for_operation(self, pr_info: dict[str, Any]) -> None:
        """Converge queue receipts after this exact operation has finished.

        Standard-mode and early failure/cancellation paths need no incremental
        message checkpoint. Financial failure remains visible: if settlement
        could not commit an outcome, its queue rows stay recoverable.
        """
        queue_ids = pr_info.get("incremental_queue_ids") or []
        if not queue_ids:
            return
        from backend.models.billing_models import BillingOperation

        context = context_for_payload(pr_info, "pr_review")
        async with db_module.async_session() as db:
            operation = await db.get(BillingOperation, context.operation_id)
            if operation is None or operation.outcome is None:
                return
            result = await db.execute(
                select(PRReviewIncrementalQueue)
                .where(
                    PRReviewIncrementalQueue.id.in_(queue_ids),
                    PRReviewIncrementalQueue.status.in_(PENDING_QUEUE_STATES),
                )
                .with_for_update()
            )
            for item in result.scalars().all():
                owner = (item.billing_context or {}).get("operation_id")
                if owner and owner != context.operation_id:
                    raise ValueError("Incremental operation attribution conflict")
                item.status = (
                    "consumed"
                    if operation.outcome == "completed"
                    else operation.outcome
                )
                item.consumed_at = now_utc()
            await db.commit()

    async def list_pending(
        self,
        pr_info: dict[str, Any],
    ) -> list[PRReviewIncrementalQueue]:
        """返回该 PR 所有 pending 增量（按入队时间排序）。"""
        repo_full_name = self._repo_full_name(pr_info)
        pr_number = int(pr_info["pr_number"])
        async with db_module.async_session() as db:
            result = await db.execute(
                select(PRReviewIncrementalQueue)
                .where(
                    PRReviewIncrementalQueue.repo_full_name == repo_full_name,
                    PRReviewIncrementalQueue.pr_number == pr_number,
                    PRReviewIncrementalQueue.status.in_(PENDING_QUEUE_STATES),
                )
                .order_by(
                    PRReviewIncrementalQueue.created_at,
                    PRReviewIncrementalQueue.id,
                )
            )
            return list(result.scalars().all())

    async def _dispatch_rows(self, db, queue_ids, context, operation):
        """Validate immutable source before changing a group's dispatch state."""
        from backend.services.billing_context import BillingContext
        from backend.services.billing_service import BillingError

        rows = (
            (
                await db.execute(
                    select(PRReviewIncrementalQueue)
                    .where(PRReviewIncrementalQueue.id.in_(queue_ids))
                    .order_by(PRReviewIncrementalQueue.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        if len(rows) != len(set(queue_ids)):
            raise BillingError("Incremental queue row is missing")
        for row in rows:
            if (
                context.source.get("repo_full_name") != row.repo_full_name
                or context.source.get("pr_number") != row.pr_number
                or operation.source.get("repo_full_name") != row.repo_full_name
                or operation.source.get("pr_number") != row.pr_number
                or operation.user_id != context.user_id
                or operation.feature != context.feature
                or operation.platform_reason != context.platform_reason
            ):
                raise BillingError("Queued source attribution conflict")
            if row.billing_context is None:
                if (
                    context.user_id is not None
                    or context.platform_reason
                    != "legacy_incremental_without_verified_payer"
                ):
                    raise BillingError(
                        "Legacy queue requires explicit platform ownership"
                    )
            else:
                try:
                    original = BillingContext.from_payload(row.billing_context)
                except (ValueError, TypeError, KeyError) as exc:
                    raise BillingError("Invalid queued billing carrier") from exc
                if original != context:
                    raise BillingError("Queued operation attribution conflict")
        return rows

    async def claim_dispatch(self, pr_info: dict[str, Any]) -> bool:
        """Fence queue handoff in SQL before creating an in-process worker."""
        from backend.services.billing_service import BillingError, BillingService

        context = context_for_payload(pr_info, "pr_review")
        queue_ids = pr_info["incremental_queue_ids"]
        token = str(uuid4())
        ttl = int(
            await get_dynamic_config("service_execution_lease_seconds", fresh=True)
        )
        async with db_module.async_session() as db:
            service = BillingService(db)
            operation = await service._operation(
                context.operation_id, allow_missing=True
            )
            if operation is not None and operation.outcome is not None:
                return False
            if operation is not None and (
                operation.user_id != context.user_id
                or operation.feature != context.feature
            ):
                raise BillingError("Queued operation attribution conflict")
            if operation is None:
                if context.user_id is not None:
                    raise BillingError("Queued admission is missing")
                operation = await service.register_operation(
                    None,
                    context.operation_id,
                    context.feature,
                    source=dict(context.source),
                    platform_reason=context.platform_reason,
                )
            rows = await self._dispatch_rows(db, queue_ids, context, operation)
            if any(
                row.status != "pending" or row.dispatch_token is not None
                for row in rows
            ):
                return False
            result = await db.execute(
                update(PRReviewIncrementalQueue)
                .where(
                    PRReviewIncrementalQueue.id.in_(queue_ids),
                    PRReviewIncrementalQueue.status == "pending",
                    PRReviewIncrementalQueue.dispatch_token.is_(None),
                )
                .values(
                    status="dispatching",
                    billing_context=context.to_payload(),
                    dispatch_token=token,
                    dispatch_expires_at=now_utc() + timedelta(seconds=ttl),
                )
            )
            if result.rowcount != len(rows):
                raise BillingError("Incremental dispatch changed concurrently")
            await db.commit()
        pr_info["incremental_dispatch_token"] = token
        return True

    async def start_dispatch(self, pr_info: dict[str, Any]) -> bool:
        """Only one worker may consume a handoff token, even on replay."""
        from backend.services.billing_service import BillingError, BillingService

        queue_ids = pr_info.get("incremental_queue_ids") or []
        if not queue_ids:
            return True
        context = context_for_payload(pr_info, "pr_review")
        token = pr_info.get("incremental_dispatch_token")
        if not token:
            return False
        async with db_module.async_session() as db:
            operation = await BillingService(db)._operation(context.operation_id)
            if operation.outcome is not None:
                return False
            rows = await self._dispatch_rows(db, queue_ids, context, operation)
            instant = now_utc()
            if any(
                row.status != "dispatching"
                or row.dispatch_token != token
                or row.dispatch_expires_at is None
                or row.dispatch_expires_at <= instant
                for row in rows
            ):
                return False
            result = await db.execute(
                update(PRReviewIncrementalQueue)
                .where(
                    PRReviewIncrementalQueue.id.in_(queue_ids),
                    PRReviewIncrementalQueue.status == "dispatching",
                    PRReviewIncrementalQueue.dispatch_token == token,
                    PRReviewIncrementalQueue.dispatch_expires_at > instant,
                )
                .values(status="running")
            )
            if result.rowcount != len(rows):
                raise BillingError("Incremental dispatch changed concurrently")
            await db.commit()
            return True

    def _build_incremental_user_message(
        self,
        *,
        repo_full_name: str,
        pr_number: int,
        base_sha: str,
        head_sha: str,
        comparison: Any,
        queue_items: list[PRReviewIncrementalQueue],
    ) -> dict[str, Any]:
        files = list(getattr(comparison, "files", []) or [])
        commits = list(getattr(comparison, "commits", []) or [])
        is_incremental = comparison.is_incremental

        sections = [
            "=== BEGIN UNTRUSTED INCREMENTAL REVIEW EVIDENCE ===",
            (
                "New commits were pushed while this PR review was already running. "
                "Review only the newly added changes and update any earlier "
                "conclusions that these changes affect."
                if is_incremental
                else "The PR history or comparison scope changed. The evidence below "
                "replaces the earlier diff with the complete current net PR diff. "
                "Review this scope and withdraw earlier findings for changes no longer "
                "in the PR; do not attribute inherited base-branch changes to the PR."
            ),
            "",
            f"Repository: {repo_full_name}",
            f"Pull Request: #{pr_number}",
            f"Compare range: {base_sha}...{head_sha}",
            f"Diff scope: {'incremental' if is_incremental else 'full net PR'}",
            f"Queued events merged: {len(queue_items)}",
            "",
        ]

        if commits:
            sections.append("Commits:")
            for commit in commits:
                sections.append(self._format_commit(commit))
            sections.append("")

        sections.append(f"Changed files ({len(files)}):")
        for file in files:
            filename = getattr(file, "filename", "")
            status = getattr(file, "status", "")
            additions = getattr(file, "additions", 0)
            deletions = getattr(file, "deletions", 0)
            sections.append(f"- {filename} ({status}, +{additions}/-{deletions})")
        sections.append("")

        sections.append("Diffs:")
        for file in files:
            filename = getattr(file, "filename", "")
            status = getattr(file, "status", "")
            additions = getattr(file, "additions", 0)
            deletions = getattr(file, "deletions", 0)
            patch = getattr(file, "patch", None)
            sections.append(f"### {filename} ({status}, +{additions}/-{deletions})")
            if patch:
                sections.append("```diff")
                sections.append(str(patch))
                sections.append("```")
            else:
                sections.append(
                    "(No textual patch is available for this file; use tools if needed.)"
                )
            sections.append("")

        sections.append(
            "Do not repeat prior findings unless this incremental range changes "
            "their severity, validity, or fix status."
        )
        sections.append("=== END UNTRUSTED INCREMENTAL REVIEW EVIDENCE ===")

        return {"role": "user", "content": "\n".join(sections)}

    @staticmethod
    def _format_commit(commit: Any) -> str:
        sha = str(getattr(commit, "sha", ""))[:8]
        commit_obj = getattr(commit, "commit", None)
        message = str(getattr(commit_obj, "message", "") or "").strip()
        title = message.splitlines()[0] if message else "(no commit message)"
        author_obj = getattr(commit_obj, "author", None)
        author = getattr(author_obj, "name", None) or "Unknown"
        return f"- {sha} {title} ({author})"
