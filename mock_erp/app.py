"""A small mock ERP API with invented data, so the whole system runs locally.

Failure injection (for the resilience tests and the "kill the ERP" demo):
    POST /admin/faults {"fail_rate": 0.3}          random 503s
    POST /admin/faults {"down_after": 3}           503 for every request after the 3rd
    POST /admin/faults {"down": true}              everything returns 503
"""

from __future__ import annotations

import json
import os
import random
import uuid
from decimal import Decimal
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

DATA_FILE = Path(__file__).with_name("data.json")


class ErpState:
    def __init__(self, data: dict, token: str, seed: int = 7):
        self.data = data
        self.token = token
        self.rng = random.Random(seed)
        self.fail_rate = 0.0
        self.down = False
        self.down_after: int | None = None
        self.requests = 0
        self.orders: list[dict] = []

    def products(self) -> dict[str, dict]:
        return {p["code"]: p for p in self.data["products"]}


def create_app(data: dict | None = None, token: str | None = None) -> FastAPI:
    state = ErpState(data or json.loads(DATA_FILE.read_text(encoding="utf-8")),
                     token if token is not None else os.environ.get("ERP_TOKEN", "dev-erp-token"))
    app = FastAPI(title="Mock ERP")
    app.state.erp = state

    @app.middleware("http")
    async def faults(request: Request, call_next):
        if request.url.path.startswith("/admin") or request.url.path == "/health":
            return await call_next(request)
        state.requests += 1
        if state.down or (state.down_after is not None and state.requests > state.down_after):
            return JSONResponse({"error": "erp unavailable"}, status_code=503)
        if state.fail_rate and state.rng.random() < state.fail_rate:
            return JSONResponse({"error": "transient failure"}, status_code=503)
        return await call_next(request)

    def auth(authorization: str = Header(default="")) -> None:
        if authorization != f"Bearer {state.token}":
            raise HTTPException(401, "bad token")

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/admin/faults")
    def set_faults(body: dict):
        state.fail_rate = float(body.get("fail_rate", 0))
        state.down = bool(body.get("down", False))
        state.down_after = body.get("down_after")
        state.requests = 0
        return {"fail_rate": state.fail_rate, "down": state.down, "down_after": state.down_after}

    @app.get("/customers", dependencies=[Depends(auth)])
    def customers(email_domain: str | None = None, name: str | None = None):
        out = []
        for c in state.data["customers"]:
            if email_domain and email_domain.lower() in c["email_domains"]:
                out.append(c)
            elif name and len(name) >= 3 and name.lower() in c["name"].lower():
                out.append(c)
        return out

    @app.get("/customers/{customer_id}", dependencies=[Depends(auth)])
    def customer(customer_id: str):
        for c in state.data["customers"]:
            if c["id"] == customer_id:
                return c
        raise HTTPException(404, "no such customer")

    @app.get("/products", dependencies=[Depends(auth)])
    def products(q: str):
        terms = [t for t in q.lower().replace(",", " ").split() if t]
        scored = []
        for p in state.data["products"]:
            hay = f'{p["code"]} {p["name"]}'.lower()
            hits = sum(1 for t in terms if t in hay)
            if hits and hits >= max(1, len(terms) // 2):
                scored.append((hits, p))
        scored.sort(key=lambda s: -s[0])
        return [{k: p[k] for k in ("code", "name", "unit")} for _, p in scored[:5]]

    @app.get("/products/{code}", dependencies=[Depends(auth)])
    def product(code: str):
        p = state.products().get(code)
        if not p:
            raise HTTPException(404, "no such product")
        return {k: p[k] for k in ("code", "name", "unit")}

    @app.get("/stock/{code}", dependencies=[Depends(auth)])
    def stock(code: str):
        p = state.products().get(code)
        if not p:
            raise HTTPException(404, "no such product")
        return {"product_code": code, "available": p["stock"]}

    @app.get("/prices/{customer_id}/{code}", dependencies=[Depends(auth)])
    def price(customer_id: str, code: str):
        p = state.products().get(code)
        if not p:
            raise HTTPException(404, "no such product")
        unit_price = Decimal(p["list_price"])
        for cp in state.data["contract_prices"]:
            if cp["customer_id"] == customer_id and cp["product_code"] == code:
                unit_price = Decimal(cp["unit_price"])
        return {"customer_id": customer_id, "product_code": code, "unit_price": str(unit_price)}

    @app.post("/sales-orders", dependencies=[Depends(auth)])
    def create_order(body: dict):
        order_id = f"SO-{uuid.uuid4().hex[:8].upper()}"
        state.orders.append({"id": order_id, **body})
        return {"id": order_id}

    return app


app = create_app()
