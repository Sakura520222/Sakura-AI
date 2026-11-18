"""Read a bounded Actions log preview for a GitHub job verified by the tool."""

import asyncio
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, urlsplit

import aiohttp
from loguru import logger
from yarl import URL

from backend.core.github_app import GitHubAppClient
from backend.core.log_sanitizer import (
    _replace_encoded_secret,
    sanitize_text,
    sensitive_log_scope,
)
from backend.services.notification_webhook import (
    _PinnedResolver,
    resolve_public_addresses,
)

_API_HOST = "api.github.com"
_RESULTS_HOST = "results-receiver.actions.githubusercontent.com"
_BLOB_HOST = re.compile(r"[a-z0-9]{3,24}\.blob\.core\.windows\.net")
_DOWNLOAD_BYTES = 64 * 1024
_PREVIEW_BYTES = 16 * 1024
_URL_LIMIT = 4096
_CONTENT_RANGE = re.compile(r"bytes 0-([0-9]{1,12})/([0-9]{1,12})")
_ANSI = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f]")


class GitHubJobLogError(RuntimeError):
    """A sanitized reason suitable for audit logs and tool error output."""


@dataclass(frozen=True, slots=True)
class GitHubJobLogScope:
    repository: str
    pr_number: int
    head_sha: str
    run_id: int
    run_attempt: int
    job_id: int


def _storage_host(location: str) -> str:
    if (
        not isinstance(location, str)
        or len(location) > _URL_LIMIT
        or not location.isascii()
        or "\\" in location
        or "#" in location
        or any(ord(char) <= 32 or ord(char) == 127 for char in location)
    ):
        raise GitHubJobLogError("download_target_rejected")
    try:
        parts = urlsplit(location)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        raise GitHubJobLogError("download_target_rejected") from None
    if (
        parts.scheme != "https"
        or parts.netloc not in {host, f"{host}:443"}
        or port not in (None, 443)
        or not parts.path
        or (host != _RESULTS_HOST and not _BLOB_HOST.fullmatch(host))
    ):
        raise GitHubJobLogError("download_target_rejected")
    return host


@asynccontextmanager
async def _pinned_session(host: str):
    """Apply the established DNS admission and pin the TLS connection to those IPs."""
    from backend.services.notification_service import NotificationProviderPermanentError

    try:
        addresses = await resolve_public_addresses(host)
    except NotificationProviderPermanentError:
        raise GitHubJobLogError("non_public_dns") from None
    connector = aiohttp.TCPConnector(
        resolver=_PinnedResolver(host, addresses), use_dns_cache=False
    )
    async with aiohttp.ClientSession(
        connector=connector,
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
        raise_for_status=False,
        read_bufsize=8192,
        timeout=aiohttp.ClientTimeout(total=8, sock_connect=5, sock_read=5),
    ) as session:
        yield session


async def _issue_download_location(scope: GitHubJobLogScope, token: str) -> str:
    owner, repo = (quote(part, safe="") for part in scope.repository.split("/"))
    endpoint = (
        f"https://{_API_HOST}/repos/{owner}/{repo}/actions/jobs/{scope.job_id}/logs"
    )
    with sensitive_log_scope(token, endpoint):
        async with _pinned_session(_API_HOST) as session:
            async with session.get(
                endpoint,
                allow_redirects=False,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                },
            ) as response:
                if response.status in (401, 403):
                    raise GitHubJobLogError("github_access_denied")
                if response.status in (404, 410):
                    raise GitHubJobLogError("job_log_unavailable")
                locations = response.headers.getall("Location", [])
                if response.status != 302 or len(locations) != 1:
                    raise GitHubJobLogError("invalid_github_redirect")
                return locations[0]


async def _read_download(location: str, host: str) -> tuple[bytes, bool]:
    async with _pinned_session(host) as session:
        # Preserve encoding of the signed query, and never reuse the API session.
        async with session.get(
            URL(location, encoded=True),
            allow_redirects=False,
            headers={
                "Accept-Encoding": "identity",
                "Range": f"bytes=0-{_DOWNLOAD_BYTES - 1}",
            },
        ) as response:
            if response.status in (401, 403, 404, 410):
                raise GitHubJobLogError("job_log_unavailable")
            if 300 <= response.status < 400:
                raise GitHubJobLogError("download_redirect_rejected")
            if response.status not in (200, 206):
                raise GitHubJobLogError("download_unavailable")
            media_type = (
                response.headers.get("Content-Type", "")
                .partition(";")[0]
                .strip()
                .lower()
            )
            if (
                media_type not in {"", "text/plain", "application/octet-stream"}
                or response.headers.get("Content-Encoding", "identity").strip().lower()
                != "identity"
            ):
                raise GitHubJobLogError("unsupported_log_encoding")
            expected = None
            partial = False
            if response.status == 206:
                match = _CONTENT_RANGE.fullmatch(
                    response.headers.get("Content-Range", "")
                )
                if match is None:
                    raise GitHubJobLogError("invalid_download_range")
                end, total = map(int, match.groups())
                expected = end + 1
                if expected > _DOWNLOAD_BYTES or total < expected:
                    raise GitHubJobLogError("invalid_download_range")
                partial = total > expected
            data = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                data.extend(chunk[: _DOWNLOAD_BYTES + 1 - len(data)])
                if len(data) > _DOWNLOAD_BYTES:
                    break
            if expected is not None and len(data) != expected:
                raise GitHubJobLogError("invalid_download_range")
            truncated = partial or len(data) > _DOWNLOAD_BYTES
            return bytes(data[:_DOWNLOAD_BYTES]), truncated


def _preview(data: bytes, truncated: bool) -> tuple[str, bool]:
    if truncated:
        # A cut-off line could end halfway through a credential. Preserve only
        # complete lines for the shared sanitizer to evaluate.
        data = data[: data.rfind(b"\n") + 1]
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise GitHubJobLogError("unsupported_log_encoding") from None
    if "\x00" in text:
        raise GitHubJobLogError("unsupported_log_encoding")
    text = (
        _CONTROL_CHARACTERS.sub("", _ANSI.sub("", text))
        .replace("\r\n", "\n")
        .replace("\r", "")
    )
    scrubbed = sanitize_text(text).encode()
    if len(scrubbed) <= _PREVIEW_BYTES:
        return scrubbed.decode(), truncated
    return scrubbed[:_PREVIEW_BYTES].decode(errors="ignore"), True


async def read_verified_job_log(scope: GitHubJobLogScope) -> dict:
    """Accept only trusted identity fields, never a caller-supplied download URL."""
    from backend.services.chat_tools import valid_repository

    if (
        not isinstance(scope.repository, str)
        or not valid_repository(scope.repository)
        or not isinstance(scope.head_sha, str)
        or not re.fullmatch(r"[a-f0-9]{40}", scope.head_sha)
        or any(
            type(value) is not int or value <= 0
            for value in (
                scope.pr_number,
                scope.run_id,
                scope.run_attempt,
                scope.job_id,
            )
        )
    ):
        raise GitHubJobLogError("invalid_job_scope")

    outcome = "interrupted"
    preview_bytes = 0
    truncated = False
    try:
        async with asyncio.timeout(15):
            owner, name = scope.repository.split("/")
            token = await asyncio.to_thread(
                GitHubAppClient().get_actions_read_token, owner, name
            )
            if not isinstance(token, str) or not token:
                raise GitHubJobLogError("github_access_denied")
            location = await _issue_download_location(scope, token)
            with sensitive_log_scope(token, location):
                host = _storage_host(location)
                if _replace_encoded_secret(location, token) != location:
                    raise GitHubJobLogError("credential_in_download_target")
                # Redact the exact URL and its signed query values if the job
                # output itself happens to print them.
                secrets = [
                    value
                    for _, value in parse_qsl(urlsplit(location).query)
                    if len(value) >= 8
                ]
                with sensitive_log_scope(*secrets):
                    data, truncated = await _read_download(location, host)
                    excerpt, truncated = _preview(data, truncated)
            preview_bytes = len(excerpt.encode())
            outcome = "read"
            return {"log_excerpt": excerpt, "log_truncated": truncated}
    except GitHubJobLogError as exc:
        outcome = str(exc)
        raise
    except Exception:
        outcome = "transport_unavailable"
        raise GitHubJobLogError(outcome) from None
    finally:
        logger.bind(
            repo_full_name=scope.repository,
            pr_number=scope.pr_number,
            head_sha=scope.head_sha,
            workflow_run_id=scope.run_id,
            workflow_run_attempt=scope.run_attempt,
            workflow_job_id=scope.job_id,
            log_read_outcome=outcome,
            log_preview_bytes=preview_bytes,
            log_truncated=truncated,
        ).info("GitHub Actions job log read")
