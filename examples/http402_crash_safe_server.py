#!/usr/bin/env python3
"""
Real HTTP 402 (x402) Payment-Gated API + Crash-Safe SQLite WAL Client Example.

Zero third-party dependencies (pure Python 3.12 stdlib + nyxsynth).
Demonstrates:
  1. Unpaid POST /v1/infer -> real HTTP 402 Payment Required + WWW-Authenticate: NYX402
  2. Agent wallet reserves budget in SQLite WAL (BEGIN IMMEDIATE) and pays HTTP 402 -> HTTP 200 OK
  3. Simulated mid-payment worker crash after payment settles -> restarted worker fails closed on
     duplicate retry, reconciles via GET /v1/receipt, and confirms without double-spending.

Run:
    python examples/http402_crash_safe_server.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))

from nyxsynth import Nyx402Challenge, Nyx402Paywall, NyxAgentWallet, NyxPaymentError  # noqa: E402


def start_demo_server(paywall_db: Path) -> tuple[ThreadingHTTPServer, Nyx402Paywall]:
    paywall = Nyx402Paywall(
        price_nyx="0.5",
        recipient="bcp1provider_http402",
        fee_nyx="0.001",
        state_path=paywall_db,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send_json(self, status: int, body: dict, headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/v1/receipt":
                qs = urllib.parse.parse_qs(parsed.query)
                payer = (qs.get("payer") or [""])[0]
                idem = (qs.get("idempotency_key") or [""])[0]
                rec = paywall.lookup_receipt(payer=payer, idempotency_key=idem)
                if rec is None:
                    self._send_json(404, {"settled": False})
                else:
                    self._send_json(200, {"settled": True, "receipt": rec})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
            proof_hdr = self.headers.get("X-NYX-Payment-Proof")

            if not proof_hdr:
                ch = paywall.challenge(resource=self.path)
                self._send_json(402, ch.to_dict(), headers=ch.to_headers())
                return

            try:
                proof = json.loads(proof_hdr)
                receipt = paywall.verify_payment(proof)
            except NyxPaymentError as exc:
                self._send_json(402, exc.to_dict())
                return

            self._send_json(
                200,
                {
                    "ok": True,
                    "output": f"processed: {payload.get('prompt', '')}",
                    "receipt": receipt,
                },
            )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, paywall


def post_json(url: str, body: dict, proof: dict | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if proof is not None:
        headers["X-NYX-Payment-Proof"] = json.dumps(proof)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        return he.code, json.loads(he.read().decode("utf-8"))


def run_demo() -> dict:
    with tempfile.TemporaryDirectory(prefix="nyx_http402_ex_") as td:
        paywall_db = Path(td) / "paywall.db"
        wallet_db = Path(td) / "wallet.db"
        srv, paywall = start_demo_server(paywall_db)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            s1, ch1_body = post_json(f"{base}/v1/infer", {"prompt": "summarize pqc"})
            assert s1 == 402
            ch1 = Nyx402Challenge.from_dict(ch1_body)

            with NyxAgentWallet(balance_nyx="10", state_path=wallet_db) as w:
                w.attach_mandate(max_total_nyx="2", max_per_tx_nyx="1", allowlist=["bcp1provider_http402"])
                proof1 = w.pay_402(ch1, idempotency_key="http-req-1")
                s2, res2 = post_json(f"{base}/v1/infer", {"prompt": "summarize pqc"}, proof=proof1)
                assert s2 == 200 and res2["receipt"]["settled"]
                w.confirm_attempt("http-req-1")

                s3, ch2_body = post_json(f"{base}/v1/infer", {"prompt": "crash test"})
                assert s3 == 402
                proof2 = w.pay_402(Nyx402Challenge.from_dict(ch2_body), idempotency_key="http-req-crash")
                wallet_addr = w.address
                s4, res4 = post_json(f"{base}/v1/infer", {"prompt": "crash test"}, proof=proof2)
                assert s4 == 200 and res4["receipt"]["settled"]

            _, ch_retry_body = post_json(f"{base}/v1/infer", {"prompt": "crash test"})
            with NyxAgentWallet(state_path=wallet_db) as w_restarted:
                try:
                    w_restarted.pay_402(Nyx402Challenge.from_dict(ch_retry_body), idempotency_key="http-req-crash")
                    raise AssertionError("Expected pending_payment_ambiguous")
                except NyxPaymentError as exc:
                    fail_closed_code = exc.error_code

                q = urllib.parse.urlencode({"payer": wallet_addr, "idempotency_key": "http-req-crash"})
                with urllib.request.urlopen(f"{base}/v1/receipt?{q}", timeout=5) as rr:
                    lookup = json.loads(rr.read().decode("utf-8"))
                assert lookup["settled"] is True
                w_restarted.confirm_attempt("http-req-crash")
                final_status = w_restarted.get_attempt("http-req-crash").status

            return {
                "http_402_challenge_status": s1,
                "http_200_settled": res2["receipt"]["settled"],
                "crash_retry_error_code": fail_closed_code,
                "reconciled_via_http_receipt": lookup["receipt"]["voucher_id"],
                "final_attempt_status": final_status,
            }
        finally:
            srv.shutdown()
            srv.server_close()
            paywall.close()


if __name__ == "__main__":
    print(json.dumps(run_demo(), indent=2))
