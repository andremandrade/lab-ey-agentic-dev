"""Admission control over unfinished transactions."""

from tax_filing.contracts.errors import CapacityExceededError


class Backlog:
    """Counts unfinished transactions. Synchronous, so check and reserve are one atomic step."""

    def __init__(self, capacity: int, retry_after: int) -> None:
        self._capacity = capacity
        self._retry_after = retry_after
        self._pending = 0

    def reserve(self, count: int) -> None:
        if self._pending + count > self._capacity:
            raise CapacityExceededError(self._retry_after)
        self._pending += count

    def release(self, count: int = 1) -> None:
        self._pending -= count

    def reset(self, pending: int) -> None:
        """Set the count from stored jobs at startup. It may exceed the capacity."""
        self._pending = pending
