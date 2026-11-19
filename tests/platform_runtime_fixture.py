"""Portable transport for workflow tests of the real Python Pi boundary."""

import asyncio
import json
from collections import deque
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from backend.services import platform_runtime


class _PortablePiTransport:
    """Supply bridge frames where the pinned Node dependency is unavailable."""

    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.returncode = None
        self.pending = deque()
        self.in_flight = []
        self.terminated = False
        self._send({"type": "ready", "protocol": 1, "version": "1.5.2"})

    def _send(self, frame):
        self.stdout.feed_data(json.dumps(frame).encode() + b"\n")

    def _register_tools(self, frame):
        self.tools = {
            tool["schema"]["function"]["name"]: tool for tool in frame["tools"]
        }

    def _request_model(self):
        self._send({"type": "tools" if self.refresh_tools else "model"})

    def _complete(self, reason):
        self._send({"type": "complete", "finishReason": reason})

    def _eligible_tool(self, call):
        definition = self.tools.get(call["function"]["name"])
        if definition is None:
            return None
        try:
            arguments = json.loads(call["function"]["arguments"] or "{}")
        except ValueError:
            return None
        schema = definition["schema"]["function"].get("parameters", {"type": "object"})
        return definition if Draft202012Validator(schema).is_valid(arguments) else None

    def _result(self, ident, content, *, is_error):
        self._send(
            {
                "type": "tool_result",
                "id": ident,
                "content": content,
                "isError": is_error,
            }
        )

    def _request_next_tool(self):
        while self.pending:
            call = self.pending.popleft()
            ident = call["id"]
            tool = None if self.terminated else self._eligible_tool(call)
            if tool is not None:
                self.in_flight = [ident]
                if tool["parallel"]:
                    while self.pending:
                        next_tool = self._eligible_tool(self.pending[0])
                        if next_tool is None or not next_tool["parallel"]:
                            break
                        self.in_flight.append(self.pending.popleft()["id"])
                self._send({"type": "tool", "ids": self.in_flight})
                return
            self._result(ident, "Tool rejected by bridge", is_error=True)
        if self.terminated:
            self._complete("tool_completed")
        else:
            self._request_model()

    def write(self, data):
        frame = json.loads(data)
        kind = frame["type"]
        if kind == "run":
            assert frame["maxTurns"] is None
            self.refresh_tools = frame["refreshTools"]
            self._register_tools(frame)
            self._request_model()
        elif kind == "tools":
            assert self.refresh_tools
            self._register_tools(frame)
            self._send({"type": "model"})
        elif kind == "model":
            self.pending.extend(frame["message"].get("tool_calls", []))
            if frame["continueWith"]:
                assert not self.pending
                self._request_model()
            elif frame["stopReason"] == "length":
                assert not self.pending
                self._complete("length")
            elif self.pending:
                self._request_next_tool()
            else:
                self._complete("stop")
        else:
            assert kind == "tool"
            assert frame["results"].keys() == set(self.in_flight)
            for ident in self.in_flight:
                result = frame["results"][ident]
                self.terminated |= result["terminate"]
                self._result(ident, result["content"], is_error=result["isError"])
            self.in_flight.clear()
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
    """Use native Pi when installed, otherwise supply local bridge frames."""
    if platform_runtime.get_platform_runtime().available():
        return

    async def start(_node, *, frame_limit):
        assert frame_limit > 0
        return _PortablePiTransport()

    monkeypatch.setattr(platform_runtime.PiRuntime, "available", lambda _: True)
    monkeypatch.setattr(platform_runtime, "start_pi_orchestrator", start)
    monkeypatch.setattr(
        platform_runtime, "shutil", SimpleNamespace(which=lambda _: "node")
    )
