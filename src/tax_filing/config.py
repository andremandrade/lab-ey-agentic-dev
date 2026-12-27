"""Service settings."""

import os
from collections.abc import Mapping
from typing import Self

from pydantic import BaseModel, ConfigDict, Field

ENV_PREFIX = "TAX_FILING_"


class Settings(BaseModel):
    """Durations are in seconds."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    partner_max_concurrency: int = Field(default=8, ge=1)
    partner_timeout: float = Field(default=10.0, gt=0)
    partner_max_attempts: int = Field(default=5, ge=1)
    backoff_base: float = Field(default=0.5, ge=0)
    backoff_max: float = Field(default=30.0, ge=0)
    # Consecutive transient failures, across all jobs, that open the circuit.
    circuit_failure_threshold: int = Field(default=10, ge=1)
    circuit_cooldown: float = Field(default=15.0, ge=0)
    max_concurrent_jobs: int = Field(default=16, ge=1)
    max_pending_transactions: int = Field(default=100_000, ge=1)
    capacity_retry_after: int = Field(default=30, ge=1)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Self:
        """Read `TAX_FILING_<FIELD>` variables; unset ones keep their defaults."""
        values = {
            name: env[key]
            for name in cls.model_fields
            if (key := f"{ENV_PREFIX}{name.upper()}") in env
        }
        return cls.model_validate(values)
