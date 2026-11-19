"""Fresh dialect storage and real ORM persistence for large Issue evidence."""

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

from backend.models.database import IssueAnalysis
from backend.services.issue_service import IssueService
from backend.services.issues.relation_analyzer import (
    IssueRelationResult,
    parse_issue_relations,
)

_COLUMNS = ("issue_relations", "analysis_detail")


@pytest.mark.parametrize(
    ("dialect", "expected_type"),
    [
        (mysql.dialect(), "LONGTEXT"),
        (postgresql.dialect(), "TEXT"),
        (sqlite.dialect(), "TEXT"),
    ],
)
def test_fresh_schema_uses_large_dialect_storage(dialect, expected_type):
    ddl = str(CreateTable(IssueAnalysis.__table__).compile(dialect=dialect))
    for name in _COLUMNS:
        assert f"{name} {expected_type}" in ddl
        column = IssueAnalysis.__table__.c[name]
        assert column.nullable is True


class _AsyncSessionFacade:
    def __init__(self, session):
        self.session = session

    async def execute(self, statement):
        return self.session.execute(statement)

    async def commit(self):
        self.session.commit()

    async def refresh(self, record):
        self.session.refresh(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("long_evidence", [True, False])
async def test_real_orm_save_retains_large_multibyte_evidence_and_complete_analysis(
    long_evidence,
):
    engine = create_engine("sqlite:///:memory:")
    IssueAnalysis.__table__.create(engine)
    try:
        with Session(engine) as session:
            record = IssueAnalysis(
                issue_number=7, repo_owner="owner", repo_name="repo", status="analyzing"
            )
            session.add(record)
            session.commit()
            quote = "证据🙂" * (8000 if long_evidence else 3000)
            facts = {
                "number": 42,
                "title": "Crash",
                "body": quote,
                "state_reason": None,
                "labels": ["bug"],
                "comments": [],
            }
            decision = {
                "number": 42,
                "relation": "duplicate",
                "confidence": 0.99,
                "reason": "Same grounded failure",
                "similarities": ["Same crash"],
                "differences": [],
                "evidence": [{"current_quote": quote, "candidate_quote": quote}],
            }
            accepted = parse_issue_relations(
                json.dumps({"relations": [decision]}, ensure_ascii=False),
                facts,
                [facts],
                "open",
                0.8,
                0.9,
            )
            assert len(accepted) == 1 and accepted[0]["number"] == 42
            relations = IssueRelationResult(
                primary=accepted[0], duplicate_of=42
            ).to_dict()
            analysis = {
                "summary": "完整主分析🙂" * 2000,
                "duplicate_of": 42,
                "issue_relations": relations,
            }
            relation_bytes = len(
                json.dumps(relations, ensure_ascii=False).encode("utf-8")
            )
            assert (relation_bytes > 65535) is long_evidence
            assert len(analysis["summary"].encode("utf-8")) < 65535
            assert len(json.dumps(analysis, ensure_ascii=False).encode("utf-8")) > 65535
            result = await IssueService().save_analysis_result(
                analysis,
                {"issue_number": 7, "repo_owner": "owner", "repo_name": "repo"},
                _AsyncSessionFacade(session),
                analysis_id=record.id,
            )
            session.expire_all()
            persisted = session.get(IssueAnalysis, record.id)
            assert result is not None and persisted.status == "completed"
            assert persisted.duplicate_of == 42
            assert persisted.summary == analysis["summary"]
            assert json.loads(persisted.issue_relations) == relations
            assert json.loads(persisted.analysis_detail) == analysis
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "issue_state", "owner"),
    [
        ("cancelled", "open", "owner"),
        ("analyzing", "closed", "owner"),
        ("analyzing", "open", "other"),
    ],
)
async def test_large_result_keeps_closed_cancelled_and_owner_guards(
    status, issue_state, owner
):
    engine = create_engine("sqlite:///:memory:")
    IssueAnalysis.__table__.create(engine)
    try:
        with Session(engine) as session:
            record = IssueAnalysis(
                issue_number=7,
                repo_owner="owner",
                repo_name="repo",
                status=status,
                issue_state=issue_state,
                duplicate_of=41,
                issue_relations='{"status":"old"}',
                analysis_detail='{"summary":"old"}',
            )
            session.add(record)
            session.commit()
            result = await IssueService().save_analysis_result(
                {"summary": "长证据🙂" * 10000, "duplicate_of": 42},
                {"issue_number": 7, "repo_owner": owner, "repo_name": "repo"},
                _AsyncSessionFacade(session),
                analysis_id=record.id,
            )
            session.expire_all()
            assert result is None
            assert record.status == status and record.issue_state == issue_state
            assert record.duplicate_of == 41
            assert record.issue_relations == '{"status":"old"}'
            assert record.analysis_detail == '{"summary":"old"}'
    finally:
        engine.dispose()
