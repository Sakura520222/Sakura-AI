"""Fixture-only verification of GitHub Actions log transport fences."""

import asyncio
import socket
from contextlib import asynccontextmanager
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from loguru import logger
from multidict import CIMultiDict

from backend.core.github_app import GitHubAppClient
from backend.services import github_workflow_logs as logs

SCOPE = logs.GitHubJobLogScope("Owner/Project", 9, "a" * 40, 21, 2, 42)
INSTALLATION_TOKEN = "opaque-installation-token-fixture"
SIGNED_VALUE = "opaque-storage-signature-fixture"
SIGNED_LOCATION = (
    f"https://example.blob.core.windows.net/logs/test?sig={SIGNED_VALUE}%2b"
)
API_ENDPOINT = "https://api.github.com/repos/Owner/Project/actions/jobs/42/logs"


class FakeContent:
    def __init__(self, chunks):
        self.chunks = chunks
        self.read_count = 0

    async def iter_chunked(self, _size):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk


def response(status, headers=(), chunks=()):
    return SimpleNamespace(
        status=status, headers=CIMultiDict(headers), content=FakeContent(chunks)
    )


@pytest.fixture
def transport(monkeypatch):
    state = SimpleNamespace(
        responses=[],
        requests=[],
        sessions=[],
        addresses={},
        hostnames=[],
    )

    async def dns(host, port, *, type):
        assert port == 443 and type == socket.SOCK_STREAM
        state.hostnames.append(host)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
            for ip in state.addresses.get(host, ["8.8.8.8"])
        ]

    class Client:
        def __init__(self, **kwargs):
            self.connection = kwargs["connector"]
            self.options = kwargs
            state.sessions.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        @asynccontextmanager
        async def get(self, url, **kwargs):
            from urllib.parse import urlsplit

            address = str(url)
            host = urlsplit(address).hostname
            assert all(
                item["host"] == "8.8.8.8"
                for item in await self.connection.resolver.resolve(host)
            )
            assert self.connection.use_dns_cache is False
            assert kwargs["allow_redirects"] is False
            if not state.responses:
                pytest.fail(f"Unexpected request host: {host}")
            state.requests.append((self, address, kwargs["headers"]))
            item = state.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            yield item

    app = SimpleNamespace(get_actions_read_token=Mock(return_value=INSTALLATION_TOKEN))
    monkeypatch.setattr(logs, "GitHubAppClient", lambda: app)
    monkeypatch.setattr(
        logs.aiohttp, "TCPConnector", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(logs.aiohttp, "ClientSession", Client)
    state.install = app.get_actions_read_token
    state.dns = AsyncMock(side_effect=dns)

    async def resolve(host):
        # Exercise the real shared notification Webhook DNS validation while
        # mocking the only operation that would reach the network.
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", state.dns)
        return await public_addresses(host)

    public_addresses = logs.resolve_public_addresses
    monkeypatch.setattr(logs, "resolve_public_addresses", resolve)
    return state


def test_actions_token_is_minted_with_read_only_actions_permission(monkeypatch):
    app = GitHubAppClient()
    integration = Mock()
    integration.get_repo_installation.return_value.id = 17
    integration.get_access_token.return_value.token = INSTALLATION_TOKEN
    monkeypatch.setattr(app, "integration", integration)
    assert app.get_actions_read_token("Owner", "Project") == INSTALLATION_TOKEN
    integration.get_repo_installation.assert_called_once_with("Owner", "Project")
    integration.get_access_token.assert_called_once_with(
        17, permissions={"actions": "read"}
    )


@pytest.mark.asyncio
async def test_signed_storage_uses_separate_credential_free_session_and_safe_audit(
    transport,
):
    transport.responses.extend(
        [
            response(
                302, [("Location", SIGNED_LOCATION), ("Set-Cookie", "session=private")]
            ),
            response(
                200,
                [("Content-Type", "text/plain; charset=utf-8")],
                [
                    f"Test passed\n{SIGNED_LOCATION}\nAuthorization: Bearer {INSTALLATION_TOKEN}\n".encode(),
                    f"signature: {SIGNED_VALUE}+\n".encode(),
                ],
            ),
        ]
    )
    sink = StringIO()
    audit = logger.add(sink, format="{message} {extra}")
    try:
        result = await logs.read_verified_job_log(SCOPE)
    finally:
        logger.remove(audit)

    first, second = transport.requests
    assert first[0] is not second[0]
    assert first[1] == API_ENDPOINT
    assert first[2]["Authorization"] == f"Bearer {INSTALLATION_TOKEN}"
    assert second[1] == SIGNED_LOCATION
    assert second[2] == {
        "Accept-Encoding": "identity",
        "Range": f"bytes=0-{logs._DOWNLOAD_BYTES - 1}",
    }
    for session in transport.sessions:
        assert session.options["trust_env"] is False
        assert session.options["auto_decompress"] is False
        assert session.options["read_bufsize"] == 8192
        assert isinstance(session.options["cookie_jar"], aiohttp.DummyCookieJar)
    assert transport.hostnames == ["api.github.com", "example.blob.core.windows.net"]
    transport.install.assert_called_once_with("Owner", "Project")
    assert "Test passed" in result["log_excerpt"] and not result["log_truncated"]
    for secret in (INSTALLATION_TOKEN, SIGNED_LOCATION, SIGNED_VALUE):
        assert secret not in result["log_excerpt"]
        assert secret not in sink.getvalue()
    assert API_ENDPOINT not in sink.getvalue()
    for field in (
        "workflow_job_id",
        "workflow_run_attempt",
        "head_sha",
        "log_read_outcome",
    ):
        assert field in sink.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "http://example.blob.core.windows.net/log",
        "https://127.0.0.1/log",
        "https://example.blob.core.windows.net.example.test/log",
        "https://account@example.blob.core.windows.net/log",
        "https://example.blob.core.windows.net:8443/log",
        "https://example.blob.core.windows.net/log#redirect",
        "https://example.blob.core.windows.net/log\r\nX-Header: private",
        "//example.blob.core.windows.net/log",
    ],
)
async def test_invalid_storage_location_stops_before_dns(transport, location):
    transport.responses.append(response(302, [("Location", location)]))
    with pytest.raises(logs.GitHubJobLogError, match="download_target_rejected"):
        await logs.read_verified_job_log(SCOPE)
    assert transport.hostnames == ["api.github.com"]
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_mixed_public_and_private_dns_denies_download(transport):
    transport.responses.append(response(302, [("Location", SIGNED_LOCATION)]))
    transport.addresses["example.blob.core.windows.net"] = ["8.8.8.8", "10.0.0.1"]
    with pytest.raises(logs.GitHubJobLogError, match="non_public_dns"):
        await logs.read_verified_job_log(SCOPE)
    assert len(transport.requests) == 1 and len(transport.sessions) == 1


@pytest.mark.asyncio
async def test_github_credential_in_location_is_never_forwarded(transport):
    nested = "%256f" + INSTALLATION_TOKEN[1:]
    transport.responses.append(
        response(
            302,
            [("Location", f"https://example.blob.core.windows.net/log?read={nested}")],
        )
    )
    with pytest.raises(logs.GitHubJobLogError, match="credential_in_download_target"):
        await logs.read_verified_job_log(SCOPE)
    assert transport.hostnames == ["api.github.com"]
    assert len(transport.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (403, [], "github_access_denied"),
        (404, [], "job_log_unavailable"),
        (301, [("Location", SIGNED_LOCATION)], "invalid_github_redirect"),
        (
            302,
            [("Location", SIGNED_LOCATION), ("Location", SIGNED_LOCATION)],
            "invalid_github_redirect",
        ),
    ],
)
async def test_api_denial_and_invalid_response_do_not_download(
    transport, status, headers, error
):
    transport.responses.append(response(status, headers))
    with pytest.raises(logs.GitHubJobLogError, match=error):
        await logs.read_verified_job_log(SCOPE)
    assert transport.hostnames == ["api.github.com"]
    assert len(transport.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (
            302,
            [("Location", "https://example.blob.core.windows.net/second")],
            "download_redirect_rejected",
        ),
        (403, [], "job_log_unavailable"),
        (200, [("Content-Encoding", "gzip")], "unsupported_log_encoding"),
        (200, [("Content-Type", "application/zip")], "unsupported_log_encoding"),
        (206, [("Content-Range", "bytes 7-12/100")], "invalid_download_range"),
        (206, [("Content-Range", "bytes 0-999999/1000000")], "invalid_download_range"),
    ],
)
async def test_download_refuses_redirects_archives_and_bad_ranges(
    transport, status, headers, error
):
    blocked = response(status, headers, [b"must not read"])
    transport.responses.extend(
        [response(302, [("Location", SIGNED_LOCATION)]), blocked]
    )
    with pytest.raises(logs.GitHubJobLogError, match=error):
        await logs.read_verified_job_log(SCOPE)
    assert blocked.content.read_count == 0
    assert len(transport.requests) == 2


@pytest.mark.asyncio
async def test_ignorant_storage_cannot_exceed_download_budget_or_emit_a_partial_line(
    transport, monkeypatch
):
    monkeypatch.setattr(logs, "_DOWNLOAD_BYTES", 32)
    storage = response(
        200, chunks=(b"Build ok\n", b"unfinished-token-" * 10, b"never read")
    )
    transport.responses.extend(
        [response(302, [("Location", SIGNED_LOCATION)]), storage]
    )
    result = await logs.read_verified_job_log(SCOPE)
    assert result == {"log_excerpt": "Build ok\n", "log_truncated": True}
    assert storage.content.read_count == 2


@pytest.mark.asyncio
async def test_range_can_report_remaining_data(transport):
    storage = response(206, [("Content-Range", "bytes 0-8/26")], [b"Build ok\n"])
    transport.responses.extend(
        [response(302, [("Location", SIGNED_LOCATION)]), storage]
    )
    assert await logs.read_verified_job_log(SCOPE) == {
        "log_excerpt": "Build ok\n",
        "log_truncated": True,
    }


def test_preview_byte_limit_applies_to_multibyte_text(monkeypatch):
    monkeypatch.setattr(logs, "_PREVIEW_BYTES", 7)
    preview, truncated = logs._preview("测试通过\n".encode(), False)
    assert preview == "测试"
    assert truncated


@pytest.mark.asyncio
async def test_transport_error_never_exposes_presigned_location(transport):
    transport.responses.extend(
        [
            response(302, [("Location", SIGNED_LOCATION)]),
            aiohttp.ClientConnectionError(
                f"unsafe diagnostic body with {SIGNED_LOCATION}"
            ),
        ]
    )
    sink = StringIO()
    audit = logger.add(sink, format="{message} {extra}")
    try:
        with pytest.raises(
            logs.GitHubJobLogError, match="transport_unavailable"
        ) as error:
            await logs.read_verified_job_log(SCOPE)
    finally:
        logger.remove(audit)
    assert error.value.__suppress_context__
    assert SIGNED_VALUE not in str(error.value) and SIGNED_VALUE not in sink.getvalue()
