"""Decides when a partner call may start: slots, throttling pause and circuit breaker."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tax_filing.config import Settings
from tax_filing.contracts.errors import (
    PartnerRejectedError,
    PartnerThrottledError,
    PartnerTransientError,
)


class PartnerGate:
    """Shared by all jobs. State only changes between awaits, so it needs no lock."""

    def __init__(self, settings: Settings) -> None:
        self._failure_threshold = settings.circuit_failure_threshold
        self._cooldown = settings.circuit_cooldown
        self._slots = asyncio.Semaphore(settings.partner_max_concurrency)
        self._blocked_until = 0.0  # event loop time; covers both pause and cooldown
        self._consecutive_failures = 0
        self._circuit_open = False
        self._no_probe = asyncio.Event()  # cleared while a probe call is in flight
        self._no_probe.set()

    @asynccontextmanager
    async def call(self) -> AsyncIterator[None]:
        """Wrap exactly one partner call; its result drives the circuit."""
        is_probe = await self._enter()
        try:
            yield
        except PartnerRejectedError:
            self._on_answer(is_probe)
            raise
        except (PartnerTransientError, TimeoutError) as error:
            if isinstance(error, PartnerThrottledError) and error.retry_after is not None:
                self._block_for(error.retry_after)
            self._on_transient_failure(is_probe)
            raise
        else:
            self._on_answer(is_probe)
        finally:
            # Cancellation and unexpected errors say nothing about the partner: the circuit stays
            # as it was, and after a probe the next waiting call becomes the probe.
            if is_probe:
                self._no_probe.set()
            self._slots.release()

    async def _enter(self) -> bool:
        """Take a slot once calls are allowed. Returns whether this call is the probe."""
        while True:
            await self._wait_until_allowed()
            await self._slots.acquire()
            # Things may have changed while queueing for the slot. No await from here on.
            if self._is_allowed():
                if self._circuit_open:
                    self._no_probe.clear()
                return self._circuit_open
            self._slots.release()

    def _is_allowed(self) -> bool:
        return self._no_probe.is_set() and self._remaining_block() <= 0

    async def _wait_until_allowed(self) -> None:
        while not self._is_allowed():
            await self._no_probe.wait()
            await asyncio.sleep(max(0.0, self._remaining_block()))

    def _remaining_block(self) -> float:
        return self._blocked_until - asyncio.get_running_loop().time()

    def _block_for(self, seconds: float) -> None:
        until = asyncio.get_running_loop().time() + seconds
        self._blocked_until = max(self._blocked_until, until)

    def _on_answer(self, is_probe: bool) -> None:
        # While the circuit is open only the probe counts, not calls started before it opened.
        if is_probe or not self._circuit_open:
            self._circuit_open = False
            self._consecutive_failures = 0

    def _on_transient_failure(self, is_probe: bool) -> None:
        if self._circuit_open and not is_probe:
            return
        self._consecutive_failures += 1
        if is_probe or self._consecutive_failures >= self._failure_threshold:
            self._circuit_open = True
            self._block_for(self._cooldown)
