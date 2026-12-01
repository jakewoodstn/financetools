from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class TransactionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    transaction_id: int = Field(validation_alias="transaction_id")
    transaction_date: date | None
    accounting_date: date | None
    description: str | None
    category_id: int | None
    category_name: str | None = None
    amount: Decimal | None
    bank_orig_description: str | None
    orig_description: str | None = None
    account_id: int
    account_name: str | None = None
    category_status: int
    tags: str | None = None
    tag_count: int | None = None
    is_split: bool = False


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    category_id: int
    category_name: str
    group_id: int


class TagOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tag_id: int
    tag: str


class TagAttachRequest(BaseModel):
    transaction_ids: list[int] = Field(min_length=1)
    tag: str = Field(min_length=1)


class TagAttachResult(BaseModel):
    updated: int
    tag_id: int
    tag: str


class SplitLineIn(BaseModel):
    id: int | None = None
    category_id: int
    split_amount: Decimal


class SplitLineOut(BaseModel):
    id: int
    external_id: int
    category_id: int
    category_name: str | None = None
    split_amount: Decimal


class SplitBundleOut(BaseModel):
    transaction_id: int
    amount: Decimal
    lines: list[SplitLineOut]


class SplitReplaceRequest(BaseModel):
    lines: list[SplitLineIn] = Field(min_length=2)


class AssignCategoryRequest(BaseModel):
    transaction_ids: list[int] = Field(min_length=1)
    category_id: int


class AssignCategoryResult(BaseModel):
    updated: int
    category_id: int
    category_name: str | None = None


class ApproveCategoryRequest(BaseModel):
    transaction_ids: list[int] = Field(min_length=1)


class ApproveCategoryResult(BaseModel):
    updated: int


class AssignAndApproveRequest(BaseModel):
    transaction_ids: list[int] = Field(min_length=1)
    category_id: int | None = None
    tag_names: list[str] = Field(default_factory=list)


class AssignAndApproveResult(BaseModel):
    updated: int
    category_id: int | None = None
    category_name: str | None = None
    tag_names: list[str] = Field(default_factory=list)


class SimilarCountRequest(BaseModel):
    transaction_id: int


class SimilarCountResult(BaseModel):
    count: int


class ApplySimilarRequest(BaseModel):
    transaction_id: int


class ApplySimilarResult(BaseModel):
    updated: int
    category_id: int | None = None
    tag_names: list[str] = Field(default_factory=list)


class ClassificationSuggestRequest(BaseModel):
    transaction_ids: list[int] = Field(min_length=1)


class ClassificationSuggestionOut(BaseModel):
    payee_id: int
    payee_name: str
    category_id: int
    category_name: str
    tag_names: list[str] = Field(default_factory=list)
    source: str


class ClassificationApplyRequest(BaseModel):
    transaction_ids: list[int] = Field(min_length=1)
    category_id: int
    tag_names: list[str] = Field(default_factory=list)


class ClassificationApplyResult(BaseModel):
    updated: int
    category_id: int
    category_name: str | None = None
    tag_names: list[str] = Field(default_factory=list)
