from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from math import ceil

from sqlalchemy import Select, and_, case, exists, func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    Account,
    BankTransaction,
    CategorySplitDetail,
    SpendingCategory,
    SpendingCategoryGroup,
    TaggedEvent,
    TransactionTaggedEvent,
)
from app.schemas.transaction import CategoryOut, TagOut, TransactionOut
from app.services.calendar_dates import local_today

# category_status: 0 = needs categorization; -1 = approved (legacy convention)
STATUS_NEEDS_CATEGORIZATION = 0
STATUS_APPROVED = -1
PAGE_SIZE = 100
PAGE_SIZE_MIN = 1
PAGE_SIZE_MAX = 500
FREQUENT_CAT_DAYS = 365
FREQUENT_CAT_LIMIT = 12


def clamp_page_size(page_size: int | None) -> int:
    if page_size is None or page_size == "":
        return PAGE_SIZE
    try:
        value = int(page_size)
    except (TypeError, ValueError):
        return PAGE_SIZE
    return max(PAGE_SIZE_MIN, min(PAGE_SIZE_MAX, value))


@dataclass(frozen=True)
class TransactionPage:
    items: list[TransactionOut]
    total: int
    page: int
    page_size: int

    @property
    def total_pages(self) -> int:
        if self.total <= 0:
            return 1
        return max(1, ceil(self.total / self.page_size))


@dataclass(frozen=True)
class TransactionStats:
    count: int
    credit: Decimal
    debit: Decimal

    @property
    def net(self) -> Decimal:
        return self.credit - self.debit


def list_accounts(db: Session) -> list[Account]:
    return list(
        db.scalars(select(Account).where(Account.id > 0).order_by(Account.id)).all()
    )


def _category_label():
    return case(
        (SpendingCategoryGroup.id.in_([-1, 2]), SpendingCategory.category_name),
        else_=func.concat(
            SpendingCategoryGroup.group_name, " - ", SpendingCategory.category_name
        ),
    )


def _effective_date_expr():
    return func.coalesce(
        BankTransaction.accounting_date,
        BankTransaction.transaction_date,
    )


def _apply_transaction_filters(
    stmt: Select,
    *,
    account_id: int = 0,
    account_ids: list[int] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    include_categorized: bool = False,
    payee: str | None = None,
    category_ids: list[int] | None = None,
    tag_ids: list[int] | None = None,
    amount: Decimal | None = None,
    match_any: bool = False,
) -> Select | None:
    """Apply shared filters. Returns None when the account filter is an empty list."""
    effective_date = _effective_date_expr()

    if account_ids is not None:
        if not account_ids:
            return None
        stmt = stmt.where(BankTransaction.account_id.in_(account_ids))
    elif account_id:
        stmt = stmt.where(BankTransaction.account_id == account_id)
    if start_date is not None:
        stmt = stmt.where(effective_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(effective_date <= end_date)

    if not include_categorized:
        stmt = stmt.where(BankTransaction.category_status == STATUS_NEEDS_CATEGORIZATION)

    keyword_clauses = []
    payee_q = (payee or "").strip()
    if payee_q:
        keyword_clauses.append(BankTransaction.description.ilike(f"%{payee_q}%"))
    if category_ids:
        keyword_clauses.append(BankTransaction.spending_category_id.in_(category_ids))
    if tag_ids:
        tag_match = exists(
            select(1)
            .select_from(TransactionTaggedEvent)
            .where(
                TransactionTaggedEvent.bank_transaction_id == BankTransaction.id,
                TransactionTaggedEvent.tagged_event_id.in_(tag_ids),
            )
        )
        keyword_clauses.append(tag_match)
    if amount is not None:
        keyword_clauses.append(BankTransaction.amount == amount)

    if keyword_clauses:
        stmt = stmt.where(or_(*keyword_clauses) if match_any else and_(*keyword_clauses))
    return stmt


def list_transactions(
    db: Session,
    *,
    account_id: int = 0,
    account_ids: list[int] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    include_categorized: bool = False,
    payee: str | None = None,
    category_ids: list[int] | None = None,
    tag_ids: list[int] | None = None,
    amount: Decimal | None = None,
    match_any: bool = False,
    page: int = 1,
    page_size: int = PAGE_SIZE,
) -> TransactionPage:
    page = max(1, int(page or 1))
    page_size = clamp_page_size(page_size)
    filter_kwargs = dict(
        account_id=account_id,
        account_ids=account_ids,
        start_date=start_date,
        end_date=end_date,
        include_categorized=include_categorized,
        payee=payee,
        category_ids=category_ids,
        tag_ids=tag_ids,
        amount=amount,
        match_any=match_any,
    )

    count_stmt = _apply_transaction_filters(
        select(func.count()).select_from(BankTransaction),
        **filter_kwargs,
    )
    if count_stmt is None:
        return TransactionPage(items=[], total=0, page=1, page_size=page_size)
    total = int(db.scalar(count_stmt) or 0)
    total_pages = max(1, ceil(total / page_size)) if total else 1
    if page > total_pages:
        page = total_pages

    category_label = _category_label()
    effective_date = _effective_date_expr()
    stmt = _apply_transaction_filters(
        select(
            BankTransaction,
            category_label.label("category_name"),
            Account.account_name,
        )
        .outerjoin(SpendingCategory, BankTransaction.spending_category_id == SpendingCategory.id)
        .outerjoin(
            SpendingCategoryGroup,
            SpendingCategory.spending_category_group_id == SpendingCategoryGroup.id,
        )
        .join(Account, BankTransaction.account_id == Account.id)
        .order_by(effective_date.desc(), BankTransaction.external_id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size),
        **filter_kwargs,
    )
    assert stmt is not None
    rows = db.execute(stmt).all()
    if not rows:
        return TransactionPage(items=[], total=total, page=page, page_size=page_size)

    txn_ids = [txn.id for txn, _, _ in rows]
    tag_map = _tags_by_transaction_id(db, txn_ids)
    split_ids = set(
        db.scalars(
            select(CategorySplitDetail.bank_transaction_id).where(
                CategorySplitDetail.bank_transaction_id.in_(txn_ids)
            )
        ).all()
    )

    results: list[TransactionOut] = []
    for txn, category_name, account_name in rows:
        tags = tag_map.get(txn.id, [])
        is_split = txn.id in split_ids or (category_name or "").strip().lower() == "split"
        display_category = "Split" if is_split and not category_name else category_name
        if is_split:
            display_category = "Split"
        results.append(
            TransactionOut(
                transaction_id=txn.external_id,
                transaction_date=txn.transaction_date,
                accounting_date=txn.accounting_date,
                description=txn.description,
                category_id=txn.spending_category_id,
                category_name=display_category,
                amount=txn.amount,
                bank_orig_description=txn.bank_orig_description,
                orig_description=txn.orig_description,
                account_id=txn.account_id,
                account_name=account_name,
                category_status=txn.category_status,
                tags=";".join(tags) if tags else None,
                tag_count=len(tags),
                is_split=is_split,
            )
        )
    return TransactionPage(items=results, total=total, page=page, page_size=page_size)


def transaction_stats(
    db: Session,
    *,
    account_id: int = 0,
    account_ids: list[int] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    include_categorized: bool = False,
    payee: str | None = None,
    category_ids: list[int] | None = None,
    tag_ids: list[int] | None = None,
    amount: Decimal | None = None,
    match_any: bool = False,
) -> TransactionStats:
    """Totals for the full filtered set (not just the current page)."""
    credit = func.coalesce(
        func.sum(case((BankTransaction.amount > 0, BankTransaction.amount), else_=0)),
        0,
    )
    debit = func.coalesce(
        func.sum(case((BankTransaction.amount < 0, -BankTransaction.amount), else_=0)),
        0,
    )
    stmt = _apply_transaction_filters(
        select(
            func.count().label("count"),
            credit.label("credit"),
            debit.label("debit"),
        ).select_from(BankTransaction),
        account_id=account_id,
        account_ids=account_ids,
        start_date=start_date,
        end_date=end_date,
        include_categorized=include_categorized,
        payee=payee,
        category_ids=category_ids,
        tag_ids=tag_ids,
        amount=amount,
        match_any=match_any,
    )
    if stmt is None:
        return TransactionStats(count=0, credit=Decimal("0"), debit=Decimal("0"))
    row = db.execute(stmt).one()
    return TransactionStats(
        count=int(row.count or 0),
        credit=Decimal(row.credit or 0),
        debit=Decimal(row.debit or 0),
    )


def _tags_by_transaction_id(db: Session, txn_ids: list[int]) -> dict[int, list[str]]:
    if not txn_ids:
        return {}
    rows = db.execute(
        select(TransactionTaggedEvent.bank_transaction_id, TaggedEvent.tag)
        .join(TaggedEvent, TransactionTaggedEvent.tagged_event_id == TaggedEvent.id)
        .where(TransactionTaggedEvent.bank_transaction_id.in_(txn_ids))
        .order_by(TaggedEvent.tag)
    ).all()
    out: dict[int, list[str]] = {}
    for txn_id, tag in rows:
        out.setdefault(txn_id, []).append(tag)
    return out


def list_categories(db: Session) -> list[CategoryOut]:
    category_label = _category_label()
    stmt = (
        select(
            SpendingCategory.id,
            category_label.label("category_name"),
            SpendingCategory.spending_category_group_id,
        )
        .join(
            SpendingCategoryGroup,
            SpendingCategory.spending_category_group_id == SpendingCategoryGroup.id,
        )
        .order_by(SpendingCategoryGroup.id, category_label)
    )
    rows = db.execute(stmt).all()
    return [
        CategoryOut(
            category_id=row.id,
            category_name=row.category_name,
            group_id=row.spending_category_group_id,
        )
        for row in rows
    ]


def list_tags(db: Session) -> list[TagOut]:
    # Legacy data uses 9999-12-31 as "not retired" (same pattern as account end dates).
    today = local_today()
    rows = db.execute(
        select(TaggedEvent.id, TaggedEvent.tag)
        .where(
            or_(
                TaggedEvent.retired_date.is_(None),
                TaggedEvent.retired_date > today,
            )
        )
        .order_by(TaggedEvent.tag)
    ).all()
    return [TagOut(tag_id=row.id, tag=row.tag) for row in rows]


def autocomplete_tags(
    db: Session,
    query: str,
    *,
    limit: int = 20,
) -> list[TagOut]:
    q = (query or "").strip()
    if not q:
        return []
    today = local_today()
    rows = db.execute(
        select(TaggedEvent.id, TaggedEvent.tag)
        .where(
            TaggedEvent.tag.ilike(f"%{q}%"),
            or_(
                TaggedEvent.retired_date.is_(None),
                TaggedEvent.retired_date > today,
            ),
        )
        .order_by(TaggedEvent.tag)
        .limit(limit)
    ).all()
    return [TagOut(tag_id=row.id, tag=row.tag) for row in rows]


_OPEN_ENDED_RETIRED = date(9999, 12, 31)


def get_or_create_tag(db: Session, tag_name: str) -> TaggedEvent:
    name = (tag_name or "").strip()
    if not name:
        raise ValueError("tag name required")
    existing = db.scalar(
        select(TaggedEvent).where(func.lower(TaggedEvent.tag) == name.lower())
    )
    if existing:
        today = local_today()
        if existing.retired_date is not None and existing.retired_date <= today:
            existing.retired_date = _OPEN_ENDED_RETIRED
        if existing.tag != name:
            existing.tag = name
        return existing
    tag = TaggedEvent(
        tag=name,
        description=name,
        effective_date=local_today(),
        retired_date=_OPEN_ENDED_RETIRED,
    )
    db.add(tag)
    db.flush()
    return tag


def attach_tag(
    db: Session,
    *,
    external_ids: list[int],
    tag_name: str,
    commit: bool = True,
) -> tuple[int, TaggedEvent | None]:
    """Attach a tag (creating it if needed) to transactions by external_id."""
    name = (tag_name or "").strip()
    if not name or not external_ids:
        return 0, None

    tag = get_or_create_tag(db, name)
    txns = list(
        db.scalars(
            select(BankTransaction).where(BankTransaction.external_id.in_(external_ids))
        ).all()
    )
    if not txns:
        return 0, tag

    txn_ids = [txn.id for txn in txns]
    already = set(
        db.scalars(
            select(TransactionTaggedEvent.bank_transaction_id).where(
                TransactionTaggedEvent.bank_transaction_id.in_(txn_ids),
                TransactionTaggedEvent.tagged_event_id == tag.id,
            )
        ).all()
    )
    for txn in txns:
        if txn.id in already:
            continue
        db.add(
            TransactionTaggedEvent(
                bank_transaction_id=txn.id,
                tagged_event_id=tag.id,
            )
        )

    if commit:
        db.commit()
    else:
        db.flush()
    return len(txns), tag


def detach_tag(
    db: Session,
    *,
    external_ids: list[int],
    tag_name: str,
    commit: bool = True,
) -> tuple[int, TaggedEvent | None]:
    """Remove a tag from transactions by external_id. The tag itself stays."""
    name = (tag_name or "").strip()
    if not name or not external_ids:
        return 0, None

    tag = db.scalar(
        select(TaggedEvent).where(func.lower(TaggedEvent.tag) == name.lower())
    )
    if tag is None:
        return 0, None

    txns = list(
        db.scalars(
            select(BankTransaction).where(BankTransaction.external_id.in_(external_ids))
        ).all()
    )
    if not txns:
        return 0, tag

    links = list(
        db.scalars(
            select(TransactionTaggedEvent).where(
                TransactionTaggedEvent.bank_transaction_id.in_([txn.id for txn in txns]),
                TransactionTaggedEvent.tagged_event_id == tag.id,
            )
        ).all()
    )
    for link in links:
        db.delete(link)

    if commit:
        db.commit()
    else:
        db.flush()
    return len(links), tag


def list_frequent_categories(
    db: Session,
    *,
    days: int = FREQUENT_CAT_DAYS,
    limit: int = FREQUENT_CAT_LIMIT,
) -> list[CategoryOut]:
    category_label = _category_label()
    effective_date = func.coalesce(
        BankTransaction.accounting_date,
        BankTransaction.transaction_date,
    )
    cutoff = local_today() - timedelta(days=days)
    spend = func.sum(func.abs(BankTransaction.amount)).label("spend")
    stmt = (
        select(
            SpendingCategory.id,
            category_label.label("category_name"),
            SpendingCategory.spending_category_group_id,
            spend,
        )
        .join(
            SpendingCategoryGroup,
            SpendingCategory.spending_category_group_id == SpendingCategoryGroup.id,
        )
        .join(
            BankTransaction,
            BankTransaction.spending_category_id == SpendingCategory.id,
        )
        .where(
            BankTransaction.category_status == STATUS_APPROVED,
            effective_date >= cutoff,
            BankTransaction.spending_category_id.is_not(None),
        )
        .group_by(
            SpendingCategory.id,
            category_label,
            SpendingCategory.spending_category_group_id,
        )
        .order_by(spend.desc())
        .limit(limit)
    )
    rows = db.execute(stmt).all()
    return [
        CategoryOut(
            category_id=row.id,
            category_name=row.category_name,
            group_id=row.spending_category_group_id,
        )
        for row in rows
    ]


def parse_amount(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip().replace("$", "").replace(",", "")
    if not text:
        return None
    if text.startswith("(") and text.endswith(")"):
        text = f"-{text[1:-1]}"
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def assign_categories(
    db: Session,
    *,
    external_ids: list[int],
    category_id: int,
    commit: bool = True,
) -> int:
    """Draft-assign a spending category; does not change category_status."""
    if not external_ids:
        return 0
    category = db.get(SpendingCategory, category_id)
    if category is None:
        return 0
    txns = list(
        db.scalars(
            select(BankTransaction).where(BankTransaction.external_id.in_(external_ids))
        ).all()
    )
    for txn in txns:
        txn.spending_category_id = category_id
    if commit:
        db.commit()
    else:
        db.flush()
    return len(txns)


def approve_categories(
    db: Session,
    *,
    external_ids: list[int],
    commit: bool = True,
) -> int:
    """Commit categorization: set category_status to approved (-1) and learn rules."""
    if not external_ids:
        return 0
    txns = list(
        db.scalars(
            select(BankTransaction).where(BankTransaction.external_id.in_(external_ids))
        ).all()
    )
    for txn in txns:
        txn.category_status = STATUS_APPROVED

    from app.services.classification_rules import learn_from_transactions

    learn_from_transactions(db, external_ids)

    if commit:
        db.commit()
    else:
        db.flush()
    return len(txns)


def assign_and_approve(
    db: Session,
    *,
    external_ids: list[int],
    category_id: int | None = None,
    tag_names: list[str] | None = None,
    commit: bool = True,
) -> int:
    """Assign category, attach tags, approve, and learn payee rules in one step."""
    if not external_ids:
        return 0
    if category_id is not None:
        assigned = assign_categories(
            db, external_ids=external_ids, category_id=category_id, commit=False
        )
        if assigned == 0:
            return 0
    for name in tag_names or []:
        attach_tag(db, external_ids=external_ids, tag_name=name, commit=False)
    return approve_categories(db, external_ids=external_ids, commit=commit)


def category_label_for_id(db: Session, category_id: int) -> str | None:
    category_label = _category_label()
    row = db.execute(
        select(category_label.label("category_name"))
        .select_from(SpendingCategory)
        .join(
            SpendingCategoryGroup,
            SpendingCategory.spending_category_group_id == SpendingCategoryGroup.id,
        )
        .where(SpendingCategory.id == category_id)
    ).first()
    return row.category_name if row else None
