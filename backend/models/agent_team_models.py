"""Agent 专家团队模式数据模型"""

import enum
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Column,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import LONGTEXT as MYSQL_LONGTEXT
from sqlalchemy.orm import Unmapped, relationship, unmapped_column

from backend.models.database import Base, utc_now
from backend.models.time_types import UTCDateTime

LONGTEXT = Text().with_variant(MYSQL_LONGTEXT(), "mysql", "mariadb")

DEFAULT_AGENT_TEAM_MAX_ITERATIONS = 3


class AgentTeamTaskStatus(str, enum.Enum):
    """Agent 专家团队任务状态"""

    CANDIDATE = "candidate"
    QUEUED = "queued"
    PLANNING = "planning"
    CLONING = "cloning"
    EDITING = "editing"
    SELF_REVIEWING = "self_reviewing"
    VALIDATING = "validating"
    PUSHING = "pushing"
    PR_OPENED = "pr_opened"
    EXTERNAL_REVIEWING = "external_reviewing"
    ITERATING = "iterating"
    WAITING_HUMAN = "waiting_human"
    WAITING_CI = "waiting_ci"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ABANDONED = "abandoned"


class AgentTeamSourceType(str, enum.Enum):
    """Agent 任务来源类型"""

    ISSUE_ANALYSIS = "issue_analysis"
    SCAN_FINDING = "scan_finding"
    SCAN_REPORT_ISSUE = "scan_report_issue"
    MANUAL_ISSUE = "manual_issue"
    PR_REVIEW = "pr_review"
    CLOUD = "cloud"


class AgentTeamFeedbackSource(str, enum.Enum):
    """Agent 反馈来源"""

    INTERNAL_REVIEW = "internal_review"
    SAKURA_PR_REVIEW = "sakura_pr_review"
    HUMAN_REVIEW = "human_review"
    ISSUE_COMMENT = "issue_comment"
    SYSTEM = "system"


class AgentTeamTask(Base):
    """Agent 专家团队任务"""

    __tablename__ = "agent_team_tasks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    billing_operation_id = Column(
        String(128), nullable=True, index=True, default=lambda: str(uuid4())
    )
    webhook_delivery_id = Column(String(191), nullable=True, unique=True)
    billing_user_id = Column(Integer, nullable=True, index=True)
    billing_platform_reason = Column(String(128), nullable=True)
    source_type = Column(String(50), nullable=False, index=True)
    source_id = Column(Integer, nullable=True, index=True)
    source_issue_number = Column(BigInteger, nullable=True, index=True)

    repo_full_name = Column(String(255), nullable=False, index=True)
    repo_owner = Column(String(100), nullable=False)
    repo_name = Column(String(255), nullable=False)

    title = Column(String(500), nullable=False)
    summary = Column(Text, nullable=True)
    priority = Column(String(50), nullable=True, index=True)
    candidate_score = Column(Integer, default=0, nullable=False, index=True)

    status = Column(
        String(50),
        default=AgentTeamTaskStatus.CANDIDATE.value,
        nullable=False,
        index=True,
    )
    current_phase = Column(String(50), nullable=True)
    branch_name = Column(String(255), nullable=True)
    workspace_path = Column(String(1000), nullable=True)
    base_branch = Column(String(255), nullable=True)
    base_commit_sha = Column(String(64), nullable=True)
    resume_count = Column(Integer, default=0, nullable=False)
    # A full retry is a new execution even if it fails before any iteration.
    # Zero preserves the identity of tasks imported from older deployments.
    execution_round = Column(Integer, default=0, server_default="0", nullable=False)
    failed_phase = Column(String(50), nullable=True)
    failed_role = Column(String(50), nullable=True)
    rate_limit_reset_at = Column(UTCDateTime, nullable=True)
    last_checkpoint_at = Column(UTCDateTime, nullable=True)
    pr_number = Column(BigInteger, nullable=True, index=True)
    pr_head_sha = Column(String(64), nullable=True, index=True)
    # PR_REVIEW tasks continue the original PR head branch instead of creating
    # a separate sakura-agent branch.  Keep the provider-owned head identity
    # separate from the base repository metadata above so fork PRs can be
    # addressed without changing review/source binding.
    pr_head_branch = Column(String(255), nullable=True)
    pr_head_repo_full_name = Column(String(255), nullable=True, index=True)
    pr_url = Column(String(500), nullable=True)

    iteration_count = Column(Integer, default=0, nullable=False)
    max_iterations = Column(
        Integer, default=DEFAULT_AGENT_TEAM_MAX_ITERATIONS, nullable=False
    )
    started_by = Column(String(100), nullable=True)
    locked_by = Column(String(100), nullable=True)
    ai_config_snapshot = Column(Text, nullable=True)

    prompt_tokens = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    # Retain the column in the deployed schema checkpoint without mapping it.
    _retired_cost: Unmapped[int | None] = unmapped_column(
        "estimated_cost", Integer, nullable=True
    )
    error_message = Column(Text, nullable=True)

    created_at = Column(UTCDateTime, default=utc_now, nullable=False, index=True)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)
    started_at = Column(UTCDateTime, nullable=True)
    completed_at = Column(UTCDateTime, nullable=True)

    iterations = relationship(
        "AgentTeamIteration", back_populates="task", cascade="all, delete-orphan"
    )
    feedback = relationship(
        "AgentTeamFeedback", back_populates="task", cascade="all, delete-orphan"
    )
    sessions = relationship(
        "AgentTeamSession", back_populates="task", cascade="all, delete-orphan"
    )
    conversation_contexts = relationship(
        "AgentTeamConversationContext",
        back_populates="task",
        cascade="all, delete-orphan",
    )
    user_prompts = relationship(
        "AgentTeamUserPrompt", back_populates="task", cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<AgentTeamTask(id={self.id}, repo={self.repo_full_name}, status={self.status})>"


class AgentCloudSubmission(Base):
    """A Cloud Tasks request and immutable source scope for an existing task."""

    __tablename__ = "agent_cloud_submissions"

    request_key = Column(String(64), primary_key=True)
    intent_digest = Column(String(64), nullable=False)
    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    actor_user_id = Column(Integer, nullable=False)
    reference_context = Column(LONGTEXT, nullable=False, default="")
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)


class AgentCloudPublication(Base):
    """Prepared GitHub write evidence, owned by one task attempt."""

    __tablename__ = "agent_cloud_publications"

    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    generation = Column(Integer, nullable=False)
    operation_id = Column(String(128), nullable=False)
    commit_sha = Column(String(40), nullable=False)
    candidate_pr_number = Column(BigInteger, nullable=True)
    pr_title = Column(String(500), nullable=True)
    pr_body = Column(LONGTEXT, nullable=True)
    reconciliation_attempts = Column(Integer, nullable=False, default=0)
    reconcile_after = Column(UTCDateTime, nullable=False, default=utc_now, index=True)
    reconcile_token = Column(String(36), nullable=True)


class AgentCloudCIRepair(Base):
    """One bounded automatic repair lane per repository pull request."""

    __tablename__ = "agent_cloud_ci_repairs"

    repository_key = Column(String(201), primary_key=True)
    pr_number = Column(BigInteger, primary_key=True)
    failure_id = Column(Integer, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    claim_token = Column(String(36), nullable=True)
    next_attempt_at = Column(UTCDateTime, nullable=False, default=utc_now)
    status = Column(String(16), nullable=False, default="pending")
    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
    )
    head_sha = Column(String(40), nullable=True)
    head_branch = Column(String(255), nullable=True)
    policy_digest = Column(String(64), nullable=True)
    event_type = Column(String(32), nullable=True)
    check_name = Column(String(255), nullable=True)
    external_id = Column(BigInteger, nullable=True)
    run_id = Column(BigInteger, nullable=True)
    run_attempt = Column(Integer, nullable=True)
    producer_key = Column(String(48), nullable=True)
    observed_event_id = Column(BigInteger, nullable=True)
    observed_run_attempt = Column(Integer, nullable=True)
    observed_conclusion = Column(String(16), nullable=True)
    outcome_check_after = Column(UTCDateTime, nullable=True)
    outcome_check_attempts = Column(Integer, nullable=False, default=0)


class AgentTeamIteration(Base):
    """Agent 专家团队迭代记录"""

    __tablename__ = "agent_team_iterations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    iteration_number = Column(Integer, nullable=False)
    fullstack_plan = Column(Text, nullable=True)
    fullstack_result = Column(Text, nullable=True)
    professional_review = Column(Text, nullable=True)
    review_passed = Column(Integer, default=0, nullable=False)
    test_command = Column(Text, nullable=True)
    test_output = Column(Text, nullable=True)
    test_passed = Column(Integer, default=0, nullable=False)
    diff_summary = Column(Text, nullable=True)
    decision = Column(String(50), nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    completed_at = Column(UTCDateTime, nullable=True)

    task = relationship("AgentTeamTask", back_populates="iterations")
    patch_files = relationship(
        "AgentTeamPatchFile",
        back_populates="iteration",
        cascade="all, delete-orphan",
    )


class AgentTeamPatchFile(Base):
    """Agent 修改文件记录"""

    __tablename__ = "agent_team_patch_files"
    id = Column(Integer, primary_key=True, autoincrement=True)
    iteration_id = Column(
        Integer,
        ForeignKey("agent_team_iterations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    file_path = Column(String(512), nullable=False, index=True)
    change_type = Column(String(50), nullable=True)
    additions = Column(Integer, default=0)
    deletions = Column(Integer, default=0)
    diff_summary = Column(Text, nullable=True)
    risk_level = Column(String(50), nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)

    iteration = relationship("AgentTeamIteration", back_populates="patch_files")


class AgentTeamSession(Base):
    """Agent 角色会话记录。"""

    __tablename__ = "agent_team_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    iteration_number = Column(Integer, nullable=False, index=True)
    role_name = Column(String(50), nullable=False, index=True)
    resume_index = Column(Integer, default=0, nullable=False)
    status = Column(String(50), default="running", nullable=False, index=True)
    model = Column(String(255), nullable=True)
    tool_calls_count = Column(Integer, default=0, nullable=False)
    last_seq = Column(Integer, default=0, nullable=False)
    error_message = Column(Text, nullable=True)
    result_payload = Column(LONGTEXT, nullable=True, comment="Structured result JSON")
    started_at = Column(UTCDateTime, default=utc_now, nullable=False)
    completed_at = Column(UTCDateTime, nullable=True)

    task = relationship("AgentTeamTask", back_populates="sessions")
    messages = relationship(
        "AgentTeamMessage", back_populates="session", cascade="all, delete-orphan"
    )
    tool_calls = relationship(
        "AgentTeamToolCall", back_populates="session", cascade="all, delete-orphan"
    )


class AgentTeamUsage(Base):
    """Runtime receipt; its insert and task accounting commit atomically.

    Nullable counters preserve absent provider usage. Historical task/session
    totals are never inferred or backfilled from result or message content.
    """

    __tablename__ = "agent_team_usage"

    request_id = Column(String(36), primary_key=True)
    session_id = Column(
        Integer,
        ForeignKey("agent_team_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)


class AgentTeamSubagent(Base):
    """Runtime-owned delegation identity; child messages use the normal ledger.

    A separate table adds no new meaning to existing session columns. The
    unique spawn ledger link survives a crash between creation and the parent
    tool result, so replay cannot create a second child.
    """

    __tablename__ = "agent_team_subagents"

    session_id = Column(
        Integer,
        ForeignKey("agent_team_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    parent_session_id = Column(
        Integer,
        ForeignKey("agent_team_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    spawn_tool_call_id = Column(
        Integer,
        ForeignKey("agent_team_tool_calls.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    instruction = Column(LONGTEXT, nullable=False)
    restriction_payload = Column(LONGTEXT, nullable=False)


class AgentTeamMessage(Base):
    """Agent OpenAI-compatible 消息日志。"""

    __tablename__ = "agent_team_messages"
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="uq_agent_message_seq"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(
        Integer,
        ForeignKey("agent_team_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq = Column(Integer, nullable=False)
    role = Column(String(50), nullable=False, index=True)
    content = Column(LONGTEXT, nullable=True)
    message_json = Column(LONGTEXT, nullable=False)
    tool_call_id = Column(String(255), nullable=True, index=True)
    finish_reason = Column(String(100), nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)

    session = relationship("AgentTeamSession", back_populates="messages")


class AgentTeamToolCall(Base):
    """Agent 工具调用账本。"""

    __tablename__ = "agent_team_tool_calls"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(
        Integer,
        ForeignKey("agent_team_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    assistant_message_id = Column(
        Integer,
        ForeignKey("agent_team_messages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tool_call_id = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    arguments_json = Column(LONGTEXT, nullable=True)
    arguments_hash = Column(String(64), nullable=True)
    status = Column(String(50), default="pending", nullable=False, index=True)
    result_message_id = Column(
        Integer,
        ForeignKey("agent_team_messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    started_at = Column(UTCDateTime, nullable=True)
    completed_at = Column(UTCDateTime, nullable=True)
    error_message = Column(Text, nullable=True)

    session = relationship("AgentTeamSession", back_populates="tool_calls")
    assistant_message = relationship(
        "AgentTeamMessage", foreign_keys=[assistant_message_id]
    )
    result_message = relationship("AgentTeamMessage", foreign_keys=[result_message_id])


class AgentTeamConversationContext(Base):
    """Agent 角色间对话上下文摘要。"""

    __tablename__ = "agent_team_conversation_contexts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    iteration_number = Column(Integer, nullable=False, index=True)
    source_role = Column(String(50), nullable=False, index=True)
    target_role = Column(String(50), nullable=True, index=True)
    summary = Column(LONGTEXT, nullable=False)
    unresolved_items_json = Column(LONGTEXT, nullable=True)
    modified_files_json = Column(LONGTEXT, nullable=True)
    token_estimate = Column(Integer, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)

    task = relationship("AgentTeamTask", back_populates="conversation_contexts")


class AgentTeamFeedback(Base):
    """Agent 任务反馈记录"""

    __tablename__ = "agent_team_feedback"
    __table_args__ = (
        UniqueConstraint(
            "task_id", "source", "external_id", name="uq_agent_feedback_external"
        ),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source = Column(String(50), nullable=False, index=True)
    external_id = Column(String(255), nullable=True)
    author = Column(String(100), nullable=True)
    content = Column(Text, nullable=False)
    resolved = Column(Integer, default=0, nullable=False)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)

    task = relationship("AgentTeamTask", back_populates="feedback")


class AgentTeamUserPrompt(Base):
    """Task guidance queued for the active runtime."""

    __tablename__ = "agent_team_user_prompts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(
        Integer,
        ForeignKey("agent_team_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    content = Column(Text, nullable=False)
    status = Column(
        String(50), default="pending", nullable=False, index=True
    )  # pending → sending → consumed | unconfirmed, or expired if unsent
    submitted_by = Column(String(100), nullable=True)
    consumed_at = Column(UTCDateTime, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)

    task = relationship("AgentTeamTask", back_populates="user_prompts")
