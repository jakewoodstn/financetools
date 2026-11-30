"""Ledger rows entered by hand, keyed with negative external ids."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Account, BankTransaction

# -1 and -2 were used before this sequence existed.
MANUAL_EXTERNAL_ID_START = -3


def next_manual_external_id(db: Session) -> int:
    """Next unused negative external id, starting at -3 and counting down."""
    current_min = db.scalar(
        select(func.min(BankTransaction.external_id)).where(BankTransaction.external_id < 0)
    )
    if current_min is None or int(current_min) > MANUAL_EXTERNAL_ID_START:
        return MANUAL_EXTERNAL_ID_START
    return int(current_min) - 1


def add_manual_transaction(
    db: Session,
    *,
    account_id: int,
    transaction_date: date,
    amount: Decimal,
    description: str,
    commit: bool = True,
) -> BankTransaction:
    name = (description or "").strip()
    if not name:
        raise ValueError("Description is required")
    if len(name) > 1000:
        raise ValueError("Description is too long")

    account = db.get(Account, account_id)
    if account is None or account.id <= 0:
        raise ValueError("Account not found")

    txn = BankTransaction(
        external_id=next_manual_external_id(db),
        transaction_date=transaction_date,
        accounting_date=transaction_date,
        loaded_date=datetime.now(timezone.utc).replace(tzinfo=None),
        description=name,
        orig_description=name,
        bank_orig_description=name,
        amount=amount,
        category_status=0,
        account_id=account_id,
    )
    db.add(txn)
    if commit:
        db.commit()
        db.refresh(txn)
    else:
        db.flush()
    return txn
