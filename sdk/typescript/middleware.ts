/**
 * 1-Line Express & Next.js App Router Middleware for NyxSynth (Zero Dependencies).
 *
 * Works natively with:
 *  - Express (`app.use("/v1/infer", nyxExpressPaywall(paywall))`)
 *  - Next.js App Router (`export const POST = withNyxNextPaywall(paywall, handler)`)
 *  - Outbound / route-level SpendGuard enforcement for USD, USDC, Stripe, OpenAI, or NYX.
 */

import * as crypto from "node:crypto";
import {
  formatNanounits,
  parseAmountToNanounits,
  SpendGuard,
  SpendGuardError,
  type AmountInput,
} from "./guard.ts";

export interface PaywallChallenge {
  status: 402;
  error: "payment_required";
  challenge_id: string;
  resource: string;
  recipient: string;
  price_nnyx: string;
  price_nyx: string;
  expires_at: number;
  network: string;
}

export interface PaywallReceipt {
  settled: true;
  voucher_id: string;
  idempotency_key: string | null;
  resource: string;
  payer: string;
  recipient: string;
  amount_nyx: string;
  idempotent_replay?: boolean;
}

export interface PaywallProof {
  voucher_id: string;
  body: {
    challenge_id: string;
    idempotency_key?: string;
    payer: string;
    recipient: string;
    amount_nnyx: string | number;
  };
}

/**
 * Zero-dependency TypeScript HTTP 402 paywall with replay protection & idempotent receipts.
 */
export class Nyx402Paywall {
  readonly priceNnyx: bigint;
  readonly recipient: string;
  readonly ttlSec: number;
  readonly network: string;

  private readonly activeChallenges = new Map<string, PaywallChallenge>();
  private readonly settledVouchers = new Set<string>();
  private readonly receiptsByPayerKey = new Map<string, PaywallReceipt>();

  constructor(opts: {
    priceNyx: AmountInput;
    recipient: string;
    ttlSec?: number;
    network?: string;
  }) {
    this.priceNnyx = parseAmountToNanounits(opts.priceNyx);
    if (this.priceNnyx <= 0n || !opts.recipient.trim()) {
      throw new SpendGuardError("priceNyx must be positive and recipient is required", {
        errorCode: "invalid_config",
      });
    }
    this.recipient = opts.recipient.trim();
    this.ttlSec = Math.max(10, Math.floor(opts.ttlSec ?? 300));
    this.network = opts.network?.trim() || "nyxsynth-testnet-2";
  }

  challenge(resource = "/"): PaywallChallenge {
    const cid = crypto.randomBytes(16).toString("hex");
    const ch: PaywallChallenge = {
      status: 402,
      error: "payment_required",
      challenge_id: cid,
      resource,
      recipient: this.recipient,
      price_nnyx: this.priceNnyx.toString(),
      price_nyx: formatNanounits(this.priceNnyx),
      expires_at: Math.floor(Date.now() / 1000) + this.ttlSec,
      network: this.network,
    };
    this.activeChallenges.set(cid, ch);
    return ch;
  }

  challengeHeaders(ch: PaywallChallenge): Record<string, string> {
    return {
      "WWW-Authenticate": `NYX402 challenge="${ch.challenge_id}", network="${ch.network}"`,
      "X-NYX-Challenge-Id": ch.challenge_id,
      "X-NYX-Resource": ch.resource,
      "X-NYX-Recipient": ch.recipient,
      "X-NYX-Price-NNYX": ch.price_nnyx,
      "X-NYX-Price-NYX": ch.price_nyx,
      "X-NYX-Expires-At": String(ch.expires_at),
      "X-NYX-Network": ch.network,
    };
  }

  verifyPayment(proof: PaywallProof, allowIdempotentReplay = true): PaywallReceipt {
    if (!proof || typeof proof !== "object" || !proof.body) {
      throw new SpendGuardError("Malformed payment proof", { errorCode: "invalid_payment_proof" });
    }
    const { body } = proof;
    const vid = String(proof.voucher_id ?? "").trim();
    const payer = String(body.payer ?? "").trim();
    const idemKey = String(body.idempotency_key ?? "").trim();
    const payerKey = payer && idemKey ? `${payer}::${idemKey}` : "";

    if (payerKey && this.receiptsByPayerKey.has(payerKey)) {
      const cached = this.receiptsByPayerKey.get(payerKey)!;
      if (allowIdempotentReplay && vid && vid === cached.voucher_id) {
        return { ...cached, idempotent_replay: true };
      }
      throw new SpendGuardError("Replay detected: voucher or idempotency key already settled", {
        errorCode: "replay_detected",
      });
    }

    const ch = this.activeChallenges.get(String(body.challenge_id ?? ""));
    if (!ch) {
      throw new SpendGuardError("Unknown or already consumed challenge_id", {
        errorCode: "unknown_challenge",
      });
    }
    if (Math.floor(Date.now() / 1000) > ch.expires_at) {
      this.activeChallenges.delete(ch.challenge_id);
      throw new SpendGuardError("Challenge expired", {
        errorCode: "challenge_expired",
        retryable: true,
      });
    }
    if (!vid || this.settledVouchers.has(vid)) {
      throw new SpendGuardError("Replay detected: voucher already settled", {
        errorCode: "replay_detected",
      });
    }
    if (String(body.recipient) !== ch.recipient) {
      throw new SpendGuardError("Recipient mismatch", { errorCode: "recipient_mismatch" });
    }
    const paidNnyx = BigInt(String(body.amount_nnyx));
    if (paidNnyx < this.priceNnyx) {
      throw new SpendGuardError("Underpaid nNYX amount", { errorCode: "underpaid" });
    }

    this.activeChallenges.delete(ch.challenge_id);
    this.settledVouchers.add(vid);
    const receipt: PaywallReceipt = {
      settled: true,
      voucher_id: vid,
      idempotency_key: idemKey || null,
      resource: ch.resource,
      payer,
      recipient: ch.recipient,
      amount_nyx: formatNanounits(paidNnyx),
    };
    if (payerKey) {
      this.receiptsByPayerKey.set(payerKey, receipt);
    }
    return receipt;
  }
}

// ---------------------------------------------------------------------------
// 1. Express 1-Line Middleware (zero express package dependency)
// ---------------------------------------------------------------------------

export interface ExpressLikeRequest {
  path?: string;
  url?: string;
  headers: Record<string, string | string[] | undefined>;
  nyxReceipt?: PaywallReceipt;
  nyxReservationKey?: string;
}

export interface ExpressLikeResponse {
  status(code: number): ExpressLikeResponse;
  setHeader(name: string, value: string): unknown;
  json(payload: unknown): unknown;
}

export type ExpressNextFn = (err?: unknown) => void;

function readHeader(
  headers: Record<string, string | string[] | undefined>,
  names: string[]
): string | null {
  for (const name of names) {
    const val = headers[name] ?? headers[name.toLowerCase()];
    if (typeof val === "string" && val.trim()) return val.trim();
    if (Array.isArray(val) && val[0]?.trim()) return val[0].trim();
  }
  return null;
}

/**
 * 1-line Express HTTP 402 paywall middleware:
 *   app.post("/v1/infer", nyxExpressPaywall(paywall), handler);
 */
export function nyxExpressPaywall(
  paywall: Nyx402Paywall,
  opts: { allowIdempotentReplay?: boolean } = {}
): (req: ExpressLikeRequest, res: ExpressLikeResponse, next: ExpressNextFn) => void {
  const allowReplay = opts.allowIdempotentReplay ?? true;
  return (req, res, next) => {
    const resource = req.path || req.url || "/";
    const raw = readHeader(req.headers, ["x-nyx-payment", "payment-signature", "x-payment-voucher"]);
    if (!raw) {
      const ch = paywall.challenge(resource);
      for (const [k, v] of Object.entries(paywall.challengeHeaders(ch))) {
        res.setHeader(k, v);
      }
      res.status(402).json(ch);
      return;
    }
    try {
      const proof = JSON.parse(raw) as PaywallProof;
      req.nyxReceipt = paywall.verifyPayment(proof, allowReplay);
      next();
    } catch (err) {
      const payload =
        err instanceof SpendGuardError
          ? err.toJSON()
          : { error: String(err), error_code: "invalid_payment_proof" };
      res.status(402).json(payload);
    }
  };
}

/**
 * 1-line Express route-level SpendGuard middleware (protects paid downstream API routes today):
 *   app.post("/api/agent-call", nyxExpressSpendGuard(guard, { cost: "0.25", target: "api.openai.com" }), handler);
 */
export function nyxExpressSpendGuard(
  guard: SpendGuard,
  opts: { cost: AmountInput; target: string }
): (req: ExpressLikeRequest, res: ExpressLikeResponse, next: ExpressNextFn) => void {
  return (req, res, next) => {
    const idemKey =
      readHeader(req.headers, ["idempotency-key"]) ||
      `nyx_${crypto.randomBytes(12).toString("hex")}`;
    try {
      guard.reserve({
        idempotencyKey: idemKey,
        target: opts.target,
        amount: opts.cost,
        resource: req.path || req.url || "/",
      });
      req.nyxReservationKey = idemKey;
      next();
    } catch (err) {
      const payload =
        err instanceof SpendGuardError
          ? err.toJSON()
          : { error: String(err), error_code: "spend_guard_blocked" };
      res.status(402).json(payload);
    }
  };
}

// ---------------------------------------------------------------------------
// 2. Next.js App Router (Web Fetch Request -> Response) 1-Line Wrappers
// ---------------------------------------------------------------------------

export type NextRouteHandler<C = unknown> = (
  req: Request,
  context: C & { nyxReceipt?: PaywallReceipt; nyxReservationKey?: string }
) => Promise<Response> | Response;

/**
 * 1-line Next.js App Router HTTP 402 wrapper:
 *   export const POST = withNyxNextPaywall(paywall, async (req, ctx) => Response.json({ receipt: ctx.nyxReceipt }));
 */
export function withNyxNextPaywall<C extends Record<string, unknown> = Record<string, unknown>>(
  paywall: Nyx402Paywall,
  handler: NextRouteHandler<C>,
  opts: { allowIdempotentReplay?: boolean } = {}
): (req: Request, context?: C) => Promise<Response> {
  const allowReplay = opts.allowIdempotentReplay ?? true;
  return async (req: Request, context?: C) => {
    const url = new URL(req.url);
    const raw =
      req.headers.get("x-nyx-payment") ||
      req.headers.get("payment-signature") ||
      req.headers.get("x-payment-voucher");
    if (!raw || !raw.trim()) {
      const ch = paywall.challenge(url.pathname || "/");
      return new Response(JSON.stringify(ch), {
        status: 402,
        headers: {
          "Content-Type": "application/json",
          ...paywall.challengeHeaders(ch),
        },
      });
    }
    let receipt: PaywallReceipt;
    try {
      const proof = JSON.parse(raw) as PaywallProof;
      receipt = paywall.verifyPayment(proof, allowReplay);
    } catch (err) {
      const payload =
        err instanceof SpendGuardError
          ? err.toJSON()
          : { error: String(err), error_code: "invalid_payment_proof" };
      return new Response(JSON.stringify(payload), {
        status: 402,
        headers: { "Content-Type": "application/json" },
      });
    }
    const nextCtx = { ...(context ?? ({} as C)), nyxReceipt: receipt };
    return handler(req, nextCtx);
  };
}

/**
 * 1-line Next.js App Router SpendGuard wrapper (reserves before handler, confirms on 2xx,
 * auto-releases on 400/401/403/404/422, fails closed on exceptions or 5xx):
 *   export const POST = withNyxNextSpendGuard(guard, { cost: "0.25", target: "api.openai.com" }, handler);
 */
export function withNyxNextSpendGuard<C extends Record<string, unknown> = Record<string, unknown>>(
  guard: SpendGuard,
  opts: { cost: AmountInput; target: string },
  handler: NextRouteHandler<C>
): (req: Request, context?: C) => Promise<Response> {
  return async (req: Request, context?: C) => {
    const url = new URL(req.url);
    const idemKey =
      req.headers.get("idempotency-key")?.trim() ||
      `nyx_${crypto.randomBytes(12).toString("hex")}`;
    try {
      guard.reserve({
        idempotencyKey: idemKey,
        target: opts.target,
        amount: opts.cost,
        resource: url.pathname || "/",
      });
    } catch (err) {
      const payload =
        err instanceof SpendGuardError
          ? err.toJSON()
          : { error: String(err), error_code: "spend_guard_blocked" };
      return new Response(JSON.stringify(payload), {
        status: 402,
        headers: { "Content-Type": "application/json" },
      });
    }
    const nextCtx = { ...(context ?? ({} as C)), nyxReservationKey: idemKey };
    const resp = await handler(req, nextCtx);
    if (resp.status >= 200 && resp.status < 300) {
      guard.confirm(idemKey, { externalRef: resp.headers.get("x-request-id") ?? undefined });
    } else if ([400, 401, 403, 404, 422].includes(resp.status)) {
      guard.release(idemKey, { externalRef: `http_${resp.status}` });
    }
    return resp;
  };
}
