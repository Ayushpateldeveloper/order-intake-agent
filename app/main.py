"""HTTP API: the webhook, the run page, draft approval and dead-letter retry."""

from __future__ import annotations

import html
import json
import time
from typing import Callable

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError

from .erp import ErpClient, ErpUnavailable
from .models import InboundEmail
from .security import verify
from .store import Store


def create_app(store: Store, webhook_secret: str, admin_token: str, erp: ErpClient | None = None,
               clock: Callable[[], float] = time.time) -> FastAPI:
    app = FastAPI(title="Order intake agent")

    def admin(authorization: str = Header(default="")) -> None:
        if not admin_token or authorization != f"Bearer {admin_token}":
            raise HTTPException(401, "admin token required")

    @app.get("/health")
    def health():
        return {"ok": True, "queued": store.count("jobs", "status = 'queued'"),
                "dead_letters_open": store.count("dead_letters", "retried_at IS NULL")}

    @app.post("/webhook/po", status_code=202)
    async def webhook(request: Request, x_signature: str | None = Header(default=None)):
        body = await request.body()
        ok, why = verify(x_signature, body, webhook_secret, int(clock()))
        if not ok:
            raise HTTPException(401, why)
        try:
            email = InboundEmail.model_validate_json(body)
        except ValidationError as exc:
            return JSONResponse({"error": "invalid payload", "details": exc.errors(include_url=False,
                                 include_context=False, include_input=False)}, status_code=422)
        job_id, created = store.enqueue(email.message_id, email.model_dump(mode="json", by_alias=True))
        return JSONResponse({"job_id": job_id, "duplicate": not created}, status_code=202 if created else 200)

    @app.get("/runs/{job_id}", dependencies=[Depends(admin)])
    def run_page(job_id: int, format: str = "html"):
        job = store.job(job_id)
        if not job:
            raise HTTPException(404, "no such job")
        attempts = store.attempts_for(job_id)
        if format == "json":
            return {"job": {k: job[k] for k in ("id", "message_id", "status", "attempts")}, "attempts": attempts}
        return HTMLResponse(_render_run(job, attempts))

    @app.get("/drafts/{draft_id}", dependencies=[Depends(admin)])
    def get_draft(draft_id: int):
        d = store.draft(draft_id)
        if not d:
            raise HTTPException(404, "no such draft")
        return d

    @app.post("/drafts/{draft_id}/approve", dependencies=[Depends(admin)])
    def approve(draft_id: int):
        d = store.draft(draft_id)
        if not d:
            raise HTTPException(404, "no such draft")
        if d["status"] != "pending":
            raise HTTPException(409, f"draft is {d['status']}")
        if erp is None:
            raise HTTPException(503, "ERP client not configured")
        try:
            order_id = erp.create_sales_order(d["body"])
        except ErpUnavailable as exc:
            raise HTTPException(503, f"ERP unavailable, draft kept pending: {exc}")
        store.set_draft_status(draft_id, "approved", order_id)
        return {"draft_id": draft_id, "erp_order_id": order_id}

    @app.post("/drafts/{draft_id}/reject", dependencies=[Depends(admin)])
    def reject(draft_id: int):
        d = store.draft(draft_id)
        if not d or d["status"] != "pending":
            raise HTTPException(409, "draft is not pending")
        store.set_draft_status(draft_id, "rejected")
        return {"draft_id": draft_id, "status": "rejected"}

    @app.get("/dead-letters", dependencies=[Depends(admin)])
    def dead_letters():
        rows = store.execute("SELECT id, job_id, reason, created_at, retried_at FROM dead_letters ORDER BY id DESC")
        return rows

    @app.post("/dead-letters/{dl_id}/retry", dependencies=[Depends(admin)])
    def retry(dl_id: int):
        job_id = store.retry_dead_letter(dl_id)
        if job_id is None:
            raise HTTPException(409, "no such dead letter, or already retried")
        return {"job_id": job_id, "status": "queued"}

    return app


def _render_run(job: dict, attempts: list[dict]) -> str:
    e = lambda v: html.escape(str(v))  # noqa: E731
    rows = []
    for a in attempts:
        rows.append(f"<h2>Attempt {e(a['attempt'])}: {e(a['outcome'])} {e(a['reason_category'])}</h2>"
                    f"<p>{e(a['reason'])}</p><p>model calls {e(a['model_calls'])}, tool calls {e(a['tool_calls'])}, "
                    f"tokens {e(a['input_tokens'])} in / {e(a['output_tokens'])} out, cost ${e(a['cost_usd'])}, "
                    f"{e(a['latency_ms'])} ms, models {e(', '.join(a['models_used']))}</p><table>"
                    "<tr><th>step</th><th>detail</th></tr>")
        for step in a["trace"]:
            detail = {k: v for k, v in step.items() if k != "type"}
            rows.append(f"<tr><td>{e(step['type'])}</td><td><code>{e(json.dumps(detail))}</code></td></tr>")
        rows.append("</table>")
    return ("<!doctype html><meta charset=utf-8><title>Run "
            f"{e(job['id'])}</title><style>body{{font:14px system-ui;margin:2rem;max-width:70rem}}"
            "td{border-top:1px solid #ddd;padding:4px 8px;vertical-align:top}code{white-space:pre-wrap}</style>"
            f"<h1>Job {e(job['id'])} &middot; {e(job['status'])}</h1><p>{e(job['message_id'])}</p>" + "".join(rows))


def build_app() -> FastAPI:
    import random

    import httpx

    from .resilience import CircuitBreaker
    from .wiring import build_store, env

    erp = ErpClient(httpx.Client(base_url=env("ERP_BASE_URL", "http://localhost:8001"), timeout=10),
                    env("ERP_TOKEN", "dev-erp-token"), CircuitBreaker("erp"), sleep=time.sleep, rand=random.random)
    return create_app(build_store(), env("WEBHOOK_SECRET"), env("ADMIN_TOKEN"), erp)
