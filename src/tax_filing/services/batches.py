"""Accepting batches and looking them up."""

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import uuid4

from tax_filing.contracts.domain import FilingJob, NewFilingJob, Transaction
from tax_filing.contracts.errors import IdempotencyConflictError
from tax_filing.contracts.ports import JobRepository
from tax_filing.keyed_locks import KeyedLocks
from tax_filing.services.backlog import Backlog
from tax_filing.services.identity import batch_fingerprint, job_idempotency_key
from tax_filing.services.processor import JobProcessor


class JobNotFoundError(Exception):
    """The job does not exist, or belongs to another client."""


class BatchService:
    def __init__(
        self, repository: JobRepository, processor: JobProcessor, backlog: Backlog
    ) -> None:
        self._repository = repository
        self._processor = processor
        self._backlog = backlog
        self._submissions: KeyedLocks[tuple[str, str]] = KeyedLocks()

    async def submit(
        self, client_id: str, transactions: Sequence[Transaction], explicit_key: str | None
    ) -> tuple[FilingJob, bool]:
        """Store and schedule a batch. Returns the job and whether it is a replay."""
        fingerprint = batch_fingerprint(transactions)
        key = job_idempotency_key(explicit_key, fingerprint)
        # One submission per key at a time: otherwise a concurrent duplicate could be refused
        # for capacity taken by its own original.
        async with self._submissions.hold((client_id, key)):
            existing = await self._repository.find_by_idempotency_key(client_id, key)
            if existing is not None:
                return _replay(existing, fingerprint)

            self._backlog.reserve(len(transactions))
            created = False
            try:
                job, created = await self._repository.create_if_absent(
                    NewFilingJob(
                        job_id=uuid4().hex,
                        client_id=client_id,
                        idempotency_key=key,
                        fingerprint=fingerprint,
                        transactions=tuple(transactions),
                        created_at=datetime.now(UTC),
                    )
                )
            finally:
                if not created:
                    self._backlog.release(len(transactions))
            if not created:  # another process sharing the repository was faster
                return _replay(job, fingerprint)
            self._processor.submit(job)
            return job, False

    async def get(self, client_id: str, job_id: str) -> FilingJob:
        job = await self._repository.get(job_id)
        if job is None or job.client_id != client_id:
            raise JobNotFoundError
        return job


def _replay(job: FilingJob, fingerprint: str) -> tuple[FilingJob, bool]:
    if job.fingerprint != fingerprint:
        raise IdempotencyConflictError
    return job, True
