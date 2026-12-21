# NyxSynth (`NYX`) — Zero-Dependency MCP Server (`nyxsynth-mcp`)

> **Live Free Tools:** Scan any domain in 1 tap for 2027 PQC & edge readiness on [**NyxGuard**](https://platform.nyxsynth.com/nyxguard) · Try breaking our AI Agent Mandate in [**Agent Arena**](https://platform.nyxsynth.com/arena) · Need a full single-domain 2027 PQC Audit PDF (€49 / $49)? [**Order Instant Audit PDF**](https://buy.polar.sh/polar_cl_yLjFZ83MhYc2rg7tbcLQNmIzGLG5KG3uydK8D2cU1oS)

Plug **NyxSynth (NYX)**'s live Post-Quantum Public Testnet & HTTP 402 (`x402`) AI Agent Economics directly into **Claude Desktop, Cursor, Antigravity, or LangGraph** using 100% Python 3.12 standard library (zero external dependencies).

## Exposed MCP Tools
1. `nyx_testnet_status` — Live 4-validator testnet height, Kuramoto regime, Kademlia DHT peers & burn telemetry.
2. `nyx_generate_pq_wallet` — Ephemeral NIST FIPS 204 `ML-DSA-65` (`bcp1...`) testnet wallet generation.
3. `nyx_drip_testnet_faucet` — Rate-limited `25 NYX` live testnet faucet drip.
4. `nyx_agent_economics` — Exact integer `uNYX` (`1e-6`) `70/20/10` settlement splits & 5-voucher ML-DSA-65 micro-batching bandwidth savings (`79.4%`).

## Quick Install (MCP Client Config)

```json
{
  "mcpServers": {
    "nyxsynth": {
      "command": "python3",
      "args": ["/path/to/nyxsynth-mcp/nyxsynth_mcp.py"]
    }
  }
}
```

- **Live Testnet Explorer:** https://explorer.nyxsynth.com/
- **Architecture & Go 1.27 Proof Repo:** https://nyxsynth.com/architecture/ · https://github.com/NyxSynth/nyxsynth-pqc-x402-bench
- **Commercial Production Starter Kit (€299, Polar.sh):** https://buy.polar.sh/polar_cl_jh5mqk6HqmIYCwd2DfqGBrCRpMvOaqkBitUzS0eipAW
- **License:** MIT
