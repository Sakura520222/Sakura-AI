"""Agent 专家团队 - PR 创建服务

负责：
1. 将工作区变更 commit 并 push 到 GitHub
2. 通过 GitHub API 创建 Pull Request
3. 处理 commit / push / PR 的完整流程
"""

from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from loguru import logger

from backend.core.branding import SAKURA_AI_REPO_URL
from backend.core.github_app import GitHubAppClient
from backend.models.agent_team_models import AgentTeamSourceType
from backend.services.agent_team.execution import TrustedGitRunner
from backend.services.agent_team.git_workspace_service import _strip_git_credentials
from backend.services.agent_team.tools.file_utils import write_workspace_bytes
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService


def _normalize_git_path(raw_path: str) -> str:
    """归一化 git 输出中的文件路径。"""
    path = raw_path.strip()
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return re.sub(r"/+", "/", path.replace("\\", "/"))


def _decode_git_path(raw_path: str) -> str:
    """解析 git 输出中的文件路径。"""
    path = raw_path.strip()
    if " -> " in path:
        path = path.split(" -> ")[-1].strip()
    return _normalize_git_path(path)


def _decode_git_rename_paths(raw_path: str) -> tuple[str, str] | None:
    """解析 git rename 输出中的旧路径和新路径。"""
    path = raw_path.strip()
    if " -> " not in path:
        return None
    old_path, new_path = path.split(" -> ", 1)
    return _normalize_git_path(old_path), _normalize_git_path(new_path)


@dataclass(frozen=True)
class PRCreationResult:
    """PR 创建结果。"""

    pr_number: int
    pr_url: str
    commit_sha: str
    branch_name: str
    head_sha: str = ""


@dataclass(frozen=True)
class _ApiCommitChange:
    """通过 GitHub API 提交的单个文件变更。"""

    path: str
    mode: str
    content: bytes | None = None
    delete: bool = False


class AgentTeamPRService:
    """Agent PR 创建服务。"""

    def __init__(
        self,
        workspace_service: AgentTeamWorkspaceService | None = None,
    ):
        self.workspace_service = workspace_service or AgentTeamWorkspaceService()

    async def commit_and_push(
        self,
        workspace: str,
        branch_name: str,
        commit_message: str,
        repo_owner: str,
        repo_name: str,
        max_push_retries: int = 2,
        *,
        target_repo_owner: str | None = None,
        target_repo_name: str | None = None,
        target_branch_name: str | None = None,
        expected_head_sha: str | None = None,
        new_branch_base_sha: str | None = None,
        before_reference_write: Callable[[str], Awaitable[None]] | None = None,
        validate_paths: Callable[[list[str]], None] | None = None,
        verified_changes: list[_ApiCommitChange] | None = None,
    ) -> str:
        """将工作区变更通过 GitHub API 提交到远端分支，返回 commit SHA。

        通过 GitHub App installation token 创建提交，保持与记忆系统一致的 bot 身份。
        ``target_repo_*`` 用于 PR_REVIEW 任务直接续写原 PR head（尤其是 fork PR）；
        ``target_branch_name`` 将本地 worktree 分支与远端 PR 分支解耦；
        ``expected_head_sha`` 防止 Agent 工作期间原分支被其他提交推进后覆盖其变更。
        """
        executor = TrustedGitRunner(workspace, self.workspace_service)

        push_repo_owner = target_repo_owner or repo_owner
        push_repo_name = target_repo_name or repo_name
        push_branch_name = target_branch_name or branch_name
        if (target_repo_owner is None) != (target_repo_name is None):
            raise ValueError("提交目标仓库必须同时提供 owner 和 name")
        if not push_branch_name:
            raise ValueError("提交目标分支不能为空")

        # A verified change set must survive publication byte for byte.
        if validate_paths is None and verified_changes is None:
            await self._ensure_gitignore(executor)

        # expected_head_sha 是 direct PR 的 CAS 基线。必须在任何 no-op early
        # return 之前验证本地 HEAD，否则 stale workspace 会被误认为成功。
        base_sha_result = await executor.run_args(["git", "rev-parse", "HEAD"])
        base_sha = base_sha_result.stdout.strip()
        if new_branch_base_sha and (
            expected_head_sha or base_sha.lower() != new_branch_base_sha.lower()
        ):
            raise RuntimeError(
                "Cloud task workspace no longer matches the admitted base"
            )
        if expected_head_sha and base_sha.lower() != expected_head_sha.lower():
            raise RuntimeError(
                "PR head 在 Agent 工作区中已不是触发时版本，请重新触发 /agent"
            )

        # 检查是否有变更
        status_result = await executor.run_args(["git", "status", "--porcelain"])
        if not status_result.stdout.strip():
            if verified_changes:
                raise RuntimeError("Workspace changed after verification")
            logger.info("工作区没有变更，跳过 commit")
            if expected_head_sha:
                await self._verify_expected_remote_head(
                    push_repo_owner,
                    push_repo_name,
                    push_branch_name,
                    expected_head_sha,
                )
            return base_sha

        changes = await self._collect_changes_for_api_commit(executor)
        if verified_changes is not None and changes != verified_changes:
            raise RuntimeError("Workspace changed after verification")
        if not changes:
            logger.info("工作区没有可通过 API 提交的文件，跳过 commit")
            if expected_head_sha:
                await self._verify_expected_remote_head(
                    push_repo_owner,
                    push_repo_name,
                    push_branch_name,
                    expected_head_sha,
                )
            return base_sha
        if new_branch_base_sha and any(
            change.path.casefold().startswith((".github/", ".git/"))
            or change.path.casefold() == ".gitmodules"
            for change in changes
        ):
            raise RuntimeError(
                "Cloud task changed a protected Git or GitHub automation path"
            )
        if validate_paths is not None:
            validate_paths([change.path for change in changes])

        github_app = GitHubAppClient()
        client = await asyncio.to_thread(
            github_app.get_repo_client, push_repo_owner, push_repo_name
        )
        if not client:
            raise RuntimeError(
                f"无法获取 GitHub 客户端: {push_repo_owner}/{push_repo_name}"
            )
        repo = await asyncio.to_thread(
            client.get_repo, f"{push_repo_owner}/{push_repo_name}"
        )

        last_error: str | None = None
        attempts = (
            1 if new_branch_base_sha or before_reference_write else max_push_retries
        )
        for attempt in range(attempts):
            try:
                new_branch_options = (
                    {"new_branch_only": True} if new_branch_base_sha else {}
                )
                if before_reference_write is not None:
                    new_branch_options["before_reference_write"] = (
                        before_reference_write
                    )
                sha = await self._commit_changes_via_api(
                    repo,
                    changes,
                    push_branch_name,
                    commit_message,
                    base_sha,
                    expected_head_sha=expected_head_sha,
                    **new_branch_options,
                )
                break
            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    "GitHub API 提交失败 (attempt {}/{}): {}",
                    attempt + 1,
                    attempts,
                    last_error[:300],
                )
                if attempt >= attempts - 1:
                    raise RuntimeError(
                        f"GitHub API 提交失败（已重试 {attempts} 次）: "
                        f"{last_error[:500] if last_error else 'unknown'}"
                    ) from exc
                await asyncio.sleep(1)

        await self._sync_local_branch_to_commit(
            executor,
            push_branch_name,
            sha,
            credential_token=await asyncio.to_thread(
                self._get_installation_token,
                github_app,
                push_repo_owner,
                push_repo_name,
            ),
            trusted_expected_remote=_strip_git_credentials(repo.clone_url),
        )
        logger.info(
            "Agent API 提交成功: {}:{} @ {}",
            push_repo_owner + "/" + push_repo_name,
            push_branch_name,
            sha[:8],
        )
        return sha

    async def _verify_expected_remote_head(
        self,
        repo_owner: str,
        repo_name: str,
        branch_name: str,
        expected_head_sha: str,
    ) -> None:
        """在 direct PR no-op 路径上执行与提交路径相同的远端 CAS 检查。"""
        from github import GithubException

        github_app = GitHubAppClient()
        client = await asyncio.to_thread(
            github_app.get_repo_client, repo_owner, repo_name
        )
        if not client:
            raise RuntimeError(f"无法获取 GitHub 客户端: {repo_owner}/{repo_name}")
        repo = await asyncio.to_thread(client.get_repo, f"{repo_owner}/{repo_name}")

        def _verify() -> None:
            try:
                ref = repo.get_git_ref(f"heads/{branch_name}")
            except GithubException as exc:
                if exc.status == 404:
                    raise RuntimeError(
                        "PR head 分支不存在，无法确认 no-op 状态"
                    ) from exc
                raise
            if ref.object.sha.lower() != expected_head_sha.lower():
                raise RuntimeError(
                    "PR head 分支已在 Agent 执行期间发生变化，拒绝确认 no-op 状态"
                )

        await asyncio.to_thread(_verify)

    async def _collect_changes_for_api_commit(
        self,
        executor: TrustedGitRunner,
    ) -> list[_ApiCommitChange]:
        """收集工作区中可通过 GitHub API 提交的文件变更。"""
        status_result = await executor.run_args(
            ["git", "status", "--porcelain", "--untracked-files=all"]
        )
        changes: list[_ApiCommitChange] = []
        for line in status_result.stdout.splitlines():
            if len(line) < 4:
                continue
            status_code = line[:2]
            raw_path = line[3:]
            rename_paths = _decode_git_rename_paths(raw_path)
            if "R" in status_code and rename_paths:
                old_path, file_path = rename_paths
                changes.append(
                    _ApiCommitChange(path=old_path, mode="100644", delete=True)
                )
            else:
                file_path = _decode_git_path(raw_path)
            if "D" in status_code:
                changes.append(
                    _ApiCommitChange(path=file_path, mode="100644", delete=True)
                )
                continue
            mode = await self._get_git_file_mode(executor, file_path)
            absolute_path = self.workspace_service.resolve_inside_workspace(
                executor.workspace,
                file_path,
            )
            if not absolute_path.is_file():
                continue
            changes.append(
                _ApiCommitChange(
                    path=file_path,
                    mode=mode,
                    content=absolute_path.read_bytes(),
                )
            )
        return changes

    async def _get_git_file_mode(
        self,
        executor: TrustedGitRunner,
        file_path: str,
    ) -> str:
        """读取 Git 索引中的文件模式，新增文件默认按普通文件处理。"""
        result = await executor.run_args(["git", "ls-files", "-s", "--", file_path])
        line = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        mode = line.split()[0] if line else "100644"
        return mode if mode in {"100644", "100755", "120000"} else "100644"

    async def _commit_changes_via_api(
        self,
        repo,
        changes: list[_ApiCommitChange],
        branch_name: str,
        commit_message: str,
        base_sha: str,
        expected_head_sha: str | None = None,
        *,
        new_branch_only: bool = False,
        before_reference_write: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        """使用 GitHub Git Data API 创建提交，身份由 installation token 决定。"""
        from github import GithubException
        from github.InputGitTreeElement import InputGitTreeElement

        if before_reference_write is not None and not (
            new_branch_only or expected_head_sha
        ):
            raise ValueError("A fenced write requires a new branch or expected head")

        def _prepare():
            ref = None
            if new_branch_only:
                parent_sha = base_sha
            else:
                try:
                    ref = repo.get_git_ref(f"heads/{branch_name}")
                except GithubException as exc:
                    if exc.status != 404:
                        raise
                    if expected_head_sha:
                        raise RuntimeError("PR head 分支不存在，拒绝创建新的替代分支")
                    ref = repo.create_git_ref(
                        ref=f"refs/heads/{branch_name}",
                        sha=base_sha,
                    )
                parent_sha = ref.object.sha
                if (
                    expected_head_sha
                    and parent_sha.lower() != expected_head_sha.lower()
                ):
                    raise RuntimeError(
                        "PR head 分支已在 Agent 执行期间发生变化，拒绝覆盖其他提交"
                    )

            parent = repo.get_git_commit(parent_sha)
            tree_elements = []
            for change in changes:
                if change.delete:
                    tree_elements.append(
                        InputGitTreeElement(
                            path=change.path,
                            mode=change.mode,
                            type="blob",
                            sha=None,
                        )
                    )
                    continue

                content = change.content or b""
                encoded = base64.b64encode(content).decode("ascii")
                blob = repo.create_git_blob(encoded, "base64")
                tree_elements.append(
                    InputGitTreeElement(
                        path=change.path,
                        mode=change.mode,
                        type="blob",
                        sha=blob.sha,
                    )
                )

            tree = repo.create_git_tree(tree_elements, parent.tree)
            commit = repo.create_git_commit(commit_message, tree, [parent])
            return ref, commit.sha

        def _publish(ref, sha):
            if new_branch_only:
                # One atomic ref creation. An existing branch is never
                # adopted or advanced, including after acknowledgement loss.
                repo.create_git_ref(ref=f"refs/heads/{branch_name}", sha=sha)
            else:
                if before_reference_write is not None:
                    ref = repo.get_git_ref(f"heads/{branch_name}")
                    if ref.object.sha.lower() != expected_head_sha.lower():
                        raise RuntimeError(
                            "The original pull request head changed before publication"
                        )
                ref.edit(sha)

        ref, sha = await asyncio.to_thread(_prepare)
        if before_reference_write is not None:
            await before_reference_write(sha)
        await asyncio.to_thread(_publish, ref, sha)
        return sha

    async def _sync_local_branch_to_commit(
        self,
        executor: TrustedGitRunner,
        branch_name: str,
        commit_sha: str,
        credential_token: str | None = None,
        trusted_expected_remote: str | None = None,
    ) -> None:
        """同步本地工作区到 API 创建的远端提交。"""
        fetch_result = await executor.run_args(
            ["git", "fetch", "origin", branch_name],
            credential_token=credential_token,
            trusted_expected_remote=trusted_expected_remote,
        )
        if fetch_result.returncode != 0:
            logger.warning("同步 Agent 远端分支失败: {}", fetch_result.stderr)
            return
        reset_result = await executor.run_args(["git", "reset", "--hard", commit_sha])
        if reset_result.returncode != 0:
            logger.warning("重置 Agent 工作区到 API 提交失败: {}", reset_result.stderr)

    @staticmethod
    def _get_installation_token(
        github_app: GitHubAppClient,
        repo_owner: str,
        repo_name: str,
    ) -> str:
        """读取单次 Git 操作所需 token；不把它写入 remote URL。"""
        try:
            installation = github_app.integration.get_installation(
                owner=repo_owner,
                repo=repo_name,
            )
            access_token = github_app.integration.get_access_token(installation.id)
            return access_token.token
        except Exception:
            return ""

    async def _ensure_gitignore(
        self,
        executor: TrustedGitRunner,
    ) -> None:
        """确保 .gitignore 包含 Agent 工作区不应提交的路径。"""
        excludes = [
            ".venv/",
            "__pycache__/",
            "*.pyc",
            ".pytest_cache/",
            ".mypy_cache/",
            "node_modules/",
        ]
        gitignore_path = executor.workspace / ".gitignore"
        existing = (
            gitignore_path.read_text(encoding="utf-8")
            if gitignore_path.exists()
            else ""
        )
        existing_rules = {line.strip() for line in existing.splitlines()}
        missing = [rule for rule in excludes if rule not in existing_rules]
        if missing:
            append_block = (
                ("\n" if existing and not existing.endswith("\n") else "")
                + "\n".join(missing)
                + "\n"
            )
            write_workspace_bytes(
                gitignore_path, (existing + append_block).encode("utf-8")
            )
            logger.info("已追加 {} 条 .gitignore 规则", len(missing))

    async def create_pull_request(
        self,
        repo_owner: str,
        repo_name: str,
        title: str,
        body: str,
        head_branch: str,
        base_branch: str,
        draft: bool = False,
        max_retries: int = 3,
        *,
        expected_head_sha: str | None = None,
    ) -> PRCreationResult:
        """Create a PR with an optional exact, already-published head."""
        from github import GithubException

        github_app = GitHubAppClient()
        client = await asyncio.to_thread(
            github_app.get_repo_client, repo_owner, repo_name
        )
        if not client:
            raise RuntimeError(f"无法获取 GitHub 客户端: {repo_owner}/{repo_name}")

        repo = await asyncio.to_thread(client.get_repo, f"{repo_owner}/{repo_name}")

        last_error: Exception | None = None
        for attempt in range(max_retries):
            try:
                # 验证 head 分支存在
                try:
                    head_ref = await asyncio.to_thread(repo.get_branch, head_branch)
                except GithubException as branch_err:
                    if branch_err.status == 404:
                        logger.warning(
                            "PR 创建前 head 分支不存在 (attempt {}): {} — 等待后重试",
                            attempt + 1,
                            head_branch,
                        )
                        if attempt < max_retries - 1:
                            await asyncio.sleep(2**attempt)
                            continue
                        raise RuntimeError(
                            f"head 分支在 GitHub 上不存在: {head_branch}"
                        ) from branch_err
                    raise
                if (
                    expected_head_sha
                    and head_ref.commit.sha.lower() != expected_head_sha.lower()
                ):
                    raise RuntimeError(
                        "Draft PR head changed after the cloud task published its commit"
                    )

                pr = await asyncio.to_thread(
                    repo.create_pull,
                    title=title,
                    body=body,
                    head=head_branch,
                    base=base_branch,
                    draft=draft,
                )
                actual_head = getattr(getattr(pr, "head", None), "sha", "") or ""
                if (
                    expected_head_sha
                    and actual_head.lower() != expected_head_sha.lower()
                ):
                    raise RuntimeError(
                        "Draft PR was created with an unexpected head; manual review required"
                    )
                logger.info(
                    "Agent PR 创建成功: #{} {} -> {}",
                    pr.number,
                    head_branch,
                    base_branch,
                )
                return PRCreationResult(
                    pr_number=pr.number,
                    pr_url=pr.html_url,
                    commit_sha="",
                    branch_name=head_branch,
                    head_sha=actual_head,
                )
            except GithubException as e:
                last_error = e
                if (
                    e.status == 422
                    and not expected_head_sha
                    and attempt < max_retries - 1
                ):
                    logger.warning(
                        "PR 创建 422 (attempt {}/{}): head={}, base={}, errors={}",
                        attempt + 1,
                        max_retries,
                        head_branch,
                        base_branch,
                        e.data.get("errors") if hasattr(e, "data") else str(e),
                    )
                    await asyncio.sleep(2**attempt)
                    continue
                raise

        raise last_error  # type: ignore[misc]

    async def update_pull_request_body(
        self,
        repo_owner: str,
        repo_name: str,
        pr_number: int,
        body: str,
    ) -> None:
        """通过 GitHub API 更新 Pull Request 描述。"""
        github_app = GitHubAppClient()
        client = github_app.get_repo_client(repo_owner, repo_name)
        if not client:
            raise RuntimeError(f"无法获取 GitHub 客户端: {repo_owner}/{repo_name}")

        repo = client.get_repo(f"{repo_owner}/{repo_name}")

        def _sync() -> None:
            pr = repo.get_pull(pr_number)
            pr.edit(body=body)

        await asyncio.to_thread(_sync)

    @staticmethod
    def _ensure_source_closes(body: str, source_type: str, number: int | None) -> str:
        from backend.services.pr_body import remove_sakura_generated_sections

        issue_origins = {"issue_analysis", "scan_report_issue", "manual_issue"}
        if type(number) is not int or number <= 0:
            return body
        if source_type in issue_origins:
            canonical = f"Closes #{number}"
        elif source_type == AgentTeamSourceType.PR_REVIEW.value:
            canonical = f"Refs #{number}"
        else:
            return body
        fence = None
        for line in remove_sakura_generated_sections(body).splitlines():
            match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
            if match:
                marker, suffix = match.groups()
                if fence is None:
                    fence = marker
                elif (
                    marker[0] == fence[0]
                    and len(marker) >= len(fence)
                    and not suffix.strip()
                ):
                    fence = None
                continue
            if fence is None and line == canonical:
                return body
        with_reference = (
            f"{body.rstrip()}\n\n{canonical}" if body.strip() else canonical
        )
        if (
            fence is not None
            or body.rfind("<!--") > body.rfind("-->")
            or not remove_sakura_generated_sections(with_reference).endswith(canonical)
        ):
            # A malformed body can still swallow a reference appended at EOF.
            return canonical + "\n\n" + body
        return with_reference

    def build_pr_body(
        self,
        task_title: str,
        task_summary: str,
        fullstack_analysis: str,
        fullstack_plan: str,
        review_summary: str,
        iteration_count: int,
        source_type: str,
        source_issue_number: int | None = None,
    ) -> str:
        """构建 PR 描述。"""
        parts = [f"## Summary\n\n{task_summary.strip() or task_title}"]
        for heading, content in (
            ("Changes", fullstack_analysis),
            ("Plan", fullstack_plan),
            ("Review", review_summary),
        ):
            if content.strip():
                parts.append(f"## {heading}\n\n{content.strip()}")

        parts.append(f"---\n\n*[Sakura Agent]({SAKURA_AI_REPO_URL})*")
        return self._ensure_source_closes(
            "\n\n".join(parts), source_type, source_issue_number
        )

    async def generate_pr_body(
        self,
        task_title: str,
        task_summary: str,
        fullstack_analysis: str,
        review_summary: str,
        review_verdict: str,
        review_score: int,
        review_findings: list[dict],
        modified_files: list[str],
        iteration_count: int,
        source_type: str,
        source_issue_number: int | None = None,
        diff_summary: str = "",
        fallback_body: str = "",
    ) -> str:
        """使用辅助 AI 生成结构化的 PR 描述。

        生成失败时回退到 fallback_body（硬编码模板）。
        """
        fallback_body = fallback_body or self.build_pr_body(
            task_title=task_title,
            task_summary=task_summary,
            fullstack_analysis=fullstack_analysis,
            fullstack_plan="",
            review_summary=review_summary,
            iteration_count=iteration_count,
            source_type=source_type,
            source_issue_number=source_issue_number,
        )
        fallback_body = self._ensure_source_closes(
            fallback_body, source_type, source_issue_number
        )
        if not modified_files:
            return fallback_body

        try:
            from backend.services.agent_team.ai_client import (
                create_agent_team_summary_client,
            )

            client, _summary_role, _config = await create_agent_team_summary_client()

            files_text = ", ".join(modified_files)
            findings_text = "\n".join(
                f"[{f.get('severity', 'info')}] {f.get('file', '')}: {f.get('message', '')}"
                for f in review_findings
            )

            system_prompt = (
                "你是一个代码变更总结助手。根据任务描述、代码分析、审查结果和 git diff 统计，"
                "生成一个结构化的 Pull Request 描述。\n\n"
                "要求：\n"
                "- 使用英文撰写主体内容\n"
                "- 生成以下标准段落（使用 ## 标题）：\n"
                "  1. Summary - 用 2-3 句话概括本 PR 的目的和实现方式\n"
                "  2. Changes - 按文件或功能模块列出主要改动，使用无序列表\n"
                "  3. Review Assessment - 概述内部审查结论和关键发现\n"
                "  4. Test plan - 描述如何验证这些更改\n"
                "- 直接以 ## Summary 开始，省略标题、生成说明和任务元数据\n"
                "- 不要使用 emoji\n"
                "- 内容应基于提供的实际数据，不要编造信息\n"
                "- 只返回 markdown 正文，不要用代码块包裹"
            )
            user_prompt = (
                f"任务标题: {task_title}\n"
                f"任务描述: {task_summary}\n"
                f"全栈分析摘要: {fullstack_analysis}\n"
                f"修改文件列表: {files_text}\n"
            )
            if diff_summary:
                user_prompt += f"Git diff 统计:\n{diff_summary}\n"
            user_prompt += (
                f"\n审查结论: {review_verdict or 'N/A'}\n"
                f"审查分数: {review_score}/10\n"
                f"审查摘要: {review_summary}\n"
            )
            if findings_text:
                user_prompt += f"审查发现:\n{findings_text}\n"

            response = await client.call_with_retry(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model="",
                role=_summary_role,
            )

            if not response.choices:
                logger.warning("AI 生成 PR body 返回空结果，使用硬编码模板")
                return fallback_body

            raw = response.choices[0].message.content.strip()
            # 去除可能的 markdown 代码块包裹
            body = re.sub(r"^```\w*\n?", "", raw)
            body = re.sub(r"\n?```$", "", body)
            body = body.strip()

            if not body.startswith("## Summary\n") or len(body) < 100:
                logger.warning("AI 生成的 PR 描述缺少摘要或内容过短，使用默认模板")
                return fallback_body
            return self._ensure_source_closes(body, source_type, source_issue_number)

        except Exception as e:
            logger.warning("AI 生成 PR body 失败，使用硬编码模板: {}", e)
            return fallback_body

    async def generate_pr_title(
        self,
        task_title: str,
        task_summary: str,
        modified_files: list[str],
        review_verdict: str = "",
        issue_number: int | None = None,
    ) -> str:
        """使用辅助 AI 生成自然风格的 PR 标题。

        生成失败时回退到 task_title 原文。
        """
        if not modified_files:
            return task_title

        try:
            from backend.services.agent_team.ai_client import (
                create_agent_team_summary_client,
            )

            client, _summary_role, _config = await create_agent_team_summary_client()

            files_text = ", ".join(modified_files)

            issue_hint = f"\n关联 Issue: #{issue_number}" if issue_number else ""

            system_prompt = (
                "你是一个代码审查助手。根据任务描述和实际修改的文件，"
                "生成一个简洁的 PR 标题。\n\n"
                "要求：\n"
                "- 使用 Conventional Commits 风格：type(scope): description\n"
                "- type 从 feat/fix/refactor/docs/style/test/chore 中选择\n"
                "- scope 可选，表示影响范围\n"
                "- description 用英文，简洁概括实际改动\n"
                "- 不加 emoji，不加句号\n"
                "- 只返回标题文本，不要其他内容"
            )
            user_prompt = (
                f"任务标题: {task_title}\n"
                f"任务描述: {task_summary}\n"
                f"修改文件: {files_text}\n"
                f"审查结论: {review_verdict or 'N/A'}"
                f"{issue_hint}"
            )

            response = await client.call_with_retry(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model="",
                role=_summary_role,
            )

            if not response.choices:
                return task_title

            raw = response.choices[0].message.content.strip()
            # 去除可能的 markdown 代码块包裹
            title = re.sub(r"^```\w*\n?", "", raw)
            title = re.sub(r"\n?```$", "", title)
            title = title.strip().split("\n")[0].strip()

            if not title or len(title) > 200:
                return task_title

            return title

        except Exception as e:
            logger.warning("AI 生成 PR 标题失败，使用原始标题: {}", e)
            return task_title

    async def generate_commit_message(
        self,
        task_title: str,
        task_summary: str,
        modified_files: list[str],
        fullstack_summary: str = "",
        review_feedback: str = "",
        fallback_message: str = "",
    ) -> str:
        """使用辅助 AI 生成 Conventional Commits 风格的提交信息。

        生成失败时回退到 fallback_message。
        """
        if not modified_files:
            return fallback_message or f"feat(agent): {task_title}"

        try:
            from backend.services.agent_team.ai_client import (
                create_agent_team_summary_client,
            )

            client, _summary_role, _config = await create_agent_team_summary_client()

            files_text = ", ".join(modified_files)

            system_prompt = (
                "你是一个代码提交信息生成助手。根据任务描述、实际修改文件和审查反馈，"
                "生成规范的 Git 提交信息。\n\n"
                "要求：\n"
                "- 使用 Conventional Commits 格式\n"
                "- 第一行: type(scope): 简短描述（不超过 72 字符）\n"
                "- type 从 feat/fix/refactor/docs/style/test/chore 中选择\n"
                "- scope 可选，表示影响范围\n"
                "- 空一行后写 body：用 1-3 句英文描述实际改动内容\n"
                "- 如果有审查反馈，在 body 末尾说明本次提交针对的反馈\n"
                "- 不加 emoji\n"
                "- 只返回提交信息文本，不要代码块包裹"
            )
            user_prompt = (
                f"任务标题: {task_title}\n"
                f"任务描述: {task_summary}\n"
                f"修改文件: {files_text}\n"
            )
            if fullstack_summary:
                user_prompt += f"全栈专家总结: {fullstack_summary}\n"
            if review_feedback:
                user_prompt += f"外部审查反馈: {review_feedback}\n"

            response = await client.call_with_retry(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                model="",
                role=_summary_role,
            )

            if not response.choices:
                logger.warning("AI 生成 commit message 返回空结果，使用硬编码模板")
                return fallback_message or f"feat(agent): {task_title}"

            raw = response.choices[0].message.content.strip()
            msg = re.sub(r"^```\w*\n?", "", raw)
            msg = re.sub(r"\n?```$", "", msg).strip()

            if not msg or len(msg) < 10:
                logger.warning("AI 生成的 commit message 过短，使用硬编码模板")
                return fallback_message or f"feat(agent): {task_title}"

            return msg

        except Exception as e:
            logger.warning("AI 生成 commit message 失败，使用硬编码模板: {}", e)
            return fallback_message or f"feat(agent): {task_title}"
