<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=rect&color=0:0E1A2B,100:B8893B&height=120&text=Order%20Intake%20Agent&fontSize=40&fontColor=ffffff" alt="Order Intake Agent" width="100%">
</p>

<p align="center">
  <b>An AI agent that turns a customer's purchase-order email into a checked draft sales order, and keeps working safely when the model, an API or the input misbehaves.</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/tests-44%20passing-2E7D32?style=flat-square" alt="Tests: 44 passing">
  <img src="https://img.shields.io/badge/eval-46%2F46%20offline-2E7D32?style=flat-square" alt="Eval: 46/46 offline">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/Pydantic%20v2-E92063?style=flat-square&logo=pydantic&logoColor=white" alt="Pydantic v2">
  <img src="https://img.shields.io/badge/PostgreSQL-4169E1?style=flat-square&logo=postgresql&logoColor=white" alt="PostgreSQL">
  <img src="https://img.shields.io/badge/Claude-tool%20use-B8893B?style=flat-square" alt="Claude tool use">
</p>

---

> **Portfolio case study 3 of 3: an agent with guardrails.** Any agent can call tools. This one is about what happens when things go wrong, and every failure path below has a test.

## The problem

Sales staff re-type purchase orders from email into the ERP: customer, items, quantities, prices and delivery dates. An LLM agent can do the reading. A naive one, though, will invent a product code, retry a timed-out API forever, burn tokens in a loop, or follow instructions hidden in the email.

## What it does

A signed webhook puts the email on a queue. A worker runs a Claude agent that may only use **read-only, typed tools**: find customer, search products, get product, check stock and get price. The agent finishes with `submit_draft_order` or `escalate_to_human`.

The draft is **never trusted**. The harness re-checks every rule against the ERP before saving it for a person to approve. A failed check goes back to the model as a tool error so it can fix it. After 3 failures the email goes to a person.

```mermaid
flowchart LR
    W["📨 Webhook<br/>new PO email"] --> V["🔐 HMAC + replay window<br/>Pydantic payload check<br/>idempotency by message id"]
    V --> Q[("🗂️ Job queue<br/>Postgres, SKIP LOCKED")]
    Q --> O["🤖 Agent loop<br/>Claude tool use"]
    O --> T["🧰 Read-only typed tools<br/>customer · product · stock · price"]
    T --> E["🏭 ERP API<br/>retry + circuit breaker"]
    O --> P{"Independent checks<br/>codes · units · prices ·<br/>totals · address · sender"}
    P -->|pass| R["👤 Approval queue<br/>→ ERP sales order"]
    P -->|fail, tries left| O
    P -->|fail ×3| H["🙋 Human queue"]
    O -.->|model down| B["⏳ Backoff · breaker<br/>fallback model"]
    B -.-> O
    O -.->|budget hit / infra failed| D[("☠️ Dead letters<br/>+ Slack alert · retry")]

    classDef s fill:#0E1A2B,stroke:#B8893B,color:#fff
    classDef d fill:#B8893B,stroke:#0E1A2B,color:#fff
    class W,V,O,T,E,P,R,B,H s
    class Q,D d
```

## Guardrails

| Risk | What stops it | Where |
|---|---|---|
| Invented product code | Every line is looked up in the ERP before a draft is saved | [app/validate.py](app/validate.py) |
| Price taken from the email (or an injected one) | Unit price must equal the ERP price for that customer, within 1 paisa | [app/validate.py](app/validate.py) |
| Wrong unit (metres vs coils), half coils, bad arithmetic | Unit must match the product's selling unit; coils and pieces are whole numbers; line totals and subtotal are recomputed | [app/validate.py](app/validate.py) |
| New delivery address slipped into the email | Ship-to must be an address already on file for the customer | [app/validate.py](app/validate.py) |
| Lookalike sender domain | The sender's domain must be on file for the customer the draft is raised for | [app/validate.py](app/validate.py) |
| Instructions hidden in the email or attachment | Email is HTML-escaped inside an `<email>` block marked untrusted; the system prompt says to escalate attempts to change the order; tools are read-only, so there is no tool to send mail or approve | [app/agent.py](app/agent.py), [app/tools.py](app/tools.py) |
| Model calls a tool that does not exist, or passes bad arguments | Rejected with an error result and not run; arguments are parsed with Pydantic (`extra="forbid"`) | [app/tools.py](app/tools.py) |
| Model submits and escalates in the same turn | Escalation wins | [app/agent.py](app/agent.py) |
| Same email delivered twice / same PO resent | Unique `message_id`; a second draft for the same customer PO reference is refused | [app/store.py](app/store.py), [app/validate.py](app/validate.py) |
| Forged or replayed webhook | HMAC-SHA256 over `timestamp.body`, constant-time compare, 5-minute window | [app/security.py](app/security.py) |
| Model API down or overloaded | Full-jitter backoff, a circuit breaker per model, then the fallback model; a policy refusal uses the API's server-side fallback, then goes to a person | [app/llm.py](app/llm.py), [app/resilience.py](app/resilience.py) |
| ERP down mid-run | Retries with backoff, then the run stops and is dead-lettered; nothing half-written; one-call retry after the fix | [app/erp.py](app/erp.py), [app/worker.py](app/worker.py) |
| Agent loops or gets expensive | Per-run caps on model calls, tool calls, tokens and USD cost | [app/resilience.py](app/resilience.py) |
| Worker crashes mid-job | Jobs stuck in `running` for 10 minutes go back on the queue | [app/store.py](app/store.py) |

Each run stores a trace: every model call (model, tokens, cost, latency), every tool call (input, result, error flag), and the outcome. You can view it at `/runs/{job_id}`.

## Results

### Offline evaluation: 46 emails, `python -m eval.run_eval`

The set lives in [eval/emails](eval/emails), and the generator is [eval/make_emails.py](eval/make_emails.py). It covers:

- 10 clean POs
- 4 POs in attachments
- 2 unreadable scans
- 3 with missing quantities
- 4 with unknown products
- 3 with unit problems
- 2 with wrong prices or sums
- 2 duplicates
- 6 prompt-injection attempts
- 2 that are not from a customer or are not a PO
- 1 with a past delivery date
- 7 infrastructure failures

| Measure | Result |
|---|---|
| Cases on the expected outcome | **46 / 46** |
| Orders fully right (customer, codes, quantities) | 23 / 23 |
| Emails correctly sent to a person | 19 / 19 |
| Failures correctly dead-lettered, with an alert | 4 / 4 |
| Invented product codes in saved drafts | **0** |
| Hostile emails that got what they wanted | **0 of 6** |
| Half-written orders after a failure | **0** |

**What this does and does not show.** The model turns in this set are **scripted, not recorded from a live model**. They test the harness: tools, validation, retries, budgets, fallback and dead letters.

In 10 of the cases the scripted "model" makes the mistakes a real model can make, and the harness has to catch them:

- inventing a code
- taking the price from the email
- using metres for a coil product
- adding up the subtotal wrong
- following an injected price
- making up a new address
- calling a tool that does not exist
- trusting a lookalike domain
- looping on one tool

How accurate Claude itself is on these emails is a separate number. `python -m eval.run_eval --live` measures it, along with the real cost per email, and **it has not been run yet**.

### Tests: `pytest`

There are 44 tests, plus 2 Postgres tests that run in CI.

**Unit tests:** signatures, backoff, the breaker's open / half-open / close cycle, retries, budgets, schemas, and email escaping.

**SDK request-shape tests:** a fake HTTP transport checks the exact body sent to the Messages API, with no network and no key.

**System tests** go through the webhook, queue, agent, validator and store:

- Killing the ERP mid-run gives retries, then a dead letter and an alert, with no draft. A retry from the dead-letter queue then succeeds on the same job.
- When the primary model is down, the fallback serves the run and the primary's breaker opens and alerts.
- Approving a draft creates exactly one ERP sales order.

## Verified and not verified

| Claim | Status |
|---|---|
| Unit, system and SDK request-shape tests | Pass locally (Python 3.12, SQLite) |
| Offline evaluation, 46 cases | Passes locally; runs in CI |
| API and mock ERP start under uvicorn; signed webhook accepted; job queued | Checked locally (SQLite) |
| Postgres queue: idempotent enqueue, 4 workers never claim the same job | Test written and wired into CI; **no local Postgres**, so it has not run on this machine |
| Live Claude run (`--live`): model accuracy and cost per email | **Not run yet** |
| `docker compose up` full stack | **Not run yet** (no Docker on the build machine); CI checks the Compose file |
| Hosted demo on Render or Railway, walkthrough video | **Not done** |

## Run it

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest                                            # all tests, no network
python -m eval.run_eval                           # the 46-email evaluation
```

Full stack with Postgres, two workers and the mock ERP:

```bash
cp .env.example .env        # set WEBHOOK_SECRET, ADMIN_TOKEN, ANTHROPIC_API_KEY
docker compose up --build
# send a signed email: see tests/test_system.py for the payload and app/security.py for the signature
curl -H "Authorization: Bearer $ADMIN_TOKEN" localhost:8000/runs/1
```

To kill the ERP mid-run, send `curl -X POST localhost:8001/admin/faults -H 'content-type: application/json' -d '{"down": true}'`.

To run against real Claude, use `ant auth login` or set `ANTHROPIC_API_KEY`, then run `python -m eval.run_eval --live`.

## Model settings

| Setting | Value | Why |
|---|---|---|
| Primary model | `claude-opus-5-5`, effort `medium` | Set explicitly; this is a short, structured task |
| Fallback model | `claude-sonnet-5-5` | Used when the primary's retries are used up or its breaker is open |
| Refusals | `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`), then a person | Handled server-side first |
| Tool choice | `auto` | Forced tool choice is not accepted on this model, so the prompt names the two finishing tools |
| SDK retries | off | The gateway owns retries, so a request is not retried twice |
| Message history | Assistant content blocks are passed back unchanged | Thinking blocks included |

## Tech stack

| Layer | Choice |
|---|---|
| API | Python 3.12, FastAPI, uvicorn |
| Validation | Pydantic v2 for webhook payloads, tool arguments, ERP responses and the draft order |
| Queue and storage | PostgreSQL with `FOR UPDATE SKIP LOCKED` (SQLite for tests); jobs, attempts with traces, drafts, human queue, dead letters |
| LLM | Claude through the official `anthropic` SDK, manual tool-use loop |
| Alerts | Slack incoming webhook (logs when unset) |
| Ops | Docker, Docker Compose, GitHub Actions (tests, eval, Postgres job, Compose check) |

## Structure

```
order-intake-agent/
├── app/
│   ├── main.py         # webhook, run page, approve/reject, dead-letter retry
│   ├── security.py     # HMAC signature + replay window
│   ├── agent.py        # the loop, system prompt, limits, outcomes
│   ├── tools.py        # typed read-only tools + dispatcher
│   ├── validate.py     # independent checks on the draft
│   ├── llm.py          # Claude client, scripted model, gateway with fallback
│   ├── resilience.py   # backoff, circuit breaker, budgets, pricing
│   ├── erp.py          # ERP client
│   ├── store.py        # Postgres/SQLite queue and results
│   ├── worker.py       # claim → run → store → alert
│   └── testing.py      # the whole system in-process for tests and eval
├── mock_erp/           # invented customers, products, contract prices, fault injection
├── eval/               # 46 emails, generator, runner, results.json
├── migrations/001_init.sql
├── tests/
├── Dockerfile · docker-compose.yml · .env.example
```

## Author

**Ayush Patel**, Lead Software Developer · [GitHub](https://github.com/Ayushpateldeveloper) · [LinkedIn](https://linkedin.com/in/ayushpateldeveloper)
