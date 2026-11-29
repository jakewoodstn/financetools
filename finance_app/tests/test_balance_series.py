from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

from app.services.balance_series import (
    DRIFT_TOLERANCE,
    BalanceReconciliation,
    reconcile_observation,
)


def test_reconcile_observation_holds_within_tolerance():
    db = MagicMock()
    prior = MagicMock()
    prior.as_of_date = date(2026, 7, 1)
    prior.amount = Decimal("100.00")
    db.scalar.side_effect = [prior, Decimal("0.005")]
    result = reconcile_observation(db, 1, date(2026, 7, 18), Decimal("100.005"))
    assert isinstance(result, BalanceReconciliation)
    assert result.holds
    assert abs(result.drift) <= DRIFT_TOLERANCE


def test_reconcile_observation_reports_drift():
    db = MagicMock()
    prior = MagicMock()
    prior.as_of_date = date(2026, 7, 1)
    prior.amount = Decimal("100.00")
    db.scalar.side_effect = [prior, Decimal("0")]
    result = reconcile_observation(db, 1, date(2026, 7, 18), Decimal("105.00"))
    assert not result.holds
    assert result.observed == Decimal("105.00")
    assert result.computed == Decimal("100.00")
    assert result.drift == Decimal("5.00")


def test_reconcile_observation_missing_prior():
    db = MagicMock()
    db.scalar.return_value = None
    result = reconcile_observation(db, 1, date(2026, 7, 18), Decimal("50.00"))
    assert not result.holds
    assert result.computed is None
    assert result.drift is None


def test_filing_date_uses_prior_day_when_snapshot_matches_empty_day(monkeypatch):
    from app.services import balance_series

    monkeypatch.setattr(
        balance_series,
        "expected_balance_from_prior",
        lambda db, account_id, as_of_date: Decimal("28566.35"),
    )
    db = MagicMock()
    db.scalar.return_value = None
    filed = balance_series.filing_date_for_snapshot(
        db, 1, date(2026, 10, 1), Decimal("28566.35")
    )
    assert filed == date(2026, 9, 30)


def test_filing_date_keeps_balance_date_when_prior_day_is_taken(monkeypatch):
    from app.services import balance_series

    monkeypatch.setattr(
        balance_series,
        "expected_balance_from_prior",
        lambda db, account_id, as_of_date: Decimal("100.00"),
    )
    db = MagicMock()
    db.scalar.return_value = 4
    filed = balance_series.filing_date_for_snapshot(
        db, 1, date(2026, 10, 1), Decimal("100.00")
    )
    assert filed == date(2026, 10, 1)


def test_filing_date_keeps_balance_date_when_amount_does_not_match(monkeypatch):
    from app.services import balance_series

    monkeypatch.setattr(
        balance_series,
        "expected_balance_from_prior",
        lambda db, account_id, as_of_date: Decimal("100.00"),
    )
    db = MagicMock()
    filed = balance_series.filing_date_for_snapshot(
        db, 1, date(2026, 10, 1), Decimal("90.00")
    )
    assert filed == date(2026, 10, 1)
    db.scalar.assert_not_called()


def test_filing_date_keeps_balance_date_without_a_prior_ledger(monkeypatch):
    from app.services import balance_series

    monkeypatch.setattr(
        balance_series,
        "expected_balance_from_prior",
        lambda db, account_id, as_of_date: None,
    )
    db = MagicMock()
    filed = balance_series.filing_date_for_snapshot(
        db, 1, date(2026, 10, 1), Decimal("100.00")
    )
    assert filed == date(2026, 10, 1)
    db.scalar.assert_not_called()


def test_record_balance_observation_uses_account_date_upsert():
    from app.services.balance_series import record_balance_observation

    db = MagicMock()
    db.execute.return_value.scalar_one.return_value = 9
    obs = MagicMock()
    db.get.return_value = obs

    result = record_balance_observation(
        db,
        account_id=1,
        as_of_date=date(2026, 7, 18),
        amount=Decimal("12.34"),
        commit=False,
    )
    assert result is obs
    statement = db.execute.call_args.args[0]
    compiled = str(statement.compile(compile_kwargs={"literal_binds": False}))
    assert "balance_observations" in compiled.lower() or "BalanceObservation" in type(statement).__name__
