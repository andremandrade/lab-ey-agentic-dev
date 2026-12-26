"""Files one transaction with the partner, at most once, and turns every result into an outcome."""

import asyncio
import logging
import random

from tax_filing.config import Settings
from tax_filing.contracts.domain import (
    FailureCode,
    FiledTransaction,
    FilingReceipt,
    Transaction,
    TransactionFailure,
    TransactionOutcome,
)
from tax_filing.contracts.errors import (
    PartnerRejectedError,
    PartnerThrottledError,
    PartnerTransientError,
)
from tax_filing.contracts.ports import FilingLedger, TaxPartnerClient
from tax_filing.services.identity import filing_key
from tax_filing.services.partner_gate import PartnerGate

logger = logging.getLogger(__name__)

_MAX_BACKOFF_EXPONENT = 64  # keeps the float finite for any number of attempts


class TransactionFiler:
    def __init__(
        self,
        partner: TaxPartnerClient,
        ledger: FilingLedger,
        gate: PartnerGate,
        settings: Settings,
    ) -> None:
        self._partner = partner
        self._ledger = ledger
        self._gate = gate
        self._timeout = settings.partner_timeout
        self._max_attempts = settings.partner_max_attempts
        self._backoff_base = settings.backoff_base
        self._backoff_max = settings.backoff_max

    async def file(self, client_id: str, transaction: Transaction) -> TransactionOutcome:
        """Never raises, except `CancelledError`."""
        filing = _Filing(client_id, transaction)
        try:
            async with self._ledger.exclusive(client_id, transaction.transaction_id):
                return await self._file_once(filing)
        except Exception:
            _reraise_if_cancelled()
            logger.exception("unexpected error filing transaction %s", transaction.transaction_id)
            return filing.failed(
                FailureCode.INTERNAL_ERROR, "unexpected internal error", retryable=True
            )

    async def _file_once(self, filing: "_Filing") -> TransactionOutcome:
        """Must run under `ledger.exclusive`."""
        filed = await self._ledger.get(filing.client_id, filing.transaction.transaction_id)
        if filed is not None:
            if filed.transaction == filing.transaction:
                return filing.succeeded(filed.receipt)
            return filing.failed(
                FailureCode.TRANSACTION_CONFLICT,
                "transaction_id was already filed with a different jurisdiction or amount",
                retryable=False,
            )
        while True:
            try:
                receipt = await self._call_partner(filing)
            except PartnerRejectedError as error:
                return filing.failed(
                    FailureCode.PARTNER_REJECTED,
                    error.message,
                    retryable=False,
                    partner_code=error.partner_code,
                )
            except (PartnerTransientError, TimeoutError) as error:
                if filing.attempts >= self._max_attempts:
                    code, message = _describe(error)
                    return filing.failed(code, message, retryable=True)
                await asyncio.sleep(self._backoff(filing.attempts))
            else:
                await self._ledger.record(
                    FiledTransaction(
                        client_id=filing.client_id, transaction=filing.transaction, receipt=receipt
                    )
                )
                return filing.succeeded(receipt)

    async def _call_partner(self, filing: "_Filing") -> FilingReceipt:
        async with self._gate.call():
            filing.attempts += 1
            try:
                async with asyncio.timeout(self._timeout):
                    return await self._partner.file(
                        filing_key=filing_key(filing.client_id, filing.transaction.transaction_id),
                        transaction=filing.transaction,
                    )
            except Exception:
                _reraise_if_cancelled()
                raise

    def _backoff(self, attempts: int) -> float:
        exponent = min(attempts - 1, _MAX_BACKOFF_EXPONENT)
        return random.uniform(0, min(self._backoff_max, self._backoff_base * 2.0**exponent))


class _Filing:
    """One transaction being filed, with the partner calls made so far."""

    def __init__(self, client_id: str, transaction: Transaction) -> None:
        self.client_id = client_id
        self.transaction = transaction
        self.attempts = 0

    def succeeded(self, receipt: FilingReceipt) -> TransactionOutcome:
        return TransactionOutcome(
            transaction_id=self.transaction.transaction_id, attempts=self.attempts, receipt=receipt
        )

    def failed(
        self, code: FailureCode, message: str, *, retryable: bool, partner_code: str | None = None
    ) -> TransactionOutcome:
        return TransactionOutcome(
            transaction_id=self.transaction.transaction_id,
            attempts=self.attempts,
            failure=TransactionFailure(
                code=code, message=message, partner_code=partner_code, retryable=retryable
            ),
        )


def _describe(error: Exception) -> tuple[FailureCode, str]:
    if isinstance(error, TimeoutError):
        return FailureCode.PARTNER_TIMEOUT, "the tax partner did not answer in time"
    if isinstance(error, PartnerThrottledError):
        return FailureCode.PARTNER_THROTTLED, "the tax partner is limiting requests"
    return FailureCode.PARTNER_UNAVAILABLE, "the tax partner is unavailable"


def _reraise_if_cancelled() -> None:
    """An adapter may turn a cancellation into its own error; that is not a filing failure."""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
