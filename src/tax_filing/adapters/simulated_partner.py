"""Simulated tax authority partner. STUB: owned by the implementation branch."""

from collections.abc import Mapping
from decimal import Decimal

from tax_filing.contracts.domain import FilingReceipt, Transaction

DEFAULT_RATES: Mapping[str, Decimal] = {
    "US-CA": Decimal("0.0725"),
    "US-NY": Decimal("0.04"),
    "DE": Decimal("0.19"),
    "GB": Decimal("0.20"),
}


class SimulatedTaxPartner:
    def __init__(self, rates: Mapping[str, Decimal] = DEFAULT_RATES, latency: float = 0.05) -> None:
        raise NotImplementedError

    async def file(self, *, filing_key: str, transaction: Transaction) -> FilingReceipt:
        raise NotImplementedError
