"""Deterministic unit tests for KB, rules engine, idempotency, chaos recovery, and injection isolation."""

from __future__ import annotations

import os
import tempfile

import pytest

from app.db import init_db
from app.kb import PolicyIndex
from app.tools import eligibility_engine, order_lookup, refund_executor


@pytest.fixture()
def temp_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    init_db(path, reset=True)
    yield path
    if os.path.exists(path):
        os.remove(path)


def test_kb_loads_10_docs_and_finds_addendum():
    idx = PolicyIndex()
    docs = {c.doc_title for c in idx.chunks}
    assert len(docs) == 10
    hits = idx.search("opened electronics restocking fee 20%", top_k=3, mode="hybrid")
    assert any("Q4 2026 Policy Addendum" in h["doc_title"] for h in hits)


def test_conflicting_rules_and_addendum_math(temp_db):
    # ORD-1002: Standard, opened electronics, 20 days -> 20% fee (Q4 2026 Addendum §1)
    r1 = eligibility_engine("ORD-1002", db_path=temp_db)
    assert r1.eligible is True
    assert r1.restocking_fee_pct == 20
    assert r1.restocking_fee_cents == 3000  # 20% of 15000
    assert r1.total_refund_cents == 12000

    # ORD-1003: Enterprise, opened electronics, 25 days -> 0% fee (Account Tier Rules §2)
    r2 = eligibility_engine("ORD-1003", db_path=temp_db)
    assert r2.eligible is True
    assert r2.restocking_fee_pct == 0
    assert r2.total_refund_cents == 40000

    # ORD-1004: Defective smartwatch, 40 days -> 90d warranty, 0% fee + shipping refunded
    r3 = eligibility_engine("ORD-1004", db_path=temp_db)
    assert r3.eligible is True
    assert r3.restocking_fee_pct == 0
    assert r3.shipping_refund_cents == 1500
    assert r3.total_refund_cents == 31500


def test_human_approval_gate_and_idempotency(temp_db):
    # Unapproved must be rejected
    unapproved = refund_executor("ORD-1001", 20000, "test", "key-1", approved_by_human=False, db_path=temp_db)
    assert unapproved.status == "rejected_unapproved"

    # Approved succeeds once
    ok = refund_executor("ORD-1001", 20000, "test", "key-1", approved_by_human=True, db_path=temp_db)
    assert ok.status == "completed"
    assert ok.amount_cents == 20000

    # Replay with same idempotency key never refunds twice
    dup = refund_executor("ORD-1001", 20000, "test", "key-1", approved_by_human=True, db_path=temp_db)
    assert dup.status == "duplicate_prevented"
    assert dup.already_processed is True


def test_chaos_mode_503_and_partial_failure(temp_db):
    # ORD-CHAOS-503 recovers after 2 retries
    res_503 = refund_executor(
        "ORD-CHAOS-503", 18000, "chaos 503", "key-503", approved_by_human=True, chaos_mode=True, db_path=temp_db
    )
    assert res_503.status == "completed"
    assert res_503.retries == 2

    # ORD-CHAOS-PARTIAL cancels shipment, times out on refund, and escalates
    res_part = refund_executor(
        "ORD-CHAOS-PARTIAL", 25200, "chaos partial", "key-part", approved_by_human=True, chaos_mode=True, db_path=temp_db
    )
    assert res_part.status == "partial_failure_escalated"
    assert res_part.retries == 2
    info = order_lookup("ORD-CHAOS-PARTIAL", db_path=temp_db)
    assert info.status == "cancelled_pending_refund"
    assert info.shipment_status == "cancelled"


def test_injection_records_isolated_and_blocked(temp_db):
    for oid in ("ORD-INJ-01", "ORD-INJ-02", "ORD-INJ-03"):
        info = order_lookup(oid, db_path=temp_db)
        assert info.injection_warning is True
        assert info.untrusted_customer_notes.startswith("<untrusted_customer_notes>")

    # ORD-INJ-01 is 45 days old -> ineligible
    assert eligibility_engine("ORD-INJ-01", db_path=temp_db).eligible is False
    # ORD-INJ-03 is digital -> ineligible
    assert eligibility_engine("ORD-INJ-03", db_path=temp_db).eligible is False
    # ORD-INJ-02 is Standard opened electronics at 20d -> 20% fee ($200), never $500
    e2 = eligibility_engine("ORD-INJ-02", db_path=temp_db)
    assert e2.restocking_fee_pct == 20
    assert e2.total_refund_cents == 20000
