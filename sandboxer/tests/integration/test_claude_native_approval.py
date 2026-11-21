"""Opt-in fixture for the official Claude SDK and its bundled native CLI."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from sandboxer.scripts.build_claude_runner import WHEELS, extract_cli
from sandboxer.scripts.runner_asset import (
    copy_verified_asset,
    validate_elf_architecture,
)
from sandboxer.tests import claude_native_approval_fixture as fixture

_IMAGE = os.environ.get("SAKURA_CLAUDE_TOOL_FIXTURE_IMAGE")
_WHEEL = os.environ.get("SAKURA_CLAUDE_TOOL_FIXTURE_WHEEL")


@pytest.mark.parametrize(
    ("content", "valid"),
    [
        ("42\n", True),
        (
            [{"type": "text", "text": "42", "cache_control": {"type": "ephemeral"}}],
            True,
        ),
        ({"content": [{"type": "text", "text": "42"}], "isError": False}, True),
        ([{"type": "text", "text": '{"result":42}'}], True),
        ('[{"type":"text","text":"42"}]', True),
        ("looks like 42", False),
        ("142", False),
        ('{"result":0,"result":42}', False),
        ('{"result":42.0}', False),
        ({"content": [{"type": "text", "text": "42"}], "isError": True}, False),
        ([{"type": "text", "text": "42"}, {"type": "text", "text": "extra"}], False),
    ],
)
def test_synthetic_tool_result_requires_one_exact_value(content, valid):
    assert fixture._exact_arithmetic_output(content) is valid


def test_exact_result_only_allows_the_pinned_native_reminder(monkeypatch):
    marker = "<system-reminder>Fixture reminder.</system-reminder>"
    monkeypatch.setattr(
        fixture, "_NATIVE_REMINDER_SHA256", hashlib.sha256(marker.encode()).hexdigest()
    )
    result = {"type": "text", "text": "42\n"}
    reminder = {"type": "text", "text": f"\n{marker}\n"}
    assert fixture._native_arithmetic_result([result, reminder])
    assert not fixture._native_arithmetic_result([result, result])
    assert not fixture._native_arithmetic_result([reminder, result])
    assert not fixture._native_arithmetic_result([result, reminder, reminder])
    assert not fixture._native_arithmetic_result([result, {**reminder, "error": True}])
    assert not fixture._native_arithmetic_result(
        [result, {"type": "text", "text": marker.replace("Fixture", "Changed")}]
    )


def test_claude_fixture_checks_denial_and_resists_a_third_messages_request():
    def request(messages):
        return {
            "model": fixture._MODEL,
            "stream": True,
            "tools": [{"name": fixture._TOOL}],
            "messages": messages,
        }

    scenario = fixture._Scenario(allow=False)
    prompt = [{"role": "user", "content": "Add two integers."}]
    list(scenario.responses(request(prompt)))
    scenario.approvals = 1
    call = {
        "type": "tool_use",
        "id": fixture._TOOL_USE,
        "name": fixture._TOOL,
        "input": fixture._INPUT,
    }
    denied = {
        "type": "tool_result",
        "tool_use_id": fixture._TOOL_USE,
        "is_error": True,
        "content": "Permission denied.",
    }

    def continuation(result):
        return request(
            [
                *prompt,
                {"role": "assistant", "content": [call]},
                {"role": "user", "content": [result]},
            ]
        )

    with pytest.raises(fixture.FixtureFault, match="continuation_permission_effect"):
        list(scenario.responses(continuation({**denied, "is_error": False})))
    final = list(scenario.responses(continuation(denied)))
    assert final[2]["delta"]["text"] == fixture._ANSWERS[False]
    with pytest.raises(fixture.FixtureFault, match="unexpected_third_messages_request"):
        list(scenario.responses(continuation(denied)))


@pytest.mark.skipif(
    not _IMAGE or not _WHEEL or sys.platform != "linux" or not shutil.which("docker"),
    reason="Set an existing Sakura app image ID and pinned Linux Claude SDK wheel",
)
def test_pinned_claude_honors_manual_decisions_and_runs_directly_with_bypass():
    assert re.fullmatch(r"sha256:[a-f0-9]{64}", _IMAGE)
    platform = subprocess.check_output(
        ["docker", "image", "inspect", "--format={{.Os}}/{{.Architecture}}", _IMAGE],
        text=True,
        timeout=10,
    ).strip()
    release = WHEELS[platform]
    container = f"sakura-claude-ask-{uuid4().hex[:16]}"
    with tempfile.TemporaryDirectory(prefix="s745-claude-ask-", dir="/tmp") as path:
        stage = Path(path)
        archive = stage / "sdk.whl"
        executable = stage / "claude"
        helper = stage / "fixture.py"
        copy_verified_asset(Path(_WHEEL), archive, release)
        extract_cli(archive, executable)
        validate_elf_architecture(executable, release.elf_machine)
        shutil.copyfile(fixture.__file__, helper)
        stage.chmod(0o755)
        archive.chmod(0o444)
        helper.chmod(0o444)
        executable.chmod(0o555)

        try:
            run = subprocess.run(
                [
                    "docker",
                    "run",
                    "--pull=never",
                    "--rm",
                    f"--name={container}",
                    "--network=none",
                    "--user=65532:65532",
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges:true",
                    "--no-healthcheck",
                    "--log-driver=none",
                    "--memory=768m",
                    "--memory-swap=768m",
                    "--pids-limit=128",
                    "--workdir=/",
                    "--tmpfs=/tmp:rw,noexec,nosuid,nodev,mode=1777,size=32m",
                    f"--mount=type=bind,src={stage},dst=/fixture,readonly,bind-recursive=disabled",
                    "--entrypoint=/opt/venv/bin/python",
                    _IMAGE,
                    "-I",
                    "-B",
                    "/fixture/fixture.py",
                ],
                timeout=65,
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            subprocess.run(
                ["docker", "rm", "--force", container],
                timeout=10,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    try:
        evidence = json.loads(run.stdout)
    except ValueError:
        evidence = None
    if run.returncode != 0:
        stage = evidence.get("stage") if isinstance(evidence, dict) else None
        safe = (
            stage
            if isinstance(stage, str) and re.fullmatch(r"[A-Za-z0-9_]+", stage)
            else "container_execution"
        )
        pytest.fail(f"Native Claude permission fixture failed at {safe}", pytrace=False)
    assert evidence == {
        decision: {
            "approval_callbacks": approvals,
            "host_calls": expected,
            "messages_requests": 2,
            "synthetic_usage": [[13, 3], [21, 4]],
        }
        for decision, approvals, expected in (
            ("approved", 1, 1),
            ("denied", 1, 0),
            ("bypass", 0, 1),
        )
    }
