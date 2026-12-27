"""Runs the service in-process and talks to it over HTTP."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx

from tax_filing.app import create_app
from tax_filing.config import Settings
from tax_filing.contracts.api import (
    BATCHES_PATH,
    CLIENT_ID_HEADER,
    IDEMPOTENCY_KEY_HEADER,
    MAX_PAGE_SIZE,
    BatchStatusResponse,
    ErrorResponse,
    SubmitBatchResponse,
)
from tax_filing.contracts.ports import FilingLedger, JobRepository, TaxPartnerClient
from tests.fakes import WAIT

# A duration that never elapses within a test.
FOREVER = 1_000_000.0
CLIENT = "acme"

type TxBody = dict[str, str]


def settings(**overrides: float) -> Settings:
    """No waiting, and a circuit that never opens, unless a test asks for it."""
    defaults: dict[str, float] = {
        "partner_timeout": FOREVER,
        "partner_max_attempts": 3,
        "backoff_base": 0,
        "backoff_max": 0,
        "circuit_failure_threshold": 1_000_000,
        "circuit_cooldown": 0,
    }
    return Settings.model_validate(defaults | overrides)


def tx(transaction_id: str, amount: str = "100.00", jurisdiction: str = "DE") -> TxBody:
    return {"transaction_id": transaction_id, "jurisdiction": jurisdiction, "amount": amount}


async def settle() -> None:
    """Give the service a chance to do something it must not do.

    Only ever used before asserting that something did NOT happen, so a slow machine can hide a
    bug but never fail a correct implementation.
    """
    await asyncio.sleep(0.05)


class Service:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def post(
        self, body: object, *, client: str | None = CLIENT, key: str | None = None
    ) -> httpx.Response:
        """Send `body` as JSON, or as it is if it is `bytes`; a header given as None is left out."""
        # Bytes, so that tests can send header values httpx would refuse to encode.
        headers = [
            (name.encode(), value.encode("latin-1"))
            for name, value in ((CLIENT_ID_HEADER, client), (IDEMPOTENCY_KEY_HEADER, key))
            if value is not None
        ]
        async with asyncio.timeout(WAIT):
            if isinstance(body, bytes):
                return await self._http.post(BATCHES_PATH, content=body, headers=headers)
            return await self._http.post(BATCHES_PATH, json=body, headers=headers)

    async def post_batch(
        self, *txs: TxBody, client: str = CLIENT, key: str | None = None
    ) -> httpx.Response:
        """Submit under `key`, or under a new key of its own if the test does not care."""
        key = uuid.uuid4().hex if key is None else key
        return await self.post({"transactions": list(txs)}, client=client, key=key)

    async def submit(
        self, *txs: TxBody, client: str = CLIENT, key: str | None = None
    ) -> SubmitBatchResponse:
        response = await self.post_batch(*txs, client=client, key=key)
        assert response.status_code == 202, response.text
        return SubmitBatchResponse.model_validate_json(response.content)

    async def get(
        self, job_id: str, *, client: str | None = CLIENT, **params: str | int
    ) -> httpx.Response:
        headers = {} if client is None else {CLIENT_ID_HEADER: client}
        async with asyncio.timeout(WAIT):
            return await self._http.get(f"{BATCHES_PATH}/{job_id}", params=params, headers=headers)

    async def openapi(self) -> dict[str, Any]:
        async with asyncio.timeout(WAIT):
            response = await self._http.get("/openapi.json")
        assert response.status_code == 200, response.text
        document: dict[str, Any] = response.json()
        return document

    async def status(
        self, job_id: str, *, client: str = CLIENT, **params: str | int
    ) -> BatchStatusResponse:
        response = await self.get(job_id, client=client, **params)
        assert response.status_code == 200, response.text
        return BatchStatusResponse.model_validate_json(response.content)

    async def poll(
        self, job_id: str, condition: Callable[[BatchStatusResponse], bool], client: str = CLIENT
    ) -> BatchStatusResponse:
        async with asyncio.timeout(WAIT):
            while True:
                job = await self.status(job_id, client=client, limit=MAX_PAGE_SIZE)
                if condition(job):
                    return job
                await asyncio.sleep(0.002)

    async def finished(self, job_id: str, client: str = CLIENT) -> BatchStatusResponse:
        return await self.poll(job_id, lambda job: job.status.is_terminal, client)

    async def run(
        self, *txs: TxBody, client: str = CLIENT, key: str | None = None
    ) -> BatchStatusResponse:
        """Submit and wait for the final result."""
        return await self.finished((await self.submit(*txs, client=client, key=key)).job_id, client)


@asynccontextmanager
async def running(
    partner: TaxPartnerClient | None = None,
    config: Settings | None = None,
    *,
    repository: JobRepository | None = None,
    ledger: FilingLedger | None = None,
) -> AsyncIterator[Service]:
    """Start the app, lifespan included; startup and shutdown must both finish within `WAIT`."""
    app = create_app(config or settings(), partner=partner, repository=repository, ledger=ledger)
    # ASGITransport does not run the lifespan.
    lifespan = app.router.lifespan_context(app)
    async with asyncio.timeout(WAIT):
        await lifespan.__aenter__()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield Service(http)
    finally:
        async with asyncio.timeout(WAIT):
            await lifespan.__aexit__(None, None, None)


def error_code(response: httpx.Response) -> str:
    error = ErrorResponse.model_validate_json(response.content)
    assert error.message
    return error.code
