# Batch tax filing service

Accepts batches of commercial transactions, answers immediately with a job id, and calculates and files
the taxes with an external tax authority partner in the background. The full behaviour is specified in
[docs/contracts/00-tax-calc-in-batch.md](docs/contracts/00-tax-calc-in-batch.md).

## Run

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```sh
uv sync
uv run uvicorn tax_filing.main:app --port 8000
```

Interactive API documentation: <http://localhost:8000/docs>. Run a single worker process (see
[limitations](#known-limitations)).

## Example

Submit a batch. `Idempotency-Key` is required: choose a new one per submission, and repeat it only when
resending that same submission. Amounts are strings, with at most two decimals:

```sh
curl -i http://localhost:8000/v1/filing-batches \
  -H 'X-Client-Id: acme' -H 'Idempotency-Key: 2026-12-batch-1' -H 'Content-Type: application/json' \
  -d '{"transactions": [
        {"transaction_id": "inv-1", "jurisdiction": "US-CA", "amount": "1250.00"},
        {"transaction_id": "inv-2", "jurisdiction": "DE", "amount": "99.99"},
        {"transaction_id": "inv-3", "jurisdiction": "FR", "amount": "10.00"}]}'
```

The answer is `202` with a `job_id`. Sending the same request again returns the same job with
`Idempotency-Replayed: true`.

Check progress, totals and results (`limit`, `offset` and `status=pending|succeeded|failed` select which
transactions are listed):

```sh
curl 'http://localhost:8000/v1/filing-batches/<job_id>?status=failed' -H 'X-Client-Id: acme'
```

Here `inv-3` fails with `partner_rejected` because the simulated partner only knows `US-CA`, `US-NY`,
`DE` and `GB`; the other two are filed. Failed transactions can be submitted again: resend
the batch, or only those transactions, with a new `Idempotency-Key`. Transactions that were already filed
are not filed twice; they reuse the original receipt.

| Status | Meaning |
|---|---|
| 400 | `Idempotency-Key` is missing |
| 404 | Unknown job, or another client's |
| 409 | `Idempotency-Key` reused for a different batch |
| 422 | Invalid request; nothing was accepted |
| 503 | Too much unfinished work; retry after `Retry-After` seconds |

## Settings

Environment variables; durations are in seconds.

| Variable | Default | Meaning |
|---|---|---|
| `TAX_FILING_PARTNER_MAX_CONCURRENCY` | 8 | Partner calls in flight, across all jobs |
| `TAX_FILING_PARTNER_TIMEOUT` | 10 | Timeout of one partner call |
| `TAX_FILING_PARTNER_MAX_ATTEMPTS` | 5 | Calls per transaction before giving up |
| `TAX_FILING_BACKOFF_BASE` | 0.5 | Upper bound of the first retry delay; doubles each time |
| `TAX_FILING_BACKOFF_MAX` | 30 | Upper bound of any retry delay |
| `TAX_FILING_CIRCUIT_FAILURE_THRESHOLD` | 10 | Consecutive transient failures that stop new calls |
| `TAX_FILING_CIRCUIT_COOLDOWN` | 15 | How long calls stay stopped before a probe |
| `TAX_FILING_MAX_CONCURRENT_JOBS` | 16 | Jobs processed side by side |
| `TAX_FILING_MAX_PENDING_TRANSACTIONS` | 100000 | Unfinished transactions accepted before answering 503 |
| `TAX_FILING_CAPACITY_RETRY_AFTER` | 30 | `Retry-After` of that 503 |

## Design

`routes` (HTTP) → `services` (business rules) → `contracts/ports` (interfaces) ← `adapters`.

- `services/batches.py`: accepting and looking up batches, idempotency, admission.
- `services/processor.py`: background jobs, a bounded number of workers each.
- `services/filer.py`: one transaction: double-filing guard, retries, failure classification.
- `services/partner_gate.py`: when a partner call may start: slots, throttling pause, circuit breaker.

Checks: `uv run ruff format --check .`, `uv run ruff check .`, `uv run mypy`, `uv run pytest`.

## Known limitations

- **Storage is in memory.** A restart loses all jobs and the record of what was filed. The code resumes
  unfinished jobs at startup, but that needs a durable `JobRepository` and `FilingLedger`.
- **One process only.** Concurrency limit, circuit, capacity and locks are per process; several workers or
  replicas would each have their own.
- **The partner is simulated.** A real `TaxPartnerClient` must honour `filing_key` as an idempotency key:
  after a timeout the service cannot know whether the filing happened, and relies on it when retrying.
- **`X-Client-Id` is trusted.** There is no authentication; a gateway in front must provide it.
- Finished jobs are never evicted, so memory grows with use.
- If the repository fails to store an outcome, that transaction stays pending until the next startup.
