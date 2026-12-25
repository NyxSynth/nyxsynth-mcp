import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sdk"))

import nyxsynth_mcp  # noqa: E402
from nyxsynth import NyxAgentWallet  # noqa: E402


class TestStatefulMcpTools(unittest.TestCase):
    def test_tools_list_exposes_seven_tools_including_wallet_status_and_kill_switch(self) -> None:
        resp = nyxsynth_mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(len(names), 8)
        self.assertIn("nyx_reconcile_attempt", names)
        self.assertIn("nyx_wallet_status", names)
        self.assertIn("nyx_trigger_kill_switch", names)

    def test_stateful_wallet_status_and_kill_switch_persist_across_mcp_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "mcp_wallet.db"
            with NyxAgentWallet(balance_nyx="10", state_path=db) as w:
                w.attach_mandate(max_total_nyx="4", max_per_tx_nyx="1", allowlist=["bcp1api"])
                addr = w.address

            prev_default = nyxsynth_mcp.DEFAULT_WALLET_DB
            nyxsynth_mcp.DEFAULT_WALLET_DB = str(db)
            try:
                # 1. Inspect via nyx_wallet_status
                r1 = nyxsynth_mcp.handle_request({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "nyx_wallet_status", "arguments": {}},
                })
                st = json.loads(r1["result"]["content"][0]["text"])
                self.assertEqual(st["address"], addr)
                self.assertFalse(st["budget_status"]["revoked"])

                # 2. Trigger kill switch via MCP tool
                r2 = nyxsynth_mcp.handle_request({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "nyx_trigger_kill_switch",
                        "arguments": {
                            "reason": "anomaly_detected_by_mcp_guard",
                            "triggered_by": "claude_watchtower",
                            "metadata": {"severity": "high"},
                        },
                    },
                })
                ks = json.loads(r2["result"]["content"][0]["text"])
                self.assertTrue(ks["revoked"])
                self.assertEqual(ks["kill_switch_event"]["reason"], "anomaly_detected_by_mcp_guard")

                # 3. Verify revocation persisted to disk in SQLite WAL
                with NyxAgentWallet(state_path=db) as w_after:
                    self.assertTrue(w_after.mandate.revoked)
                    self.assertEqual(len(w_after.kill_switch_events), 1)
                    self.assertEqual(w_after.kill_switch_events[0].triggered_by, "claude_watchtower")
            finally:
                nyxsynth_mcp.DEFAULT_WALLET_DB = prev_default



    def test_v031_named_resolver_and_mcp_reconcile_tool(self) -> None:
        from nyxsynth import Nyx402Challenge
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "reconcile.db"
            ch = Nyx402Challenge(
                challenge_id="ch-r1",
                resource="/v1/paid",
                recipient="bcp1prov",
                price_nnyx=1_000_000_000,
                fee_nnyx=1_000_000,
                expires_at=4_000_000_000,
                resolver_endpoint="https://prov.example/receipts/r1",
            )
            with nyxsynth_mcp.NyxAgentWallet(balance_nyx="10", state_path=db) as w:
                w.attach_mandate(max_total_nyx="5", max_per_tx_nyx="2", allowlist=["bcp1prov"])
                w.pay_402(ch, idempotency_key="rec-1")
            r_unk = nyxsynth_mcp.call_tool("nyx_reconcile_attempt", {"state_path": str(db), "idempotency_key": "rec-1", "outcome": "could_not_check"})
            self.assertEqual(r_unk["status"], "pending")
            self.assertEqual(r_unk["resolution"], "unknown")
            self.assertEqual(r_unk["resolver_endpoint"], "https://prov.example/receipts/r1")
            r_set = nyxsynth_mcp.call_tool("nyx_reconcile_attempt", {"state_path": str(db), "idempotency_key": "rec-1", "outcome": "settled"})
            self.assertEqual(r_set["status"], "confirmed")
            self.assertEqual(r_set["action"], "replay_stored_result")

if __name__ == "__main__":
    unittest.main()
