"""Unit tests for v0.2.6 optional zero-dependency SQLite WAL + BEGIN IMMEDIATE durability."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))

from nyxsynth import Nyx402Paywall, NyxAgentWallet, NyxPaymentError  # noqa: E402


class TestSQLiteWALDurability(unittest.TestCase):
    def test_reservations_receipts_and_kill_switch_survive_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w_db = Path(td) / "w.db"
            p_db = Path(td) / "p.db"

            with Nyx402Paywall(price_nyx="1", recipient="bcp1p", state_path=p_db) as pw1:
                ch = pw1.challenge(resource="/v1/op")
            with NyxAgentWallet(balance_nyx="10", state_path=w_db) as w1:
                w1.attach_mandate(max_total_nyx="5", max_per_tx_nyx="2", allowlist=["bcp1p"])
                proof = w1.pay_402(ch, idempotency_key="idem-wal-1")
                addr = w1.address

            with Nyx402Paywall(price_nyx="1", recipient="bcp1p", state_path=p_db) as pw2:
                self.assertTrue(pw2.verify_payment(proof)["settled"])

            with Nyx402Paywall(price_nyx="1", recipient="bcp1p", state_path=p_db) as pw3:
                with self.assertRaises(NyxPaymentError):
                    pw3.verify_payment(proof)
                rec = pw3.lookup_receipt(payer=addr, idempotency_key="idem-wal-1")
                self.assertEqual(rec["voucher_id"], proof["voucher_id"])
                ch2 = pw3.challenge(resource="/v1/op2")

            with NyxAgentWallet(state_path=w_db) as w3:
                with self.assertRaises(NyxPaymentError) as ctx:
                    w3.pay_402(ch2, idempotency_key="idem-wal-1")
                self.assertEqual(ctx.exception.error_code, "pending_payment_ambiguous")
                w3.confirm_attempt("idem-wal-1")
                w3.kill_switch(reason="wal_lock", triggered_by="ops")

            with NyxAgentWallet(state_path=w_db) as w4:
                self.assertEqual(w4.get_attempt("idem-wal-1").status, "confirmed")
                self.assertTrue(w4.mandate.revoked)
                self.assertEqual(len(w4.kill_switch_events), 1)


if __name__ == "__main__":
    unittest.main()
