"""GitHub 文件写入服务 / GitHub file write service

使用 PyGithub Contents API 将文件提交回仓库，
用于 .sakura/ 记忆系统等需要写入文件到仓库的场景。
当仓库分支保护禁止直接提交时，自动回退为创建分支 + PR + 尝试合并。

Uses PyGithub's Contents API to commit files back to repositories,
for scenarios like the .sakura/ memory system. Falls back to creating
a branch + PR + auto-merge when branch protection blocks direct commits.
"""

import asyncio
import base64
import re

from github.GithubException import GithubException, UnknownObjectException
from github.Requester import Requester
from loguru import logger

from backend.core.log_sanitizer import sensitive_log_scope
from backend.core.time_service import filename_timestamp

_CREATE_COMMIT = """
mutation SakuraChatCommit($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    clientMutationId
    ref { name prefix repository { nameWithOwner } }
    commit { oid }
  }
}
"""
_HEAD_MISMATCH = {"STALE_DATA", "EXPECTED_HEAD_OID_MISMATCH"}
_DEFINITE_REJECTION = {"FORBIDDEN", "NOT_FOUND", "UNPROCESSABLE", "VALIDATION"}


class GitHubWriteService:
    """GitHub 文件写入服务 / GitHub file write service"""

    SAKURA_BRANCH_PREFIX = "sakura-memory"

    def __init__(self):
        """初始化 / Initialize"""
        logger.info("GitHubWriteService initialized")

    @staticmethod
    def inspect_commit_target(repo, branch: str, expected_head: str) -> str:
        """Resolve a non-default branch, using GitHub's exact Git ref identity."""
        default = repo.default_branch
        if not default or branch == default:
            raise ValueError("chat_commit_default_branch")
        try:
            ref = repo.get_git_ref(f"heads/{branch}")
        except UnknownObjectException:
            raise ValueError("chat_head_changed") from None
        if (
            ref.ref != f"refs/heads/{branch}"
            or ref.object.type != "commit"
            or ref.object.sha != expected_head
            or not ref.node_id
        ):
            raise ValueError("chat_head_changed")
        return ref.node_id

    @staticmethod
    def _check_regular_paths(repo, expected_head: str, files: list[dict]) -> None:
        tree_sha = repo.get_git_commit(expected_head).tree.sha
        cached_trees = {}
        for file in files:
            parts = file["path"].split("/")
            current = tree_sha
            for index, name in enumerate(parts):
                if current not in cached_trees:
                    tree = repo.get_git_tree(current)
                    if tree.truncated:
                        raise ValueError("chat_commit_tree_unavailable")
                    cached_trees[current] = {entry.path: entry for entry in tree.tree}
                entry = cached_trees[current].get(name)
                if entry is None:
                    if file["content"] is None:
                        raise ValueError("chat_commit_path_missing")
                    break
                if index == len(parts) - 1:
                    if entry.type != "blob" or entry.mode not in {"100644", "100755"}:
                        raise ValueError("chat_commit_path_type")
                else:
                    if entry.type != "tree":
                        raise ValueError("chat_commit_path_type")
                    current = entry.sha

    def commit_at_expected_head(
        self,
        client,
        *,
        repository: str,
        repository_id: int,
        username: str,
        branch: str,
        expected_head: str,
        message: str,
        files: list[dict],
        intent_id: str,
    ) -> dict[str, str]:
        """Publish one approved commit with the actor's own GitHub authorization."""
        auth = client.requester.auth
        if auth is None:
            raise ValueError("chat_commit_user_access_required")
        additions, deletions = [], []
        for file in files:
            path, content = file["path"], file["content"]
            if content is None:
                deletions.append({"path": path})
            else:
                additions.append(
                    {
                        "path": path,
                        "contents": base64.b64encode(content.encode()).decode("ascii"),
                    }
                )
        with sensitive_log_scope(
            auth.token,
            message,
            *(file["path"] for file in files),
            *(file["content"] for file in files if file["content"]),
            *(file["contents"] for file in additions if file["contents"]),
        ):
            try:
                if client.get_user().login.casefold() != username.casefold():
                    raise ValueError("chat_commit_user_access_required")
                repo = client.get_repo(repository_id)
                if (
                    repo.id != repository_id
                    or repo.full_name.casefold() != repository.casefold()
                ):
                    raise ValueError("chat_repository_changed")
                self._check_regular_paths(repo, expected_head, files)
                # Refresh repository configuration (including the default branch)
                # just before the provider's atomic ref and head comparison.
                repo = client.get_repo(repository_id)
                if (
                    repo.id != repository_id
                    or repo.full_name.casefold() != repository.casefold()
                ):
                    raise ValueError("chat_repository_changed")
                identity = self.inspect_commit_target(repo, branch, expected_head)
            except GithubException as exc:
                raise ValueError(
                    "chat_repository_denied"
                    if exc.status in {401, 403, 404}
                    else "chat_github_unavailable"
                ) from None
            params = {
                "input": {
                    "branch": {"id": identity},
                    "expectedHeadOid": expected_head,
                    "message": {"headline": message},
                    "fileChanges": {"additions": additions, "deletions": deletions},
                    "clientMutationId": intent_id,
                }
            }
            # PyGithub's default retry policy includes POST. An ambiguous
            # mutation must reach Chat's reconciliation state after one attempt.
            requester = Requester(**(client.requester.kwargs | {"retry": 0}))
            try:
                _, response = requester.requestJsonAndCheck(
                    "POST",
                    requester.graphql_url,
                    input={"query": _CREATE_COMMIT, "variables": params},
                )
            except GithubException as exc:
                if exc.status in {401, 403, 404, 422}:
                    raise ValueError("chat_commit_rejected") from None
                raise RuntimeError("GitHub did not confirm the commit") from None
            except Exception:
                raise RuntimeError("GitHub did not confirm the commit") from None
            finally:
                requester.close()
            return self._commit_result(response, repository, branch, intent_id)

    @staticmethod
    def _commit_result(
        response: dict, repository: str, branch: str, intent_id: str
    ) -> dict[str, str]:
        payload = (response.get("data") or {}).get("createCommitOnBranch")
        if not payload:
            errors = response.get("errors", [])
            if errors and all(
                isinstance(error, dict) and error.get("type") in _HEAD_MISMATCH
                for error in errors
            ):
                raise ValueError("chat_head_changed")
            if errors and all(
                isinstance(error, dict) and error.get("type") in _DEFINITE_REJECTION
                for error in errors
            ):
                raise ValueError("chat_commit_rejected")
            raise RuntimeError("GitHub did not confirm the commit")
        commit = payload.get("commit") or {}
        sha = commit.get("oid")
        ref = payload.get("ref") or {}
        if (
            payload.get("clientMutationId") != intent_id
            or ref.get("name") != branch
            or ref.get("prefix") != "refs/heads/"
            or ((ref.get("repository") or {}).get("nameWithOwner") or "").casefold()
            != repository.casefold()
            or not isinstance(sha, str)
            or re.fullmatch(r"[0-9a-f]{40}", sha) is None
        ):
            raise RuntimeError("GitHub did not confirm the commit")
        return {
            "branch": branch,
            "sha": sha,
            "url": f"https://github.com/{repository}/commit/{sha}",
        }

    async def commit_files(
        self,
        repo,
        files: dict,
        message: str,
        branch: str | None = None,
    ) -> str:
        """通过 Contents API 提交多个文件到仓库

        先尝试直接提交到目标分支；若遇到分支保护规则（409），
        自动回退为创建新分支 + PR + 尝试合并。

        Args:
            repo: PyGithub Repository 对象
            files: {文件路径: 文件内容} 的字典
            message: 提交信息
            branch: 目标分支，默认使用仓库默认分支

        Returns:
            最后一个提交的 SHA
        """
        if not files:
            raise ValueError("No files to commit")

        if branch is None:
            branch = await self.get_default_branch(repo)

        # 尝试直接提交 / Try direct commit first
        try:
            last_sha = None
            for path, content in files.items():
                last_sha = await self._commit_single_file(
                    repo,
                    path,
                    content,
                    message,
                    branch,
                )
            logger.info(
                "Committed {} file(s) directly to {}:{} -> {}",
                len(files),
                repo.full_name,
                branch,
                last_sha[:8] if last_sha else "unknown",
            )
            return last_sha or ""
        except GithubException as e:
            if e.status != 409:
                raise

        # 409: 分支保护 → 回退到 PR / Branch protection → fallback to PR
        logger.info(
            "Branch protection (409) on {}:{}, falling back to PR",
            repo.full_name,
            branch,
        )
        return await self._commit_via_pr(repo, files, message, branch)

    async def _commit_single_file(
        self,
        repo,
        path: str,
        content: str,
        message: str,
        branch: str,
    ) -> str:
        """提交单个文件（自动判断创建或更新）/ Commit a single file"""

        def _sync() -> str:
            try:
                existing = repo.get_contents(path, ref=branch)
                if isinstance(existing, list):
                    raise ValueError(f"Path {path} is a directory")
                result = repo.update_file(
                    path=path,
                    message=message,
                    content=content,
                    sha=existing.sha,
                    branch=branch,
                )
            except UnknownObjectException:
                result = repo.create_file(
                    path=path,
                    message=message,
                    content=content,
                    branch=branch,
                )

            commit_obj = result.get("commit") if isinstance(result, dict) else None
            if commit_obj is None:
                raise RuntimeError(
                    f"create_file/update_file returned no commit for {path}"
                )
            return commit_obj.sha

        sha = await asyncio.to_thread(_sync)
        logger.info("Committed {} -> {}", path, sha[:8])
        return sha

    async def _commit_to_branch(
        self,
        repo,
        files: dict,
        message: str,
        branch: str,
    ) -> str:
        """提交文件到指定分支（不创建 PR）/ Commit files to an existing branch"""
        if not files:
            raise ValueError("files must not be empty")

        def _sync() -> str:
            last_sha = None
            for path, content in files.items():
                try:
                    existing = repo.get_contents(path, ref=branch)
                    if isinstance(existing, list):
                        raise ValueError(f"Path {path} is a directory")
                    result = repo.update_file(
                        path=path,
                        message=message,
                        content=content,
                        sha=existing.sha,
                        branch=branch,
                    )
                except UnknownObjectException:
                    result = repo.create_file(
                        path=path,
                        message=message,
                        content=content,
                        branch=branch,
                    )
                commit_obj = result.get("commit") if isinstance(result, dict) else None
                if commit_obj is None:
                    raise RuntimeError(
                        f"create_file/update_file returned no commit for {path}"
                    )
                last_sha = commit_obj.sha
            return last_sha

        sha = await asyncio.to_thread(_sync)
        logger.info(
            "Appended {} file(s) to {}:{} -> {}",
            len(files),
            repo.full_name,
            branch,
            sha[:8] if sha else "unknown",
        )
        return sha

    async def _commit_via_pr(
        self,
        repo,
        files: dict,
        message: str,
        base_branch: str,
    ) -> str:
        """通过创建分支 + PR + 尝试合并来提交文件 / Commit via branch + PR + auto-merge"""

        # 查找已有未合并分支 / Check for existing open sakura PR branch
        found = await self._find_open_sakura_branch(repo, base_branch=base_branch)

        if found:
            existing_branch, _ = found
            logger.info(
                "Found existing open branch {} for {}, appending commits",
                existing_branch,
                repo.full_name,
            )
            return await self._commit_to_branch(
                repo,
                files,
                message,
                existing_branch,
            )

        # 无已有分支 → 创建新分支 + PR / No existing branch → create new
        timestamp = filename_timestamp()
        new_branch = f"{self.SAKURA_BRANCH_PREFIX}/{timestamp}"

        def _sync() -> str:
            # 1. 从 base branch 创建新分支 / Create branch from base
            ref = repo.get_git_ref(f"heads/{base_branch}")
            base_sha = ref.object.sha
            repo.create_git_ref(ref=f"refs/heads/{new_branch}", sha=base_sha)
            logger.info(
                "Created branch {} from {}:{}",
                new_branch,
                repo.full_name,
                base_branch,
            )

            # 2. 提交文件到新分支 / Commit files to new branch
            last_sha = None
            for path, content in files.items():
                try:
                    existing = repo.get_contents(path, ref=new_branch)
                    if isinstance(existing, list):
                        raise ValueError(f"Path {path} is a directory")
                    result = repo.update_file(
                        path=path,
                        message=message,
                        content=content,
                        sha=existing.sha,
                        branch=new_branch,
                    )
                except UnknownObjectException:
                    result = repo.create_file(
                        path=path,
                        message=message,
                        content=content,
                        branch=new_branch,
                    )
                commit_obj = result.get("commit") if isinstance(result, dict) else None
                if commit_obj:
                    last_sha = commit_obj.sha

            # 3. 创建 PR / Create pull request
            pr_title = message[:72]
            pr_body = (
                "Automated commit by **Sakura AI**.\n\n"
                f"Files: {', '.join(f'`{p}`' for p in files)}"
            )
            pr = repo.create_pull(
                title=pr_title,
                body=pr_body,
                head=new_branch,
                base=base_branch,
            )
            logger.info(
                "Created PR #{}: {} -> {}",
                pr.number,
                new_branch,
                base_branch,
            )

            # 4. 尝试自动合并 / Try auto-merge
            try:
                merge_result = pr.merge(merge_method="merge")
                if merge_result.merged:
                    logger.info(
                        "Auto-merged PR #{} for {}",
                        pr.number,
                        repo.full_name,
                    )
                    # 5. 合并成功后清理分支 / Cleanup branch after merge
                    try:
                        ref = repo.get_git_ref(f"heads/{new_branch}")
                        ref.delete()
                        logger.info("Deleted branch {}", new_branch)
                    except Exception as cleanup_err:
                        logger.debug("Branch cleanup skipped: {}", cleanup_err)
                else:
                    logger.warning(
                        "Auto-merge returned not-merged for PR #{}: {}",
                        pr.number,
                        merge_result.message,
                    )
            except Exception as merge_err:
                logger.warning(
                    "Auto-merge failed for PR #{}, files will be available after manual merge: {}",
                    pr.number,
                    merge_err,
                )

            return last_sha or ""

        try:
            return await asyncio.to_thread(_sync)
        except Exception as e:
            logger.error(
                "Failed to commit via PR to {}:{}: [{}] {}",
                repo.full_name,
                base_branch,
                type(e).__name__,
                e,
            )
            raise

    async def read_file(self, repo, path: str, ref: str | None = None) -> str | None:
        """从仓库读取文件内容 / Read file content from repository"""

        def _sync() -> str | None:
            kwargs = {}
            if ref is not None:
                kwargs["ref"] = ref
            content_file = repo.get_contents(path, **kwargs)
            if isinstance(content_file, list):
                logger.warning("Path {} is a directory, not a file", path)
                return None
            decoded = base64.b64decode(content_file.content)
            return decoded.decode("utf-8")

        try:
            return await asyncio.to_thread(_sync)
        except UnknownObjectException:
            logger.debug("File not found: {}", path)
            return None
        except Exception as e:
            logger.error("Failed to read file {}: {}", path, e)
            return None

    async def file_exists(self, repo, path: str, ref: str | None = None) -> bool:
        """检查文件是否存在于仓库中 / Check if a file exists in the repository"""

        def _sync() -> bool:
            kwargs = {}
            if ref is not None:
                kwargs["ref"] = ref
            repo.get_contents(path, **kwargs)
            return True

        try:
            return await asyncio.to_thread(_sync)
        except UnknownObjectException:
            return False
        except Exception as e:
            logger.error("Failed to check file existence {}: {}", path, e)
            return False

    async def get_default_branch(self, repo) -> str:
        """获取仓库默认分支名 / Get the default branch name"""
        try:
            return await asyncio.to_thread(lambda: repo.default_branch)
        except Exception as e:
            logger.warning(
                "Failed to get default branch for {}: {}, falling back to 'main'",
                repo.full_name,
                e,
            )
            return "main"

    async def _find_open_sakura_branch(
        self,
        repo,
        base_branch: str | None = None,
    ) -> tuple | None:
        """查找已有的未合并 sakura 分支 / Find existing open sakura PR branch

        Returns:
            (head_ref, base_ref) 元组，未找到时返回 None
        """

        def _sync() -> tuple | None:
            # NOTE: get_pulls 默认只返回前 30 条，超 30 个 open PR 时可能遗漏
            pulls = repo.get_pulls(state="open")
            for pr in pulls:
                if pr.head.ref.startswith(f"{self.SAKURA_BRANCH_PREFIX}/"):
                    # 校验 base 分支一致性 / Verify base branch matches
                    if base_branch and pr.base.ref != base_branch:
                        logger.warning(
                            "Open sakura PR #{} targets {} but expected {}, skipping",
                            pr.number,
                            pr.base.ref,
                            base_branch,
                        )
                        continue
                    return (pr.head.ref, pr.base.ref)
            return None

        try:
            return await asyncio.to_thread(_sync)
        except Exception as e:
            logger.debug("Failed to search open PRs: {}", e)
            return None

    async def get_sakura_branch(self, repo) -> str | None:
        """获取当前未合并的 sakura 分支名（供读取用）

        Get the open sakura branch name for reading files before merge.
        Returns None if no open sakura PR exists (files are on main).
        """
        found = await self._find_open_sakura_branch(repo)
        return found[0] if found else None


# 模块级单例访问 / Module-level singleton accessor
_github_write_service: GitHubWriteService | None = None


def get_github_write_service() -> GitHubWriteService:
    """获取 GitHubWriteService 单例 / Get GitHubWriteService singleton"""
    global _github_write_service
    if _github_write_service is None:
        _github_write_service = GitHubWriteService()
    return _github_write_service
