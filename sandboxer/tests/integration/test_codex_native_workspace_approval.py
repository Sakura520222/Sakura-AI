"""Opt-in proof of native approval and direct execution in a Docker workspace."""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.time_service import now_utc
from backend.models import database
from backend.models.agent_team_models import (
    AgentTeamSession,
    AgentTeamTask,
    AgentTeamUserPrompt,
)
from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt, BillingTransaction
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services import codex_provider_control
from backend.services.agent_team import codex_cloud
from backend.services.agent_team.capability_policy import PolicySnapshot
from backend.services.agent_team.codex_approval import decide_approval, pending_approval
from backend.services.agent_team.codex_cloud import CloudCodexAgent, CloudCodexSelection
from backend.services.agent_team.conversation_checkpoint import (
    ConversationCheckpointService,
    NativeExecutionAdmission,
    RuntimeBindingConflict,
)
from backend.services.agent_team.execution import execution_workspace_key
from backend.services.agent_team.iteration_loop import IterationLoopService
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.billing_context import bind_billing_context
from backend.services.billing_service import BillingService
from backend.services.codex_app_server import CodexAppServerSession
from backend.services.codex_deployment import app_codex_enrollment
from backend.services.codex_responses_meter import CodexResponsesRejected
from backend.services.codex_workspace_approval import CodexApprovalDecision
from backend.services.codex_workspace_responses import CodexWorkspaceResponsesRelay
from backend.services.managed_agent_scope import managed_agent_task_is_live
from backend.services.runtime_catalog import ArtifactIdentity, RuntimePin
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sandboxer.src.sakura_ai_sandboxer.config import SandboxdConfig
from sandboxer.src.sakura_ai_sandboxer.managed_provider_broker import (
    ProviderBroker,
    ProviderFrame,
    RegisteredProviderStart,
)
from sandboxer.src.sakura_ai_sandboxer.provider_socket import ProviderSocket
from sandboxer.src.sakura_ai_sandboxer.server import (
    _bind_secure_socket,
    create_deployment_app,
)
from sandboxer.tests.integration.test_codex_native_dynamic_tool_contract import (
    _ANSWER,
    _MODEL,
    _FixtureProvider,
    _native_container,
    _native_process,
    _response_events,
)
from tests.test_agent_native_binding import binding_db as binding_fixture
from tests.test_agent_native_binding import checkpoint, read_binding
from tests.test_billing_usage_attribution import fund_and_price
from tests.test_codex_responses_meter import _CONTEXT, _upstream_candidate
from tests.test_codex_responses_meter import sql_runtime as workspace_billing_fixture
from tests.test_codex_workspace_responses import _Stream

_COMMAND = "printf '%s\\n' CODEX_APPROVAL_OK > approval-evidence.txt"
_CALL_ID = "call_workspace_fixture"
_PATCH = (
    "*** Begin Patch\n"
    "*** Add File: acceptance.md\n"
    "+Verified native workspace edit.\n"
    "*** End Patch"
)
binding_db = binding_fixture
sql_runtime = workspace_billing_fixture


class _Provider(_FixtureProvider):
    def __init__(self, mode: CodexApprovalMode, review_outcome: str | None):
        super().__init__()
        self.mode = mode
        self.review_outcome = review_outcome

    async def exchange(self, request):
        assert request["model"] == _MODEL and request["stream"] is True
        self.requests.append(request)
        if len(self.requests) == 1:
            assert any(tool.get("name") == "exec_command" for tool in request["tools"])
            args = {"cmd": _COMMAND, "workdir": "/workspace", "yield_time_ms": 1000}
            if self.mode != CodexApprovalMode.BYPASS:
                args.update(
                    sandbox_permissions="require_escalated",
                    justification="Write the isolated document fixture",
                )
            return _response_events(
                1,
                {
                    "type": "function_call",
                    "id": "fc_workspace_fixture",
                    "call_id": _CALL_ID,
                    "name": "exec_command",
                    "arguments": json.dumps(args),
                    "status": "completed",
                },
            )
        if len(self.requests) == 2 and self.review_outcome is not None:
            format = request["text"]["format"]
            assert format["type"] == "json_schema"
            assert format["schema"]["properties"]["outcome"]["enum"] == [
                "allow",
                "deny",
            ]
            assert all(item["type"] == "message" for item in request["input"])
            return _response_events(
                2,
                answer=json.dumps(
                    {
                        "risk_level": "low",
                        "user_authorization": "high",
                        "outcome": self.review_outcome,
                        "rationale": "Isolated document fixture",
                    }
                ),
            )
        assert len(self.requests) == (3 if self.review_outcome is not None else 2)
        outputs = [
            item
            for item in request["input"]
            if item.get("type") == "function_call_output"
        ]
        assert [item["call_id"] for item in outputs] == [_CALL_ID]
        return _response_events(2)


class _NativeTransport:
    def __init__(self, process):
        self.process = process

    async def send_line(self, data):
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def receive_line(self, maximum_bytes):
        data = await self.process.stdout.readline()
        assert len(data) <= maximum_bytes
        return data

    async def aclose(self):
        self.process.stdin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "decision", "review_outcome", "writes"),
    [
        (CodexApprovalMode.ASK, CodexApprovalDecision.ACCEPT, None, True),
        (CodexApprovalMode.ASK, CodexApprovalDecision.CANCEL, None, False),
        (CodexApprovalMode.AUTO, None, "allow", True),
        (CodexApprovalMode.AUTO, None, "deny", False),
        (CodexApprovalMode.BYPASS, None, None, True),
    ],
)
async def test_pinned_codex_native_workspace_approval(
    mode, decision, review_outcome, writes, binding_db
):
    image = os.environ.get("SAKURA_CODEX_WORKSPACE_FIXTURE_IMAGE", "")
    if not image or sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("Requires the pinned, isolated Codex workspace fixture on Linux")
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", image)
    provider = _Provider(mode, review_outcome)
    sessions, workspace = binding_db
    service = checkpoint(workspace)
    workspace_key = execution_workspace_key(
        str(workspace), AgentTeamWorkspaceService(workspace.parent)
    )
    pin = RuntimePin(
        artifact_id=1,
        identity=ArtifactIdentity(
            backend="codex_app_server",
            version="0.170.0",
            protocol="jsonl",
            digest=image,
        ),
        admitted_revision=1,
    )
    os.chown(workspace, 65532, 65532)
    workspace.chmod(0o700)
    evidence = workspace / "approval-evidence.txt"
    async with _native_process(image, provider, workspace=workspace) as process:
        session = CodexAppServerSession(_NativeTransport(process))
        approvals = []
        streamed = []
        effects = []

        async def approve(request):
            assert not evidence.exists()
            binding, _ = await read_binding(sessions)
            assert request.thread_id == binding["native_session_id"]
            assert request.turn_id == binding["native_turn_id"]
            assert request.effect.cwd == "/workspace"
            assert "approval-evidence.txt" in request.effect.command
            assert decision in request.decisions
            approvals.append(request)
            return decision

        async def on_started(thread, turn):
            await service.bind_native_turn(
                1, pin, workspace_key, native_session_id=thread, native_turn_id=turn
            )

        async def on_delta(text):
            streamed.append(text)

        async def on_effect(receipt):
            effects.append(receipt)

        try:
            async with asyncio.timeout(35):
                thread = await session.open_workspace_thread(
                    model=_MODEL, approval_mode=mode
                )
                outcome = await session.run_workspace_turn(
                    "Write the fixture document in the selected workspace.",
                    on_started=on_started,
                    on_approval=approve if decision else None,
                    on_delta=on_delta,
                    on_effect=on_effect,
                )
        finally:
            await session.aclose()
        cancelled = decision == CodexApprovalDecision.CANCEL
        assert outcome.thread_id == thread
        assert outcome.status == ("interrupted" if cancelled else "completed")
        binding, _ = await read_binding(sessions)
        assert binding["native_session_id"] == thread
        assert binding["native_turn_id"] == outcome.turn_id
        assert binding["runtime_pin"] == pin.model_dump(mode="json")
        assert "".join(streamed) == ("" if cancelled else _ANSWER)
        assert len(approvals) == int(decision is not None)
        assert evidence.exists() is writes
        if writes:
            assert evidence.read_text() == "CODEX_APPROVAL_OK\n"
            assert len(effects) == 1 and effects[0].status == "completed"
            assert effects[0].exit_code == 0
        elif review_outcome == "deny":
            assert len(effects) == 1 and effects[0].status == "declined"
        assert len(provider.requests) == (
            1 if cancelled else 3 if review_outcome is not None else 2
        )
        assert not provider.failures


@pytest.mark.asyncio
async def test_native_review_meter_releases_each_verified_response_once(
    tmp_path, sql_runtime
):
    image = os.environ.get("SAKURA_CODEX_WORKSPACE_FIXTURE_IMAGE", "")
    if not image or sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("Requires the pinned, isolated Codex workspace fixture on Linux")
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", image)
    factory, engine, _ = sql_runtime
    original = _upstream_candidate()
    candidate = replace(original, model=replace(original.model, model_id=_MODEL))
    price = await fund_and_price(factory, provider=candidate.provider.id, model=_MODEL)
    async with factory() as db:
        await BillingService(db).publish_price(
            candidate.provider.id,
            _MODEL,
            "chat",
            price,
            actor_id=1,
            account_id=candidate.account_id,
        )
        await db.commit()
    workspace = tmp_path / "native"
    workspace.mkdir(mode=0o700)
    os.chown(workspace, 65532, 65532)
    owner = ExecutionOwnership(
        "workspace-fixture-lease", _CONTEXT.operation_id, "agent", "app-fixture", 60
    )
    workspaces = AgentTeamWorkspaceService(tmp_path)
    runner = SimpleNamespace(
        workspace_key=execution_workspace_key(workspace, workspaces),
        workspace_service=workspaces,
    )
    task_id = _CONTEXT.source["agent_task_id"]
    async with factory() as db:
        db.add(
            AgentTeamTask(
                id=task_id,
                source_type="manual",
                title="Metered native review",
                repo_full_name="owner/repo",
                repo_owner="owner",
                repo_name="repo",
                status="editing",
                workspace_path=str(workspace),
                execution_round=1,
                billing_operation_id=owner.operation_id,
            )
        )
        db.add(
            ServiceExecutionOwnership(
                token=owner.token,
                owner_id=owner.owner_id,
                operation_id=owner.operation_id,
                user_id=_CONTEXT.user_id,
                feature="agent",
                state="running",
                expires_at=now_utc() + timedelta(minutes=2),
            )
        )
        await db.commit()
    actor = _Provider(CodexApprovalMode.AUTO, "allow")
    upstream_calls = []

    async def current():
        return await managed_agent_task_is_live(
            runner,
            owner,
            task_id=task_id,
            execution_round=1,
            user_id=_CONTEXT.user_id,
            session_factory=factory,
        )

    request_id = "native-review-fixture"
    allowed = frozenset({"exec_command", "write_stdin", "apply_patch"})
    registration = RegisteredProviderStart(
        backend="codex_app_server",
        request_id=request_id,
        workspace_key=runner.workspace_key,
        task_id=task_id,
        execution_round=1,
        lease_fingerprint="e" * 64,
        image_digest=image,
        model_id=_MODEL,
        read_idle_seconds=10.0,
    )
    broker = ProviderBroker(
        registration,
        maximum_request_bytes=1024 * 1024,
        on_progress=lambda: None,
        workspace_mode=CodexApprovalMode.AUTO,
        workspace_tools=allowed,
    )
    relay = CodexWorkspaceResponsesRelay(
        task_id=task_id,
        execution_round=1,
        session_id=request_id,
        mode=CodexApprovalMode.AUTO,
        allowed_tools=allowed,
        candidate=candidate,
        billing=_CONTEXT,
        check_live=current,
        cancel_event=asyncio.Event(),
    )

    async def upstream(incoming):
        projected = json.loads(incoming.content)
        assert (
            "client_metadata" not in projected and "prompt_cache_key" not in projected
        )
        assert not {tool["name"] for tool in projected["tools"]} - {
            "exec_command",
            "write_stdin",
            "apply_patch",
        }
        with Session(engine) as db:
            started = db.scalars(
                select(BillingCallAttempt).where(BillingCallAttempt.state == "started")
            ).one()
            assert started.account_id == candidate.account_id
        upstream_calls.append(projected)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_Stream(await actor.exchange(projected)),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:

        async def serve():
            for ordinal in range(3):
                while True:
                    pending = broker.request()
                    if pending["state"] == "ready" and pending["ordinal"] == ordinal:
                        break
                    await asyncio.sleep(0.005)
                assert pending["next_sequence"] == 0
                sequence = 0

                async def send(kind, event=None, *, call_id=pending["call_id"]):
                    nonlocal sequence
                    frame = ProviderFrame(
                        call_id=call_id,
                        sequence=sequence,
                        kind=kind,
                        event=event,
                    )
                    while broker.publish(frame)["state"] == "pending":
                        await asyncio.sleep(0.005)
                    sequence += 1

                async def publish(event):
                    if event.get("item", {}).get("type") == "function_call":
                        with Session(engine) as db:
                            assert (
                                db.scalars(select(BillingCallAttempt)).one().state
                                == "usage_known"
                            )
                    await send("event", event)

                await relay.forward(
                    ordinal,
                    pending["payload"],
                    client=client,
                    emit=publish,
                    emit_read_progress=lambda: send("progress"),
                )
                await send("completed")

        with (
            tempfile.TemporaryDirectory(
                prefix="s745-review-socket-", dir="/tmp"
            ) as path,
            bind_billing_context(_CONTEXT),
        ):
            socket = await ProviderSocket.open(
                Path(path),
                broker.binding("native-review-fixture"),
                uid=65532,
                gid=65532,
                read_idle=registration.read_idle_seconds,
                max_response_bytes=8 * 1024 * 1024,
            )
            mediator = asyncio.create_task(serve())
            try:
                async with _native_container(
                    image, socket.directory, workspace=workspace
                ) as process:
                    session = CodexAppServerSession(_NativeTransport(process))
                    try:
                        async with asyncio.timeout(35):
                            await session.open_workspace_thread(
                                model=_MODEL, approval_mode=CodexApprovalMode.AUTO
                            )
                            result = await session.run_workspace_turn(
                                "Write the isolated fixture document."
                            )
                            await mediator
                    finally:
                        await session.aclose()
            finally:
                mediator.cancel()
                await asyncio.gather(mediator, return_exceptions=True)
                broker.revoke()
                await socket.close(asyncio.get_running_loop().time() + 5)
    assert result.status == "completed"
    assert (workspace / "approval-evidence.txt").read_text() == "CODEX_APPROVAL_OK\n"
    assert (
        len(upstream_calls) == 3
        and upstream_calls[1]["text"]["format"]["type"] == "json_schema"
    )
    async with factory() as db:
        await BillingService(db).finish_operation(_CONTEXT.operation_id, "completed")
        await db.commit()
    with Session(engine) as db:
        assert (
            len(
                db.scalars(
                    select(BillingCallAttempt).where(
                        BillingCallAttempt.state == "usage_known"
                    )
                ).all()
            )
            == 3
        )
        assert (
            sum(item.input_tokens for item in db.scalars(select(AIUsageRecord)).all())
            == 42
        )
        assert (
            db.scalars(
                select(BillingTransaction).where(
                    BillingTransaction.kind == "consumption"
                )
            )
            .one()
            .delta_units
            < 0
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("linked_worktree", "decision", "steer", "model_id", "command"),
    [
        (False, None, False, _MODEL, False),
        (True, None, False, "sakura-configured-workspace-model", False),
        (True, CodexApprovalDecision.ACCEPT, False, _MODEL, False),
        (True, CodexApprovalDecision.DECLINE, False, _MODEL, False),
        (True, None, True, _MODEL, False),
        (
            True,
            CodexApprovalDecision.ACCEPT,
            False,
            "sakura-configured-workspace-model",
            True,
        ),
        (True, None, False, "sakura-configured-workspace-model", True),
    ],
    ids=[
        "snapshot",
        "git-worktree",
        "approve-patch",
        "decline-patch",
        "steer-active-turn",
        "approve-isolated-command",
        "bypass-isolated-command",
    ],
)
async def test_enrolled_workspace_uses_native_workspace_approval(
    sql_runtime, monkeypatch, linked_worktree, decision, steer, model_id, command
):
    image = os.environ.get(
        "SAKURA_CODEX_ENROLLED_EXEC_CONTROLLER_IMAGE"
        if command
        else "SAKURA_CODEX_ENROLLED_WORKSPACE_FIXTURE_IMAGE",
        "",
    )
    if not image or sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("Requires the pinned managed Codex workspace fixture on Linux")
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", image)
    executor_image = (
        os.environ.get("SAKURA_CODEX_ENROLLED_EXECUTOR_IMAGE", "") if command else None
    )
    if command:
        assert re.fullmatch(r"sha256:[a-f0-9]{64}", executor_image or "")
    mode = CodexApprovalMode.ASK if decision is not None else CodexApprovalMode.BYPASS
    factory, engine, _ = sql_runtime
    original = _upstream_candidate()
    candidate = replace(original, model=replace(original.model, model_id=model_id))
    price = await fund_and_price(
        factory, provider=candidate.provider.id, model=model_id
    )
    task_id = _CONTEXT.source["agent_task_id"]
    owner = ExecutionOwnership(
        uuid4().hex, _CONTEXT.operation_id, "agent", uuid4().hex, 60
    )
    pin = RuntimePin(
        artifact_id=1,
        identity=ArtifactIdentity(
            backend="codex_app_server",
            version="0.170.0",
            protocol="jsonl",
            digest=image,
        ),
        admitted_revision=1,
    )
    sent, effects, deltas = [], [], []
    guidance = "Use the exact documentation title from the active guidance."

    class SupersededStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            first = _response_events(2, model=model_id)[0]
            yield f"data: {json.dumps(first)}\n\n".encode()
            async with factory() as db:
                db.add(AgentTeamUserPrompt(id=80, task_id=task_id, content=guidance))
                await db.commit()
            await asyncio.Event().wait()

    async def upstream(request):
        body = json.loads(request.content)
        assert body["model"] == model_id
        sent.append(body)
        with Session(engine) as db:
            raw_binding = db.scalar(
                select(AgentTeamSession.result_payload).where(
                    AgentTeamSession.task_id == task_id,
                    AgentTeamSession.role_name == "harness_control",
                )
            )
            binding = json.loads(raw_binding)
            assert binding["runtime_pin"] == pin.model_dump(mode="json")
            assert binding["native_session_id"] and binding["native_turn_id"]
            attempt = db.scalars(
                select(BillingCallAttempt).where(BillingCallAttempt.state == "started")
            ).one()
            assert attempt.account_id == candidate.account_id
        assert "format" not in body.get("text", {})
        expected_tools = {("apply_patch", "function")}
        if command:
            expected_tools.update(
                {("exec_command", "function"), ("write_stdin", "function")}
            )
        assert {
            (tool["name"], tool["type"]) for tool in body["tools"]
        } == expected_tools
        if steer and len(sent) == 1:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=SupersededStream(),
            )
        if len(sent) == (2 if steer else 1):
            if steer:
                assert guidance in json.dumps(body["input"])
            args = {"patch": _PATCH}
            if command:
                args = {
                    "cmd": "test ! -e /run/sakura-provider/responses.sock && printf '%s\\n' 'Verified native workspace edit.' > acceptance.md",
                    "workdir": "/workspace",
                }
                if decision is not None:
                    args.update(
                        sandbox_permissions="require_escalated",
                        justification="Write the isolated fixture file",
                    )
            events = _response_events(
                1,
                {
                    "type": "function_call",
                    "id": "fc_workspace_patch_fixture",
                    "call_id": _CALL_ID,
                    "name": "exec_command" if command else "apply_patch",
                    "arguments": json.dumps(args),
                    "status": "completed",
                },
                model=model_id,
            )
        else:
            assert len(sent) == (3 if steer else 2)
            if steer:
                assert guidance in json.dumps(body["input"])
            outputs = [
                item for item in body["input"] if item["type"] == "function_call_output"
            ]
            assert [item["call_id"] for item in outputs] == [_CALL_ID]
            events = _response_events(2, model=model_id)
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_Stream(events)
        )

    fixture_root = os.environ.get("SAKURA_CODEX_NATIVE_FIXTURE_ROOT", "/tmp")
    with tempfile.TemporaryDirectory(
        prefix="s745-codex-ws-", dir=fixture_root
    ) as directory:
        root = Path(directory)
        workspaces = root / "workspaces"
        repo = workspaces / "owner" / "repo"
        workspace = repo / "worktrees" / "task" if linked_worktree else repo / "task"

        def git(cwd, *args):
            return subprocess.run(
                [
                    "git",
                    "-c",
                    f"safe.directory={cwd}",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-C",
                    str(cwd),
                    *args,
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        if linked_worktree:
            base = repo / "base"
            base.mkdir(parents=True)
            git(base, "init", "--quiet")
            (base / "README.md").write_text("Isolated Codex workspace fixture.\n")
            git(base, "add", "README.md")
            git(
                base,
                "-c",
                "user.name=Sakura Fixture",
                "-c",
                "user.email=fixture@example.test",
                "commit",
                "--quiet",
                "-m",
                "Fixture",
            )
            git(base, "worktree", "add", "--quiet", "--detach", str(workspace), "HEAD")
            original_pointer = (workspace / ".git").read_bytes()
            original_head = git(workspace, "rev-parse", "HEAD")
        else:
            workspace.mkdir(parents=True)
        runtime = root / "daemon"
        authority = runtime / "codex-authority"
        authority.mkdir(parents=True)
        for path in (runtime, authority):
            os.chown(path, 0, 9473)
            path.chmod(0o750)
        manifest = runtime / "codex-enrollment.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema": "sakura-codex-text-v1",
                    "release": "0.170.0",
                    "image_digest": image,
                    "app_uid": 0,
                    "app_gid": os.getegid(),
                    "daemon_uid": 0,
                    "daemon_gid": os.getegid(),
                    "socket_group": 9473,
                    "model_id": model_id,
                    "workspace_modes": [mode.value],
                    **({"executor_image_digest": executor_image} if command else {}),
                }
            )
        )
        os.chown(manifest, 0, 9473)
        manifest.chmod(0o640)
        socket = runtime / "control.sock"
        config = SandboxdConfig(
            socket_path=str(socket),
            socket_owner=0,
            socket_group=9473,
            workspace_root=str(workspaces),
            runtime_name="docker",
            runner_image_digest="sha256:" + "d" * 64,
            instance_id=f"codex-workspace-fixture-{uuid4().hex[:12]}",
        )
        runner = SandboxExecutionRunner(
            str(workspace),
            AgentTeamWorkspaceService(workspaces),
            socket_path=str(socket),
            socket_root=str(runtime),
            deploy_mode="source",
            expected_runtime="docker",
            expected_instance_id=config.instance_id,
            expected_workspace_root=str(workspaces),
            expected_runner_image_digest=config.runner_image_digest,
            timeout_seconds=8,
            cleanup_margin_seconds=10,
            request_timeout_seconds=22,
        )
        async with factory() as db:
            await BillingService(db).publish_price(
                candidate.provider.id,
                model_id,
                "chat",
                price,
                actor_id=1,
                account_id=candidate.account_id,
            )
            db.add(
                AgentTeamTask(
                    id=task_id,
                    source_type="cloud" if linked_worktree else "manual",
                    title="Enrolled Codex fixture",
                    repo_full_name="owner/repo",
                    repo_owner="owner",
                    repo_name="repo",
                    status="editing",
                    workspace_path=str(workspace),
                    execution_round=1,
                    billing_operation_id=owner.operation_id,
                )
            )
            if not linked_worktree:
                db.add(
                    AgentTeamSession(
                        id=1, task_id=task_id, iteration_number=1, role_name="agent"
                    )
                )
            db.add(
                ServiceExecutionOwnership(
                    token=owner.token,
                    owner_id=owner.owner_id,
                    operation_id=owner.operation_id,
                    user_id=_CONTEXT.user_id,
                    feature="agent",
                    state="running",
                    expires_at=now_utc() + timedelta(minutes=3),
                )
            )
            await db.commit()
        assert database.async_session == factory
        service = ConversationCheckpointService(
            task_id,
            native_admission=NativeExecutionAdmission(
                1, 0, str(workspace), False, owner
            ),
        )

        async def started(thread_id, turn_id):
            await service.bind_native_turn(
                1,
                pin,
                runner.workspace_key,
                native_session_id=thread_id,
                native_turn_id=turn_id,
            )

        async def observe_effect(effect):
            effects.append(effect)

        async def observe_delta(text):
            deltas.append(text)

        listener = _bind_secure_socket(config, socket)
        daemon = uvicorn.Server(
            uvicorn.Config(
                create_deployment_app(config),
                log_level="error",
                timeout_graceful_shutdown=12,
                access_log=False,
            )
        )
        server = asyncio.create_task(daemon.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not daemon.started:
                    if server.done():
                        await server
                        pytest.fail("Codex sandboxd exited before it was ready")
                    await asyncio.sleep(0.025)
            async with (
                app_codex_enrollment(str(socket)) as enrollment,
                httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client,
            ):
                assert enrollment is not None
                with bind_billing_context(_CONTEXT):
                    if linked_worktree:
                        read_idle = 5
                        if decision is CodexApprovalDecision.ACCEPT:
                            monkeypatch.setattr(
                                codex_provider_control,
                                "get_settings",
                                lambda: SimpleNamespace(
                                    ai_api_timeout_seconds=read_idle
                                ),
                            )
                        selection = CloudCodexSelection(
                            backend="codex_app_server",
                            approval_mode=mode.value,
                            pin=pin,
                            model_route_id="a" * 64,
                            executor_image_digest=executor_image,
                        )
                        runtime_route = SimpleNamespace(
                            enrollment=enrollment,
                            resolve=AsyncMock(return_value=candidate),
                        )
                        monkeypatch.setattr(
                            codex_cloud,
                            "load_runtime_policy",
                            AsyncMock(
                                return_value=PolicySnapshot("autonomous", "offline")
                            ),
                        )
                        monkeypatch.setattr(
                            codex_cloud,
                            "AsyncClient",
                            partial(
                                httpx.AsyncClient,
                                transport=httpx.MockTransport(upstream),
                            ),
                        )
                        loop = IterationLoopService(
                            workspace,
                            workspace_service=runner.workspace_service,
                            task_id=task_id,
                            checkpoint=service,
                            execution_runner=runner,
                            native_agent_factory=partial(
                                CloudCodexAgent,
                                runtime=runtime_route,
                                selection=selection,
                            ),
                        )
                        async with asyncio.timeout(45), asyncio.TaskGroup() as group:
                            execution = group.create_task(
                                loop.run(
                                    "Isolated acceptance",
                                    "Write acceptance.md.",
                                    source_type="cloud",
                                )
                            )
                            if decision is not None:
                                while not execution.done():
                                    async with factory() as db:
                                        task = await db.get(
                                            AgentTeamTask, task_id, with_for_update=True
                                        )
                                        approval = await pending_approval(db, task)
                                        if approval is not None:
                                            if command:
                                                assert not approval.files
                                                assert approval.command.cwd == "."
                                                assert (
                                                    "acceptance.md"
                                                    in approval.command.command
                                                )
                                            else:
                                                assert (
                                                    approval.files[0].path
                                                    == "acceptance.md"
                                                )
                                            assert not (
                                                workspace / "acceptance.md"
                                            ).exists()
                                            assert len(sent) == 1
                                            break
                                    await asyncio.sleep(0.025)
                                else:
                                    pytest.fail(
                                        "File edit finished without waiting for its native approval"
                                    )
                                if decision is CodexApprovalDecision.ACCEPT:
                                    if command:
                                        ids = (
                                            await asyncio.to_thread(
                                                subprocess.check_output,
                                                [
                                                    "docker",
                                                    "ps",
                                                    "--filter",
                                                    f"label=ai.sakura.instance-id={config.instance_id}",
                                                    "-q",
                                                ],
                                                text=True,
                                            )
                                        ).split()
                                        assert len(ids) == 2
                                        containers = json.loads(
                                            await asyncio.to_thread(
                                                subprocess.check_output,
                                                ["docker", "inspect", *ids],
                                            )
                                        )
                                        mount_roles = [
                                            {
                                                mount["Destination"]
                                                for mount in item["Mounts"]
                                            }
                                            for item in containers
                                        ]
                                        assert sorted(
                                            (
                                                "/workspace" in mounts,
                                                "/run/sakura-provider" in mounts,
                                            )
                                            for mounts in mount_roles
                                        ) == [(False, True), (True, False)]
                                        assert all(
                                            item["HostConfig"]["NetworkMode"] == "none"
                                            for item in containers
                                        )
                                    await asyncio.sleep(read_idle + 0.5)
                                    assert not execution.done()
                                    assert not (workspace / "acceptance.md").exists()
                                async with factory() as db:
                                    task = await db.get(
                                        AgentTeamTask, task_id, with_for_update=True
                                    )
                                    await decide_approval(
                                        db, task, approval.id, decision, actor_id=1
                                    )
                        outcome = execution.result()
                        if decision is CodexApprovalDecision.DECLINE:
                            assert not outcome.success and outcome.modified_files == []
                        else:
                            assert outcome.success and outcome.modified_files == [
                                "acceptance.md"
                            ]
                        assert (
                            outcome.prompt_tokens == 28
                            and outcome.completion_tokens == 12
                        )
                        assert outcome.total_tool_calls == 1
                        runtime_route.resolve.assert_awaited_once_with(selection)
                        with pytest.raises(RuntimeBindingConflict, match="saved turn"):
                            await service.get_resume_cursor()
                    else:
                        control = enrollment.create_control(
                            runner,
                            task_id=task_id,
                            execution_round=1,
                            owner=owner,
                            candidate=candidate,
                            read_idle=10.0,
                            session_factory=factory,
                            workspace_mode=mode,
                        )
                        async with asyncio.timeout(45):
                            result = await control.run_workspace_turn(
                                "Write the isolated acceptance document.",
                                provider_client=client,
                                on_started=started,
                                on_effect=observe_effect,
                                on_delta=observe_delta,
                            )
                        with pytest.raises(
                            CodexResponsesRejected, match="already started"
                        ):
                            await control.run_workspace_turn(
                                "Replay the isolated acceptance document.",
                                provider_client=client,
                                on_started=started,
                            )
                        assert (
                            result.status == "completed" and "".join(deltas) == _ANSWER
                        )
                        assert len(effects) == 1
                        assert effects[0].status == (
                            "declined"
                            if decision is CodexApprovalDecision.DECLINE
                            else "completed"
                        )
            if decision is CodexApprovalDecision.DECLINE:
                assert not (workspace / "acceptance.md").exists()
            else:
                assert (
                    workspace / "acceptance.md"
                ).read_text() == "Verified native workspace edit.\n"
            if linked_worktree:
                assert (workspace / ".git").read_bytes() == original_pointer
                assert git(workspace, "rev-parse", "HEAD") == original_head
                assert git(workspace, "status", "--porcelain") == (
                    ""
                    if decision is CodexApprovalDecision.DECLINE
                    else "?? acceptance.md"
                )
                assert git(base, "status", "--porcelain") == ""
            assert not list((runtime / "provider").iterdir())
            assert not (
                await asyncio.to_thread(
                    subprocess.check_output,
                    [
                        "docker",
                        "ps",
                        "-aq",
                        "--filter",
                        f"label=ai.sakura.instance-id={config.instance_id}",
                    ],
                )
            ).strip()
        finally:
            daemon.should_exit = True
            await asyncio.wait_for(server, 15)
            listener.close()
    assert len(sent) == (3 if steer else 2)
    async with factory() as db:
        await BillingService(db).finish_operation(_CONTEXT.operation_id, "completed")
        await db.commit()
    with Session(engine) as db:
        attempts = db.scalars(select(BillingCallAttempt)).all()
        assert len(attempts) == (3 if steer else 2)
        assert sum(attempt.state == "usage_known" for attempt in attempts) == 2
        if steer:
            assert db.get(AgentTeamUserPrompt, 80).status == "consumed"
        assert (
            sum((item.input_tokens or 0) for item in db.scalars(select(AIUsageRecord)))
            == 28
        )
        assert (
            db.scalars(
                select(BillingTransaction).where(
                    BillingTransaction.kind == "consumption"
                )
            )
            .one()
            .delta_units
            < 0
        )
