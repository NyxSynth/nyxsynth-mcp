"""Unit tests for v0.2.5 structured errors, timed budget windows, kill-switch audit logs, and MCP policy eval."""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT))

import nyxsynth_mcp  # noqa: E402
from nyxsynth import Nyx402Paywall, NyxAgentWallet, NyxPaymentError  # noqa: E402


class TestStructuredErrorsAndAuditLog(unittest.TestCase):
    def test_budget_exhausted_returns_reset_window_and_retry_after(self) -> None:
        t0 = int(time.time())
        w = NyxAgentWallet(balance_nyx="50")
        w.attach_mandate(max_total_nyx="1", max_per_tx_nyx="1", allowlist=["bcp1p"], window_seconds=3600, now=t0)
        pw = Nyx402Paywall(price_nyx="1", recipient="bcp1p", fee_nyx="0.0001")
        p1 = w.pay_402(pw.challenge(), idempotency_key="r1", now=t0 + 5)
        pw.verify_payment(p1)
        w.confirm_attempt("r1")

        with self.assertRaises(NyxPaymentError) as ctx:
            w.pay_402(pw.challenge(), idempotency_key="r2", now=t0 + 60)
        d = ctx.exception.to_dict()
        self.assertEqual(d["error_code"], "budget_exhausted")
        self.assertTrue(d["retryable"])
        self.assertEqual(d["remaining_nnyx"], 0)
        self.assertEqual(d["reset_at"], t0 + 3600)
        self.assertEqual(d["retry_after_seconds"], 3540)

    def test_kill_switch_captures_decision_time_audit_event(self) -> None:
        w = NyxAgentWallet(balance_nyx="20")
        w.attach_mandate(max_total_nyx="5", max_per_tx_nyx="1", allowlist=["bcp1p"])
        pw = Nyx402Paywall(price_nyx="1", recipient="bcp1p")
        w.pay_402(pw.challenge(), idempotency_key="pending-1")
        ev = w.kill_switch(reason="retry_spike", triggered_by="ops-bot", metadata={"alert": "A-9"})
        self.assertEqual(ev["pending_attempts_count"], 1)
        self.assertEqual(ev["reason"], "retry_spike")
        self.assertEqual(ev["metadata"]["alert"], "A-9")
        self.assertEqual(len(w.kill_switch_events), 1)

    def test_mcp_evaluate_spend_policy_and_structured_errors(self) -> None:
        now = int(time.time())
        resp = nyxsynth_mcp.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "nyx_evaluate_spend_policy",
                "arguments": {
                    "price_nyx": "0.5",
                    "recipient": "bcp1p",
                    "max_total_nyx": "1",
                    "max_per_tx_nyx": "1",
                    "spent_nyx": "0.8",
                    "window_seconds": 600,
                    "window_started_at": now - 100,
                },
            },
        })
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertFalse(payload["allowed"])
        self.assertEqual(payload["error_code"], "budget_exhausted")
        self.assertTrue(payload["retryable"])
        self.assertGreater(payload["retry_after_seconds"], 400)

        bad = nyxsynth_mcp.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "nyx_drip_testnet_faucet", "arguments": {"address": "not_bcp"}},
        })
        self.assertTrue(bad["result"]["isError"])
        err_obj = json.loads(bad["result"]["content"][0]["text"])
        self.assertEqual(err_obj["error_code"], "invalid_input")
        self.assertFalse(err_obj["retryable"])


if __name__ == "__main__":
    unittest.main()
