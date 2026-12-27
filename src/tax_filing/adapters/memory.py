"""In-memory `JobRepository` and `FilingLedger`.

No method suspends while touching state, so each one is atomic under asyncio.
"""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime

from tax_filing.contracts.domain import (
    FiledTransaction,
    FilingJob,
    JobStatus,
    NewFilingJob,
    TransactionOutcome,
)
from tax_filing.keyed_locks import KeyedLocks


@dataclass(slots=True)
class _JobRecord:
    """Mutable state of one job. Snapshots cost O(n), so they are only taken for reads."""

    job: NewFilingJob
    transaction_ids: frozenset[str]
    status: JobStatus = JobStatus.QUEUED
    outcomes: dict[str, TransactionOutcome] = field(default_factory=dict)
    succeeded: int = 0
    completed_at: datetime | None = None

    def snapshot(self) -> FilingJob:
        return FilingJob(
            job_id=self.job.job_id,
            client_id=self.job.client_id,
            idempotency_key=self.job.idempotency_key,
            fingerprint=self.job.fingerprint,
            transactions=self.job.transactions,
            created_at=self.job.created_at,
            status=self.status,
            outcomes=dict(self.outcomes),
            completed_at=self.completed_at,
        )

    def add(self, outcome: TransactionOutcome) -> None:
        if outcome.transaction_id not in self.transaction_ids:
            raise ValueError(f"transaction {outcome.transaction_id!r} is not part of this job")
        if outcome.transaction_id in self.outcomes:
            return
        self.outcomes[outcome.transaction_id] = outcome
        self.succeeded += outcome.receipt is not None
        if len(self.outcomes) == len(self.transaction_ids):
            self.status = self._terminal_status()
            self.completed_at = datetime.now(UTC)

    def _terminal_status(self) -> JobStatus:
        if self.succeeded == len(self.transaction_ids):
            return JobStatus.COMPLETED
        return JobStatus.COMPLETED_WITH_ERRORS if self.succeeded else JobStatus.FAILED


class InMemoryJobRepository:
    def __init__(self) -> None:
        self._records: dict[str, _JobRecord] = {}
        self._by_key: dict[tuple[str, str], _JobRecord] = {}

    async def create_if_absent(self, job: NewFilingJob) -> tuple[FilingJob, bool]:
        key = (job.client_id, job.idempotency_key)
        existing = self._by_key.get(key)
        if existing is not None:
            return existing.snapshot(), False
        record = _JobRecord(job, frozenset(tx.transaction_id for tx in job.transactions))
        self._records[job.job_id] = self._by_key[key] = record
        return record.snapshot(), True

    async def get(self, job_id: str) -> FilingJob | None:
        record = self._records.get(job_id)
        return record.snapshot() if record else None

    async def find_by_idempotency_key(
        self, client_id: str, idempotency_key: str
    ) -> FilingJob | None:
        record = self._by_key.get((client_id, idempotency_key))
        return record.snapshot() if record else None

    async def mark_processing(self, job_id: str) -> None:
        record = self._records[job_id]
        if not record.status.is_terminal:
            record.status = JobStatus.PROCESSING

    async def record_outcome(self, job_id: str, outcome: TransactionOutcome) -> None:
        self._records[job_id].add(outcome)

    async def list_incomplete(self) -> Sequence[FilingJob]:
        incomplete = [r for r in self._records.values() if not r.status.is_terminal]
        incomplete.sort(key=lambda r: r.job.created_at)
        return [r.snapshot() for r in incomplete]


class InMemoryFilingLedger:
    def __init__(self) -> None:
        self._filed: dict[tuple[str, str], FiledTransaction] = {}
        self._locks: KeyedLocks[tuple[str, str]] = KeyedLocks()

    def exclusive(self, client_id: str, transaction_id: str) -> AbstractAsyncContextManager[None]:
        return self._locks.hold((client_id, transaction_id))

    async def get(self, client_id: str, transaction_id: str) -> FiledTransaction | None:
        return self._filed.get((client_id, transaction_id))

    async def record(self, filed: FiledTransaction) -> None:
        self._filed[filed.client_id, filed.transaction.transaction_id] = filed
