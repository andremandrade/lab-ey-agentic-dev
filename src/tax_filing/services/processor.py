"""Background processing of accepted jobs."""

import asyncio
import logging
from collections.abc import Iterator

from tax_filing.config import Settings
from tax_filing.contracts.domain import FilingJob, Transaction
from tax_filing.contracts.ports import JobRepository
from tax_filing.services.backlog import Backlog
from tax_filing.services.filer import TransactionFiler

logger = logging.getLogger(__name__)

# Transactions a job works on at once, per partner slot. Above 1, transactions that are backing
# off leave others to use the slots; bounded, a huge job cannot flood the queue for slots.
_WORKERS_PER_SLOT = 4


class JobProcessor:
    def __init__(
        self,
        repository: JobRepository,
        filer: TransactionFiler,
        backlog: Backlog,
        settings: Settings,
    ) -> None:
        self._repository = repository
        self._filer = filer
        self._backlog = backlog
        self._job_slots = asyncio.Semaphore(settings.max_concurrent_jobs)
        self._workers_per_job = settings.partner_max_concurrency * _WORKERS_PER_SLOT
        self._tasks: set[asyncio.Task[None]] = set()
        self._running = False

    async def start(self) -> None:
        """Resume unfinished jobs, then accept new ones."""
        jobs = await self._repository.list_incomplete()
        self._backlog.reset(sum(len(job.transactions) - len(job.outcomes) for job in jobs))
        self._running = True
        for job in jobs:
            self.submit(job)

    async def stop(self) -> None:
        """Cancel all work. Unfinished transactions stay pending in the repository."""
        self._running = False
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def submit(self, job: FilingJob) -> None:
        """Process a stored job. While stopped this does nothing: the next start resumes it."""
        if not self._running:
            return
        task = asyncio.create_task(self._process(job), name=f"filing-job-{job.job_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _process(self, job: FilingJob) -> None:
        async with self._job_slots:
            try:
                await self._repository.mark_processing(job.job_id)
            except Exception:  # only the displayed status is affected
                logger.exception("could not mark job %s as processing", job.job_id)
            pending = [tx for tx in job.transactions if tx.transaction_id not in job.outcomes]
            queue = iter(pending)
            async with asyncio.TaskGroup() as workers:
                for _ in range(min(self._workers_per_job, len(pending))):
                    workers.create_task(self._work(job, queue))

    async def _work(self, job: FilingJob, queue: Iterator[Transaction]) -> None:
        """Take transactions from the queue shared by the job's workers until it is empty."""
        for transaction in queue:
            outcome = await self._filer.file(job.client_id, transaction)
            try:
                await self._repository.record_outcome(job.job_id, outcome)
            except Exception:
                # Still pending in the repository, so it keeps its capacity until a restart
                # resumes it; the ledger and the filing key prevent filing it twice.
                logger.exception(
                    "could not record outcome of %s in job %s",
                    transaction.transaction_id,
                    job.job_id,
                )
            else:
                self._backlog.release()
            if not self._running:  # an adapter swallowed the cancellation
                return
