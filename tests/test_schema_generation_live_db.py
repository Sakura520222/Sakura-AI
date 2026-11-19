"""Exercise clean schema admission against disposable native databases."""

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from backend.core.setup_database import check_database
from backend.models import database, schema_state


@pytest_asyncio.fixture
async def native_engines():
    configured = os.getenv("SCHEMA_GENERATION_TEST_ADMIN_URL")
    if not configured:
        pytest.skip("No isolated schema-generation native database configured")
    url = make_url(configured)
    if url.host not in {"127.0.0.1", "localhost"} or url.get_backend_name() not in {
        "mysql",
        "postgresql",
    }:
        pytest.fail(
            "Schema generation tests require isolated localhost MySQL or PostgreSQL"
        )
    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    names = [f"s745_{uuid4().hex[:12]}" for _ in range(2)]
    children = []
    try:
        async with engine.connect() as admin:
            await admin.execution_options(isolation_level="AUTOCOMMIT")
            for name in names:
                await admin.execute(text(f"CREATE DATABASE {name}"))
        for name in names:
            children.append(
                create_async_engine(
                    url.set(database=name), poolclass=NullPool, hide_parameters=True
                )
            )
        yield children
    finally:
        for child in children:
            await child.dispose()
        async with engine.connect() as admin:
            await admin.execution_options(isolation_level="AUTOCOMMIT")
            for name in names:
                await admin.execute(text(f"DROP DATABASE IF EXISTS {name}"))
        await engine.dispose()


async def _state(engine):
    async with engine.connect() as connection:
        return await connection.run_sync(schema_state.inspect_schema_generation)


@pytest.mark.asyncio
async def test_native_initializers_converge_and_legacy_receives_no_writes(
    native_engines, monkeypatch
):
    fresh, old = native_engines
    monkeypatch.setattr(database, "async_engine", fresh)
    await asyncio.gather(
        database.create_tables_async(), database.migrate_schema_async()
    )
    assert await _state(fresh) == "ready"
    statements = []
    event.listen(
        fresh.sync_engine,
        "before_cursor_execute",
        lambda _c, _cursor, sql, *_args: statements.append(sql),
    )
    await database.migrate_schema_async()
    assert not any(
        sql.lstrip()
        .upper()
        .startswith(("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE"))
        for sql in statements
    )
    async with fresh.connect() as connection:
        assert (
            await connection.execute(select(database.AppConfig.key_name))
        ).scalars().all() == ["app_version"]

    async with old.begin() as connection:
        await connection.execute(
            text("CREATE TABLE sakura_memory_states (value VARCHAR(10))")
        )
        await connection.execute(
            text("INSERT INTO sakura_memory_states VALUES ('keep')")
        )
    report = await check_database(old.url.render_as_string(hide_password=False))
    assert report["code"] == "database_requires_empty_schema"
    assert report["schema_changes_started"] is False
    monkeypatch.setattr(database, "async_engine", old)
    statements.clear()
    event.listen(
        old.sync_engine,
        "before_cursor_execute",
        lambda _c, _cursor, sql, *_args: statements.append(sql),
    )
    for initializer in (database.create_tables_async, database.migrate_schema_async):
        with pytest.raises(
            schema_state.SchemaAdmissionError, match="database_requires_empty_schema"
        ):
            await initializer()
    assert not any(
        sql.lstrip()
        .upper()
        .startswith(("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE"))
        for sql in statements
    )
    async with old.connect() as connection:
        assert (
            await connection.execute(text("SELECT value FROM sakura_memory_states"))
        ).scalar_one() == "keep"


@pytest.mark.asyncio
async def test_native_retry_completes_interruption_at_deferred_foreign_key(
    native_engines,
):
    fresh, _unused = native_engines

    class Interrupted(RuntimeError):
        pass

    def interrupt(_connection, _cursor, statement, *_args):
        sql = statement.lstrip().upper()
        if sql.startswith("ALTER TABLE") and " ADD " in sql and "FOREIGN KEY" in sql:
            raise Interrupted

    event.listen(fresh.sync_engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(Interrupted):
            await schema_state.initialize_schema(fresh)
    finally:
        event.remove(fresh.sync_engine, "before_cursor_execute", interrupt)
    assert await _state(fresh) == (
        "initializing" if fresh.dialect.name == "mysql" else "empty"
    )
    await schema_state.initialize_schema(fresh)
    assert await _state(fresh) == "ready"
