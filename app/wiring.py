"""Builds the real objects from environment variables (see .env.example)."""

from __future__ import annotations

import datetime as dt
import os
import random
import time
from decimal import Decimal

import httpx

from .agent import Limits
from .alerts import AlertSink, LogAlerts, SlackAlerts
from .erp import ErpClient
from .llm import AnthropicModel, ModelGateway
from .resilience import CircuitBreaker
from .store import Store
from .worker import Worker


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def build_alerts() -> AlertSink:
    url = env("SLACK_WEBHOOK_URL")
    return SlackAlerts(url) if url else LogAlerts()


def build_store() -> Store:
    store = Store(env("DATABASE_URL", "sqlite:///order_intake.db"))
    store.migrate()
    return store


def build_worker() -> Worker:
    alerts = build_alerts()

    def opened(name: str) -> None:
        alerts.send("Circuit breaker opened", f"'{name}' failed repeatedly; calls are paused for 30 s.")

    primary = env("PRIMARY_MODEL", "claude-opus-5-5")
    fallback = env("FALLBACK_MODEL", "claude-sonnet-5-5") or None
    breakers = {m: CircuitBreaker(m, on_open=opened) for m in (primary, fallback) if m}
    gateway = ModelGateway(AnthropicModel(effort=env("MODEL_EFFORT", "medium")), primary, fallback,
                           breakers, sleep=time.sleep, rand=random.random)
    erp = ErpClient(httpx.Client(base_url=env("ERP_BASE_URL", "http://localhost:8001"), timeout=10),
                    env("ERP_TOKEN", "dev-erp-token"), CircuitBreaker("erp", on_open=opened),
                    sleep=time.sleep, rand=random.random)
    limits = Limits(max_model_calls=int(env("MAX_MODEL_CALLS", "10")),
                    max_tool_calls=int(env("MAX_TOOL_CALLS", "15")),
                    max_tokens=int(env("MAX_TOKENS_PER_RUN", "80000")),
                    max_cost_usd=Decimal(env("MAX_COST_USD_PER_RUN", "0.50")))
    return Worker(build_store(), gateway, erp, alerts, today=dt.date.today, limits=limits)
