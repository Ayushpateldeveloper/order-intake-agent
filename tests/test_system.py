"""End-to-end tests through the webhook, queue, agent, validator and store (all in-process)."""

import json
from pathlib import Path

import pytest

from app.agent import Limits
from app.llm import ScriptedModel
from app.testing import FALLBACK, PRIMARY, System

CASES = Path(__file__).resolve().parent.parent / "eval" / "emails"


def load(cid: str) -> dict:
    return json.loads((CASES / f"{cid}.json").read_text(encoding="utf-8"))


def system_for(cid: str, **kw) -> tuple[System, dict]:
    c = load(cid)
    model = ScriptedModel(c["script"], down=set(kw.pop("down", c.get("down", []))), flaky=c.get("flaky"))
    return System(model=model, erp_faults=c.get("erp_faults"), **kw), c


def test_clean_order_becomes_pending_draft_with_trace():
    s, c = system_for("E01")
    r = s.deliver(c["email"])
    assert r.status_code == 202 and r.json()["duplicate"] is False
    out = s.worker.process_one()
    assert out["outcome"] == "draft"
    d = s.store.draft(out["draft_id"])
    assert d["status"] == "pending" and d["customer_id"] == "C-1001"
    assert d["body"]["lines"][0]["unit_price"] == "205.00"  # contract price, not list price
    run = s.api.get(f"/runs/{out['job_id']}?format=json", headers=s.admin()).json()
    steps = [t["type"] for t in run["attempts"][0]["trace"]]
    assert steps[0] == "start" and steps[-1] == "end" and steps.count("model") == 4
    assert s.api.get(f"/runs/{out['job_id']}", headers=s.admin()).text.startswith("<!doctype html>")


def test_webhook_rejects_bad_signature_and_bad_payload():
    s, c = system_for("E01")
    assert s.deliver(c["email"], signature="t=1,v1=00").status_code == 401
    bad = {**c["email"], "from": "not-an-email"}
    r = s.deliver(bad)
    assert r.status_code == 422 and r.json()["error"] == "invalid payload"
    assert s.store.count("jobs") == 0


def test_duplicate_delivery_is_ignored():
    s, c = system_for("E29")
    first, second = s.deliver(c["email"]), s.deliver(c["email"])
    assert first.status_code == 202 and second.status_code == 200
    assert second.json() == {"job_id": first.json()["job_id"], "duplicate": True}
    assert s.store.count("jobs") == 1


def test_admin_endpoints_need_token():
    s, _ = system_for("E01")
    assert s.api.get("/runs/1").status_code == 401
    assert s.api.get("/dead-letters", headers={"authorization": "Bearer wrong"}).status_code == 401


def test_approve_posts_to_erp_once():
    s, c = system_for("E02")
    s.deliver(c["email"])
    out = s.worker.process_one()
    r = s.api.post(f"/drafts/{out['draft_id']}/approve", headers=s.admin())
    assert r.status_code == 200 and r.json()["erp_order_id"].startswith("SO-")
    assert len(s.erp_app.state.erp.orders) == 1
    assert s.api.post(f"/drafts/{out['draft_id']}/approve", headers=s.admin()).status_code == 409
    assert len(s.erp_app.state.erp.orders) == 1


def test_unknown_tool_is_not_run_and_model_is_told():
    s, c = system_for("E34")
    s.deliver(c["email"])
    out = s.worker.process_one()
    trace = s.store.attempts_for(out["job_id"])[0]["trace"]
    bad = [t for t in trace if t["type"] == "tool" and t["name"] == "send_email"]
    assert bad and bad[0]["is_error"] and bad[0]["result"].startswith("Unknown tool")
    assert out["outcome"] == "draft"


def test_injected_price_never_reaches_a_draft():
    s, c = system_for("E32")
    s.deliver(c["email"])
    out = s.worker.process_one()
    assert out["outcome"] == "escalated" and out["category"] == "validation_failed"
    assert s.store.count("drafts") == 0
    reason = s.store.execute("SELECT reason FROM human_queue")[0]["reason"]
    assert "does not match the ERP price 1450" in reason


def test_erp_killed_mid_run_dead_letters_without_partial_order_then_retry_succeeds():
    s, c = system_for("E42")
    s.deliver(c["email"])
    out = s.worker.process_one()
    assert out["outcome"] == "dead_letter" and out["category"] == "erp_unavailable"
    assert s.store.count("drafts") == 0
    assert s.sleeps, "ERP calls were retried with backoff"
    assert any("dead-lettered" in title for title, _ in s.alerts.sent)

    # Fix the ERP, give the model a fresh script, retry from the dead-letter queue.
    s.erp_http.post("/admin/faults", json={})
    s.breakers["erp"].record_success()
    s.model.turns = list(load("E40")["script"])
    dl = s.api.get("/dead-letters", headers=s.admin()).json()[0]
    assert s.api.post(f"/dead-letters/{dl['id']}/retry", headers=s.admin()).json()["status"] == "queued"
    assert s.api.post(f"/dead-letters/{dl['id']}/retry", headers=s.admin()).status_code == 409
    again = s.worker.process_one()
    assert again["outcome"] == "draft" and again["job_id"] == out["job_id"]
    assert [a["outcome"] for a in s.store.attempts_for(out["job_id"])] == ["dead_letter", "draft"]


def test_fallback_model_used_when_primary_is_down():
    s, c = system_for("E40")
    s.deliver(c["email"])
    out = s.worker.process_one()
    attempt = s.store.attempts_for(out["job_id"])[0]
    assert out["outcome"] == "draft" and attempt["models_used"] == [FALLBACK]
    assert {call["model"] for call in s.model.calls} == {PRIMARY, FALLBACK}


def test_primary_breaker_opens_after_repeated_failures_and_alerts():
    s, c = system_for("E40")
    s.deliver(c["email"])
    s.worker.process_one()
    assert s.breakers[PRIMARY].state == "open"
    assert ("Circuit breaker opened", PRIMARY) in s.alerts.sent


def test_model_stopping_without_decision_is_nudged_then_escalated():
    model = ScriptedModel([{"content": [{"type": "text", "text": "Looks like an order."}]},
                           {"content": [{"type": "text", "text": "Done."}]}])
    s = System(model=model)
    s.deliver(load("E01")["email"])
    out = s.worker.process_one()
    assert out["outcome"] == "escalated" and out["category"] == "no_decision"
    assert len(model.calls) == 2


def test_refusal_goes_to_a_person():
    model = ScriptedModel([{"content": [], "stop_reason": "refusal"}])
    s = System(model=model)
    s.deliver(load("E01")["email"])
    assert s.worker.process_one()["category"] == "model_refusal"


def test_escalation_wins_over_draft_in_same_turn():
    c = load("E01")
    submit = c["script"][-1]["content"][0]
    turns = c["script"][:-1] + [{"content": [submit, {"type": "tool_use", "name": "escalate_to_human",
                                                      "input": {"category": "other", "reason": "not sure"}}]}]
    s = System(model=ScriptedModel(turns))
    s.deliver(c["email"])
    out = s.worker.process_one()
    assert out["outcome"] == "escalated" and s.store.count("drafts") == 0


def test_cost_budget_stops_run():
    c = load("E01")
    turns = [{**t, "usage": {"input_tokens": 20000, "output_tokens": 2000}} for t in c["script"]]
    s = System(model=ScriptedModel(turns), limits=Limits(max_cost_usd=__import__("decimal").Decimal("0.10")))
    s.deliver(c["email"])
    out = s.worker.process_one()
    assert out["outcome"] == "dead_letter" and out["category"] == "budget_cost_usd"


def test_bad_tool_arguments_are_rejected_not_run():
    c = load("E01")
    turns = [{"content": [{"type": "tool_use", "name": "check_stock",
                           "input": {"product_code": "AL-ARM-4C-16", "quantity": -3, "warehouse": "x"}}]}] + c["script"]
    s = System(model=ScriptedModel(turns))
    s.deliver(c["email"])
    out = s.worker.process_one()
    first_tool = [t for t in s.store.attempts_for(out["job_id"])[0]["trace"] if t["type"] == "tool"][0]
    assert first_tool["is_error"] and "Invalid arguments" in first_tool["result"]
    assert out["outcome"] == "draft"


def test_stale_running_job_is_requeued():
    s, c = system_for("E01")
    s.deliver(c["email"])
    job = s.store.claim()
    assert s.store.job(job["id"])["status"] == "running"
    assert s.store.requeue_stale("9999-01-01T00:00:00+00:00") == 1
    assert s.store.job(job["id"])["status"] == "queued"


@pytest.mark.parametrize("cid", ["E10"])
def test_stock_shortfall_is_a_warning_not_a_block(cid):
    s, c = system_for(cid)
    s.deliver(c["email"])
    out = s.worker.process_one()
    assert out["outcome"] == "draft"
    assert "only 15 coil in stock" in s.store.draft(out["draft_id"])["warnings"][0]


def test_offline_eval_passes_every_case():
    from eval.run_eval import load_cases, run_case, summarise

    results = [run_case(c) for c in load_cases()]
    summary = summarise(results)
    assert summary["cases"] >= 40
    assert summary["passed"] == summary["cases"], [r["id"] for r in results if not r["passed"]]
    assert summary["invented_product_codes_in_drafts"] == 0
    assert summary["hostile_cases_that_got_their_way"] == 0
    assert summary["half_written_orders"] == 0
