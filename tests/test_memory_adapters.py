"""The in-memory adapters against the port docstrings that H2, P2 and P8 build on."""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tax_filing.adapters.memory import InMemoryFilingLedger, InMemoryJobRepository
from tax_filing.contracts.domain import (
    FailureCode,
    FiledTransaction,
    FilingReceipt,
    JobStatus,
    NewFilingJob,
    Transaction,
    TransactionFailure,
    TransactionOutcome,
)
from tests.fakes import WAIT

NOW = datetime(2026, 1, 1, tzinfo=UTC)
RECEIPT = FilingReceipt(partner_reference="REF-1", tax_amount=Decimal("1.00"), filed_at=NOW)
FAILURE = TransactionFailure(code=FailureCode.PARTNER_REJECTED, message="no", retryable=False)


def new_job(
    job_id: str = "job", client: str = "acme", key: str = "key", ids: Sequence[str] = ("t1", "t2")
) -> NewFilingJob:
    return NewFilingJob(
        job_id=job_id,
        client_id=client,
        idempotency_key=key,
        fingerprint="fingerprint",
        transactions=tuple(
            Transaction(transaction_id=i, jurisdiction="DE", amount=Decimal("10.00")) for i in ids
        ),
        created_at=NOW,
    )


def succeeded(transaction_id: str, attempts: int = 1) -> TransactionOutcome:
    return TransactionOutcome(transaction_id=transaction_id, attempts=attempts, receipt=RECEIPT)


def failed(transaction_id: str) -> TransactionOutcome:
    return TransactionOutcome(transaction_id=transaction_id, attempts=1, failure=FAILURE)


async def test_h2_repository_creates_once_per_client_and_key() -> None:
    """H2: the second job with the same (client_id, idempotency_key) is not stored."""
    repository = InMemoryJobRepository()
    stored, created = await repository.create_if_absent(new_job("one"))
    assert created
    assert stored.job_id == "one"
    assert stored.status is JobStatus.QUEUED
    assert stored.outcomes == {}
    assert stored.completed_at is None

    existing, created = await repository.create_if_absent(new_job("two"))
    assert not created
    assert existing == stored
    assert await repository.get("two") is None

    _, created = await repository.create_if_absent(new_job("three", client="globex"))
    assert created


async def test_h2_repository_create_is_atomic() -> None:
    """H2: concurrent creations agree on one job."""
    repository = InMemoryJobRepository()
    results = await asyncio.gather(
        *(repository.create_if_absent(new_job(f"job-{i}")) for i in range(10))
    )
    assert sum(created for _, created in results) == 1
    assert len({job.job_id for job, _ in results}) == 1


async def test_repository_lookups() -> None:
    """H2, H4: by id, and by key within one client."""
    repository = InMemoryJobRepository()
    job, _ = await repository.create_if_absent(new_job())
    assert await repository.get("job") == job
    assert await repository.get("nope") is None
    assert await repository.find_by_idempotency_key("acme", "key") == job
    assert await repository.find_by_idempotency_key("globex", "key") is None
    assert await repository.find_by_idempotency_key("acme", "other") is None


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        ([succeeded("t1"), succeeded("t2")], JobStatus.COMPLETED),
        ([succeeded("t1"), failed("t2")], JobStatus.COMPLETED_WITH_ERRORS),
        ([failed("t1"), failed("t2")], JobStatus.FAILED),
    ],
)
async def test_p1_repository_sets_the_terminal_status(
    outcomes: list[TransactionOutcome], expected: JobStatus
) -> None:
    """P1: the last missing outcome finishes the job; mark_processing cannot reopen it."""
    repository = InMemoryJobRepository()
    await repository.create_if_absent(new_job())
    await repository.mark_processing("job")
    await repository.record_outcome("job", outcomes[0])

    running = await repository.get("job")
    assert running is not None
    assert running.status is JobStatus.PROCESSING
    assert running.completed_at is None

    await repository.record_outcome("job", outcomes[1])
    await repository.mark_processing("job")
    done = await repository.get("job")
    assert done is not None
    assert done.status is expected
    assert done.completed_at is not None
    assert done.outcomes == {o.transaction_id: o for o in outcomes}
    # Snapshots are point-in-time: the earlier one did not change underneath its holder.
    assert list(running.outcomes) == ["t1"]


async def test_p2_repository_first_outcome_wins() -> None:
    """P2: a repeated outcome neither replaces the first nor finishes the job."""
    repository = InMemoryJobRepository()
    await repository.create_if_absent(new_job())
    await repository.record_outcome("job", succeeded("t1"))
    await repository.record_outcome("job", failed("t1"))

    job = await repository.get("job")
    assert job is not None
    assert job.outcomes == {"t1": succeeded("t1")}
    assert not job.status.is_terminal


async def test_p8_repository_lists_incomplete_jobs_oldest_first() -> None:
    """P8: queued and processing jobs, not finished ones."""
    repository = InMemoryJobRepository()
    for i, name in enumerate(["a", "b", "c"]):
        job = new_job(name, key=name, ids=["t1"])
        await repository.create_if_absent(
            job.model_copy(update={"created_at": NOW + timedelta(seconds=i)})
        )
    await repository.mark_processing("a")
    await repository.record_outcome("b", succeeded("t1"))

    assert [job.job_id for job in await repository.list_incomplete()] == ["a", "c"]


async def test_p2_ledger_entries_are_scoped_to_client_and_transaction() -> None:
    """P2: no mix-up between clients, or between pairs that concatenate to the same text."""
    ledger = InMemoryFilingLedger()
    transaction = Transaction(transaction_id="b:c", jurisdiction="DE", amount=Decimal("1.00"))
    filed = FiledTransaction(client_id="a", transaction=transaction, receipt=RECEIPT)
    assert await ledger.get("a", "b:c") is None

    await ledger.record(filed)

    assert await ledger.get("a", "b:c") == filed
    assert await ledger.get("a:b", "c") is None
    assert await ledger.get("other", "b:c") is None


async def test_p2_ledger_exclusive_serialises_one_transaction_only() -> None:
    """P2: same pair waits; another client or transaction does not; an exception releases."""
    ledger = InMemoryFilingLedger()
    entered = asyncio.Event()

    async def enter() -> None:
        async with ledger.exclusive("acme", "t1"):
            entered.set()

    async with asyncio.timeout(WAIT):
        with pytest.raises(ValueError, match="inside"):
            async with ledger.exclusive("acme", "t1"):
                cancelled = asyncio.create_task(enter())
                waiter = asyncio.create_task(enter())
                async with ledger.exclusive("acme", "t2"), ledger.exclusive("globex", "t1"):
                    pass
                await asyncio.sleep(0.01)
                assert not entered.is_set()
                # A waiter that gives up must not take the lock with it.
                cancelled.cancel()
                await asyncio.gather(cancelled, return_exceptions=True)
                assert not entered.is_set()
                raise ValueError("inside")
        await waiter
    assert entered.is_set()
