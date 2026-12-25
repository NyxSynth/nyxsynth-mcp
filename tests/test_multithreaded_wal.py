import concurrent.futures
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))

from nyxsynth import Nyx402Challenge, Nyx402Paywall, NyxAgentWallet, NyxPaymentError  # noqa: E402


class TestMultiThreadedSQLiteWAL(unittest.TestCase):
    def test_eight_concurrent_threads_enforce_hard_spend_cap_without_sqlite_thread_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w_db = Path(td) / "wallet_mt.db"
            p_db = Path(td) / "paywall_mt.db"
            with (
                Nyx402Paywall(price_nyx="1", recipient="bcp1mt", fee_nyx="0.001", state_path=p_db) as pw,
                NyxAgentWallet(balance_nyx="50", state_path=w_db) as wallet,
            ):
                wallet.attach_mandate(max_total_nyx="5", max_per_tx_nyx="1", allowlist=["bcp1mt"])

                def worker(idx: int) -> str:
                    ch = Nyx402Challenge.from_dict(pw.challenge(resource=f"/v1/mt/{idx}").to_dict())
                    try:
                        proof = wallet.pay_402(ch, idempotency_key=f"mt-{idx}")
                        rec = pw.verify_payment(proof)
                        wallet.confirm_attempt(f"mt-{idx}")
                        return "settled" if rec["settled"] else "err"
                    except NyxPaymentError as exc:
                        return exc.error_code

                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    outcomes = list(pool.map(worker, range(12)))

                self.assertEqual(outcomes.count("settled"), 5)
                self.assertEqual(outcomes.count("budget_exhausted"), 7)


if __name__ == "__main__":
    unittest.main()
