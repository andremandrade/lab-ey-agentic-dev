"""Simulated partner."""

import asyncio
from decimal import Decimal

import pytest

from tax_filing.adapters.simulated_partner import DEFAULT_RATES, SimulatedTaxPartner
from tax_filing.contracts.domain import Transaction
from tax_filing.contracts.errors import PartnerRejectedError
from tests.fakes import WAIT


def transaction(amount: str = "100.00", jurisdiction: str = "DE") -> Transaction:
    return Transaction(transaction_id="t1", jurisdiction=jurisdiction, amount=Decimal(amount))


@pytest.mark.parametrize(
    ("amount", "rate", "tax"),
    [
        ("100.00", "0.19", "19.00"),
        ("0.50", "0.09", "0.05"),  # 0.045: half-even would give 0.04
        ("2.00", "0.0725", "0.15"),  # 0.145: half-even would give 0.14
        ("0.49", "0.09", "0.04"),  # 0.0441
        ("0.01", "0.19", "0.00"),
        ("10.00", "0", "0.00"),
        ("9999999999999999.99", "0.19", "1900000000000000.00"),
    ],
)
async def test_simulated_partner_rounds_half_up(amount: str, rate: str, tax: str) -> None:
    """Simulated partner: tax = amount * rate, ROUND_HALF_UP to cents."""
    partner = SimulatedTaxPartner({"DE": Decimal(rate)}, latency=0)
    receipt = await partner.file(filing_key="k", transaction=transaction(amount))
    assert str(receipt.tax_amount) == tax


@pytest.mark.parametrize("jurisdiction", DEFAULT_RATES)
async def test_simulated_partner_default_rates(jurisdiction: str) -> None:
    """Simulated partner: DEFAULT_RATES apply when no rates are given."""
    partner = SimulatedTaxPartner(latency=0)
    receipt = await partner.file(filing_key="k", transaction=transaction("100.00", jurisdiction))
    assert receipt.tax_amount == 100 * DEFAULT_RATES[jurisdiction]


async def test_simulated_partner_rejects_unknown_jurisdiction() -> None:
    """Simulated partner: UNSUPPORTED_JURISDICTION."""
    partner = SimulatedTaxPartner({"DE": Decimal("0.19")}, latency=0)
    with pytest.raises(PartnerRejectedError) as error:
        await partner.file(filing_key="k", transaction=transaction(jurisdiction="GB"))
    assert error.value.partner_code == "UNSUPPORTED_JURISDICTION"


async def test_simulated_partner_repeated_key_returns_the_original_receipt() -> None:
    """Simulated partner: same key and transaction, one filing, also when concurrent."""
    partner = SimulatedTaxPartner(latency=0.001)
    async with asyncio.timeout(WAIT):
        receipts = await asyncio.gather(
            *(partner.file(filing_key="k", transaction=transaction()) for _ in range(5))
        )
        receipts.append(await partner.file(filing_key="k", transaction=transaction()))
    assert all(receipt == receipts[0] for receipt in receipts)


@pytest.mark.parametrize("changed", [transaction("100.01"), transaction(jurisdiction="GB")])
async def test_simulated_partner_rejects_a_reused_key(changed: Transaction) -> None:
    """Simulated partner: FILING_KEY_REUSED for a different transaction."""
    partner = SimulatedTaxPartner(latency=0)
    await partner.file(filing_key="k", transaction=transaction())
    with pytest.raises(PartnerRejectedError) as error:
        await partner.file(filing_key="k", transaction=changed)
    assert error.value.partner_code == "FILING_KEY_REUSED"
