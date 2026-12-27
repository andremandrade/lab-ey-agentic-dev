"""HTTP request and response schemas. Money is always a JSON string, in and out."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from tax_filing.contracts.domain import (
    JobStatus,
    Jurisdiction,
    PositiveMoney,
    Transaction,
    TransactionFailure,
    TransactionId,
    TransactionStatus,
)

BATCHES_PATH = "/v1/filing-batches"
CLIENT_ID_HEADER = "X-Client-Id"
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
IDEMPOTENCY_REPLAYED_HEADER = "Idempotency-Replayed"

MAX_BATCH_SIZE = 10_000
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 1_000


def _require_string(value: Any) -> Any:  # noqa: ANN401 - raw, unvalidated JSON
    if not isinstance(value, (str, Decimal)):
        raise ValueError('amount must be a decimal string, e.g. "10.50"')
    return value


class _Schema(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TransactionIn(_Schema):
    transaction_id: TransactionId
    jurisdiction: Jurisdiction
    amount: Annotated[PositiveMoney, BeforeValidator(_require_string)] = Field(examples=["1250.00"])

    def to_domain(self) -> Transaction:
        return Transaction(
            transaction_id=self.transaction_id, jurisdiction=self.jurisdiction, amount=self.amount
        )


class SubmitBatchRequest(_Schema):
    transactions: list[TransactionIn] = Field(min_length=1, max_length=MAX_BATCH_SIZE)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for tx in self.transactions:
            (duplicates if tx.transaction_id in seen else seen).add(tx.transaction_id)
        if duplicates:
            raise ValueError(f"duplicate transaction_id in batch: {sorted(duplicates)[:10]}")
        return self


class SubmitBatchResponse(_Schema):
    job_id: str
    status: JobStatus
    total_transactions: int
    created_at: datetime
    status_url: str


class Progress(_Schema):
    total: int
    pending: int
    succeeded: int
    failed: int


class Totals(_Schema):
    """Running figures while the job is in progress; final once its status is terminal."""

    submitted_amount: Decimal = Field(description="Sum of all submitted amounts.")
    filed_amount: Decimal = Field(description="Sum of the amounts of succeeded transactions.")
    tax_amount: Decimal = Field(description="Sum of the tax of succeeded transactions.")


class TransactionOut(_Schema):
    transaction_id: str
    jurisdiction: str
    amount: Decimal
    status: TransactionStatus
    attempts: int
    tax_amount: Decimal | None = None
    partner_reference: str | None = None
    filed_at: datetime | None = None
    error: TransactionFailure | None = None


class TransactionPage(_Schema):
    items: list[TransactionOut]
    total: int = Field(description="Transactions matching the filter, across all pages.")
    limit: int
    offset: int


class BatchStatusResponse(_Schema):
    job_id: str
    status: JobStatus
    created_at: datetime
    completed_at: datetime | None
    progress: Progress
    totals: Totals
    transactions: TransactionPage


class ErrorResponse(_Schema):
    """Body of 400, 404, 409 and 503. 422 uses FastAPI's standard validation body."""

    code: str
    message: str
