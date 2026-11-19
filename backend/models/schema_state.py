"""Clean-generation admission and atomic schema creation for Setup/startup."""

import hashlib
import json

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    bindparam,
    inspect,
    select,
    text,
)
from sqlalchemy.schema import (
    AddConstraint,
    CreateIndex,
    CreateTable,
    sort_tables_and_constraints,
)

GENERATION = "sakura-ai-745-clean-v1"
_MYSQL = {"mysql", "mariadb"}
_MARKER = Table(
    "sakura_schema_generation",
    MetaData(),
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("generation", String(48), nullable=False),
    Column("state", String(16), nullable=False),
    Column("schema_digest", String(64)),
)


class SchemaAdmissionError(RuntimeError):
    """Safe diagnostics for an unsupported database, without connection details."""

    def __init__(self, code: str):
        self.code = code
        message = (
            "This release requires an empty database or schema. Existing data was left intact."
            if code == "database_requires_empty_schema"
            else "The database generation is not compatible with this release."
            if code == "database_schema_generation_incompatible"
            else "The current database schema could not be verified."
            if code == "database_schema_incomplete"
            else "Database initialization is already in progress. Retry after it finishes."
        )
        self.message = message
        super().__init__(f"{code}: {message}")


def _metadata():
    from backend.models.database import Base, _ensure_model_modules_imported

    _ensure_model_modules_imported()
    return Base.metadata


def _catalog(connection, inspector):
    """Discover persistent objects in the connection's selected schema."""
    dialect = connection.dialect.name
    tables = set(inspector.get_table_names())
    other = bool(inspector.get_view_names())
    sequences = set()
    if dialect == "postgresql":
        sequences = set(inspector.get_sequence_names())
        other |= bool(
            inspector.get_materialized_view_names()
            or inspector.get_foreign_table_names()
            or inspector.get_enums()
            or inspector.get_domains()
            or connection.execute(
                text(
                    "SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n "
                    "ON n.oid = p.pronamespace WHERE n.nspname = current_schema() LIMIT 1"
                )
            ).first()
        )
    elif dialect in _MYSQL:
        other |= bool(
            connection.execute(
                text(
                    "SELECT 1 FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = DATABASE() "
                    "UNION ALL SELECT 1 FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE() "
                    "UNION ALL SELECT 1 FROM information_schema.EVENTS WHERE EVENT_SCHEMA = DATABASE() LIMIT 1"
                )
            ).first()
        )
    return tables, sequences, other


def _checkpoint_digest(connection, inspector, metadata, sequences):
    dialect = connection.dialect.name
    expected = set(metadata.tables) | {_MARKER.name}
    if dialect in _MYSQL:
        queries = (
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, "
            "EXTRA, CHARACTER_SET_NAME, COLLATION_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN :tables",
            "SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME, "
            "SUB_PART, COLLATION, INDEX_TYPE FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN :tables",
            "SELECT TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION, COLUMN_NAME, "
            "REFERENCED_TABLE_SCHEMA, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
            "FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME IN :tables AND REFERENCED_TABLE_NAME IS NOT NULL",
        )
    elif dialect == "postgresql":
        queries = (
            "SELECT table_name, column_name, udt_name, is_nullable, column_default, "
            "character_maximum_length FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name IN :tables",
            "SELECT tablename, indexname, indexdef FROM pg_catalog.pg_indexes "
            "WHERE schemaname = current_schema() AND tablename IN :tables",
            "SELECT r.relname, c.conname, pg_catalog.pg_get_constraintdef(c.oid) "
            "FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class r ON r.oid = c.conrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = r.relnamespace "
            "WHERE n.nspname = current_schema() AND r.relname IN :tables",
        )
    else:
        queries = (
            "SELECT tbl_name, type, name, sql FROM sqlite_master "
            "WHERE tbl_name IN :tables AND type IN ('table', 'index')",
        )

    schema = []
    for query in queries:
        rows = connection.execute(
            text(query).bindparams(bindparam("tables", expanding=True)),
            {"tables": sorted(expected)},
        )
        schema.append(sorted(map(tuple, rows), key=repr))

    if dialect == "sqlite":
        columns = {
            name: {item["name"] for item in inspector.get_columns(name)}
            for name in expected
        }
    else:
        columns = {}
        for row in schema[0]:
            columns.setdefault(row[0], set()).add(row[1])
    for table in (*metadata.tables.values(), _MARKER):
        if columns.get(table.name) != set(table.columns.keys()):
            raise SchemaAdmissionError("database_schema_incomplete")
    model = _model_digest(connection, metadata)
    payload = json.dumps(
        [GENERATION, dialect, model, sorted(sequences), schema], default=str
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _model_digest(connection, metadata):
    tables = tuple(metadata.tables.values())
    ddl = [CreateTable(table) for table in tables]
    ddl.extend(CreateIndex(index) for table in tables for index in table.indexes)
    if connection.dialect.name != "sqlite":
        ddl.extend(AddConstraint(fk) for fk in _deferred_foreign_keys(metadata))
    statements = sorted(
        str(statement.compile(dialect=connection.dialect)) for statement in ddl
    )
    return hashlib.sha256(json.dumps(statements).encode()).hexdigest()


def inspect_schema_generation(connection):
    """Read-only classification. A valid pending marker is safe to retry."""
    inspector = inspect(connection)
    tables, sequences, other = _catalog(connection, inspector)
    if _MARKER.name not in tables:
        if tables or sequences or other:
            raise SchemaAdmissionError("database_requires_empty_schema")
        return "empty"

    metadata = _metadata()
    if (
        other
        or not tables <= {*metadata.tables, _MARKER.name}
        or {item["name"] for item in inspector.get_columns(_MARKER.name)}
        != set(_MARKER.columns.keys())
    ):
        raise SchemaAdmissionError("database_schema_generation_incompatible")
    markers = connection.execute(select(_MARKER).limit(2)).mappings().all()
    if not markers and tables == {_MARKER.name} and not sequences:
        # MySQL may crash after creating the table and before recording the row.
        return "marker_only"
    if (
        len(markers) != 1
        or markers[0]["id"] != 1
        or markers[0]["generation"] != GENERATION
    ):
        raise SchemaAdmissionError("database_schema_generation_incompatible")
    marker = markers[0]
    if marker["state"] == "initializing":
        if marker["schema_digest"] != _model_digest(connection, metadata):
            raise SchemaAdmissionError("database_schema_generation_incompatible")
        # Retry only partial tables produced by this generation. Existing table
        # definitions are never repaired with ALTER or adopted from another era.
        if any(
            {item["name"] for item in inspector.get_columns(name)}
            != set(metadata.tables[name].columns.keys())
            for name in tables - {_MARKER.name}
        ):
            raise SchemaAdmissionError("database_schema_incomplete")
        return "initializing"
    if marker["state"] != "ready" or tables != {*metadata.tables, _MARKER.name}:
        raise SchemaAdmissionError("database_schema_incomplete")
    if marker["schema_digest"] != _checkpoint_digest(
        connection, inspector, metadata, sequences
    ):
        raise SchemaAdmissionError("database_schema_incomplete")
    return "ready"


def _initialize_locked(connection):
    from backend.models.database import AppConfig, _build_default_configs

    state = inspect_schema_generation(connection)
    if state == "ready":
        return
    metadata = _metadata()
    if state == "empty":
        _MARKER.create(connection)
    if state in {"empty", "marker_only"}:
        connection.execute(
            _MARKER.insert().values(
                id=1,
                generation=GENERATION,
                state="initializing",
                schema_digest=_model_digest(connection, metadata),
            )
        )
        if connection.dialect.name in _MYSQL:
            # DDL commits implicitly. The ownership marker must survive a crash
            # before or during any application table creation.
            connection.commit()

    metadata.create_all(connection)
    if state == "initializing":
        # CREATE TABLE can commit before SQLAlchemy creates its separate indexes.
        # create_all skips existing tables on retry, so finish only missing indexes.
        for table in metadata.tables.values():
            for index in table.indexes:
                index.create(connection, checkfirst=True)
        if connection.dialect.name in _MYSQL:
            _restore_deferred_foreign_keys(connection, metadata)

    for default in _build_default_configs():
        if (
            connection.execute(
                select(AppConfig.id).where(AppConfig.key_name == default.key_name)
            ).first()
            is None
        ):
            connection.execute(
                AppConfig.__table__.insert().values(
                    key_name=default.key_name,
                    key_value=default.key_value,
                    description=default.description,
                )
            )

    inspector = inspect(connection)
    tables, sequences, other = _catalog(connection, inspector)
    if tables != {*metadata.tables, _MARKER.name} or other:
        raise RuntimeError("Created database schema does not match the generation")
    try:
        digest = _checkpoint_digest(connection, inspector, metadata, sequences)
    except SchemaAdmissionError as error:
        raise RuntimeError(
            "Created database schema does not match the generation"
        ) from error
    connection.execute(
        _MARKER.update()
        .where(_MARKER.c.id == 1)
        .values(state="ready", schema_digest=digest)
    )


def _deferred_foreign_keys(metadata):
    return [
        fk
        for table, constraints in sort_tables_and_constraints(metadata.tables.values())
        if table is None
        for fk in constraints
    ]


def _restore_deferred_foreign_keys(connection, metadata):
    """Finish constraints interrupted after a MySQL CREATE TABLE commit."""
    inspector = inspect(connection)
    for constraint in _deferred_foreign_keys(metadata):
        elements = constraint.elements
        columns = [element.parent.name for element in elements]
        referred = [element.column.name for element in elements]
        existing = inspector.get_foreign_keys(constraint.table.name)
        if not any(
            row["constrained_columns"] == columns
            and row["referred_table"] == elements[0].column.table.name
            and row["referred_columns"] == referred
            for row in existing
        ):
            connection.execute(AddConstraint(constraint))


def initialize_schema_connection(connection):
    """Serialize both setup entry points on the selected database schema."""
    dialect = connection.dialect.name
    if dialect in _MYSQL:
        database = connection.execute(text("SELECT DATABASE()")).scalar_one()
        lock = "sakura-schema-" + hashlib.sha256(database.encode()).hexdigest()[:48]
        try:
            # A lost/cancelled acquisition result is also released before a
            # pooled connection can be reused.
            acquired = connection.execute(
                text("SELECT GET_LOCK(:lock, 30)"), {"lock": lock}
            ).scalar_one()
            if acquired != 1:
                raise SchemaAdmissionError("database_schema_busy")
            _initialize_locked(connection)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            try:
                connection.execute(text("SELECT RELEASE_LOCK(:lock)"), {"lock": lock})
                connection.rollback()
            except BaseException:
                # Discard that server session if release cannot be confirmed.
                connection.invalidate()
                raise
        return
    if dialect not in {"postgresql", "sqlite"}:
        raise SchemaAdmissionError("database_schema_generation_incompatible")
    with connection.begin():
        if dialect == "postgresql":
            connection.execute(
                text(
                    "SELECT pg_advisory_xact_lock(7452026, hashtext(current_schema()))"
                )
            )
        _initialize_locked(connection)


async def initialize_schema(engine):
    async with engine.connect() as connection:
        await connection.run_sync(initialize_schema_connection)
