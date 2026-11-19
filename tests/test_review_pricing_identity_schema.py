"""Exact identity columns are part of the fresh database schema."""

from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateTable

from backend.models.billing_models import BillingPriceProfile
from backend.models.billing_types import price_identity_collation

NAMES = ("provider_id", "account_id", "scope_key", "model_id", "call_kind")


@pytest.mark.parametrize("maria", [False, True])
def test_mysql_identity_types_preserve_exact_case_and_trailing_spaces(maria):
    dialect = mysql.dialect()
    dialect.is_mariadb = maria
    ddl = str(CreateTable(BillingPriceProfile.__table__).compile(dialect=dialect))
    expected = "utf8mb4_nopad_bin" if maria else "utf8mb4_0900_bin"
    assert ddl.count("COLLATE " + expected) == len(NAMES)
    assert "scope_key VARCHAR(136) CHARACTER SET utf8mb4 COLLATE " + expected in ddl


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.dialect()])
def test_other_dialects_keep_existing_string_identity_contracts(dialect):
    ddl = str(CreateTable(BillingPriceProfile.__table__).compile(dialect=dialect))
    assert "utf8mb4" not in ddl and "provider_id VARCHAR(128)" in ddl


def test_mariadb_compatibility_driver_uses_its_supported_no_pad_collation():
    assert (
        price_identity_collation(SimpleNamespace(name="mysql", is_mariadb=True))
        == "utf8mb4_nopad_bin"
    )
