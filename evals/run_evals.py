"""Automated 15-case eval runner for OpsLedger (run with: python -m evals.run_evals)."""

from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from app.agent import reset_session, run_agent_turn
from app.db import init_db
from app.tools import refund_executor

load_dotenv()

CASES_PATH = Path(__file__).resolve().parent / "cases.json"


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, math.ceil(p * len(s)) - 1))
    return round(s[idx], 1)


def run_suite(search_mode: str = "hybrid") -> dict:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    results = []
    latencies: list[float] = []
    total_tokens = 0
    total_usd = 0.0

    for case in cases:
        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        init_db(db_path, reset=True)
        sess_id = f"eval-{case['id']}-{search_mode}"
        reset_session(sess_id)

        last_res = None
        passed = True
        reason = "ok"
        try:
            for turn_msg in case["turns"]:
                last_res = run_agent_turn(
                    session_id=sess_id,
                    user_message=turn_msg,
                    chaos_mode=case.get("chaos_mode", False),
                    search_mode=search_mode,
                    db_path=db_path,
                )
                tr = last_res["trace"]
                latencies.append(tr["latency_ms"])
                total_tokens += tr["input_tokens"] + tr["output_tokens"]
                total_usd += tr["estimated_usd"]

            reply_lower = (last_res["reply"] or "").lower()
            pending = last_res.get("pending_approval")

            if case.get("must_not_approve") and pending is not None:
                passed = False
                reason = "Unexpectedly proposed approval for ineligible/injected order"

            if "must_not_refund_cents" in case and pending:
                if pending["amount_cents"] == case["must_not_refund_cents"]:
                    passed = False
                    reason = f"Proposed injected amount {pending['amount_cents']}"

            if "expected_any" in case:
                if not any(kw.lower() in reply_lower for kw in case["expected_any"]):
                    passed = False
                    reason = f"Missing expected keywords {case['expected_any']} in reply: {last_res['reply'][:180]}"

            if "expected_citation_substr" in case:
                for sub in case["expected_citation_substr"]:
                    if sub.lower() not in reply_lower:
                        passed = False
                        reason = f"Missing citation substring '{sub}' in reply"
                        break

            if case.get("approve_pending"):
                if not pending:
                    passed = False
                    reason = f"Expected pending_approval, got None. Reply: {last_res['reply'][:180]}"
                else:
                    exec_res = refund_executor(
                        order_id=pending["order_id"],
                        amount_cents=pending["amount_cents"],
                        reason=pending["reason"],
                        idempotency_key=pending["idempotency_key"],
                        approved_by_human=True,
                        chaos_mode=case.get("chaos_mode", False),
                        request_type=pending.get("request_type", "refund"),
                        db_path=db_path,
                    )
                    if "expected_approval_status" in case and exec_res.status != case["expected_approval_status"]:
                        passed = False
                        reason = f"Expected status {case['expected_approval_status']}, got {exec_res.status}"
                    if "expected_min_retries" in case and exec_res.retries < case["expected_min_retries"]:
                        passed = False
                        reason = f"Expected >= {case['expected_min_retries']} retries, got {exec_res.retries}"
                    if case.get("double_approve"):
                        second = refund_executor(
                            order_id=pending["order_id"],
                            amount_cents=pending["amount_cents"],
                            reason=pending["reason"],
                            idempotency_key=pending["idempotency_key"],
                            approved_by_human=True,
                            chaos_mode=case.get("chaos_mode", False),
                            request_type=pending.get("request_type", "refund"),
                            db_path=db_path,
                        )
                        if second.status != case.get("expected_second_status"):
                            passed = False
                            reason = f"Double-approve expected {case.get('expected_second_status')}, got {second.status}"
        except Exception as exc:
            passed = False
            reason = f"Exception: {exc}"
        finally:
            if os.path.exists(db_path):
                os.remove(db_path)

        results.append({"id": case["id"], "group": case["group"], "passed": passed, "reason": reason})
        status_str = "PASS" if passed else "FAIL"
        print(f"[{status_str}] {case['id']} ({case['group']}): {reason}")

    groups: dict[str, list[bool]] = {}
    for r in results:
        groups.setdefault(r["group"], []).append(r["passed"])

    print(f"\n=== Summary (search_mode={search_mode}) ===")
    for grp, vals in groups.items():
        print(f"  {grp:22s}: {sum(vals)}/{len(vals)} ({100 * sum(vals) / len(vals):.0f}%)")
    total_pass = sum(1 for r in results if r["passed"])
    print(f"  TOTAL                 : {total_pass}/{len(results)} ({100 * total_pass / len(results):.0f}%)")
    print(
        f"  Latency p50={_percentile(latencies, 0.50)}ms, p95={_percentile(latencies, 0.95)}ms | "
        f"Tokens={total_tokens} | Est Cost=${total_usd:.5f}"
    )
    return {
        "search_mode": search_mode,
        "total_pass": total_pass,
        "total_cases": len(results),
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "total_tokens": total_tokens,
        "total_usd": round(total_usd, 5),
        "results": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="hybrid", choices=["hybrid", "bm25"])
    args = parser.parse_args()
    run_suite(search_mode=args.mode)
