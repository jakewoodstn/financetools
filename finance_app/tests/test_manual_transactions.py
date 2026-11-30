from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.services.manual_transactions import add_manual_transaction, next_manual_external_id


def test_next_manual_external_id_starts_at_minus_three():
    db = MagicMock()
    db.scalar.return_value = -2
    assert next_manual_external_id(db) == -3


def test_next_manual_external_id_counts_down_from_existing():
    db = MagicMock()
    db.scalar.return_value = -5
    assert next_manual_external_id(db) == -6


def test_next_manual_external_id_when_none_exist():
    db = MagicMock()
    db.scalar.return_value = None
    assert next_manual_external_id(db) == -3


def test_add_manual_transaction_requires_description():
    db = MagicMock()
    with pytest.raises(ValueError, match="Description"):
        add_manual_transaction(
            db,
            account_id=2,
            transaction_date=date(2026, 6, 1),
            amount=Decimal("-10.00"),
            description="  ",
        )
    db.add.assert_not_called()
