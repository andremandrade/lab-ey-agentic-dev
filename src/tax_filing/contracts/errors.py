"""Exceptions that cross layer boundaries."""


class PartnerError(Exception):
    """Base class for everything a `TaxPartnerClient` may raise deliberately."""


class PartnerRejectedError(PartnerError):
    """Permanent business rejection. Never retried."""

    def __init__(self, partner_code: str, message: str) -> None:
        super().__init__(message)
        self.partner_code = partner_code
        self.message = message


class PartnerTransientError(PartnerError):
    """The call may succeed if repeated. The outcome of the failed call may be unknown."""


class PartnerUnavailableError(PartnerTransientError):
    """Connection failure or partner-side server error."""


class PartnerThrottledError(PartnerTransientError):
    """The partner asked us to slow down."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class IdempotencyConflictError(Exception):
    """An idempotency key was reused with a different payload."""


class CapacityExceededError(Exception):
    """Accepting the batch would exceed the backlog limit."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("filing backlog is full")
        self.retry_after = retry_after
