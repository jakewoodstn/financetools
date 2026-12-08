import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.payee import (
    NeighborPayeeOut,
    NeighborPayeesOut,
    PayeeApplyRequest,
    PayeeApplyResult,
    PayeeAutocompleteItem,
    PayeeSuggestRequest,
    PayeeSuggestionOut,
)
from app.schemas.rules import (
    AntiAliasEntryOut,
    AntiAliasListOut,
    AntiAliasRequest,
    ApplyRuleResult,
    ApplySelectedRequest,
    CreateRuleRequest,
    IgnoreRequest,
    IgnoredListOut,
    LinkCandidatesRequest,
    LinkCandidatesResult,
    MatchRowOut,
    MatchesOut,
    RuleListOut,
    RuleRowOut,
    UpsertRuleRequest,
    UpsertRuleResult,
)
from app.schemas.transaction import (
    ApplySimilarRequest,
    ApplySimilarResult,
    ApproveCategoryRequest,
    ApproveCategoryResult,
    AssignAndApproveRequest,
    AssignAndApproveResult,
    AssignCategoryRequest,
    AssignCategoryResult,
    CategoryOut,
    ClassificationApplyRequest,
    ClassificationApplyResult,
    ClassificationSuggestRequest,
    ClassificationSuggestionOut,
    SimilarCountRequest,
    SimilarCountResult,
    SplitBundleOut,
    SplitLineOut,
    SplitReplaceRequest,
    TagAttachRequest,
    TagAttachResult,
    TagOut,
    TransactionOut,
)
from app.services import classification_rules as rules_service
from app.services import payees as payee_service
from app.services import splits as split_service
from app.services import transactions as txn_service
from app.services.payee_normalize import strip_nearby_search_prefixes
from app.services.splits import SplitBalanceError

router = APIRouter(prefix="/api", tags=["api"])


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/transactions", response_model=list[TransactionOut])
def get_transactions(
    account_id: int = Query(0),
    account: list[int] = Query(default=[]),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    include_categorized: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(txn_service.PAGE_SIZE),
    db: Session = Depends(get_db),
) -> list[TransactionOut]:
    account_ids = account if account else None
    return txn_service.list_transactions(
        db,
        account_id=account_id,
        account_ids=account_ids,
        start_date=start,
        end_date=end,
        include_categorized=include_categorized,
        page=page,
        page_size=txn_service.clamp_page_size(page_size),
    ).items


@router.get("/categories", response_model=list[CategoryOut])
def get_categories(db: Session = Depends(get_db)) -> list[CategoryOut]:
    return txn_service.list_categories(db)


@router.get("/tags", response_model=list[TagOut])
def search_tags(
    q: str = Query(default="", min_length=1),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
) -> list[TagOut]:
    return txn_service.autocomplete_tags(db, q, limit=limit)


@router.post("/transactions/tags/attach", response_model=TagAttachResult)
def attach_tag(
    body: TagAttachRequest,
    db: Session = Depends(get_db),
) -> TagAttachResult:
    name = body.tag.strip()
    if not name:
        raise HTTPException(status_code=400, detail="tag required")
    updated, tag = txn_service.attach_tag(
        db,
        external_ids=body.transaction_ids,
        tag_name=name,
    )
    if tag is None or updated == 0:
        raise HTTPException(status_code=404, detail="No matching transactions")
    return TagAttachResult(updated=updated, tag_id=tag.id, tag=tag.tag)


@router.post("/transactions/tags/detach", response_model=TagAttachResult)
def detach_tag(
    body: TagAttachRequest,
    db: Session = Depends(get_db),
) -> TagAttachResult:
    name = body.tag.strip()
    if not name:
        raise HTTPException(status_code=400, detail="tag required")
    removed, tag = txn_service.detach_tag(
        db,
        external_ids=body.transaction_ids,
        tag_name=name,
    )
    if tag is None or removed == 0:
        raise HTTPException(status_code=404, detail="Tag is not on those transactions")
    return TagAttachResult(updated=removed, tag_id=tag.id, tag=tag.tag)


@router.get("/payees", response_model=list[PayeeAutocompleteItem])
def search_payees(
    q: str = Query(default="", min_length=1),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
) -> list[PayeeAutocompleteItem]:
    rows = payee_service.autocomplete_payees(db, q, limit=limit)
    return [PayeeAutocompleteItem(id=r.id, canonical_name=r.canonical_name) for r in rows]


@router.get("/payees/neighbors", response_model=NeighborPayeesOut)
def nearby_payees(
    name: str = Query(min_length=1),
    before: int = Query(default=5, ge=0, le=20),
    after: int = Query(default=5, ge=0, le=20),
    db: Session = Depends(get_db),
) -> NeighborPayeesOut:
    """On-demand alphabetical neighbors around a suggested payee name.

    Usage stats are all-time (2019-01-01 → today), not the Payees board window.
    Leading CHECKCARD MMDD / SQ* / ICP* is stripped from the anchor/needle.
    """
    anchor = strip_nearby_search_prefixes(name)
    rows = payee_service.neighboring_payees(db, name, before=before, after=after)
    return NeighborPayeesOut(
        anchor=anchor,
        items=[
            NeighborPayeeOut(
                id=r.id,
                canonical_name=r.canonical_name,
                use_count=r.use_count,
                latest_use=r.latest_use,
                is_exact=r.is_exact,
                position=r.position,
            )
            for r in rows
        ],
    )


@router.post("/transactions/payee/suggest", response_model=PayeeSuggestionOut | None)
def suggest_payee(
    body: PayeeSuggestRequest,
    db: Session = Depends(get_db),
) -> PayeeSuggestionOut | None:
    txn = payee_service.get_transaction_by_external_id(db, body.transaction_ids[0])
    if txn is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    hit = payee_service.suggest_payee(db, txn)
    if hit is None:
        return None
    return PayeeSuggestionOut(
        canonical_name=hit.canonical_name,
        observation_count=hit.observation_count,
        source=hit.source,
    )


@router.post("/transactions/payee/apply", response_model=PayeeApplyResult)
def apply_payee(
    body: PayeeApplyRequest,
    db: Session = Depends(get_db),
) -> PayeeApplyResult:
    name = body.canonical_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="canonical_name required")
    updated = payee_service.apply_payee_name(
        db,
        external_ids=body.transaction_ids,
        canonical_name=name,
    )
    if updated == 0:
        raise HTTPException(status_code=404, detail="No matching transactions")
    return PayeeApplyResult(updated=updated, canonical_name=name)


@router.post("/transactions/assign", response_model=AssignCategoryResult)
def assign_category(
    body: AssignCategoryRequest,
    db: Session = Depends(get_db),
) -> AssignCategoryResult:
    updated = txn_service.assign_categories(
        db,
        external_ids=body.transaction_ids,
        category_id=body.category_id,
    )
    if updated == 0:
        raise HTTPException(status_code=404, detail="Category or transactions not found")
    return AssignCategoryResult(
        updated=updated,
        category_id=body.category_id,
        category_name=txn_service.category_label_for_id(db, body.category_id),
    )


@router.post("/transactions/approve", response_model=ApproveCategoryResult)
def approve_category(
    body: ApproveCategoryRequest,
    db: Session = Depends(get_db),
) -> ApproveCategoryResult:
    updated = txn_service.approve_categories(
        db,
        external_ids=body.transaction_ids,
    )
    if updated == 0:
        raise HTTPException(status_code=404, detail="No matching transactions")
    return ApproveCategoryResult(updated=updated)


@router.post("/transactions/assign-and-approve", response_model=AssignAndApproveResult)
def assign_and_approve(
    body: AssignAndApproveRequest,
    db: Session = Depends(get_db),
) -> AssignAndApproveResult:
    tag_names = [t.strip() for t in body.tag_names if t and t.strip()]
    updated = txn_service.assign_and_approve(
        db,
        external_ids=body.transaction_ids,
        category_id=body.category_id,
        tag_names=tag_names,
    )
    if updated == 0:
        raise HTTPException(status_code=404, detail="Category or transactions not found")
    category_name = None
    if body.category_id is not None:
        category_name = txn_service.category_label_for_id(db, body.category_id)
    return AssignAndApproveResult(
        updated=updated,
        category_id=body.category_id,
        category_name=category_name,
        tag_names=tag_names,
    )


@router.post("/transactions/similar-count", response_model=SimilarCountResult)
def similar_count(
    body: SimilarCountRequest,
    db: Session = Depends(get_db),
) -> SimilarCountResult:
    return SimilarCountResult(
        count=rules_service.count_similar_uncategorized(
            db, source_external_id=body.transaction_id
        )
    )


@router.post("/transactions/apply-similar", response_model=ApplySimilarResult)
def apply_similar(
    body: ApplySimilarRequest,
    db: Session = Depends(get_db),
) -> ApplySimilarResult:
    result = rules_service.apply_to_similar(db, source_external_id=body.transaction_id)
    return ApplySimilarResult(
        updated=result.updated,
        category_id=result.category_id,
        tag_names=result.tag_names,
    )


@router.post(
    "/transactions/classify/suggest",
    response_model=ClassificationSuggestionOut | None,
)
def suggest_classification(
    body: ClassificationSuggestRequest,
    db: Session = Depends(get_db),
) -> ClassificationSuggestionOut | None:
    hit = rules_service.suggest_classification(db, external_ids=body.transaction_ids)
    if hit is None:
        return None
    return ClassificationSuggestionOut(
        payee_id=hit.payee_id,
        payee_name=hit.payee_name,
        category_id=hit.category_id,
        category_name=hit.category_name,
        tag_names=list(hit.tag_names),
        source=hit.source,
    )


@router.post("/transactions/classify/apply", response_model=ClassificationApplyResult)
def apply_classification(
    body: ClassificationApplyRequest,
    db: Session = Depends(get_db),
) -> ClassificationApplyResult:
    tag_names = [t.strip() for t in body.tag_names if t and t.strip()]
    updated = rules_service.apply_classification_suggestion(
        db,
        external_ids=body.transaction_ids,
        category_id=body.category_id,
        tag_names=tag_names,
    )
    if updated == 0:
        raise HTTPException(status_code=404, detail="Category or transactions not found")
    return ClassificationApplyResult(
        updated=updated,
        category_id=body.category_id,
        category_name=txn_service.category_label_for_id(db, body.category_id),
        tag_names=tag_names,
    )


def _split_bundle_out(bundle: split_service.SplitBundle) -> SplitBundleOut:
    return SplitBundleOut(
        transaction_id=bundle.transaction_id,
        amount=bundle.amount,
        lines=[
            SplitLineOut(
                id=line.id or 0,
                external_id=line.external_id or 0,
                category_id=line.category_id,
                category_name=line.category_name,
                split_amount=line.split_amount,
            )
            for line in bundle.lines
        ],
    )


@router.get("/transactions/{transaction_id}/splits", response_model=SplitBundleOut)
def get_splits(
    transaction_id: int,
    db: Session = Depends(get_db),
) -> SplitBundleOut:
    bundle = split_service.get_splits(db, transaction_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return _split_bundle_out(bundle)


@router.put("/transactions/{transaction_id}/splits", response_model=SplitBundleOut)
def put_splits(
    transaction_id: int,
    body: SplitReplaceRequest,
    db: Session = Depends(get_db),
) -> SplitBundleOut:
    try:
        bundle = split_service.replace_splits(
            db,
            external_id=transaction_id,
            lines=[line.model_dump() for line in body.lines],
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SplitBalanceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _split_bundle_out(bundle)


@router.delete("/transactions/{transaction_id}/splits")
def delete_splits(
    transaction_id: int,
    db: Session = Depends(get_db),
) -> dict[str, int]:
    ok = split_service.clear_splits(db, external_id=transaction_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"cleared": 1}


def _rule_row_out(row: rules_service.PayeeRuleListRow) -> RuleRowOut:
    return RuleRowOut(
        payee_id=row.payee_id,
        payee_name=row.payee_name,
        needs_count=row.needs_count,
        has_rule=row.has_rule,
        category_id=row.category_id,
        category_name=row.category_name,
        tag_names=list(row.tag_names),
        aliases=list(row.aliases),
        source=row.source,
        group_key=row.group_key,
        created_at=row.created_at,
        mapped_samples=list(row.mapped_samples),
        mapped_count=row.mapped_count,
        candidate_samples=list(row.candidate_samples),
        candidate_count=row.candidate_count,
        candidate_distinct_count=row.candidate_distinct_count,
        candidate_group_keys=list(row.candidate_group_keys),
        recommendation_source=row.recommendation_source,
        is_clean_payee=row.is_clean_payee,
    )


def _rule_page_out(page: rules_service.PayeeRulePage) -> RuleListOut:
    return RuleListOut(
        items=[_rule_row_out(r) for r in page.items],
        total=page.total,
        page=page.page,
        page_size=page.page_size,
        total_pages=page.total_pages,
        needs_rows_covered=page.needs_rows_covered,
        rules_total=page.rules_total,
        missing_rule_count=page.missing_rule_count,
    )


@router.get("/rules/payees", response_model=RuleListOut)
def list_rule_payees(
    db: Session = Depends(get_db),
    view: str = Query(default="payees"),
    q: str = Query(default=""),
    min_count: int = Query(default=1, ge=1),
    category_id: int | None = Query(default=None),
    still_in_needs: str = Query(default="any"),
    sort: str = Query(default="name"),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=txn_service.PAGE_SIZE),
) -> RuleListOut:
    if view == "manage":
        result = rules_service.list_all_rules(
            db,
            q=q or None,
            category_id=category_id,
            still_in_needs=still_in_needs,
            sort=sort if sort in {"name", "needs"} else "name",
            page=page,
            page_size=page_size,
        )
    else:
        result = rules_service.list_needs_payee_rows(
            db,
            q=q or None,
            min_count=min_count,
            start_date=start,
            end_date=end,
            page=page,
            page_size=page_size,
        )
    return _rule_page_out(result)


@router.put("/rules/{payee_id}", response_model=UpsertRuleResult)
def upsert_payee_rule(
    payee_id: int,
    body: UpsertRuleRequest,
    db: Session = Depends(get_db),
) -> UpsertRuleResult:
    from app.models import Payee

    payee = db.get(Payee, payee_id)
    if payee is None:
        raise HTTPException(status_code=404, detail="Payee not found")
    try:
        bundle = rules_service.upsert_rule_from_names(
            db,
            payee_id=payee_id,
            spending_category_id=body.category_id,
            tag_names=body.tag_names,
            commit=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    applied = 0
    if body.apply:
        applied = rules_service.apply_rule_to_needs(db, payee_id, commit=False)
    db.commit()
    return UpsertRuleResult(
        payee_id=payee_id,
        payee_name=payee.canonical_name,
        category_id=bundle.spending_category_id,
        category_name=txn_service.category_label_for_id(db, bundle.spending_category_id),
        tag_names=list(bundle.tag_names),
        applied=applied,
    )


@router.post("/rules", response_model=UpsertRuleResult)
def create_payee_rule(
    body: CreateRuleRequest,
    db: Session = Depends(get_db),
) -> UpsertRuleResult:
    try:
        payee, bundle, applied = rules_service.create_payee_and_rule(
            db,
            payee_name=body.payee_name,
            spending_category_id=body.category_id,
            tag_names=body.tag_names,
            group_key=body.group_key,
            apply=body.apply,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return UpsertRuleResult(
        payee_id=payee.id,
        payee_name=payee.canonical_name,
        category_id=bundle.spending_category_id,
        category_name=txn_service.category_label_for_id(db, bundle.spending_category_id),
        tag_names=list(bundle.tag_names),
        applied=applied,
    )


@router.post("/rules/{payee_id}/apply", response_model=ApplyRuleResult)
def apply_payee_rule(
    payee_id: int,
    db: Session = Depends(get_db),
) -> ApplyRuleResult:
    if rules_service.get_rule_for_payee(db, payee_id) is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    updated = rules_service.apply_rule_to_needs(db, payee_id)
    return ApplyRuleResult(updated=updated)


@router.post("/rules/{payee_id}/link-candidates", response_model=LinkCandidatesResult)
def link_payee_candidates(
    payee_id: int,
    body: LinkCandidatesRequest,
    db: Session = Depends(get_db),
) -> LinkCandidatesResult:
    try:
        payee, linked, applied = rules_service.link_candidate_groups(
            db,
            payee_id=payee_id,
            group_keys=body.group_keys,
            apply=body.apply,
            start_date=body.start,
            end_date=body.end,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return LinkCandidatesResult(
        payee_id=payee.id,
        payee_name=payee.canonical_name,
        linked=linked,
        applied=applied,
    )


@router.post("/rules/link-candidates", response_model=LinkCandidatesResult)
def link_candidates_by_name(
    body: LinkCandidatesRequest,
    db: Session = Depends(get_db),
) -> LinkCandidatesResult:
    if not (body.payee_name or "").strip():
        raise HTTPException(status_code=400, detail="payee_name is required")
    try:
        payee, linked, applied = rules_service.link_candidate_groups(
            db,
            payee_name=body.payee_name,
            group_keys=body.group_keys,
            apply=body.apply,
            start_date=body.start,
            end_date=body.end,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return LinkCandidatesResult(
        payee_id=payee.id,
        payee_name=payee.canonical_name,
        linked=linked,
        applied=applied,
    )


@router.post("/rules/apply-selected", response_model=ApplyRuleResult)
def apply_selected_rules(
    body: ApplySelectedRequest,
    db: Session = Depends(get_db),
) -> ApplyRuleResult:
    updated = rules_service.apply_rules_to_needs_selected(db, body.payee_ids)
    return ApplyRuleResult(updated=updated)


def _anti_alias_list_out(entries: list[dict]) -> AntiAliasListOut:
    return AntiAliasListOut(
        items=[
            AntiAliasEntryOut(
                key=e["key"],
                bank_text=e.get("bank_text"),
                source_external_id=e.get("source_external_id"),
            )
            for e in entries
        ]
    )


# Static /rules/... paths must be registered before /rules/{payee_id} so DELETE
# "anti-aliases" / "ignored" are not captured as payee_id.
@router.get("/rules/ignored", response_model=IgnoredListOut)
def list_ignored_recommendations(db: Session = Depends(get_db)) -> IgnoredListOut:
    return IgnoredListOut(names=rules_service.list_ignored_recommendation_names(db))


@router.post("/rules/ignored", response_model=IgnoredListOut)
def ignore_recommendation(
    body: IgnoreRequest,
    db: Session = Depends(get_db),
) -> IgnoredListOut:
    try:
        names = rules_service.ignore_recommendation(db, body.payee_name, commit=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return IgnoredListOut(names=names)


@router.delete("/rules/ignored", response_model=IgnoredListOut)
def unignore_recommendation(
    payee_name: str = Query(min_length=1),
    db: Session = Depends(get_db),
) -> IgnoredListOut:
    try:
        names = rules_service.unignore_recommendation(db, payee_name, commit=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return IgnoredListOut(names=names)


@router.get("/rules/anti-aliases", response_model=AntiAliasListOut)
def list_anti_aliases(db: Session = Depends(get_db)) -> AntiAliasListOut:
    return _anti_alias_list_out(rules_service.list_anti_alias_entries(db))


@router.post("/rules/anti-aliases", response_model=AntiAliasListOut)
def add_anti_alias(
    body: AntiAliasRequest,
    db: Session = Depends(get_db),
) -> AntiAliasListOut:
    try:
        entries = rules_service.add_anti_alias(
            db,
            key=body.key,
            bank_text=body.bank_text,
            source_external_id=body.source_external_id,
            commit=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _anti_alias_list_out(entries)


@router.delete("/rules/anti-aliases", response_model=AntiAliasListOut)
def remove_anti_alias(
    db: Session = Depends(get_db),
    key: str | None = Query(default=None),
    bank_text: str | None = Query(default=None),
) -> AntiAliasListOut:
    try:
        entries = rules_service.remove_anti_alias(
            db,
            key=key,
            bank_text=bank_text,
            commit=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _anti_alias_list_out(entries)


@router.delete("/rules/{payee_id}", response_model=ApplyRuleResult)
def delete_payee_rule(
    payee_id: int,
    db: Session = Depends(get_db),
) -> ApplyRuleResult:
    ok = rules_service.delete_rule(db, payee_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Rule not found")
    return ApplyRuleResult(updated=1)


def _matches_out_from_lines(
    *,
    kind: str,
    payee_id: int | None,
    payee_name: str,
    lines: list,
    txn_count: int,
    group_keys: list[str] | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> MatchesOut:
    rows = [
        MatchRowOut(
            date=line.date,
            amount=line.amount,
            bank_text=line.bank_text,
            anti_alias_key=getattr(line, "anti_alias_key", "") or "",
            excluded=bool(getattr(line, "excluded", False)),
            source_external_id=getattr(line, "source_external_id", None),
        )
        for line in lines
    ]
    items = [line.as_pipe_line() for line in lines]
    shown_end = offset + len(rows)
    return MatchesOut(
        kind=kind,
        payee_id=payee_id,
        payee_name=payee_name,
        count=txn_count,
        txn_count=txn_count,
        shown=shown_end if offset else len(rows),
        offset=offset,
        limit=limit,
        has_more=shown_end < txn_count,
        excluded_count=sum(1 for r in rows if r.excluded),
        popover_max=rules_service.MATCHES_POPOVER_MAX,
        items=items,
        rows=rows,
        group_keys=list(group_keys or []),
    )


def _resolve_matches(
    db: Session,
    *,
    kind: str,
    payee_id: int | None,
    payee_name: str | None,
    group_keys: list[str] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> MatchesOut:
    name = (payee_name or "").strip()
    if payee_id is not None and not name:
        from app.models import Payee

        payee = db.get(Payee, payee_id)
        if payee is None:
            raise HTTPException(status_code=404, detail="Payee not found")
        name = payee.canonical_name
    if not name and payee_id is None and not group_keys:
        raise HTTPException(status_code=400, detail="payee_id, payee_name, or group_keys required")

    if kind == "mapped":
        if payee_id is None:
            raise HTTPException(status_code=400, detail="payee_id required for mapped matches")
        lines, txn_count = rules_service.list_mapped_txn_match_lines(
            db,
            payee_id,
            start_date=start_date,
            end_date=end_date,
            offset=offset,
            limit=limit,
        )
        return _matches_out_from_lines(
            kind="mapped",
            payee_id=payee_id,
            payee_name=name or f"Payee {payee_id}",
            lines=lines,
            txn_count=txn_count,
            offset=offset,
            limit=limit,
        )

    if kind == "needs":
        lines, txn_count = rules_service.list_needs_txn_match_lines(
            db,
            payee_id=payee_id,
            group_keys=group_keys,
            start_date=start_date,
            end_date=end_date,
            offset=offset,
            limit=limit,
        )
        return _matches_out_from_lines(
            kind="needs",
            payee_id=payee_id,
            payee_name=name or "Needs",
            lines=lines,
            txn_count=txn_count,
            group_keys=list(group_keys or []),
            offset=offset,
            limit=limit,
        )

    # candidates → transaction lines for the row's group keys (or suggested name)
    keys = list(group_keys or [])
    if not keys:
        _texts, keys, _txn_count = rules_service.list_candidate_matches_for_payee(
            db,
            payee_id=payee_id,
            payee_name=name or None,
            start_date=start_date,
            end_date=end_date,
        )
    lines, txn_count = rules_service.list_needs_txn_match_lines(
        db,
        group_keys=keys or None,
        start_date=start_date,
        end_date=end_date,
        offset=offset,
        limit=limit,
    )
    return _matches_out_from_lines(
        kind="candidates",
        payee_id=payee_id,
        payee_name=name or "Matches",
        lines=lines,
        txn_count=txn_count,
        group_keys=keys,
        offset=offset,
        limit=limit,
    )


@router.get("/rules/matches", response_model=MatchesOut)
def get_rule_matches(
    db: Session = Depends(get_db),
    kind: str = Query(default="candidates"),
    payee_id: int | None = Query(default=None),
    payee_name: str | None = Query(default=None),
    group_keys: str | None = Query(default=None),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int | None = Query(default=None, ge=1, le=500),
) -> MatchesOut:
    kind_norm = kind if kind in {"candidates", "mapped", "needs"} else "candidates"
    keys = [k for k in (group_keys or "").split("|") if k.strip()]
    page_limit = limit if limit is not None else rules_service.MATCHES_POPOVER_MAX
    return _resolve_matches(
        db,
        kind=kind_norm,
        payee_id=payee_id,
        payee_name=payee_name,
        group_keys=keys or None,
        start_date=start,
        end_date=end,
        offset=offset,
        limit=page_limit,
    )


@router.get("/rules/matches.csv")
def download_rule_matches_csv(
    db: Session = Depends(get_db),
    kind: str = Query(default="candidates"),
    payee_id: int | None = Query(default=None),
    payee_name: str | None = Query(default=None),
    group_keys: str | None = Query(default=None),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
) -> StreamingResponse:
    kind_norm = kind if kind in {"candidates", "mapped", "needs"} else "candidates"
    keys = [k for k in (group_keys or "").split("|") if k.strip()]
    data = _resolve_matches(
        db,
        kind=kind_norm,
        payee_id=payee_id,
        payee_name=payee_name,
        group_keys=keys or None,
        start_date=start,
        end_date=end,
        limit=None,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["payee_name", "kind", "date", "amount", "bank_text"])
    for row in data.rows:
        writer.writerow([data.payee_name, data.kind, row.date, row.amount, row.bank_text])
    buf.seek(0)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in data.payee_name)[:40]
    filename = f"rules_{kind_norm}_{safe or 'payee'}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


