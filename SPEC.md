# Accounting App

This is a FastAPI application that provides an API of accounting service.

## Requirements

### Batch tax calculation and filing

Enterprise clients submit batches of commercial transactions. The service calculates and files the taxes with
an external tax authority partner in the background. Source: [tasks/00-start.md](tasks/00-start.md). Detailed,
testable rules (H1-H4, P1-P9): [docs/contracts/00-tax-calc-in-batch.md](docs/contracts/00-tax-calc-in-batch.md).

#### API

| Capability | Endpoint |
|---|---|
| Submit a filing batch | `POST /v1/filing-batches` |
| Check progress and results | `GET /v1/filing-batches/{job_id}` |

- Every request identifies the client with the `X-Client-Id` header. A client only sees its own jobs.
- A batch has 1 to 10,000 transactions, each with a `transaction_id` (unique in the batch), a `jurisdiction`
  (such as `DE` or `US-CA`) and an `amount`.
- A submission is acknowledged with 202 and a job identifier, without waiting for the partner.
- An invalid batch is rejected as a whole (422); nothing is stored or filed.
- The status shows progress, submitted and filed amounts, total tax, and a page of transactions, each with its
  result or the reason it failed. It can be filtered by transaction status.

#### No double filing

- The `Idempotency-Key` header is required to submit a batch. A missing key is a 400; a malformed one a 422.
- Same key and same content: the original job is returned. Same key and different content: 409.
- A transaction that was already filed for a client is never filed again, whichever batch it comes in: its
  original receipt is reused. If its amount or jurisdiction changed, it fails as a conflict.
- To retry failed transactions, submit them again with a new key.

#### Partial failures

- One transaction's failure never affects the others in the batch.
- A job ends as `completed`, `completed_with_errors` or `failed` (no transaction succeeded).
- Each failure has a code, a message, and whether resubmitting it unchanged may succeed.

#### Partner protection and resilience

- The number of simultaneous partner calls is limited across all jobs (default 8).
- Temporary failures and timeouts are retried with exponential backoff and jitter (default 5 calls in total).
  Rejections are not retried.
- When the partner throttles, all calls pause for as long as it asks. After repeated failures, calls stop and a
  single probe checks whether the partner has recovered.

#### Financial accuracy

- All amounts and taxes have exactly two decimals and are calculated with decimal arithmetic, never floats.
- Amounts are sent and returned as JSON strings (`"1250.00"`). An amount must be positive; one with more than two
  decimals is rejected, not rounded.
- The partner calculates the tax; totals are exact sums of the individual figures.

#### Peak load

- Unfinished work is limited (default 100,000 transactions). Beyond that, new batches get 503 with `Retry-After`;
  repeated submissions and status checks are still answered.
- Large batches do not block smaller ones: up to 16 jobs (default) progress side by side. Beyond that, new jobs wait
  for one to finish.
- Measured results: [reports/performance.md](reports/performance.md).

### Assumptions

- The partner recognises a repeated filing key and does not file it twice. Retrying after a timeout depends on it.
- All amounts are in a single currency; the API has no currency field.

### Not covered yet

- Durable storage: jobs and filing records are kept in memory and are lost on restart.
- Running more than one process: all limits and locks are per process.
- Client authentication: `X-Client-Id` is trusted.
- The real partner integration: the partner is simulated.
