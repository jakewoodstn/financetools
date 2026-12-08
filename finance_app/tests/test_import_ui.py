from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import Account
from app.services.import_control import ImportRunResult
from app.services.ingest_staging import StageResult
from app.services.promote_staging import PromoteResult

FIXTURES = Path(__file__).parent / "fixtures"


def _ensure_account() -> tuple[int, bool]:
    """Return (account_id, created). CI starts with an empty DB."""
    db = SessionLocal()
    try:
        account = db.scalars(select(Account).where(Account.id > 0).order_by(Account.id)).first()
        if account is not None:
            return account.id, False
        account = Account(account_name="CI Test Account", import_transactions=1)
        db.add(account)
        db.commit()
        db.refresh(account)
        return account.id, True
    finally:
        db.close()


def _delete_account(account_id: int) -> None:
    db = SessionLocal()
    try:
        account = db.get(Account, account_id)
        if account is not None:
            db.delete(account)
            db.commit()
    finally:
        db.close()


def test_import_page_loads():
    account_id, created = _ensure_account()
    try:
        client = TestClient(app)
        response = client.get("/import")
        assert response.status_code == 200
        assert "Import Control" in response.text
        assert "Merge" in response.text
        assert "Replace" in response.text
        assert "Latest import" in response.text
        assert "Bank CSV" in response.text
        assert "account-sidebar" in response.text
        assert "account-workspace" in response.text
        assert "import-actions-split" in response.text
        assert "Add transaction" in response.text
        assert "Last import" in response.text
        assert "Latest txn date" in response.text
        assert "nav-bal-date-" in response.text
        assert "Balances" in response.text
    finally:
        if created:
            _delete_account(account_id)


def test_balances_page_loads():
    client = TestClient(app)
    response = client.get("/balances")
    assert response.status_code == 200
    assert "Balances" in response.text
    assert "balance-chart" in response.text
    assert "confirm-balance-form" in response.text
    assert "Observed balance" in response.text


def test_balances_api_returns_datasets():
    client = TestClient(app)
    response = client.get("/api/balances")
    assert response.status_code == 200
    payload = response.json()
    assert "datasets" in payload


def test_balances_api_total_only_returns_single_total_dataset():
    client = TestClient(app)
    response = client.get("/api/balances?total_only=true")
    assert response.status_code == 200
    datasets = response.json()["datasets"]
    assert len(datasets) == 1
    assert datasets[0]["label"] == "Total"
    assert datasets[0]["account_id"] == 0


def test_create_manual_balance_observation_rejects_bad_amount():
    account_id, created = _ensure_account()
    try:
        client = TestClient(app)
        response = client.post(
            "/api/balances/observations",
            data={
                "account_id": account_id,
                "as_of_date": "2026-07-18",
                "amount": "not-a-number",
            },
        )
        assert response.status_code == 400
        assert "Invalid amount" in response.json()["detail"]
    finally:
        if created:
            _delete_account(account_id)


def test_create_manual_balance_observation_rejects_datetime_string():
    account_id, created = _ensure_account()
    try:
        client = TestClient(app)
        response = client.post(
            "/api/balances/observations",
            data={
                "account_id": account_id,
                "as_of_date": "2025-01-23T00:00:00Z",
                "amount": "100.00",
            },
        )
        assert response.status_code == 400
        assert "calendar date" in response.json()["detail"].lower()
    finally:
        if created:
            _delete_account(account_id)


def test_create_manual_balance_observation_rejects_future_date():
    account_id, created = _ensure_account()
    try:
        client = TestClient(app)
        response = client.post(
            "/api/balances/observations",
            data={
                "account_id": account_id,
                "as_of_date": "2099-01-01",
                "amount": "100.00",
            },
        )
        assert response.status_code == 400
        assert "future" in response.json()["detail"].lower()
    finally:
        if created:
            _delete_account(account_id)


def test_import_compare_redirects_to_import():
    client = TestClient(app)
    response = client.get("/import/compare?account=2", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/import?account=2"


def test_import_review_page_loads():
    client = TestClient(app)
    response = client.get("/import/review")
    assert response.status_code == 200
    assert "Import Review" in response.text


def test_csv_upload_endpoint_does_not_write_fixture_rows():
    """Upload route smoke test — never import fixture CSV into the live ledger."""
    client = TestClient(app)
    csv_bytes = (FIXTURES / "bank_download.csv").read_bytes()
    fake_result = ImportRunResult(
        account_id=1,
        account_name="Checking",
        mode="merge",
        source="csv",
        stage=StageResult(import_batch_id=0, inserted=3),
        promote=PromoteResult(promoted=3),
        filename="bank_download.csv",
        column_mapping={
            "transaction_date": "Date",
            "amount": "Amount",
            "description": "Description",
        },
    )
    with patch(
        "app.routers.import_ui.import_service.run_csv_import",
        return_value=fake_result,
    ) as mocked:
        response = client.post(
            "/import/1/csv",
            data={"mode": "merge"},
            files={"file": ("bank_download.csv", csv_bytes, "text/csv")},
        )
    assert response.status_code == 200
    assert "CSV imported" in response.text
    mocked.assert_called_once()
    assert b"AMAZON MARKETPLACE" in csv_bytes  # fixture still exists for parse tests


def test_default_date_range_day_before_account_last_import():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import MagicMock

    from app.services import import_control as import_service
    from app.services.calendar_dates import instant_to_calendar_date, local_today

    last = datetime(2026, 11, 20, 18, 30, tzinfo=timezone.utc)
    db = MagicMock()
    db.scalar.return_value = last

    start, end = import_service.default_date_range(db, account_id=1)
    assert end == local_today()
    assert start == instant_to_calendar_date(last) - timedelta(days=1)


def test_default_date_range_falls_back_to_30_days_without_imports():
    from datetime import timedelta
    from unittest.mock import MagicMock

    from app.services import import_control as import_service
    from app.services.calendar_dates import local_today

    db = MagicMock()
    db.scalar.return_value = None
    start, end = import_service.default_date_range(db, account_id=9)
    assert end == local_today()
    assert start == end - timedelta(days=30)


def test_default_date_range_without_db_uses_30_days():
    from datetime import timedelta

    from app.services import import_control as import_service
    from app.services.calendar_dates import local_today

    start, end = import_service.default_date_range()
    assert end == local_today()
    assert start == end - timedelta(days=30)
