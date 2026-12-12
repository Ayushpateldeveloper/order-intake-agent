"""ERP API client: every call goes through retry with backoff and a circuit breaker.

404 means "not found" and is returned as ``None``; 5xx, 429 and network errors
are retried; once retries are used up the call raises ``ErpUnavailable`` and the
agent run is stopped and dead-lettered rather than continuing on partial data.
"""

from __future__ import annotations

from typing import Callable

import httpx
from pydantic import TypeAdapter

from .models import Customer, Price, Product, Stock
from .resilience import CircuitBreaker, FatalError, RetryableError, call_with_retry


class ErpUnavailable(Exception):
    pass


class ErpClient:
    def __init__(self, http: httpx.Client, token: str, breaker: CircuitBreaker,
                 sleep: Callable[[float], None], rand: Callable[[], float], attempts: int = 4):
        self.http = http
        self.headers = {"Authorization": f"Bearer {token}"}
        self.breaker = breaker
        self.sleep = sleep
        self.rand = rand
        self.attempts = attempts
        self.calls = 0

    def _get(self, path: str, params: dict | None = None):
        def once():
            self.calls += 1
            try:
                r = self.http.get(path, params=params, headers=self.headers)
            except httpx.HTTPError as exc:
                raise RetryableError(f"ERP network error: {exc}") from exc
            if r.status_code == 404:
                return None
            if r.status_code in (408, 429) or r.status_code >= 500:
                raise RetryableError(f"ERP HTTP {r.status_code}")
            if r.status_code >= 400:
                raise FatalError(f"ERP HTTP {r.status_code}: {r.text[:200]}")
            return r.json()

        try:
            return call_with_retry(once, breaker=self.breaker, attempts=self.attempts,
                                   sleep=self.sleep, rand=self.rand)
        except RetryableError as exc:
            raise ErpUnavailable(str(exc)) from exc

    def find_customers(self, email_domain: str | None = None, name: str | None = None) -> list[Customer]:
        params = {k: v for k, v in {"email_domain": email_domain, "name": name}.items() if v}
        data = self._get("/customers", params) or []
        return TypeAdapter(list[Customer]).validate_python(data)

    def customer(self, customer_id: str) -> Customer | None:
        data = self._get(f"/customers/{customer_id}")
        return Customer.model_validate(data) if data else None

    def search_products(self, query: str) -> list[Product]:
        return TypeAdapter(list[Product]).validate_python(self._get("/products", {"q": query}) or [])

    def product(self, code: str) -> Product | None:
        data = self._get(f"/products/{code}")
        return Product.model_validate(data) if data else None

    def stock(self, code: str) -> Stock | None:
        data = self._get(f"/stock/{code}")
        return Stock.model_validate(data) if data else None

    def price(self, customer_id: str, code: str) -> Price | None:
        data = self._get(f"/prices/{customer_id}/{code}")
        return Price.model_validate(data) if data else None

    def create_sales_order(self, body: dict) -> str:
        def once():
            try:
                r = self.http.post("/sales-orders", json=body, headers=self.headers)
            except httpx.HTTPError as exc:
                raise RetryableError(str(exc)) from exc
            if r.status_code >= 500 or r.status_code == 429:
                raise RetryableError(f"ERP HTTP {r.status_code}")
            if r.status_code >= 400:
                raise FatalError(f"ERP HTTP {r.status_code}")
            return r.json()["id"]

        try:
            return call_with_retry(once, breaker=self.breaker, attempts=self.attempts,
                                   sleep=self.sleep, rand=self.rand)
        except RetryableError as exc:
            raise ErpUnavailable(str(exc)) from exc
