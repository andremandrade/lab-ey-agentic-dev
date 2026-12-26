"""Deterministic identities that make submissions and filings idempotent."""

import hashlib
import json
from collections.abc import Iterable

from tax_filing.contracts.domain import Transaction


def _digest(value: object) -> str:
    # JSON delimits the parts, so different tuples never serialise to the same text.
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def batch_fingerprint(transactions: Iterable[Transaction]) -> str:
    """Identity of the batch content. Amounts are already normalised to two decimals."""
    return _digest(
        sorted((tx.transaction_id, tx.jurisdiction, str(tx.amount)) for tx in transactions)
    )


def job_idempotency_key(explicit_key: str | None, fingerprint: str) -> str:
    """The prefixes keep client-chosen keys apart from derived ones."""
    return f"content:{fingerprint}" if explicit_key is None else f"key:{explicit_key}"


def filing_key(client_id: str, transaction_id: str) -> str:
    return _digest((client_id, transaction_id))
