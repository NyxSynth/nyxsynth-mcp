# Installing NyxSynth MCP (`nyxsynth-mcp`)

This file provides step-by-step installation instructions for Cline, Claude Code, Cursor, and automated MCP clients.

## Prerequisites
- Python 3.11+ (zero external third-party dependencies) OR `uv` (`uvx`) OR Docker.
- No API keys, wallet seeds, or paid accounts are required to install or run the server.

## Option 1: Install via `uvx` (Recommended, Zero Setup)
Add the following entry to your MCP settings JSON (`cline_mcp_settings.json`, Claude Desktop config, or Cursor `.cursor/mcp.json`):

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

## Option 2: Install via `pip`
```bash
pip install nyxsynth-mcp
nyxsynth-mcp --demo
```

Then configure your MCP client with `"command": "nyxsynth-mcp"` and `"args": []`.

## Option 3: Claude Code CLI (One Line)
```bash
claude mcp add nyxsynth -- uvx nyxsynth-mcp
```

## Option 4: Docker (GHCR OCI Image)
```json
{
  "mcpServers": {
    "nyxsynth": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "ghcr.io/nyxsynth/nyxsynth-mcp:0.4.0"]
    }
  }
}
```

## Verify Installation
Run the built-in 10-second local verification demo (tests HTTP 402 settlement, SQLite WAL crash-safe fail-closed retry lock, structured `budget_exhausted` error, and 1-call kill-switch audit snapshot):

```bash
nyxsynth-mcp --demo
```

## Exposed MCP Tools (7 Testnet, Policy & Persistent SQLite WAL Tools)
1. `nyx_testnet_status`: Query live 4-validator post-quantum public testnet block height, DHT peers, and fee burn stats.
2. `nyx_generate_pq_wallet`: Generate an ephemeral `bcp1...` post-quantum testnet wallet address.
3. `nyx_drip_testnet_faucet`: Request rate-limited public testnet NYX for development.
4. `nyx_agent_economics`: Inspect NYX fixed 1B supply, 9-decimal `nNYX` units, and 70/20/10 fee split.
5. `nyx_evaluate_spend_policy`: Dry-run a proposed payment against per-TX caps, timed rolling budget windows, recipient allowlists, and kill-switch status.
6. `nyx_wallet_status`: Inspect live persisted SQLite WAL mandate caps, remaining budget, pending/confirmed reservations, and kill-switch audit events (`--state-db` or `NYX_WALLET_DB`).
7. `nyx_trigger_kill_switch`: Revoke the persisted SQLite WAL agent mandate immediately and persist a `KillSwitchEvent` decision-time audit snapshot.
