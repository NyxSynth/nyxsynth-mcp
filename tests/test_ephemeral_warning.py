"""Unit tests for v0.2.7 memory-only RuntimeWarning and ephemeral_ok opt-out."""

from __future__ import annotations

import sys
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))

from nyxsynth import Nyx402Paywall, NyxAgentWallet  # noqa: E402


class TestEphemeralWarning(unittest.TestCase):
    def test_warns_without_state_path_and_silences_with_ephemeral_ok(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            NyxAgentWallet(balance_nyx="5")
            Nyx402Paywall(price_nyx="1", recipient="bcp1p")
        rt = [w for w in caught if issubclass(w.category, RuntimeWarning)]
        self.assertEqual(len(rt), 2)
        self.assertIn("memory-only mode", str(rt[0].message))
        self.assertIn("memory-only mode", str(rt[1].message))

        with warnings.catch_warnings(record=True) as quiet:
            warnings.simplefilter("always")
            NyxAgentWallet(balance_nyx="5", ephemeral_ok=True)
            Nyx402Paywall(price_nyx="1", recipient="bcp1p", ephemeral_ok=True)
        self.assertEqual(len(quiet), 0)


if __name__ == "__main__":
    unittest.main()
