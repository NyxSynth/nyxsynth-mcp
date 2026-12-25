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

import json
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict

from nyxsynth import Nyx402Paywall, NyxAgentWallet, NyxPaymentError

EXPLORER_URL = "https://explorer.nyxsynth.com"
SERVER_INFO = {"name": "nyxsynth-mcp", "version": "0.2.7"}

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
]


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "nyxsynth-mcp/0.2.7"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch_csrf() -> str:
    req = urllib.request.Request(EXPLORER_URL + "/", headers={"User-Agent": "nyxsynth-mcp/0.2.7"})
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
            "User-Agent": "nyxsynth-mcp/0.2.7",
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


def main() -> None:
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


if __name__ == "__main__":
    main()
