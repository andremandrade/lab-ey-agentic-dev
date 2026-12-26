"""In-memory `JobRepository` and `FilingLedger`. STUB: owned by the implementation branch."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager

from tax_filing.contracts.domain import (
    FiledTransaction,
    FilingJob,
    NewFilingJob,
    TransactionOutcome,
)


class InMemoryJobRepository:
    async def create_if_absent(self, job: NewFilingJob) -> tuple[FilingJob, bool]:
        raise NotImplementedError

    async def get(self, job_id: str) -> FilingJob | None:
        raise NotImplementedError

    async def find_by_idempotency_key(
        self, client_id: str, idempotency_key: str
    ) -> FilingJob | None:
        raise NotImplementedError

    async def mark_processing(self, job_id: str) -> None:
        raise NotImplementedError

    async def record_outcome(self, job_id: str, outcome: TransactionOutcome) -> None:
        raise NotImplementedError

    async def list_incomplete(self) -> Sequence[FilingJob]:
        raise NotImplementedError


class InMemoryFilingLedger:
    def exclusive(self, client_id: str, transaction_id: str) -> AbstractAsyncContextManager[None]:
        raise NotImplementedError

    async def get(self, client_id: str, transaction_id: str) -> FiledTransaction | None:
        raise NotImplementedError

    async def record(self, filed: FiledTransaction) -> None:
        raise NotImplementedError
