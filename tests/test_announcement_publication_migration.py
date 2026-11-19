"""Fresh announcement publication metadata and delivery claim columns."""

import pytest
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateTable

from backend.models.announcement_models import (
    Announcement,
    AnnouncementDeliveryHistory,
    AnnouncementPublicationHistory,
    AnnouncementRead,
    NotificationDelivery,
)


@pytest.mark.parametrize(
    "dialect", [mysql.dialect(), postgresql.dialect(), sqlite.dialect()]
)
def test_fresh_announcement_schema_has_publication_history_and_claims(dialect):
    for model in (Announcement, AnnouncementRead, NotificationDelivery):
        table = model.__table__
        assert table.c.publication_version.default.arg == 1
        assert "publication_version INTEGER NOT NULL" in str(
            CreateTable(table).compile(dialect=dialect)
        )

    for model in (AnnouncementPublicationHistory, AnnouncementDeliveryHistory):
        table = model.__table__
        assert f"CREATE TABLE {table.name}" in str(
            CreateTable(table).compile(dialect=dialect)
        )

    delivery = NotificationDelivery.__table__
    assert delivery.c.claim_token.nullable
    assert delivery.c.claim_until.nullable
