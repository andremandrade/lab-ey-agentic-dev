"""Ports for external dependencies. Implementations must be safe under asyncio concurrency."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from tax_filing.contracts.domain import (
    FiledTransaction,
    FilingJob,
    FilingReceipt,
    NewFilingJob,
    Transaction,
    TransactionOutcome,
)


class TaxPartnerClient(Protocol):
    async def file(self, *, filing_key: str, transaction: Transaction) -> FilingReceipt:
        """Calculate and file the tax for one transaction. One call is one partner request.

        `filing_key` is the partner-side idempotency key: repeating a key that was already
        filed returns the original receipt without filing again.

        Raises `PartnerRejectedError` (permanent) or `PartnerTransientError` (retryable).
        Timeouts are imposed by the caller, which cancels the call.
        """
        ...


class JobRepository(Protocol):
    async def create_if_absent(self, job: NewFilingJob) -> tuple[FilingJob, bool]:
        """Atomically store `job` as QUEUED unless (client_id, idempotency_key) exists.

        Returns the stored job, new or existing, and whether it was created.
        """
        ...

    async def get(self, job_id: str) -> FilingJob | None: ...

    async def find_by_idempotency_key(
        self, client_id: str, idempotency_key: str
    ) -> FilingJob | None: ...

    async def mark_processing(self, job_id: str) -> None:
        """Move a non-terminal job to PROCESSING. No-op on a terminal job."""
        ...

    async def record_outcome(self, job_id: str, outcome: TransactionOutcome) -> None:
        """Store one final outcome.

        The first outcome for a transaction wins; later ones are ignored. Recording the last
        missing outcome atomically sets the terminal status and `completed_at`.
        """
        ...

    async def list_incomplete(self) -> Sequence[FilingJob]:
        """Non-terminal jobs, oldest first. Used to resume work at startup."""
        ...


class FilingLedger(Protocol):
    """Every filed transaction, across jobs. Guards against double filing."""

    def exclusive(self, client_id: str, transaction_id: str) -> AbstractAsyncContextManager[None]:
        """Serialise work on one client's transaction across all jobs."""
        ...

    async def get(self, client_id: str, transaction_id: str) -> FiledTransaction | None: ...

    async def record(self, filed: FiledTransaction) -> None: ...
