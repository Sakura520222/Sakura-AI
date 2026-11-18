"""Main app helper tests"""

import asyncio
import contextvars
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse

from backend import main
from backend.core import logging_bridge, time_service
from backend.core.config import Settings
from backend.main import (
    _format_duration,
    _get_allowed_origins,
    _get_webui_error_user,
    _should_start_background_tasks,
    get_startup_info,
    get_system_info_dict,
)
from backend.services.database_reset_runtime_service import (
    DatabaseResetRuntimeBindingError,
    get_runtime_supervisor,
)


def test_create_startup_log_file_is_unique_for_each_start(tmp_path):
    startup_time = datetime(2026, 8, 1, 12, 34, 56, 123456, tzinfo=UTC)

    first_log = logging_bridge._create_startup_log_file(
        tmp_path,
        started_at=startup_time,
        process_id=4321,
    )
    second_log = logging_bridge._create_startup_log_file(
        tmp_path,
        started_at=startup_time,
        process_id=4321,
    )

    assert first_log.name == "app_20260801_123456_123456Z_pid4321.log"
    assert second_log.name == "app_20260801_123456_123456Z_pid4321_1.log"
    assert first_log.is_file()
    assert second_log.is_file()


def test_configure_logging_uses_a_new_file_for_each_start(monkeypatch, tmp_path):
    remove = Mock()
    add = Mock()
    install_standard_bridge = Mock()
    app_log_path = tmp_path / "app_20260801_123456_123456Z_pid4321.log"
    cleanup = Mock()
    monkeypatch.setattr(logging_bridge.logger, "remove", remove)
    monkeypatch.setattr(logging_bridge.logger, "add", add)
    monkeypatch.setattr(
        logging_bridge,
        "install_standard_logging_bridge",
        install_standard_bridge,
    )
    monkeypatch.setattr(logging_bridge, "_cleanup_expired_app_logs", cleanup)
    monkeypatch.setattr(
        logging_bridge,
        "_create_startup_log_file",
        Mock(return_value=app_log_path),
    )

    logging_bridge.configure_logging()

    assert add.call_args_list[1] == call(
        str(app_log_path),
        format=logging_bridge._format_record,
        serialize=True,
        rotation=logging_bridge.APP_LOG_ROTATION,
        retention=cleanup,
        level=0,
        filter=logging_bridge._sink_filter,
        diagnose=False,
        backtrace=False,
    )
    install_standard_bridge.assert_called_once()
    remove.assert_called_once()
    cleanup.assert_called_once()


class RequestStub:
    def __init__(self, token: str | None):
        self.cookies = {"webui_token": token} if token else {}


def test_get_webui_error_user_decodes_cookie_payload():
    payload = {
        "sub": "octocat",
        "role": "super_admin",
        "user_id": 123,
        "github_id": 456,
        "avatar_url": "https://example.com/avatar.png",
    }

    with patch("backend.main.decode_access_token", return_value=payload):
        user = _get_webui_error_user(RequestStub("token"))

    assert user == payload


def test_get_webui_error_user_returns_none_without_valid_payload():
    with patch("backend.main.decode_access_token", return_value=None):
        assert _get_webui_error_user(RequestStub("token")) is None

    assert _get_webui_error_user(RequestStub(None)) is None


def test_get_webui_error_user_returns_none_when_decode_fails():
    with patch("backend.main.decode_access_token", side_effect=RuntimeError("boom")):
        assert _get_webui_error_user(RequestStub("token")) is None


def test_get_allowed_origins_includes_local_development_origins():
    settings = Settings(
        sakura_env="development",
        app_domain="example.com",
        app_port=9000,
    )

    origins = _get_allowed_origins(settings)

    assert "https://example.com" in origins
    assert "http://localhost:9000" in origins
    assert "http://127.0.0.1:9000" in origins


def test_get_allowed_origins_production_excludes_localhost():
    settings = Settings(app_domain="example.com", app_port=9000)

    origins = _get_allowed_origins(settings)

    assert "https://example.com" in origins
    assert "http://localhost:9000" not in origins
    assert "http://127.0.0.1:9000" not in origins


def test_background_tasks_can_be_skipped_for_local_development():
    settings = Settings(sakura_skip_background_tasks=True)

    assert _should_start_background_tasks(settings) is False
    assert _should_start_background_tasks(Settings(sakura_dev_bootstrap=True)) is False
    assert _should_start_background_tasks(Settings()) is True


@pytest.mark.anyio
async def test_lifespan_does_not_yield_when_database_initialization_fails(monkeypatch):
    database_url = "mysql+asyncmy://db/app"

    monkeypatch.setattr(main, "is_bootstrap_mode", lambda: False)
    monkeypatch.setattr(
        main,
        "read_connection_config",
        lambda: {"database_url": database_url},
    )
    monkeypatch.setattr(main.settings, "database_url", database_url)
    monkeypatch.setattr(main, "_should_start_background_tasks", lambda _: False)

    async def fail_init_db():
        raise RuntimeError("migration failed")

    monkeypatch.setattr("backend.models.init_db", fail_init_db)

    with pytest.raises(RuntimeError, match="migration failed"):
        async with main.lifespan(main.app):
            pytest.fail("lifespan yielded after database initialization failed")

    with pytest.raises(DatabaseResetRuntimeBindingError):
        get_runtime_supervisor()


@pytest.mark.anyio
async def test_lifespan_does_not_yield_when_required_timezone_load_fails(monkeypatch):
    database_url = "mysql+asyncmy://db/app"

    monkeypatch.setattr(main, "is_bootstrap_mode", lambda: False)
    monkeypatch.setattr(
        main,
        "read_connection_config",
        lambda: {"database_url": database_url},
    )
    monkeypatch.setattr(main.settings, "database_url", database_url)
    monkeypatch.setattr(main, "_should_start_background_tasks", lambda _: False)

    async def no_op_init_db():
        return None

    async def fail_required_timezone_load(*, required_keys):
        assert required_keys == {"app_timezone"}
        raise RuntimeError("required app_timezone load failed")

    monkeypatch.setattr("backend.models.init_db", no_op_init_db)
    monkeypatch.setattr(
        "backend.core.config.load_dynamic_configs_to_settings",
        fail_required_timezone_load,
    )

    with pytest.raises(RuntimeError, match="app_timezone"):
        async with main.lifespan(main.app):
            pytest.fail("lifespan yielded after required timezone load failed")

    with pytest.raises(DatabaseResetRuntimeBindingError):
        get_runtime_supervisor()


@pytest.mark.anyio
async def test_bootstrap_lifespan_does_not_resolve_application_timezone(monkeypatch):
    _patch_minimal_lifespan_shutdown(monkeypatch)
    monkeypatch.setattr(
        main,
        "initialize_time_service",
        Mock(side_effect=AssertionError("timezone resolved before configuration load")),
    )
    app = FastAPI()

    async with main.lifespan(app):
        assert get_runtime_supervisor() is app.state.database_reset_runtime_supervisor


def _patch_minimal_lifespan_shutdown(monkeypatch):
    from backend.webui.sse import sse_manager

    async def no_op_quiesce(_app):
        return None

    async def no_op_close():
        return None

    monkeypatch.setattr(main, "is_bootstrap_mode", lambda: True)
    monkeypatch.setattr(main, "_should_start_background_tasks", lambda _: False)
    monkeypatch.setattr(main, "generate_setup_token", lambda: None)
    monkeypatch.setattr(sse_manager, "resume", lambda: None)
    monkeypatch.setattr(
        "backend.services.database_reset_runtime_service.quiesce_database_reset_runtime",
        no_op_quiesce,
    )
    monkeypatch.setattr(main, "stop_telegram_bot", no_op_close)
    monkeypatch.setattr(
        "backend.services.embedding_service.close_embedding_service", no_op_close
    )
    monkeypatch.setattr(
        "backend.services.embedding_service.close_reranker_service", no_op_close
    )


@pytest.mark.anyio
async def test_lifespan_resolves_persisted_timezone_after_database_load(monkeypatch):
    _patch_minimal_lifespan_shutdown(monkeypatch)
    database_url = "mysql+asyncmy://db/app"
    monkeypatch.setattr(main, "is_bootstrap_mode", lambda: False)
    monkeypatch.setattr(
        main,
        "read_connection_config",
        lambda: {"database_url": database_url},
    )
    monkeypatch.setattr(main.settings, "database_url", database_url)
    monkeypatch.setattr(main.settings, "app_timezone", "system")

    async def no_op_init_db():
        return None

    async def load_persisted_timezone(*, required_keys):
        assert required_keys == {"app_timezone"}
        main.settings.app_timezone = "UTC"

    monkeypatch.setattr("backend.models.init_db", no_op_init_db)
    monkeypatch.setattr(
        "backend.core.config.load_dynamic_configs_to_settings",
        load_persisted_timezone,
    )
    monkeypatch.setattr(
        time_service,
        "get_localzone_name",
        Mock(side_effect=RuntimeError("system timezone unavailable")),
    )

    # 3.5 段统一节配置加载：测试环境无真实 DB，stub 掉 session 与加载函数
    class _NullSession:
        commit = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    async def no_op_load_section_configs(_session):
        return None

    async def no_op_migrate_yaml_files(_db):
        return []

    monkeypatch.setattr("backend.models.database.async_session", lambda: _NullSession())
    monkeypatch.setattr(
        "backend.core.config_sections.load_section_configs",
        no_op_load_section_configs,
    )
    monkeypatch.setattr(
        "backend.services.retrieval_model_migration.migrate_retrieval_model_config",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "backend.core.config_sections.migrate_yaml_files_to_db",
        no_op_migrate_yaml_files,
    )
    app = FastAPI()

    async with main.lifespan(app):
        assert main.get_time_service().resolved_timezone == "UTC"


@pytest.mark.anyio
async def test_lifespan_loads_section_configs_after_dynamic_settings(monkeypatch):
    """lifespan 应在动态配置加载后加载统一节配置存储并刷新 facade。"""
    _patch_minimal_lifespan_shutdown(monkeypatch)
    database_url = "mysql+asyncmy://db/app"
    monkeypatch.setattr(main, "is_bootstrap_mode", lambda: False)
    monkeypatch.setattr(
        main,
        "read_connection_config",
        lambda: {"database_url": database_url},
    )
    monkeypatch.setattr(main.settings, "database_url", database_url)
    monkeypatch.setattr(main.settings, "app_timezone", "UTC")

    async def no_op_init_db():
        return None

    async def no_op_dynamic_load(*, required_keys):
        return None

    monkeypatch.setattr("backend.models.init_db", no_op_init_db)
    monkeypatch.setattr(
        "backend.core.config.load_dynamic_configs_to_settings",
        no_op_dynamic_load,
    )

    loaded_with = []
    migrated_with = []

    class _NullSession:
        commit = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    async def record_load_section_configs(session):
        loaded_with.append(session)

    async def record_migrate_yaml_files(db):
        migrated_with.append(db)

    monkeypatch.setattr("backend.models.database.async_session", lambda: _NullSession())
    monkeypatch.setattr(
        "backend.core.config_sections.load_section_configs",
        record_load_section_configs,
    )
    monkeypatch.setattr(
        "backend.services.retrieval_model_migration.migrate_retrieval_model_config",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "backend.core.config_sections.migrate_yaml_files_to_db",
        record_migrate_yaml_files,
    )
    label_reload = Mock()
    monkeypatch.setattr(
        "backend.services.label_service.label_service.reload_labels",
        label_reload,
    )

    app = FastAPI()
    async with main.lifespan(app):
        # 一次性迁移在节存储加载之前执行，两者共用同一 session
        assert len(migrated_with) == 1
        assert len(loaded_with) == 1
        assert migrated_with[0] is loaded_with[0]
    label_reload.assert_called_once_with()


@pytest.mark.anyio
async def test_lifespan_resets_runtime_binding_after_normal_shutdown(monkeypatch):
    _patch_minimal_lifespan_shutdown(monkeypatch)
    app = FastAPI()

    async with main.lifespan(app):
        supervisor = get_runtime_supervisor()
        assert supervisor is app.state.database_reset_runtime_supervisor

    with pytest.raises(DatabaseResetRuntimeBindingError):
        get_runtime_supervisor()


@pytest.mark.anyio
async def test_lifespan_resets_runtime_binding_when_cancelled_at_yield(monkeypatch):
    _patch_minimal_lifespan_shutdown(monkeypatch)
    app = FastAPI()

    with pytest.raises(asyncio.CancelledError):
        async with main.lifespan(app):
            assert (
                get_runtime_supervisor() is app.state.database_reset_runtime_supervisor
            )
            raise asyncio.CancelledError

    with pytest.raises(DatabaseResetRuntimeBindingError):
        get_runtime_supervisor()


def test_unbound_runtime_check_uses_an_empty_context():
    with pytest.raises(DatabaseResetRuntimeBindingError):
        contextvars.Context().run(get_runtime_supervisor)


@pytest.mark.anyio
async def test_rate_limit_handler_returns_sync_slowapi_response_without_await(
    monkeypatch,
):
    expected = JSONResponse({"detail": "rate limit"}, status_code=429)

    def fake_rate_limit_exceeded_handler(_request, _exc):
        return expected

    monkeypatch.setattr(
        main,
        "_rate_limit_exceeded_handler",
        fake_rate_limit_exceeded_handler,
    )

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/example",
            "headers": [(b"accept", b"application/json")],
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("testclient", 123),
        }
    )

    response = await main.rate_limit_exception_handler(request, object())

    assert response is expected


def test_format_duration_milliseconds():
    assert _format_duration(0.5) == "500ms"
    assert _format_duration(0.123) == "123ms"
    assert _format_duration(0) == "0ms"


def test_format_duration_seconds():
    assert _format_duration(1) == "1.0s"
    assert _format_duration(5.5) == "5.5s"
    assert _format_duration(59.9) == "59.9s"


def test_format_duration_minutes():
    assert _format_duration(60) == "1m 0s"
    assert _format_duration(90) == "1m 30s"
    assert _format_duration(3599) == "59m 59s"


def test_format_duration_hours():
    assert _format_duration(3600) == "1h 0m 0s"
    assert _format_duration(3661) == "1h 1m 1s"
    assert _format_duration(7200) == "2h 0m 0s"


def test_get_startup_info_returns_none_when_not_started():
    """lifespan 未执行时，startup_info 中 startup_time 应为 None"""
    with (
        patch.object(main, "_startup_finished_at", 0.0),
        patch.object(main, "_startup_duration", 0.0),
        patch.object(main, "_startup_finished_monotonic", None),
    ):
        info = get_startup_info()
    assert info["startup_time"] is None
    assert info["startup_duration_seconds"] == 0.0
    assert info["uptime_seconds"] == 0


def test_get_startup_info_returns_valid_data_after_startup():
    """模拟 lifespan 已执行后，startup_info 应包含有效数据"""
    now_mono = main.get_time_service().monotonic()
    fake_finished = datetime.now(UTC).timestamp() - 120
    fake_duration = 3.45  # 启动耗时 3.45 秒

    with (
        patch.object(main, "_startup_finished_at", fake_finished),
        patch.object(main, "_startup_duration", fake_duration),
        patch.object(main, "_startup_finished_monotonic", now_mono - 120),
        patch.object(
            main,
            "_startup_finished_instant_utc",
            datetime.fromtimestamp(fake_finished, tz=UTC),
        ),
    ):
        info = get_startup_info()

    assert info["startup_time"] is not None
    assert info["startup_time"].endswith("Z")
    assert info["startup_duration_seconds"] == 3.45
    # uptime 应大约为 120 秒（允许 ±1 秒误差）
    assert 119 <= info["uptime_seconds"] <= 121


def test_get_system_info_dict_contains_formatted_fields():
    """get_system_info_dict 应包含所有格式化字段和版本号"""
    now_mono = main.get_time_service().monotonic()
    fake_finished = datetime.now(UTC).timestamp() - 3600
    fake_duration = 2.5  # 启动耗时 2.5 秒

    with (
        patch.object(main, "_startup_finished_at", fake_finished),
        patch.object(main, "_startup_duration", fake_duration),
        patch.object(main, "_startup_finished_monotonic", now_mono - 3600),
        patch.object(
            main,
            "_startup_finished_instant_utc",
            datetime.fromtimestamp(fake_finished, tz=UTC),
        ),
    ):
        info = get_system_info_dict()

    assert info["startup_time"] is not None
    assert info["startup_duration_seconds"] == 2.5
    assert info["startup_duration_formatted"] == "2.5s"
    assert 3599 <= info["uptime_seconds"] <= 3601
    assert info["uptime_formatted"] is not None and "h" in info["uptime_formatted"]
    assert info["version"] is not None


def test_get_system_info_dict_before_startup():
    """lifespan 未执行时，get_system_info_dict 应返回合理的默认值"""
    with (
        patch.object(main, "_startup_finished_at", 0.0),
        patch.object(main, "_startup_duration", 0.0),
        patch.object(main, "_startup_finished_monotonic", None),
    ):
        info = get_system_info_dict()

    assert info["startup_time"] is None
    assert info["startup_duration_seconds"] == 0.0
    assert info["startup_duration_formatted"] == "0ms"
    assert info["uptime_seconds"] == 0
    assert info["uptime_formatted"] == "0ms"
    assert info["version"] is not None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("deploy_mode", "build_channel", "checks_channel"),
    [
        ("source", "source", False),
        ("source", "development", False),
        ("image", "stable", True),
        ("image", "development", True),
    ],
)
async def test_lifespan_installs_shared_manual_checker_before_background_skip(
    monkeypatch, deploy_mode, build_channel, checks_channel
):
    from unittest.mock import AsyncMock

    from backend.api.v1 import version
    from backend.services.update_checker import GitHubReleasesClient, UpdateChecker

    _patch_minimal_lifespan_shutdown(monkeypatch)
    monkeypatch.setattr(main, "is_bootstrap_mode", lambda: False)
    monkeypatch.setattr(
        main, "_should_start_background_tasks", _should_start_background_tasks
    )
    # Lifespan applies the deployment connection to this cached singleton.
    # Register the field with monkeypatch so that setup/backup tests keep their own deployment.
    monkeypatch.setattr(main.settings, "database_url", "")
    monkeypatch.setattr(main.settings, "sakura_skip_background_tasks", True)
    monkeypatch.setattr(main.settings, "sakura_deploy_mode", deploy_mode)
    monkeypatch.setattr(main.settings, "app_timezone", "UTC")
    monkeypatch.setattr(
        main,
        "read_connection_config",
        lambda: {"database_url": "mysql+asyncmy://db/app"},
    )
    monkeypatch.setattr("backend.models.init_db", AsyncMock())
    monkeypatch.setattr(
        "backend.core.config.load_dynamic_configs_to_settings", AsyncMock()
    )

    class NullSession:
        commit = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr("backend.models.database.async_session", NullSession)
    monkeypatch.setattr(
        "backend.core.config_sections.load_section_configs", AsyncMock()
    )
    monkeypatch.setattr(
        "backend.services.retrieval_model_migration.migrate_retrieval_model_config",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "backend.core.config_sections.migrate_yaml_files_to_db", AsyncMock()
    )
    monkeypatch.setattr("backend.core.webui_distribution.get_distribution", AsyncMock())
    monkeypatch.setattr(
        "backend.core.build_info.get_build_info", lambda: {"channel": build_channel}
    )
    channel_check = AsyncMock(
        return_value={"data": {"target": {"channel": build_channel}}}
    )
    monkeypatch.setattr(version, "_check_current_channel", channel_check)
    release_check = AsyncMock(return_value=[])
    monkeypatch.setattr(GitHubReleasesClient, "list_releases", release_check)
    monkeypatch.setattr(
        "backend.services.update_checker.read_cache", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("backend.services.update_checker.write_cache", AsyncMock())

    async def stop_registered_schedulers(app):
        await app.state.database_reset_runtime_supervisor.quiesce()

    monkeypatch.setattr(
        "backend.services.database_reset_runtime_service.quiesce_database_reset_runtime",
        stop_registered_schedulers,
    )
    app = FastAPI()
    async with main.lifespan(app):
        checker = app.state.update_checker
        supervisor = app.state.database_reset_runtime_supervisor
        assert isinstance(checker, UpdateChecker)
        assert checker in supervisor.schedulers
        assert checker.status()["scheduler_running"] is False
        assert checker.status()["next_check_at"] is None
        request = Request({"type": "http", "app": app})
        response = await version.trigger_check(request, user={}, _csrf="")
        assert response.status_code == 200
        assert app.state.update_checker is checker
        release_check.assert_awaited_once_with()
        if checks_channel:
            channel_check.assert_awaited_once_with(force_refresh=True)
        else:
            channel_check.assert_not_awaited()
        assert not checker._client._http.is_closed
    assert checker._client._http.is_closed
    assert supervisor.quiescing
    assert not supervisor.schedulers
