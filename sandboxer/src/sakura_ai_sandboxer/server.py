"""Host UDS entrypoint for sandboxd; no updater lifecycle is imported."""

from __future__ import annotations

import os
import signal
import socket
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from .app import create_app
from .claude_enrollment import CLAUDE_BACKEND, load_claude_enrollment
from .codex_enrollment import EnrollmentUnavailable, load_codex_enrollment
from .config import SandboxdConfig, canonicalize_socket_path
from .managed_protocol import BACKEND, OPENCODE_BACKEND
from .opencode_enrollment import load_opencode_enrollment
from .provider_registration_ipc import UnixProviderAuthorizer
from .runtime_factory import create_runtime

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _assert_no_link_components(path: Path) -> None:
    """Reject symlink/reparse parents before creating the UDS directory."""

    current = Path(path.anchor or path.root or ".")
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        current = current / part
        if _is_link_or_reparse(current):
            raise RuntimeError(
                "sandbox socket root contains a symlink or reparse point"
            )


def validate_socket_filesystem(config: SandboxdConfig) -> tuple[Path, Path]:
    """Validate lexical and filesystem ownership boundaries before bind.

    UID/GID ownership and mode ``0660`` are deployment responsibilities for the
    next lifecycle slice.  This function intentionally only prevents path
    aliasing and unsafe replacement; it never follows or removes an existing
    socket.
    """

    socket_path = Path(canonicalize_socket_path(config.socket_path))
    root_path = Path(canonicalize_socket_path(config.socket_root or socket_path.parent))
    try:
        socket_path.relative_to(root_path)
    except ValueError as exc:
        raise RuntimeError("sandbox socket is outside its configured root") from exc
    _assert_no_link_components(root_path)
    _assert_no_link_components(socket_path.parent)
    if socket_path.exists() or socket_path.is_symlink():
        if _is_link_or_reparse(socket_path) or not stat.S_ISSOCK(
            os.lstat(socket_path).st_mode
        ):
            raise RuntimeError("sandbox socket path already exists and is not a socket")
        raise RuntimeError("sandbox socket path is already occupied")
    return root_path, socket_path


def _unlink_bound_socket(path: Path, bound: os.stat_result) -> None:
    with suppress(FileNotFoundError):
        current = path.lstat()
        if stat.S_ISSOCK(current.st_mode) and os.path.samestat(current, bound):
            path.unlink()


def _bind_secure_socket(config: SandboxdConfig, socket_path: Path) -> socket.socket:
    """Bind the UDS before uvicorn starts accepting requests.

    Binding first avoids a window in which a newly-created socket has the
    process umask's permissions or the wrong group.  Ownership failures are
    fatal rather than silently widening access.
    """

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = None
    try:
        listener.bind(str(socket_path))
        bound = socket_path.lstat()
        os.chown(str(socket_path), config.socket_owner, config.socket_group)
        os.chmod(str(socket_path), config.socket_mode)
        listener.listen(128)
        return listener
    except BaseException:
        listener.close()
        if bound is not None:
            _unlink_bound_socket(socket_path, bound)
        raise


def _deployment_enrollment(config, load):
    root = Path(config.socket_root)
    try:
        enrollment = load(root)
    except EnrollmentUnavailable:
        return None
    if enrollment is not None and (
        Path(config.socket_path).parent != root
        or config.docker_binary != "docker"
        or enrollment.image_digest == config.runner_image_digest
        or config.socket_owner != enrollment.daemon_uid
        or config.socket_group != enrollment.socket_group
        or (os.geteuid(), os.getegid())
        != (enrollment.daemon_uid, enrollment.daemon_gid)
    ):
        return None
    return enrollment


def create_deployment_app(config: SandboxdConfig):
    """Enable enrollment only for the protected, verified deployment profiles."""
    enrollment = _deployment_enrollment(config, load_codex_enrollment)
    opencode = _deployment_enrollment(config, load_opencode_enrollment)
    claude = _deployment_enrollment(config, load_claude_enrollment)
    if (
        enrollment is not None
        and opencode is not None
        and enrollment.image_digest == opencode.image_digest
    ):
        opencode = None
    if claude is not None and any(
        policy is not None and policy.image_digest == claude.image_digest
        for policy in (enrollment, opencode)
    ):
        claude = None
    if enrollment is None and opencode is None and claude is None:
        return create_app(config, runtime=create_runtime(config))

    runtime = create_runtime(
        config,
        managed_enrollment=enrollment,
        managed_opencode_enrollment=opencode,
        managed_claude_enrollment=claude,
    )
    if enrollment is None and all(
        policy is None or policy.model_id is None for policy in (opencode, claude)
    ):
        return create_app(config, runtime=runtime)
    authorities = {}

    async def authorize(scope):
        if scope.backend == OPENCODE_BACKEND:
            policy = opencode
            admitted = policy is not None and policy.admits(
                image_digest=scope.image_digest, model_id=scope.model_id
            )
        elif scope.backend == CLAUDE_BACKEND:
            policy = claude
            admitted = policy is not None and policy.admits(
                image_digest=scope.image_digest, model_id=scope.model_id
            )
        elif scope.backend == BACKEND:
            policy = enrollment
            admitted = policy is not None and policy.admits(
                image_digest=scope.image_digest,
                model_id=scope.model_id,
                read_tool_requested=scope.read_tool is not None,
                chat_requested=scope.chat is not None,
                workspace_mode=scope.workspace_mode,
            )
        else:
            return False
        if not admitted:
            return False
        authority = authorities.get(scope.backend)
        if authority is None:
            try:
                authority = UnixProviderAuthorizer(
                    policy.authority_root,
                    app_uid=policy.app_uid,
                    app_gid=policy.app_gid,
                    socket_group=policy.socket_group,
                )
            except OSError, RuntimeError:
                # A daemon can start before the App. No scope is admitted
                # until it sees the protected listener and its real peer.
                return False
            authorities[scope.backend] = authority
        return await authority(scope) and policy.current()

    return create_app(
        config,
        runtime=runtime,
        managed_models=frozenset({enrollment.model_id}) if enrollment else frozenset(),
        enrollment_image_digest=enrollment.image_digest if enrollment else None,
        authorize_provider_registration=authorize,
    )


def _exit_after_sigterm(signum: int, _frame) -> None:
    raise SystemExit(128 + signum)


@contextmanager
def _cleanup_on_sigterm() -> Iterator[None]:
    if (
        threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGTERM) != signal.SIG_DFL
    ):
        yield
        return
    # Uvicorn re-raises captured signals after restoring the previous handler.
    # Preserve the exit status while allowing our socket cleanup to run.
    previous = signal.signal(signal.SIGTERM, _exit_after_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def serve(config: SandboxdConfig) -> None:
    """Run the daemon on its dedicated Unix socket through uvicorn."""

    import uvicorn

    # Construct the real runtime before creating the listener.  Missing
    # Docker configuration is a fatal startup error; it must never produce a
    # healthy socket backed by ``UnavailableRuntimeAdapter``.
    app = create_deployment_app(config)
    root_path, socket_path = validate_socket_filesystem(config)
    root_path.mkdir(parents=True, exist_ok=True)
    _assert_no_link_components(root_path)
    with _cleanup_on_sigterm():
        listener = _bind_secure_socket(config, socket_path)
        bound = None
        try:
            bound = socket_path.lstat()
            # Pass the already-bound descriptor so uvicorn never recreates the
            # socket with an uncontrolled umask/ownership.
            uvicorn.run(app, fd=listener.fileno(), log_level="info")
        finally:
            listener.close()
            if bound is not None:
                _unlink_bound_socket(socket_path, bound)


__all__ = ["create_deployment_app", "serve", "validate_socket_filesystem"]
