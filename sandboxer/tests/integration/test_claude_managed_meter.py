"""Opt-in Linux proof of the enrolled Claude CLI and the durable App meter."""

import asyncio
import json
import os
import re
import shutil
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sakura_ai_sandboxer.claude_enrollment import CLAUDE_METERED_ENROLLMENT_SCHEMA
from sakura_ai_sandboxer.config import SandboxdConfig
from sakura_ai_sandboxer.managed_protocol import MeteredClaudeFrames
from sakura_ai_sandboxer.server import _bind_secure_socket, create_deployment_app
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.time_service import now_utc
from backend.models.agent_team_models import AgentTeamTask
from backend.models.ai_usage_models import AIUsageRecord
from backend.models.billing_models import BillingCallAttempt, BillingTransaction
from backend.models.chat_models import ChatConversation, ChatTurn
from backend.models.service_execution_models import ServiceExecutionOwnership
from backend.services import claude_provider_control
from backend.services.agent_team.sandbox_client import SandboxExecutionRunner
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.billing_context import BillingContext, bind_billing_context
from backend.services.billing_service import BillingService
from backend.services.chat_execution_scope import ChatExecutionScope
from backend.services.chat_service import chat_model_option_id
from backend.services.claude_code_contract import ClaudeCodeError
from backend.services.claude_deployment import app_claude_enrollment
from backend.services.runtime_catalog import ArtifactIdentity, RuntimePin
from backend.services.service_execution_capacity import ExecutionOwnership
from sandboxer.tests import claude_native_approval_fixture as native
from tests.test_claude_messages_relay import _SSE, _setup
from tests.test_claude_messages_relay import sql_runtime as runtime_fixture

sql_runtime = runtime_fixture

_IMAGE = os.getenv("SAKURA_CLAUDE_MANAGED_FIXTURE_IMAGE")
_ROOT = os.getenv("SAKURA_CLAUDE_MANAGED_FIXTURE_ROOT", "/tmp")
_IDLE = 8.0
_PROMPT = "Return a brief greeting."


class _ProgressSSE(_SSE):
    async def __aiter__(self):
        for _ in range(22):
            yield b": actual upstream bytes without a semantic event\n\n"
            await asyncio.sleep(0.4)
        async for data in super().__aiter__():
            yield data


@pytest.mark.skipif(
    not _IMAGE
    or sys.platform != "linux"
    or getattr(os, "geteuid", lambda: -1)() != 0
    or not shutil.which("docker"),
    reason="Set a local pinned Claude launcher image ID and run on Linux as root",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["agent", "chat"])
async def test_enrolled_claude_runs_one_metered_native_turn(
    sql_runtime, monkeypatch, surface
):
    if surface == "chat" and "@" not in _IMAGE:
        pytest.skip(
            "Chat pins an OCI manifest, supply an immutable repository reference"
        )
    digest = _IMAGE.split("@")[-1]
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
    factory, engine, _ = sql_runtime
    candidate, _, _ = await _setup(sql_runtime)
    requests = []
    native_frames = []
    native_prompts = []
    session_ids = []
    chat_scope = None
    pin = None
    if surface == "agent":
        billing = BillingContext(
            1, "claude-managed-fixture", "agent", {"agent_task_id": 27}
        )
        control_options = {"task_id": 27, "execution_round": 1}
    else:
        conversation_id, turn_id = str(uuid4()), str(uuid4())
        billing = BillingContext(
            1,
            turn_id,
            "chat",
            {"chat_turn_id": turn_id, "chat_conversation_id": conversation_id},
        )
        chat_scope = ChatExecutionScope(
            conversation_id, turn_id, 1, "owner1", None, None, "ask"
        )
        pin = RuntimePin(
            artifact_id=1,
            admitted_revision=1,
            identity=ArtifactIdentity(
                backend="claude_code",
                version="0.2.185",
                protocol="claude-agent-sdk",
                digest=digest,
            ),
        )
        control_options = {"chat": chat_scope, "runtime_pin": pin}
    owner = ExecutionOwnership(
        uuid4().hex, billing.operation_id, surface, uuid4().hex, 60
    )

    admit_output = MeteredClaudeFrames.admit_output

    def observe_output(self, frame, data):
        if len(native_frames) < 24:
            native_frames.append(
                (
                    frame.get("type"),
                    frame.get("subtype"),
                    frame.get("status"),
                    (frame.get("event") or {}).get("type"),
                )
            )
        return admit_output(self, frame, data)

    monkeypatch.setattr(MeteredClaudeFrames, "admit_output", observe_output)
    relay = claude_provider_control.ClaudeMessagesRelay
    forward_request = relay.forward_native_request

    async def observe_prompt(self, payload, *, prompt, **kwargs):
        for message in payload.get("messages") or []:
            if not isinstance(message, dict):
                native_prompts.append(type(message).__name__)
                continue
            blocks = message.get("content")
            if isinstance(blocks, list):
                shape = [
                    (
                        block.get("type"),
                        block.get("text") == prompt,
                        str(block.get("text")).lstrip().startswith("<system-reminder>"),
                    )
                    for block in blocks
                    if isinstance(block, dict)
                ]
            else:
                shape = (type(blocks).__name__, blocks == prompt)
            native_prompts.append((message.get("role"), shape))
        return await forward_request(self, payload, prompt=prompt, **kwargs)

    monkeypatch.setattr(relay, "forward_native_request", observe_prompt)

    async def admit_session(session_id):
        if chat_scope is not None:
            async with factory() as db:
                turn = await db.get(ChatTurn, chat_scope.turn_id)
                turn.runtime_session_id = session_id
                await db.commit()
        session_ids.append(session_id)

    def upstream(request):
        assert len(session_ids) == 1
        body = json.loads(request.content)
        assert request.url.path == "/v1/messages"
        assert body["model"] == candidate.model.model_id
        assert body["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": _PROMPT}]}
        ]
        assert "tools" not in body
        with Session(engine) as db:
            assert db.scalars(select(BillingCallAttempt)).one().state == "started"
            if chat_scope is not None:
                assert (
                    db.get(ChatTurn, chat_scope.turn_id).runtime_session_id
                    == session_ids[0]
                )
        requests.append(body)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_ProgressSSE(list(native._events(1, True))),
        )

    with TemporaryDirectory(prefix="s745-cl-reg-", dir=_ROOT) as directory:
        root = Path(directory)
        workspaces = root / "workspaces"
        workspace = workspaces / "owner" / "repo" / "task"
        workspace.mkdir(parents=True)
        runtime = root / "daemon"
        authority = runtime / "claude-authority"
        authority.mkdir(parents=True)
        for path in (runtime, authority):
            os.chown(path, 0, 9473)
            path.chmod(0o750)
        manifest = runtime / "claude-enrollment.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema": CLAUDE_METERED_ENROLLMENT_SCHEMA,
                    "release": "0.2.185",
                    "image_digest": _IMAGE,
                    "app_uid": 0,
                    "app_gid": os.getegid(),
                    "daemon_uid": 0,
                    "daemon_gid": os.getegid(),
                    "socket_group": 9473,
                    "model_id": candidate.model.model_id,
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
            instance_id=f"claude-fixture-{uuid4().hex[:12]}",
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
            if chat_scope is None:
                db.add(
                    AgentTeamTask(
                        id=27,
                        source_type="manual",
                        title="Isolated Claude integration",
                        repo_full_name="owner/repo",
                        repo_owner="owner",
                        repo_name="repo",
                        workspace_path=str(workspace),
                        status="iterating",
                        execution_round=1,
                        billing_operation_id=owner.operation_id,
                    )
                )
            else:
                db.add(
                    ChatConversation(
                        id=chat_scope.conversation_id,
                        owner_id=1,
                        title="Isolated Claude",
                        active_turn_id=chat_scope.turn_id,
                        active_until=now_utc() + timedelta(minutes=3),
                    )
                )
                await db.flush()
                db.add(
                    ChatTurn(
                        id=chat_scope.turn_id,
                        conversation_id=chat_scope.conversation_id,
                        request_id=str(uuid4()),
                        request_digest="0" * 64,
                        runtime_pin=pin.model_dump(mode="json"),
                        runtime_model_option_id=chat_model_option_id(candidate),
                        runtime_workspace_key=runner.workspace_key,
                        message=_PROMPT,
                        status="running",
                    )
                )
            db.add(
                ServiceExecutionOwnership(
                    token=owner.token,
                    owner_id=owner.owner_id,
                    operation_id=owner.operation_id,
                    user_id=billing.user_id,
                    state="running",
                    feature=surface,
                    expires_at=now_utc() + timedelta(minutes=3),
                )
            )
            await db.commit()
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
                        pytest.fail("Claude sandboxd exited before it was ready")
                    await asyncio.sleep(0.025)
            async with (
                app_claude_enrollment(str(socket)) as enrollment,
                httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client,
            ):
                assert enrollment is not None
                output = []

                async def receive_text(text):
                    output.append(text)

                with bind_billing_context(billing):
                    control = enrollment.create_control(
                        runner,
                        owner=owner,
                        candidate=candidate,
                        read_idle=_IDLE,
                        session_factory=factory,
                        **control_options,
                    )
                    try:
                        async with asyncio.timeout(40):
                            result = await control.run(
                                _PROMPT,
                                provider_client=client,
                                cancel_event=asyncio.Event(),
                                on_text=receive_text,
                                on_session=admit_session,
                            )
                    except BaseException as error:
                        error.add_note(
                            f"Native envelopes={native_frames!r}, prompt shape={native_prompts!r}, "
                            f"provider sends={len(requests)}"
                        )
                        raise
                    with pytest.raises(
                        ClaudeCodeError, match="claude_managed_turn_already_started"
                    ):
                        await control.run(
                            _PROMPT,
                            provider_client=client,
                            cancel_event=asyncio.Event(),
                        )
                assert result.text == "".join(output) == native._ANSWERS[True]
                assert result.stop_reason == "end_turn"
                assert result.usage_status == "per_call"
                assert session_ids == [result.session_id]
            assert not list((runtime / "provider").iterdir())
        finally:
            daemon.should_exit = True
            await asyncio.wait_for(server, 15)
            listener.close()
    assert len(requests) == 1
    async with factory() as db:
        await BillingService(db).finish_operation(billing.operation_id, "completed")
        await db.commit()
    with Session(engine) as db:
        attempt = db.scalars(select(BillingCallAttempt)).one()
        usage = db.scalars(select(AIUsageRecord)).one()
        debit = db.scalars(
            select(BillingTransaction).where(
                BillingTransaction.operation_id == billing.operation_id,
                BillingTransaction.kind == "consumption",
            )
        ).one()
        assert (
            attempt.state == "usage_known" and attempt.call_id == usage.actual_call_id
        )
        assert usage.usage_complete and (
            usage.input_tokens,
            usage.output_tokens,
        ) == tuple(native._COUNTS[1])
        assert debit.delta_units == -8_200
