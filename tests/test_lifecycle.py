"""P8 startup and shutdown, and the wiring of the default app."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from tax_filing.adapters.memory import InMemoryFilingLedger, InMemoryJobRepository
from tax_filing.config import Settings
from tax_filing.contracts.domain import (
    FiledTransaction,
    FilingReceipt,
    JobStatus,
    NewFilingJob,
    Transaction,
    TransactionOutcome,
)
from tests.fakes import FakePartner, Step, hang, throttle, unavailable
from tests.support import CLIENT, FOREVER, running, settings, tx

RECEIPT = FilingReceipt(
    partner_reference="EARLIER", tax_amount=Decimal("1.00"), filed_at=datetime.now(UTC)
)


async def stored_job(repository: InMemoryJobRepository, *ids: str) -> str:
    job = NewFilingJob(
        job_id=f"job-{ids[0]}",
        client_id=CLIENT,
        idempotency_key=f"key-{ids[0]}",
        fingerprint=f"fingerprint-{ids[0]}",
        transactions=tuple(
            Transaction(transaction_id=i, jurisdiction="DE", amount=Decimal("10.00")) for i in ids
        ),
        created_at=datetime.now(UTC),
    )
    await repository.create_if_absent(job)
    return job.job_id


async def test_p8_startup_resumes_incomplete_jobs() -> None:
    """P8: queued and half-done jobs finish; recorded outcomes are kept and not redone."""
    repository = InMemoryJobRepository()
    half_done = await stored_job(repository, "a1", "a2", "a3")
    await repository.mark_processing(half_done)
    await repository.record_outcome(
        half_done, TransactionOutcome(transaction_id="a2", attempts=2, receipt=RECEIPT)
    )
    queued = await stored_job(repository, "b1")

    partner = FakePartner()
    async with running(partner, repository=repository) as service:
        resumed = await service.finished(half_done)
        assert (await service.finished(queued)).status is JobStatus.COMPLETED

    assert resumed.status is JobStatus.COMPLETED
    assert sorted(partner.called_ids) == ["a1", "a3", "b1"]
    kept = resumed.transactions.items[1]
    assert (kept.partner_reference, kept.attempts) == ("EARLIER", 2)


async def test_p8_resumed_transactions_already_in_the_ledger_are_not_filed_again() -> None:
    """P8, P2: a crash between the ledger and the outcome costs no second filing."""
    repository, ledger = InMemoryJobRepository(), InMemoryFilingLedger()
    job_id = await stored_job(repository, "t1")
    job = await repository.get(job_id)
    assert job is not None
    await ledger.record(
        FiledTransaction(client_id=CLIENT, transaction=job.transactions[0], receipt=RECEIPT)
    )

    partner = FakePartner()
    async with running(partner, repository=repository, ledger=ledger) as service:
        item = (await service.finished(job_id)).transactions.items[0]

    assert (item.partner_reference, item.attempts) == ("EARLIER", 0)
    assert partner.calls == []


async def test_p8_resumed_transactions_count_towards_capacity() -> None:
    """P8, H3: only the unfinished ones count, and more than the limit is no startup error."""
    repository = InMemoryJobRepository()
    job_id = await stored_job(repository, "t1", "t2", "t3")
    await repository.record_outcome(
        job_id, TransactionOutcome(transaction_id="t1", attempts=1, receipt=RECEIPT)
    )

    partner = FakePartner(default=hang())
    async with running(
        partner, settings(max_pending_transactions=3), repository=repository
    ) as service:
        assert (await service.post_batch(tx("x"), tx("y"))).status_code == 503
        assert (await service.post_batch(tx("x"))).status_code == 202
        assert (await service.post_batch(tx("y"))).status_code == 503

    async with running(
        partner, settings(max_pending_transactions=1), repository=repository
    ) as service:
        assert (await service.post_batch(tx("z"))).status_code == 503


@pytest.mark.parametrize(
    ("step", "overrides"),
    [
        (hang(), {}),
        (unavailable(), {"backoff_base": FOREVER, "backoff_max": FOREVER}),
        (throttle(FOREVER), {}),
        (unavailable(), {"circuit_failure_threshold": 1, "circuit_cooldown": FOREVER}),
    ],
    ids=["in a call", "in backoff", "in a pause", "with open circuit"],
)
async def test_p8_shutdown_is_prompt_and_a_restart_finishes_the_job(
    step: Step, overrides: dict[str, float]
) -> None:
    """P8: unfinished work stays pending, whatever it was waiting for (`running` has a timeout)."""
    repository, ledger = InMemoryJobRepository(), InMemoryFilingLedger()
    partner = FakePartner()
    partner.script("t1", step)
    async with running(
        partner, settings(**overrides), repository=repository, ledger=ledger
    ) as service:
        job_id = (await service.submit(tx("t1"))).job_id
        await partner.wait_for_calls(1)

    assert partner.in_flight == []
    interrupted = await repository.get(job_id)
    assert interrupted is not None
    assert not interrupted.status.is_terminal
    assert interrupted.outcomes == {}
    assert len(partner.calls) == 1

    async with running(partner, repository=repository, ledger=ledger) as service:
        assert (await service.finished(job_id)).status is JobStatus.COMPLETED
    assert len({call.filing_key for call in partner.calls}) == 1


async def test_p8_shutdown_keeps_finished_transactions() -> None:
    """P8: what was done before the shutdown is not done again after the restart."""
    repository, ledger = InMemoryJobRepository(), InMemoryFilingLedger()
    partner = FakePartner()
    partner.script("slow", hang())
    async with running(partner, repository=repository, ledger=ledger) as service:
        job_id = (await service.submit(tx("quick"), tx("slow"))).job_id
        await service.poll(job_id, lambda job: job.progress.succeeded == 1)
        await partner.wait_until(lambda: len(partner.calls_for("slow")) == 1)

    async with running(partner, repository=repository, ledger=ledger) as service:
        job = await service.finished(job_id)

    assert job.status is JobStatus.COMPLETED
    assert partner.called_ids.count("quick") == 1
    assert [t.attempts for t in job.transactions.items] == [1, 1]


async def test_default_app_files_with_the_simulated_partner() -> None:
    """create_app: omitted dependencies default to the in-memory and simulated adapters."""
    async with running(config=Settings()) as service:
        job = await service.run(tx("t1", "100.00", "US-CA"), tx("t2", "100.00", "ZZ"))

    assert job.status is JobStatus.COMPLETED_WITH_ERRORS
    assert job.totals.tax_amount == Decimal("7.25")
    error = job.transactions.items[1].error
    assert error is not None
    assert error.partner_code == "UNSUPPORTED_JURISDICTION"
