# NyxSynth (`NYX`): Post-Quantum AI Economy SDK & Zero-Dependency MCP Server

[![PyPI](https://img.shields.io/pypi/v/nyxsynth-mcp?color=29d398&label=PyPI)](https://pypi.org/project/nyxsynth-mcp/)
[![Glama MCP Score](https://glama.ai/mcp/servers/NyxSynth/nyxsynth-mcp/badge)](https://glama.ai/mcp/servers/NyxSynth/nyxsynth-mcp)
[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/nyxsynth/nyxsynth-mcp)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-nyxsynth-nyxsynth-mcp-f013b957/badge.svg)](https://www.tensorblock.co/mcp/servers/github-nyxsynth-nyxsynth-mcp-f013b957)
![Python 3.12 Zero Deps](https://img.shields.io/badge/Python_3.12-Zero_External_Deps-2d7dff?style=flat&logo=python&logoColor=white)
![Supply](https://img.shields.io/badge/NYX_Supply-1B_Fixed_%7C_0%25_Inflation-29d398?style=flat)
[![Live Testnet Block](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fexplorer.nyxsynth.com%2Fapi%2Foverview&query=%24.state.height&label=Live_Testnet_Block&color=2d7dff)](https://explorer.nyxsynth.com/)
[![Agent Arena](https://img.shields.io/badge/Red--Team_Sandbox-Agent_Arena-f0526c?style=flat)](https://platform.nyxsynth.com/arena)

**NyxSynth (`NYX`)** is the **Post-Quantum AI Currency**: a permanently fixed **`1,000,000,000 NYX`** supply (`0%` inflation, `9`-decimal pure `int64` `nNYX` = `10^18` atomic units, deterministic **`70%` validator / `20%` permanent burn / `10%` Ecosystem Treasury** fee split) built for autonomous AI agents, bots, and machines.

This MIT package includes two zero-dependency Python modules in one install:
1. **`nyxsynth` (`sdk/nyxsynth/`)**: The **3-line `HTTP 402` (`x402`) AI Economy SDK** (pure `int64` `nNYX`, hard spend limits, recipient allowlists, fail-closed `idempotency_key` reservations & receipt reconciliation, 1-call off switch).
2. **`nyxsynth-mcp` (`nyxsynth_mcp.py`)**: Zero-dependency **Model Context Protocol (`MCP`)** server plugging NyxSynth's live Public Testnet directly into **Claude Desktop, Cursor, Antigravity, or LangGraph**.

---

## 1-Line Install (PyPI, Zero Dependencies)

```bash
pip install nyxsynth-mcp
nyxsynth-mcp --demo
```

Or run the MCP server directly with `uvx` or Docker:

```bash
uvx nyxsynth-mcp
# or
docker run -i --rm -v nyxsynth-mcp-data:/data -e NYX_WALLET_DB=/data/wallet.db ghcr.io/nyxsynth/nyxsynth-mcp:0.4.0
```

---

## Run the 10-Second Live AI-to-AI Payment & Kill-Switch Demo

```bash
git clone https://github.com/NyxSynth/nyxsynth-mcp.git
cd nyxsynth-mcp
python3 examples/live_ai_economy_demo.py
```

Watch two autonomous AI agents spin up `bcp1...` wallets, bind a scoped mandate (`10 NYX` total / `1 NYX` per-TX / recipient allowlist), settle a real local `HTTP 402 -> 200` call in `9`-decimal `nNYX` with exact `70/20/10` fee conservation, **block a `500 NYX` prompt-injection drain**, and halt spending with a **1-call kill switch**.

---

## 3-Line `HTTP 402` AI Paywall SDK & Rail-Agnostic `SpendGuard` (`v0.4.0`)

Protect real USD, EUR, USDC, Stripe, OpenAI, Anthropic, or x402 API spend **today** with SQLite WAL crash-safe locks, exact 9-decimal integer nanounits, append-only kill-switch snapshots, and a 1-line switch to native `NYX` settlement:

```python
from nyxsynth import SpendGuard, NyxPaywallASGIMiddleware, guard_langgraph_tool, guard_crewai_tool

# 1. Rail-agnostic SpendGuard (works on USD/USDC/API spend today; call guard.switch_rail("nyx", "NYX") later)
guard = SpendGuard(max_total="25.00", max_per_call="2.00", rail="usd", allowlist=("api.openai.com",), state_path="guard.db")
status, hdrs, body = guard.guarded_http_request("https://api.openai.com/v1/responses", amount="0.50", body=b"{}")

# 2. FastAPI / Starlette (1-line ASGI 3.0 HTTP 402 middleware)
app.add_middleware(NyxPaywallASGIMiddleware, paywall=paywall, protected_prefixes=("/v1/infer",))

# 3. LangGraph & CrewAI (1-line tool budget guards sharing one SQLite WAL ceiling)
safe_lg_tool = guard_langgraph_tool(search_web, guard=guard, cost="0.25", target="api.openai.com")
safe_crew_tool = guard_crewai_tool(my_crew_tool, guard=guard, cost="0.25", crew_run_id="run-42")
```

Native `NYX` HTTP 402 paywall (3 lines):

```python
from nyxsynth import Nyx402Paywall, NyxAgentWallet

paywall = Nyx402Paywall(price_nyx="0.005", recipient="bcp1computeagent...")
proof = agent_wallet.pay_402(paywall.challenge(resource="/v1/inference"))
receipt = paywall.verify_payment(proof)
# -> Exact int64 nNYX 70% Validator / 20% Burn / 10% Treasury split + anti-replay
```

### TypeScript / Node SDK (`sdk/typescript/`: Express & Next.js App Router, Zero Dependencies)
Includes `SpendGuard`, `createGuardedFetch`, `nyxExpressPaywall`, `nyxExpressSpendGuard`, `withNyxNextPaywall`, and `withNyxNextSpendGuard` with zero npm dependencies (`node --test sdk/typescript/nyxsynth.test.mjs`).

---

## MCP Server Quick Config (Claude Desktop / Cursor / Antigravity)

```json
{
  "mcpServers": {
    "nyxsynth": {
      "command": "uvx",
      "args": ["nyxsynth-mcp"]
    }
  }
}
```

### Exposed MCP Tools
1. `nyx_testnet_status`: Live 4-validator testnet height, Kuramoto regime, Kademlia DHT peers, and burn telemetry.
2. `nyx_generate_pq_wallet`: Ephemeral NIST FIPS 204 `ML-DSA-65` (`bcp1...`) testnet wallet generation.
3. `nyx_drip_testnet_faucet`: Rate-limited `25 NYX` live testnet faucet drip (zero monetary value).
4. `nyx_agent_economics`: Exact integer `70/20/10` settlement splits and ML-DSA-65 micro-batching savings (`79.4%`).

---

## Live Ecosystem Links (Zero Signup)
- **PyPI Package:** https://pypi.org/project/nyxsynth-mcp/
- **Live 4-Validator Block Explorer & Monetary Policy JSON:** https://explorer.nyxsynth.com/ · https://explorer.nyxsynth.com/api/monetary-policy
- **Try Breaking Our Live Agent Mandate (Agent Arena):** https://platform.nyxsynth.com/arena
- **Free 1-Tap 2027 Post-Quantum Domain Scanner (NyxGuard):** https://platform.nyxsynth.com/nyxguard
- **Go 1.27 FIPS 203/204 (`0.248 ms` / `0 allocs`) Benchmarks & Audit Surface:** https://github.com/NyxSynth/nyxsynth-pqc-x402-bench
- **Run a Testnet-v2 External Validator Node:** https://github.com/NyxSynth/testnet-validators
- **License:** MIT

*(Public Testnet `NYX` carries zero monetary value. Value-bearing Mainnet remains gated by `MainnetLaunchGate` pending independent external security audits and multi-operator soak testing.)*

<!-- mcp-name: io.github.NyxSynth/nyxsynth-mcp -->

## Durability & Ambiguous Settlement Recovery

> **Try it in your browser:** Walk through a live mid-payment `SIGKILL` crash, fail-closed challenge-expiry refusal, and `confirm_attempt()` / `release_attempt()` reconciliation at [platform.nyxsynth.com/arena](https://platform.nyxsynth.com/arena).

By default, omitting `state_path` runs `NyxAgentWallet` and `Nyx402Paywall` in memory-only mode and emits a one-line `RuntimeWarning` at startup (pass `ephemeral_ok=True` for local tests or scripts).

For long-running agent workers and paywall APIs, pass `state_path="wallet.db"` / `state_path="paywall.db"` to persist pending reservations, settled receipts, mandate spend, and kill-switch audit snapshots in zero-dependency Python stdlib SQLite (`WAL` + `synchronous=FULL` + explicit `BEGIN IMMEDIATE` write transactions):

- **Fail-closed on ambiguity:** If a worker crashes or times out mid-payment, the persisted `pending` reservation keeps that slice of the mandate cap locked and blocks duplicate retries on the same `idempotency_key`.
- **Expiry is not proof of non-settlement:** Challenge expiration alone does not prove a payment never settled. On restart, call `paywall.lookup_receipt(payer=..., idempotency_key=...)` first; call `confirm_attempt()` if settled, and only call `release_attempt()` once both the challenge has expired and a verified lookup confirms non-settlement (or an operator explicitly overrides).

- **Machine-Readable Docs (`llms.txt`):** https://platform.nyxsynth.com/llms.txt

## Claude Code, Cline & CLI Quick Commands (`v0.3.1`)

- **Claude Code (one line):** `claude mcp add nyxsynth -- uvx nyxsynth-mcp`
- **Cline / Automated IDE Install:** See [`llms-install.md`](llms-install.md) for copy-paste JSON config (zero API keys or secrets required).
- **Instant Local CLI Proof:** `nyxsynth-mcp --demo` runs a 10-second local HTTP 402 + SQLite WAL crash-recovery + budget-cap + kill-switch walkthrough.
- **Inspect Persisted Wallet DB:** `nyxsynth-mcp --inspect-db ./wallet.db` prints mandate caps, pending/confirmed/released attempts, and `KillSwitchEvent` snapshots as JSON.
- **Thread-Safe SQLite WAL (`RLock` + `check_same_thread=False`):** Safe to share one `NyxAgentWallet` or `Nyx402Paywall` instance across multi-threaded web servers (FastAPI, Flask, Gunicorn, `ThreadingHTTPServer`).
- **Runnable Examples:**
  - [`examples/http402_crash_safe_server.py`](examples/http402_crash_safe_server.py): Live stdlib HTTP 402 server + crash-recovery receipt reconciliation.
  - [`examples/agent_tool_budget_guard.py`](examples/agent_tool_budget_guard.py): `@budget_guarded_tool` wrapper for Claude, OpenAI, LangGraph, and CrewAI loops.
  - [`examples/live_ai_economy_demo.py`](examples/live_ai_economy_demo.py): 10-second end-to-end AI economy demonstration.

## Persistent SQLite WAL MCP Server Mode (`v0.3.1`)

Pass `--state-db ./wallet.db` (or set `NYX_WALLET_DB=./wallet.db`) to enable cross-call stateful inspection and kill-switch revocation directly from Claude Code, Cline, Cursor, or LangGraph via `nyx_wallet_status` and `nyx_trigger_kill_switch`.
