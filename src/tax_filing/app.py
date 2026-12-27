"""Application factory: wires adapters, services and routes."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from tax_filing.adapters.memory import InMemoryFilingLedger, InMemoryJobRepository
from tax_filing.adapters.simulated_partner import SimulatedTaxPartner
from tax_filing.config import Settings
from tax_filing.contracts.ports import FilingLedger, JobRepository, TaxPartnerClient
from tax_filing.routes import add_error_handlers, create_router
from tax_filing.services.backlog import Backlog
from tax_filing.services.batches import BatchService
from tax_filing.services.filer import TransactionFiler
from tax_filing.services.partner_gate import PartnerGate
from tax_filing.services.processor import JobProcessor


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
    settings = settings if settings is not None else Settings()
    partner = partner if partner is not None else SimulatedTaxPartner()
    repository = repository if repository is not None else InMemoryJobRepository()
    ledger = ledger if ledger is not None else InMemoryFilingLedger()

    backlog = Backlog(settings.max_pending_transactions, settings.capacity_retry_after)
    filer = TransactionFiler(partner, ledger, PartnerGate(settings), settings)
    processor = JobProcessor(repository, filer, backlog, settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            await processor.start()
            yield
        finally:
            await processor.stop()

    app = FastAPI(title="Tax filing service", version="0.1.0", lifespan=lifespan)
    app.include_router(create_router(BatchService(repository, processor, backlog)))
    add_error_handlers(app)
    return app
