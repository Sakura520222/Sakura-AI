"""数据库模型定义"""

import enum
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Unmapped, declarative_base, relationship, unmapped_column

from backend.core.time_service import now_utc
from backend.models.time_types import UTCDateTime

Base = declarative_base()


def utc_now() -> datetime:
    """返回带 UTC 时区的当前时间（公共工具函数，供所有模型共享）。"""
    return now_utc()


# 异步数据库引擎和会话（将在 init_async_db 中初始化）
async_engine = None
async_session = None


def _set_connection_timezone(
    dbapi_connection, _connection_record, dialect_name: str | None = None
):
    """Pin every server session to UTC before it is handed to SQLAlchemy.

    This callback intentionally performs no action for SQLite.  Errors are not
    swallowed: a connection with an unknown timezone must never enter the pool.
    """

    name = dialect_name or getattr(
        getattr(dbapi_connection, "dialect", None), "name", ""
    )
    if not name:
        # SQLAlchemy's ``connect`` event does not expose a dialect on the raw
        # DB-API connection; the closure installed by init_async_db supplies it.
        return
    if name in {"sqlite"}:
        return
    cursor = dbapi_connection.cursor()
    try:
        if name in {"mysql", "mariadb"}:
            cursor.execute("SET time_zone = '+00:00'")
        elif name == "postgresql":
            cursor.execute("SET TIME ZONE 'UTC'")
    finally:
        cursor.close()


def normalize_database_url(database_url: str) -> str:
    """将数据库连接字符串规范化为项目支持的异步驱动 URL。"""
    import logging

    logger = logging.getLogger(__name__)

    if "mysql+aiomysql://" in database_url:
        database_url = database_url.replace("mysql+aiomysql://", "mysql+asyncmy://", 1)
        logger.info("已将数据库驱动从 aiomysql 自动转换为 asyncmy")

    if database_url.startswith("mysql://"):
        return database_url.replace("mysql://", "mysql+asyncmy://", 1)
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return database_url


class PRStatus(str, enum.Enum):
    """PR审查状态"""

    PENDING = "pending"
    REVIEWING = "reviewing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ReviewDecision(str, enum.Enum):
    """审查决策（小写值匹配数据库）"""

    APPROVE = "approve"
    REQUEST_CHANGES = "request_changes"
    COMMENT = "comment"


class ReviewStrategy(str, enum.Enum):
    """审查策略（小写值匹配数据库）"""

    QUICK = "quick"
    STANDARD = "standard"
    DEEP = "deep"
    LARGE = "large"
    SKIP = "skip"


class CommentSeverity(str, enum.Enum):
    """评论严重程度（小写值匹配数据库）"""

    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"
    SUGGESTION = "suggestion"


class CommentType(str, enum.Enum):
    """评论类型（小写值匹配数据库）"""

    OVERALL = "overall"
    FILE = "file"
    LINE = "line"


class IndexingStatus(str, enum.Enum):
    """文档索引状态"""

    PENDING = "pending"
    INDEXING = "indexing"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class CodeIndexingStatus(str, enum.Enum):
    """代码索引状态"""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class IssueAnalysisStatus(str, enum.Enum):
    """Issue分析状态"""

    PENDING = "pending"
    ANALYZING = "analyzing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class IssueCategory(str, enum.Enum):
    """Issue分类"""

    BUG = "bug"
    FEATURE = "feature"
    QUESTION = "question"
    DOCUMENTATION = "documentation"
    ENHANCEMENT = "enhancement"
    PERFORMANCE = "performance"
    SECURITY = "security"
    REFACTOR = "refactor"
    OTHER = "other"


class IssuePriority(str, enum.Enum):
    """Issue优先级"""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class PRReview(Base):
    """PR审查记录表"""

    __tablename__ = "pr_reviews"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # ``pr_id`` is GitHub's global pull_request.id.  Keep the repository-local
    # number separately; UI/resource identities use this value (for example #15).
    pr_id = Column(BigInteger, nullable=False, index=True)
    pr_number = Column(BigInteger, nullable=True, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    repo_owner = Column(String(100), nullable=False)
    author = Column(String(100))
    title = Column(String(500))
    branch = Column(String(100))
    head_sha = Column(String(64), nullable=True, index=True)

    # PR统计信息
    file_count = Column(Integer)
    line_count = Column(Integer)
    code_file_count = Column(Integer)

    # 审查配置
    strategy = Column(String(50), nullable=False)

    # 状态
    status = Column(String(50), default=PRStatus.PENDING.value, nullable=False)
    error_message = Column(Text, nullable=True)

    # 审查结果
    review_summary = Column(Text, nullable=True)
    overall_score = Column(Integer, nullable=True)  # 1-10分

    # 审查决策
    decision = Column(String(50), nullable=True)
    decision_reason = Column(Text, nullable=True)

    # Token 消耗
    prompt_tokens = Column(Integer, default=0, nullable=True)
    completion_tokens = Column(Integer, default=0, nullable=True)

    # Retain the column in the deployed schema checkpoint without mapping it.
    _retired_cost: Unmapped[int | None] = unmapped_column(
        "estimated_cost", Integer, nullable=True
    )

    # 时间戳
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)
    completed_at = Column(UTCDateTime, nullable=True)

    # Check Run ids（主从式三 Check）：创建成功后持久化，进程重启/换 worker 时
    # 优先从 DB 恢复，避免重复创建（external_id 作跨进程兜底恢复标识）。
    review_check_run_id = Column(BigInteger, nullable=True)
    analysis_check_run_id = Column(BigInteger, nullable=True)
    findings_check_run_id = Column(BigInteger, nullable=True)
    # 脱敏故障编号 + 摘要：编号在 Check output 展示，完整堆栈在日志（带 error_reference tag）
    error_reference = Column(String(16), nullable=True, index=True)
    error_summary = Column(String(255), nullable=True)

    # 关联评论
    comments = relationship(
        "ReviewComment", back_populates="review", cascade="all, delete-orphan"
    )

    def __repr__(self):
        return (
            f"<PRReview(id={self.id}, pr_id={self.pr_id}, "
            f"pr_number={self.pr_number}, repo={self.repo_name}, "
            f"strategy={self.strategy})>"
        )


class PRReviewIncrementalQueue(Base):
    """PR 审查运行期间收到的 synchronize 增量队列。"""

    __tablename__ = "pr_review_incremental_queue"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_owner = Column(String(100), nullable=False, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    repo_full_name = Column(String(255), nullable=False, index=True)
    pr_number = Column(Integer, nullable=False, index=True)
    base_sha = Column(String(64), nullable=True)
    head_sha = Column(String(64), nullable=False, index=True)
    delivery_id = Column(String(128), nullable=True, index=True)
    billing_context = Column(JSON, nullable=True)
    dispatch_token = Column(String(36), nullable=True)
    dispatch_expires_at = Column(UTCDateTime, nullable=True)
    # Correlate a queued review with its activity trigger when available.
    observability_session_id = Column(Integer, nullable=True, index=True)
    observability_trigger_id = Column(Integer, nullable=True, unique=True, index=True)
    observability_revision_id = Column(Integer, nullable=True, index=True)
    status = Column(String(50), default="pending", nullable=False, index=True)
    active_review_id = Column(
        Integer,
        ForeignKey("pr_reviews.id", ondelete="SET NULL"),
        nullable=True,
    )
    consumed_review_id = Column(
        Integer,
        ForeignKey("pr_reviews.id", ondelete="SET NULL"),
        nullable=True,
    )
    consumed_session_id = Column(Integer, nullable=True)
    consumed_message_id = Column(Integer, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False, index=True)
    consumed_at = Column(UTCDateTime, nullable=True)

    def __repr__(self):
        return (
            "<PRReviewIncrementalQueue("
            f"id={self.id}, pr={self.repo_full_name}#{self.pr_number}, "
            f"head={self.head_sha}, status={self.status})>"
        )


class CIFailure(Base):
    """外部 CI 失败记录 / External CI failure record.

    由 check_run.completed / workflow_job.completed webhook 写入，
    审查启动时按 repo + head_sha 查询注入。
    """

    __tablename__ = "ci_failures"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_owner = Column(String(100), nullable=False, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    repo_full_name = Column(String(255), nullable=False, index=True)
    pr_number = Column(Integer, nullable=False, index=True)
    head_sha = Column(String(64), nullable=False, index=True)

    # 事件来源 / Event source: "check_run" | "workflow_job"
    source = Column(String(32), nullable=False, index=True)
    # Check/Job 名称（如 "tests", "lint", "build"）/ Check or Job name
    name = Column(String(255), nullable=False)
    # 失败结论 / Failure conclusion: failure | timed_out | cancelled | action_required
    conclusion = Column(String(32), nullable=False)

    # CI 输出摘要 / CI output (title + summary + text 片段)
    output_title = Column(String(512), nullable=True)
    output_summary = Column(Text, nullable=True)
    output_text = Column(Text, nullable=True)
    # 失败 step 列表（workflow_job 专用）/ Failed steps (workflow_job only)
    # JSON: [{"name": str, "conclusion": str}, ...]
    failed_steps_json = Column(Text, nullable=True)
    # 文件级标注 / File-level annotations
    # JSON: [{"path": str, "start_line": int, "message": str, "level": str}, ...]
    # 存储时按 max_annotations_per_record 限额，原始总数见 annotations_total
    annotations_json = Column(Text, nullable=True)
    # annotations 的原始总数（存储限额前的完整数量）/ Original annotation count before cap
    annotations_total = Column(Integer, nullable=False, default=0)
    # CI 详情页链接 / CI details URL
    details_url = Column(String(1024), nullable=True)
    # GitHub 侧对象 id（去重）/ GitHub-side object id (deduplication)
    external_id = Column(String(64), nullable=True, index=True)
    # Independently observed GitHub API evidence can predate a signed delivery.
    webhook_observed = Column(Boolean, nullable=False, default=False)
    api_observation_json = Column(Text, nullable=True)

    created_at = Column(UTCDateTime, default=utc_now, nullable=False, index=True)

    __table_args__ = (
        UniqueConstraint(
            "repo_full_name",
            "head_sha",
            "source",
            "external_id",
            name="uq_ci_failures_dedup",
        ),
    )

    def __repr__(self):
        return (
            "<CIFailure("
            f"id={self.id}, pr={self.repo_full_name}#{self.pr_number}, "
            f"source={self.source}, name={self.name}, "
            f"conclusion={self.conclusion})>"
        )


class HeadShaPRMap(Base):
    """head_sha → pr_number 映射缓存 / head_sha to PR number mapping cache.

    由 pull_request.opened/synchronize/reopened 维护，供 CI webhook 三层降级
    解析 pr_number 时查表兜底（check_run.pull_requests 在 Fork 场景为空）。
    """

    __tablename__ = "head_sha_pr_map"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_full_name = Column(String(255), nullable=False, index=True)
    head_sha = Column(String(64), nullable=False, index=True)
    pr_number = Column(Integer, nullable=False)
    repo_owner = Column(String(100), nullable=False)
    repo_name = Column(String(255), nullable=False)
    updated_at = Column(
        UTCDateTime,
        default=utc_now,
        onupdate=utc_now,
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("repo_full_name", "head_sha", name="uq_head_sha_pr_map"),
    )

    def __repr__(self):
        return (
            "<HeadShaPRMap("
            f"repo={self.repo_full_name}, head={self.head_sha}, "
            f"pr={self.pr_number})>"
        )


class ReviewComment(Base):
    """审查评论表"""

    __tablename__ = "review_comments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    review_id = Column(
        Integer, ForeignKey("pr_reviews.id", ondelete="CASCADE"), nullable=False
    )

    # 文件信息
    file_path = Column(String(500), nullable=True)
    line_number = Column(Integer, nullable=True)

    # 评论内容
    comment_type = Column(String(50), default=CommentType.OVERALL.value, nullable=False)
    severity = Column(
        String(50), default=CommentSeverity.SUGGESTION.value, nullable=False
    )
    content = Column(Text, nullable=False)

    # 创建时间
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)

    # 关联审查记录
    review = relationship("PRReview", back_populates="comments")

    def __repr__(self):
        return f"<ReviewComment(id={self.id}, type={self.comment_type}, severity={self.severity})>"


class AppConfig(Base):
    """应用配置表"""

    __tablename__ = "app_config"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key_name = Column(String(100), unique=True, nullable=False, index=True)
    key_value = Column(Text, nullable=True)
    description = Column(String(255), nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)

    def __repr__(self):
        return f"<AppConfig(key={self.key_name})>"


class ConfigRevision(Base):
    """Durable write locks/revisions; retained when an override is deleted."""

    __tablename__ = "config_revisions"

    scope_key = Column(String(255), primary_key=True)
    revision = Column(Integer, nullable=False, default=0)


class UserConfig(Base):
    """用户级业务配置表 / User-scoped business configuration."""

    __tablename__ = "user_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False, index=True)
    config_key = Column(String(100), nullable=False, index=True)
    config_value = Column(Text, nullable=True)
    description = Column(String(255), nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "config_key", name="uq_user_config_key"),
    )

    def __repr__(self):
        return f"<UserConfig(user_id={self.user_id}, key={self.config_key})>"


class ReviewQueue(Base):
    """审查队列表"""

    __tablename__ = "review_queue"

    id = Column(Integer, primary_key=True, autoincrement=True)
    pr_id = Column(BigInteger, nullable=False, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    action = Column(String(50), nullable=False)  # opened, synchronized, reopened

    # 优先级（数字越小优先级越高）
    priority = Column(Integer, default=10, nullable=False)

    # 状态
    status = Column(
        String(50), default="pending", nullable=False
    )  # pending, processing, completed, failed
    retry_count = Column(Integer, default=0, nullable=False)
    max_retries = Column(Integer, default=3, nullable=False)
    error_message = Column(Text, nullable=True)

    # 时间戳
    created_at = Column(UTCDateTime, default=utc_now, nullable=False, index=True)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)
    processed_at = Column(UTCDateTime, nullable=True)

    def __repr__(self):
        return f"<ReviewQueue(id={self.id}, pr_id={self.pr_id}, status={self.status})>"


class DocumentIndex(Base):
    """文档索引表"""

    __tablename__ = "document_indices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_full_name = Column(String(255), unique=True, nullable=False, index=True)
    last_commit_hash = Column(String(64), nullable=True)
    last_indexed_at = Column(UTCDateTime, default=utc_now, nullable=False)
    document_count = Column(Integer, default=0, nullable=False)
    total_chunks = Column(Integer, default=0, nullable=False)
    indexing_status = Column(
        String(50), default=IndexingStatus.PENDING.value, nullable=False, index=True
    )
    error_message = Column(Text, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)

    def __repr__(self):
        return f"<DocumentIndex(id={self.id}, repo={self.repo_full_name}, status={self.indexing_status})>"


class DocumentFile(Base):
    """文档文件表（文件级别的索引追踪）"""

    __tablename__ = "document_files"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_full_name = Column(String(255), nullable=False, index=True)
    file_path = Column(String(512), nullable=False)
    file_hash = Column(String(64), nullable=False, index=True)
    file_size = Column(Integer, default=0, nullable=False)
    chunk_count = Column(Integer, default=0, nullable=False)
    last_indexed_at = Column(UTCDateTime, default=utc_now, nullable=False)
    last_indexed_commit_hash = Column(String(64), nullable=True, index=True)
    indexed = Column(
        Integer, default=0, nullable=False
    )  # 0=False, 1=True for MySQL compatibility
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)

    def __repr__(self):
        return f"<DocumentFile(id={self.id}, path={self.file_path}, indexed={self.indexed})>"


class CodeIndex(Base):
    """代码索引表 - 追踪仓库级别的代码索引状态"""

    __tablename__ = "code_indices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_full_name = Column(String(255), unique=True, nullable=False, index=True)
    last_commit_hash = Column(String(64), nullable=True)
    last_indexed_at = Column(UTCDateTime, default=utc_now, nullable=False)
    file_count = Column(Integer, default=0, nullable=False)
    total_chunks = Column(Integer, default=0, nullable=False)
    indexing_status = Column(
        String(50),
        default=CodeIndexingStatus.PENDING.value,
        nullable=False,
        index=True,
    )
    index_type = Column(
        String(50), default="full", nullable=False
    )  # full, pr, incremental
    error_message = Column(Text, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)

    def __repr__(self):
        return f"<CodeIndex(id={self.id}, repo={self.repo_full_name}, status={self.indexing_status})>"


class CodeFile(Base):
    """代码文件索引表 - 文件级别的索引追踪"""

    __tablename__ = "code_files"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_full_name = Column(String(255), nullable=False, index=True)
    file_path = Column(String(512), nullable=False)
    file_hash = Column(String(64), nullable=False, index=True)  # SHA-256 Content Hash
    language = Column(String(50), nullable=True)  # python, javascript, etc.
    chunk_count = Column(Integer, default=0, nullable=False)
    last_indexed_at = Column(UTCDateTime, default=utc_now, nullable=False)
    last_indexed_commit_hash = Column(String(64), nullable=True, index=True)
    commit_sha = Column(String(64), nullable=True)  # 精准指向Git版本
    indexed = Column(Integer, default=0, nullable=False)
    # PR关联（可选）
    pr_number = Column(Integer, nullable=True)
    # 状态管理
    is_deleted = Column(Integer, default=0, nullable=False)  # 0=False, 1=True
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)

    def __repr__(self):
        return (
            f"<CodeFile(id={self.id}, path={self.file_path}, indexed={self.indexed})>"
        )


class IssueAnalysis(Base):
    """Issue 分析记录表"""

    __tablename__ = "issue_analyses"

    id = Column(Integer, primary_key=True, autoincrement=True)
    issue_number = Column(BigInteger, nullable=False, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    repo_owner = Column(String(100), nullable=False)
    author = Column(String(100))
    title = Column(String(500))
    body = Column(Text, nullable=True)

    # AI 分析结果
    category = Column(String(50), nullable=True)
    priority = Column(String(50), nullable=True)
    summary = Column(Text, nullable=True)
    feasibility = Column(Text, nullable=True)
    suggested_title = Column(String(256), nullable=True)
    suggested_assignees = Column(Text, nullable=True)
    suggested_labels = Column(Text, nullable=True)
    suggested_milestone = Column(String(255), nullable=True)
    duplicate_of = Column(BigInteger, nullable=True, index=True)
    issue_relations = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)
    related_prs = Column(Text, nullable=True)
    analysis_detail = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)

    # 版本
    analysis_version = Column(Integer, default=1, nullable=False)

    # Token 消耗
    prompt_tokens = Column(Integer, default=0, nullable=True)
    completion_tokens = Column(Integer, default=0, nullable=True)

    # Retain the column in the deployed schema checkpoint without mapping it.
    _retired_cost: Unmapped[int | None] = unmapped_column(
        "estimated_cost", Integer, nullable=True
    )

    # 状态
    status = Column(
        String(50), default=IssueAnalysisStatus.PENDING.value, nullable=False
    )
    error_message = Column(Text, nullable=True)

    # 评论与标签
    comment_posted = Column(Integer, default=0)
    comment_url = Column(String(500), nullable=True)
    labels_applied = Column(Integer, default=0)
    applied_label_names = Column(Text, nullable=True)

    # GitHub Issue 生命周期状态 (open/closed)，与 status (分析进度) 分离
    issue_state = Column(String(50), default="open", nullable=True, index=True)

    # 时间戳
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)
    completed_at = Column(UTCDateTime, nullable=True)

    def __repr__(self):
        return f"<IssueAnalysis(id={self.id}, issue={self.issue_number}, repo={self.repo_name})>"


class IssueRepositorySnapshot(Base):
    """Immutable code evidence for one durable Issue execution."""

    __tablename__ = "issue_repository_snapshots"

    source_key = Column(String(64), primary_key=True)
    repository_id = Column(BigInteger, nullable=False)
    commit_sha = Column(String(64), nullable=False)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)


class PRIssueLink(Base):
    """PR-Issue 关联表"""

    __tablename__ = "pr_issue_links"
    __table_args__ = (
        UniqueConstraint(
            "repo_name",
            "pr_id",
            "issue_number",
            "link_type",
            name="uq_pr_issue_link_key",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    pr_id = Column(BigInteger, nullable=False, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    issue_number = Column(BigInteger, nullable=False, index=True)
    link_type = Column(String(50), nullable=False)
    reference_text = Column(String(255), nullable=True)
    inference_reason = Column(Text, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False)

    def __repr__(self):
        return f"<PRIssueLink(pr={self.pr_id}, issue={self.issue_number}, type={self.link_type})>"


class IssueAnalysisQueue(Base):
    """Issue 分析队列表"""

    __tablename__ = "issue_analysis_queue"

    id = Column(Integer, primary_key=True, autoincrement=True)
    issue_number = Column(BigInteger, nullable=False, index=True)
    repo_name = Column(String(255), nullable=False, index=True)
    action = Column(String(50), nullable=False)
    priority = Column(Integer, default=10, nullable=False)
    status = Column(String(50), default="pending", nullable=False)
    retry_count = Column(Integer, default=0, nullable=False)
    max_retries = Column(Integer, default=3, nullable=False)
    error_message = Column(Text, nullable=True)
    created_at = Column(UTCDateTime, default=utc_now, nullable=False, index=True)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)
    processed_at = Column(UTCDateTime, nullable=True)

    def __repr__(self):
        return f"<IssueAnalysisQueue(id={self.id}, issue={self.issue_number}, status={self.status})>"


async def migrate_schema_async() -> None:
    """Create or verify the current schema generation without upgrading old data."""
    if async_engine is None:
        raise RuntimeError("异步数据库引擎未初始化,请先调用 init_async_db()")
    from backend.models.schema_state import initialize_schema

    await initialize_schema(async_engine)


async def create_tables_async():
    """Initialize the same clean schema generation as normal startup."""
    await migrate_schema_async()


def _ensure_model_modules_imported() -> None:
    """导入独立模型模块，确保 metadata 已注册。"""
    from backend.models import (  # noqa: F401 - imports register SQLAlchemy models
        activity_observability_models,
        agent_skill_models,
        agent_team_models,
        ai_usage_models,
        announcement_models,
        billing_models,
        chat_models,
        global_memory_models,
        identity_models,
        legacy_entitlement_models,
        notification_models,
        payment_models,
        runtime_catalog_models,
        service_execution_models,
        star_aid_models,
        telegram_models,
        webhook_execution_models,
    )


# Startup seeds only the version marker. Dynamic defaults remain inherited;
# the definition-only helper below is retained for migration/calibration tooling.
APP_VERSION_DEFAULT = "3.2.7"


def _settings_default_to_str(value: object) -> str:
    """将 Settings 默认值序列化为 AppConfig 存储字符串。

    Serialize a Settings default into AppConfig string form (bool 用小写
    true/false，与既有 DB 行及 _cast_config_type 的解析格式保持一致)。
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _build_default_configs() -> list:
    """Seed the version marker only; never materialize runtime defaults."""
    return [
        AppConfig(
            key_name="app_version",
            key_value=APP_VERSION_DEFAULT,
            description="应用版本号",
        )
    ]


def _append_dynamic_config_defaults(default_configs: list) -> None:
    """Build immutable definition rows for tooling, not for startup insertion."""
    try:
        _ensure_model_modules_imported()

        from backend.core.config import (
            DYNAMIC_CONFIG_GROUPS,
            DYNAMIC_CONFIG_LABELS,
            Settings,
        )

        for group_data in DYNAMIC_CONFIG_GROUPS.values():
            for key in group_data["keys"]:
                default_val = _settings_default_to_str(
                    Settings.model_fields[key].get_default(call_default_factory=True)
                )
                default_configs.append(
                    AppConfig(
                        key_name=key,
                        key_value=default_val,
                        description=DYNAMIC_CONFIG_LABELS.get(key, key),
                    )
                )
    except Exception as e:
        import logging

        logging.getLogger(__name__).warning(f"追加动态配置默认值失败: {e}")


async def insert_default_configs_async():
    """异步插入默认配置"""
    import logging

    logger = logging.getLogger(__name__)

    if async_session is None:
        raise RuntimeError("异步会话工厂未初始化,请先调用 init_async_db()")

    # 默认行统一从 Settings 派生（单一来源），动态组键随后统一补插
    default_configs = _build_default_configs()

    # 从 config 模块追加动态配置默认值
    # Defaults are inherited, never materialized as database overrides.

    try:
        async with async_session() as session:
            # 检查是否已有配置
            from sqlalchemy import func, select

            result = await session.execute(select(func.count(AppConfig.id)))
            existing_configs = result.scalar()

            added = 0
            for cfg in default_configs:
                result = await session.execute(
                    select(AppConfig).where(AppConfig.key_name == cfg.key_name)
                )
                if not result.scalar_one_or_none():
                    session.add(cfg)
                    added += 1
            if added > 0:
                await session.commit()
                logger.info(
                    f"{'已插入默认配置' if existing_configs == 0 else f'补插 {added} 条缺失配置'}"
                )
            else:
                logger.info("配置已是最新，无需补插")

    except Exception as e:
        logger.error(f"插入默认配置失败: {e}")
        raise


def init_database(database_url: str):
    """Synchronous entry for the same empty-database admission contract."""
    from sqlalchemy import create_engine

    from backend.models.schema_state import initialize_schema_connection

    engine = create_engine(database_url, echo=False, hide_parameters=True)
    try:
        with engine.connect() as connection:
            initialize_schema_connection(connection)
    except BaseException:
        engine.dispose()
        raise
    return engine


def init_async_db(database_url: str):
    """初始化异步数据库引擎和会话

    Args:
        database_url: 数据库连接字符串（需要是异步URL，如 mysql+asyncmy://...）
    """
    global async_engine, async_session
    import logging

    logger = logging.getLogger(__name__)

    try:
        from backend.services.notification_business import install_notification_outbox

        install_notification_outbox()
        database_url = normalize_database_url(database_url)

        logger.info("初始化异步数据库引擎")

        # 创建异步引擎
        # aiomysql 的 ping() 签名与 SQLAlchemy 的 pool_pre_ping 不兼容，
        # 通过 pool_recycle 定期回收连接来保证连接可用性
        async_engine = create_async_engine(
            database_url,
            # sqlite3 legacy transaction mode can commit a released SAVEPOINT
            # outside an outer transaction; financial rollback requires modern
            # transaction control (Python 3.14 is the supported runtime).
            **(
                {"connect_args": {"autocommit": False}}
                if database_url.startswith("sqlite")
                else {}
            ),
            echo=False,
            pool_pre_ping=False,
            pool_size=10,
            max_overflow=20,
            pool_recycle=1800,
            pool_timeout=30,
        )

        dialect_name = async_engine.sync_engine.dialect.name

        @event.listens_for(async_engine.sync_engine, "connect")
        def _initialize_utc_session(dbapi_connection, connection_record):
            _set_connection_timezone(dbapi_connection, connection_record, dialect_name)

        # 创建异步会话工厂
        async_session = async_sessionmaker(
            async_engine, class_=AsyncSession, expire_on_commit=False,
            info={"notification_outbox": True},
        )

        logger.info("异步数据库引擎初始化成功")

    except Exception as e:
        logger.error(f"异步数据库引擎初始化失败: {e}")
        raise


async def close_async_db():
    """关闭异步数据库连接"""
    import logging

    logger = logging.getLogger(__name__)

    if async_engine:
        await async_engine.dispose()
        logger.info("异步数据库连接已关闭")


class WebUIConfig(Base):
    """用户 WebUI 偏好设置"""

    __tablename__ = "webui_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, unique=True, nullable=False)
    theme = Column(String(10), nullable=True)  # light / dark
    language = Column(String(10), nullable=True)
    items_per_page = Column(Integer, nullable=True)

    created_at = Column(UTCDateTime, default=utc_now, nullable=False)
    updated_at = Column(UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False)

    def __repr__(self):
        return f"<WebUIConfig(user_id={self.user_id}, theme={self.theme})>"


class RepositoryMemory(Base):
    """Project memory scoped to the immutable GitHub repository ID."""

    __tablename__ = "repository_memories"
    __table_args__ = (
        UniqueConstraint("repository_id", "source_kind", "source_id"),
        UniqueConstraint("repository_id", "fingerprint"),
        Index("ix_repository_memories_scope_status", "repository_id", "status"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    repository_id = Column(BigInteger, nullable=False)
    repository = Column(String(255), nullable=False)
    source_kind = Column(String(16), nullable=False)
    source_id = Column(BigInteger, nullable=False)
    source_number = Column(BigInteger, nullable=False)
    source_revision = Column(String(64), nullable=True)
    evidence = Column(Text, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    content = Column(Text, nullable=False)
    status = Column(String(16), nullable=False)
    version = Column(Integer, nullable=False, default=1)
    created_at = Column(UTCDateTime, nullable=False, default=utc_now)
    updated_at = Column(UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now)
    expires_at = Column(UTCDateTime, nullable=True)


class RepositoryMemoryRevision(Base):
    """Append-only history of candidate extraction and administrator decisions."""

    __tablename__ = "repository_memory_revisions"

    memory_id = Column(ForeignKey("repository_memories.id"), primary_key=True)
    version = Column(Integer, primary_key=True)
    actor_user_id = Column(BigInteger, nullable=True)
    content = Column(Text, nullable=False)
    status = Column(String(16), nullable=False)
    created_at = Column(UTCDateTime, nullable=False, default=utc_now)


class RepositoryMemoryMerge(Base):
    """Links both immutable revisions produced by a project-memory decision."""

    __tablename__ = "repository_memory_merges"
    __table_args__ = (
        ForeignKeyConstraint(
            ["retained_id", "retained_version"],
            ["repository_memory_revisions.memory_id", "repository_memory_revisions.version"],
        ),
        ForeignKeyConstraint(
            ["retired_id", "retired_version"],
            ["repository_memory_revisions.memory_id", "repository_memory_revisions.version"],
        ),
    )

    retained_id = Column(Integer, primary_key=True)
    retained_version = Column(Integer, primary_key=True)
    retired_id = Column(Integer, unique=True, nullable=False)
    retired_version = Column(Integer, nullable=False)
    reason = Column(String(400), nullable=False)


class RepositoryMemoryExtraction(Base):
    """Durable, per-source model admission and retry state for project memory."""

    __tablename__ = "repository_memory_extractions"
    __table_args__ = (
        UniqueConstraint("repository_id", "source_kind", "source_id"),
        Index("ix_repository_memory_extraction_pending", "status", "ready_at", "id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    repository_id = Column(BigInteger, nullable=False)
    repository = Column(String(255), nullable=False)
    source_kind = Column(String(16), nullable=False)
    source_id = Column(BigInteger, nullable=False)
    source_number = Column(BigInteger, nullable=False)
    source_revision = Column(String(64), nullable=True)
    evidence = Column(Text, nullable=True)
    status = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    ready_at = Column(UTCDateTime, nullable=False, default=utc_now)
    claim_token = Column(String(36), nullable=True)
    error_code = Column(String(36), nullable=True)
    created_at = Column(UTCDateTime, nullable=False, default=utc_now)
    updated_at = Column(UTCDateTime, nullable=False, default=utc_now, onupdate=utc_now)


class SchemaMigration(Base):
    """Reserved relation in the current generation's schema fingerprint."""

    __tablename__ = "schema_migrations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    version = Column(String(50), unique=True, nullable=False)
    applied_at = Column(
        UTCDateTime,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
