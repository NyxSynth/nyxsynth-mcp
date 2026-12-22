# NyxSynth 3-Line Machine Economy SDK (Zero Dependencies)

Charge and settle natively in **NYX** (`1,000,000,000 NYX` fixed supply, `9` decimals `nNYX`, `70/20/10` fee split) from any Python 3.12 AI agent, bot, API, or MCP server:

```python
from sdk.nyxsynth import Nyx402Paywall, NyxAgentWallet

paywall = Nyx402Paywall(price_nyx='0.005', recipient='bcp1provider...')
agent = NyxAgentWallet(balance_nyx='10')
agent.attach_mandate(max_total_nyx='1', max_per_tx_nyx='0.01', allowlist=['bcp1provider...'])
receipt = paywall.verify_payment(agent.pay_402(paywall.challenge('/v1/inference')))
```
