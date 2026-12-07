"""Payee → category + tags memory: learn on approve, apply on import/similar."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    BankTransaction,
    CategoryRule,
    CategoryRuleTag,
    Payee,
    PayeeAlias,
    TaggedEvent,
    TransactionTaggedEvent,
)
from app.schemas.transaction import TagOut
from app.services.calendar_dates import local_today
from app.services.payee_normalize import anti_alias_fingerprint, payee_fingerprint
from app.services.payees import bank_text_for_transaction
from app.services import transactions as txn_service

SOURCE_USER = "user"
SOURCE_IMPORT = "import"
SOURCE_LEARNED = "learned"
FREQUENT_TAG_DAYS = 365
FREQUENT_TAG_LIMIT = 8
SPLIT_CATEGORY_ID = -1


@dataclass(frozen=True)
class RuleBundle:
    payee_id: int
    spending_category_id: int
    tag_ids: tuple[int, ...]
    tag_names: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class SimilarApplyResult:
    updated: int
    category_id: int | None
    tag_names: list[str]


def resolve_payee_id(db: Session, raw_text: str) -> int | None:
    """Match bank text to an existing payee via aliases (exact / fingerprint)."""
    raw = (raw_text or "").strip()
    if not raw:
        return None
    fp = payee_fingerprint(raw)
    keys = {raw, raw.upper(), fp}
    keys = {k for k in keys if k}
    lowered = {k.lower() for k in keys}
    payee_id = db.scalar(
        select(PayeeAlias.payee_id)
        .where(func.lower(PayeeAlias.raw_text).in_(lowered))
        .limit(1)
    )
    return int(payee_id) if payee_id is not None else None


@dataclass(frozen=True)
class ClassificationSuggestion:
    payee_id: int
    payee_name: str
    category_id: int
    category_name: str
    tag_names: tuple[str, ...]
    source: str


def suggest_classification(
    db: Session,
    *,
    external_ids: list[int],
) -> ClassificationSuggestion | None:
    """Suggest category + tags from the payee rule. Requires payee already linked."""
    if not external_ids:
        return None
    txn = db.scalar(
        select(BankTransaction).where(BankTransaction.external_id == external_ids[0])
    )
    if txn is None or txn.payee_id is None:
        return None
    bundle = get_rule_for_payee(db, txn.payee_id)
    if bundle is None:
        return None
    payee = db.get(Payee, txn.payee_id)
    category_name = txn_service.category_label_for_id(db, bundle.spending_category_id) or ""
    return ClassificationSuggestion(
        payee_id=bundle.payee_id,
        payee_name=payee.canonical_name if payee else "",
        category_id=bundle.spending_category_id,
        category_name=category_name,
        tag_names=bundle.tag_names,
        source=bundle.source,
    )


def apply_classification_suggestion(
    db: Session,
    *,
    external_ids: list[int],
    category_id: int,
    tag_names: list[str] | None = None,
    commit: bool = True,
) -> int:
    """Draft-assign category and attach tags for selected rows (no approve)."""
    if not external_ids:
        return 0
    updated = txn_service.assign_categories(
        db, external_ids=external_ids, category_id=category_id, commit=False
    )
    if updated == 0:
        return 0
    for name in tag_names or []:
        txn_service.attach_tag(db, external_ids=external_ids, tag_name=name, commit=False)
    if commit:
        db.commit()
    else:
        db.flush()
    return updated


def get_rule_for_payee(db: Session, payee_id: int) -> RuleBundle | None:
    rule = db.scalar(
        select(CategoryRule)
        .options(
            selectinload(CategoryRule.tags).selectinload(CategoryRuleTag.tagged_event)
        )
        .where(CategoryRule.payee_id == payee_id)
    )
    if rule is None:
        return None
    tag_ids: list[int] = []
    tag_names: list[str] = []
    for link in rule.tags:
        tag_ids.append(link.tagged_event_id)
        if link.tagged_event is not None:
            tag_names.append(link.tagged_event.tag)
    return RuleBundle(
        payee_id=rule.payee_id,
        spending_category_id=rule.spending_category_id,
        tag_ids=tuple(tag_ids),
        tag_names=tuple(tag_names),
        source=rule.source,
    )


def upsert_rule(
    db: Session,
    *,
    payee_id: int,
    spending_category_id: int,
    tagged_event_ids: list[int] | None = None,
    source: str = SOURCE_LEARNED,
) -> CategoryRule:
    """One rule per payee: replace category and tag set."""
    if spending_category_id == SPLIT_CATEGORY_ID:
        raise ValueError("Cannot learn a rule for the Split sentinel category")
    rule = db.scalar(select(CategoryRule).where(CategoryRule.payee_id == payee_id))
    if rule is None:
        rule = CategoryRule(
            payee_id=payee_id,
            spending_category_id=spending_category_id,
            source=source,
        )
        db.add(rule)
        db.flush()
    else:
        rule.spending_category_id = spending_category_id
        rule.source = source
        db.execute(
            delete(CategoryRuleTag).where(CategoryRuleTag.category_rule_id == rule.id)
        )
        db.flush()

    for tag_id in dict.fromkeys(tagged_event_ids or []):
        db.add(CategoryRuleTag(category_rule_id=rule.id, tagged_event_id=tag_id))
    db.flush()
    return rule


def _tag_ids_for_transaction(db: Session, txn_id: int) -> list[int]:
    return list(
        db.scalars(
            select(TransactionTaggedEvent.tagged_event_id).where(
                TransactionTaggedEvent.bank_transaction_id == txn_id,
                TransactionTaggedEvent.category_split_detail_id.is_(None),
            )
        ).all()
    )


def apply_bundle_to_transaction(
    db: Session,
    txn: BankTransaction,
    *,
    spending_category_id: int | None,
    tagged_event_ids: list[int] | None = None,
    overwrite_category: bool = False,
) -> None:
    """Stamp category (optional) and attach tags without removing existing ones."""
    if spending_category_id is not None and spending_category_id != SPLIT_CATEGORY_ID:
        if overwrite_category or txn.spending_category_id is None:
            txn.spending_category_id = spending_category_id

    tag_ids = list(dict.fromkeys(tagged_event_ids or []))
    if not tag_ids:
        return
    already = set(
        db.scalars(
            select(TransactionTaggedEvent.tagged_event_id).where(
                TransactionTaggedEvent.bank_transaction_id == txn.id,
                TransactionTaggedEvent.tagged_event_id.in_(tag_ids),
            )
        ).all()
    )
    for tag_id in tag_ids:
        if tag_id in already:
            continue
        db.add(
            TransactionTaggedEvent(
                bank_transaction_id=txn.id,
                tagged_event_id=tag_id,
            )
        )


def apply_rule_to_transaction(
    db: Session,
    txn: BankTransaction,
    *,
    overwrite_category: bool = False,
) -> bool:
    if txn.payee_id is None:
        return False
    bundle = get_rule_for_payee(db, txn.payee_id)
    if bundle is None:
        return False
    apply_bundle_to_transaction(
        db,
        txn,
        spending_category_id=bundle.spending_category_id,
        tagged_event_ids=list(bundle.tag_ids),
        overwrite_category=overwrite_category,
    )
    return True


def auto_classify_transaction(db: Session, bank_transaction_id: int) -> bool:
    """Link payee from aliases if needed, then apply the payee rule bundle."""
    txn = db.get(BankTransaction, bank_transaction_id)
    if txn is None:
        return False
    if txn.payee_id is None:
        payee_id = resolve_payee_id(db, bank_text_for_transaction(txn))
        if payee_id is None and txn.description:
            payee = db.scalar(
                select(Payee).where(
                    func.lower(Payee.canonical_name) == txn.description.strip().lower()
                )
            )
            payee_id = payee.id if payee else None
        if payee_id is not None:
            txn.payee_id = payee_id
            payee = db.get(Payee, payee_id)
            if payee and (not txn.description or txn.description == txn.bank_orig_description):
                txn.description = payee.canonical_name
    return apply_rule_to_transaction(db, txn, overwrite_category=False)


def learn_from_transactions(db: Session, external_ids: list[int]) -> int:
    """Upsert payee rules from approved (or about-to-approve) rows' category + tags."""
    if not external_ids:
        return 0
    txns = list(
        db.scalars(
            select(BankTransaction).where(BankTransaction.external_id.in_(external_ids))
        ).all()
    )
    learned = 0
    # Group by payee; require a real category; tags = intersection across group.
    by_payee: dict[int, list[BankTransaction]] = {}
    for txn in txns:
        if txn.payee_id is None:
            continue
        if txn.spending_category_id is None or txn.spending_category_id == SPLIT_CATEGORY_ID:
            continue
        by_payee.setdefault(txn.payee_id, []).append(txn)

    for payee_id, group in by_payee.items():
        categories = {t.spending_category_id for t in group}
        if len(categories) != 1:
            continue
        category_id = next(iter(categories))
        tag_sets = [set(_tag_ids_for_transaction(db, t.id)) for t in group]
        shared = set.intersection(*tag_sets) if tag_sets else set()
        upsert_rule(
            db,
            payee_id=payee_id,
            spending_category_id=int(category_id),
            tagged_event_ids=sorted(shared),
            source=SOURCE_LEARNED,
        )
        learned += 1
    return learned


def count_similar_uncategorized(
    db: Session,
    *,
    source_external_id: int,
) -> int:
    source = db.scalar(
        select(BankTransaction).where(BankTransaction.external_id == source_external_id)
    )
    if source is None:
        return 0
    return len(_similar_candidates(db, source))


def _similar_candidates(db: Session, source: BankTransaction) -> list[BankTransaction]:
    """Needs-work rows matching payee (preferred) or exact description text."""
    base = [
        BankTransaction.external_id != source.external_id,
        BankTransaction.category_status == txn_service.STATUS_NEEDS_CATEGORIZATION,
        or_(
            BankTransaction.spending_category_id.is_(None),
            BankTransaction.spending_category_id == source.spending_category_id,
        ),
    ]
    if source.payee_id is not None:
        return list(
            db.scalars(
                select(BankTransaction).where(
                    *base,
                    BankTransaction.payee_id == source.payee_id,
                )
            ).all()
        )
    desc = (source.description or "").strip()
    bank = (source.bank_orig_description or "").strip()
    if not desc and not bank:
        return []
    clauses = []
    if desc:
        clauses.append(func.lower(BankTransaction.description) == desc.lower())
    if bank:
        clauses.append(func.lower(BankTransaction.bank_orig_description) == bank.lower())
        clauses.append(func.lower(BankTransaction.description) == bank.lower())
    return list(
        db.scalars(select(BankTransaction).where(*base, or_(*clauses))).all()
    )


def apply_to_similar(
    db: Session,
    *,
    source_external_id: int,
    commit: bool = True,
) -> SimilarApplyResult:
    """Copy source category + tags onto similar needs-work rows; learn the rule."""
    source = db.scalar(
        select(BankTransaction).where(BankTransaction.external_id == source_external_id)
    )
    if source is None:
        return SimilarApplyResult(updated=0, category_id=None, tag_names=[])

    tag_ids = _tag_ids_for_transaction(db, source.id)
    tag_names = []
    if tag_ids:
        tag_names = list(
            db.scalars(select(TaggedEvent.tag).where(TaggedEvent.id.in_(tag_ids)).order_by(TaggedEvent.tag)).all()
        )

    # Ensure source payee exists when matching by description only.
    if source.payee_id is None and source.description:
        from app.services.payees import get_or_create_payee

        payee = get_or_create_payee(db, source.description.strip())
        source.payee_id = payee.id

    candidates = _similar_candidates(db, source)
    for txn in candidates:
        if source.payee_id is not None and txn.payee_id is None:
            txn.payee_id = source.payee_id
            if source.description:
                txn.description = source.description
        apply_bundle_to_transaction(
            db,
            txn,
            spending_category_id=source.spending_category_id,
            tagged_event_ids=tag_ids,
            overwrite_category=True,
        )

    if source.payee_id and source.spending_category_id and source.spending_category_id != SPLIT_CATEGORY_ID:
        upsert_rule(
            db,
            payee_id=source.payee_id,
            spending_category_id=source.spending_category_id,
            tagged_event_ids=tag_ids,
            source=SOURCE_LEARNED,
        )

    if commit:
        db.commit()
    else:
        db.flush()
    return SimilarApplyResult(
        updated=len(candidates),
        category_id=source.spending_category_id,
        tag_names=tag_names,
    )


def list_frequent_tags(
    db: Session,
    *,
    days: int = FREQUENT_TAG_DAYS,
    limit: int = FREQUENT_TAG_LIMIT,
) -> list[TagOut]:
    today = local_today()
    cutoff = today - timedelta(days=days)
    uses = func.count(TransactionTaggedEvent.id).label("uses")
    rows = db.execute(
        select(TaggedEvent.id, TaggedEvent.tag, uses)
        .join(TransactionTaggedEvent, TransactionTaggedEvent.tagged_event_id == TaggedEvent.id)
        .join(BankTransaction, BankTransaction.id == TransactionTaggedEvent.bank_transaction_id)
        .where(
            BankTransaction.category_status == txn_service.STATUS_APPROVED,
            func.coalesce(BankTransaction.accounting_date, BankTransaction.transaction_date) >= cutoff,
            or_(TaggedEvent.retired_date.is_(None), TaggedEvent.retired_date > today),
            TransactionTaggedEvent.category_split_detail_id.is_(None),
        )
        .group_by(TaggedEvent.id, TaggedEvent.tag)
        .order_by(uses.desc(), TaggedEvent.tag)
        .limit(limit)
    ).all()
    return [TagOut(tag_id=row.id, tag=row.tag) for row in rows]


# --- Rules workspace (Needs payees + Manage rules) ---

RULES_PAGE_SIZE = txn_service.PAGE_SIZE
MATCHES_POPOVER_MAX = 50
IGNORED_PAYEE_RECS_KEY = "rules_ignored_payee_recommendations"
ANTI_ALIAS_KEYS = "rules_payee_anti_aliases"
SAMPLE_PREVIEW_LIMIT = 5


@dataclass(frozen=True)
class MatchLine:
    date: str = ""
    amount: str = ""
    bank_text: str = ""
    anti_alias_key: str = ""
    excluded: bool = False
    source_external_id: str | None = None

    def as_pipe_line(self) -> str:
        parts = [p for p in (self.date, self.amount, self.bank_text) if p]
        return " | ".join(parts) if parts else self.bank_text


@dataclass(frozen=True)
class PayeeRuleListRow:
    payee_id: int | None
    payee_name: str
    needs_count: int
    has_rule: bool
    category_id: int | None
    category_name: str | None
    tag_names: tuple[str, ...]
    aliases: tuple[str, ...]
    source: str | None
    group_key: str  # "payee:12" or "desc:<fingerprint>"
    created_at: str | None = None
    # Distinct incoming bank descriptions already mapped to this payee.
    mapped_samples: tuple[str, ...] = ()
    mapped_count: int = 0
    # Unlinked Needs bank texts recommended to fold into this payee.
    candidate_samples: tuple[str, ...] = ()
    candidate_count: int = 0  # Needs txn count to link
    candidate_distinct_count: int = 0  # Distinct bank texts (popover/CSV)
    candidate_group_keys: tuple[str, ...] = ()
    recommendation_source: str | None = None  # brand|alias|fingerprint|prefix|None
    is_clean_payee: bool = False


@dataclass(frozen=True)
class PayeeRulePage:
    items: list[PayeeRuleListRow]
    total: int
    page: int
    page_size: int
    total_pages: int
    needs_rows_covered: int
    rules_total: int
    missing_rule_count: int


def _alias_names(db: Session, payee_id: int, *, limit: int = 8) -> tuple[str, ...]:
    rows = db.scalars(
        select(PayeeAlias.raw_text)
        .where(PayeeAlias.payee_id == payee_id)
        .order_by(PayeeAlias.id)
        .limit(limit)
    ).all()
    return tuple(str(r) for r in rows)


def list_ignored_recommendation_names(db: Session) -> list[str]:
    """Canonical payee names the user has ignored as Needs recommendations."""
    import json

    from app.services.app_settings import get_setting

    raw = get_setting(db, IGNORED_PAYEE_RECS_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    names: list[str] = []
    seen: set[str] = set()
    for item in data:
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            continue
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(name)
    names.sort(key=str.lower)
    return names


def _ignored_name_keys(db: Session) -> set[str]:
    return {n.lower() for n in list_ignored_recommendation_names(db)}


def ignore_recommendation(db: Session, payee_name: str, *, commit: bool = True) -> list[str]:
    import json

    from app.services.app_settings import set_setting

    name = (payee_name or "").strip()
    if not name:
        raise ValueError("payee_name is required")
    current = list_ignored_recommendation_names(db)
    if name.lower() not in {n.lower() for n in current}:
        current.append(name)
        current.sort(key=str.lower)
    set_setting(
        db,
        IGNORED_PAYEE_RECS_KEY,
        json.dumps([{"name": n} for n in current]),
        commit=commit,
    )
    return current


def unignore_recommendation(db: Session, payee_name: str, *, commit: bool = True) -> list[str]:
    import json

    from app.services.app_settings import set_setting

    name = (payee_name or "").strip()
    if not name:
        raise ValueError("payee_name is required")
    current = [
        n for n in list_ignored_recommendation_names(db) if n.lower() != name.lower()
    ]
    set_setting(
        db,
        IGNORED_PAYEE_RECS_KEY,
        json.dumps([{"name": n} for n in current]),
        commit=commit,
    )
    return current


def list_anti_alias_entries(db: Session) -> list[dict[str, str]]:
    """Persisted payee anti-aliases keyed by anti_alias_fingerprint(bank text)."""
    import json

    from app.services.app_settings import get_setting

    raw = get_setting(db, ANTI_ALIAS_KEYS)
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data:
        key = ""
        bank_text = ""
        source_external_id = ""
        if isinstance(item, str):
            key = item.strip()
        elif isinstance(item, dict):
            key = str(item.get("key") or "").strip()
            bank_text = str(item.get("bank_text") or "").strip()
            source_external_id = str(item.get("source_external_id") or "").strip()
            if not key and bank_text:
                key = anti_alias_fingerprint(bank_text)
        if not key:
            continue
        norm = key.lower()
        if norm in seen:
            continue
        seen.add(norm)
        entry = {"key": key}
        if bank_text:
            entry["bank_text"] = bank_text
        if source_external_id:
            entry["source_external_id"] = source_external_id
        out.append(entry)
    out.sort(key=lambda e: e["key"].lower())
    return out


def list_anti_alias_keys(db: Session) -> set[str]:
    return {e["key"].lower() for e in list_anti_alias_entries(db)}


def add_anti_alias(
    db: Session,
    *,
    key: str | None = None,
    bank_text: str | None = None,
    source_external_id: str | None = None,
    commit: bool = True,
) -> list[dict[str, str]]:
    import json

    from app.services.app_settings import set_setting

    text = (bank_text or "").strip()
    resolved = (key or "").strip() or anti_alias_fingerprint(text)
    if not resolved:
        raise ValueError("key or bank_text is required")
    current = list_anti_alias_entries(db)
    by_key = {e["key"].lower(): e for e in current}
    existing = by_key.get(resolved.lower())
    if existing is None:
        entry: dict[str, str] = {"key": resolved}
        if text:
            entry["bank_text"] = text
        sid = (source_external_id or "").strip()
        if sid:
            entry["source_external_id"] = sid
        current.append(entry)
        current.sort(key=lambda e: e["key"].lower())
    else:
        if text and not existing.get("bank_text"):
            existing["bank_text"] = text
        sid = (source_external_id or "").strip()
        if sid and not existing.get("source_external_id"):
            existing["source_external_id"] = sid
        current = sorted(by_key.values(), key=lambda e: e["key"].lower())
    set_setting(db, ANTI_ALIAS_KEYS, json.dumps(current), commit=commit)
    return current


def remove_anti_alias(
    db: Session,
    *,
    key: str | None = None,
    bank_text: str | None = None,
    commit: bool = True,
) -> list[dict[str, str]]:
    import json

    from app.services.app_settings import set_setting

    text = (bank_text or "").strip()
    resolved = (key or "").strip() or anti_alias_fingerprint(text)
    if not resolved:
        raise ValueError("key or bank_text is required")
    needle = resolved.lower()
    current = [e for e in list_anti_alias_entries(db) if e["key"].lower() != needle]
    set_setting(db, ANTI_ALIAS_KEYS, json.dumps(current), commit=commit)
    return current


def is_anti_aliased(
    db: Session,
    *,
    bank_text: str | None = None,
    key: str | None = None,
    source_external_id: str | None = None,
    excluded_keys: set[str] | None = None,
) -> bool:
    """True when this bank text / identity is excluded from payee link/apply."""
    keys = excluded_keys if excluded_keys is not None else list_anti_alias_keys(db)
    resolved = (key or "").strip() or anti_alias_fingerprint(bank_text or "")
    if resolved and resolved.lower() in keys:
        return True
    sid = (source_external_id or "").strip()
    if sid:
        for entry in list_anti_alias_entries(db):
            if entry.get("source_external_id") == sid:
                return True
    return False


def list_mapped_bank_texts(db: Session, payee_id: int) -> list[str]:
    """All distinct incoming bank descriptions the payee mapping already covers."""
    from app.services.payee_normalize import looks_like_clean_payee_name

    seen: list[str] = []
    for raw in db.scalars(
        select(PayeeAlias.raw_text).where(PayeeAlias.payee_id == payee_id).order_by(PayeeAlias.id)
    ).all():
        text = (raw or "").strip()
        if not text or looks_like_clean_payee_name(text):
            continue
        if text not in seen:
            seen.append(text)

    rows = db.execute(
        select(BankTransaction.bank_orig_description, BankTransaction.orig_description)
        .where(
            BankTransaction.payee_id == payee_id,
            or_(
                BankTransaction.bank_orig_description.is_not(None),
                BankTransaction.orig_description.is_not(None),
            ),
        )
    ).all()
    for bank_orig, orig in rows:
        for candidate in (bank_orig, orig):
            text = (candidate or "").strip()
            if not text or looks_like_clean_payee_name(text):
                continue
            if text not in seen:
                seen.append(text)
    return seen


def _mapped_bank_samples(db: Session, payee_id: int, *, limit: int = 6) -> tuple[str, ...]:
    return tuple(list_mapped_bank_texts(db, payee_id)[:limit])


def _txn_effective_date():
    return func.coalesce(BankTransaction.accounting_date, BankTransaction.transaction_date)


def _needs_date_clauses(start_date=None, end_date=None) -> list:
    from datetime import date as date_cls

    clauses: list = []
    col = _txn_effective_date()
    if isinstance(start_date, date_cls):
        clauses.append(col >= start_date)
    if isinstance(end_date, date_cls):
        clauses.append(col <= end_date)
    return clauses


def collect_unlinked_groups(
    db: Session,
    *,
    start_date=None,
    end_date=None,
) -> dict[str, list[BankTransaction]]:
    unlinked_txns = db.scalars(
        select(BankTransaction).where(
            BankTransaction.category_status == txn_service.STATUS_NEEDS_CATEGORIZATION,
            BankTransaction.payee_id.is_(None),
            *_needs_date_clauses(start_date, end_date),
        )
    ).all()
    groups: dict[str, list[BankTransaction]] = {}
    for txn in unlinked_txns:
        label = (bank_text_for_transaction(txn) or txn.description or "").strip()
        if not label:
            continue
        key = _desc_group_key(label)
        groups.setdefault(key, []).append(txn)
    return groups


def _match_line_from_txn(
    txn: BankTransaction,
    *,
    excluded_keys: set[str] | None = None,
) -> MatchLine:
    day = txn.accounting_date or txn.transaction_date
    day_s = day.isoformat() if day else ""
    amount = txn.amount
    amount_s = f"{amount:,.2f}" if amount is not None else ""
    text = (bank_text_for_transaction(txn) or txn.description or "").strip()
    if not text:
        text = f"txn {txn.external_id}"
    aa_key = anti_alias_fingerprint(text)
    sid = getattr(txn, "source_external_id", None)
    sid_s = str(sid).strip() if sid else None
    excluded = False
    if excluded_keys is not None:
        if aa_key and aa_key.lower() in excluded_keys:
            excluded = True
        elif sid_s:
            # Keys set is fingerprint-only; source_external_id checked by caller
            # via is_anti_aliased when needed. Keep fingerprint path here.
            pass
    return MatchLine(
        date=day_s,
        amount=amount_s,
        bank_text=text,
        anti_alias_key=aa_key,
        excluded=excluded,
        source_external_id=sid_s,
    )


def _sort_txns_newest_first(txns: list[BankTransaction]) -> list[BankTransaction]:
    return sorted(
        txns,
        key=lambda t: (
            getattr(t, "accounting_date", None)
            or getattr(t, "transaction_date", None)
            or "",
            getattr(t, "external_id", 0) or 0,
        ),
        reverse=True,
    )


def _page_txns(
    txns: list[BankTransaction],
    *,
    offset: int = 0,
    limit: int | None = None,
) -> list[BankTransaction]:
    start = max(0, int(offset or 0))
    if limit is None:
        return txns[start:]
    end = start + max(0, int(limit))
    return txns[start:end]


def list_needs_txn_match_lines(
    db: Session,
    *,
    payee_id: int | None = None,
    group_keys: list[str] | None = None,
    start_date=None,
    end_date=None,
    offset: int = 0,
    limit: int | None = None,
) -> tuple[list[MatchLine], int]:
    """Transaction rows (date/amount/text) for Needs / candidate groups."""
    by_id: dict[int, BankTransaction] = {}
    if payee_id is not None:
        for txn in db.scalars(
            select(BankTransaction).where(
                BankTransaction.category_status
                == txn_service.STATUS_NEEDS_CATEGORIZATION,
                BankTransaction.payee_id == payee_id,
                *_needs_date_clauses(start_date, end_date),
            )
        ).all():
            by_id[txn.id] = txn
    if group_keys:
        groups = collect_unlinked_groups(db, start_date=start_date, end_date=end_date)
        keyset = {k for k in group_keys if k}
        for key, group in groups.items():
            if key not in keyset:
                continue
            for txn in group:
                by_id[txn.id] = txn
    if not by_id:
        return [], 0

    excluded_keys = list_anti_alias_keys(db)
    # Also treat source_external_id matches as excluded for display.
    sid_excluded = {
        e.get("source_external_id")
        for e in list_anti_alias_entries(db)
        if e.get("source_external_id")
    }
    txns = _sort_txns_newest_first(list(by_id.values()))
    total = len(txns)
    page = _page_txns(txns, offset=offset, limit=limit)
    lines: list[MatchLine] = []
    for txn in page:
        line = _match_line_from_txn(txn, excluded_keys=excluded_keys)
        sid = (line.source_external_id or "").strip()
        if sid and sid in sid_excluded:
            line = MatchLine(
                date=line.date,
                amount=line.amount,
                bank_text=line.bank_text,
                anti_alias_key=line.anti_alias_key,
                excluded=True,
                source_external_id=line.source_external_id,
            )
        lines.append(line)
    return lines, total


def list_needs_txn_lines(
    db: Session,
    *,
    payee_id: int | None = None,
    group_keys: list[str] | None = None,
    start_date=None,
    end_date=None,
    offset: int = 0,
    limit: int | None = None,
) -> tuple[list[str], int]:
    """Readable Needs transaction lines for a payee and/or description group(s)."""
    rows, total = list_needs_txn_match_lines(
        db,
        payee_id=payee_id,
        group_keys=group_keys,
        start_date=start_date,
        end_date=end_date,
        offset=offset,
        limit=limit,
    )
    return [row.as_pipe_line() for row in rows], total


def list_mapped_txn_match_lines(
    db: Session,
    payee_id: int,
    *,
    start_date=None,
    end_date=None,
    offset: int = 0,
    limit: int | None = None,
) -> tuple[list[MatchLine], int]:
    """Transactions already linked to this payee (date/amount/text)."""
    txns = list(
        db.scalars(
            select(BankTransaction).where(
                BankTransaction.payee_id == payee_id,
                *_needs_date_clauses(start_date, end_date),
            )
        ).all()
    )
    txns = _sort_txns_newest_first(txns)
    total = len(txns)
    page = _page_txns(txns, offset=offset, limit=limit)
    return [_match_line_from_txn(txn) for txn in page], total


def list_texts_for_group_keys(
    db: Session,
    group_keys: list[str],
    *,
    start_date=None,
    end_date=None,
) -> tuple[list[str], list[str], int]:
    keys = {k for k in group_keys if k}
    if not keys:
        return [], [], 0
    groups = collect_unlinked_groups(db, start_date=start_date, end_date=end_date)
    texts: list[str] = []
    matched_keys: list[str] = []
    txn_count = 0
    for key, group in groups.items():
        if key not in keys:
            continue
        matched_keys.append(key)
        txn_count += len(group)
        for label in _distinct_sample_labels(group, limit=10_000):
            if label not in texts:
                texts.append(label)
    texts.sort(key=str.lower)
    return texts, matched_keys, txn_count


def list_candidate_matches_for_payee(
    db: Session,
    *,
    payee_id: int | None = None,
    payee_name: str | None = None,
    group_keys: list[str] | None = None,
    start_date=None,
    end_date=None,
) -> tuple[list[str], list[str], int]:
    """Distinct candidate bank texts + group keys + txn count for a recommended payee."""
    if group_keys:
        return list_texts_for_group_keys(
            db, group_keys, start_date=start_date, end_date=end_date
        )

    target_name = (payee_name or "").strip()
    if payee_id is not None and not target_name:
        payee = db.get(Payee, payee_id)
        if payee is None:
            return [], [], 0
        target_name = payee.canonical_name
    if not target_name:
        return [], [], 0

    ignored = _ignored_name_keys(db)
    if target_name.lower() in ignored:
        return [], [], 0

    groups = collect_unlinked_groups(db, start_date=start_date, end_date=end_date)
    texts: list[str] = []
    keys: list[str] = []
    txn_count = 0
    for key, group in groups.items():
        suggestion = _suggest_for_unlinked_group(db, group[0])
        if suggestion is None:
            continue
        suggested_name, _source = suggestion
        if suggested_name.lower() != target_name.lower():
            continue
        # If suggestion resolves to a different payee id, skip.
        payee = _payee_by_name(db, suggested_name)
        if payee_id is not None and payee is not None and payee.id != payee_id:
            continue
        if payee_id is not None and payee is None:
            continue
        txn_count += len(group)
        keys.append(key)
        for label in _distinct_sample_labels(group, limit=10_000):
            if label not in texts:
                texts.append(label)
    texts.sort(key=str.lower)
    return texts, keys, txn_count


def _needs_count_by_payee(db: Session) -> dict[int, int]:
    rows = db.execute(
        select(BankTransaction.payee_id, func.count())
        .where(
            BankTransaction.category_status == txn_service.STATUS_NEEDS_CATEGORIZATION,
            BankTransaction.payee_id.is_not(None),
        )
        .group_by(BankTransaction.payee_id)
    ).all()
    return {int(pid): int(cnt) for pid, cnt in rows if pid is not None}


def _desc_group_key(text: str) -> str:
    return f"desc:{payee_fingerprint(text) or text.strip().lower()}"


def _distinct_sample_labels(txns: list[BankTransaction], *, limit: int = 5) -> tuple[str, ...]:
    seen: list[str] = []
    for txn in txns:
        label = (bank_text_for_transaction(txn) or txn.description or "").strip()
        if not label or label in seen:
            continue
        seen.append(label)
        if len(seen) >= limit:
            break
    return tuple(seen)


def _suggest_for_unlinked_group(
    db: Session, sample: BankTransaction
) -> tuple[str, str] | None:
    """Return (canonical_name, source) for an unlinked Needs sample, if any.

    Uses brand list + alias fingerprint only (no history scan) so the Rules
    Needs board stays responsive on large queues.
    """
    from app.services.payee_brands import match_brand
    from app.services.payee_normalize import looks_like_clean_payee_name

    raw = bank_text_for_transaction(sample) or (sample.description or "")
    brand = match_brand(raw)
    if brand and looks_like_clean_payee_name(brand):
        return brand, "brand"

    payee_id = resolve_payee_id(db, raw)
    if payee_id is not None:
        payee = db.get(Payee, payee_id)
        if payee and looks_like_clean_payee_name(payee.canonical_name):
            return payee.canonical_name, "alias"
    return None


def _payee_by_name(db: Session, name: str) -> Payee | None:
    return db.scalar(
        select(Payee).where(func.lower(Payee.canonical_name) == name.strip().lower())
    )


def list_needs_payee_rows(
    db: Session,
    *,
    q: str | None = None,
    has_rule: str = "any",  # kept for API compat; ignored (payee board is link-only)
    min_count: int = 1,
    start_date=None,
    end_date=None,
    page: int = 1,
    page_size: int | None = None,
) -> PayeeRulePage:
    """Payee matching board: unlinked bank text that still needs a clean payee.

    Unlinked groups that suggest a known/common payee fold under that name as
    candidates to link. Category/tag rules are out of scope here — use Cat rules.
    """
    from app.services.payee_normalize import looks_like_clean_payee_name

    del has_rule  # payee board no longer filters on category mappings
    page_size = txn_service.clamp_page_size(page_size)
    page = max(1, page)
    min_count = max(1, int(min_count or 1))
    needle = (q or "").strip().lower()
    ignored = _ignored_name_keys(db)

    unlinked_groups = collect_unlinked_groups(
        db, start_date=start_date, end_date=end_date
    )

    rule_payee_ids = set(db.scalars(select(CategoryRule.payee_id)).all())
    rules_total = len(rule_payee_ids)

    # Accumulator keyed by payee_id or "name:<lower>" for brand-only suggestions.
    buckets: dict[str, dict] = {}

    def _bucket_key(payee_id: int | None, name: str) -> str:
        if payee_id is not None:
            return f"id:{payee_id}"
        return f"name:{(name or '').strip().lower()}"

    def _ensure_bucket(
        *,
        payee_id: int | None,
        name: str,
        recommendation_source: str | None = None,
    ) -> dict:
        key = _bucket_key(payee_id, name)
        bucket = buckets.get(key)
        if bucket is None:
            present = payee_id is not None and int(payee_id) in rule_payee_ids
            bundle = get_rule_for_payee(db, int(payee_id)) if present else None
            category_name = None
            if bundle is not None:
                category_name = txn_service.category_label_for_id(
                    db, bundle.spending_category_id
                )
            mapped_all = list_mapped_bank_texts(db, int(payee_id)) if payee_id is not None else []
            aliases = _alias_names(db, int(payee_id)) if payee_id is not None else ()
            bucket = {
                "payee_id": payee_id,
                "payee_name": name,
                "has_rule": present,
                "category_id": bundle.spending_category_id if bundle else None,
                "category_name": category_name,
                "tag_names": bundle.tag_names if bundle else (),
                "aliases": aliases,
                "source": bundle.source if bundle else None,
                "mapped_samples": tuple(mapped_all[:SAMPLE_PREVIEW_LIMIT]),
                "mapped_count": len(mapped_all),
                "candidate_samples": [],
                "candidate_count": 0,
                "candidate_group_keys": [],
                "recommendation_source": recommendation_source,
                "is_clean_payee": looks_like_clean_payee_name(name),
            }
            buckets[key] = bucket
        if recommendation_source and not bucket["recommendation_source"]:
            bucket["recommendation_source"] = recommendation_source
        if name and looks_like_clean_payee_name(name):
            bucket["payee_name"] = name
            bucket["is_clean_payee"] = True
        return bucket

    orphan_groups: list[tuple[str, list[BankTransaction]]] = []
    for key, group in unlinked_groups.items():
        sample = group[0]
        suggestion = _suggest_for_unlinked_group(db, sample)
        if suggestion is None:
            orphan_groups.append((key, group))
            continue
        suggested_name, source = suggestion
        if suggested_name.lower() in ignored:
            # User opted out of this recommendation; leave as orphan groups.
            orphan_groups.append((key, group))
            continue
        payee = _payee_by_name(db, suggested_name)
        bucket = _ensure_bucket(
            payee_id=payee.id if payee else None,
            name=suggested_name,
            recommendation_source=source,
        )
        for label in _distinct_sample_labels(group, limit=10_000):
            if label not in bucket["candidate_samples"]:
                bucket["candidate_samples"].append(label)
        bucket["candidate_count"] += len(group)
        if key not in bucket["candidate_group_keys"]:
            bucket["candidate_group_keys"].append(key)

    rows: list[PayeeRuleListRow] = []
    for bucket in buckets.values():
        to_link = int(bucket["candidate_count"])
        if to_link < min_count:
            continue
        name = bucket["payee_name"]
        if needle and needle not in name.lower() and not any(
            needle in s.lower() for s in bucket["candidate_samples"]
        ) and not any(needle in s.lower() for s in bucket["mapped_samples"]):
            continue
        payee_id = bucket["payee_id"]
        rows.append(
            PayeeRuleListRow(
                payee_id=payee_id,
                payee_name=name,
                needs_count=to_link,
                has_rule=bool(bucket["has_rule"]),
                category_id=bucket["category_id"],
                category_name=bucket["category_name"],
                tag_names=tuple(bucket["tag_names"]),
                aliases=tuple(bucket["aliases"]),
                source=bucket["source"],
                group_key=f"payee:{payee_id}" if payee_id is not None else f"name:{name}",
                mapped_samples=tuple(bucket["mapped_samples"]),
                mapped_count=int(bucket["mapped_count"]),
                candidate_samples=tuple(bucket["candidate_samples"][:SAMPLE_PREVIEW_LIMIT]),
                candidate_count=to_link,
                candidate_distinct_count=len(bucket["candidate_samples"]),
                candidate_group_keys=tuple(bucket["candidate_group_keys"]),
                recommendation_source=bucket["recommendation_source"],
                is_clean_payee=bool(bucket["is_clean_payee"]),
            )
        )

    for key, group in orphan_groups:
        to_link = len(group)
        if to_link < min_count:
            continue
        all_samples = _distinct_sample_labels(group, limit=10_000)
        name = all_samples[0] if all_samples else "Unknown"
        if needle and needle not in name.lower():
            continue
        rows.append(
            PayeeRuleListRow(
                payee_id=None,
                payee_name=name,
                needs_count=to_link,
                has_rule=False,
                category_id=None,
                category_name=None,
                tag_names=(),
                aliases=(),
                source=None,
                group_key=key,
                mapped_samples=(),
                mapped_count=0,
                candidate_samples=tuple(all_samples[:SAMPLE_PREVIEW_LIMIT]),
                candidate_count=to_link,
                candidate_distinct_count=len(all_samples),
                candidate_group_keys=(key,),
                recommendation_source=None,
                is_clean_payee=False,
            )
        )

    # Recommendations first; within each group, most txns to link first.
    rows.sort(
        key=lambda r: (
            0 if (r.recommendation_source or r.is_clean_payee) else 1,
            -r.candidate_count,
            r.payee_name.lower(),
        )
    )
    total = len(rows)
    needs_rows_covered = sum(r.candidate_count for r in rows)
    missing_rule_count = sum(1 for r in rows if not r.recommendation_source and not r.is_clean_payee)
    total_pages = max(1, (total + page_size - 1) // page_size) if total else 1
    if page > total_pages:
        page = total_pages
    start = (page - 1) * page_size
    return PayeeRulePage(
        items=rows[start : start + page_size],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        needs_rows_covered=needs_rows_covered,
        rules_total=rules_total,
        missing_rule_count=missing_rule_count,
    )


def link_candidate_groups(
    db: Session,
    *,
    payee_id: int | None = None,
    payee_name: str | None = None,
    group_keys: list[str],
    apply: bool = False,
    commit: bool = True,
    start_date=None,
    end_date=None,
) -> tuple[Payee, int, int]:
    """Link unlinked bank-text groups onto a payee (add aliases); optionally apply rule.

    Date range matches the Payees board timeline so linked count equals the row's
    "to link" scope (not all-time txs that share the same fingerprints).
    """
    from app.services.payees import get_or_create_payee, _ensure_aliases

    name = (payee_name or "").strip()
    if payee_id is not None:
        payee = db.get(Payee, payee_id)
        if payee is None:
            raise ValueError("Payee not found")
        name = payee.canonical_name
    else:
        if not name:
            raise ValueError("payee_name is required")
        payee = get_or_create_payee(db, name)

    keys = {k for k in group_keys if k}
    from app.services.payee_brands import match_brand

    excluded_keys = list_anti_alias_keys(db)
    sid_excluded = {
        e.get("source_external_id")
        for e in list_anti_alias_entries(db)
        if e.get("source_external_id")
    }
    unlinked = db.scalars(
        select(BankTransaction).where(
            BankTransaction.category_status == txn_service.STATUS_NEEDS_CATEGORIZATION,
            BankTransaction.payee_id.is_(None),
            *_needs_date_clauses(start_date, end_date),
        )
    ).all()
    linked = 0
    name_l = name.lower()
    for txn in unlinked:
        label = (bank_text_for_transaction(txn) or txn.description or "").strip()
        if not label:
            continue
        aa_key = anti_alias_fingerprint(label)
        sid = str(getattr(txn, "source_external_id", "") or "").strip()
        if (aa_key and aa_key.lower() in excluded_keys) or (sid and sid in sid_excluded):
            continue
        # Match explicit candidate fingerprints, or same brand in-window (covers
        # CHECKCARD mask fragmentation that makes each txn its own key).
        key_hit = bool(keys) and _desc_group_key(label) in keys
        brand = match_brand(label)
        brand_hit = bool(brand) and brand.lower() == name_l
        if not key_hit and not brand_hit:
            continue
        txn.payee_id = payee.id
        txn.description = name
        _ensure_aliases(db, payee.id, bank_text_for_transaction(txn) or label)
        linked += 1

    applied = 0
    if apply and linked:
        applied = apply_rule_to_needs(db, payee.id, commit=False)
    if commit:
        db.commit()
    else:
        db.flush()
    return payee, linked, applied


def list_all_rules(
    db: Session,
    *,
    q: str | None = None,
    category_id: int | None = None,
    still_in_needs: str = "any",  # any | yes | no
    sort: str = "name",  # name | needs
    page: int = 1,
    page_size: int | None = None,
) -> PayeeRulePage:
    page_size = txn_service.clamp_page_size(page_size)
    page = max(1, page)
    needle = (q or "").strip().lower()
    needs_map = _needs_count_by_payee(db)

    rules = list(
        db.scalars(
            select(CategoryRule)
            .options(
                selectinload(CategoryRule.tags).selectinload(CategoryRuleTag.tagged_event),
                selectinload(CategoryRule.payee),
                selectinload(CategoryRule.spending_category),
            )
            .order_by(CategoryRule.id.desc())
        ).all()
    )

    rows: list[PayeeRuleListRow] = []
    for rule in rules:
        payee = rule.payee
        name = payee.canonical_name if payee else f"Payee {rule.payee_id}"
        if needle and needle not in name.lower():
            continue
        if category_id is not None and rule.spending_category_id != category_id:
            continue
        needs_count = needs_map.get(rule.payee_id, 0)
        if still_in_needs == "yes" and needs_count == 0:
            continue
        if still_in_needs == "no" and needs_count > 0:
            continue
        tag_names = tuple(
            link.tagged_event.tag
            for link in rule.tags
            if link.tagged_event is not None
        )
        category_name = txn_service.category_label_for_id(db, rule.spending_category_id)
        created = None
        if rule.created_at is not None:
            created = rule.created_at.date().isoformat() if hasattr(rule.created_at, "date") else str(rule.created_at)
        rows.append(
            PayeeRuleListRow(
                payee_id=rule.payee_id,
                payee_name=name,
                needs_count=needs_count,
                has_rule=True,
                category_id=rule.spending_category_id,
                category_name=category_name,
                tag_names=tag_names,
                aliases=_alias_names(db, rule.payee_id),
                source=rule.source,
                group_key=f"payee:{rule.payee_id}",
                created_at=created,
            )
        )

    if sort == "needs":
        rows.sort(key=lambda r: (-r.needs_count, r.payee_name.lower()))
    else:
        rows.sort(key=lambda r: r.payee_name.lower())

    total = len(rows)
    rules_total = total
    needs_rows_covered = sum(r.needs_count for r in rows)
    total_pages = max(1, (total + page_size - 1) // page_size) if total else 1
    if page > total_pages:
        page = total_pages
    start = (page - 1) * page_size
    return PayeeRulePage(
        items=rows[start : start + page_size],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        needs_rows_covered=needs_rows_covered,
        rules_total=rules_total,
        missing_rule_count=0,
    )


def delete_rule(db: Session, payee_id: int, *, commit: bool = True) -> bool:
    rule = db.scalar(select(CategoryRule).where(CategoryRule.payee_id == payee_id))
    if rule is None:
        return False
    db.execute(delete(CategoryRuleTag).where(CategoryRuleTag.category_rule_id == rule.id))
    db.delete(rule)
    if commit:
        db.commit()
    else:
        db.flush()
    return True


def _tag_ids_from_names(db: Session, tag_names: list[str] | None) -> list[int]:
    ids: list[int] = []
    for name in tag_names or []:
        cleaned = (name or "").strip()
        if not cleaned:
            continue
        tag = txn_service.get_or_create_tag(db, cleaned)
        ids.append(tag.id)
    return list(dict.fromkeys(ids))


def upsert_rule_from_names(
    db: Session,
    *,
    payee_id: int,
    spending_category_id: int,
    tag_names: list[str] | None = None,
    source: str = SOURCE_USER,
    commit: bool = True,
) -> RuleBundle:
    tag_ids = _tag_ids_from_names(db, tag_names)
    upsert_rule(
        db,
        payee_id=payee_id,
        spending_category_id=spending_category_id,
        tagged_event_ids=tag_ids,
        source=source,
    )
    if commit:
        db.commit()
    else:
        db.flush()
    bundle = get_rule_for_payee(db, payee_id)
    assert bundle is not None
    return bundle


def create_payee_and_rule(
    db: Session,
    *,
    payee_name: str,
    spending_category_id: int,
    tag_names: list[str] | None = None,
    group_key: str | None = None,
    apply: bool = False,
    commit: bool = True,
) -> tuple[Payee, RuleBundle, int]:
    """Create/link payee for a Needs description group, save rule, optionally apply."""
    from app.services.payees import get_or_create_payee, _ensure_aliases

    name = (payee_name or "").strip()
    if not name:
        raise ValueError("payee_name is required")
    payee = get_or_create_payee(db, name)

    # Link unlinked Needs rows that match this description group / name.
    unlinked = db.scalars(
        select(BankTransaction).where(
            BankTransaction.category_status == txn_service.STATUS_NEEDS_CATEGORIZATION,
            BankTransaction.payee_id.is_(None),
        )
    ).all()
    excluded_keys = list_anti_alias_keys(db)
    for txn in unlinked:
        label = (txn.description or bank_text_for_transaction(txn) or "").strip()
        if not label:
            continue
        aa_key = anti_alias_fingerprint(label)
        if aa_key and aa_key.lower() in excluded_keys:
            continue
        matches = False
        if group_key and _desc_group_key(label) == group_key:
            matches = True
        elif label.lower() == name.lower():
            matches = True
        if matches:
            txn.payee_id = payee.id
            txn.description = name
            _ensure_aliases(db, payee.id, bank_text_for_transaction(txn) or label)

    bundle = upsert_rule_from_names(
        db,
        payee_id=payee.id,
        spending_category_id=spending_category_id,
        tag_names=tag_names,
        source=SOURCE_USER,
        commit=False,
    )
    applied = 0
    if apply:
        applied = apply_rule_to_needs(db, payee.id, commit=False)
    if commit:
        db.commit()
    else:
        db.flush()
    return payee, bundle, applied


def apply_rule_to_needs(
    db: Session,
    payee_id: int,
    *,
    commit: bool = True,
) -> int:
    """Stamp rule category+tags onto Needs rows for this payee (no approve)."""
    bundle = get_rule_for_payee(db, payee_id)
    if bundle is None:
        return 0
    txns = list(
        db.scalars(
            select(BankTransaction).where(
                BankTransaction.payee_id == payee_id,
                BankTransaction.category_status == txn_service.STATUS_NEEDS_CATEGORIZATION,
            )
        ).all()
    )
    for txn in txns:
        apply_bundle_to_transaction(
            db,
            txn,
            spending_category_id=bundle.spending_category_id,
            tagged_event_ids=list(bundle.tag_ids),
            overwrite_category=True,
        )
    if commit:
        db.commit()
    else:
        db.flush()
    return len(txns)


def apply_rules_to_needs_selected(
    db: Session,
    payee_ids: list[int],
    *,
    commit: bool = True,
) -> int:
    total = 0
    for payee_id in dict.fromkeys(payee_ids):
        total += apply_rule_to_needs(db, payee_id, commit=False)
    if commit:
        db.commit()
    else:
        db.flush()
    return total
