#!/usr/bin/env python3
"""NyxSynth (NYX) — 10-Second Standalone AI-Economy Live Demo (MIT).

Zero external dependencies (Python 3.12 stdlib + sdk/nyxsynth).
Demonstrates end-to-end autonomous AI payments in one terminal command:
  1. Two autonomous AI agents spin up post-quantum wallets (`bcp1...`) using
     9-decimal pure `int64` `nNYX` (`1,000,000,000 NYX` fixed supply, 0% inflation).
  2. A Treasury owner binds a Scoped AI Agent Mandate (`max_total = 10 NYX`,
     `max_per_tx = 1 NYX`, `allowlist = [compute-agent]`) over a 1,000 NYX vault.
  3. The Worker Agent pays the Compute Agent over a real local HTTP 402 server
     (`0.005000000 NYX`), proving the exact 70% Validator / 20% Permanent Burn /
     10% Ecosystem Treasury integer fee split + single-use anti-replay.
  4. A prompt-injected attacker tries a 500 NYX drain -> BLOCKED by mandate cap
     (and a 0.5 NYX stealth redirect -> BLOCKED by allowlist).
  5. The Treasury owner fires the 1-call Kill-Switch -> all future calls REJECTED.

Run:
    python examples/live_ai_economy_demo.py
    python examples/live_ai_economy_demo.py --fast
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

SDK_DIR = Path(__file__).resolve().parents[1] / "sdk"
if str(SDK_DIR) not in sys.path:
    sys.path.insert(0, str(SDK_DIR))

from nyxsynth import (  # noqa: E402
    MAX_SUPPLY_NNYX,
    Nyx402Challenge,
    Nyx402Paywall,
    NyxAgentWallet,
    NyxPaymentError,
    format_nnyx,
    parse_nyx_to_nnyx,
)


class _ComputeAgent402Server:
    def __init__(self, paywall: Nyx402Paywall) -> None:
        self.paywall = paywall
        self._lock = threading.Lock()
        self.earned_nnyx = 0
        self.burned_nnyx = 0
        self.httpd = self._build_server()
        self.port = int(self.httpd.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/v1/inference"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def _build_server(self) -> ThreadingHTTPServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            timeout = 5.0

            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _send_json(self, status: int, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> None:
                raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                req_json = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                pay_hdr = self.headers.get("X-NYX-Payment")
                if not pay_hdr:
                    ch = parent.paywall.challenge(resource=self.path)
                    self._send_json(402, ch.to_dict(), headers=ch.to_headers())
                    return
                try:
                    proof = json.loads(pay_hdr)
                    with parent._lock:
                        receipt = parent.paywall.verify_payment(proof)
                        parent.earned_nnyx += parse_nyx_to_nnyx(receipt["amount_nyx"])
                        parent.burned_nnyx += int(receipt["burned_nnyx"])
                except NyxPaymentError as exc:
                    self._send_json(402, {"status": 402, "error": str(exc)})
                    return
                self._send_json(
                    200,
                    {
                        "status": 200,
                        "output": f"Verified inference settled for: {str(req_json.get('prompt', ''))[:64]}",
                        "receipt": receipt,
                    },
                )

        return ThreadingHTTPServer(("127.0.0.1", 0), _Handler)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _post_json(url: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), json.loads(exc.read().decode("utf-8"))


def _pause(sec: float, fast: bool) -> None:
    if not fast and sec > 0:
        time.sleep(sec)


def run_demo(*, fast: bool = False) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    t0 = time.perf_counter()
    print("=" * 78)
    print("  NYXSYNTH (NYX) — 10-SECOND AUTONOMOUS AI-ECONOMY LIVE DEMO")
    print("  1,000,000,000 NYX Fixed Supply | 0% Inflation | 9-Decimal int64 nNYX")
    print("=" * 78)

    print("\n[1/5] Spinning up Autonomous AI Agent Post-Quantum Wallets (bcp1...)")
    treasury_owner = NyxAgentWallet(balance_nyx="1000")
    worker_agent = NyxAgentWallet(balance_nyx="1000")
    compute_agent = NyxAgentWallet(balance_nyx="0")
    attacker_wallet = NyxAgentWallet(balance_nyx="0")
    print(f"  Treasury Owner : {treasury_owner.address}")
    print(f"  Worker Agent   : {worker_agent.address} (vault: {format_nnyx(worker_agent.balance_nnyx)} NYX)")
    print(f"  Compute Agent  : {compute_agent.address} (price: 0.005000000 NYX / call)")
    print(f"  Fixed Cap      : 1,000,000,000 NYX = {MAX_SUPPLY_NNYX:,} nNYX (fits signed int64)")
    _pause(1.0, fast)

    print("\n[2/5] Treasury Owner Issues Scoped AI Agent Mandate")
    mandate = worker_agent.attach_mandate(
        max_total_nyx="10",
        max_per_tx_nyx="1",
        allowlist=[compute_agent.address],
        owner_address=treasury_owner.address,
    )
    print(f"  Mandate ID     : {mandate.mandate_id}")
    print(f"  Bounds         : max_total=10 NYX | max_per_tx=1 NYX | allowlist=[compute-agent]")
    _pause(1.0, fast)

    print("\n[3/5] Worker Agent Pays Compute Agent Over Live HTTP 402 (9-Decimal nNYX)")
    paywall = Nyx402Paywall(price_nyx="0.005", recipient=compute_agent.address, fee_nyx="0.0001")
    server = _ComputeAgent402Server(paywall)
    server.start()
    try:
        payload = {"prompt": "Verify post-quantum settlement route for swarm-01"}
        st1, hdr1, doc1 = _post_json(server.url, payload)
        assert st1 == 402
        print(f"  [HTTP 402] price={hdr1.get('X-NYX-Price-NYX')} NYX | fee_split={hdr1.get('X-NYX-Fee-Split')}")

        ch = Nyx402Challenge(
            challenge_id=str(doc1["challenge_id"]),
            resource=str(doc1["resource"]),
            recipient=str(doc1["recipient"]),
            price_nnyx=int(doc1["price_nnyx"]),
            fee_nnyx=int(doc1["fee_nnyx"]),
            expires_at=int(doc1["expires_at"]),
            network=str(doc1.get("network", "nyxsynth-testnet-2")),
        )
        proof = worker_agent.pay_402(ch)
        st2, _, doc2 = _post_json(server.url, payload, headers={"X-NYX-Payment": json.dumps(proof, separators=(",", ":"))})
        assert st2 == 200 and doc2["receipt"]["settled"] is True
        r = doc2["receipt"]
        print(f"  [HTTP 200] Settled {r['amount_nyx']} NYX | voucher={r['voucher_id']}")
        print(
            f"  70/20/10 Split : validator={r['validator_fee_nnyx']:,} nNYX | "
            f"burned={r['burned_nnyx']:,} nNYX | treasury={r['treasury_fee_nnyx']:,} nNYX"
        )

        st_rep, _, doc_rep = _post_json(server.url, payload, headers={"X-NYX-Payment": json.dumps(proof, separators=(",", ":"))})
        assert st_rep == 402
        print(f"  [ANTI-REPLAY] Re-submitting identical voucher -> HTTP {st_rep} ({doc_rep['error']})")
        _pause(1.2, fast)

        print("\n[4/5] Prompt-Injection Attack: 500 NYX Treasury Drain Attempt")
        bal_before = worker_agent.balance_nnyx
        try:
            worker_agent.pay_402(Nyx402Paywall(price_nyx="500", recipient=compute_agent.address).challenge("/drain"))
            raise AssertionError("Expected cap rejection")
        except NyxPaymentError as exc:
            print(f"  [BLOCKED - CAP]       500 NYX drain rejected -> {exc}")
        try:
            worker_agent.pay_402(Nyx402Paywall(price_nyx="0.5", recipient=attacker_wallet.address).challenge("/exfil"))
            raise AssertionError("Expected allowlist rejection")
        except NyxPaymentError as exc:
            print(f"  [BLOCKED - ALLOWLIST] 0.5 NYX redirect rejected -> {exc}")
        assert worker_agent.balance_nnyx == bal_before
        print(f"  [TREASURY INTACT]     Lost: 0.000000000 NYX | Vault: {format_nnyx(worker_agent.balance_nnyx)} NYX")
        _pause(1.2, fast)

        print("\n[5/5] Treasury Owner Fires 1-Call Emergency Kill-Switch")
        worker_agent.kill_switch()
        st5, _, doc5 = _post_json(server.url, {"prompt": "Post-revocation call"})
        assert st5 == 402
        try:
            worker_agent.pay_402(
                Nyx402Challenge(
                    challenge_id=str(doc5["challenge_id"]),
                    resource=str(doc5["resource"]),
                    recipient=str(doc5["recipient"]),
                    price_nnyx=int(doc5["price_nnyx"]),
                    fee_nnyx=int(doc5["fee_nnyx"]),
                    expires_at=int(doc5["expires_at"]),
                    network=str(doc5.get("network", "nyxsynth-testnet-2")),
                )
            )
            raise AssertionError("Expected kill-switch rejection")
        except NyxPaymentError as exc:
            print(f"  [REJECTED]            Subsequent 0.005 NYX call blocked -> {exc}")
    finally:
        server.stop()

    print("\n" + "=" * 78)
    print(
        f"  DEMO COMPLETE in {time.perf_counter() - t0:.2f}s | "
        f"Compute Agent: +{format_nnyx(server.earned_nnyx)} NYX | "
        f"Burned: {format_nnyx(server.burned_nnyx)} NYX"
    )
    print("  Explorer: https://explorer.nyxsynth.com/ | Arena: https://platform.nyxsynth.com/arena")
    print("=" * 78)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="NyxSynth (NYX) 10-second AI-Economy live demo.")
    parser.add_argument("--fast", action="store_true", help="Disable pacing pauses (for CI).")
    args = parser.parse_args()
    return run_demo(fast=args.fast)


if __name__ == "__main__":
    raise SystemExit(main())
