"""评论服务 - 负责将审查结果发布到GitHub PR"""

import asyncio
import re
from typing import Any

from loguru import logger

from backend.core.branding import append_review_signature
from backend.core.config import get_settings, get_strategy_config
from backend.models.database import ReviewDecision
from backend.services.ai_reviewer.suggestion_validation import (
    demote_suggestion_fences,
    suggestion_preserves_syntax,
)
from backend.services.decision_engine import get_decision_engine


class CommentService:
    """评论服务"""

    def __init__(self):
        pass

    @staticmethod
    def _is_english(output_language: str | None = None) -> bool:
        """判断当前输出语言是否为英文。"""
        effective_language = (
            output_language
            if output_language is not None
            else get_settings().output_language
        )
        return effective_language == "en"

    async def create_placeholder_comment(
        self, pr: Any, strategy: str, output_language: str | None = None
    ) -> Any:
        """创建占位评论（使用 Issue Comment）

        使用 Issue Comment 而不是 PR Review，因为 COMMENT 类型的 review 无法被 dismiss。

        Args:
            pr: GitHub PR 对象
            strategy: 审查策略名称

        Returns:
            GitHub Issue Comment 对象，用于后续删除
        """
        try:
            is_english = self._is_english(output_language)
            placeholder_body = (
                "Review in progress." if is_english else "正在审查此 PR。"
            )

            # 使用 Issue Comment（可编辑、可删除）
            comment = await asyncio.to_thread(pr.create_issue_comment, placeholder_body)

            logger.info(
                f"已创建占位评论到PR: {pr.base.repo.full_name}#{pr.number} "
                f"(Comment ID: {comment.id})"
            )

            return comment

        except Exception as e:
            logger.opt(exception=True).error("创建占位评论时出错: {}", e)
            raise

    async def delete_placeholder_comment(self, comment: Any):
        """删除占位评论

        Args:
            comment: GitHub Issue Comment 对象（占位评论）
        """
        try:
            await asyncio.to_thread(comment.delete)
            logger.info("已删除占位评论 (Comment ID: {})", comment.id)
        except Exception as e:
            logger.opt(exception=True).error("删除占位评论时出错: {}", e)
            # 不抛出异常，因为占位评论删除失败不应影响主流程

    async def update_review(
        self,
        comment: Any,
        review_result: dict[str, Any],
        strategy: str,
        pr: Any = None,
        label_results: dict[str, Any] | None = None,
        analysis: Any = None,
        output_language: str | None = None,
    ):
        """更新已有的审查评论

        使用删除占位 comment + 创建正式 PR Review 的策略。
        如果有行内评论，会使用批量创建行内评论的方法。

        Args:
            comment: GitHub Issue Comment 对象（占位评论）
            review_result: AI 审查结果
            strategy: 审查策略名称
            pr: GitHub PR 对象
            label_results: 标签应用结果（可选）
            analysis: PR 分析结果（包含 diff 安全区）
            output_language: 输出语言（可选，None 时使用全局配置）
        """
        try:
            # 检查是否有行内评论
            # NOTE: 行内评论开关检查已移至 review_worker._make_and_submit_decision()
            # 此方法当前未被 review_worker 调用（worker 走 submit_review_with_inline_comments 路径）
            # 保留此方法供未来可能的调用者使用
            inline_comments = review_result.get("inline_comments", [])

            if pr:
                try:
                    # 1. 删除占位 comment
                    await asyncio.to_thread(comment.delete)
                    logger.info("已删除占位评论 (Comment ID: {})", comment.id)

                    # 2. 构建整体评论内容
                    review_body = self._format_comment(
                        review_result,
                        strategy,
                        label_results,
                        output_language=output_language,
                    )

                    # 3. 根据是否有行内评论选择不同的创建方式
                    if inline_comments:
                        # 使用批量创建行内评论的方法
                        logger.info(
                            "发现 {} 条行内评论，使用批量创建",
                            len(inline_comments),
                        )

                        # 验证和过滤行内评论（使用 Diff 安全区）
                        validated_comments = self._validate_inline_comments(
                            inline_comments, analysis
                        )

                        if len(validated_comments) < len(inline_comments):
                            filtered_count = len(inline_comments) - len(
                                validated_comments
                            )
                            logger.info("过滤掉 {} 条无效的行内评论", filtered_count)

                        # 只有当有有效评论时才创建 review
                        if validated_comments:
                            review = await self.create_batch_inline_comments(
                                pr,
                                validated_comments,
                                overall_body=review_body,
                                output_language=output_language,
                            )
                            logger.info(
                                "已创建带行内评论的审查 (Review ID: {})",
                                review.id,
                            )
                        else:
                            # 所有评论都被过滤，降级为普通 review
                            logger.info("所有行内评论都被过滤，创建普通 review")
                            review = await asyncio.to_thread(
                                pr.create_review,
                                body=review_body,
                                event="COMMENT",
                                comments=[],
                            )
                            logger.info("已创建普通审查 (Review ID: {})", review.id)
                    else:
                        # 没有行内评论，创建普通 review
                        review = await asyncio.to_thread(
                            pr.create_review,
                            body=review_body,
                            event="COMMENT",
                            comments=[],
                        )
                        logger.info("已创建正式审查评论 (Review ID: {})", review.id)

                except Exception as e:
                    logger.opt(exception=True).error(
                        "删除评论并创建 review 失败: {}", e
                    )
                    # 降级方案：创建新的普通评论
                    review_body = self._format_comment(
                        review_result,
                        strategy,
                        label_results,
                        output_language=output_language,
                    )
                    await asyncio.to_thread(
                        pr.create_issue_comment,
                        "⚠️ 审查评论更新失败，已降级为普通评论\n\n" + review_body,
                    )
                    logger.info("已降级为普通评论")
            else:
                logger.warning("无法更新评论：没有 PR 对象")

        except Exception as e:
            logger.opt(exception=True).error("更新评论时出错: {}", e)
            raise

    async def update_review_with_error(
        self,
        comment: Any,
        error_message: str,
        pr: Any = None,
        output_language: str | None = None,
    ):
        """将占位评论更新为错误消息

        使用删除占位 comment + 创建错误评论的策略。

        Args:
            comment: GitHub Issue Comment 对象（占位评论）
            error_message: 错误信息
            pr: GitHub PR 对象
        """
        try:
            is_english = self._is_english(output_language)
            title = "Review could not finish" if is_english else "审查未完成"
            error_body = append_review_signature(
                f"## {title}\n\n{error_message.strip()}", is_english
            )

            if pr:
                try:
                    # 1. 删除占位 comment
                    await asyncio.to_thread(comment.delete)
                    logger.info("已删除占位评论 (Comment ID: {})", comment.id)

                    # 2. 创建错误评论
                    await asyncio.to_thread(pr.create_issue_comment, error_body)
                    logger.info("已创建错误评论")

                except Exception as e:
                    logger.opt(exception=True).error(
                        "删除评论并创建错误评论失败: {}", e
                    )
                    # 降级方案：直接创建新的错误评论
                    await asyncio.to_thread(pr.create_issue_comment, error_body)
                    logger.info("已降级为直接创建错误评论")
            else:
                logger.warning("无法更新错误评论：没有 PR 对象")

        except Exception as e:
            logger.opt(exception=True).error("更新错误消息时出错: {}", e)
            # 如果更新失败，尝试记录日志但不中断流程

    async def post_review_comment(
        self,
        pr: Any,
        review_result: dict[str, Any],
        strategy: str,
        output_language: str | None = None,
    ):
        """发布审查评论到PR（使用create_review一次性发布）

        注意：此方法保留用于向后兼容，新代码应使用 create_placeholder_review + update_review
        """
        try:
            # 构建评论内容
            comment_body = self._format_comment(
                review_result, strategy, output_language=output_language
            )

            # 使用 create_review 一次性发布所有评论
            # 这样可以避免触发 GitHub API 频率限制
            await asyncio.to_thread(
                pr.create_review,
                body=comment_body,
                event="COMMENT",  # COMMENT, APPROVE, REQUEST_CHANGES
                comments=[],  # 整体评论，不需要行内评论
            )

            logger.info(
                "成功发布审查评论到PR: {}#{}", pr.base.repo.full_name, pr.number
            )

        except Exception as e:
            logger.opt(exception=True).error("发布评论时出错: {}", e)
            raise

    def _format_comment(
        self,
        review_result: dict[str, Any],
        strategy: str,
        label_results: dict[str, Any] | None = None,
        output_language: str | None = None,
    ) -> str:
        """格式化评论内容"""
        strategy_info = get_strategy_config().get_strategy(strategy)
        return get_decision_engine().format_review_body(
            ReviewDecision.COMMENT,
            review_result,
            "",
            label_results,
            strategy_name=strategy_info.get("name", strategy),
            output_language=output_language,
        )

    async def create_review_comment(self, pr: Any, body: str, event: str = "COMMENT"):
        """创建PR审查评论"""
        try:
            review = await asyncio.to_thread(
                pr.create_review, body=body, event=event, comments=[]
            )
            return review
        except Exception as e:
            logger.error("创建审查评论时出错: {}", e)
            raise

    async def create_inline_comment(
        self, pr: Any, file_path: str, line_number: int, body: str
    ):
        """创建行内评论（单个）"""
        try:
            # 获取commit
            commit = await asyncio.to_thread(pr.head.repo.get_commit, pr.head.sha)

            # 创建行内评论
            comment = await asyncio.to_thread(
                pr.create_review_comment,
                body=demote_suggestion_fences(body),
                path=file_path,
                line=line_number,
                commit_id=commit.sha,
            )
            return comment
        except Exception as e:
            logger.error("创建行内评论时出错: {}", e)
            raise

    async def create_batch_inline_comments(
        self,
        pr: Any,
        inline_comments: list,
        overall_body: str = "",
        output_language: str | None = None,
    ):
        """批量创建行内评论

        使用 GitHub PR Review API 一次性创建多个行内评论

        Args:
            pr: GitHub PR 对象
            inline_comments: 行内评论列表，格式：
                [
                    {
                        "file_path": str,
                        "line_number": int,
                        "body": str,
                        "severity": str
                    }
                ]
            overall_body: 整体评论内容（可选）
            output_language: 输出语言（可选，None 时使用全局配置）

        Returns:
            GitHub Review 对象
        """
        try:
            if not inline_comments:
                logger.info("没有行内评论需要创建")
                return None

            logger.info("开始批量创建 {} 条行内评论", len(inline_comments))
            is_en = self._is_english(output_language)

            # 构建 GitHub API 需要的评论格式
            comments = []
            for comment_data in inline_comments:
                try:
                    # 构建评论内容，包含严重程度标记
                    body = comment_data["body"]
                    severity = comment_data.get("severity", "suggestion")

                    formatted_body = append_review_signature(
                        f"`{severity}`\n\n{demote_suggestion_fences(body)}", is_en
                    )

                    # 构建评论字典
                    comment_dict = {
                        "path": comment_data["file_path"],
                        "line": comment_data["line_number"],
                        "body": formatted_body,
                    }

                    # 如果有起始行号，添加范围支持（跨多行评论）
                    if "start_line" in comment_data:
                        comment_dict["start_line"] = comment_data["start_line"]

                    comments.append(comment_dict)

                except Exception as e:
                    logger.warning(
                        "跳过无效的行内评论数据: {}, 错误: {}", comment_data, e
                    )
                    continue

            if not comments:
                logger.warning("没有有效的行内评论可创建")
                return None

            # 使用 create_review 一次性创建所有评论
            review = await asyncio.to_thread(
                pr.create_review,
                body=overall_body or ("Code review" if is_en else "代码审查"),
                event="COMMENT",
                comments=comments,
            )

            logger.info("成功批量创建 {} 条行内评论", len(comments))
            return review

        except Exception as e:
            # "剥茧抽丝"式错误日志
            logger.error("批量创建行内评论时出错: {}", e)

            # 尝试捕获 GithubException 的详细信息
            try:
                if hasattr(e, "status") and hasattr(e, "data"):
                    logger.error("GitHub API 错误详情:")
                    logger.error("  - Status: {}", e.status)
                    logger.error("  - Data: {}", e.data)
                    if isinstance(e.data, dict):
                        logger.error("  - Message: {}", e.data.get("message", "N/A"))
                        logger.error("  - Errors: {}", e.data.get("errors", "N/A"))
                else:
                    logger.error("异常类型: {}", type(e).__name__)
                    logger.error("异常信息: {}", e)
            except Exception as log_error:
                logger.error("无法解析详细错误信息: {}", log_error)

            # 打印评论数据用于调试
            logger.error("失败的评论数量: {}", len(inline_comments))
            for i, comment in enumerate(inline_comments[:3], 1):  # 只打印前3条
                logger.error(
                    "  评论 {}: {}:{}", i, comment["file_path"], comment["line_number"]
                )

            raise

    def _validate_inline_comments(
        self, inline_comments: list, analysis: Any, *, source_repo: Any = None
    ) -> list:
        """验证行内评论，过滤掉无效的评论

        使用 Diff 安全区白名单验证行号，并智能匹配文件路径。

        Args:
            inline_comments: AI 给出的行内评论列表
            analysis: PR 分析结果（包含 changed_lines_map）

        Returns:
            验证通过的行内评论列表
        """
        if not analysis or not analysis.changed_lines_map:
            logger.warning("没有 Diff 安全区数据，跳过验证")
            return [
                {**comment, "body": demote_suggestion_fences(comment.get("body", ""))}
                for comment in inline_comments
            ]

        validated = []
        changed_lines_map = analysis.changed_lines_map
        head_sha = getattr(analysis, "head_sha", None)
        pinned_source = (
            bool(head_sha) and getattr(source_repo, "commit_sha", None) == head_sha
        )
        sources: dict[str, str | None] = {}
        verified_spans: dict[str, list[tuple[int, int]]] = {}

        # 构建 PR 中的文件路径集合（用于智能匹配）
        pr_files = set(changed_lines_map.keys())

        for comment in inline_comments:
            file_path = comment.get("file_path", "")
            line_number = comment.get("line_number")

            # 1. 智能路径匹配
            matched_path = self._match_file_path(file_path, pr_files)

            if not matched_path:
                logger.warning("文件路径无法匹配: {}，跳过该评论", file_path)
                continue

            # 2. 验证行号是否在 Diff 安全区内
            allowed_lines = changed_lines_map.get(matched_path, set())

            if type(line_number) is not int or line_number not in allowed_lines:
                logger.warning(
                    f"行号 {line_number} 不在 Diff 安全区内 "
                    f"(文件: {matched_path}, 允许的行号: {sorted(allowed_lines)[:5]}...)"
                )
                continue

            # 3. 普通评论可以降级到单行，代码替换必须保留原范围。
            start_line = comment.get("start_line")
            hunks = (analysis.hunk_boundaries or {}).get(matched_path, [])
            valid_start = type(start_line) is int and 0 < start_line < line_number
            same_hunk = valid_start and any(
                lower <= start_line <= line_number <= upper for lower, upper in hunks
            )
            keep_range = (
                valid_start and start_line in allowed_lines and (not hunks or same_hunk)
            )
            exact_span = (
                start_line is None
                or (type(start_line) is int and start_line == line_number)
                or (
                    same_hunk
                    and all(
                        line in allowed_lines
                        for line in range(start_line, line_number + 1)
                    )
                )
            )

            # 4. 构建验证通过的评论副本（不修改原始数据）
            body = comment.get("body", "")
            advisory = demote_suggestion_fences(body)
            validated_comment = {
                "file_path": matched_path,
                "line_number": line_number,
                "body": advisory,
                "severity": comment.get("severity", "suggestion"),
            }
            if keep_range:
                validated_comment["start_line"] = start_line
            if (
                advisory != body
                and pinned_source
                and exact_span
                and matched_path == file_path
            ):
                first_line = start_line if keep_range else line_number
                spans = verified_spans.setdefault(matched_path, [])
                if not any(
                    first_line <= last and line_number >= first for first, last in spans
                ):
                    if matched_path not in sources:
                        sources[matched_path] = self._read_suggestion_source(
                            source_repo, head_sha, matched_path
                        )
                    source = sources[matched_path]
                    if source is not None:
                        candidate = {**validated_comment, "body": body}
                        syntax_ok = suggestion_preserves_syntax(
                            body, matched_path, source, first_line, line_number
                        )
                        if not syntax_ok:
                            self._realign_suggestion_indentation(candidate, analysis)
                            if candidate["body"] != body:
                                syntax_ok = suggestion_preserves_syntax(
                                    candidate["body"],
                                    matched_path,
                                    source,
                                    first_line,
                                    line_number,
                                )
                        if syntax_ok:
                            validated_comment = candidate
                            spans.append((first_line, line_number))
            validated.append(validated_comment)
            logger.debug("验证通过: {}:{}", matched_path, line_number)

        return validated

    @staticmethod
    def _read_suggestion_source(repo: Any, head_sha: str, path: str) -> str | None:
        try:
            entry = repo.get_contents(path, ref=head_sha)
            blob = getattr(entry, "decoded_content", None)
            if isinstance(blob, bytes):
                return blob.decode("utf-8-sig")
        except (OSError, RuntimeError, ValueError):
            logger.debug("Could not read the pinned source for suggestion validation")
        return None

    def _realign_suggestion_indentation(self, comment: dict, analysis: Any) -> None:
        """一键应用 suggestion 块的缩进兜底（原地修改 comment["body"]）。

        GitHub 渲染 suggestion 块时逐字替换被评论的代码行：块内写什么缩进，应用
        后就是什么缩进。当 AI 在 SUGGESTION 里输出顶格代码（丢失原代码缩进）时，
        一键应用会破坏代码缩进。这里在无破坏的前提下按原代码起始行缩进补齐：
        仅当 suggestion 块的最小缩进小于原代码起始行缩进时，把差值补到每一行，
        保持内部相对缩进不变。

        若缺少原代码缩进信息（如该行不在 diff 内，或 analysis 未升级），安全跳过，
        原样保留，绝不破坏 AI 写下的正确缩进。
        """
        indent_map = getattr(analysis, "original_indent_map", None) or {}
        file_indent = indent_map.get(comment.get("file_path")) or {}
        if not file_indent:
            return

        body = comment.get("body", "")
        match = re.search(r"```suggestion\n(.*?)\n```", body, re.DOTALL)
        if not match:
            return  # overall finding 的文本建议等，无 suggestion 代码块

        start_line = comment.get("start_line") or comment.get("line_number")
        base_indent = file_indent.get(start_line)
        if not base_indent:
            return  # 该行无原代码缩进信息，无法对齐，原样保留

        code = match.group(1)
        code_lines = code.split("\n")
        non_blank = [ln for ln in code_lines if ln.strip()]
        if not non_blank:
            return
        min_indent = min(len(ln) - len(ln.lstrip(" \t")) for ln in non_blank)
        base_len = len(base_indent)
        if base_len <= min_indent:
            return  # 缩进未丢失（AI 已写对或更深），原样保留

        # 补齐差值：与原代码缩进字符一致（空格或制表符），空行保持空白
        pad_char = "\t" if "\t" in base_indent else " "
        pad = pad_char * (base_len - min_indent)
        realigned = "\n".join((pad + ln) if ln.strip() else ln for ln in code_lines)
        comment["body"] = body[: match.start(1)] + realigned + body[match.end(1) :]

    def _match_file_path(self, ai_path: str, pr_files: set) -> str | None:
        """智能匹配文件路径

        处理 AI 可能给出的路径与 PR 中实际路径不一致的情况。

        Args:
            ai_path: AI 给出的文件路径
            pr_files: PR 中的文件路径集合

        Returns:
            匹配的文件路径，如果找不到则返回 None
        """
        # 1. 完全匹配
        if ai_path in pr_files:
            return ai_path

        # 2. 尝试去掉前缀（如 backend/）
        # 处理 AI 输出 "backend/config.py" 但 PR 中只有 "config.py" 的情况
        parts = ai_path.split("/")
        for i in range(len(parts)):
            test_path = "/".join(parts[i:])
            if test_path in pr_files:
                logger.debug("路径匹配: {} -> {}", ai_path, test_path)
                return test_path

        # 3. 尝试添加常见前缀
        common_prefixes = ["backend/", "src/", "app/", "lib/"]
        for prefix in common_prefixes:
            test_path = prefix + ai_path
            if test_path in pr_files:
                logger.debug("路径匹配: {} -> {}", ai_path, test_path)
                return test_path

        # 4. 文件名匹配（最后手段）
        filename = ai_path.split("/")[-1]
        matches = [f for f in pr_files if f.endswith(filename)]

        if len(matches) == 1:
            logger.debug("路径匹配: {} -> {} (通过文件名)", ai_path, matches[0])
            return matches[0]
        elif len(matches) > 1:
            logger.warning("文件名 {} 匹配到多个文件: {}，跳过", filename, matches)

        logger.warning("无法匹配文件路径: {}", ai_path)
        return None

    def format_file_review(
        self, file_path: str, review_text: str, line_number: int | None = None
    ) -> str:
        """格式化文件审查评论"""
        comment = f"## `{file_path}`\n\n"
        if line_number:
            comment += f"**行号**: {line_number}\n\n"
        comment += review_text
        return comment
