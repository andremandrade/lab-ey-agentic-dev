"""Domain models. All immutable; all money is `Decimal` with exactly two decimal places."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def _to_cents(value: Decimal) -> Decimal:
    return value.quantize(CENT)


# More than two decimal places is an error, never a silent rounding.
PositiveMoney = Annotated[
    Decimal, Field(gt=0, max_digits=18, decimal_places=2), AfterValidator(_to_cents)
]
NonNegativeMoney = Annotated[
    Decimal, Field(ge=0, max_digits=18, decimal_places=2), AfterValidator(_to_cents)
]
TransactionId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Jurisdiction = Annotated[
    str,
    Field(
        pattern=r"^[A-Z]{2}(-[A-Z0-9]{1,3})?$",
        description="ISO 3166-1 alpha-2 country or ISO 3166-2 subdivision, e.g. `DE`, `US-CA`.",
        examples=["US-CA"],
    ),
]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class JobStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"  # every transaction succeeded
    COMPLETED_WITH_ERRORS = "completed_with_errors"  # some succeeded, some failed
    FAILED = "failed"  # every transaction failed

    @property
    def is_terminal(self) -> bool:
        return self not in (JobStatus.QUEUED, JobStatus.PROCESSING)


class TransactionStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class FailureCode(StrEnum):
    PARTNER_REJECTED = "partner_rejected"
    PARTNER_UNAVAILABLE = "partner_unavailable"
    PARTNER_TIMEOUT = "partner_timeout"
    PARTNER_THROTTLED = "partner_throttled"
    TRANSACTION_CONFLICT = "transaction_conflict"
    INTERNAL_ERROR = "internal_error"


class Transaction(_Frozen):
    transaction_id: TransactionId
    jurisdiction: Jurisdiction
    amount: PositiveMoney


class FilingReceipt(_Frozen):
    """Proof that the partner calculated and filed the tax for one transaction."""

    partner_reference: str = Field(min_length=1)
    tax_amount: NonNegativeMoney
    filed_at: datetime


class TransactionFailure(_Frozen):
    code: FailureCode
    message: str
    partner_code: str | None = Field(
        default=None, description="Partner's own reason code, only for `partner_rejected`."
    )
    retryable: bool = Field(
        description="True if resubmitting the same transaction unchanged may succeed."
    )


class TransactionOutcome(_Frozen):
    """Final outcome of one transaction: exactly one of `receipt` / `failure`."""

    transaction_id: TransactionId
    attempts: int = Field(ge=0, description="Partner calls made by this job for this transaction.")
    receipt: FilingReceipt | None = None
    failure: TransactionFailure | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.receipt is None) == (self.failure is None):
            raise ValueError("exactly one of receipt or failure must be set")
        return self


class NewFilingJob(_Frozen):
    """An accepted submission, before it is stored."""

    job_id: str
    client_id: str
    idempotency_key: str
    fingerprint: str
    transactions: tuple[Transaction, ...]
    created_at: datetime


class FilingJob(NewFilingJob):
    """Point-in-time snapshot of a stored job."""

    status: JobStatus
    outcomes: Mapping[str, TransactionOutcome] = Field(
        description="Final outcomes by transaction_id; a transaction not present is pending."
    )
    completed_at: datetime | None = None


class FiledTransaction(_Frozen):
    """Ledger entry: a transaction the partner has filed, and what exactly was filed."""

    client_id: str
    transaction: Transaction
    receipt: FilingReceipt
