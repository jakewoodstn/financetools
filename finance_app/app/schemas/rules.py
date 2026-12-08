from datetime import date

from pydantic import BaseModel, Field


class RuleRowOut(BaseModel):
    payee_id: int | None = None
    payee_name: str
    needs_count: int = 0
    has_rule: bool = False
    category_id: int | None = None
    category_name: str | None = None
    tag_names: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    source: str | None = None
    group_key: str
    created_at: str | None = None
    mapped_samples: list[str] = Field(default_factory=list)
    mapped_count: int = 0
    candidate_samples: list[str] = Field(default_factory=list)
    candidate_count: int = 0
    candidate_distinct_count: int = 0
    candidate_group_keys: list[str] = Field(default_factory=list)
    recommendation_source: str | None = None
    is_clean_payee: bool = False


class RuleListOut(BaseModel):
    items: list[RuleRowOut]
    total: int
    page: int
    page_size: int
    total_pages: int
    needs_rows_covered: int = 0
    rules_total: int = 0
    missing_rule_count: int = 0


class UpsertRuleRequest(BaseModel):
    category_id: int
    tag_names: list[str] = Field(default_factory=list)
    apply: bool = False


class UpsertRuleResult(BaseModel):
    payee_id: int
    payee_name: str
    category_id: int
    category_name: str | None = None
    tag_names: list[str] = Field(default_factory=list)
    applied: int = 0


class CreateRuleRequest(BaseModel):
    payee_name: str = Field(min_length=1)
    category_id: int
    tag_names: list[str] = Field(default_factory=list)
    group_key: str | None = None
    apply: bool = False


class ApplyRuleResult(BaseModel):
    updated: int


class ApplySelectedRequest(BaseModel):
    payee_ids: list[int] = Field(min_length=1)


class LinkCandidatesRequest(BaseModel):
    group_keys: list[str] = Field(min_length=1)
    payee_name: str | None = None
    apply: bool = False
    start: date | None = None
    end: date | None = None


class LinkCandidatesResult(BaseModel):
    payee_id: int
    payee_name: str
    linked: int
    applied: int = 0


class MatchRowOut(BaseModel):
    date: str = ""
    amount: str = ""
    bank_text: str = ""
    anti_alias_key: str = ""
    excluded: bool = False
    source_external_id: str | None = None


class MatchesOut(BaseModel):
    kind: str
    payee_id: int | None = None
    payee_name: str
    count: int
    txn_count: int = 0
    shown: int = 0
    offset: int = 0
    limit: int | None = None
    has_more: bool = False
    excluded_count: int = 0
    popover_max: int
    items: list[str] = Field(default_factory=list)
    rows: list[MatchRowOut] = Field(default_factory=list)
    group_keys: list[str] = Field(default_factory=list)


class IgnoreRequest(BaseModel):
    payee_name: str = Field(min_length=1)


class IgnoredListOut(BaseModel):
    names: list[str] = Field(default_factory=list)


class AntiAliasRequest(BaseModel):
    key: str | None = None
    bank_text: str | None = None
    source_external_id: str | None = None


class AntiAliasEntryOut(BaseModel):
    key: str
    bank_text: str | None = None
    source_external_id: str | None = None


class AntiAliasListOut(BaseModel):
    items: list[AntiAliasEntryOut] = Field(default_factory=list)
