"""Domain objects to HTTP schemas."""

from tax_filing.contracts.api import (
    BATCHES_PATH,
    BatchStatusResponse,
    Progress,
    SubmitBatchResponse,
    Totals,
    TransactionOut,
    TransactionPage,
)
from tax_filing.contracts.domain import (
    ZERO,
    FilingJob,
    Transaction,
    TransactionOutcome,
    TransactionStatus,
)


def status_url(job_id: str) -> str:
    return f"{BATCHES_PATH}/{job_id}"


def submission(job: FilingJob) -> SubmitBatchResponse:
    return SubmitBatchResponse(
        job_id=job.job_id,
        status=job.status,
        total_transactions=len(job.transactions),
        created_at=job.created_at,
        status_url=status_url(job.job_id),
    )


def batch_status(
    job: FilingJob, *, status: TransactionStatus | None, limit: int, offset: int
) -> BatchStatusResponse:
    matching: list[Transaction] = []
    counts = dict.fromkeys(TransactionStatus, 0)
    submitted = filed = tax = ZERO
    for tx in job.transactions:
        outcome = job.outcomes.get(tx.transaction_id)
        tx_status = _status(outcome)
        counts[tx_status] += 1
        submitted += tx.amount
        if outcome is not None and outcome.receipt is not None:
            filed += tx.amount
            tax += outcome.receipt.tax_amount
        if status is None or tx_status is status:
            matching.append(tx)
    return BatchStatusResponse(
        job_id=job.job_id,
        status=job.status,
        created_at=job.created_at,
        completed_at=job.completed_at,
        progress=Progress(
            total=len(job.transactions),
            pending=counts[TransactionStatus.PENDING],
            succeeded=counts[TransactionStatus.SUCCEEDED],
            failed=counts[TransactionStatus.FAILED],
        ),
        totals=Totals(submitted_amount=submitted, filed_amount=filed, tax_amount=tax),
        transactions=TransactionPage(
            items=[
                _transaction(tx, job.outcomes.get(tx.transaction_id))
                for tx in matching[offset : offset + limit]
            ],
            total=len(matching),
            limit=limit,
            offset=offset,
        ),
    )


def _status(outcome: TransactionOutcome | None) -> TransactionStatus:
    if outcome is None:
        return TransactionStatus.PENDING
    return TransactionStatus.FAILED if outcome.receipt is None else TransactionStatus.SUCCEEDED


def _transaction(tx: Transaction, outcome: TransactionOutcome | None) -> TransactionOut:
    receipt = outcome.receipt if outcome else None
    return TransactionOut(
        transaction_id=tx.transaction_id,
        jurisdiction=tx.jurisdiction,
        amount=tx.amount,
        status=_status(outcome),
        attempts=outcome.attempts if outcome else 0,
        tax_amount=receipt.tax_amount if receipt else None,
        partner_reference=receipt.partner_reference if receipt else None,
        filed_at=receipt.filed_at if receipt else None,
        error=outcome.failure if outcome else None,
    )
