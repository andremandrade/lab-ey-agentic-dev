"""HTTP layer: validation, status codes and headers. No business rules."""

import json
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, FastAPI, Header, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from tax_filing import presenters
from tax_filing.contracts.api import (
    BATCHES_PATH,
    CLIENT_ID_HEADER,
    DEFAULT_PAGE_SIZE,
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENCY_REPLAYED_HEADER,
    MAX_PAGE_SIZE,
    BatchStatusResponse,
    ErrorResponse,
    SubmitBatchRequest,
    SubmitBatchResponse,
)
from tax_filing.contracts.domain import TransactionStatus
from tax_filing.contracts.errors import CapacityExceededError, IdempotencyConflictError
from tax_filing.services.batches import BatchService, JobNotFoundError

ClientId = Annotated[str, Header(alias=CLIENT_ID_HEADER, pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
IdempotencyKey = Annotated[
    str, Header(alias=IDEMPOTENCY_KEY_HEADER, pattern=r"^[\x20-\x7E]{1,255}$")
]


class IdempotencyKeyMissingError(Exception):
    """A submission came without an `Idempotency-Key` header."""


class _IdempotentRoute(APIRoute):
    """Refuses a missing key before FastAPI reads the body, whose errors would come first."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def require_key(request: Request) -> Response:
            if IDEMPOTENCY_KEY_HEADER not in request.headers:
                raise IdempotencyKeyMissingError
            return await handle(request)

        return require_key


def create_router(batches: BatchService) -> APIRouter:
    submissions = APIRouter(route_class=_IdempotentRoute)

    @submissions.post(
        BATCHES_PATH,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            400: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    async def submit_batch(
        body: SubmitBatchRequest,
        response: Response,
        client_id: ClientId,
        idempotency_key: IdempotencyKey,
    ) -> SubmitBatchResponse:
        """Accept a batch for background filing."""
        job, replayed = await batches.submit(
            client_id, [tx.to_domain() for tx in body.transactions], idempotency_key
        )
        response.headers["Location"] = presenters.status_url(job.job_id)
        if replayed:
            response.headers[IDEMPOTENCY_REPLAYED_HEADER] = "true"
        return presenters.submission(job)

    router = APIRouter(tags=["filing batches"])
    router.include_router(submissions)

    @router.get(BATCHES_PATH + "/{job_id}", responses={404: {"model": ErrorResponse}})
    async def get_batch(
        job_id: str,
        client_id: ClientId,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
        offset: Annotated[int, Query(ge=0)] = 0,
        status: Annotated[TransactionStatus | None, Query()] = None,
    ) -> BatchStatusResponse:
        """Progress, totals and one page of transactions."""
        job = await batches.get(client_id, job_id)
        return presenters.batch_status(job, status=status, limit=limit, offset=offset)

    return router


def add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(JobNotFoundError)
    async def not_found(_: Request, __: JobNotFoundError) -> JSONResponse:
        return _error(404, "job_not_found", "no such filing job")

    @app.exception_handler(IdempotencyKeyMissingError)
    async def key_missing(_: Request, __: IdempotencyKeyMissingError) -> JSONResponse:
        return _error(
            400, "idempotency_key_missing", f"the {IDEMPOTENCY_KEY_HEADER} header is required"
        )

    @app.exception_handler(IdempotencyConflictError)
    async def conflict(_: Request, __: IdempotencyConflictError) -> JSONResponse:
        return _error(
            409, "idempotency_conflict", "idempotency key was already used for a different batch"
        )

    @app.exception_handler(CapacityExceededError)
    async def over_capacity(_: Request, error: CapacityExceededError) -> JSONResponse:
        return _error(
            503,
            "capacity_exceeded",
            "too many transactions are waiting to be filed; retry later",
            headers={"Retry-After": str(error.retry_after)},
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, error: RequestValidationError) -> Response:
        try:
            return await request_validation_exception_handler(request, error)
        except ValueError:
            # The standard body echoes the input, which may not be encodable (NaN, lone
            # surrogates). Same body without the echo.
            detail: list[dict[str, Any]] = [
                {k: v for k, v in item.items() if k in ("type", "loc", "msg")}
                for item in error.errors()
            ]
            return Response(
                json.dumps({"detail": jsonable_encoder(detail)}),  # escapes non-ASCII
                status_code=422,
                media_type="application/json",
            )


def _error(
    status_code: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        ErrorResponse(code=code, message=message).model_dump(),
        status_code=status_code,
        headers=headers,
    )
