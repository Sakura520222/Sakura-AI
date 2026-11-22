"""Codex App Server v0.170.0 approval fields, separate from effect admission."""

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

CODEX_WORKSPACE_ENVIRONMENT_ID = "sakura-workspace"
CODEX_WORKSPACE_EXEC_URL = "ws://127.0.0.1:7446"


class CodexApprovalMode(StrEnum):
    ASK = "ask"
    AUTO = "auto"
    BYPASS = "bypass"


@dataclass(frozen=True)
class CodexApprovalParameters:
    policy: Literal["on-request", "never"]
    reviewer: Literal["user", "auto_review"]

    def rpc_fields(self) -> dict[str, str]:
        return {"approvalPolicy": self.policy, "approvalsReviewer": self.reviewer}


# The native wire projection does not authorize a tool, pick a sandbox, or
# change any outer permissions. A managed tool lane must admit the mode first.
NATIVE_APPROVAL_PARAMETERS = MappingProxyType(
    {
        CodexApprovalMode.ASK: CodexApprovalParameters("on-request", "user"),
        CodexApprovalMode.AUTO: CodexApprovalParameters("on-request", "auto_review"),
        CodexApprovalMode.BYPASS: CodexApprovalParameters("never", "user"),
    }
)

# This is a deny-only protocol guard, independent of product approval modes.
PROTECTED_TEXT_APPROVALS = CodexApprovalParameters("never", "user")


@dataclass(frozen=True, slots=True)
class CodexWorkspacePolicy:
    """Native approval settings for a workspace already isolated by its host."""

    mode: CodexApprovalMode
    isolated_executor: bool = False

    def environment_fields(self) -> dict:
        if not self.isolated_executor:
            return {}
        return {
            "environments": [
                {"environmentId": CODEX_WORKSPACE_ENVIRONMENT_ID, "cwd": "/workspace"}
            ]
        }

    def thread_fields(self) -> dict:
        return {
            "cwd": "/workspace",
            "sandbox": "read-only"
            if self.mode == CodexApprovalMode.ASK
            else "workspace-write",
            **NATIVE_APPROVAL_PARAMETERS[self.mode].rpc_fields(),
            **self.environment_fields(),
        }

    def turn_fields(self) -> dict:
        if self.mode == CodexApprovalMode.BYPASS:
            sandbox = {"type": "externalSandbox", "networkAccess": "restricted"}
        elif self.mode == CodexApprovalMode.ASK:
            sandbox = {"type": "readOnly", "networkAccess": False}
        else:
            sandbox = {
                "type": "workspaceWrite",
                "writableRoots": ["/workspace"],
                "networkAccess": False,
            }
        return {
            **NATIVE_APPROVAL_PARAMETERS[self.mode].rpc_fields(),
            "sandboxPolicy": sandbox,
            **self.environment_fields(),
        }
