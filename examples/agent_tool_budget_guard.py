#!/usr/bin/env python3
"""
Framework-Agnostic AI Agent Tool Budget Guard (Zero External Dependencies).

Shows how to wrap any paid API or MCP tool function (compatible with Claude Tool Use,
OpenAI Agents SDK, LangGraph, CrewAI, or custom Python loops) so spend caps, allowlists,
SQLite WAL crash-safe idempotency, and a 1-call kill switch are enforced OUTSIDE the LLM prompt.

Run:
    python examples/agent_tool_budget_guard.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))

from nyxsynth import Nyx402Paywall, NyxAgentWallet, NyxPaymentError  # noqa: E402


def budget_guarded_tool(
    wallet: NyxAgentWallet,
    paywall: Nyx402Paywall,
    resource: str,
) -> Callable[[Callable[..., Any]], Callable[..., Dict[str, Any]]]:
    """Wrap any Python agent tool so payments fail closed with structured JSON for the LLM loop."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Dict[str, Any]]:
        def wrapped(*args: Any, idempotency_key: str, **kwargs: Any) -> Dict[str, Any]:
            challenge = paywall.challenge(resource=resource)
            try:
                proof = wallet.pay_402(challenge, idempotency_key=idempotency_key)
            except NyxPaymentError as exc:
                # Return structured JSON (error_code, retryable, remaining_nyx, retry_after_seconds)
                # so the agent loop stops or backs off cleanly instead of blind retrying.
                return {"ok": False, **exc.to_dict()}

            receipt = paywall.verify_payment(proof)
            wallet.confirm_attempt(idempotency_key)
            result = fn(*args, **kwargs)
            return {"ok": True, "result": result, "receipt": receipt}

        return wrapped

    return decorator


def run_example() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="nyx_tool_guard_") as td:
        w_db = Path(td) / "agent_wallet.db"
        p_db = Path(td) / "tool_paywall.db"

        with (
            Nyx402Paywall(price_nyx="0.5", recipient="bcp1search_api", fee_nyx="0.001", state_path=p_db) as pw,
            NyxAgentWallet(balance_nyx="10", state_path=w_db) as wallet,
        ):
            wallet.attach_mandate(
                max_total_nyx="1.0",
                max_per_tx_nyx="0.5",
                allowlist=["bcp1search_api"],
                window_seconds=3600,
            )

            @budget_guarded_tool(wallet, pw, resource="/tools/web_search")
            def web_search(query: str) -> str:
                return f"search_results_for:{query}"

            r1 = web_search("post-quantum ML-DSA-65", idempotency_key="call-1")
            r2 = web_search("HTTP 402 idempotency", idempotency_key="call-2")
            r3 = web_search("runaway loop call 3", idempotency_key="call-3")  # Blocked by 1.0 NYX hourly cap!

            assert r1["ok"] is True
            assert r2["ok"] is True
            assert r3["ok"] is False and r3["error_code"] == "budget_exhausted" and r3["retryable"] is True

            return {
                "call_1_ok": r1["ok"],
                "call_2_ok": r2["ok"],
                "call_3_blocked_structured": {
                    "ok": r3["ok"],
                    "error_code": r3["error_code"],
                    "retryable": r3["retryable"],
                    "remaining_nyx": r3["remaining_nyx"],
                    "retry_after_seconds": r3["retry_after_seconds"],
                },
            }


if __name__ == "__main__":
    print(json.dumps(run_example(), indent=2))
