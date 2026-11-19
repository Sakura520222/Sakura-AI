"""Fresh notification table constraints for supported server dialects."""

from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateTable

from backend.models.announcement_models import NotificationDelivery


def test_delivery_schema_compiles_for_production_dialects():
    for dialect in (mysql.dialect(), postgresql.dialect()):
        sql = str(CreateTable(NotificationDelivery.__table__).compile(dialect=dialect))
        assert "uq_notification_event_target" in sql
        assert "endpoint_key" in sql
        assert "notification_events" in sql
        assert "announcement_id INTEGER NOT NULL" not in sql
    from backend.models.notification_models import NotificationProviderBudget

    assert "DATETIME(6)" in str(
        CreateTable(NotificationProviderBudget.__table__).compile(
            dialect=mysql.dialect()
        )
    )
