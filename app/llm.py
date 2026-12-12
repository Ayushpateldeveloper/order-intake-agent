"""Model access: the real Claude client, a scripted stand-in for tests, and a
gateway that adds retries, a circuit breaker per model and a fallback model.

A model reply is a plain dict shaped like a Messages API response:
``{"content": [...blocks], "stop_reason": str, "usage": {...}, "model": str}``.
"""

from __future__ import annotations

import copy
import itertools
from typing import Callable, Protocol

from .resilience import (CircuitBreaker, CircuitOpenError, FatalError, RetryableError,
                         call_with_retry)

MAX_TOKENS = 16_000


class ModelClient(Protocol):
    def create(self, *, model: str, system: str, messages: list[dict], tools: list[dict]) -> dict: ...


class AnthropicModel:
    """Calls Claude through the official SDK. SDK-level retries are off: the gateway owns retries."""

    def __init__(self, effort: str = "medium", client=None):
        import anthropic

        self._anthropic = anthropic
        self.client = client or anthropic.Anthropic(max_retries=0, timeout=120.0)
        self.effort = effort

    def create(self, *, model: str, system: str, messages: list[dict], tools: list[dict]) -> dict:
        a = self._anthropic
        try:
            resp = self.client.beta.messages.create(
                model=model,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=messages,
                tools=tools,
                output_config={"effort": self.effort},
                # Server-side refusal fallback: a policy decline is re-run on a
                # fallback model inside the same call instead of just stopping.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except (a.APIConnectionError, a.RateLimitError, a.InternalServerError) as exc:
            raise RetryableError(f"{type(exc).__name__}: {exc}") from exc
        except a.APIStatusError as exc:
            if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
                raise RetryableError(f"HTTP {exc.status_code}") from exc
            raise FatalError(f"HTTP {exc.status_code}: {exc.message}") from exc
        return {
            # Blocks are passed back unchanged on the next turn (thinking blocks included).
            "content": [b.model_dump(mode="json", exclude_none=True) for b in resp.content],
            "stop_reason": resp.stop_reason,
            "usage": {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens},
            "model": resp.model,
        }


class ScriptExhausted(FatalError):
    pass


class ScriptedModel:
    """Replays a fixed list of model turns. Used by the tests and the offline eval.

    ``down`` lists models that always fail (retryable); ``flaky`` maps a model to
    the number of retryable failures it returns before answering.
    """

    def __init__(self, turns: list[dict], down: set[str] | None = None, flaky: dict[str, int] | None = None):
        self.turns = list(turns)
        self.down = set(down or ())
        self.flaky = dict(flaky or {})
        self.calls: list[dict] = []
        self._ids = itertools.count(1)

    def create(self, *, model: str, system: str, messages: list[dict], tools: list[dict]) -> dict:
        self.calls.append({"model": model, "n_messages": len(messages)})
        if model in self.down:
            raise RetryableError(f"{model} overloaded (scripted)")
        if self.flaky.get(model, 0) > 0:
            self.flaky[model] -= 1
            raise RetryableError(f"{model} 529 (scripted)")
        if not self.turns:
            raise ScriptExhausted("scripted model has no more turns")
        turn = copy.deepcopy(self.turns.pop(0))
        for block in turn["content"]:
            if block["type"] == "tool_use":
                block.setdefault("id", f"toolu_{next(self._ids):04d}")
        has_tool = any(b["type"] == "tool_use" for b in turn["content"])
        return {
            "content": turn["content"],
            "stop_reason": turn.get("stop_reason", "tool_use" if has_tool else "end_turn"),
            "usage": turn.get("usage", {"input_tokens": 1500, "output_tokens": 200}),
            "model": model,
        }


class ModelUnavailable(Exception):
    pass


class ModelGateway:
    def __init__(self, client: ModelClient, primary: str, fallback: str | None,
                 breakers: dict[str, CircuitBreaker], sleep: Callable[[float], None],
                 rand: Callable[[], float], attempts: int = 3):
        self.client = client
        self.primary = primary
        self.fallback = fallback
        self.breakers = breakers
        self.sleep = sleep
        self.rand = rand
        self.attempts = attempts

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> tuple[dict, str]:
        errors = []
        for model in [m for m in (self.primary, self.fallback) if m]:
            breaker = self.breakers[model]
            try:
                reply = call_with_retry(
                    lambda: self.client.create(model=model, system=system, messages=messages, tools=tools),
                    breaker=breaker, attempts=self.attempts, sleep=self.sleep, rand=self.rand)
                return reply, model
            except (RetryableError, CircuitOpenError) as exc:
                errors.append(f"{model}: {exc}")
        raise ModelUnavailable("; ".join(errors))
