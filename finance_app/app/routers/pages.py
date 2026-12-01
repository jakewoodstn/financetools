from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.database import get_db
from app.services import classification_rules as rules_service
from app.services import transactions as txn_service
from app.services.account_colors import account_color_map
from app.services.calendar_dates import local_today
from app.services.lookup_bookmarks import get_lookup_bookmarks
from app.services.ui_context import ui_page_context

router = APIRouter(tags=["ui"])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _page_href(params: dict, page: int, *, path: str = "/transcat") -> str:
    query = []
    for key, value in params.items():
        if key == "page":
            continue
        if isinstance(value, list):
            for item in value:
                query.append((key, str(item)))
        elif value is not None and value != "":
            query.append((key, str(value)))
    query.append(("page", str(page)))
    return path + "?" + urlencode(query)


@router.get("/")
def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="redirect.html",
        context={},
    )


@router.get("/transcat")
def transcat(
    request: Request,
    db: Session = Depends(get_db),
    account: list[int] = Query(default=[]),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    queue: str = Query(default="needs"),
    match: str = Query(default="all"),
    payee: str = Query(default=""),
    category: list[int] = Query(default=[]),
    tag: list[int] = Query(default=[]),
    amount: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=txn_service.PAGE_SIZE),
):
    today = local_today()
    start_date = start if start is not None else (today - timedelta(days=30))
    end_date = end if end is not None else today

    categories = txn_service.list_categories(db)
    split_categories = [
        {"category_id": c.category_id, "category_name": c.category_name}
        for c in categories
        if c.category_id > 0
    ]
    tags = txn_service.list_tags(db)
    frequent_categories = txn_service.list_frequent_categories(db)
    frequent_tags = rules_service.list_frequent_tags(db)
    accounts = txn_service.list_accounts(db)
    all_account_ids = [a.id for a in accounts]

    # Initial load (no start/end in query): all accounts selected.
    # Explicit search with no account toggles: empty result set.
    initial_load = start is None and end is None
    if initial_load:
        selected_account_ids = all_account_ids
        account_filter: list[int] | None = None
    else:
        selected_account_ids = list(account)
        account_filter = selected_account_ids

    queue_mode = "all" if queue == "all" else "needs"
    match_any = match == "any"
    selected_category_ids = list(category)
    selected_tag_ids = list(tag)
    amount_value = txn_service.parse_amount(amount)
    list_kwargs = dict(
        account_ids=account_filter,
        start_date=start_date,
        end_date=end_date,
        include_categorized=(queue_mode == "all"),
        payee=payee or None,
        category_ids=selected_category_ids or None,
        tag_ids=selected_tag_ids or None,
        amount=amount_value,
        match_any=match_any,
    )

    page_size = txn_service.clamp_page_size(page_size)
    txn_page = txn_service.list_transactions(
        db, page=page, page_size=page_size, **list_kwargs
    )
    stats = txn_service.transaction_stats(db, **list_kwargs)
    page_params = {
        "queue": queue_mode,
        "match": "any" if match_any else "all",
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
        "payee": payee,
        "amount": amount or "",
        "account": selected_account_ids,
        "category": selected_category_ids,
        "tag": selected_tag_ids,
        "page_size": page_size,
    }
    return templates.TemplateResponse(
        request=request,
        name="transcat.html",
        context={
            "categories": categories,
            "split_categories": split_categories,
            "tags": tags,
            "frequent_categories": frequent_categories,
            "frequent_tags": frequent_tags,
            "accounts": accounts,
            "transactions": txn_page.items,
            "selected_account_ids": selected_account_ids,
            "selected_category_ids": selected_category_ids,
            "selected_tag_ids": selected_tag_ids,
            "queue_mode": queue_mode,
            "match_mode": "any" if match_any else "all",
            "payee_query": payee,
            "amount_query": amount or "",
            "account_colors": account_color_map(accounts),
            "txn_stats": {
                "count": stats.count,
                "credit": stats.credit,
                "debit": stats.debit,
                "net": stats.net,
            },
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "lookup_bookmarks": get_lookup_bookmarks(db),
            "page": txn_page.page,
            "page_size": txn_page.page_size,
            "page_size_min": txn_service.PAGE_SIZE_MIN,
            "page_size_max": txn_service.PAGE_SIZE_MAX,
            "total_count": txn_page.total,
            "total_pages": txn_page.total_pages,
            "prev_page_href": _page_href(page_params, txn_page.page - 1)
            if txn_page.page > 1
            else None,
            "next_page_href": _page_href(page_params, txn_page.page + 1)
            if txn_page.page < txn_page.total_pages
            else None,
            **ui_page_context(db, nav_active="transcat"),
        },
    )


@router.get("/rules")
def rules_workspace(
    request: Request,
    db: Session = Depends(get_db),
    view: str = Query(default="needs"),
    q: str = Query(default=""),
    has_rule: str = Query(default="any"),
    min_count: int = Query(default=1, ge=1),
    category: int | None = Query(default=None),
    still_in_needs: str = Query(default="any"),
    sort: str = Query(default="name"),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=txn_service.PAGE_SIZE),
):
    view_mode = "manage" if view == "manage" else "needs"
    page_size = txn_service.clamp_page_size(page_size)
    categories = txn_service.list_categories(db)
    tags = txn_service.list_tags(db)

    today = local_today()
    start_date = start if start is not None else (today - timedelta(days=30))
    end_date = end if end is not None else today

    if view_mode == "manage":
        result = rules_service.list_all_rules(
            db,
            q=q or None,
            category_id=category,
            still_in_needs=still_in_needs if still_in_needs in {"any", "yes", "no"} else "any",
            sort=sort if sort in {"name", "needs"} else "name",
            page=page,
            page_size=page_size,
        )
    else:
        result = rules_service.list_needs_payee_rows(
            db,
            q=q or None,
            has_rule=has_rule if has_rule in {"any", "missing", "present"} else "any",
            min_count=min_count,
            start_date=start_date,
            end_date=end_date,
            page=page,
            page_size=page_size,
        )

    page_params = {
        "view": view_mode,
        "q": q,
        "has_rule": has_rule,
        "min_count": min_count,
        "category": category if category is not None else "",
        "still_in_needs": still_in_needs,
        "sort": sort,
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
        "page_size": page_size,
    }
    return templates.TemplateResponse(
        request=request,
        name="rules.html",
        context={
            "view_mode": view_mode,
            "q": q,
            "has_rule": has_rule,
            "min_count": min_count,
            "selected_category_id": category,
            "still_in_needs": still_in_needs,
            "sort": sort,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "categories": categories,
            "category_options": [
                {"category_id": c.category_id, "category_name": c.category_name}
                for c in categories
                if c.category_id > 0
            ],
            "tag_names": [t.tag for t in tags],
            "tags": tags,
            "rows": result.items,
            "page": result.page,
            "page_size": result.page_size,
            "page_size_min": txn_service.PAGE_SIZE_MIN,
            "page_size_max": txn_service.PAGE_SIZE_MAX,
            "total_count": result.total,
            "total_pages": result.total_pages,
            "needs_rows_covered": result.needs_rows_covered,
            "rules_total": result.rules_total,
            "missing_rule_count": result.missing_rule_count,
            "ignored_recommendations": rules_service.list_ignored_recommendation_names(db)
            if view_mode == "needs"
            else [],
            "matches_popover_max": rules_service.MATCHES_POPOVER_MAX,
            "prev_page_href": _page_href(page_params, result.page - 1, path="/rules")
            if result.page > 1
            else None,
            "next_page_href": _page_href(page_params, result.page + 1, path="/rules")
            if result.page < result.total_pages
            else None,
            **ui_page_context(
                db, nav_active="cat_rules" if view_mode == "manage" else "payees"
            ),
        },
    )
