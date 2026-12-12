"""Backoff, circuit breaker and per-run budgets.

All three take their clock / sleep / randomness as arguments so the tests can
drive them deterministically without waiting.
"""

from __future__ import annotations

import random as _random
import time as _time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable, TypeVar

T = TypeVar("T")


class RetryableError(Exception):
    """A failure worth retrying: timeout, 429, 5xx, connection reset."""


class FatalError(Exception):
    """A failure that retrying will not fix: 4xx, bad config, bad data."""


class CircuitOpenError(RetryableError):
    def __init__(self, name: str):
        super().__init__(f"circuit '{name}' is open")
        self.name = name


def backoff_delay(attempt: int, base: float = 0.5, cap: float = 20.0,
                  rand: Callable[[], float] = _random.random) -> float:
    """Full-jitter exponential backoff: uniform in [0, min(cap, base * 2**attempt)]."""
    return rand() * min(cap, base * (2 ** attempt))


class CircuitBreaker:
    """Closed -> open after ``threshold`` consecutive failures.

    While open, calls fail fast. After ``reset_after`` seconds one trial call is
    let through (half-open); success closes the circuit, failure re-opens it.
    """

    def __init__(self, name: str, threshold: int = 5, reset_after: float = 30.0,
                 clock: Callable[[], float] = _time.monotonic,
                 on_open: Callable[[str], None] | None = None):
        self.name = name
        self.threshold = threshold
        self.reset_after = reset_after
        self.clock = clock
        self.on_open = on_open
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self.clock() - self.opened_at >= self.reset_after:
            return "half_open"
        return "open"

    def before_call(self) -> None:
        if self.state == "open":
            raise CircuitOpenError(self.name)

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None

    def record_failure(self) -> None:
        was_half_open = self.state == "half_open"
        self.failures += 1
        if was_half_open or (self.opened_at is None and self.failures >= self.threshold):
            first_open = self.opened_at is None
            self.opened_at = self.clock()
            if first_open and self.on_open:
                self.on_open(self.name)


def call_with_retry(fn: Callable[[], T], *, breaker: CircuitBreaker, attempts: int = 4,
                    sleep: Callable[[float], None] = _time.sleep,
                    rand: Callable[[], float] = _random.random,
                    base: float = 0.5, cap: float = 20.0) -> T:
    """Run ``fn`` with backoff on RetryableError. FatalError is raised at once."""
    last: Exception | None = None
    for attempt in range(attempts):
        breaker.before_call()
        try:
            result = fn()
        except RetryableError as exc:
            breaker.record_failure()
            last = exc
            if attempt < attempts - 1:
                sleep(backoff_delay(attempt, base, cap, rand))
            continue
        breaker.record_success()
        return result
    assert last is not None
    raise last


# ----------------------------------------------------------------- budgets

# USD per million tokens (input, output). Update when the price list changes.
PRICING: dict[str, tuple[Decimal, Decimal]] = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10")),
}


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> Decimal:
    p_in, p_out = PRICING.get(model, (Decimal("0"), Decimal("0")))
    return (p_in * input_tokens + p_out * output_tokens) / Decimal(1_000_000)


class BudgetExceeded(Exception):
    def __init__(self, what: str, used: object, limit: object):
        super().__init__(f"budget exceeded: {what} {used} > {limit}")
        self.what = what


@dataclass
class Budget:
    max_model_calls: int = 10
    max_tool_calls: int = 15
    max_tokens: int = 80_000
    max_cost_usd: Decimal = Decimal("0.50")

    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal = field(default_factory=lambda: Decimal("0"))

    def charge_model(self, model: str, input_tokens: int, output_tokens: int) -> None:
        self.model_calls += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cost += cost_usd(model, input_tokens, output_tokens)
        self.check()

    def charge_tool(self) -> None:
        self.tool_calls += 1
        self.check()

    def before_model_call(self) -> None:
        if self.model_calls >= self.max_model_calls:
            raise BudgetExceeded("model_calls", self.model_calls + 1, self.max_model_calls)

    def check(self) -> None:
        if self.tool_calls > self.max_tool_calls:
            raise BudgetExceeded("tool_calls", self.tool_calls, self.max_tool_calls)
        total = self.input_tokens + self.output_tokens
        if total > self.max_tokens:
            raise BudgetExceeded("tokens", total, self.max_tokens)
        if self.cost > self.max_cost_usd:
            raise BudgetExceeded("cost_usd", round(self.cost, 4), self.max_cost_usd)
