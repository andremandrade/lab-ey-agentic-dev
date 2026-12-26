"""H4 status endpoint, P9 money."""

import asyncio
from decimal import Decimal

import pytest

from tax_filing.contracts.api import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from tax_filing.contracts.domain import FailureCode, JobStatus, TransactionStatus
from tests.fakes import FakePartner, block, hang, reject
from tests.support import CLIENT, error_code, running, tx


async def test_h4_reports_every_transaction_of_a_finished_job() -> None:
    """H4: receipts for the succeeded, reasons for the failed, in submission order."""
    partner = FakePartner(taxes={"b": Decimal("19.00")})
    partner.script("a", reject("BAD_AMOUNT", "amount refused"))
    async with running(partner) as service:
        job = await service.run(tx("b"), tx("a", "7.5", "US-CA"))

    assert job.status is JobStatus.COMPLETED_WITH_ERRORS
    assert job.completed_at is not None
    assert job.completed_at >= job.created_at
    succeeded, failed = job.transactions.items
    [(_, receipt)] = partner.filings.values()

    assert (succeeded.transaction_id, succeeded.jurisdiction) == ("b", "DE")
    assert succeeded.amount == Decimal("100.00")
    assert succeeded.status is TransactionStatus.SUCCEEDED
    assert succeeded.attempts == 1
    assert succeeded.tax_amount == Decimal("19.00")
    assert succeeded.partner_reference == receipt.partner_reference
    assert succeeded.filed_at == receipt.filed_at
    assert succeeded.error is None

    assert (failed.transaction_id, failed.jurisdiction) == ("a", "US-CA")
    assert failed.amount == Decimal("7.50")
    assert failed.status is TransactionStatus.FAILED
    assert failed.tax_amount is None
    assert failed.partner_reference is None
    assert failed.filed_at is None
    assert failed.error is not None
    assert failed.error.code is FailureCode.PARTNER_REJECTED
    assert failed.error.partner_code == "BAD_AMOUNT"


async def test_h4_reports_progress_while_running() -> None:
    """H4: progress and totals are running figures until the job is terminal."""
    gate = asyncio.Event()
    partner = FakePartner()
    partner.script("t3", block(gate))
    partner.script("t2", reject())
    async with running(partner) as service:
        submitted = await service.submit(tx("t1", "10.00"), tx("t2", "20.00"), tx("t3", "40.00"))
        job = await service.poll(submitted.job_id, lambda job: job.progress.pending == 1)

        assert job.status is JobStatus.PROCESSING
        assert job.completed_at is None
        assert job.progress.model_dump() == {
            "total": 3,
            "pending": 1,
            "succeeded": 1,
            "failed": 1,
        }
        assert job.totals.submitted_amount == Decimal("70.00")
        assert job.totals.filed_amount == Decimal("10.00")
        assert job.totals.tax_amount == Decimal("1.00")
        assert [t.status.value for t in job.transactions.items] == [
            "succeeded",
            "failed",
            "pending",
        ]

        gate.set()
        done = await service.finished(submitted.job_id)
        assert done.totals.filed_amount == Decimal("50.00")
        assert done.totals.tax_amount == Decimal("5.00")


async def test_h4_unknown_job_is_not_found() -> None:
    """H4: 404 job_not_found."""
    async with running(FakePartner()) as service:
        response = await service.get("no-such-job")
        assert response.status_code == 404
        assert error_code(response) == "job_not_found"


async def test_h4_another_clients_job_is_not_found() -> None:
    """H4: 404 job_not_found, exactly as for an unknown job."""
    async with running(FakePartner()) as service:
        job = await service.run(tx("t1"), client="acme")
        foreign = await service.get(job.job_id, client="globex")
        assert foreign.status_code == 404
        assert error_code(foreign) == "job_not_found"


@pytest.mark.parametrize("client", [None, "", "a b", "a/b", "x" * 129])
async def test_client_id_is_required_and_validated_on_status(client: str | None) -> None:
    """HTTP: missing or malformed X-Client-Id is 422."""
    async with running(FakePartner()) as service:
        job = await service.submit(tx("t1"))
        assert (await service.get(job.job_id, client=client)).status_code == 422


async def test_h4_pages_in_submission_order() -> None:
    """H4: limit/offset select transactions; progress and totals cover the whole job."""
    ids = [f"t{i}" for i in (3, 1, 4, 0, 2)]
    async with running(FakePartner()) as service:
        job_id = (await service.run(*(tx(i, "10.00") for i in ids))).job_id

        pages = [await service.status(job_id, limit=2, offset=offset) for offset in (0, 2, 4, 6)]

    items = [[t.transaction_id for t in page.transactions.items] for page in pages]
    assert items == [ids[0:2], ids[2:4], ids[4:], []]
    for page, offset in zip(pages, (0, 2, 4, 6), strict=True):
        assert page.transactions.total == 5
        assert page.transactions.limit == 2
        assert page.transactions.offset == offset
        assert page.progress.total == page.progress.succeeded == 5
        assert page.totals.submitted_amount == page.totals.filed_amount == Decimal("50.00")
        assert page.totals.tax_amount == Decimal("5.00")


async def test_h4_default_and_maximum_page_size() -> None:
    """H4: limit defaults to 100 and goes up to 1000."""
    async with running(FakePartner(default=hang())) as service:
        job = await service.submit(*(tx(f"t{i}") for i in range(MAX_PAGE_SIZE + 1)))

        default = (await service.status(job.job_id)).transactions
        assert (default.limit, default.offset) == (DEFAULT_PAGE_SIZE, 0)
        assert len(default.items) == DEFAULT_PAGE_SIZE
        assert default.total == MAX_PAGE_SIZE + 1
        largest = (await service.status(job.job_id, limit=MAX_PAGE_SIZE)).transactions
        assert len(largest.items) == MAX_PAGE_SIZE


async def test_h4_status_filters_transactions_only() -> None:
    """H4: the filter applies before paging, and leaves progress and totals alone."""
    partner = FakePartner()
    for name in ("t1", "t3", "t4"):
        partner.script(name, reject())
    partner.script("t5", hang())
    async with running(partner) as service:
        submitted = await service.submit(*(tx(f"t{i}") for i in range(6)))
        await service.poll(submitted.job_id, lambda job: job.progress.pending == 1)

        failed = await service.status(submitted.job_id, status="failed", limit=2, offset=1)
        succeeded = await service.status(submitted.job_id, status="succeeded")
        pending = await service.status(submitted.job_id, status="pending")

    assert [t.transaction_id for t in failed.transactions.items] == ["t3", "t4"]
    assert failed.transactions.total == 3
    assert [t.transaction_id for t in succeeded.transactions.items] == ["t0", "t2"]
    assert [t.transaction_id for t in pending.transactions.items] == ["t5"]
    for job in (failed, succeeded, pending):
        assert job.progress.model_dump() == {
            "total": 6,
            "pending": 1,
            "succeeded": 2,
            "failed": 3,
        }
        assert job.totals.submitted_amount == Decimal("600.00")
        assert job.totals.filed_amount == Decimal("200.00")


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 1001}, {"limit": "x"}, {"offset": -1}, {"status": "done"}],
    ids=str,
)
async def test_h4_invalid_query_is_rejected(params: dict[str, str | int]) -> None:
    """H4: out-of-range paging or an unknown status is 422."""
    async with running(FakePartner()) as service:
        job = await service.submit(tx("t1"))
        assert (await service.get(job.job_id, client=CLIENT, **params)).status_code == 422


async def test_p9_money_is_rendered_as_two_decimal_strings() -> None:
    """P9: every figure in the raw JSON is a string with two decimals, zero included."""
    partner = FakePartner(taxes={"zero": Decimal("0"), "some": Decimal("1.5")})
    partner.script("bad", reject())
    async with running(partner) as service:
        rejected = await service.run(tx("bad", "5"))
        mixed = await service.run(tx("zero", "10.5"), tx("some", "20"))
        nothing_filed = (await service.get(rejected.job_id)).json()
        filed = (await service.get(mixed.job_id)).json()

    assert nothing_filed["totals"] == {
        "submitted_amount": "5.00",
        "filed_amount": "0.00",
        "tax_amount": "0.00",
    }
    assert nothing_filed["transactions"]["items"][0]["amount"] == "5.00"
    assert filed["totals"] == {
        "submitted_amount": "30.50",
        "filed_amount": "30.50",
        "tax_amount": "1.50",
    }
    items = filed["transactions"]["items"]
    assert [(i["amount"], i["tax_amount"]) for i in items] == [("10.50", "0.00"), ("20.00", "1.50")]


async def test_p9_sums_are_exact() -> None:
    """P9: figures that binary floats cannot add up."""
    largest = "9999999999999999.99"
    amounts = [largest, largest, largest, "0.01", "0.10", "0.20"]
    taxes = [largest, largest, "0.01", "0.02", "0.10", "0.20"]
    ids = [f"t{i}" for i in range(len(amounts))]
    partner = FakePartner(taxes=dict(zip(ids, map(Decimal, taxes), strict=True)))
    async with running(partner) as service:
        job = await service.run(*(tx(i, a) for i, a in zip(ids, amounts, strict=True)))
        raw = (await service.get(job.job_id)).json()

    assert raw["totals"] == {
        "submitted_amount": "30000000000000000.28",
        "filed_amount": "30000000000000000.28",
        "tax_amount": "20000000000000000.31",
    }
    assert [i["amount"] for i in raw["transactions"]["items"]] == amounts
    assert [i["tax_amount"] for i in raw["transactions"]["items"]] == taxes
