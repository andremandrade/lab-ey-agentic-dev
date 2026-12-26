"""H1 submission, H2 idempotency, H3 backpressure."""

import asyncio
from typing import Any

import pytest

from tax_filing.adapters.memory import InMemoryJobRepository
from tax_filing.contracts.api import (
    BATCHES_PATH,
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENCY_REPLAYED_HEADER,
    MAX_BATCH_SIZE,
    SubmitBatchResponse,
)
from tax_filing.contracts.domain import JobStatus
from tests.fakes import WAIT, FakePartner, block, hang, reject, unavailable
from tests.support import error_code, running, settings, settle, tx

# --- H1 -------------------------------------------------------------------------------------


async def test_h1_accepts_without_waiting_for_the_partner() -> None:
    """H1: 202 while the partner has not answered a single call."""
    partner = FakePartner(default=hang())
    async with running(partner) as service:
        response = await service.post_batch(tx("t1"), tx("t2"))

        assert response.status_code == 202
        body = SubmitBatchResponse.model_validate_json(response.content)
        assert body.total_transactions == 2
        assert not body.status.is_terminal
        assert body.status_url == f"{BATCHES_PATH}/{body.job_id}"
        assert response.headers["Location"] == body.status_url
        assert (await service.status(body.job_id)).job_id == body.job_id


def _one(**changes: object) -> dict[str, Any]:
    return {"transactions": [tx("ok"), {**tx("t1"), **changes}]}


INVALID_BODIES: dict[str, object] = {
    "zero amount": _one(amount="0"),
    "negative amount": _one(amount="-1.00"),
    "three decimals": _one(amount="1.001"),
    "too many digits": _one(amount="10000000000000000.00"),
    "not a number": _one(amount="ten"),
    "NaN": _one(amount="NaN"),
    "infinite": _one(amount="Infinity"),
    "JSON integer amount": _one(amount=10),
    "JSON float amount": _one(amount=10.5),
    "null amount": _one(amount=None),
    "malformed jurisdiction": _one(jurisdiction="usa"),
    "malformed transaction id": _one(transaction_id="a b"),
    "empty transaction id": _one(transaction_id=""),
    "too long transaction id": _one(transaction_id="x" * 129),
    "unknown transaction field": _one(currency="EUR"),
    "missing field": {"transactions": [{"transaction_id": "t1", "amount": "1.00"}]},
    "duplicate ids": {"transactions": [tx("t1"), tx("t1")]},
    "duplicate ids, different content": {"transactions": [tx("t1"), tx("t1", "2.00")]},
    "unknown batch field": {"transactions": [tx("t1")], "priority": "high"},
    "empty batch": {"transactions": []},
    "oversized batch": {"transactions": [tx(f"t{i}") for i in range(MAX_BATCH_SIZE + 1)]},
    "no transactions": {},
    "not an object": [tx("t1")],
}


@pytest.mark.parametrize("body", INVALID_BODIES.values(), ids=INVALID_BODIES.keys())
async def test_h1_schema_violation_rejects_the_whole_batch(body: object) -> None:
    """H1: 422, and nothing is stored or filed, not even the valid transactions."""
    partner = FakePartner()
    repository = InMemoryJobRepository()
    async with running(partner, repository=repository) as service:
        response = await service.post(body, key="k")
        assert response.status_code == 422
        assert await repository.list_incomplete() == []

        # The key was not consumed, and only this batch reaches the partner.
        accepted = await service.post_batch(tx("sentinel"), key="k")
        assert accepted.status_code == 202
        assert IDEMPOTENCY_REPLAYED_HEADER not in accepted.headers
        await service.finished(accepted.json()["job_id"])

    assert partner.called_ids == ["sentinel"]


async def test_h1_accepts_the_largest_batch() -> None:
    """H1: exactly MAX_BATCH_SIZE transactions is still valid."""
    async with running(FakePartner(default=hang())) as service:
        job = await service.submit(*(tx(f"t{i}") for i in range(MAX_BATCH_SIZE)))
        assert job.total_transactions == MAX_BATCH_SIZE


BAD_CLIENT_IDS = [None, "", "a b", "a/b", "é", "x" * 129]


@pytest.mark.parametrize("client", BAD_CLIENT_IDS)
async def test_client_id_is_required_and_validated_on_submit(client: str | None) -> None:
    """HTTP: missing or malformed X-Client-Id is 422, and nothing is filed."""
    repository = InMemoryJobRepository()
    async with running(FakePartner(default=hang()), repository=repository) as service:
        response = await service.post({"transactions": [tx("t1")]}, client=client, key="k")
        assert response.status_code == 422
        assert await repository.list_incomplete() == []


@pytest.mark.parametrize("client", ["x", "x" * 128, "Az09._:-"])
async def test_client_id_accepts_the_documented_alphabet(client: str) -> None:
    """HTTP: X-Client-Id is 1-128 chars of [A-Za-z0-9._:-]."""
    async with running(FakePartner()) as service:
        assert (await service.run(tx("t1"), client=client)).status is JobStatus.COMPLETED


# --- H2 -------------------------------------------------------------------------------------


MISSING_KEY_REQUESTS: dict[str, tuple[object, str | None]] = {
    "valid request": ({"transactions": [tx("t1")]}, "acme"),
    "missing client id": ({"transactions": [tx("t1")]}, None),
    "malformed client id": ({"transactions": [tx("t1")]}, "a b"),
    "malformed JSON": (b'{"transactions": [', "acme"),
    "no body": (b"", "acme"),
    **{name: (body, "acme") for name, body in INVALID_BODIES.items()},
}


@pytest.mark.parametrize(
    ("body", "client"), MISSING_KEY_REQUESTS.values(), ids=MISSING_KEY_REQUESTS.keys()
)
async def test_h2_missing_key_is_a_bad_request(body: object, client: str | None) -> None:
    """H2: 400 whatever else is wrong with the request, and nothing is stored or filed."""
    partner = FakePartner()
    repository = InMemoryJobRepository()
    async with running(partner, repository=repository) as service:
        response = await service.post(body, client=client, key=None)

        assert response.status_code == 400
        assert error_code(response) == "idempotency_key_missing"
        assert await repository.list_incomplete() == []
        # Only this batch reaches the partner.
        await service.run(tx("sentinel"))

    assert partner.called_ids == ["sentinel"]


async def test_h2_missing_key_is_a_bad_request_at_full_capacity() -> None:
    """H2: 400, not 503: waiting would not help this client."""
    async with running(
        FakePartner(default=hang()), settings(max_pending_transactions=1)
    ) as service:
        await service.submit(tx("t1"))
        response = await service.post({"transactions": [tx("t2")]}, key=None)
        assert response.status_code == 400


async def test_h2_openapi_documents_the_required_key() -> None:
    """H2: the generated documentation marks the header as required."""
    async with running(FakePartner()) as service:
        operation = (await service.openapi())["paths"][BATCHES_PATH]["post"]

    [header] = [
        parameter
        for parameter in operation["parameters"]
        if parameter["in"] == "header"
        and parameter["name"].lower() == IDEMPOTENCY_KEY_HEADER.lower()
    ]
    assert header["required"] is True


async def test_h2_openapi_documents_the_missing_key_response() -> None:
    """H2: the 400 is documented, with the body it really has."""
    async with running(FakePartner()) as service:
        operation = (await service.openapi())["paths"][BATCHES_PATH]["post"]

    schema = operation["responses"]["400"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/ErrorResponse"}


async def test_h2_replay_returns_the_original_job() -> None:
    """H2: an identical resend is the same job and is not filed again."""
    partner = FakePartner()
    async with running(partner) as service:
        first = await service.post_batch(tx("t1"), tx("t2"), key="k")
        assert first.status_code == 202
        assert IDEMPOTENCY_REPLAYED_HEADER not in first.headers
        original = SubmitBatchResponse.model_validate_json(first.content)
        await service.finished(original.job_id)

        second = await service.post_batch(tx("t1"), tx("t2"), key="k")

    assert second.status_code == 202
    assert second.headers[IDEMPOTENCY_REPLAYED_HEADER] == "true"
    assert second.headers["Location"] == first.headers["Location"]
    replay = SubmitBatchResponse.model_validate_json(second.content)
    # Everything is the original's, except the status, which is current.
    assert replay == original.model_copy(update={"status": JobStatus.COMPLETED})
    assert sorted(partner.called_ids) == ["t1", "t2"]


async def test_h2_content_identity_ignores_order_and_amount_spelling() -> None:
    """H2: reordered transactions and "10.5" for "10.50" are the same content."""
    async with running(FakePartner()) as service:
        first = await service.submit(tx("t1", "10.50"), tx("t2", "7.00"), key="k")
        second = await service.post_batch(tx("t2", "7"), tx("t1", "10.5"), key="k")

    assert second.status_code == 202
    assert second.headers[IDEMPOTENCY_REPLAYED_HEADER] == "true"
    assert second.json()["job_id"] == first.job_id


DIFFERENT_CONTENT = {
    "amount": [tx("t1", "100.01"), tx("t2")],
    "jurisdiction": [tx("t1", jurisdiction="GB"), tx("t2")],
    "transaction id": [tx("t3"), tx("t2")],
    "fewer transactions": [tx("t1")],
    "more transactions": [tx("t1"), tx("t2"), tx("t3")],
}


@pytest.mark.parametrize("changed", DIFFERENT_CONTENT.values(), ids=DIFFERENT_CONTENT.keys())
async def test_h2_same_key_different_content_conflicts(changed: list[dict[str, str]]) -> None:
    """H2: 409, the original job is untouched and nothing new is filed."""
    partner = FakePartner()
    async with running(partner) as service:
        original = await service.run(tx("t1"), tx("t2"), key="k")

        response = await service.post_batch(*changed, key="k")

        assert response.status_code == 409
        assert error_code(response) == "idempotency_conflict"
        await settle()
        assert sorted(partner.called_ids) == ["t1", "t2"]
        assert await service.finished(original.job_id) == original


async def test_h2_same_content_with_a_new_key_retries_only_the_failures() -> None:
    """H2, P2: a new job that reuses filed receipts and calls the partner for the rest."""
    partner = FakePartner()
    partner.script("rejected", reject())
    partner.script("down", *[unavailable()] * 3)
    batch = [tx("filed"), tx("rejected"), tx("down")]
    async with running(partner, settings(partner_max_attempts=3)) as service:
        first = await service.run(*batch, key="one")
        assert first.status is JobStatus.COMPLETED_WITH_ERRORS
        assert [t.attempts for t in first.transactions.items] == [1, 1, 3]

        response = await service.post_batch(*batch, key="two")
        assert response.status_code == 202
        assert IDEMPOTENCY_REPLAYED_HEADER not in response.headers
        second = await service.finished(response.json()["job_id"])

        assert second.job_id != first.job_id
        assert second.status is JobStatus.COMPLETED
        assert [t.attempts for t in second.transactions.items] == [0, 1, 1]
        reused, original = second.transactions.items[0], first.transactions.items[0]
        assert reused.partner_reference == original.partner_reference
        assert len(partner.calls_for("filed")) == 1
        # The first job stays what it was.
        assert await service.finished(first.job_id) == first


async def test_h2_keys_are_scoped_per_client() -> None:
    """H2: two clients may use the same key, for equal or different content."""
    partner = FakePartner()
    async with running(partner) as service:
        ours = await service.run(tx("t1"), client="acme", key="k")
        theirs = await service.run(tx("t1"), client="globex", key="k")
        other = await service.post_batch(tx("t2"), client="initech", key="k")

    assert ours.job_id != theirs.job_id
    assert other.status_code == 202
    assert len({call.filing_key for call in partner.calls_for("t1")}) == 2


@pytest.mark.parametrize("key", ["", "x" * 256, "tab\there", "\x7f", "clé"])
async def test_h2_malformed_key_is_rejected(key: str) -> None:
    """H2: keys are 1-255 printable ASCII characters; otherwise 422 and nothing is stored."""
    repository = InMemoryJobRepository()
    async with running(FakePartner(default=hang()), repository=repository) as service:
        assert (await service.post_batch(tx("t1"), key=key)).status_code == 422
        assert await repository.list_incomplete() == []


@pytest.mark.parametrize("key", ["x", "x" * 255, "a key/with ~!@#$%^&*() symbols"])
async def test_h2_any_printable_ascii_key_works(key: str) -> None:
    """H2: the documented alphabet and maximum length are accepted and deduplicate."""
    async with running(FakePartner()) as service:
        first = await service.submit(tx("t1"), key=key)
        assert (await service.submit(tx("t1"), key=key)).job_id == first.job_id


async def test_h2_concurrent_identical_submissions_yield_one_job() -> None:
    """H2: exactly one is the first acceptance. H3: replays need no capacity of their own."""
    partner = FakePartner()
    # Room for one batch only: a replay must not be refused because its twin took the room.
    async with running(partner, settings(max_pending_transactions=2)) as service:
        responses = await asyncio.gather(
            *(service.post_batch(tx("t1"), tx("t2"), key="k") for _ in range(20))
        )
        assert [r.status_code for r in responses] == [202] * 20
        assert len({r.json()["job_id"] for r in responses}) == 1
        assert sum(IDEMPOTENCY_REPLAYED_HEADER not in r.headers for r in responses) == 1
        await service.finished(responses[0].json()["job_id"])

    assert sorted(partner.called_ids) == ["t1", "t2"]


async def test_h2_replaying_a_failed_job_does_not_file_again() -> None:
    """H2: a replay reports the original failure; it is not a retry."""
    partner = FakePartner()
    partner.script("t1", reject())
    async with running(partner) as service:
        failed = await service.run(tx("t1"), key="k")
        replay = await service.submit(tx("t1"), key="k")
        assert replay.job_id == failed.job_id
        assert replay.status is JobStatus.FAILED

    assert partner.called_ids == ["t1"]


# --- H3 -------------------------------------------------------------------------------------


async def test_h3_full_backlog_refuses_new_batches_until_transactions_finish() -> None:
    """H3: 503 with Retry-After at the limit; nothing stored; capacity frees per transaction."""
    gates = {name: asyncio.Event() for name in ("t1", "t2")}
    partner = FakePartner(default=hang())
    for name, gate in gates.items():
        partner.script(name, block(gate))
    repository = InMemoryJobRepository()
    config = settings(max_pending_transactions=3, capacity_retry_after=17)

    async with running(partner, config, repository=repository) as service:
        await service.submit(tx("t1"), tx("t2"))

        refused = await service.post_batch(tx("t3"), tx("t4"), key="later")
        assert refused.status_code == 503
        assert error_code(refused) == "capacity_exceeded"
        assert refused.headers["Retry-After"] == "17"
        assert len(await repository.list_incomplete()) == 1

        # One of the two finishing is enough: the job itself is still running.
        gates["t1"].set()
        async with asyncio.timeout(WAIT):
            while True:
                accepted = await service.post_batch(tx("t3"), tx("t4"), key="later")
                if accepted.status_code != 503:
                    break
                await asyncio.sleep(0.002)
        assert accepted.status_code == 202
        assert IDEMPOTENCY_REPLAYED_HEADER not in accepted.headers


async def test_h3_a_batch_may_fill_the_backlog_exactly() -> None:
    """H3: only exceeding the limit is refused."""
    async with running(
        FakePartner(default=hang()), settings(max_pending_transactions=3)
    ) as service:
        assert (await service.post_batch(tx("a"), tx("b"), tx("c"), tx("d"))).status_code == 503
        assert (await service.post_batch(tx("a"), tx("b"))).status_code == 202
        assert (await service.post_batch(tx("c"))).status_code == 202
        assert (await service.post_batch(tx("d"))).status_code == 503


async def test_h3_replays_and_conflicts_are_answered_at_full_capacity() -> None:
    """H3: a client retrying an accepted batch never sees 503."""
    async with running(
        FakePartner(default=hang()), settings(max_pending_transactions=1)
    ) as service:
        job = await service.submit(tx("t1"), key="k")

        replay = await service.post_batch(tx("t1"), key="k")
        assert replay.status_code == 202
        assert replay.json()["job_id"] == job.job_id
        conflict = await service.post_batch(tx("t2"), key="k")
        assert conflict.status_code == 409


async def test_h3_concurrent_submissions_cannot_overshoot_the_limit() -> None:
    """H3: the check and the reservation are one step."""
    async with running(
        FakePartner(default=hang()), settings(max_pending_transactions=3)
    ) as service:
        responses = await asyncio.gather(*(service.post_batch(tx(f"t{i}")) for i in range(10)))

    assert sorted(r.status_code for r in responses) == [202] * 3 + [503] * 7
