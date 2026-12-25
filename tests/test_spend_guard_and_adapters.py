"""Tests for rail-agnostic SpendGuard, frozen cross-language vectors, and FastAPI/LangGraph/CrewAI adapters."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SDK_DIR = ROOT / "sdk"
if str(SDK_DIR) not in sys.path:
    sys.path.insert(0, str(SDK_DIR))

from nyxsynth import (  # noqa: E402
    NeverDispatchedError,
    Nyx402Challenge,
    Nyx402Paywall,
    NyxAgentWallet,
    NyxCrewAIGuard,
    NyxLangGraphGuard,
    NyxPaywallASGIMiddleware,
    SpendGuard,
    SpendGuardError,
    format_nanounits,
    guard_crewai_tool,
    guard_langgraph_tool,
    parse_amount_to_nanounits,
)


class TestSpendGuardAndAdapters(unittest.TestCase):
    def test_usd_guard_crash_persistence_kill_switch_and_rail_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "guard.db"
            with SpendGuard(
                max_total="10.00",
                max_per_call="2.50",
                rail="usd",
                currency="USD",
                allowlist=("api.openai.com",),
                state_path=db,
            ) as guard:
                out = guard.execute(
                    idempotency_key="llm-1",
                    target="api.openai.com",
                    amount="2.00",
                    fn=lambda: {"cost": "0.45"},
                    cost_extractor=lambda r: r["cost"],
                )
                self.assertEqual(out["cost"], "0.45")
                self.assertEqual(guard.status()["spent"], "0.45")

                with self.assertRaises(TimeoutError):
                    guard.execute(
                        idempotency_key="llm-timeout",
                        target="api.openai.com",
                        amount="1.50",
                        fn=lambda: (_ for _ in ()).throw(TimeoutError("socket timeout")),
                    )
                ks = guard.kill_switch(reason="anomaly", triggered_by="ops")
                self.assertEqual(ks["pending_idempotency_keys"], ["llm-timeout"])
                guard.reconcile("llm-timeout", "proven_not_settled")
                guard.switch_rail("nyx", "NYX")

            with SpendGuard(max_total="10.00", max_per_call="2.50", state_path=db) as reopened:
                st = reopened.status()
                self.assertEqual(st["rail"], "nyx")
                self.assertTrue(st["revoked"])
                self.assertEqual(st["spent"], "0.45")
                self.assertEqual(len(reopened.kill_switch_reconciliations), 1)

    def test_fastapi_langgraph_crewai_1_line_adapters(self) -> None:
        # 1. FastAPI ASGI 3.0 middleware
        paywall = Nyx402Paywall(price_nyx="0.05", recipient="bcp1api", ephemeral_ok=True)
        wallet = NyxAgentWallet(balance_nyx="10", ephemeral_ok=True)
        wallet.attach_mandate(max_total_nyx="1", max_per_tx_nyx="0.1", allowlist=("bcp1api",))

        async def _app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": json.dumps(scope["nyx_receipt"]).encode()})

        mw = NyxPaywallASGIMiddleware(_app, paywall=paywall, protected_prefixes=("/v1/infer",))

        async def _req(headers=()):
            msgs = []
            async def _recv():
                return {"type": "http.request", "body": b"", "more_body": False}
            async def _send(m):
                msgs.append(m)
            await mw({"type": "http", "path": "/v1/infer", "headers": list(headers), "state": {}}, _recv, _send)
            return msgs[0]["status"], json.loads(msgs[1]["body"].decode())

        st402, ch_body = asyncio.run(_req())
        self.assertEqual(st402, 402)
        proof = wallet.pay_402(Nyx402Challenge.from_dict(ch_body), idempotency_key="mw-1")
        st200, rec = asyncio.run(_req([(b"x-nyx-payment", json.dumps(proof).encode())]))
        self.assertEqual(st200, 200)
        self.assertTrue(rec["settled"])

        # 2. LangGraph 1-line tool wrapper
        lg_guard = SpendGuard(max_total="0.50", max_per_call="0.50", rail="usd", ephemeral_ok=True)
        safe_tool = guard_langgraph_tool(lambda q: {"ok": q}, guard=lg_guard, cost="0.50", target="search")
        self.assertEqual(safe_tool("pqc")["ok"], "pqc")
        self.assertTrue(safe_tool("again")["blocked"])

        # 3. CrewAI 1-line BaseTool proxy & shared root-run cap
        crew_guard = SpendGuard(max_total="0.50", max_per_call="0.50", rail="usdc", ephemeral_ok=True)
        class _Tool:
            name = "fetch"
            description = "paid fetch"
            def _run(self, x: str) -> str:
                return f"ok:{x}"
        wrapped = guard_crewai_tool(_Tool(), guard=crew_guard, cost="0.50", crew_run_id="run-1")
        self.assertEqual(wrapped._run("a", task_id="t1"), "ok:a")
        self.assertTrue(json.loads(wrapped._run("b", task_id="t2"))["blocked"])

    def test_frozen_cross_language_vectors(self) -> None:
        vec = json.loads((ROOT / "tests" / "vectors" / "v1_cross_language_vectors.json").read_text(encoding="utf-8"))
        for tc in vec["nanounit_parsing"]["valid"]:
            got = parse_amount_to_nanounits(tc["input"])
            self.assertEqual(got, tc["expected_nanounits"])
            self.assertEqual(format_nanounits(got), tc["expected_formatted"])
        for bad in vec["nanounit_parsing"]["invalid"]:
            with self.assertRaises(SpendGuardError):
                parse_amount_to_nanounits(bad)


if __name__ == "__main__":
    unittest.main()
