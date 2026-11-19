"""Database generation admission and interrupted-bootstrap behavior."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.dialects import mysql

from backend.models import database, schema_state


@pytest.fixture
def schema_connection():
    database._ensure_model_modules_imported()
    engine = create_engine("sqlite://", connect_args={"autocommit": False})
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def test_fresh_generation_records_schema_and_restart_is_read_only(schema_connection):
    connection = schema_connection
    assert schema_state.inspect_schema_generation(connection) == "empty"
    connection.rollback()
    schema_state.initialize_schema_connection(connection)
    assert schema_state.inspect_schema_generation(connection) == "ready"
    assert connection.execute(select(database.AppConfig.key_name)).scalars().all() == [
        "app_version"
    ]
    assert "sakura_memory_states" not in inspect(connection).get_table_names()
    connection.rollback()

    statements = []
    event.listen(
        connection,
        "before_cursor_execute",
        lambda _c, _cursor, sql, *_other: statements.append(sql),
    )
    schema_state.initialize_schema_connection(connection)
    assert not any(
        sql.lstrip()
        .upper()
        .startswith(("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE"))
        for sql in statements
    )
    assert (
        connection.execute(select(schema_state._MARKER.c.generation)).scalar_one()
        == schema_state.GENERATION
    )


def test_full_legacy_database_with_matching_tables_is_rejected_before_any_write(
    schema_connection,
):
    connection = schema_connection
    database.Base.metadata.create_all(connection)
    connection.execute(text("CREATE TABLE sakura_memory_states (marker VARCHAR(50))"))
    connection.execute(
        text("INSERT INTO sakura_memory_states VALUES ('preserved-legacy-memory')")
    )
    connection.execute(
        database.SchemaMigration.__table__.insert().values(version="setup:legacy")
    )
    connection.execute(
        database.AppConfig.__table__.insert().values(
            key_name="private", key_value="preserved"
        )
    )
    connection.commit()

    with pytest.raises(
        schema_state.SchemaAdmissionError, match="database_requires_empty_schema"
    ):
        schema_state.initialize_schema_connection(connection)
    assert schema_state._MARKER.name not in inspect(connection).get_table_names()
    assert (
        connection.execute(select(database.AppConfig.key_value)).scalar_one()
        == "preserved"
    )
    assert (
        connection.execute(select(database.SchemaMigration.version)).scalar_one()
        == "setup:legacy"
    )
    assert (
        connection.execute(text("SELECT marker FROM sakura_memory_states")).scalar_one()
        == "preserved-legacy-memory"
    )


@pytest.mark.parametrize(
    "ddl",
    [
        "ALTER TABLE app_config ADD COLUMN unexpected_probe TEXT",
        "CREATE INDEX unexpected_probe_idx ON app_config (key_name)",
        "DROP TABLE app_config",
    ],
)
def test_ready_generation_rejects_physical_drift(schema_connection, ddl):
    connection = schema_connection
    schema_state.initialize_schema_connection(connection)
    connection.execute(text(ddl))
    connection.commit()
    with pytest.raises(
        schema_state.SchemaAdmissionError, match="database_schema_incomplete"
    ):
        schema_state.initialize_schema_connection(connection)


@pytest.mark.parametrize("marker_only", [True, False])
def test_reserved_marker_allows_only_its_own_interrupted_initialization(
    schema_connection, marker_only
):
    connection = schema_connection
    schema_state._MARKER.create(connection)
    if not marker_only:
        connection.execute(
            schema_state._MARKER.insert().values(
                id=1,
                generation=schema_state.GENERATION,
                state="initializing",
                schema_digest=schema_state._model_digest(
                    connection, database.Base.metadata
                ),
            )
        )
        database.AppConfig.__table__.create(connection)
    connection.commit()
    schema_state.initialize_schema_connection(connection)
    assert schema_state.inspect_schema_generation(connection) == "ready"


def test_other_generation_cannot_adopt_schema(schema_connection):
    connection = schema_connection
    schema_state._MARKER.create(connection)
    connection.execute(
        schema_state._MARKER.insert().values(
            id=1,
            generation="earlier-generation",
            state="initializing",
        )
    )
    connection.commit()
    with pytest.raises(
        schema_state.SchemaAdmissionError,
        match="database_schema_generation_incompatible",
    ):
        schema_state.initialize_schema_connection(connection)
    assert inspect(connection).get_table_names() == [schema_state._MARKER.name]


class AgentTextConnection:
    dialect = mysql.dialect()

    def __init__(self, *, fail_column=None, failure=None):
        self.columns = {
            "agent_team_messages": {
                "content": {
                    "name": "content",
                    "type": mysql.TEXT(charset="utf8mb4", collation="utf8mb4_bin"),
                    "nullable": True,
                    "default": "'kept'",
                    "comment": "keep this",
                },
                "message_json": {
                    "name": "message_json",
                    "type": mysql.LONGTEXT(),
                    "nullable": False,
                },
            },
            "agent_team_tool_calls": {
                "arguments_json": {
                    "name": "arguments_json",
                    "type": mysql.MEDIUMTEXT(),
                    "nullable": True,
                },
            },
        }
        self.statements = []
        self.fail_column = fail_column
        self.failure = failure or RuntimeError("DDL interrupted")

    async def run_sync(self, callback):
        return callback(self)

    async def execute(self, statement):
        sql = str(statement)
        self.statements.append(sql)
        for table, columns in self.columns.items():
            for name, column in columns.items():
                if table in sql and name in sql:
                    if name == self.fail_column:
                        raise self.failure
                    column["type"] = mysql.LONGTEXT()
                    return
        raise AssertionError(sql)


def agent_inspector(connection):
    return SimpleNamespace(
        get_table_names=lambda: list(connection.columns),
        get_columns=lambda table: list(connection.columns[table].values()),
    )


@pytest.mark.asyncio
async def test_agent_longtext_only_expands_legacy_columns_and_preserves_definition(
    monkeypatch,
):
    monkeypatch.setattr("sqlalchemy.inspect", agent_inspector)
    connection = AgentTextConnection()
    migrate = database._ensure_agent_message_longtext_columns
    assert await migrate(connection, logging.getLogger(__name__)) is True
    assert len(connection.statements) == 2
    assert "CHARACTER SET utf8mb4" in connection.statements[0]
    assert "COLLATE utf8mb4_bin" in connection.statements[0]
    assert "DEFAULT 'kept'" in connection.statements[0]
    assert "COMMENT 'keep this'" in connection.statements[0]
    assert await migrate(connection, logging.getLogger(__name__)) is False
    assert len(connection.statements) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [RuntimeError("interrupted"), asyncio.CancelledError()]
)
async def test_partial_agent_text_upgrade_resumes_remaining_column(
    monkeypatch, failure
):
    monkeypatch.setattr("sqlalchemy.inspect", agent_inspector)
    connection = AgentTextConnection(fail_column="arguments_json", failure=failure)
    with pytest.raises(type(failure)):
        await database._ensure_agent_message_longtext_columns(
            connection, logging.getLogger(__name__)
        )
    connection.fail_column = None
    connection.statements.clear()
    assert (
        await database._ensure_agent_message_longtext_columns(
            connection, logging.getLogger(__name__)
        )
        is True
    )
    assert len(connection.statements) == 1
    assert "arguments_json" in connection.statements[0]
