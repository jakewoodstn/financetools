from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.services import import_control as import_service
from app.services.balance_series import latest_observations, recompute_daily_balances
from app.services.calendar_dates import parse_calendar_date
from app.services.csv_import import CsvImportError
from app.services.manual_transactions import add_manual_transaction
from app.services.promote_staging import (
    link_review_raw_to_bank,
    list_review_row_details,
    promote_review_raw_as_new,
    review_row_detail,
)
from app.services.simplefin import SimpleFinError
from app.services.ui_context import ui_page_context

router = APIRouter(tags=["ui"])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _import_page_context(db: Session, account: int | None) -> dict:
    accounts = import_service.list_importable_accounts(db)
    selected_account_id = account
    if selected_account_id is None and accounts:
        selected_account_id = accounts[0].id
    selected_account = next((row for row in accounts if row.id == selected_account_id), None)
    start_default, end_default = import_service.default_date_range(
        db, account_id=selected_account_id
    )
    return {
        "accounts": accounts,
        "selected_account_id": selected_account_id,
        "selected_account": selected_account,
        "account_colors": {row.id: (row.color or "#1d4ed8") for row in accounts},
        "alias_map": import_service.lookup_simplefin_names(db),
        "sample_map": import_service.sample_raw_transactions(db),
        "preview_map": import_service.latest_import_preview(db),
        "start_default": start_default.isoformat(),
        "end_default": end_default.isoformat(),
        "simplefin_configured": bool(settings.simplefin_access_url),
        **ui_page_context(db, nav_active="import"),
    }


@router.get("/import")
def import_page(
    request: Request,
    account: int | None = None,
    db: Session = Depends(get_db),
):
    return templates.TemplateResponse(
        request=request,
        name="import.html",
        context=_import_page_context(db, account),
    )


@router.get("/import/compare")
def import_compare_redirect(account: int | None = None):
    url = "/import"
    if account is not None:
        url = f"{url}?account={account}"
    return RedirectResponse(url, status_code=301)


def _review_page_context(db: Session, account: int | None) -> dict:
    ctx = _import_page_context(db, account)
    selected_id = ctx["selected_account_id"]
    review_rows: list = []
    if selected_id is not None:
        review_rows = list_review_row_details(db, selected_id)
    ctx["review_rows"] = review_rows
    ctx["nav_active"] = "import_review"
    return ctx


@router.get("/import/review")
def import_review_page(
    request: Request,
    account: int | None = None,
    db: Session = Depends(get_db),
):
    return templates.TemplateResponse(
        request=request,
        name="import_review.html",
        context=_review_page_context(db, account),
    )


@router.post("/import/review/{raw_id}/link")
def link_review_row(
    request: Request,
    raw_id: int,
    bank_transaction_id: int = Form(...),
    db: Session = Depends(get_db),
):
    row = review_row_detail(db, raw_id)
    if row is None:
        return templates.TemplateResponse(
            request=request,
            name="_import_review_clear_row.html",
            context={"row": None, "error": f"Raw transaction {raw_id} is not held for review"},
            status_code=404,
        )
    try:
        link_review_raw_to_bank(db, raw_id, bank_transaction_id)
        recompute_daily_balances(db, account_id=row.account_id, commit=True)
    except ValueError as exc:
        return templates.TemplateResponse(
            request=request,
            name="_import_review_clear_row.html",
            context={"row": row, "error": str(exc)},
        )
    return templates.TemplateResponse(
        request=request,
        name="_import_review_clear_row.html",
        context={"row": row, "cleared": "linked", "bank_id": bank_transaction_id},
    )


@router.post("/import/review/{raw_id}/promote-new")
def promote_review_row(
    request: Request,
    raw_id: int,
    db: Session = Depends(get_db),
):
    row = review_row_detail(db, raw_id)
    if row is None:
        return templates.TemplateResponse(
            request=request,
            name="_import_review_clear_row.html",
            context={"row": None, "error": f"Raw transaction {raw_id} is not held for review"},
            status_code=404,
        )
    try:
        bank_id = promote_review_raw_as_new(db, raw_id)
        recompute_daily_balances(db, account_id=row.account_id, commit=True)
    except ValueError as exc:
        return templates.TemplateResponse(
            request=request,
            name="_import_review_clear_row.html",
            context={"row": row, "error": str(exc)},
        )
    return templates.TemplateResponse(
        request=request,
        name="_import_review_clear_row.html",
        context={"row": row, "cleared": "promoted", "bank_id": bank_id},
    )


def _result_context(
    db: Session,
    account_id: int,
    *,
    error: str | None,
    result: import_service.ImportRunResult | None,
) -> dict:
    sample_map = import_service.sample_raw_transactions(db)
    preview_map = import_service.latest_import_preview(db)
    latest_import_at, latest_transaction_date = import_service.account_import_stats(db, account_id)
    balance_date, balance_amount = latest_observations(db).get(account_id, (None, None))
    return {
        "account_id": account_id,
        "error": error,
        "result": result,
        "samples": sample_map.get(account_id, []),
        "preview": preview_map.get(account_id),
        "raw_staged_count": import_service.staged_raw_count(db, account_id),
        "needs_review_count": import_service.needs_review_count(db, account_id),
        "latest_import_at": latest_import_at,
        "latest_transaction_date": latest_transaction_date,
        "latest_balance_date": balance_date,
        "latest_balance_amount": balance_amount,
        "oob": True,
    }


@router.post("/import/{account_id}")
def run_import(
    request: Request,
    account_id: int,
    db: Session = Depends(get_db),
    start_date: date = Form(...),
    end_date: date = Form(...),
    mode: str = Form("merge"),
):
    error: str | None = None
    result = None
    import_mode = "merge" if mode != "replace" else "replace"

    if not settings.simplefin_access_url:
        error = "SIMPLEFIN_ACCESS_URL is not configured"
    else:
        try:
            result = import_service.run_simplefin_import(
                db,
                account_id,
                start_date=start_date,
                end_date=end_date,
                mode=import_mode,  # type: ignore[arg-type]
            )
        except (ValueError, SimpleFinError) as exc:
            db.rollback()
            error = str(exc)
        except Exception as exc:
            db.rollback()
            error = str(exc) if str(exc).strip() else exc.__class__.__name__

    return templates.TemplateResponse(
        request=request,
        name="_import_result.html",
        context=_result_context(db, account_id, error=error, result=result),
    )


@router.post("/import/{account_id}/csv")
async def run_csv_import(
    request: Request,
    account_id: int,
    db: Session = Depends(get_db),
    mode: str = Form("merge"),
    file: UploadFile = File(...),
    col_date: str | None = Form(None),
    col_amount: str | None = Form(None),
    col_description: str | None = Form(None),
    col_category: str | None = Form(None),
):
    error: str | None = None
    result = None
    import_mode = "merge" if mode != "replace" else "replace"
    column_overrides = {
        "transaction_date": col_date,
        "amount": col_amount,
        "description": col_description,
        "category": col_category,
    }

    try:
        content = await file.read()
        if not content:
            raise CsvImportError("Uploaded file is empty")
        result = import_service.run_csv_import(
            db,
            account_id,
            filename=file.filename or "upload.csv",
            content=content,
            mode=import_mode,  # type: ignore[arg-type]
            column_overrides=column_overrides,
        )
    except (ValueError, CsvImportError) as exc:
        db.rollback()
        error = str(exc)
    except Exception as exc:
        db.rollback()
        error = str(exc) if str(exc).strip() else exc.__class__.__name__

    return templates.TemplateResponse(
        request=request,
        name="_import_result.html",
        context=_result_context(db, account_id, error=error, result=result),
    )


def _parse_manual_amount(value: str) -> Decimal:
    text = (value or "").strip().replace(",", "").replace("$", "")
    if not text:
        raise ValueError("Amount is required")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1].strip()
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("Invalid amount") from exc
    if negative:
        amount = -abs(amount)
    return amount


@router.post("/import/{account_id}/manual")
def add_manual_import_transaction(
    request: Request,
    account_id: int,
    db: Session = Depends(get_db),
    transaction_date: str = Form(...),
    amount: str = Form(...),
    description: str = Form(...),
):
    error: str | None = None
    txn = None
    try:
        parsed_date = parse_calendar_date(transaction_date)
        parsed_amount = _parse_manual_amount(amount)
        txn = add_manual_transaction(
            db,
            account_id=account_id,
            transaction_date=parsed_date,
            amount=parsed_amount,
            description=description,
        )
        recompute_daily_balances(db, account_id=account_id, commit=True)
    except ValueError as exc:
        db.rollback()
        error = str(exc)
    except Exception as exc:
        db.rollback()
        error = str(exc) if str(exc).strip() else exc.__class__.__name__

    latest_transaction_date = None
    if error is None:
        _imported_at, latest_transaction_date = import_service.account_import_stats(db, account_id)

    return templates.TemplateResponse(
        request=request,
        name="_import_manual_result.html",
        context={
            "account_id": account_id,
            "error": error,
            "txn": txn,
            "latest_transaction_date": latest_transaction_date,
        },
    )
