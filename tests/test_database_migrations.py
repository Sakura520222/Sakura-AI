"""Fresh ORM schema contracts on the supported database dialects."""

import pytest
from sqlalchemy import create_engine, create_mock_engine
from sqlalchemy.exc import IntegrityError

from backend.models.database import (
    Base,
    PRReviewIncrementalQueue,
    _ensure_model_modules_imported,
)
from backend.models.telegram_models import TelegramUser


@pytest.mark.parametrize("database_url", ["mysql://", "postgresql://", "sqlite://"])
def test_full_metadata_ddl_compiles_on_supported_dialects(database_url):
    _ensure_model_modules_imported()
    statements = []

    def compile_statement(statement, *_args, **_kwargs):
        statements.append(str(statement.compile(dialect=engine.dialect)))

    engine = create_mock_engine(database_url, compile_statement)
    Base.metadata.create_all(engine, checkfirst=False)
    binding = next(
        sql
        for sql in statements
        if "CREATE TABLE activity_observability_role_binding_snapshots" in sql
    )
    messages = next(
        sql for sql in statements if "CREATE TABLE agent_team_messages" in sql
    )
    calls = next(
        sql for sql in statements if "CREATE TABLE agent_team_tool_calls" in sql
    )
    marker = next(
        sql
        for sql in statements
        if "CREATE TABLE activity_observability_publications" in sql
    )
    assert TelegramUser.__table__.c.telegram_id.nullable
    assert "marker VARCHAR(128)" in marker
    if engine.dialect.name == "mysql":
        assert "candidate_chain_json LONGTEXT" in binding
        assert "endpoint_fingerprint REGEXP" in binding
        assert "content LONGTEXT" in messages and "message_json LONGTEXT" in messages
        assert "arguments_json LONGTEXT" in calls
    else:
        assert "candidate_chain_json TEXT" in binding
        assert "content TEXT" in messages and "message_json TEXT" in messages
        assert "arguments_json TEXT" in calls
        if engine.dialect.name == "postgresql":
            assert "endpoint_fingerprint ~" in binding


def test_fresh_incremental_queue_rejects_duplicate_trigger_ids():
    engine = create_engine("sqlite://")
    table = PRReviewIncrementalQueue.__table__
    table.create(engine)
    values = {
        "repo_owner": "owner",
        "repo_name": "repo",
        "repo_full_name": "owner/repo",
        "pr_number": 5,
        "head_sha": "a" * 40,
        "observability_trigger_id": 42,
    }
    with engine.begin() as connection:
        connection.execute(table.insert().values(**values))
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(table.insert().values(**values))
        for _ in range(2):
            connection.execute(
                table.insert().values({**values, "observability_trigger_id": None})
            )
    engine.dispose()
