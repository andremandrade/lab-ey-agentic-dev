"""Scriptable in-memory stand-ins for the external dependencies."""

import asyncio
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from tax_filing.contracts.domain import CENT, FiledTransaction, FilingReceipt, Transaction
from tax_filing.contracts.errors import (
    PartnerRejectedError,
    PartnerThrottledError,
    PartnerUnavailableError,
)
from tax_filing.contracts.ports import FilingLedger

# Upper bound on every wait. Only reached when something is broken.
WAIT = 5.0


@dataclass(frozen=True)
class Step:
    """What the partner does on one call: hang, or wait for `gate`, file, raise `error`."""

    gate: asyncio.Event | None = None
    error: Exception | None = None
    files: bool = True
    hangs: bool = False


SUCCEED = Step()


def fail(error: Exception) -> Step:
    return Step(error=error, files=False)


def reject(code: str = "INVALID", message: str = "rejected by partner") -> Step:
    return fail(PartnerRejectedError(code, message))


def unavailable() -> Step:
    return fail(PartnerUnavailableError("partner is down"))


def throttle(retry_after: float | None = None) -> Step:
    return fail(PartnerThrottledError("slow down", retry_after))


def lose_response() -> Step:
    """The partner files the transaction, but the caller only sees a connection error."""
    return Step(error=PartnerUnavailableError("connection reset"))


def block(gate: asyncio.Event, then: Step = SUCCEED) -> Step:
    return Step(gate=gate, error=then.error, files=then.files)


def hang() -> Step:
    return Step(hangs=True)


@dataclass
class Call:
    filing_key: str
    transaction: Transaction
    started_at: float
    finished_at: float | None = None
    cancelled: bool = False


@dataclass
class _Script:
    steps: list[Step]
    then: Step


@dataclass
class FakePartner:
    """`TaxPartnerClient` that follows a script per transaction id and records every call.

    Unscripted transactions follow `default`. Tax is 10% unless set in `taxes`. As the port
    demands, repeating a filed `filing_key` returns the original receipt.
    """

    default: Step = SUCCEED
    taxes: dict[str, Decimal] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    filings: dict[str, tuple[Transaction, FilingReceipt]] = field(default_factory=dict)
    max_in_flight: int = 0
    _scripts: dict[str, _Script] = field(default_factory=dict)
    _changed: asyncio.Event = field(default_factory=asyncio.Event)

    def script(self, transaction_id: str, *steps: Step, then: Step = SUCCEED) -> None:
        """Play `steps` on successive calls for `transaction_id`, then `then` forever."""
        self._scripts[transaction_id] = _Script(list(steps), then)

    @property
    def in_flight(self) -> list[Call]:
        return [call for call in self.calls if call.finished_at is None]

    @property
    def called_ids(self) -> list[str]:
        return [call.transaction.transaction_id for call in self.calls]

    def calls_for(self, transaction_id: str) -> list[Call]:
        return [call for call in self.calls if call.transaction.transaction_id == transaction_id]

    async def wait_until(self, condition: Callable[[], bool]) -> None:
        """Wait for a condition on this fake; re-evaluated whenever a call starts or ends."""
        async with asyncio.timeout(WAIT):
            while not condition():
                await self._changed.wait()

    async def wait_for_calls(self, count: int) -> None:
        await self.wait_until(lambda: len(self.calls) >= count)

    async def file(self, *, filing_key: str, transaction: Transaction) -> FilingReceipt:
        step = self._next_step(transaction.transaction_id)
        call = Call(filing_key, transaction, started_at=time.monotonic())
        self.calls.append(call)
        self.max_in_flight = max(self.max_in_flight, len(self.in_flight))
        self._notify()
        try:
            # Yield even when not gated: a real partner call always does.
            await asyncio.sleep(0)
            if step.hangs:
                await asyncio.Event().wait()
            if step.gate is not None:
                await step.gate.wait()
            receipt = self._file_once(filing_key, transaction) if step.files else None
            if step.error is not None:
                raise step.error
            assert receipt is not None, "a step that does not file needs an error"
            return receipt
        except asyncio.CancelledError:
            call.cancelled = True
            raise
        finally:
            call.finished_at = time.monotonic()
            self._notify()

    def _next_step(self, transaction_id: str) -> Step:
        script = self._scripts.get(transaction_id)
        if script is None:
            return self.default
        return script.steps.pop(0) if script.steps else script.then

    def _file_once(self, filing_key: str, transaction: Transaction) -> FilingReceipt:
        if filing_key in self.filings:
            filed, receipt = self.filings[filing_key]
            if filed != transaction:
                raise PartnerRejectedError("FILING_KEY_REUSED", "key used for another transaction")
            return receipt
        tax = self.taxes.get(
            transaction.transaction_id,
            (transaction.amount / 10).quantize(CENT, ROUND_HALF_UP),
        )
        receipt = FilingReceipt(
            partner_reference=f"REF-{len(self.filings) + 1}",
            tax_amount=tax,
            filed_at=datetime.now(UTC),
        )
        self.filings[filing_key] = (transaction, receipt)
        return receipt

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()


@dataclass
class ScriptedLedger:
    """`FilingLedger` that delegates, but can fail or stall for chosen transaction ids."""

    delegate: FilingLedger
    get_errors: dict[str, Exception] = field(default_factory=dict)
    record_errors: dict[str, Exception] = field(default_factory=dict)
    record_gate: asyncio.Event | None = None
    record_reached: asyncio.Event = field(default_factory=asyncio.Event)

    def exclusive(self, client_id: str, transaction_id: str) -> AbstractAsyncContextManager[None]:
        return self.delegate.exclusive(client_id, transaction_id)

    async def get(self, client_id: str, transaction_id: str) -> FiledTransaction | None:
        if transaction_id in self.get_errors:
            raise self.get_errors[transaction_id]
        return await self.delegate.get(client_id, transaction_id)

    async def record(self, filed: FiledTransaction) -> None:
        self.record_reached.set()
        if self.record_gate is not None:
            await self.record_gate.wait()
        if filed.transaction.transaction_id in self.record_errors:
            raise self.record_errors[filed.transaction.transaction_id]
        await self.delegate.record(filed)
