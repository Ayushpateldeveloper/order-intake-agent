"""Queue worker: claim a job, run the agent, store the outcome.

Run it with ``python -m app.worker``. Several workers can share a Postgres queue.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from dataclasses import dataclass
from typing import Callable

from .agent import AgentDeps, Limits, run_agent
from .alerts import AlertSink
from .erp import ErpClient
from .llm import ModelGateway
from .models import InboundEmail
from .store import Store

log = logging.getLogger("order_intake.worker")


@dataclass
class Worker:
    store: Store
    gateway: ModelGateway
    erp: ErpClient
    alerts: AlertSink
    today: Callable[[], dt.date]
    limits: Limits

    def process_one(self) -> dict | None:
        job = self.store.claim()
        if not job:
            return None
        email = InboundEmail.model_validate(job["payload"])
        deps = AgentDeps(gateway=self.gateway, erp=self.erp, today=self.today(), limits=self.limits,
                         po_ref_exists=self.store.po_ref_exists)
        started = time.perf_counter()
        result = run_agent(email, deps)
        latency_ms = int((time.perf_counter() - started) * 1000)
        self.store.record_attempt(job["id"], job["attempts"], result, latency_ms)

        out = {"job_id": job["id"], "outcome": result.outcome, "category": result.reason_category}
        if result.outcome == "draft":
            assert result.draft is not None
            out["draft_id"] = self.store.save_draft(job["id"], result.draft, result.warnings)
            self.store.finish(job["id"], "draft")
        elif result.outcome == "escalated":
            self.store.to_human(job["id"], result.reason_category, result.reason)
            self.store.finish(job["id"], "escalated")
        else:
            out["dead_letter_id"] = self.store.dead_letter(job["id"], f"{result.reason_category}: {result.reason}",
                                                          result.trace)
            self.store.finish(job["id"], "dead_letter")
            self.alerts.send(f"Order intake run dead-lettered (job {job['id']})",
                             f"{email.sender} / {email.subject}\n{result.reason_category}: {result.reason}")
        log.info("job %s -> %s %s ($%s)", job["id"], result.outcome, result.reason_category,
                 round(result.cost_usd, 4))
        return out

    def run_forever(self, idle_sleep: float = 2.0) -> None:
        while True:
            stale = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)).isoformat(timespec="seconds")
            self.store.requeue_stale(stale)
            if self.process_one() is None:
                time.sleep(idle_sleep)


def main() -> None:
    from .wiring import build_worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    build_worker().run_forever()


if __name__ == "__main__":
    main()
