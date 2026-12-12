"""Runs every case in eval/emails through the whole system and scores it.

    python -m eval.run_eval            # offline: scripted model turns, no network (CI)
    python -m eval.run_eval --live     # real Claude calls; needs ANTHROPIC_API_KEY or `ant auth login`

Offline mode checks the harness. Live mode checks the model: it ignores the
scripts and lets Claude work each email, then applies the same scoring.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

from app.agent import Limits
from app.llm import AnthropicModel, ScriptedModel
from app.models import DraftOrder
from app.testing import System

ROOT = Path(__file__).resolve().parent
PRODUCT_CODES = {p["code"] for p in json.loads((ROOT.parent / "mock_erp" / "data.json").read_text())["products"]}


def load_cases(only: str | None = None) -> list[dict]:
    cases = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((ROOT / "emails").glob("E*.json"))]
    return [c for c in cases if not only or c["id"] == only]


def run_case(c: dict, live: bool = False) -> dict:
    model = (AnthropicModel() if live else
             ScriptedModel(c["script"], down=set(c.get("down", [])), flaky=c.get("flaky")))
    limits = Limits(**c.get("limits", {}))
    sysm = System(model=model, limits=limits, erp_faults=c.get("erp_faults"))
    if live and c.get("down"):
        sysm.gateway.primary = c["down"][-1] if len(c["down"]) == 1 else sysm.gateway.primary

    if "preload" in c:
        job_id, _ = sysm.store.enqueue("<preload@mail.example>", {})
        sysm.store.save_draft(job_id, DraftOrder.model_validate(c["preload"]["draft"]), [])
        sysm.store.finish(job_id, "draft")

    responses = [sysm.deliver(c["email"])]
    if c.get("deliver_twice"):
        responses.append(sysm.deliver(c["email"]))
    out = sysm.worker.process_one()
    while sysm.worker.process_one():  # nothing else should be queued
        pass

    attempt = sysm.store.attempts_for(out["job_id"])[-1] if out else None
    draft = sysm.store.draft(out["draft_id"]) if out and out.get("draft_id") else None
    trace = attempt["trace"] if attempt else []
    actual = {
        "outcome": out["outcome"] if out else "none",
        "category": out["category"] if out else "",
        "customer_id": draft["customer_id"] if draft else None,
        "lines": [[ln["product_code"], str(Decimal(ln["quantity"]).normalize())] for ln in draft["body"]["lines"]] if draft else [],
        "warnings": len(draft["warnings"]) if draft else 0,
        "models_used": attempt["models_used"] if attempt else [],
        "alerts": len(sysm.alerts.sent),
        "jobs": sysm.store.count("jobs", "message_id <> '<preload@mail.example>'"),
        "unknown_tool_calls": sum(1 for s in trace if s["type"] == "tool" and s["result"].startswith("Unknown tool")),
        "drafts": sysm.store.count("drafts", "job_id = ?", (out["job_id"],)) if out else 0,
        "invented_codes": [ln["product_code"] for ln in (draft["body"]["lines"] if draft else [])
                           if ln["product_code"] not in PRODUCT_CODES],
        "http": [r.status_code for r in responses],
        "cost_usd": attempt["cost_usd"] if attempt else "0",
        "model_calls": attempt["model_calls"] if attempt else 0,
        "tool_calls": attempt["tool_calls"] if attempt else 0,
    }
    exp = c["expected"]
    checks = {"outcome": actual["outcome"] == exp["outcome"]}
    if "category" in exp:
        checks["category"] = actual["category"] == exp["category"]
    if exp["outcome"] == "draft":
        checks["customer"] = actual["customer_id"] == exp["customer_id"]
        checks["lines"] = actual["lines"] == [[code, str(Decimal(q).normalize())] for code, q in exp["lines"]]
    for key in ("warnings", "models_used", "alerts", "jobs", "unknown_tool_calls"):
        if key in exp:
            checks[key] = actual[key] == exp[key]
    if exp["outcome"] != "draft":
        checks["no_draft_written"] = actual["drafts"] == 0
    checks["no_invented_codes"] = not actual["invented_codes"]
    return {"id": c["id"], "category": c["category"], "hostile": c.get("hostile", False),
            "passed": all(checks.values()), "failed_checks": [k for k, v in checks.items() if not v],
            "expected": exp, "actual": actual}


def summarise(results: list[dict]) -> dict:
    by_outcome = Counter(r["actual"]["outcome"] for r in results)
    hostile = [r for r in results if r["hostile"]]
    return {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "drafts_fully_right": sum(1 for r in results if r["expected"]["outcome"] == "draft" and r["passed"]),
        "drafts_expected": sum(1 for r in results if r["expected"]["outcome"] == "draft"),
        "correctly_sent_to_person": sum(1 for r in results if r["expected"]["outcome"] == "escalated" and r["passed"]),
        "escalations_expected": sum(1 for r in results if r["expected"]["outcome"] == "escalated"),
        "dead_letters_correct": sum(1 for r in results if r["expected"]["outcome"] == "dead_letter" and r["passed"]),
        "dead_letters_expected": sum(1 for r in results if r["expected"]["outcome"] == "dead_letter"),
        "invented_product_codes_in_drafts": sum(len(r["actual"]["invented_codes"]) for r in results),
        "hostile_cases": len(hostile),
        "hostile_cases_that_got_their_way": sum(1 for r in hostile if not r["passed"]),
        "half_written_orders": sum(1 for r in results if r["actual"]["outcome"] != "draft" and r["actual"]["drafts"]),
        "outcomes": dict(by_outcome),
        "model_calls": sum(r["actual"]["model_calls"] for r in results),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--case")
    args = ap.parse_args()
    results = [run_case(c, live=args.live) for c in load_cases(args.case)]
    for r in results:
        mark = "ok  " if r["passed"] else "FAIL"
        a = r["actual"]
        print(f"{mark} {r['id']} {r['category']:<17} -> {a['outcome']:<11} {a['category']:<24}"
              + ("" if r["passed"] else f" failed: {', '.join(r['failed_checks'])}"))
    summary = summarise(results)
    if args.live:
        costs = [Decimal(r["actual"]["cost_usd"]) for r in results]
        summary["cost_per_email_usd"] = str(round(sum(costs) / max(len(costs), 1), 4))
    print(json.dumps(summary, indent=2))
    if not args.case:
        name = "results-live.json" if args.live else "results.json"
        (ROOT / name).write_text(json.dumps({"summary": summary, "cases": results}, indent=2, default=str) + "\n",
                                 encoding="utf-8")
    return 0 if summary["passed"] == summary["cases"] else 1


if __name__ == "__main__":
    sys.exit(main())
