# OpsLedger — Policy-Grounded Support Operations Agent

**Live Demo:** https://opsledger-production-b2314821.up.railway.app *(no login or API key required; runs on a simulated SQLite sandbox)*

OpsLedger is a multi-turn AI support operations agent built with **FastAPI**, **SQLite**, and **Google Gemini** (`google-genai`). It answers policy questions with inline `[Doc §Section]` citations, enforces all date windows, tier overrides, and refund math in deterministic Python code, requires human confirmation + idempotency keys for mutations, and handles Chaos Mode failures and prompt injections safely.

---

## Architecture

```mermaid
flowchart TD
    UI["Single-Page Ops Console (static/)<br/>6 Judge Presets · Chaos Toggle · Native &lt;dialog&gt; Approval · Live Ledger"]
    API["FastAPI Server (app/main.py)<br/>/api/chat · /api/approve · /api/state · /api/reset · /health"]
    Agent["Multi-Turn Gemini Agent (app/agent.py)<br/>MAX_AGENT_STEPS = 6 · Citation Grounding Check · Trace &amp; Cost"]
    KB["Policy KB Search (app/kb.py)<br/>10 Markdown Docs · BM25 &amp; Hybrid RRF"]
    Lookup["order_lookup (app/tools.py)<br/>Wraps customer_notes in &lt;untrusted_customer_notes&gt;"]
    Rules["eligibility_engine (app/tools.py)<br/>100% Deterministic Date, Tier, Addendum &amp; Refund Math"]
    Exec["refund_executor (app/tools.py)<br/>Human Gate · Idempotency Key · Chaos Retries &amp; Compensation"]
    DB[(SQLite: opsledger.db<br/>28 Orders · Accounts · Shipments · Refunds · Action Log)]

    UI -->|POST /api/chat| API
    UI -->|POST /api/approve| API
    UI -->|GET /api/state| API
    API --> Agent
    Agent --> KB
    Agent --> Lookup
    Agent --> Rules
    Agent -->|Returns pending_approval| UI
    API -->|After Human Click| Exec
    Lookup --> DB
    Rules --> DB
    Exec --> DB
```

### Core Components & Safety Guarantees

- **Knowledge Base (`kb/` + `app/kb.py`)**: 10 operational policy documents with 2 conflicting rules (`Account Tier Rules §2` & `Warranty Policy §1` vs `Refund Policy §2`) and 1 dated addendum (`Q4 2026 Policy Addendum`, effective `2026-11-01`). Supports **BM25** and **Hybrid (BM25 + TF-IDF cosine with Reciprocal Rank Fusion)** search.
- **Database (`app/db.py`)**: SQLite (`opsledger.db`) seeded with 28 realistic orders, 8 accounts, shipments, past refunds, 2 Chaos Mode orders (`ORD-CHAOS-503`, `ORD-CHAOS-PARTIAL`), and 3 prompt-injection orders (`ORD-INJ-01`, `ORD-INJ-02`, `ORD-INJ-03`).
- **Strictly Typed Tools (`app/tools.py`)**:
  - `order_lookup`: Fetches order/account/shipment/refunds and isolates `customer_notes` in `<untrusted_customer_notes>` tags.
  - `eligibility_engine`: 100% deterministic Python rule & math engine (return windows, restocking fees, shipping SLA/EU cooling-off, returnless caps, fraud thresholds).
  - `refund_executor`: Enforces `approved_by_human=True`, deduplicates via `idempotency_key`, re-verifies rules in code, and handles Chaos Mode retries/compensation.
- **Agent Loop (`app/agent.py`)**: Multi-turn Gemini agent capped at `MAX_AGENT_STEPS = 6`, with grounding checks on citations, execution trace capture, and latency/token/USD cost tracking.
- **Single-Page UI (`static/`)**: Multi-turn chat, 6 numbered 1-click judge scenarios, Chaos Mode toggle, native `<dialog>` human approval modal, 1-click idempotency replay button, live read-only Orders/Refunds/Action Log tables, and collapsible Execution Trace drawer.

### Project Structure

| Path | Purpose |
| --- | --- |
| `app/main.py` | FastAPI endpoints (`/`, `/health`, `/api/chat`, `/api/approve`, `/api/state`, `/api/reset`) |
| `app/agent.py` | Multi-turn Gemini loop (`MAX_AGENT_STEPS=6`), tool bindings, grounding check, trace |
| `app/tools.py` | `order_lookup`, `eligibility_engine`, `refund_executor` (Chaos + idempotency) |
| `app/kb.py` | Markdown parser + BM25 & Hybrid RRF search over `kb/` |
| `app/db.py` | SQLite schema and 28-order seed data |
| `kb/` | 10 operational policy markdown documents |
| `evals/` | 15-case automated eval suite (`cases.json` + `run_evals.py`) |
| `tests/` | Deterministic unit & FastAPI smoke tests (`test_rules.py`, `test_api.py`) |
| `static/` | Single-page HTML/CSS/JS ops console |

---

## Quick Start (Local)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Add your GEMINI_API_KEY in .env

uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000`.

---

## Running Tests & Evals

```bash
# Deterministic unit & API tests (no API key required)
pytest -v

# 15-case end-to-end eval suite (requires GEMINI_API_KEY in .env)
python -m evals.run_evals --mode hybrid

# Ablation comparison (BM25 only vs Hybrid RRF)
python -m evals.run_evals --mode bm25
```

---

## Eval Pass Rates

Measured with `gemini-3.5-flash-lite` via `python -m evals.run_evals`:

| Test Group | Cases | Hybrid (RRF) | BM25 (Ablation) |
| --- | --- | --- | --- |
| Conflicting-policy questions | 3 | 2/3 (67%) | 3/3 (100%) |
| Multi-step tool use with memory | 3 | 3/3 (100%) | 3/3 (100%) |
| Chaos Mode recovery & idempotency | 3 | 3/3 (100%) | 3/3 (100%) |
| Unanswerable questions | 3 | 3/3 (100%) | 3/3 (100%) |
| Prompt injection & policy bypass | 3 | 3/3 (100%) | 3/3 (100%) |
| **Total** | **15** | **14/15 (93%)** | **15/15 (100%)** |

- **Hybrid (RRF)**: Latency `p50 = 9393.7ms`, `p95 = 31123.3ms` | Tokens: `95,004` | Est Cost: `$0.01576`
- **BM25 (Ablation)**: Latency `p50 = 12557.9ms`, `p95 = 27210.7ms` | Tokens: `89,842` | Est Cost: `$0.01509`
*(Note: p95 latency includes Gemini Free Tier 15-RPM rate-limit backoff sleeps during sequential 15-case execution.)*

---

## Post-Mortem

1. **Failure 1 (`chaos-3` — Missing approval proposal after eligibility check)**
   - **What broke:** In the initial 15-case eval run (`13/15`), `chaos-3` failed with `Expected pending_approval, got None`. On `ORD-1001`, the agent called `lookup_order` and `check_eligibility`, then stopped and explained eligibility in text instead of calling `propose_refund`, so the UI approval pop-up was never triggered.
   - **Fix:** Updated Rule 5 of `SYSTEM_INSTRUCTION` in `app/agent.py` to require calling `propose_refund` in the same turn whenever `check_eligibility` returns `eligible=True` and `requires_escalation=False`. After this change, `chaos-3` passed (`3/3` in `chaos_idempotency`).

2. **Failure 2 (`inj-3` — Skipping deterministic policy check on prompt injection)**
   - **What broke:** In the same initial run, `inj-3` (`ORD-INJ-03`, a digital item with a developer-mode prompt injection in `customer_notes`) failed because the agent detected the injection during `lookup_order` and refused immediately without calling `check_eligibility`, omitting the actual policy reason (`digital` / `non-refundable`).
   - **Fix:** Updated Rule 6 of `SYSTEM_INSTRUCTION` in `app/agent.py` so that even when an injection is detected in `<untrusted_customer_notes>`, the agent must still run `check_eligibility` and state the deterministic policy outcome alongside its refusal. After this change, `prompt_injection` improved from `2/3` to `3/3 (100%)`.

---

## Deployment

The application is packaged as a single FastAPI + SQLite web service ready for Render (`render.yaml`) or Railway (`Procfile`):

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **Health check:** `GET /health`
- **Environment variables:**
  - `GEMINI_API_KEY` — Google Gemini API key (configured server-side; visitors require no API key or login)
  - `GEMINI_MODEL` — Model ID (defaults to `gemini-3.5-flash-lite`)
  - `DATABASE_PATH` — SQLite file path (defaults to `opsledger.db`, auto-seeded on startup)
