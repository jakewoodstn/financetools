from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.services.transactions import (
    PAGE_SIZE,
    PAGE_SIZE_MAX,
    TransactionPage,
    clamp_page_size,
    list_transactions,
)


def test_page_size_default_is_100():
    assert PAGE_SIZE == 100


def test_clamp_page_size():
    assert clamp_page_size(None) == PAGE_SIZE
    assert clamp_page_size(0) == 1
    assert clamp_page_size(25) == 25
    assert clamp_page_size(PAGE_SIZE_MAX + 50) == PAGE_SIZE_MAX
    assert clamp_page_size("nope") == PAGE_SIZE


def test_list_transactions_pages_and_counts():
    db = MagicMock()
    db.scalar.return_value = 250
    txn = SimpleNamespace(
        id=1,
        external_id=101,
        transaction_date=date(2026, 1, 2),
        accounting_date=date(2026, 1, 2),
        description="Publix",
        spending_category_id=None,
        amount=Decimal("-12.34"),
        bank_orig_description="PUBLIX",
        orig_description="PUBLIX",
        account_id=1,
        category_status=0,
    )
    page_rows = MagicMock()
    page_rows.all.return_value = [(txn, None, "Checking")]
    tag_rows = MagicMock()
    tag_rows.all.return_value = []
    db.execute.side_effect = [page_rows, tag_rows]
    db.scalars.return_value.all.return_value = []

    page = list_transactions(db, page=2, page_size=100)
    assert isinstance(page, TransactionPage)
    assert page.total == 250
    assert page.page == 2
    assert page.page_size == 100
    assert page.total_pages == 3
    assert len(page.items) == 1

    stmt = db.execute.call_args_list[0][0][0]
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True})).lower()
    assert " offset " in f" {sql} " or "offset(" in sql
    assert " limit " in f" {sql} " or "limit(" in sql
    assert " limit 500" not in sql


def test_list_transactions_clamps_past_last_page():
    db = MagicMock()
    db.scalar.return_value = 50
    db.execute.return_value.all.return_value = []
    page = list_transactions(db, page=99, page_size=100)
    assert page.page == 1
    assert page.total_pages == 1
