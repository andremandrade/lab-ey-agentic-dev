"""P3 concurrency, P4 retries, P5 throttling, P6 circuit, P7 fairness.

Timing assertions are lower bounds only, measured on the fake partner's own clock. Waits that must
not elapse use `FOREVER`; a full-jitter backoff drawn from it is shorter than the test timeout with
a probability of about 5 in a million.
"""

import asyncio

import pytest

from tax_filing.contracts.api import BatchStatusResponse, TransactionOut
from tax_filing.contracts.domain import FailureCode, JobStatus
from tax_filing.contracts.errors import PartnerTransientError
from tests.fakes import (
    SUCCEED,
    Call,
    FakePartner,
    Step,
    block,
    fail,
    hang,
    reject,
    throttle,
    unavailable,
)
from tests.support import FOREVER, Service, running, settings, settle, tx

# Event loop timers may fire this much early.
TIMER_SLACK = 0.002


def gap(earlier: Call, later: Call) -> float:
    """Seconds from the end of one partner call to the start of another."""
    assert earlier.finished_at is not None
    return later.started_at - earlier.finished_at + TIMER_SLACK


async def run_each(service: Service, *ids: str) -> list[BatchStatusResponse]:
    """One single-transaction job per id, all at once."""
    jobs = [await service.submit(tx(i)) for i in ids]
    return [await service.finished(job.job_id) for job in jobs]


def only_item(job: BatchStatusResponse) -> TransactionOut:
    [item] = job.transactions.items
    return item


# --- P3 -------------------------------------------------------------------------------------


async def test_p3_concurrency_limit_spans_all_jobs() -> None:
    """P3: never more than partner_max_concurrency calls, and the slots do get used."""
    gate = asyncio.Event()
    partner = FakePartner(default=block(gate))
    async with running(partner, settings(partner_max_concurrency=3)) as service:
        jobs = [await service.submit(*(tx(f"j{j}-{i}") for i in range(4))) for j in range(5)]
        await partner.wait_until(lambda: len(partner.in_flight) == 3)
        await settle()
        assert len(partner.calls) == 3

        gate.set()
        for job in jobs:
            assert (await service.finished(job.job_id)).status is JobStatus.COMPLETED

    assert len(partner.calls) == 20
    assert partner.max_in_flight == 3


async def test_p3_retries_respect_the_concurrency_limit() -> None:
    """P3: a retry needs a slot like any first call."""
    partner = FakePartner()
    ids = [f"t{i}" for i in range(12)]
    for name in ids:
        partner.script(name, unavailable(), unavailable())
    async with running(partner, settings(partner_max_concurrency=2)) as service:
        assert (await service.run(*map(tx, ids))).status is JobStatus.COMPLETED

    assert len(partner.calls) == 36
    assert partner.max_in_flight <= 2


async def test_p3_no_slot_is_held_while_backing_off() -> None:
    """P3: with a single slot, a transaction in backoff does not stop another job."""
    partner = FakePartner()
    partner.script("flaky", unavailable())
    config = settings(partner_max_concurrency=1, backoff_base=FOREVER, backoff_max=FOREVER)
    async with running(partner, config) as service:
        flaky = await service.submit(tx("flaky"))
        await partner.wait_for_calls(1)

        assert (await service.run(tx("other"))).status is JobStatus.COMPLETED
        assert (await service.status(flaky.job_id)).progress.pending == 1


# --- P4 -------------------------------------------------------------------------------------


async def test_p4_rejection_is_not_retried() -> None:
    """P4: partner_rejected with the partner's code, after a single call."""
    partner = FakePartner()
    partner.script("t1", reject("EXEMPT", "not taxable"))
    async with running(partner) as service:
        item = only_item(await service.run(tx("t1")))

    assert item.error is not None
    assert item.error.code is FailureCode.PARTNER_REJECTED
    assert item.error.partner_code == "EXEMPT"
    assert not item.error.retryable
    assert item.attempts == len(partner.calls) == 1


@pytest.mark.parametrize(
    "step", [unavailable(), throttle(), throttle(0), hang(), fail(PartnerTransientError("?"))]
)
async def test_p4_transient_failure_is_retried(step: Step) -> None:
    """P4: transient errors and timeouts are retried and all calls are counted."""
    partner = FakePartner()
    partner.script("t1", step, step)
    async with running(partner, settings(partner_timeout=0.02)) as service:
        job = await service.run(tx("t1"))

    assert job.status is JobStatus.COMPLETED
    assert only_item(job).attempts == len(partner.calls) == 3


@pytest.mark.parametrize(
    ("steps", "code"),
    [
        ([throttle(), hang(), unavailable()], FailureCode.PARTNER_UNAVAILABLE),
        ([unavailable(), throttle(), hang()], FailureCode.PARTNER_TIMEOUT),
        ([hang(), unavailable(), throttle()], FailureCode.PARTNER_THROTTLED),
    ],
    ids=lambda value: value.value if isinstance(value, FailureCode) else "",
)
async def test_p4_last_error_decides_when_exhausted(steps: list[Step], code: FailureCode) -> None:
    """P4: exactly partner_max_attempts calls, then a retryable failure."""
    partner = FakePartner()
    partner.script("t1", *steps)
    async with running(partner, settings(partner_timeout=0.02)) as service:
        job = await service.run(tx("t1"))

    item = only_item(job)
    assert job.status is JobStatus.FAILED
    assert item.error is not None
    assert item.error.code is code
    assert item.error.retryable
    assert item.error.partner_code is None
    assert item.attempts == len(partner.calls) == 3


async def test_p4_rejection_after_a_transient_failure() -> None:
    """P4: a retry that gets rejected ends as a rejection, with both calls counted."""
    partner = FakePartner()
    partner.script("t1", unavailable(), reject("LATE"))
    async with running(partner) as service:
        item = only_item(await service.run(tx("t1")))

    assert item.error is not None
    assert item.error.partner_code == "LATE"
    assert item.attempts == 2


async def test_p4_timeout_applies_to_each_call_and_cancels_it() -> None:
    """P4: a hanging call is abandoned, but not before partner_timeout."""
    partner = FakePartner()
    partner.script("t1", hang())
    async with running(partner, settings(partner_timeout=0.05)) as service:
        await service.run(tx("t1"))

    first, second = partner.calls
    assert first.cancelled
    assert second.started_at - first.started_at + TIMER_SLACK >= 0.05


async def test_p4_backoff_is_capped() -> None:
    """P4: backoff_max bounds the wait however large the exponential term is."""
    partner = FakePartner()
    partner.script("t1", *[unavailable()] * 5)
    config = settings(partner_max_attempts=6, backoff_base=FOREVER, backoff_max=0.001)
    async with running(partner, config) as service:
        assert (await service.run(tx("t1"))).status is JobStatus.COMPLETED


async def test_p4_backoff_has_jitter() -> None:
    """P4: transactions that failed in order do not come back in that same order."""
    partner = FakePartner()
    ids = [f"t{i}" for i in range(30)]
    for name in ids:
        partner.script(name, unavailable())
    config = settings(
        partner_max_concurrency=30, max_concurrent_jobs=30, backoff_base=0.1, backoff_max=0.1
    )
    async with running(partner, config) as service:
        await run_each(service, *ids)

    seen: set[str] = set()
    first_calls: list[str] = []
    retries: list[str] = []
    for name in partner.called_ids:
        (retries if name in seen else first_calls).append(name)
        seen.add(name)
    # Equal by chance with probability 1/30!.
    assert retries != first_calls


async def test_p4_backoff_grows_exponentially() -> None:
    """P4: later waits exceed anything a constant window could produce."""
    partner = FakePartner()
    ids = [f"t{i}" for i in range(50)]
    for name in ids:
        partner.script(name, *[unavailable()] * 8)
    config = settings(
        partner_max_attempts=9,
        partner_max_concurrency=50,
        max_concurrent_jobs=50,
        backoff_base=0.002,
        backoff_max=FOREVER,
    )
    async with running(partner, config) as service:
        await run_each(service, *ids)

    # The window grows from 2 to 256 ms. Without growth no wait could exceed 2 ms; here the chance
    # that none of the 50 last waits exceeds 100 ms is 0.4**50.
    last_waits = [gap(*partner.calls_for(name)[-2:]) for name in ids]
    assert max(last_waits) >= 0.1


# --- P5 -------------------------------------------------------------------------------------


async def test_p5_throttling_pauses_calls_of_every_job() -> None:
    """P5: a call that was already waiting for the slot must respect the pause as well."""
    gate = asyncio.Event()
    partner = FakePartner()
    partner.script("throttled", block(gate, then=throttle(0.15)))
    async with running(partner, settings(partner_max_concurrency=1)) as service:
        throttled = await service.submit(tx("throttled"))
        await partner.wait_for_calls(1)
        others = [await service.submit(tx(f"t{i}")) for i in range(3)]
        await settle()
        gate.set()
        first = await service.finished(throttled.job_id)
        rest = [await service.finished(job.job_id) for job in others]

    assert len(partner.calls) == 5
    assert all(gap(partner.calls[0], call) >= 0.15 for call in partner.calls[1:])
    # The pause is not a failure of those that waited for it.
    assert only_item(first).attempts == 2
    assert [only_item(job).attempts for job in rest] == [1, 1, 1]


async def test_p5_shorter_pause_does_not_cut_a_longer_one_short() -> None:
    """P5: each throttle is honoured in full when several calls get throttled."""
    gates = [asyncio.Event(), asyncio.Event()]
    partner = FakePartner()
    partner.script("long", block(gates[0], then=throttle(0.2)))
    partner.script("short", block(gates[1], then=throttle(0.001)))
    async with running(partner) as service:
        jobs = [await service.submit(tx(i)) for i in ("long", "short")]
        await partner.wait_for_calls(2)
        gates[0].set()
        await partner.wait_until(lambda: len(partner.in_flight) == 1)
        await asyncio.sleep(0.01)  # let the service take note of the long pause first
        gates[1].set()
        for job in jobs:
            await service.finished(job.job_id)

    [long] = [c for c in partner.calls_for("long")[:1]]
    assert len(partner.calls) == 4
    assert all(gap(long, call) >= 0.2 for call in partner.calls[2:])


async def test_p5_throttling_without_retry_after_pauses_nobody_else() -> None:
    """P5: without a retry_after there is only the transaction's own backoff."""
    partner = FakePartner()
    partner.script("throttled", throttle(None))
    config = settings(backoff_base=FOREVER, backoff_max=FOREVER)
    async with running(partner, config) as service:
        await service.submit(tx("throttled"))
        await partner.wait_for_calls(1)
        await settle()
        assert (await service.run(tx("other"))).status is JobStatus.COMPLETED


# --- P6 -------------------------------------------------------------------------------------

COOLDOWN = 0.1


async def open_circuit(service: Service, partner: FakePartner) -> None:
    """Open a circuit with threshold 2 using two calls of a job that then fails."""
    partner.script("opener", unavailable(), unavailable())
    job = await service.run(tx("opener"))
    assert job.status is JobStatus.FAILED
    assert len(partner.calls) == 2


circuit_settings = settings(
    partner_max_attempts=2,
    circuit_failure_threshold=2,
    circuit_cooldown=COOLDOWN,
    partner_timeout=0.02,
)
# For tests whose calls block on a gate and must not time out.
patient_circuit_settings = circuit_settings.model_copy(update={"partner_timeout": FOREVER})


@pytest.mark.parametrize("step", [unavailable(), throttle(), hang()])
async def test_p6_consecutive_failures_across_jobs_open_the_circuit(step: Step) -> None:
    """P6: any kind of transient failure counts; later calls wait instead of failing."""
    partner = FakePartner()
    config = settings(
        partner_max_attempts=1,
        partner_timeout=0.02,
        circuit_failure_threshold=3,
        circuit_cooldown=COOLDOWN,
    )
    for name in ("f1", "f2", "f3"):
        partner.script(name, step)
    async with running(partner, config) as service:
        for name in ("f1", "f2", "f3"):
            assert (await service.run(tx(name))).status is JobStatus.FAILED
        job = await service.run(tx("ok"))

    assert job.status is JobStatus.COMPLETED
    assert only_item(job).attempts == 1
    assert gap(partner.calls[2], partner.calls[3]) >= COOLDOWN


@pytest.mark.parametrize("answer", [SUCCEED, reject()], ids=["success", "rejection"])
async def test_p6_an_answer_resets_the_count(answer: Step) -> None:
    """P6: only consecutive failures count, and fewer than the threshold do not open it."""
    partner = FakePartner()
    config = settings(partner_max_attempts=1, circuit_failure_threshold=3, circuit_cooldown=FOREVER)
    async with running(partner, config) as service:
        for i, step in enumerate([unavailable(), unavailable(), answer] * 3):
            partner.script(f"t{i}", step)
            await service.run(tx(f"t{i}"))

    assert len(partner.calls) == 9


async def test_p6_unexpected_exception_does_not_count() -> None:
    """P6: threshold - 1 failures plus an unexpected exception leave the circuit closed."""
    partner = FakePartner()
    partner.script("f1", unavailable())
    partner.script("crash", fail(RuntimeError()))
    config = settings(partner_max_attempts=1, circuit_failure_threshold=2, circuit_cooldown=FOREVER)
    async with running(partner, config) as service:
        for name in ("f1", "crash", "ok"):
            await service.run(tx(name))

    assert partner.called_ids == ["f1", "crash", "ok"]


async def test_p6_unexpected_exception_does_not_reset_the_count() -> None:
    """P6: failures before and after an unexpected exception are still consecutive."""
    partner = FakePartner()
    partner.script("f1", unavailable())
    partner.script("crash", fail(RuntimeError()))
    partner.script("f2", unavailable())
    config = settings(
        partner_max_attempts=1, circuit_failure_threshold=2, circuit_cooldown=COOLDOWN
    )
    async with running(partner, config) as service:
        for name in ("f1", "crash", "f2", "ok"):
            await service.run(tx(name))

    assert partner.called_ids == ["f1", "crash", "f2", "ok"]
    assert gap(partner.calls[2], partner.calls[3]) >= COOLDOWN


async def test_p6_one_probe_at_a_time_and_success_closes() -> None:
    """P6: after the cooldown one call goes out; its success releases the others."""
    gate = asyncio.Event()
    partner = FakePartner(default=block(gate))
    async with running(partner, patient_circuit_settings) as service:
        await open_circuit(service, partner)
        jobs = [await service.submit(tx(f"t{i}")) for i in range(5)]

        await partner.wait_for_calls(3)
        await settle()
        assert len(partner.calls) == 3, "a second call started before the probe was answered"
        gate.set()
        done = [await service.finished(job.job_id) for job in jobs]

    assert gap(partner.calls[1], partner.calls[2]) >= COOLDOWN
    # Waiting for the circuit used up no attempts.
    assert [only_item(job).attempts for job in done] == [1] * 5


async def test_p6_rejected_probe_closes_the_circuit() -> None:
    """P6: a rejection is an answer: afterwards calls run side by side again."""
    gate = asyncio.Event()
    partner = FakePartner(default=block(gate))
    partner.script("probe", reject())
    async with running(partner, patient_circuit_settings) as service:
        await open_circuit(service, partner)
        await service.run(tx("probe"))
        for name in ("a", "b"):
            await service.submit(tx(name))
        await partner.wait_until(lambda: len(partner.in_flight) == 2)


@pytest.mark.parametrize("step", [unavailable(), throttle(), hang()])
async def test_p6_failed_probe_restarts_the_cooldown(step: Step) -> None:
    """P6: a single failed probe is enough to wait for another full cooldown."""
    partner = FakePartner()
    partner.script("probe", step)
    async with running(partner, circuit_settings) as service:
        await open_circuit(service, partner)
        job = await service.run(tx("probe"))

    assert only_item(job).attempts == 2
    _, last_failure, probe, second_probe = partner.calls
    assert gap(last_failure, probe) >= COOLDOWN
    assert gap(probe, second_probe) >= COOLDOWN


async def test_p6_next_waiting_call_replaces_a_crashed_probe() -> None:
    """P6: an unexpected exception is no answer: one new probe follows, the circuit stays open."""
    crash_gate, gate = asyncio.Event(), asyncio.Event()
    partner = FakePartner(default=block(gate))
    partner.script("crash", block(crash_gate, then=fail(RuntimeError())))
    async with running(partner, patient_circuit_settings) as service:
        await open_circuit(service, partner)
        crashed = await service.submit(tx("crash"))
        await partner.wait_for_calls(3)
        jobs = [await service.submit(tx(f"t{i}")) for i in range(3)]
        await settle()
        crash_gate.set()

        await partner.wait_for_calls(4)
        await settle()
        assert len(partner.calls) == 4
        gate.set()
        for job in jobs:
            assert (await service.finished(job.job_id)).status is JobStatus.COMPLETED
        error = only_item(await service.finished(crashed.job_id)).error
        assert error is not None
        assert error.code is FailureCode.INTERNAL_ERROR


# --- P7 -------------------------------------------------------------------------------------


async def test_p7_huge_batch_does_not_block_a_later_small_one() -> None:
    """P7: the small batch gets a slot long before the huge one is through."""
    ids = [f"huge-{i}" for i in range(60)]
    gates = {name: asyncio.Event() for name in ids}
    partner = FakePartner()
    for name, gate in gates.items():
        partner.script(name, block(gate))
    async with running(partner, settings(partner_max_concurrency=2)) as service:
        huge = await service.submit(*map(tx, ids))
        await partner.wait_until(lambda: len(partner.in_flight) == 2)
        small = await service.submit(tx("small"))
        await settle()

        # Free one slot at a time and see who gets it.
        while not partner.calls_for("small"):
            assert len(partner.calls) < len(ids), "the huge batch took every slot"
            started = len(partner.calls)
            gates[partner.in_flight[0].transaction.transaction_id].set()
            await partner.wait_for_calls(started + 1)

        assert (await service.finished(small.job_id)).status is JobStatus.COMPLETED
        assert (await service.status(huge.job_id)).status is JobStatus.PROCESSING


async def test_p7_no_more_than_max_concurrent_jobs_progress() -> None:
    """P7: a job beyond the limit waits for one to finish, then runs."""
    gate = asyncio.Event()
    partner = FakePartner()
    partner.script("first", block(gate))
    async with running(partner, settings(max_concurrent_jobs=1)) as service:
        await service.submit(tx("first"))
        await partner.wait_for_calls(1)
        second = await service.submit(tx("second"))
        await settle()
        assert partner.called_ids == ["first"]

        gate.set()
        assert (await service.finished(second.job_id)).status is JobStatus.COMPLETED
