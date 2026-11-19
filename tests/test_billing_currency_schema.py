"""Fresh usage charges support the configured currency codes."""

import pytest
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateTable

from backend.models.billing_models import BillingUsageCharge


@pytest.mark.parametrize(
    "dialect", [mysql.dialect(), postgresql.dialect(), sqlite.dialect()]
)
def test_fresh_usage_charge_currency_columns_hold_supported_assets(dialect):
    ddl = str(CreateTable(BillingUsageCharge.__table__).compile(dialect=dialect))
    assert "provider_currency VARCHAR(10) NOT NULL" in ddl
    assert "settlement_currency VARCHAR(10) NOT NULL" in ddl
