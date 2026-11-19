"""Opt-in proof of native approval and direct execution in a Docker workspace."""

import asyncio
import json
import os
import re
import sys

import pytest

from backend.services.agent_team.execution import execution_workspace_key
from backend.services.agent_team.workspace_service import AgentTeamWorkspaceService
from backend.services.codex_app_server import CodexAppServerSession
from backend.services.codex_workspace_approval import CodexApprovalDecision
from backend.services.runtime_catalog import ArtifactIdentity, RuntimePin
from sandboxer.src.sakura_ai_sandboxer.codex_approvals import CodexApprovalMode
from sandboxer.tests.integration.test_codex_native_dynamic_tool_contract import (
    _ANSWER,
    _MODEL,
    _FixtureProvider,
    _native_process,
    _response_events,
)
from tests.test_agent_native_binding import binding_db as binding_fixture
from tests.test_agent_native_binding import checkpoint, read_binding

_COMMAND = "printf '%s\\n' CODEX_APPROVAL_OK > approval-evidence.txt"
_CALL_ID = "call_workspace_fixture"
binding_db = binding_fixture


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
