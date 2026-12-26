# Contract: batch tax calculation and filing

Behaviour the implementation must provide and the tests must check. Types live in
`src/tax_filing/contracts/` and `src/tax_filing/config.py`.

## HTTP

`X-Client-Id` (1-128 chars of `[A-Za-z0-9._:-]`) is required on both endpoints; missing or malformed is 422.

### H1. `POST /v1/filing-batches`
- Body `SubmitBatchRequest`; answers **202** `SubmitBatchResponse` without waiting for the partner.
- `Location` header and `status_url` are both `/v1/filing-batches/{job_id}`.
- Any schema violation (bad amount, JSON-number amount, over 2 decimals, duplicate ids, empty or
  oversized batch, unknown field) rejects the whole batch with 422. Nothing is stored or filed.

### H2. Submission idempotency
- `Idempotency-Key` header is required. Missing: **400** `idempotency_key_missing`, even if the request has
  other problems. Present but malformed (not 1-255 printable ASCII chars): 422. Nothing is stored either way.
- OpenAPI documents the header as required, and the 400.
- Content identity ignores transaction order and amount spelling (`"10.5"` equals `"10.50"`).
- Same client, same key, same content: 202 with the original job (current status) and
  `Idempotency-Replayed: true`. The header is absent on first acceptance.
- Same client, same key, different content: **409** `idempotency_conflict`.
- Same content, different key: a new job. P2 still applies: filed transactions reuse their receipt, failed ones
  are tried again. This is how a client retries failures.
- Keys are scoped per client.
- Concurrent identical submissions yield one job.

### H3. Backpressure
- If unfinished transactions plus the new batch exceed `max_pending_transactions`: **503**
  `capacity_exceeded` with `Retry-After: capacity_retry_after`. Nothing is stored.
- Replays (and 409s) are answered even at full capacity. Capacity frees as transactions finish.

### H4. `GET /v1/filing-batches/{job_id}`
- 200 `BatchStatusResponse`. Unknown job, or another client's job: **404** `job_not_found`.
- Query: `limit` (1..1000, default 100), `offset` (>=0, default 0), `status`
  (`TransactionStatus`) filters `transactions` only. Items keep submission order.
- `progress` and `totals` always cover the whole job, not the page.

## Processing

- **P1 Partial failure.** One transaction's failure, including an unexpected exception (`internal_error`),
  never affects the others. Terminal status: all succeeded `completed`; all failed `failed`; otherwise
  `completed_with_errors`.
- **P2 No double filing.** `filing_key` is deterministic for (client_id, transaction_id), unambiguous across
  such pairs, identical across retries and jobs, at most 255 chars. Under `ledger.exclusive`: if the ledger
  holds the same transaction (same jurisdiction and amount), reuse its receipt with `attempts=0` and no
  partner call; if it holds a different one, fail with `transaction_conflict` (not retryable). Otherwise
  file, then record in the ledger before recording the outcome. Failed transactions are not in the ledger, so
  they can be submitted again.
- **P3 Concurrency.** At most `partner_max_concurrency` partner calls in flight across all jobs. No slot is
  held while backing off or waiting for a pause.
- **P4 Retries.** `PartnerRejectedError` is never retried. `PartnerTransientError` and timeouts
  (`partner_timeout` per call) are retried up to `partner_max_attempts` calls in total, with exponential
  backoff and full jitter: uniform in `[0, min(backoff_max, backoff_base * 2**(n-1))]` after the nth call.
  When exhausted, the last error decides the code: `partner_unavailable`, `partner_timeout` or
  `partner_throttled`; all retryable. Rejection: `partner_rejected`, `partner_code` set, not retryable.
  `internal_error` is retryable, and its message must not leak exception details.
- **P5 Throttling.** A `PartnerThrottledError` with `retry_after` pauses *all* new partner calls for that long.
- **P6 Circuit.** After `circuit_failure_threshold` consecutive transient failures across all jobs, no new call
  starts for `circuit_cooldown`; then one probe call at a time until one gets an answer (success or
  rejection), which closes the circuit. A failed probe restarts the cooldown. Calls wait; they are not failed,
  and waiting uses up no attempts.
  Timeouts and throttles count as transient failures. An unexpected exception neither counts as a failure nor
  resets the count; if the probe raises one, or is cancelled, the next waiting call becomes the probe.
- **P7 Fairness.** Up to `max_concurrent_jobs` jobs progress side by side; a huge batch does not block a small
  one submitted later.
- **P8 Lifecycle.** Startup resumes `list_incomplete()` jobs, skipping transactions that have an outcome, and
  counts them towards capacity. Shutdown cancels work promptly; unfinished transactions stay pending.
- **P9 Money.** `Decimal` only, never float; sums are exact; responses render two-decimal strings (`"0.00"`).

## Simulated partner
- Tax = amount * rate, rounded ROUND_HALF_UP to cents. Unknown jurisdiction: `PartnerRejectedError` with code
  `UNSUPPORTED_JURISDICTION`.
- Repeated `filing_key` with the same transaction returns the original receipt; with a different one:
  `PartnerRejectedError` with code `FILING_KEY_REUSED`.

## Ownership
| Branch | Owns |
|---|---|
| `feat/00-tax-calc-in-batch` (manager) | `contracts/`, `config.py`, `pyproject.toml`, `uv.lock`, this file, `SPEC.md` |
| `feat/00-tax-calc-in-batch-impl` | everything else in `src/tax_filing/`, `README.md` |
| `feat/00-tax-calc-in-batch-tests` | `tests/` |

Public names (`create_app`, `InMemoryJobRepository`, `InMemoryFilingLedger`, `SimulatedTaxPartner` and their
signatures) are part of the contract. Need a contract change? Ask the manager; do not edit it.
