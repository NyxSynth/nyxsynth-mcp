/**
 * NyxSynth (NYX) Zero-Dependency TypeScript SDK (Node 20+ / Browser / Edge)
 *
 * Provides:
 *  - Multi-RPC failover `NyxSynthClient` (state, economics, account, mandate, DHT, signed TX)
 *  - Automatic `HTTP 402 Payment Required` (`x402`) interceptor for AI agent APIs
 *  - Model Context Protocol (MCP) `-32402 Payment Required` payment helper
 *  - Public Block Explorer & Testnet Faucet client
 */

export interface NyxAccountInfo {
  address: string;
  currency: "NYX";
  balance: number;
  nonce: number;
  pending_nonce: number;
  shard: string;
  is_wallet: boolean;
}

export interface NyxEconomics {
  project: string;
  currency: "NYX";
  total_supply_nyx: number;
  circulating_supply_nyx: number;
  burned_nyx: number;
  treasury_nyx: number;
  validator_rewards_nyx: number;
  prompt_injections_blocked: number;
  ai_compute_escrow: {
    providers: number;
    jobs_settled: number;
    jobs_slashed: number;
    total_volume_nyx: number;
    escrow_burned_nyx: number;
  };
}

export interface Nyx402Challenge {
  proto: "NYX-402-V1";
  currency: "NYX";
  provider: string;
  resource: string;
  price_nyx: number;
  unit: string;
  challenge_nonce: string;
  expires_at: number;
}

export type VoucherSignerFn = (
  challenge: Nyx402Challenge,
  requestHash: string,
  seq: number
) => Promise<Record<string, unknown>>;

export class NyxSynthClient {
  private readonly urls: string[];
  private readonly rpcToken?: string;

  constructor(rpcUrls: string | string[], rpcToken?: string) {
    const raw = Array.isArray(rpcUrls) ? rpcUrls : [rpcUrls];
    this.urls = raw.map((u) => u.trim().replace(/\/+$/, ""));
    if (this.urls.length === 0) {
      throw new Error("At least one NyxSynth RPC URL is required");
    }
    this.rpcToken = rpcToken;
  }

  private async request<T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
    const headers: Record<string, string> = {};
    if (this.rpcToken) headers["Authorization"] = `Bearer ${this.rpcToken}`;
    let payload: string | undefined;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      payload = JSON.stringify(body);
    }

    let lastErr: unknown;
    for (const base of this.urls) {
      try {
        const res = await fetch(`${base}${path}`, { method, headers, body: payload });
        const json = (await res.json()) as T & { error?: string };
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}: ${JSON.stringify(json)}`);
        }
        return json;
      } catch (err) {
        lastErr = err;
      }
    }
    throw new Error(`All NyxSynth RPC endpoints failed: ${String(lastErr)}`);
  }

  state(): Promise<Record<string, unknown>> {
    return this.request("GET", "/state");
  }

  economics(): Promise<NyxEconomics> {
    return this.request("GET", "/economics");
  }

  account(address: string): Promise<NyxAccountInfo> {
    return this.request("GET", `/account/${encodeURIComponent(address)}`);
  }

  mandate(mandateId: string): Promise<Record<string, unknown>> {
    return this.request("GET", `/mandate/${encodeURIComponent(mandateId)}`);
  }

  dhtPeers(): Promise<Record<string, unknown>> {
    return this.request("GET", "/peers/dht");
  }

  recentBlocks(limit = 15): Promise<Array<Record<string, unknown>>> {
    return this.request("GET", `/explorer/blocks?limit=${Math.max(1, Math.min(50, limit))}`);
  }

  recentTxs(limit = 20): Promise<Array<Record<string, unknown>>> {
    return this.request("GET", `/explorer/txs?limit=${Math.max(1, Math.min(100, limit))}`);
  }

  sendSignedTx(bundle: { tx: Record<string, unknown>; auth: Record<string, unknown> }): Promise<Record<string, unknown>> {
    return this.request("POST", "/tx/signed", bundle);
  }

  governanceProposals(): Promise<Record<string, unknown>> {
    return this.request("GET", "/governance/proposals");
  }

  marketplaceListings(): Promise<Record<string, unknown>> {
    return this.request("GET", "/marketplace/listings");
  }
}

export interface NyxGatewayStatus {
  status: string;
  tenant_id: string;
  company_name: string;
  plan_code: string;
  calls_this_month: number;
  included_calls: number;
  overage_usd_accrued: number;
  cluster_online: boolean;
  cluster_height: number;
}

export interface NyxGatewayInferResponse {
  status: string;
  gateway_version: string;
  tenant_id: string;
  company_name: string;
  listing_id: string;
  metered_calls_added: number;
  settled_onchain: boolean;
  output: string;
  metering: Record<string, unknown>;
  settlement: Record<string, unknown>;
}

/**
 * Zero-dependency B2B SaaS client for the NyxSynth Managed x402 Gateway (`X-NYX-API-KEY`).
 */
export class NyxManagedGatewayClient {
  private readonly baseUrl: string;

  constructor(gatewayUrl: string, private readonly apiKey: string) {
    this.baseUrl = gatewayUrl.replace(/\/+$/, "");
  }

  async status(): Promise<NyxGatewayStatus> {
    const resp = await fetch(`${this.baseUrl}/api/v1/gateway/status`, {
      method: "GET",
      headers: { "X-NYX-API-KEY": this.apiKey },
    });
    if (!resp.ok) {
      throw new Error(`Gateway status rejected (HTTP ${resp.status}): ${await resp.text()}`);
    }
    return (await resp.json()) as NyxGatewayStatus;
  }

  async infer(
    prompt: string,
    listingId = "llm-nyxsynth-abyssal-70b",
    callsCount = 1
  ): Promise<NyxGatewayInferResponse> {
    const resp = await fetch(`${this.baseUrl}/api/v1/gateway/infer`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-NYX-API-KEY": this.apiKey,
      },
      body: JSON.stringify({
        listing_id: listingId,
        prompt,
        calls_count: callsCount,
      }),
    });
    if (!resp.ok) {
      throw new Error(`Gateway infer rejected (HTTP ${resp.status}): ${await resp.text()}`);
    }
    return (await resp.json()) as NyxGatewayInferResponse;
  }
}

/**
 * Automatic HTTP 402 (x402) fetch wrapper for autonomous TypeScript/JS AI agents.
 * Intercepts HTTP 402 challenges, checks `maxAutoPriceNyx`, invokes `signVoucher`,
 * and retries transparently with the `X-Nyx-Payment` header.
 */
export class Nyx402FetchClient {
  private seq = 0;

  constructor(
    private readonly signVoucher: VoucherSignerFn,
    private readonly maxAutoPriceNyx = 1.0
  ) {}

  async postPaid<T = Record<string, unknown>>(
    url: string,
    payload: Record<string, unknown>,
    requestHash: string
  ): Promise<T> {
    const bodyStr = JSON.stringify(payload);
    const first = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: bodyStr,
    });
    if (first.ok) {
      return (await first.json()) as T;
    }
    if (first.status !== 402) {
      throw new Error(`Unexpected HTTP ${first.status} from ${url}`);
    }
    const errDoc = (await first.json()) as { challenge?: Nyx402Challenge };
    if (!errDoc.challenge) {
      throw new Error("HTTP 402 response missing NYX-402-V1 challenge");
    }
    if (errDoc.challenge.price_nyx > this.maxAutoPriceNyx) {
      throw new Error(
        `Endpoint price ${errDoc.challenge.price_nyx} NYX exceeds agent cap ${this.maxAutoPriceNyx} NYX`
      );
    }

    const voucherBundle = await this.signVoucher(errDoc.challenge, requestHash, this.seq++);
    const second = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Nyx-Payment": JSON.stringify(voucherBundle),
      },
      body: bodyStr,
    });
    if (!second.ok) {
      throw new Error(`Paid x402 call rejected (HTTP ${second.status}): ${await second.text()}`);
    }
    return (await second.json()) as T;
  }
}

export * from "./guard.ts";
export * from "./middleware.ts";
