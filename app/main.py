"""FastAPI server for OpsLedger UI, multi-turn chat, approval gate, and live DB state."""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import reset_session, run_agent_turn
from app.db import DEFAULT_DB_PATH, get_conn, init_db
from app.tools import refund_executor

load_dotenv()

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app = FastAPI(title="OpsLedger", version="1.0.0")


@app.on_event("startup")
def _startup() -> None:
    init_db(DEFAULT_DB_PATH, reset=False)


class ChatRequest(BaseModel):
    session_id: str = "default"
    message: str
    chaos_mode: bool = False
    search_mode: str = "hybrid"


class ApproveRequest(BaseModel):
    order_id: str
    amount_cents: int
    reason: str
    idempotency_key: str
    chaos_mode: bool = False
    request_type: str = "refund"


class ResetRequest(BaseModel):
    session_id: str | None = None


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/api/chat")
def api_chat(req: ChatRequest) -> dict:
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    try:
        return run_agent_turn(
            session_id=req.session_id,
            user_message=req.message,
            chaos_mode=req.chaos_mode,
            search_mode=req.search_mode,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/approve")
def api_approve(req: ApproveRequest) -> dict:
    res = refund_executor(
        order_id=req.order_id,
        amount_cents=req.amount_cents,
        reason=req.reason,
        idempotency_key=req.idempotency_key,
        approved_by_human=True,
        chaos_mode=req.chaos_mode,
        request_type=req.request_type,
    )
    return res.model_dump()


@app.get("/api/state")
def api_state() -> dict:
    conn = get_conn(DEFAULT_DB_PATH)
    try:
        orders = [
            dict(r)
            for r in conn.execute(
                """
                SELECT o.order_id, a.name AS customer, a.tier, a.region, o.item_name,
                       o.category, o.amount_cents, o.shipping_cents, o.status,
                       o.delivered_at, o.is_defective, o.is_opened, s.status AS shipment_status
                FROM orders o
                JOIN accounts a ON o.account_id = a.account_id
                LEFT JOIN shipments s ON o.order_id = s.order_id
                ORDER BY o.order_id
                """
            ).fetchall()
        ]
        refunds = [
            dict(r)
            for r in conn.execute(
                "SELECT refund_id, order_id, amount_cents, restocking_fee_cents, shipping_refund_cents, "
                "reason, idempotency_key, status, created_at FROM refunds ORDER BY created_at DESC"
            ).fetchall()
        ]
        action_log = [
            dict(r)
            for r in conn.execute(
                "SELECT id, idempotency_key, action_type, order_id, status, details_json, created_at "
                "FROM action_log ORDER BY id DESC LIMIT 20"
            ).fetchall()
        ]
        return {"orders": orders, "refunds": refunds, "action_log": action_log}
    finally:
        conn.close()


@app.post("/api/reset")
def api_reset(req: ResetRequest | None = None) -> dict:
    init_db(DEFAULT_DB_PATH, reset=True)
    if req and req.session_id:
        reset_session(req.session_id)
    return {"status": "reset_complete"}


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
