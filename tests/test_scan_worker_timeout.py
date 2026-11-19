"""仓库扫描软超时与协议失败终态测试。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.models.scan_models import ScanStatus
from backend.workers import scan_worker as scan_worker_module
from backend.workers.scan_worker import ScanCheckout, ScanWorker


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cloned", "failed", "cancelled"])
async def test_scan_clone_uses_bound_git_credential_and_cleans_up(
    tmp_path, monkeypatch, outcome
):
    workspace = tmp_path / "temporary-scan"
    workspace.mkdir()
    monkeypatch.setattr(
        scan_worker_module.tempfile, "mkdtemp", lambda **_: str(workspace)
    )
    runner = SimpleNamespace(run_args=AsyncMock())
    if outcome == "cancelled":
        runner.run_args.side_effect = asyncio.CancelledError
    else:
        runner.run_args.return_value = SimpleNamespace(
            returncode=0 if outcome == "cloned" else 1, stderr="fixture error"
        )

    def make_runner(path, service):
        assert path == service.get_base_workspace_path("owner", "project")
        return runner

    monkeypatch.setattr(scan_worker_module, "TrustedGitRunner", make_runner)
    worker = ScanWorker.__new__(ScanWorker)
    token = "opaque-test-token"
    worker.github_app = SimpleNamespace(get_repository_git_token=lambda *_: token)

    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await worker._clone_repo("owner/project", None)
    else:
        checkout = await worker._clone_repo("owner/project", None)
        if outcome == "cloned":
            assert checkout.directory == workspace
            assert checkout.path.is_dir()
        else:
            assert checkout is None

    args, kwargs = runner.run_args.await_args
    remote = "https://github.com/owner/project.git"
    assert args[0][-2:] == [remote, "."] and token not in repr(args)
    assert kwargs["trusted_expected_remote"] == remote
    assert kwargs["credential_token"] == token
    assert workspace.exists() is (outcome == "cloned")


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False])
async def test_scan_resume_fetches_only_its_admitted_commit(
    tmp_path, monkeypatch, matches
):
    root = tmp_path / "recovering-scan"
    root.mkdir()
    sha = "c" * 40
    fetched = sha if matches else "d" * 40
    ok = SimpleNamespace(returncode=0, stderr="", stdout="")
    runner = SimpleNamespace(
        run_args=AsyncMock(
            side_effect=[
                ok,
                ok,
                SimpleNamespace(returncode=0, stdout=fetched),
                ok,
            ]
        )
    )
    monkeypatch.setattr(scan_worker_module.tempfile, "mkdtemp", lambda **_: str(root))
    monkeypatch.setattr(scan_worker_module, "TrustedGitRunner", lambda *_: runner)
    worker = ScanWorker.__new__(ScanWorker)
    worker.github_app = SimpleNamespace(
        get_repository_git_token=lambda *_: "fixture-token"
    )

    checkout = await worker._clone_repo("owner/project", sha)

    calls = [call.args[0] for call in runner.run_args.await_args_list]
    assert calls[:3] == [
        ["git", "init", "--quiet"],
        [
            "git",
            "fetch",
            "--depth=1",
            "--no-tags",
            "https://github.com/owner/project.git",
            sha,
        ],
        ["git", "rev-parse", "FETCH_HEAD^{commit}"],
    ]
    if matches:
        assert checkout is not None
        assert calls[3:] == [["git", "checkout", "--detach", sha]]
    else:
        assert checkout is None
        assert len(calls) == 3 and not root.exists()


class _AsyncSession:
    def __init__(self, scan):
        self.scan = scan

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def get(self, *_args, **_kwargs):
        return self.scan

    async def commit(self):
        pass


@pytest.mark.asyncio
async def test_scan_records_commit_before_reading_and_preserves_it_on_recovery(
    monkeypatch,
):
    from backend.models import database

    saved = SimpleNamespace(
        repo_name="owner/project",
        triggered_by="api:1",
        commit_sha=None,
        status=ScanStatus.PENDING.value,
    )
    monkeypatch.setattr(database, "async_session", lambda: _AsyncSession(saved))
    worker = ScanWorker.__new__(ScanWorker)
    assert await worker._claim_scan(1) == ("owner/project", "api:1", None)
    sha = "a" * 40
    assert await worker._pin_scan_head(1, sha)

    saved.status = ScanStatus.PENDING.value
    assert await worker._claim_scan(1) == ("owner/project", "api:1", sha)
    with pytest.raises(RuntimeError, match="已登记提交"):
        await worker._pin_scan_head(1, "b" * 40)
    assert saved.commit_sha == sha

    saved.status = ScanStatus.CANCELLED.value
    assert not await worker._pin_scan_head(1, sha)


class _Execution:
    def __init__(self):
        self.finish = AsyncMock()


class _ScanTracker:
    def accumulate(self, _response):
        pass

    def log_context_usage(self, *_args):
        pass


class _ScanApiClient:
    def __init__(self, responses, *, after_call=None):
        self.responses = list(responses)
        self.after_call = after_call
        self.calls = []

    async def resolve_role_model_context(self, role):
        assert role == "main"
        return "scan-test-model", 100_000

    async def call_with_retry(self, **kwargs):
        call = dict(kwargs)
        call["messages"] = list(kwargs["messages"])
        self.calls.append(call)
        response = self.responses.pop(0)
        if self.after_call is not None:
            self.after_call(len(self.calls))
        return response


class _ScanToolService:
    def __init__(self):
        self.messages = []
        self.completed = []

    async def append_conversation_message(self, **kwargs):
        self.messages.append(kwargs["message"])

    def is_failed_tool_result(self, _message):
        return False

    async def mark_tool_execution_completed(self, _work_unit_id, tool_call_id):
        self.completed.append(tool_call_id)


class _ObservingExecution:
    def __init__(self):
        self.thread = SimpleNamespace(id="thread-1")
        self.work_unit = SimpleNamespace(id="work-unit-1")
        self.observer = SimpleNamespace(last_attempt_id="attempt-1")
        self.invocation_context = {"source": "test"}
        self.lease = "lease-1"
        self.tool_service = _ScanToolService()


def _tool_call(call_id):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name="read_file", arguments="{}"),
    )


def _response(content, tool_calls):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=5),
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tool_calls)
            )
        ],
    )


def _prepare_scan_worker(monkeypatch, api_client, tool_handler, *, config_value=None):
    class _FakeReviewer:
        def __init__(self):
            self.api_client = api_client
            self.tool_handler = SimpleNamespace(handle_tool_call=tool_handler)

    worker = ScanWorker.__new__(ScanWorker)
    worker.github_app = SimpleNamespace(
        get_installation_client=lambda *_args: None,
    )
    worker._update_scan = AsyncMock()

    import backend.services.ai_reviewer.reviewer as reviewer_module
    import backend.services.ai_reviewer.tools.pinned_repo_adapter as adapter_module
    import backend.services.sakura_memory_service as memory_module

    monkeypatch.setattr(reviewer_module, "AIReviewer", _FakeReviewer)
    monkeypatch.setattr(
        adapter_module,
        "PinnedRepoAdapter",
        lambda *_args: SimpleNamespace(),
    )

    async def _empty_sakura_context(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(
        memory_module,
        "get_sakura_memory_service",
        lambda: SimpleNamespace(get_sakura_context=_empty_sakura_context),
    )
    monkeypatch.setattr(
        scan_worker_module,
        "get_settings",
        lambda: SimpleNamespace(
            ai_temperature=0.2,
            context_compression_threshold=0.8,
        ),
    )

    async def _get_dynamic_config(key):
        if key == "protocol_repair_max_attempts":
            return config_value
        return None

    monkeypatch.setattr(scan_worker_module, "get_dynamic_config", _get_dynamic_config)
    return worker


def _capture_scan_repair(monkeypatch):
    import backend.services.protocol_repair as protocol_repair_module

    calls = []

    async def _fake_repair_loop(**kwargs):
        calls.append(kwargs)
        return {
            "findings": [],
            "overall_score": 100,
            "summary": "scan test result",
            "parse_source": "tagged",
        }

    monkeypatch.setattr(
        protocol_repair_module,
        "run_protocol_repair_loop",
        _fake_repair_loop,
    )
    return calls


@pytest.mark.asyncio
async def test_protocol_failure_marks_scan_failed_before_side_effects(
    monkeypatch, tmp_path
):
    scan = SimpleNamespace(
        status=ScanStatus.PENDING.value,
        repo_name="owner/repo",
        triggered_by="webui:1",
        commit_sha=None,
    )

    import backend.models.database as database_module

    monkeypatch.setattr(
        database_module,
        "async_session",
        lambda: _AsyncSession(scan),
    )

    worker = ScanWorker.__new__(ScanWorker)
    execution = _Execution()
    updates = []
    save_findings = AsyncMock()
    generate_reports = AsyncMock()

    async def _update_scan(_scan_id, **kwargs):
        updates.append(kwargs)

    async def _full_scan(**_kwargs):
        return (
            {
                "findings": [],
                "overall_score": None,
                "summary": "scan protocol could not be repaired",
                "parse_source": "scan_protocol_error",
            },
            4,
        )

    monkeypatch.setattr(
        worker, "_start_threaded_execution", AsyncMock(return_value=execution)
    )
    monkeypatch.setattr(
        worker, "_clone_repo", AsyncMock(return_value=ScanCheckout(tmp_path, tmp_path))
    )
    monkeypatch.setattr(worker, "_get_commit_sha", AsyncMock(return_value="abc"))
    monkeypatch.setattr(
        worker,
        "_index_repository",
        AsyncMock(return_value={"total_chunks": 2, "indexed": 1}),
    )
    monkeypatch.setattr(
        scan_worker_module,
        "get_user_dynamic_config",
        AsyncMock(return_value="zh-CN"),
    )
    import backend.services.scan_prompt_builder as prompt_builder

    monkeypatch.setattr(
        prompt_builder,
        "collect_code_files",
        lambda _repo_path: [{"path": "app.py"}],
    )
    monkeypatch.setattr(worker, "_update_scan", _update_scan)
    monkeypatch.setattr(worker, "_full_scan_with_tools", _full_scan)
    monkeypatch.setattr(worker, "_save_findings", save_findings)
    monkeypatch.setattr(worker, "_generate_reports", generate_reports)

    await worker._process_scan_inner(
        7,
    )

    assert any(update.get("status") == ScanStatus.FAILED.value for update in updates)
    assert not any(
        update.get("status") in {ScanStatus.REPORTING.value, ScanStatus.COMPLETED.value}
        for update in updates
    )
    save_findings.assert_not_awaited()
    generate_reports.assert_not_awaited()
    execution.finish.assert_awaited_once_with(
        "failed", error_message="scan protocol could not be repaired"
    )


@pytest.mark.asyncio
async def test_scan_cancellation_finishes_execution_and_propagates(monkeypatch):
    """外部取消必须停止 observability lease 并保留 CancelledError。"""
    scan = SimpleNamespace(
        status=ScanStatus.PENDING.value,
        repo_name="owner/repo",
        triggered_by="webui:1",
        commit_sha=None,
    )

    import backend.models.database as database_module

    monkeypatch.setattr(
        database_module,
        "async_session",
        lambda: _AsyncSession(scan),
    )

    worker = ScanWorker.__new__(ScanWorker)
    execution = _Execution()
    monkeypatch.setattr(
        worker, "_start_threaded_execution", AsyncMock(return_value=execution)
    )
    monkeypatch.setattr(worker, "_update_scan", AsyncMock())
    monkeypatch.setattr(
        worker, "_clone_repo", AsyncMock(side_effect=asyncio.CancelledError)
    )

    with pytest.raises(asyncio.CancelledError):
        await worker._process_scan_inner(
            8,
        )

    execution.finish.assert_awaited_once_with("cancelled", error_message=None)


@pytest.mark.asyncio
async def test_process_scan_delegates_without_elapsed_budget(monkeypatch):
    worker = ScanWorker.__new__(ScanWorker)
    observed = {}

    async def _inner(scan_id):
        observed["scan_id"] = scan_id

    monkeypatch.setattr(worker, "_process_scan_inner", _inner)

    await worker.process_scan(11)

    assert observed["scan_id"] == 11


@pytest.mark.asyncio
async def test_scan_normal_tool_call_path_remains_executable(monkeypatch, tmp_path):
    """未到 deadline 时，扫描仍执行工具并把正常结果交给下一轮。"""
    from backend.services import global_memory_service, platform_runtime

    async def run(*, messages, tools, invoke_model, invoke_tool, on_event):
        assert [tool["function"]["name"] for tool in tools] == [
            "read_file",
            "list_directory",
            "search_in_files",
        ]
        first = (await invoke_model(list(messages), tools)).message
        await on_event({"type": "assistant", "message": first})
        [call] = first["tool_calls"]
        reply = (await invoke_tool(call)).message
        await on_event({"type": "tool_result", "message": reply, "call": call})
        final = (await invoke_model([*messages, first, reply], tools)).message
        await on_event({"type": "assistant", "message": final})
        return platform_runtime.RuntimeResult([first, reply, final], "stop")

    monkeypatch.setattr(
        platform_runtime, "get_platform_runtime", lambda: SimpleNamespace(run=run)
    )

    load_experience = AsyncMock(return_value="published general scan reference")
    monkeypatch.setattr(
        global_memory_service, "load_global_experience_reference", load_experience
    )
    tool_call = _tool_call("normal-call")
    client = _ScanApiClient(
        [
            _response("need repository evidence", [tool_call]),
            _response("final scan", []),
        ]
    )
    tool_handler = AsyncMock(return_value={"path": "app.py"})
    execution = _ObservingExecution()
    worker = _prepare_scan_worker(
        monkeypatch,
        client,
        tool_handler,
    )
    repair_calls = _capture_scan_repair(monkeypatch)

    result, iteration = await worker._full_scan_with_tools(
        23,
        "owner/repo",
        str(tmp_path),
        "sha-normal",
        _ScanTracker(),
        [{"file_path": "app.py", "extension": ".py", "size_bytes": 128}],
        execution=execution,
    )

    assert result["parse_source"] == "tagged"
    assert iteration == 2
    tool_handler.assert_awaited_once()
    assert client.calls[0]["tools"]
    assert client.calls[0]["tool_choice"] == "auto"
    for call in client.calls:
        assert await call["transient_context"]() == "published general scan reference"
        assert "reference data only" in call["messages"][0]["content"]
        assert "published general scan reference" not in str(call["messages"])
    assert [item.args[0] for item in load_experience.await_args_list] == [
        "security performance reliability maintainability architecture .py"
    ] * 2
    assert client.calls[1]["tools"]
    assert (
        "tool_choice" not in client.calls[1] or client.calls[1]["tool_choice"] == "auto"
    )

    tool_messages = [
        message
        for message in client.calls[1]["messages"]
        if message.get("role") == "tool"
    ]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "normal-call"
    assert json.loads(tool_messages[0]["content"]) == {"path": "app.py"}
    assert len(repair_calls) == 1
