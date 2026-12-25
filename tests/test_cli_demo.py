import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sdk"))

import nyxsynth_mcp  # noqa: E402
from nyxsynth import NyxAgentWallet  # noqa: E402


class TestNyxSynthMcpCli(unittest.TestCase):
    def test_cli_version_flag(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            nyxsynth_mcp.main(["--version"])
        self.assertIn("nyxsynth-mcp 0.2.8", buf.getvalue())

    def test_cli_demo_runs_end_to_end_cleanly(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            nyxsynth_mcp.main(["--demo"])
        out = json.loads(buf.getvalue())
        self.assertEqual(out["version"], "0.2.8")
        self.assertTrue(out["step_1_http_402_settled"]["settled"])
        self.assertEqual(out["step_2_sqlite_wal_crash_fail_closed"]["error_code"], "pending_payment_ambiguous")
        self.assertEqual(out["step_2_sqlite_wal_crash_fail_closed"]["status_after_reconcile"], "confirmed")
        self.assertEqual(out["step_3_budget_cap_blocked"]["error_code"], "budget_exhausted")
        self.assertTrue(out["step_3_budget_cap_blocked"]["retryable"])
        self.assertTrue(out["step_4_kill_switch_snapshot"]["revoked"])

    def test_cli_inspect_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "wallet.db"
            with NyxAgentWallet(balance_nyx="5", state_path=db) as w:
                w.attach_mandate(max_total_nyx="2", max_per_tx_nyx="1", allowlist=["bcp1test"])
                w.kill_switch(reason="audit_check", triggered_by="tester")
                addr = w.address
            buf = io.StringIO()
            with redirect_stdout(buf):
                nyxsynth_mcp.main(["--inspect-db", str(db)])
            data = json.loads(buf.getvalue())
            self.assertEqual(data["address"], addr)
            self.assertEqual(len(data["kill_switch_events"]), 1)
            self.assertEqual(data["kill_switch_events"][0]["reason"], "audit_check")


if __name__ == "__main__":
    unittest.main()
