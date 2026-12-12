"""An in-process copy of the whole system for tests and the offline eval:
mock ERP, SQLite store, scripted model, webhook API and worker. No network, no sleeps.
"""

from __future__ import annotations

import datetime as dt
import json
import random
from dataclasses import dataclass, field

from fastapi.testclient import TestClient

from mock_erp.app import create_app as create_erp

from .agent import Limits
from .alerts import ListAlerts
from .erp import ErpClient
from .llm import ModelGateway, ScriptedModel
from .main import create_app
from .resilience import CircuitBreaker
from .security import sign
from .store import Store
from .worker import Worker

PRIMARY = "claude-opus-5-5"
FALLBACK = "claude-sonnet-5-5"
SECRET = "test-webhook-secret"
ADMIN = "test-admin-token"
NOW = 1_797_000_000  # fixed clock for signatures
TODAY = dt.date(2026, 12, 12)


@dataclass
class System:
    model: ScriptedModel
    limits: Limits = field(default_factory=Limits)
    erp_faults: dict | None = None

    def __post_init__(self) -> None:
        self.alerts = ListAlerts()
        self.sleeps: list[float] = []
        rand = random.Random(1).random
        self.erp_app = create_erp(token="t")
        self.erp_http = TestClient(self.erp_app, base_url="http://erp")
        if self.erp_faults:
            self.erp_http.post("/admin/faults", json=self.erp_faults)
        clock = [0.0]
        self.breakers = {m: CircuitBreaker(m, clock=lambda: clock[0],
                                           on_open=lambda n: self.alerts.send("Circuit breaker opened", n))
                         for m in (PRIMARY, FALLBACK, "erp")}
        self.erp = ErpClient(self.erp_http, "t", self.breakers["erp"], sleep=self.sleeps.append, rand=rand)
        self.gateway = ModelGateway(self.model, PRIMARY, FALLBACK, self.breakers, sleep=self.sleeps.append,
                                    rand=rand)
        self.store = Store("sqlite://")
        self.store.migrate()
        self.worker = Worker(self.store, self.gateway, self.erp, self.alerts, today=lambda: TODAY,
                             limits=self.limits)
        self.api = TestClient(create_app(self.store, SECRET, ADMIN, self.erp, clock=lambda: NOW))

    def deliver(self, email: dict, signature: str | None = None):
        body = json.dumps(email).encode()
        headers = {"content-type": "application/json",
                   "x-signature": signature if signature is not None else sign(body, SECRET, NOW)}
        return self.api.post("/webhook/po", content=body, headers=headers)

    def admin(self) -> dict:
        return {"authorization": f"Bearer {ADMIN}"}
