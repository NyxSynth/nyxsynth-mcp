"""Unit tests for HTTP 402 idempotency-key reservations and fail-closed timeout reconciliation."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))

from nyxsynth import Nyx402Paywall, NyxAgentWallet, NyxPaymentError, PaymentAttempt


class TestIdempotencyAndFailClosedRetries(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = NyxAgentWallet(balance_nyx="1")
        self.agent = NyxAgentWallet(balance_nyx="100")
        self.agent.attach_mandate(
            max_total_nyx="10",
            max_per_tx_nyx="1",
            allowlist=[self.provider.address],
        )
        self.paywall = Nyx402Paywall(
            price_nyx="0.5",
            recipient=self.provider.address,
            fee_nyx="0.001",
        )

    def test_timeout_ambiguity_fails_closed_until_reconciled(self) -> None:
        ch1 = self.paywall.challenge("/v1/search")
        proof1 = self.agent.pay_402(ch1, idempotency_key="job-42")
        attempt = self.agent.get_attempt("job-42")
        self.assertIsInstance(attempt, PaymentAttempt)
        self.assertEqual(attempt.status, "pending")
        self.assertEqual(self.agent.mandate.spent_nnyx, 500_000_000)

        # Simulated dropped response: agent requests a brand-new 402 challenge and blindly retries
        ch2 = self.paywall.challenge("/v1/search")
        with self.assertRaises(NyxPaymentError) as ctx:
            self.agent.pay_402(ch2, idempotency_key="job-42")
        self.assertIn("Ambiguous pending payment", str(ctx.exception))
        # Cap and nonce must NOT have moved on the rejected blind retry
        self.assertEqual(self.agent.mandate.spent_nnyx, 500_000_000)
        self.assertEqual(self.agent.nonce, 1)

        # Suppose the original payment DID settle on the server before TCP dropped
        receipt = self.paywall.verify_payment(proof1)
        self.assertTrue(receipt["settled"])

        # Agent reconciles via lookup_receipt instead of double-paying
        found = self.paywall.lookup_receipt(payer=self.agent.address, idempotency_key="job-42")
        self.assertIsNotNone(found)
        self.assertEqual(found["voucher_id"], proof1["voucher_id"])
        self.agent.confirm_attempt("job-42")

        # Retrying a confirmed key also fails closed
        with self.assertRaises(NyxPaymentError):
            self.agent.pay_402(ch2, idempotency_key="job-42")

        # Confirmed attempt can never be released back into the mandate cap
        with self.assertRaises(NyxPaymentError):
            self.agent.release_attempt("job-42")

    def test_verified_unsettled_attempt_can_be_released_and_retried_cleanly(self) -> None:
        initial_bal = self.agent.balance_nnyx
        ch1 = self.paywall.challenge("/v1/search")
        self.agent.pay_402(ch1, idempotency_key="job-99")
        self.assertIsNone(self.paywall.lookup_receipt(payer=self.agent.address, idempotency_key="job-99"))

        # Confirmed never settled -> release reservation and verify exact cap & balance restoration
        released = self.agent.release_attempt("job-99")
        self.assertEqual(released.status, "released")
        self.assertEqual(self.agent.balance_nnyx, initial_bal)
        self.assertEqual(self.agent.mandate.spent_nnyx, 0)

        # Double-release must fail
        with self.assertRaises(NyxPaymentError):
            self.agent.release_attempt("job-99")

        # Clean retry on fresh challenge succeeds and increments retry_count
        ch2 = self.paywall.challenge("/v1/search")
        proof2 = self.agent.pay_402(ch2, idempotency_key="job-99")
        self.assertEqual(self.agent.get_attempt("job-99").retry_count, 1)
        rec = self.paywall.verify_payment(proof2)
        self.assertTrue(rec["settled"])
        self.agent.confirm_attempt("job-99")

    def test_server_side_idempotent_replay_does_not_double_charge(self) -> None:
        ch1 = self.paywall.challenge("/v1/search")
        proof1 = self.agent.pay_402(ch1, idempotency_key="job-77")
        rec1 = self.paywall.verify_payment(proof1)
        earned_after_first = self.paywall.total_earned_nnyx
        burned_after_first = self.paywall.total_burned_nnyx

        # Default strict mode still rejects raw replay
        with self.assertRaises(NyxPaymentError):
            self.paywall.verify_payment(proof1)

        # Opt-in idempotent replay returns cached receipt without double-charging
        rec2 = self.paywall.verify_payment(proof1, allow_idempotent_replay=True)
        self.assertTrue(rec2["idempotent_replay"])
        self.assertEqual(rec2["voucher_id"], rec1["voucher_id"])
        self.assertEqual(self.paywall.total_earned_nnyx, earned_after_first)
        self.assertEqual(self.paywall.total_burned_nnyx, burned_after_first)


if __name__ == "__main__":
    unittest.main()
