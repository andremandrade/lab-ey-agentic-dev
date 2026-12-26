"""Application factory. STUB: owned by the implementation branch."""

from fastapi import FastAPI

from tax_filing.config import Settings
from tax_filing.contracts.ports import FilingLedger, JobRepository, TaxPartnerClient


def create_app(
    settings: Settings | None = None,
    *,
    partner: TaxPartnerClient | None = None,
    repository: JobRepository | None = None,
    ledger: FilingLedger | None = None,
) -> FastAPI:
    """Build the service. Omitted dependencies default to the in-memory/simulated adapters.

    Background processing starts and stops with the app's lifespan.
    """
    raise NotImplementedError
