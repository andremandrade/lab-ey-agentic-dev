# Performance and concurrency results

Measured on 2026-12-26 at commit `667655f` (branch `feat/00-tax-calc-in-batch`).

**These figures come from a simulated partner** that answers every call in 50 ms, in-memory storage and one
process on a laptop. They show how the service behaves, not what production will achieve: there, the partner's
real latency and concurrency limit, and a real database, will decide.

## Summary

- A 10,000-transaction batch is accepted in about 0.1 s.
- With a healthy partner, filing runs at 85-97% of the maximum the partner limit allows (73% when 20% of calls
  fail). The limit was never exceeded.
- No transaction was filed twice, with duplicate submissions or with an unstable partner.
- The test suite passed 10 times out of 10.

## Environment

AMD Ryzen 7 5800H (16 threads), 15 GB RAM, WSL2 (Linux 6.6), Python 3.12.13. Default settings unless stated:
8 simultaneous partner calls, 16 jobs side by side. Durations use a monotonic clock.

## Over HTTP, real server

One uvicorn process on localhost and one client sending requests in sequence, after submitting five batches of
10,000 transactions (50,000 waiting).

| Measurement | Samples | Median | Max |
|---|---|---|---|
| Accept a 10,000-transaction batch | 5 | 100 ms | 106 ms |
| Resend one of those batches (same key) | 5 | 105 ms | 113 ms |
| Status of a 10,000-transaction job, 100 items | 50 | 4 ms | 4 ms |
| 2-transaction batch, from submission to completion | 5 | 1,085 ms | 1,093 ms |

Sustained filing rate: 2,224 transactions in 15.1 s, **148 per second**. The maximum is 160 (8 calls / 50 ms).

An earlier run, before `Idempotency-Key` became required, gave the same 148 per second. In it, a 2-transaction
batch behind a single 10,000-transaction batch finished in 0.26 s (one sample).

## Concurrency

In-process HTTP client, five jobs submitted at once. The five scenarios ran in parallel as separate processes.
Peak is the highest number of partner calls in flight at any moment.

| Scenario | Limit | Peak | Transactions | Time | Rate | Maximum |
|---|---|---|---|---|---|---|
| Steady | 1 | 1 | 200 | 10.32 s | 19/s | 20/s |
| Steady | 8 | 8 | 1,250 | 8.41 s | 149/s | 160/s |
| Steady | 32 | 32 | 5,000 | 9.17 s | 545/s | 640/s |
| Each batch submitted 10 times at once | 8 | 8 | 500 | 3.41 s | 147/s | 160/s |
| 20% of partner calls fail | 8 | 8 | 1,000 | 8.59 s | 116/s | 160/s |

- **Duplicates:** 50 submissions of 5 batches created 5 jobs and exactly 500 partner calls, one per transaction.
- **Unstable partner:** all 1,000 transactions succeeded, using 1,277 partner calls. The retries are why fewer
  transactions finish per second. Backoff was shortened for this run (base 0.05 s, maximum 1 s), so with the
  default settings retries take longer.
- **Double filing:** in every scenario, no transaction was filed more than once.

## Stability

| Check | Result |
|---|---|
| Full suite (203 tests), 10 rounds, two at a time | 10 of 10 passed, no flaky tests |
| Previous version of the suite (181 tests), 8 rounds | 8 of 8 passed |
| Circuit breaker: cancelled probe, cancelled waiting calls | Recovers; no partner slot lost |

The circuit breaker check was a separate script, run before the `Idempotency-Key` change, which did not touch
that code. It is not part of the test suite.

## What limits performance

- **Partner limit.** Throughput is roughly `TAX_FILING_PARTNER_MAX_CONCURRENCY` / partner latency. At 148 per
  second, a 10,000-transaction batch alone takes about 68 s, and a full backlog of 100,000 about 11 minutes.
- **Small batches under load.** Active jobs share the partner's slots, so a small batch waits longer the more
  large jobs are active: 0.26 s behind one, about 1.1 s behind five. When 16 jobs are already active, a new one
  does not start until one of them finishes, which can take minutes if they are all large.

## Not measured

- Many clients at the same time, or requests over a real network.
- Memory use, and runs longer than about a minute.
- Partner latency other than 50 ms, or an outage at full load.
- A durable database, or more than one process.

The measurement scripts were temporary and are not in the repository.
