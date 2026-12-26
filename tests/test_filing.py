"""P1 partial failure, P2 no double filing."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from tax_filing.adapters.memory import InMemoryFilingLedger
from tax_filing.contracts.domain import (
    FailureCode,
    FiledTransaction,
    FilingReceipt,
    JobStatus,
    Transaction,
    TransactionStatus,
)
from tests.fakes import (
    WAIT,
    FakePartner,
    ScriptedLedger,
    block,
    fail,
    lose_response,
    reject,
)
from tests.support import running, settings, settle, tx

# --- P1 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rejected", "expected"),
    [
        ([], JobStatus.COMPLETED),
        (["t2"], JobStatus.COMPLETED_WITH_ERRORS),
        (["t1", "t2", "t3"], JobStatus.FAILED),
    ],
)
async def test_p1_terminal_status(rejected: list[str], expected: JobStatus) -> None:
    """P1: the job status summarises the outcomes; one rejection leaves the others alone."""
    partner = FakePartner()
    for name in rejected:
        partner.script(name, reject())
    async with running(partner) as service:
        job = await service.run(tx("t1"), tx("t2"), tx("t3"))

    assert job.status is expected
    failed = [
        t.transaction_id for t in job.transactions.items if t.status is TransactionStatus.FAILED
    ]
    assert failed == rejected
    assert job.progress.pending == 0
    assert job.progress.failed == len(rejected)


async def test_p1_unexpected_partner_exception_is_contained() -> None:
    """P1, P4: internal_error, retryable, not retried, and no exception details leak."""
    partner = FakePartner()
    partner.script("t2", fail(RuntimeError("password=hunter2")))
    async with running(partner) as service:
        job = await service.run(tx("t1"), tx("t2"), tx("t3"))
        raw = (await service.get(job.job_id)).text

        # The service as a whole survives too.
        assert (await service.run(tx("t4"))).status is JobStatus.COMPLETED

    assert job.status is JobStatus.COMPLETED_WITH_ERRORS
    failed = job.transactions.items[1]
    assert failed.error is not None
    assert failed.error.code is FailureCode.INTERNAL_ERROR
    assert failed.error.retryable
    assert failed.error.partner_code is None
    assert failed.attempts == len(partner.calls_for("t2")) == 1
    assert "hunter2" not in raw
    assert "RuntimeError" not in raw


async def test_p1_ledger_failure_is_contained() -> None:
    """P1: the unexpected exception may just as well come from our own storage."""
    ledger = ScriptedLedger(
        InMemoryFilingLedger(),
        get_errors={"t1": RuntimeError("password=hunter2")},
        record_errors={"t2": RuntimeError("password=hunter2")},
    )
    async with running(FakePartner(), ledger=ledger) as service:
        job = await service.run(tx("t1"), tx("t2"), tx("t3"))
        raw = (await service.get(job.job_id)).text

    codes = [t.error and t.error.code for t in job.transactions.items]
    assert codes == [FailureCode.INTERNAL_ERROR, FailureCode.INTERNAL_ERROR, None]
    assert "hunter2" not in raw


# --- P2: filing key -------------------------------------------------------------------------


async def test_p2_filing_key_is_stable_across_retries_jobs_and_restarts() -> None:
    """P2: the key depends on nothing but (client_id, transaction_id)."""
    partner = FakePartner()
    partner.script("t1", lose_response(), reject(), reject(), reject())
    async with running(partner) as service:
        await service.run(tx("t1"), key="first")  # two calls: a retry
        await service.run(tx("t1", "55.00", "GB"), tx("t2"), key="second")
    async with running(partner) as service:
        await service.run(tx("t1"), key="first")

    calls = partner.calls_for("t1")
    assert len(calls) == 4
    assert len({call.filing_key for call in calls}) == 1


@pytest.mark.parametrize("sep", [".", ":", "_", "-", "::", "--"])
async def test_p2_filing_key_is_unambiguous(sep: str) -> None:
    """P2: ("a:b", "c") and ("a", "b:c") must not share a key."""
    partner = FakePartner()
    async with running(partner) as service:
        await service.run(tx("c"), client=f"a{sep}b")
        await service.run(tx(f"b{sep}c"), client="a")

    assert len({call.filing_key for call in partner.calls}) == 2


async def test_p2_filing_key_is_at_most_255_chars_and_not_truncated() -> None:
    """P2: the longest ids still give short, distinct keys."""
    partner = FakePartner()
    pairs = [("x" * 127 + c, "y" * 127 + t) for c in "12" for t in "12"]
    async with running(partner) as service:
        for client, transaction_id in pairs:
            await service.run(tx(transaction_id), client=client)

    keys = {call.filing_key for call in partner.calls}
    assert len(keys) == 4
    assert all(1 <= len(key) <= 255 for key in keys)


# --- P2: ledger -----------------------------------------------------------------------------


async def test_p2_filed_transaction_is_reused_by_a_later_job() -> None:
    """P2: same transaction in another batch: original receipt, attempts=0, no partner call."""
    partner = FakePartner()
    async with running(partner) as service:
        first = (await service.run(tx("t1", "10.50"))).transactions.items[0]
        again = await service.run(tx("t1", "10.5"), tx("t2"))

    reused = again.transactions.items[0]
    assert again.status is JobStatus.COMPLETED
    assert reused.attempts == 0
    assert reused.partner_reference == first.partner_reference
    assert reused.tax_amount == first.tax_amount
    assert reused.filed_at == first.filed_at
    assert again.totals.tax_amount == Decimal("11.05")
    assert partner.called_ids == ["t1", "t2"]


async def test_p2_ledger_is_the_authority() -> None:
    """P2: a filing found in the injected ledger is honoured, whoever recorded it."""
    ledger = InMemoryFilingLedger()
    receipt = FilingReceipt(
        partner_reference="OLD-1", tax_amount=Decimal("3.21"), filed_at=datetime.now(UTC)
    )
    transaction = Transaction(transaction_id="t1", jurisdiction="DE", amount=Decimal("100.00"))
    await ledger.record(
        FiledTransaction(client_id="acme", transaction=transaction, receipt=receipt)
    )
    partner = FakePartner()
    async with running(partner, ledger=ledger) as service:
        ours = (await service.run(tx("t1"), client="acme")).transactions.items[0]
        assert partner.calls == []
        theirs = (await service.run(tx("t1"), client="globex")).transactions.items[0]

    assert (ours.attempts, ours.partner_reference) == (0, "OLD-1")
    assert ours.tax_amount == Decimal("3.21")
    # Another client's transaction with the same id is unrelated.
    assert (theirs.attempts, theirs.partner_reference) == (1, "REF-1")


@pytest.mark.parametrize("changed", [tx("t1", "100.01"), tx("t1", jurisdiction="GB")], ids=str)
async def test_p2_changed_transaction_conflicts(changed: dict[str, str]) -> None:
    """P2: an already filed id with another amount or jurisdiction fails without a call."""
    partner = FakePartner()
    async with running(partner) as service:
        await service.run(tx("t1"))
        job = await service.run(changed, tx("t2"))

    conflict = job.transactions.items[0]
    assert job.status is JobStatus.COMPLETED_WITH_ERRORS
    assert conflict.error is not None
    assert conflict.error.code is FailureCode.TRANSACTION_CONFLICT
    assert not conflict.error.retryable
    assert conflict.error.partner_code is None
    assert conflict.attempts == 0
    assert partner.called_ids == ["t1", "t2"]


async def test_p2_concurrent_jobs_file_a_shared_transaction_once() -> None:
    """P2: the ledger check and the filing are exclusive per transaction."""
    gate = asyncio.Event()
    partner = FakePartner(default=block(gate))
    async with running(partner) as service:
        jobs = [await service.submit(tx("shared"), key=f"k{i}") for i in range(4)]
        await partner.wait_for_calls(1)
        await settle()
        gate.set()
        done = [await service.finished(job.job_id) for job in jobs]

    items = [job.transactions.items[0] for job in done]
    assert len(partner.calls) == 1
    assert {item.partner_reference for item in items} == {"REF-1"}
    assert sorted(item.attempts for item in items) == [0, 0, 0, 1]


async def test_p2_failed_transaction_can_be_submitted_again() -> None:
    """P2: failures are not in the ledger, so a new submission files, even with a new amount."""
    ledger = InMemoryFilingLedger()
    partner = FakePartner()
    partner.script("t1", reject())
    async with running(partner, ledger=ledger) as service:
        assert (await service.run(tx("t1"), key="one")).status is JobStatus.FAILED
        assert await ledger.get("acme", "t1") is None
        job = await service.run(tx("t1", "90.00"), key="two")

    assert job.status is JobStatus.COMPLETED
    assert job.transactions.items[0].attempts == 1
    filed = await ledger.get("acme", "t1")
    assert filed is not None
    assert filed.transaction.amount == Decimal("90.00")
    assert filed.receipt.partner_reference == job.transactions.items[0].partner_reference


async def test_p2_lost_response_does_not_file_twice() -> None:
    """P2: the retry repeats the filing key, so the partner returns the original receipt."""
    partner = FakePartner()
    partner.script("t1", lose_response())
    async with running(partner) as service:
        item = (await service.run(tx("t1"))).transactions.items[0]

    assert item.attempts == 2
    assert item.partner_reference == "REF-1"
    assert len(partner.filings) == 1


async def test_p2_ledger_is_written_before_the_outcome() -> None:
    """P2: as long as the ledger has not confirmed, the transaction is not reported as filed."""
    ledger = ScriptedLedger(InMemoryFilingLedger(), record_gate=asyncio.Event())
    assert ledger.record_gate is not None
    async with running(FakePartner(), settings(), ledger=ledger) as service:
        submitted = await service.submit(tx("t1"))
        async with asyncio.timeout(WAIT):
            await ledger.record_reached.wait()
        await settle()
        assert (await service.status(submitted.job_id)).progress.pending == 1

        ledger.record_gate.set()
        assert (await service.finished(submitted.job_id)).status is JobStatus.COMPLETED
