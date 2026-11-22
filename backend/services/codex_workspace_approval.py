"""Scoped command and file approval evidence from the pinned Codex App Server."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from re import compile as regex
from typing import Literal

COMMAND_APPROVAL = "item/commandExecution/requestApproval"
FILE_APPROVAL = "item/fileChange/requestApproval"
WORKSPACE_APPROVAL_METHODS = {COMMAND_APPROVAL, FILE_APPROVAL}
WORKSPACE_ITEM_TYPES = {"commandExecution", "fileChange"}
_IDENTIFIER = regex(r"[A-Za-z0-9_.-]{1,128}")
_COMMAND_FIELDS = {
    "approvalId",
    "availableDecisions",
    "command",
    "commandActions",
    "cwd",
    "environmentId",
    "itemId",
    "kind",
    "networkApprovalContext",
    "proposedExecpolicyAmendment",
    "proposedNetworkPolicyAmendments",
    "reason",
    "startedAtMs",
    "threadId",
    "turnId",
}
_FILE_FIELDS = {"grantRoot", "itemId", "reason", "startedAtMs", "threadId", "turnId"}


class InvalidWorkspaceApproval(ValueError):
    """An approval request did not match an active scoped effect."""


class CodexApprovalDecision(StrEnum):
    ACCEPT = "accept"
    DECLINE = "decline"
    CANCEL = "cancel"


@dataclass(frozen=True, slots=True)
class CodexWorkspaceChange:
    path: str
    kind: Literal["add", "delete", "update"]
    diff: str = field(repr=False)
    move_path: str | None = None


@dataclass(frozen=True, slots=True)
class CodexWorkspaceEffect:
    kind: Literal["commandExecution", "fileChange"]
    item_id: str
    cwd: str | None = None
    command: str | None = field(default=None, repr=False)
    changes: tuple[CodexWorkspaceChange, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class CodexWorkspaceApproval:
    thread_id: str
    turn_id: str
    request_id: int | str
    effect: CodexWorkspaceEffect
    reason: str | None = field(repr=False)
    decisions: tuple[CodexApprovalDecision, ...]


@dataclass(frozen=True, slots=True)
class CodexWorkspaceReceipt:
    effect: CodexWorkspaceEffect
    status: Literal["completed", "failed", "declined"]
    exit_code: int | None = None


def _workspace_path(value: object, *, relative: bool = False) -> bool:
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        return False
    path = PurePosixPath(value)
    if ".." in path.parts or "\\" in value:
        return False
    if path.is_absolute():
        return path.is_relative_to("/workspace")
    return relative


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _change(value: object) -> CodexWorkspaceChange:
    if (
        not isinstance(value, dict)
        or set(value) != {"path", "kind", "diff"}
        or not _workspace_path(value["path"], relative=True)
        or not isinstance(value["diff"], str)
        or not isinstance(kind := value["kind"], dict)
        or kind.get("type") not in ("add", "delete", "update")
    ):
        raise InvalidWorkspaceApproval("Native workspace change is invalid")
    move_path = kind.get("move_path")
    if set(kind) - (
        {"type", "move_path"} if kind["type"] == "update" else {"type"}
    ) or (move_path is not None and not _workspace_path(move_path, relative=True)):
        raise InvalidWorkspaceApproval("Native workspace move is invalid")
    return CodexWorkspaceChange(value["path"], kind["type"], value["diff"], move_path)


class CodexWorkspaceApprovals:
    """Require the native item/start and its exact turn before offering a decision."""

    def __init__(
        self, thread_id: str, turn_id: str, *, environment_id: str | None = None
    ):
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.environment_id = environment_id
        self._effects: dict[str, CodexWorkspaceEffect] = {}
        self._seen_items: set[str] = set()
        self._requested: set[str] = set()
        self._request_ids: set[int | str] = set()

    def _same_turn(self, params: dict) -> bool:
        return (
            params.get("threadId") == self.thread_id
            and params.get("turnId") == self.turn_id
        )

    @property
    def has_unfinished_effects(self) -> bool:
        return bool(self._effects)

    def observe(
        self, method: str, params: dict, item: dict
    ) -> CodexWorkspaceReceipt | None:
        kind, item_id = item.get("type"), item.get("id")
        if kind not in WORKSPACE_ITEM_TYPES:
            return None
        if not self._same_turn(params) or not _identifier(item_id):
            raise InvalidWorkspaceApproval("Native workspace item crossed turn scope")
        if method == "item/completed":
            effect = self._effects.get(item_id)
            status, exit_code = item.get("status"), item.get("exitCode")
            if (
                effect is None
                or effect.kind != kind
                or status not in ("completed", "failed", "declined")
                or (exit_code is not None and type(exit_code) is not int)
            ):
                raise InvalidWorkspaceApproval(
                    "Native workspace result lacks its started effect"
                )
            if kind == "commandExecution" and (
                item.get("command") != effect.command or item.get("cwd") != effect.cwd
            ):
                raise InvalidWorkspaceApproval(
                    "Native command result does not match its started effect"
                )
            self._effects.pop(item_id)
            return CodexWorkspaceReceipt(effect, status, exit_code)
        if item_id in self._seen_items:
            raise InvalidWorkspaceApproval("Native workspace item was already observed")
        if item.get("status") != "inProgress":
            raise InvalidWorkspaceApproval("Native workspace item has not started")
        if kind == "commandExecution":
            cwd, command = item.get("cwd"), item.get("command")
            if (
                not _workspace_path(cwd)
                or not isinstance(command, str)
                or not command.strip()
                or "\x00" in command
                or len(command) > 16_384
            ):
                raise InvalidWorkspaceApproval("Native workspace command is invalid")
            effect = CodexWorkspaceEffect(kind, item_id, cwd=cwd, command=command)
        else:
            changes = item.get("changes")
            if not isinstance(changes, list) or not changes:
                raise InvalidWorkspaceApproval("Native workspace change is invalid")
            effect = CodexWorkspaceEffect(
                kind, item_id, changes=tuple(map(_change, changes))
            )
        self._seen_items.add(item_id)
        self._effects[item_id] = effect
        return None

    def request(
        self, method: str, request_id: int | str, params: dict
    ) -> CodexWorkspaceApproval:
        if (
            not (
                type(request_id) is int
                and 0 <= request_id < 2**53
                or _identifier(request_id)
            )
            or request_id in self._request_ids
            or not self._same_turn(params)
            or not _identifier(item_id := params.get("itemId"))
            or item_id in self._requested
            or (effect := self._effects.get(item_id)) is None
            or type(params.get("startedAtMs")) is not int
            or params["startedAtMs"] < 0
        ):
            raise InvalidWorkspaceApproval(
                "Native workspace approval is outside its active item"
            )
        if method == COMMAND_APPROVAL:
            if (
                effect.kind != "commandExecution"
                or set(params) - _COMMAND_FIELDS
                or params.get("kind", "command") != "command"
                or params.get("networkApprovalContext") is not None
                or params.get("proposedNetworkPolicyAmendments")
                or (
                    self.environment_id is not None
                    and params.get("environmentId") not in (None, self.environment_id)
                )
                or params.get("cwd") != effect.cwd
                or params.get("command") != effect.command
            ):
                raise InvalidWorkspaceApproval(
                    "Native workspace command approval does not match"
                )
        elif method == FILE_APPROVAL:
            grant_root = params.get("grantRoot")
            if (
                effect.kind != "fileChange"
                or set(params) - _FILE_FIELDS
                or (grant_root is not None and not _workspace_path(grant_root))
            ):
                raise InvalidWorkspaceApproval(
                    "Native workspace file approval does not match"
                )
        else:
            raise InvalidWorkspaceApproval("Unsupported workspace approval method")
        reason = params.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 4096):
            raise InvalidWorkspaceApproval("Invalid native approval reason")
        offered = params.get("availableDecisions")
        if offered is not None and not isinstance(offered, list):
            raise InvalidWorkspaceApproval("Invalid native approval decisions")
        decisions = tuple(
            decision
            for decision in CodexApprovalDecision
            if offered is None or decision.value in offered
        )
        if not decisions:
            raise InvalidWorkspaceApproval(
                "No one-time native approval decisions are available"
            )
        self._requested.add(item_id)
        self._request_ids.add(request_id)
        return CodexWorkspaceApproval(
            self.thread_id, self.turn_id, request_id, effect, reason, decisions
        )
