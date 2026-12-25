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
        self.assertEqual(len(names), 7)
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


if __name__ == "__main__":
    unittest.main()
