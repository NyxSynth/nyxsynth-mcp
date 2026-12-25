#!/usr/bin/env python3
"""
NyxSynth (NYX): Zero-Dependency Model Context Protocol (MCP) Server.

Exposes live NyxSynth Public Testnet, Post-Quantum HTTP 402 (x402) economics,
and structured spend-policy evaluation over standard JSON-RPC 2.0 stdio so any
MCP-compatible AI agent (Claude Desktop, Cursor, Antigravity, LangGraph) can
inspect live finality, generate ML-DSA-65 bcp1... wallets, request testnet NYX,
and receive structured error_code / remaining_nyx / retry_after_seconds signals.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict

try:
    from nyxsynth import Nyx402Paywall, NyxAgentWallet, NyxPaymentError
except ModuleNotFoundError:
    _sdk_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sdk")
    if os.path.isdir(_sdk_dir) and _sdk_dir not in sys.path:
        sys.path.insert(0, _sdk_dir)
    from nyxsynth import Nyx402Paywall, NyxAgentWallet, NyxPaymentError

EXPLORER_URL = "https://explorer.nyxsynth.com"
SERVER_INFO = {"name": "nyxsynth-mcp", "version": "0.3.1"}
DEFAULT_WALLET_DB: str | None = os.environ.get("NYX_WALLET_DB") or None

TOOLS = [
    {
        "name": "nyx_testnet_status",
        "description": "Query live NyxSynth (NYX) 4-validator public testnet block height, Kuramoto regime, Kademlia DHT peers, and burn telemetry.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "nyx_generate_pq_wallet",
        "description": "Generate an ephemeral NIST FIPS 204 ML-DSA-65 post-quantum bcp1... testnet wallet address via explorer.nyxsynth.com.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "nyx_drip_testnet_faucet",
        "description": "Request a rate-limited 25 NYX public testnet faucet drip to a valid bcp1... post-quantum wallet address.",
        "inputSchema": {
            "type": "object",
            "properties": {"address": {"type": "string", "description": "Valid bcp1... wallet address"}},
            "required": ["address"],
        },
    },
    {
        "name": "nyx_agent_economics",
        "description": "Compute exact integer uNYX (1e-6) 70/20/10 settlement splits and ML-DSA-65 5-voucher micro-batching bandwidth savings for an AI agent fleet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "daily_api_calls": {"type": "integer", "description": "Total HTTP 402 agent API calls per day"},
                "price_per_call_nyx": {"type": "number", "description": "Price per API call in NYX (e.g. 0.01)"},
            },
            "required": ["daily_api_calls", "price_per_call_nyx"],
        },
    },
    {
        "name": "nyx_evaluate_spend_policy",
        "description": "Evaluate an agent payment against a timed spend-cap mandate and return structured allowed/error_code/retryable/remaining_nyx/reset_at/retry_after_seconds fields.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "price_nyx": {"type": "string", "description": "Proposed payment amount in NYX (e.g. '0.25')"},
                "recipient": {"type": "string", "description": "Target bcp1... provider address"},
                "max_total_nyx": {"type": "string", "description": "Cumulative cap for the current window in NYX"},
                "max_per_tx_nyx": {"type": "string", "description": "Maximum single-payment cap in NYX"},
                "spent_nyx": {"type": "string", "description": "Amount already spent in the current window (default '0')"},
                "balance_nyx": {"type": "string", "description": "Current wallet balance in NYX (default '100')"},
                "allowlist": {"type": "array", "items": {"type": "string"}, "description": "Optional allowlisted bcp1... recipients"},
                "window_seconds": {"type": "integer", "description": "Optional timed window duration in seconds (e.g. 3600)"},
                "window_started_at": {"type": "integer", "description": "Optional UNIX timestamp when the current window began"},
                "revoked": {"type": "boolean", "description": "Whether the mandate has been revoked by a kill switch"},
            },
            "required": ["price_nyx", "recipient", "max_total_nyx", "max_per_tx_nyx"],
        },
    },
    {
        "name": "nyx_wallet_status",
        "description": "Inspect live persisted SQLite WAL mandate caps, remaining NYX budget, pending/confirmed reservations, and kill-switch audit events (uses NYX_WALLET_DB, --state-db, or explicit state_path).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_path": {
                    "type": "string",
                    "description": "Optional path to a NyxAgentWallet SQLite WAL file (defaults to --state-db or NYX_WALLET_DB).",
                }
            },
            "required": [],
        },
    },
    {
        "name": "nyx_trigger_kill_switch",
        "description": "Immediately revoke the persisted agent mandate in SQLite WAL (BEGIN IMMEDIATE) and record a durable KillSwitchEvent decision-time audit snapshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_path": {
                    "type": "string",
                    "description": "Optional path to a NyxAgentWallet SQLite WAL file (defaults to --state-db or NYX_WALLET_DB).",
                },
                "reason": {
                    "type": "string",
                    "description": "Why the kill switch is being triggered (stored in audit log).",
                },
                "triggered_by": {
                    "type": "string",
                    "description": "Operator, watchtower, or agent identifier triggering the revocation.",
                },
                "metadata": {
                    "type": "object",
                    "description": "Optional key/value incident context captured at decision time.",
                },
            },
            "required": ["reason"],
        },
    },
    {
        "name": "nyx_reconcile_attempt",
        "description": "Resolve an ambiguous pending HTTP 402 reservation in SQLite WAL using an explicit 3-state lookup result ('settled', 'proven_not_settled', or 'could_not_check' which stays fail-closed).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_path": {
                    "type": "string",
                    "description": "Optional path to a NyxAgentWallet SQLite WAL file (defaults to --state-db or NYX_WALLET_DB).",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "The idempotency_key of the pending payment reservation to reconcile.",
                },
                "outcome": {
                    "type": "string",
                    "enum": ["settled", "proven_not_settled", "could_not_check"],
                    "description": "Verified read-only lookup result: 'settled' confirms and directs receipt replay, 'proven_not_settled' releases reserved headroom, 'could_not_check' keeps the lock pending fail-closed.",
                },
            },
            "required": ["idempotency_key", "outcome"],
        },
    },
]


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "nyxsynth-mcp/0.3.1"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch_csrf() -> str:
    req = urllib.request.Request(EXPLORER_URL + "/", headers={"User-Agent": "nyxsynth-mcp/0.3.1"})
    with urllib.request.urlopen(req, timeout=10) as r:
        html = r.read().decode("utf-8")
    m = re.search(r'NYX_CSRF\s*=\s*"([^"]+)"', html)
    if not m:
        raise RuntimeError("CSRF token not found on explorer.nyxsynth.com")
    return m.group(1)


def _post_json(path: str, payload: Dict[str, Any]) -> Any:
    csrf = _fetch_csrf()
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        EXPLORER_URL + path,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Origin": EXPLORER_URL,
            "X-NYX-CSRF": csrf,
            "User-Agent": "nyxsynth-mcp/0.3.1",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _evaluate_spend_policy(args: Dict[str, Any]) -> Dict[str, Any]:
    now = int(time.time())
    wallet = NyxAgentWallet(balance_nyx=str(args.get("balance_nyx", "100")), ephemeral_ok=True)
    win = args.get("window_seconds")
    win_start = int(args["window_started_at"]) if args.get("window_started_at") is not None else now
    mandate = wallet.attach_mandate(
        max_total_nyx=str(args["max_total_nyx"]),
        max_per_tx_nyx=str(args["max_per_tx_nyx"]),
        allowlist=args.get("allowlist") or (),
        window_seconds=int(win) if win is not None else None,
        now=win_start,
    )
    spent_str = str(args.get("spent_nyx", "0"))
    if spent_str != "0":
        from nyxsynth import parse_nyx_to_nnyx

        mandate.spent_nnyx = parse_nyx_to_nnyx(spent_str)
    if bool(args.get("revoked", False)):
        wallet.kill_switch(reason="policy_eval_revoked", triggered_by="caller", now=now)

    pw = Nyx402Paywall(
        price_nyx=str(args["price_nyx"]),
        recipient=str(args["recipient"]),
        fee_nyx="0.0001",
        ephemeral_ok=True,
    )
    try:
        wallet.pay_402(pw.challenge(resource="/mcp/eval"), now=now)
        status = wallet.budget_status(now=now)
        return {
            "allowed": True,
            "error_code": None,
            "retryable": False,
            "remaining_nnyx": status["remaining_nnyx"],
            "remaining_nyx": status["remaining_nyx"],
            "reset_at": status["reset_at"],
            "retry_after_seconds": status["retry_after_seconds"],
        }
    except NyxPaymentError as exc:
        out = exc.to_dict()
        out["allowed"] = False
        return out


def _structured_error(exc: Exception) -> Dict[str, Any]:
    if isinstance(exc, NyxPaymentError):
        return exc.to_dict()
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 500))
        if code == 429:
            retry_hdr = exc.headers.get("Retry-After") if exc.headers else None
            retry_sec = int(retry_hdr) if (retry_hdr and retry_hdr.isdigit()) else 60
            return {
                "error": f"Upstream rate limited (HTTP {code})",
                "error_code": "upstream_rate_limited",
                "retryable": True,
                "retry_after_seconds": retry_sec,
            }
        return {
            "error": f"Upstream HTTP {code}: {exc.reason}",
            "error_code": "upstream_unavailable" if code >= 500 else "upstream_rejected",
            "retryable": code >= 500,
            "retry_after_seconds": 10 if code >= 500 else None,
        }
    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
        return {
            "error": f"Upstream network error: {exc}",
            "error_code": "upstream_unavailable",
            "retryable": True,
            "retry_after_seconds": 10,
        }
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return {
            "error": str(exc),
            "error_code": "invalid_input",
            "retryable": False,
            "retry_after_seconds": None,
        }
    return {
        "error": str(exc),
        "error_code": "internal_error",
        "retryable": False,
        "retry_after_seconds": None,
    }


def call_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "nyx_testnet_status":
        ov = _get_json(EXPLORER_URL + "/api/overview")
        st = ov.get("state", {})
        ec = ov.get("economics", {})
        return {
            "explorer_url": EXPLORER_URL,
            "height": st.get("height"),
            "regime": st.get("regime"),
            "kuramoto_r": st.get("kuramoto_r"),
            "dht_peers": ov.get("dht", {}).get("known_peers"),
            "burned_nyx": ec.get("burned_nyx"),
            "treasury_nyx": ec.get("treasury_nyx"),
            "mainnet_launch_gate": "ACTIVE (1B NYX mainnet gated pending external audits)",
        }
    if name == "nyx_generate_pq_wallet":
        return _post_json("/api/wallet/generate", {})
    if name == "nyx_drip_testnet_faucet":
        addr = str(args.get("address", "")).strip()
        if not addr.startswith("bcp1"):
            raise ValueError("address must be a valid bcp1... post-quantum wallet")
        return _post_json("/api/faucet", {"address": addr})
    if name == "nyx_agent_economics":
        calls = max(1, int(args.get("daily_api_calls", 1000)))
        price = max(0.0, float(args.get("price_per_call_nyx", 0.01)))
        gross_unyx = round(calls * price * 1_000_000)
        fee_unyx = round(gross_unyx * 0.01)  # 1% protocol fee
        val_unyx = (fee_unyx * 70) // 100
        burn_unyx = (fee_unyx * 20) // 100
        treasury_unyx = fee_unyx - val_unyx - burn_unyx
        raw_sig_bytes = calls * 3309
        batched_sig_bytes = ((calls + 4) // 5) * 3405
        saved_pct = round((1.0 - (batched_sig_bytes / max(1, raw_sig_bytes))) * 100.0, 2)
        return {
            "daily_api_calls": calls,
            "daily_gross_nyx": round(gross_unyx / 1_000_000, 6),
            "daily_fee_nyx": round(fee_unyx / 1_000_000, 6),
            "validator_70pct_nyx": round(val_unyx / 1_000_000, 6),
            "permanent_burn_20pct_nyx": round(burn_unyx / 1_000_000, 6),
            "treasury_10pct_nyx": round(treasury_unyx / 1_000_000, 6),
            "raw_mldsa65_sig_mb_per_day": round(raw_sig_bytes / 1_000_000, 3),
            "batched_5x_sig_mb_per_day": round(batched_sig_bytes / 1_000_000, 3),
            "bandwidth_savings_pct": saved_pct,
        }
    if name == "nyx_evaluate_spend_policy":
        return _evaluate_spend_policy(args)
    if name == "nyx_wallet_status":
        db_path = str(args.get("state_path") or DEFAULT_WALLET_DB or os.environ.get("NYX_WALLET_DB") or "").strip()
        if not db_path:
            raise ValueError("No SQLite WAL wallet database configured; pass state_path, --state-db, or set NYX_WALLET_DB")
        return inspect_wallet_db(db_path)
    if name == "nyx_trigger_kill_switch":
        db_path = str(args.get("state_path") or DEFAULT_WALLET_DB or os.environ.get("NYX_WALLET_DB") or "").strip()
        if not db_path:
            raise ValueError("No SQLite WAL wallet database configured; pass state_path, --state-db, or set NYX_WALLET_DB")
        p = Path(db_path)
        if not p.exists():
            raise FileNotFoundError(f"Wallet database not found: {db_path}")
        reason = str(args.get("reason") or "mcp_kill_switch").strip()
        triggered_by = str(args.get("triggered_by") or "mcp_client").strip()
        metadata = args.get("metadata") if isinstance(args.get("metadata"), dict) else {}
        with NyxAgentWallet(state_path=p) as w:
            event = w.kill_switch(reason=reason, triggered_by=triggered_by, metadata=metadata)
            return {
                "db_path": str(p),
                "address": w.address,
                "revoked": True,
                "kill_switch_event": event,
            }
    if name == "nyx_reconcile_attempt":
        db_path = str(args.get("state_path") or DEFAULT_WALLET_DB or os.environ.get("NYX_WALLET_DB") or "").strip()
        if not db_path:
            raise ValueError("No SQLite WAL wallet database configured; pass state_path, --state-db, or set NYX_WALLET_DB")
        p = Path(db_path)
        if not p.exists():
            raise FileNotFoundError(f"Wallet database not found: {db_path}")
        idem_key = str(args.get("idempotency_key") or "").strip()
        outcome = str(args.get("outcome") or "").strip()
        with NyxAgentWallet(state_path=p) as w:
            res = w.reconcile_attempt(idem_key, outcome)
            res["db_path"] = str(p)
            return res
    raise ValueError(f"Unknown tool: {name}")


def handle_request(req: Dict[str, Any]) -> Dict[str, Any] | None:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            res = call_tool(str(params.get("name", "")), params.get("arguments") or {})
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(res, indent=2)}]},
            }
        except Exception as exc:
            err_payload = _structured_error(exc)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": json.dumps(err_payload, indent=2)}]},
            }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def run_cli_demo() -> Dict[str, Any]:
    """Run a self-contained 10-second HTTP 402 + SQLite WAL crash-recovery + kill-switch demo."""
    t0 = int(time.time())
    with tempfile.TemporaryDirectory(prefix="nyxsynth_demo_") as td:
        wallet_db = Path(td) / "wallet.db"
        paywall_db = Path(td) / "paywall.db"

        # Step 1: Paid HTTP 402 call with 70/20/10 fee split
        with Nyx402Paywall(price_nyx="1", recipient="bcp1provider_demo", fee_nyx="0.001", state_path=paywall_db) as pw:
            ch1 = pw.challenge(resource="/v1/inference")
            with NyxAgentWallet(balance_nyx="10", state_path=wallet_db) as w:
                w.attach_mandate(
                    max_total_nyx="2",
                    max_per_tx_nyx="1",
                    allowlist=["bcp1provider_demo"],
                    window_seconds=3600,
                    now=t0,
                )
                proof1 = w.pay_402(ch1, idempotency_key="demo-req-1", now=t0 + 1)
                receipt1 = pw.verify_payment(proof1)
                w.confirm_attempt("demo-req-1")

                # Step 2: Simulate mid-payment worker crash before confirm_attempt()
                ch2 = pw.challenge(resource="/v1/crash-recovery")
                proof2 = w.pay_402(ch2, idempotency_key="demo-req-crash", now=t0 + 2)
                wallet_addr = w.address

            # Paywall settled proof2 before the worker died
            pw.verify_payment(proof2)
            ch3 = pw.challenge(resource="/v1/retry-after-crash")

        # Step 3: Restart worker from SQLite WAL disk state -> retry fails closed -> reconcile
        with Nyx402Paywall(price_nyx="1", recipient="bcp1provider_demo", fee_nyx="0.001", state_path=paywall_db) as pw_restarted:
            matched_receipt = pw_restarted.lookup_receipt(payer=wallet_addr, idempotency_key="demo-req-crash")
            ch_over = pw_restarted.challenge(resource="/v1/over-budget")

        with NyxAgentWallet(state_path=wallet_db) as w_restarted:
            ambiguous_err = None
            try:
                w_restarted.pay_402(ch3, idempotency_key="demo-req-crash", now=t0 + 5)
            except NyxPaymentError as exc:
                ambiguous_err = exc.to_dict()

            if matched_receipt is not None:
                w_restarted.confirm_attempt("demo-req-crash")

            # Step 4: Budget cap exceeded returns structured retry_after_seconds
            budget_err = None
            try:
                w_restarted.pay_402(ch_over, idempotency_key="demo-req-3", now=t0 + 10)
            except NyxPaymentError as exc:
                budget_err = exc.to_dict()

            # Step 5: 1-call kill switch with decision-time audit snapshot
            ks_event = w_restarted.kill_switch(
                reason="demo_runaway_loop_drill",
                triggered_by="cli_demo",
                metadata={"source": "nyxsynth-mcp --demo"},
                now=t0 + 15,
            )

        return {
            "demo": "nyxsynth-mcp",
            "version": SERVER_INFO["version"],
            "step_1_http_402_settled": {
                "voucher_id": receipt1["voucher_id"],
                "settled": receipt1["settled"],
                "validator_fee_nnyx": receipt1["validator_fee_nnyx"],
                "burned_nnyx": receipt1["burned_nnyx"],
                "treasury_fee_nnyx": receipt1["treasury_fee_nnyx"],
            },
            "step_2_sqlite_wal_crash_fail_closed": {
                "error_code": ambiguous_err["error_code"] if ambiguous_err else None,
                "retryable": ambiguous_err["retryable"] if ambiguous_err else None,
                "reconciled_receipt_id": matched_receipt["voucher_id"] if matched_receipt else None,
                "status_after_reconcile": "confirmed" if matched_receipt else "pending",
            },
            "step_3_budget_cap_blocked": {
                "error_code": budget_err["error_code"] if budget_err else None,
                "retryable": budget_err["retryable"] if budget_err else None,
                "remaining_nnyx": budget_err["remaining_nnyx"] if budget_err else None,
                "retry_after_seconds": budget_err["retry_after_seconds"] if budget_err else None,
            },
            "step_4_kill_switch_snapshot": {
                "reason": ks_event["reason"],
                "triggered_by": ks_event["triggered_by"],
                "confirmed_attempts_count": ks_event["confirmed_attempts_count"],
                "pending_attempts_count": ks_event["pending_attempts_count"],
                "revoked": True,
            },
            "browser_sandbox": "https://platform.nyxsynth.com/arena",
            "testnet_explorer": EXPLORER_URL,
        }


def inspect_wallet_db(db_path: str) -> Dict[str, Any]:
    """Inspect a persisted NyxAgentWallet SQLite WAL database and return its audit summary."""
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(f"Wallet database not found: {db_path}")
    with NyxAgentWallet(state_path=p) as w:
        status = w.budget_status()
        raw_attempts = getattr(w, "attempts", None)
        if raw_attempts is None:
            raw_attempts = getattr(w, "_attempts_by_key", {})
        attempt_objs = raw_attempts.values() if isinstance(raw_attempts, dict) else raw_attempts
        attempts = [
            {
                "idempotency_key": a.idempotency_key,
                "status": a.status,
                "amount_nnyx": a.amount_nnyx,
                "recipient": a.recipient,
                "voucher_id": a.voucher_id,
                "resolver_endpoint": getattr(a, "resolver_endpoint", None),
            }
            for a in attempt_objs
        ]
        ks_events = [ev.to_dict() for ev in w.kill_switch_events]
        return {
            "db_path": str(p),
            "address": w.address,
            "budget_status": status,
            "attempts_count": len(attempts),
            "attempts": attempts,
            "kill_switch_events": ks_events,
        }


def _run_stdio_server() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            resp = handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
        except Exception as exc:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}) + "\n")
            sys.stdout.flush()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="nyxsynth-mcp",
        description="Zero-dependency NyxSynth (NYX) MCP stdio server, 10-second HTTP 402 demo, and SQLite WAL DB inspector.",
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--demo", action="store_true", help="Run the 10-second local HTTP 402 + SQLite WAL crash-recovery + kill-switch demo")
    parser.add_argument("--inspect-db", metavar="WALLET_DB", help="Inspect a NyxAgentWallet SQLite WAL database and print JSON audit state")
    parser.add_argument("--state-db", metavar="WALLET_DB", help="Default NyxAgentWallet SQLite WAL file for stateful MCP tools (overrides NYX_WALLET_DB)")
    args = parser.parse_args(argv)
    global DEFAULT_WALLET_DB
    if args.state_db:
        DEFAULT_WALLET_DB = args.state_db

    if args.version:
        sys.stdout.write(f"nyxsynth-mcp {SERVER_INFO['version']}\n")
        return
    if args.demo:
        sys.stdout.write(json.dumps(run_cli_demo(), indent=2) + "\n")
        return
    if args.inspect_db:
        sys.stdout.write(json.dumps(inspect_wallet_db(args.inspect_db), indent=2) + "\n")
        return
    _run_stdio_server()


if __name__ == "__main__":
    main()
