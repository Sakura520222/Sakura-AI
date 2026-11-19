"""Portable transport for workflow tests of the real Python Pi boundary."""

import asyncio
import json
from collections import deque
from types import SimpleNamespace

from backend.services import platform_runtime


class _StaticPiTransport:
    """Supply bridge frames where the pinned Node dependency is unavailable."""

    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.returncode = None
        self.pending = deque()
        self._send({"type": "ready", "protocol": 1, "version": "1.5.2"})

    def _send(self, frame):
        self.stdout.feed_data(json.dumps(frame).encode() + b"\n")

    def _request_next_tool(self):
        while self.pending:
            call = self.pending[0]
            ident = call["id"]
            if call["function"]["name"] in self.names:
                self._send({"type": "tool", "ids": [ident]})
                return
            self.pending.popleft()
            self._send(
                {
                    "type": "tool_result",
                    "id": ident,
                    "content": "Tool has no admitted definition",
                    "isError": True,
                }
            )
        self._send({"type": "model"})

    def write(self, data):
        frame = json.loads(data)
        kind = frame["type"]
        if kind == "run":
            assert frame["maxTurns"] is None and not frame["refreshTools"]
            self.names = {tool["schema"]["function"]["name"] for tool in frame["tools"]}
            self._send({"type": "model"})
        elif kind == "model":
            self.pending.extend(frame["message"].get("tool_calls", []))
            if frame["continueWith"]:
                assert not self.pending
                self._send({"type": "model"})
            elif frame["stopReason"] == "length":
                assert not self.pending
                self._send({"type": "complete", "finishReason": "length"})
            elif self.pending:
                self._request_next_tool()
            else:
                self._send({"type": "complete", "finishReason": "stop"})
        else:
            assert kind == "tool"
            ident = self.pending.popleft()["id"]
            result = frame["results"][ident]
            assert not result["terminate"]
            self._send(
                {
                    "type": "tool_result",
                    "id": ident,
                    "content": result["content"],
                    "isError": result["isError"],
                }
            )
            self._request_next_tool()

    async def drain(self):
        pass

    def kill(self):
        self.returncode = -1
        self.stdout.feed_eof()

    async def wait(self):
        assert self.returncode is not None
        return self.returncode


def install_platform_runtime(monkeypatch):
    """Use native Pi when installed, otherwise supply static serial bridge frames."""
    if platform_runtime.get_platform_runtime().available():
        return

    async def start(_node, *, frame_limit):
        assert frame_limit > 0
        return _StaticPiTransport()

    monkeypatch.setattr(platform_runtime.PiRuntime, "available", lambda _: True)
    monkeypatch.setattr(platform_runtime, "start_pi_orchestrator", start)
    monkeypatch.setattr(
        platform_runtime, "shutil", SimpleNamespace(which=lambda _: "node")
    )
