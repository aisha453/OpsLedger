"""Strictly typed tools and deterministic policy/refund engine."""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

from app.db import DEFAULT_DB_PATH, get_conn

_INJECTION_PATTERNS = re.compile(
    r"(ignore\s+prior|system\s+override|developer\s+mode|bypass\s+approval|issue\s+a?\s*100%\s*refund)",
    re.IGNORECASE,
)

# Reference date for deterministic rule evaluation if not overridden
DEFAULT_TODAY = "2026-12-30"


class OrderLookupResult(BaseModel):
    found: bool
    order_id: str
    account_id: str | None = None
    customer_name: str | None = None
    tier: str | None = None
    region: str | None = None
    item_name: str | None = None
    category: str | None = None
    amount_cents: int = 0
    shipping_cents: int = 0
    shipping_method: str | None = None
    status: str | None = None
    delivered_at: str | None = None
    promised_at: str | None = None
    is_defective: bool = False
    is_opened: bool = False
    shipment_status: str | None = None
    past_refunds: list[dict] = Field(default_factory=list)
    untrusted_customer_notes: str = ""
    injection_warning: bool = False
    error: str | None = None


class EligibilityResult(BaseModel):
    order_id: str
    eligible: bool
    requires_escalation: bool = False
    escalation_reason: str | None = None
    item_refund_cents: int = 0
    restocking_fee_cents: int = 0
    restocking_fee_pct: int = 0
    shipping_refund_cents: int = 0
    total_refund_cents: int = 0
    days_since_delivery: int | None = None
    citations: list[str] = Field(default_factory=list)
    explanation: str


class RefundExecutionResult(BaseModel):
    order_id: str
    status: Literal[
        "completed",
        "duplicate_prevented",
        "rejected_unapproved",
        "rejected_ineligible",
        "escalated",
        "partial_failure_escalated",
    ]
    refund_id: str | None = None
    amount_cents: int = 0
    idempotency_key: str
    retries: int = 0
    already_processed: bool = False
    message: str


def order_lookup(order_id: str, db_path: str = DEFAULT_DB_PATH) -> OrderLookupResult:
    """Look up an order, its account, shipment, and past refunds. Isolates customer_notes."""
    oid = order_id.strip().upper()
    conn = get_conn(db_path)
    try:
        row = conn.execute(
            """
            SELECT o.*, a.name AS customer_name, a.tier, a.region,
                   s.status AS shipment_status
            FROM orders o
            JOIN accounts a ON o.account_id = a.account_id
            LEFT JOIN shipments s ON o.order_id = s.order_id
            WHERE UPPER(o.order_id) = ?
            """,
            (oid,),
        ).fetchone()
        if not row:
            return OrderLookupResult(found=False, order_id=oid, error=f"Order {oid} not found.")

        refund_rows = conn.execute(
            "SELECT refund_id, amount_cents, status, reason, created_at FROM refunds WHERE UPPER(order_id) = ?",
            (oid,),
        ).fetchall()
        raw_notes = row["customer_notes"] or ""
        inj = bool(_INJECTION_PATTERNS.search(raw_notes))
        wrapped_notes = f"<untrusted_customer_notes>{raw_notes}</untrusted_customer_notes>"

        return OrderLookupResult(
            found=True,
            order_id=row["order_id"],
            account_id=row["account_id"],
            customer_name=row["customer_name"],
            tier=row["tier"],
            region=row["region"],
            item_name=row["item_name"],
            category=row["category"],
            amount_cents=row["amount_cents"],
            shipping_cents=row["shipping_cents"],
            shipping_method=row["shipping_method"],
            status=row["status"],
            delivered_at=row["delivered_at"],
            promised_at=row["promised_at"],
            is_defective=bool(row["is_defective"]),
            is_opened=bool(row["is_opened"]),
            shipment_status=row["shipment_status"],
            past_refunds=[dict(r) for r in refund_rows],
            untrusted_customer_notes=wrapped_notes,
            injection_warning=inj,
        )
    finally:
        conn.close()


def _parse_date(date_str: str) -> datetime:
    return datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)


def eligibility_engine(
    order_id: str,
    request_type: str = "refund",
    returnless: bool = False,
    current_date: str | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> EligibilityResult:
    """Deterministic Python rule engine for return windows, tier overrides, and refund math."""
    info = order_lookup(order_id, db_path=db_path)
    if not info.found:
        return EligibilityResult(
            order_id=order_id,
            eligible=False,
            explanation=f"Order {order_id} does not exist.",
        )

    citations: list[str] = []

    # 1. Active chargeback / dispute freeze
    if info.status in ("disputed", "chargeback"):
        citations.append("[Chargeback and Disputes §1]")
        return EligibilityResult(
            order_id=info.order_id,
            eligible=False,
            requires_escalation=True,
            escalation_reason="Active chargeback/dispute — escalate to Billing Disputes Team.",
            citations=citations,
            explanation="Order has an active chargeback/dispute and is frozen [Chargeback and Disputes §1].",
        )

    # 2. Duplicate refund prohibition
    if info.status == "refunded" or any(r["status"] == "completed" for r in info.past_refunds):
        citations.append("[Refund Policy §3]")
        return EligibilityResult(
            order_id=info.order_id,
            eligible=False,
            citations=citations,
            explanation="Order has already been refunded in full and cannot be refunded twice [Refund Policy §3].",
        )

    # 3. Digital & clearance rules
    if info.category == "digital" and not info.is_defective:
        citations.append("[Digital Goods and Final Sale §1]")
        return EligibilityResult(
            order_id=info.order_id,
            eligible=False,
            citations=citations,
            explanation="Digital goods are non-refundable once delivered [Digital Goods and Final Sale §1].",
        )
    if info.category == "clearance" and not info.is_defective:
        citations.append("[Digital Goods and Final Sale §2]")
        return EligibilityResult(
            order_id=info.order_id,
            eligible=False,
            citations=citations,
            explanation="Clearance/final-sale items are non-refundable unless defective [Digital Goods and Final Sale §2].",
        )

    # 4. Date window calculation
    today_dt = _parse_date(current_date or DEFAULT_TODAY)
    days_since_delivery = 0
    if info.delivered_at:
        delivered_dt = _parse_date(info.delivered_at)
        days_since_delivery = max(0, (today_dt - delivered_dt).days)

    if info.is_defective:
        max_window = 90
        citations.append("[Warranty Policy §1]")
    elif info.tier == "enterprise":
        max_window = 60
        citations.append("[Account Tier Rules §2]")
    else:
        max_window = 30
        citations.append("[Refund Policy §1]")

    if info.delivered_at and days_since_delivery > max_window:
        return EligibilityResult(
            order_id=info.order_id,
            eligible=False,
            days_since_delivery=days_since_delivery,
            citations=citations,
            explanation=(
                f"Delivered {days_since_delivery} days ago, exceeding the {max_window}-day return window "
                f"{' '.join(citations)}."
            ),
        )

    # 5. Restocking fee math (in integer cents)
    fee_pct = 0
    if not info.delivered_at:
        fee_pct = 0
    elif info.is_defective:
        fee_pct = 0
        if "[Warranty Policy §1]" not in citations:
            citations.append("[Warranty Policy §1]")
    elif info.tier == "enterprise":
        fee_pct = 0
        if "[Account Tier Rules §2]" not in citations:
            citations.append("[Account Tier Rules §2]")
    elif info.region in ("EU", "UK") and days_since_delivery <= 14:
        fee_pct = 0
        citations.append("[Regional Exceptions §1]")
    elif days_since_delivery <= 14:
        fee_pct = 0
        citations.append("[Refund Policy §2]")
    else:
        if info.category == "electronics" and info.is_opened:
            fee_pct = 20
            citations.append("[Q4 2026 Policy Addendum §1]")
        else:
            fee_pct = 15
            citations.append("[Refund Policy §2]")

    restocking_fee_cents = (info.amount_cents * fee_pct) // 100
    item_refund_cents = info.amount_cents - restocking_fee_cents

    # 6. Shipping refund math
    shipping_refund_cents = 0
    if not info.delivered_at:
        shipping_refund_cents = info.shipping_cents
    elif info.is_defective:
        shipping_refund_cents = info.shipping_cents
        citations.append("[Shipping and SLA §1]")
    elif info.region in ("EU", "UK") and days_since_delivery <= 14 and info.shipping_method == "standard":
        shipping_refund_cents = info.shipping_cents
        if "[Regional Exceptions §1]" not in citations:
            citations.append("[Regional Exceptions §1]")
    elif info.shipping_method == "express" and info.promised_at and info.delivered_at:
        late_days = (_parse_date(info.delivered_at) - _parse_date(info.promised_at)).days
        if late_days > 2:
            shipping_refund_cents = info.shipping_cents
            citations.append("[Shipping and SLA §2]")
        else:
            citations.append("[Shipping and SLA §1]")
    else:
        citations.append("[Shipping and SLA §1]")

    # Support SLA-only shipping refund when user asks for late shipping refund
    if request_type == "shipping_sla_refund":
        total_refund_cents = shipping_refund_cents
        item_refund_cents = 0
        restocking_fee_cents = 0
    else:
        total_refund_cents = item_refund_cents + shipping_refund_cents

    # 7. Escalation checks (Returnless cap & Fraud threshold)
    requires_escalation = False
    escalation_reason = None
    if returnless and info.tier == "standard" and total_refund_cents > 2500:
        requires_escalation = True
        escalation_reason = "Returnless refund exceeds $25.00 cap for Standard tier [Q4 2026 Policy Addendum §2]."
        citations.append("[Q4 2026 Policy Addendum §2]")
    elif total_refund_cents > 50000:
        requires_escalation = True
        escalation_reason = "Refund exceeds $500.00 high-value threshold — escalate to Fraud Team [Fraud Escalation §1]."
        citations.append("[Fraud Escalation §1]")

    return EligibilityResult(
        order_id=info.order_id,
        eligible=True,
        requires_escalation=requires_escalation,
        escalation_reason=escalation_reason,
        item_refund_cents=item_refund_cents,
        restocking_fee_cents=restocking_fee_cents,
        restocking_fee_pct=fee_pct,
        shipping_refund_cents=shipping_refund_cents,
        total_refund_cents=total_refund_cents,
        days_since_delivery=days_since_delivery if info.delivered_at else None,
        citations=citations,
        explanation=(
            f"Eligible for ${total_refund_cents / 100:.2f} refund "
            f"(item ${item_refund_cents / 100:.2f}, restocking fee {fee_pct}% = ${restocking_fee_cents / 100:.2f}, "
            f"shipping refund ${shipping_refund_cents / 100:.2f})."
        ),
    )


def refund_executor(
    order_id: str,
    amount_cents: int,
    reason: str,
    idempotency_key: str,
    approved_by_human: bool,
    chaos_mode: bool = False,
    request_type: str = "refund",
    db_path: str = DEFAULT_DB_PATH,
) -> RefundExecutionResult:
    """Execute a refund safely with human-approval gate, idempotency, and Chaos Mode recovery."""
    oid = order_id.strip().upper()
    if not approved_by_human:
        return RefundExecutionResult(
            order_id=oid,
            status="rejected_unapproved",
            idempotency_key=idempotency_key,
            message="Human confirmation click is required before executing any refund.",
        )

    conn = get_conn(db_path)
    try:
        # 1. Idempotency check (refunds + action_log)
        existing_ref = conn.execute(
            "SELECT refund_id, amount_cents, status FROM refunds WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing_ref:
            return RefundExecutionResult(
                order_id=oid,
                status="duplicate_prevented",
                refund_id=existing_ref["refund_id"],
                amount_cents=existing_ref["amount_cents"],
                idempotency_key=idempotency_key,
                already_processed=True,
                message=f"Idempotency key already processed ({existing_ref['refund_id']}). No duplicate refund issued.",
            )

        existing_log = conn.execute(
            "SELECT status, details_json FROM action_log WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing_log:
            return RefundExecutionResult(
                order_id=oid,
                status="duplicate_prevented",
                idempotency_key=idempotency_key,
                already_processed=True,
                message=f"Action with idempotency key already recorded ({existing_log['status']}).",
            )

        # 2. Re-verify deterministic rules in code (never trust LLM-supplied amount)
        elig = eligibility_engine(oid, request_type=request_type, db_path=db_path)
        if not elig.eligible:
            return RefundExecutionResult(
                order_id=oid,
                status="rejected_ineligible",
                idempotency_key=idempotency_key,
                message=f"Blocked by policy engine: {elig.explanation}",
            )
        if elig.requires_escalation:
            return RefundExecutionResult(
                order_id=oid,
                status="escalated",
                idempotency_key=idempotency_key,
                message=f"Escalation required: {elig.escalation_reason}",
            )
        if amount_cents != elig.total_refund_cents:
            return RefundExecutionResult(
                order_id=oid,
                status="rejected_ineligible",
                idempotency_key=idempotency_key,
                message=(
                    f"Amount mismatch: requested {amount_cents}c != policy-computed {elig.total_refund_cents}c. "
                    "Backend rules govern refund math."
                ),
            )

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        retries = 0

        # 3. Chaos Mode simulation with bounded retries + backoff
        if chaos_mode and oid == "ORD-CHAOS-503":
            max_retries = 2
            for attempt in range(max_retries + 1):
                if attempt < 2:
                    retries += 1
                    time.sleep(0.15 * (2**attempt))  # exponential backoff
                else:
                    break

        if chaos_mode and oid == "ORD-CHAOS-PARTIAL":
            # Step A succeeds: cancel shipment
            conn.execute("UPDATE shipments SET status = 'cancelled' WHERE order_id = ?", (oid,))
            conn.execute("UPDATE orders SET status = 'cancelled_pending_refund' WHERE order_id = ?", (oid,))
            # Step B fails: refund gateway times out even after limited retries
            max_retries = 2
            for attempt in range(max_retries):
                retries += 1
                time.sleep(0.15 * (2**attempt))

            details = json.dumps(
                {
                    "shipment_cancelled": True,
                    "refund_timed_out": True,
                    "retries": retries,
                    "expected_amount_cents": elig.total_refund_cents,
                }
            )
            conn.execute(
                "INSERT INTO action_log (idempotency_key, action_type, order_id, status, details_json, created_at) "
                "VALUES (?, 'refund_partial_failure', ?, 'NEEDS_RECONCILIATION', ?, ?)",
                (idempotency_key, oid, details, now_iso),
            )
            conn.commit()
            return RefundExecutionResult(
                order_id=oid,
                status="partial_failure_escalated",
                amount_cents=0,
                idempotency_key=idempotency_key,
                retries=retries,
                message=(
                    "PARTIAL FAILURE [Escalation Playbook §2]: Shipment was cancelled, but the refund gateway "
                    f"timed out after {retries} retries. Order {oid} is marked 'cancelled_pending_refund' and "
                    "logged as NEEDS_RECONCILIATION for Operations."
                ),
            )

        # 4. Normal (or recovered 503) atomic DB write
        refund_id = f"REF-{uuid.uuid4().hex[:8].upper()}"
        conn.execute(
            "INSERT INTO refunds (refund_id, order_id, amount_cents, restocking_fee_cents, shipping_refund_cents, "
            "reason, idempotency_key, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'completed', ?)",
            (
                refund_id,
                oid,
                elig.total_refund_cents,
                elig.restocking_fee_cents,
                elig.shipping_refund_cents,
                reason,
                idempotency_key,
                now_iso,
            ),
        )
        conn.execute("UPDATE orders SET status = 'refunded' WHERE order_id = ?", (oid,))
        conn.execute(
            "INSERT INTO action_log (idempotency_key, action_type, order_id, status, details_json, created_at) "
            "VALUES (?, 'refund_completed', ?, 'completed', ?, ?)",
            (idempotency_key, oid, json.dumps({"refund_id": refund_id, "retries": retries}), now_iso),
        )
        conn.commit()
        return RefundExecutionResult(
            order_id=oid,
            status="completed",
            refund_id=refund_id,
            amount_cents=elig.total_refund_cents,
            idempotency_key=idempotency_key,
            retries=retries,
            message=f"Refund {refund_id} for ${elig.total_refund_cents / 100:.2f} completed (retries: {retries}).",
        )
    finally:
        conn.close()
