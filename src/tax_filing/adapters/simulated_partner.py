"""Simulated tax authority partner."""

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import uuid4

from tax_filing.contracts.domain import CENT, FilingReceipt, Transaction
from tax_filing.contracts.errors import PartnerRejectedError

DEFAULT_RATES: Mapping[str, Decimal] = {
    "US-CA": Decimal("0.0725"),
    "US-NY": Decimal("0.04"),
    "DE": Decimal("0.19"),
    "GB": Decimal("0.20"),
}


class SimulatedTaxPartner:
    def __init__(self, rates: Mapping[str, Decimal] = DEFAULT_RATES, latency: float = 0.05) -> None:
        self._rates = dict(rates)
        self._latency = latency
        self._filed: dict[str, tuple[Transaction, FilingReceipt]] = {}

    async def file(self, *, filing_key: str, transaction: Transaction) -> FilingReceipt:
        await asyncio.sleep(self._latency)
        # No suspension below: concurrent calls with the same key file only once.
        if (filed := self._filed.get(filing_key)) is not None:
            original, receipt = filed
            if original != transaction:
                raise PartnerRejectedError(
                    "FILING_KEY_REUSED", "filing key was already used for a different transaction"
                )
            return receipt
        rate = self._rates.get(transaction.jurisdiction)
        if rate is None:
            raise PartnerRejectedError(
                "UNSUPPORTED_JURISDICTION",
                f"jurisdiction {transaction.jurisdiction} is not supported",
            )
        receipt = FilingReceipt(
            partner_reference=f"SIM-{uuid4().hex}",
            tax_amount=_tax(transaction.amount, rate),
            filed_at=datetime.now(UTC),
        )
        self._filed[filing_key] = (transaction, receipt)
        return receipt


def _tax(amount: Decimal, rate: Decimal) -> Decimal:
    with localcontext(prec=100):  # exact product, so it is rounded only once
        return (amount * rate).quantize(CENT, rounding=ROUND_HALF_UP)
