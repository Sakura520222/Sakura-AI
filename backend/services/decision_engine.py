"""审查决策引擎"""

from typing import Any

from loguru import logger

from backend.core.branding import append_review_signature, trim_review_sentence_end
from backend.core.config import get_settings, get_strategy_config
from backend.core.config_section_defaults import (
    LEGACY_REVIEW_TEMPLATES,
    STRATEGY_SECTION_DEFAULTS,
)
from backend.core.language_utils import output_text
from backend.models.database import ReviewDecision
from backend.services.ai_reviewer.suggestion_validation import demote_suggestion_fences


class DecisionEngine:
    """审查决策引擎 - 根据AI评分和问题严重程度做出审查决策"""

    def __init__(self):
        """初始化决策引擎"""
        self.policy = self._load_policy()

    def _load_policy(self) -> dict[str, Any]:
        """从配置加载审查策略"""
        try:
            policy = dict(get_strategy_config().config.get("review_policy", {}))

            # 设置默认值
            defaults = {
                "enabled": False,
                "approve_threshold": 8,
                "block_threshold": 4,
                "block_on_critical": True,
                "max_major_issues": 1,
                "enable_idempotency_check": True,
                "ignored_patterns": [],
                "repo_overrides": {},
                "trust_ai_decision": True,
                "ai_decision_block_on_critical": True,
            }

            # 合并配置
            for key, value in defaults.items():
                if key not in policy:
                    policy[key] = value

            logger.info(f"审查策略配置加载成功: enabled={policy['enabled']}")
            return policy

        except Exception as e:
            logger.error(f"加载审查策略配置失败: {e}")
            # 返回默认配置
            return {
                "enabled": False,
                "approve_threshold": 8,
                "block_threshold": 4,
                "block_on_critical": True,
                "max_major_issues": 1,
                "enable_idempotency_check": True,
                "ignored_patterns": [],
                "repo_overrides": {},
                "trust_ai_decision": True,
                "ai_decision_block_on_critical": True,
            }

    def _get_repo_policy(self, repo_full_name: str) -> dict[str, Any]:
        """获取特定仓库的策略配置"""
        # 检查是否有仓库级别的覆盖配置
        repo_overrides = self.policy.get("repo_overrides", {})
        if repo_full_name in repo_overrides:
            repo_config = repo_overrides[repo_full_name]
            logger.info(f"使用仓库专属配置: {repo_full_name}")
            # 合并配置
            policy = self.policy.copy()
            policy.update(repo_config)
            return policy

        return self.policy

    def make_decision(
        self,
        review_result: dict[str, Any],
        repo_full_name: str,
        *,
        output_language: str | None = None,
    ) -> tuple[ReviewDecision, str]:
        """根据审查结果做出决策

        Args:
            review_result: AI审查结果
            repo_full_name: 仓库全名（用于获取特定配置）

        Returns:
            (决策类型, 决策理由)
        """
        try:
            # 获取该仓库的策略
            policy = self._get_repo_policy(repo_full_name)

            # 检查是否启用自动批准
            if not policy.get("enabled", False):
                return ReviewDecision.COMMENT, ""

            # 主 PR 审查只信任已通过结构化协议校验的评分。
            score = review_result.get("overall_score")
            if score is None:
                logger.warning("缺少已验证评分，降级为人工复审")
                return (
                    ReviewDecision.COMMENT,
                    output_text(
                        "缺少有效的结构化评分，建议人工复审",
                        "The structured score is missing or invalid; manual review is required",
                        language=output_language,
                    ),
                )

            issues = review_result.get("issues", {})

            critical_count = len(issues.get("critical", []))
            major_count = len(issues.get("major", []))
            minor_count = len(issues.get("minor", []))
            suggestion_count = len(issues.get("suggestions", []))

            logger.info(
                f"决策分析: score={score}, "
                f"critical={critical_count}, major={major_count}, "
                f"minor={minor_count}, suggestions={suggestion_count}"
            )

            # AI 建议决策路径
            ai_decision = review_result.get("ai_decision")
            ai_decision_reason = review_result.get("ai_decision_reason", "")

            if ai_decision and policy.get("trust_ai_decision", True):
                final_decision, final_reason = self._apply_ai_decision(
                    ai_decision=ai_decision,
                    ai_reason=ai_decision_reason,
                    critical_count=critical_count,
                    policy=policy,
                    output_language=output_language,
                )
                logger.info(
                    f"AI 决策: {ai_decision} → 最终决策: {final_decision.value}"
                )
            else:
                final_decision, final_reason = self._rule_based_decision(
                    score=score,
                    critical_count=critical_count,
                    major_count=major_count,
                    minor_count=minor_count,
                    suggestion_count=suggestion_count,
                    policy=policy,
                    output_language=output_language,
                )
            if final_decision == ReviewDecision.APPROVE:
                evidence = review_result.get("approval_evidence") or {}
                if evidence.get("external_ci_failure"):
                    return ReviewDecision.COMMENT, output_text(
                        "当前提交有失败的 CI 检查。合并前请核实失败原因。",
                        "CI checks failed on this commit. Verify the failures before merging.",
                        language=output_language,
                    )
                if evidence.get("complete") is not True:
                    return ReviewDecision.COMMENT, output_text(
                        "未能核实全部变更，合并前请人工复核。",
                        "Review coverage is incomplete. Check the remaining changes before merging.",
                        language=output_language,
                    )
            return final_decision, final_reason

        except Exception as e:
            logger.opt(exception=True).error(f"决策引擎执行失败: {e}")
            # 出错时默认为COMMENT，避免阻断
            return ReviewDecision.COMMENT, output_text(
                "审查结论无法自动确认。",
                "The review decision could not be verified.",
                language=output_language,
            )

    def _apply_ai_decision(
        self,
        ai_decision: str,
        ai_reason: str,
        critical_count: int,
        policy: dict[str, Any],
        output_language: str | None,
    ) -> tuple[ReviewDecision, str]:
        """处理 AI 建议决策，应用安全护栏

        Args:
            ai_decision: AI 建议的决策
            ai_reason: AI 决策理由
            critical_count: critical 问题数量
            policy: 策略配置

        Returns:
            (最终决策, 决策理由)
        """
        if ai_decision == "request_changes":
            reason = ai_reason or output_text(
                "合并前请修复以下问题。",
                "Address the findings below before merging.",
                language=output_language,
            )
            return (ReviewDecision.REQUEST_CHANGES, reason)

        if ai_decision == "approve":
            # 安全护栏：有 critical issue 时覆盖为 REQUEST_CHANGES
            if critical_count > 0 and policy.get("ai_decision_block_on_critical", True):
                logger.info(
                    f"AI 建议 approve 但存在 {critical_count} 个 critical issue，安全护栏覆盖为 REQUEST_CHANGES"
                )
                return (
                    ReviewDecision.REQUEST_CHANGES,
                    output_text(
                        f"合并前请修复 {critical_count} 个严重问题。",
                        f"Fix the {critical_count} critical findings before merging.",
                        language=output_language,
                    ),
                )
            return (ReviewDecision.APPROVE, ai_reason or "")

        if ai_decision == "comment":
            return (ReviewDecision.COMMENT, ai_reason or "")

        # 未知决策类型，fallback
        logger.warning(f"未知的 AI 决策类型: {ai_decision}")
        return (
            ReviewDecision.COMMENT,
            ai_reason or "",
        )

    def _rule_based_decision(
        self,
        score: int,
        critical_count: int,
        major_count: int,
        minor_count: int,
        suggestion_count: int,
        policy: dict[str, Any],
        output_language: str | None,
    ) -> tuple[ReviewDecision, str]:
        """基于规则的决策（原有逻辑，作为 fallback）

        Args:
            score: 代码质量评分
            critical_count: critical 问题数量
            major_count: major 问题数量
            minor_count: minor 问题数量
            suggestion_count: suggestion 问题数量
            policy: 策略配置

        Returns:
            (决策类型, 决策理由)
        """
        # 规则1: Critical问题阻断（一票否决）
        if critical_count > 0 and policy.get("block_on_critical", True):
            return (
                ReviewDecision.REQUEST_CHANGES,
                output_text(
                    f"发现 {critical_count} 个严重问题必须修复后才能合并",
                    f"Found {critical_count} critical issues that must be fixed before merging",
                    language=output_language,
                ),
            )

        # 规则2: 低分阻断
        block_threshold = policy.get("block_threshold", 4)
        if score < block_threshold:
            return (
                ReviewDecision.REQUEST_CHANGES,
                output_text(
                    "请先处理审查发现的问题，再提交复核。",
                    "Resolve the review findings before requesting another review.",
                    language=output_language,
                ),
            )

        # 规则3: 高分批准
        approve_threshold = policy.get("approve_threshold", 8)
        max_major = policy.get("max_major_issues", 1)

        if score >= approve_threshold and major_count <= max_major:
            return ReviewDecision.APPROVE, ""

        # 规则4: 中间状态 - 中立评论
        return ReviewDecision.COMMENT, ""

    @staticmethod
    def _format_inline_comment_section(inline_comments: Any) -> str:
        """Format mirrored inline comments without trusting their shape.

        不渲染 section 标题：行内评论并入 <details> 展开块后，每条评论自带
        的 #### 标题已足够定位 / No section heading is rendered; each
        comment's own #### heading suffices once folded into <details>.
        """
        if not inline_comments:
            return ""
        if not isinstance(inline_comments, list):
            inline_comments = [inline_comments]

        inline_parts = []

        for comment in inline_comments:
            if isinstance(comment, dict):
                file_path = str(comment.get("file_path") or "unknown")
                end_line = comment.get("line_number")
                start_line = comment.get("start_line")
                if start_line and end_line and start_line != end_line:
                    location = f"{file_path}:{start_line}-{end_line}"
                elif end_line:
                    location = f"{file_path}:{end_line}"
                else:
                    location = file_path
                severity = str(comment.get("severity", "suggestion"))
                comment_body = str(comment.get("body", ""))
            else:
                location = "unknown"
                severity = "suggestion"
                comment_body = str(comment)

            comment_body = trim_review_sentence_end(comment_body.lstrip())
            if comment_body:
                inline_parts.append(
                    f"#### `{location}` · `{severity}`\n\n{comment_body}"
                )

        return "\n\n".join(inline_parts)

    def format_review_body(
        self,
        decision: ReviewDecision,
        review_result: dict[str, Any],
        decision_reason: str,
        label_results: dict[str, Any] | None = None,
        strategy_name: str = "代码审查",
        template_vars: dict[str, Any] | None = None,
        output_language: str | None = None,
    ) -> str:
        """Render the same review layout for all GitHub publication paths."""
        output_lang = output_language or get_settings().output_language
        english = output_lang == "en"
        template_name = "review_templates_en" if english else "review_templates"
        defaults = STRATEGY_SECTION_DEFAULTS["review_policy"][template_name]
        fallback = defaults[decision.value]
        template = self.policy.get(template_name, {}).get(decision.value, fallback)
        legacy = LEGACY_REVIEW_TEMPLATES[template_name][decision.value]
        if template.strip() == legacy.strip():
            template = fallback

        summary = trim_review_sentence_end(
            (review_result.get("summary") or "").lstrip()
        )
        decision_reason = trim_review_sentence_end(decision_reason.lstrip())
        if decision_reason.casefold() == summary.casefold():
            decision_reason = ""

        inline_section = self._format_inline_comment_section(
            review_result.get(
                "review_body_inline_comments", review_result.get("inline_comments", [])
            )
        )
        issues = review_result.get("issues") or {}
        findings = []
        detail_title = "Review details" if english else "查看审查详情"
        for key, title in (
            ("critical", "Critical issues" if english else "严重问题"),
            ("major", "Major issues" if english else "重要问题"),
            ("minor", "Minor issues" if english else "次要问题"),
            ("suggestions", "Suggestions" if english else "优化建议"),
        ):
            values = [
                trim_review_sentence_end(str(value).lstrip())
                for value in issues.get(key, [])
                if value
            ]
            values = list(
                dict.fromkeys(value for value in values if value and value != summary)
            )
            if values:
                section = "\n".join(f"- {value}" for value in values)
                findings.append(f"### {title}\n\n{section}")
        comment_summary = "\n\n".join(findings)
        detail = "\n\n".join(part for part in (comment_summary, inline_section) if part)
        collapsed = (
            f"<details><summary>{detail_title}</summary>\n\n{detail}\n\n</details>"
            if detail
            else ""
        )
        score = review_result.get("overall_score")

        values = {
            **(template_vars or {}),
            "summary": summary,
            "score": score if score is not None else "N/A",
            "decision_reason": decision_reason,
            "comment_summary": collapsed,
            "strategy_name": strategy_name,
        }
        try:
            body = template.format(**values).strip()
        except KeyError, IndexError, ValueError, AttributeError:
            logger.warning("Invalid PR review template. Using the built-in template.")
            body = fallback.format(**values).strip()
        if inline_section and inline_section not in body:
            inline_detail = (
                f"<details><summary>{detail_title}</summary>\n\n"
                f"{inline_section}\n\n</details>"
            )
            body = "\n\n".join(part for part in (body, inline_detail) if part)
        if label_results:
            from backend.services.label_service import label_service

            label_section = label_service.format_label_results(
                label_results, output_language=output_lang
            )
            if label_section:
                body = "\n\n".join(part for part in (body, label_section) if part)
        return append_review_signature(demote_suggestion_fences(body), english)


def get_decision_engine() -> DecisionEngine:
    """Use current review policy and templates for each publication."""
    return DecisionEngine()
