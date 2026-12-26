"""The partner fake itself; everything else relies on it."""

import asyncio
from collections.abc import Coroutine
from decimal import Decimal
from typing import Any

import pytest

from tax_filing.contracts.domain import FilingReceipt, Transaction
from tax_filing.contracts.errors import (
    PartnerRejectedError,
    PartnerThrottledError,
    PartnerUnavailableError,
)
from tax_filing.contracts.ports import TaxPartnerClient
from tests.fakes import (
    WAIT,
    FakePartner,
    block,
    fail,
    hang,
    lose_response,
    reject,
    throttle,
    unavailable,
)


def transaction(transaction_id: str = "t1", amount: str = "10.00") -> Transaction:
    return Transaction(transaction_id=transaction_id, jurisdiction="DE", amount=Decimal(amount))


def call(
    partner: TaxPartnerClient, tx: Transaction, key: str
) -> Coroutine[Any, Any, FilingReceipt]:
    return partner.file(filing_key=key, transaction=tx)


async def test_files_and_records_the_call() -> None:
    partner = FakePartner(taxes={"t2": Decimal("1.23")})

    receipt = await call(partner, transaction("t1", "10.05"), "k1")
    other = await call(partner, transaction("t2"), "k2")

    assert receipt.tax_amount == Decimal("1.01")
    assert other.tax_amount == Decimal("1.23")
    assert receipt.partner_reference != other.partner_reference
    assert partner.called_ids == ["t1", "t2"]
    assert [c.filing_key for c in partner.calls] == ["k1", "k2"]
    assert partner.in_flight == []
    assert partner.max_in_flight == 1
    first = partner.calls[0]
    assert first.finished_at is not None
    assert first.finished_at >= first.started_at


async def test_repeated_key_returns_the_original_receipt() -> None:
    partner = FakePartner()
    receipt = await call(partner, transaction(), "k")

    assert await call(partner, transaction(), "k") == receipt
    assert len(partner.filings) == 1
    with pytest.raises(PartnerRejectedError) as error:
        await call(partner, transaction(amount="11.00"), "k")
    assert error.value.partner_code == "FILING_KEY_REUSED"


async def test_plays_the_script_in_order_then_the_final_step() -> None:
    partner = FakePartner()
    partner.script(
        "t1", unavailable(), throttle(1.5), reject("BAD"), fail(RuntimeError()), then=unavailable()
    )

    with pytest.raises(PartnerUnavailableError):
        await call(partner, transaction(), "k")
    with pytest.raises(PartnerThrottledError) as throttled:
        await call(partner, transaction(), "k")
    assert throttled.value.retry_after == 1.5
    with pytest.raises(PartnerRejectedError) as rejected:
        await call(partner, transaction(), "k")
    assert rejected.value.partner_code == "BAD"
    with pytest.raises(RuntimeError):
        await call(partner, transaction(), "k")
    for _ in range(2):
        with pytest.raises(PartnerUnavailableError):
            await call(partner, transaction(), "k")
    assert partner.filings == {}
    await call(partner, transaction("unscripted"), "other")
    assert len(partner.calls_for("t1")) == 6


async def test_lost_response_has_filed() -> None:
    partner = FakePartner()
    partner.script("t1", lose_response())

    with pytest.raises(PartnerUnavailableError):
        await call(partner, transaction(), "k")
    assert len(partner.filings) == 1
    await call(partner, transaction(), "k")
    assert len(partner.filings) == 1


async def test_block_tracks_calls_in_flight() -> None:
    partner = FakePartner()
    gate = asyncio.Event()
    partner.script("t1", block(gate))
    partner.script("t2", block(gate, then=reject()))

    async with asyncio.timeout(WAIT):
        tasks = [asyncio.create_task(call(partner, transaction(i), i)) for i in ("t1", "t2")]
        await partner.wait_for_calls(2)
        assert len(partner.in_flight) == 2
        gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)

    assert isinstance(results[0], FilingReceipt)
    assert isinstance(results[1], PartnerRejectedError)
    assert partner.in_flight == []
    assert partner.max_in_flight == 2


async def test_hang_only_ends_by_cancellation() -> None:
    partner = FakePartner(default=hang())

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await call(partner, transaction(), "k")

    assert partner.calls[0].cancelled
    assert partner.in_flight == []
    assert partner.filings == {}
