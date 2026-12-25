/**
 * NyxSynth Rail-Agnostic Crash-Safe AI Agent SpendGuard (Zero Dependencies).
 *
 * Protects real USD, EUR, USDC, Stripe, OpenAI/Anthropic, or x402 API calls today
 * with exact BigInt 9-decimal integer accounting (1 unit = 1,000,000,000 nanounits),
 * fail-closed reservation locks, 3-state reconciliation, and an append-only kill switch.
 * Flip to native NYX settlement in 1 line via `guard.switchRail("nyx", "NYX")`.
 */

import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";

export const NANOUNITS_PER_UNIT = 1_000_000_000n;
export const MAX_INT64 = (1n << 63n) - 1n;

export type AmountInput = string | bigint;

export class SpendGuardError extends Error {
  readonly errorCode: string;
  readonly retryable: boolean;
  readonly rail: string;
  readonly currency: string;
  readonly remainingNanounits: bigint | null;
  readonly resetAt: number | null;
  readonly retryAfterSeconds: number | null;
  readonly idempotencyKey: string | null;

  constructor(
    message: string,
    opts: {
      errorCode?: string;
      retryable?: boolean;
      rail?: string;
      currency?: string;
      remainingNanounits?: bigint | null;
      resetAt?: number | null;
      retryAfterSeconds?: number | null;
      idempotencyKey?: string | null;
    } = {}
  ) {
    super(message);
    this.name = "SpendGuardError";
    this.errorCode = opts.errorCode ?? "spend_guard_blocked";
    this.retryable = Boolean(opts.retryable);
    this.rail = opts.rail ?? "usd";
    this.currency = opts.currency ?? "USD";
    this.remainingNanounits = opts.remainingNanounits ?? null;
    this.resetAt = opts.resetAt ?? null;
    this.retryAfterSeconds = opts.retryAfterSeconds ?? null;
    this.idempotencyKey = opts.idempotencyKey ?? null;
  }

  toJSON(): Record<string, unknown> {
    return {
      error: this.message,
      error_code: this.errorCode,
      retryable: this.retryable,
      rail: this.rail,
      currency: this.currency,
      remaining_nanounits:
        this.remainingNanounits !== null ? this.remainingNanounits.toString() : null,
      remaining:
        this.remainingNanounits !== null ? formatNanounits(this.remainingNanounits) : null,
      reset_at: this.resetAt,
      retry_after_seconds: this.retryAfterSeconds,
      idempotency_key: this.idempotencyKey,
    };
  }
}

/**
 * Throw strictly when a call failed BEFORE reaching the external paid API/rail.
 * Only NeverDispatchedError auto-releases a pending reservation; all other errors
 * (timeouts, socket resets, 5xx) stay fail-closed in pending until reconciled.
 */
export class NeverDispatchedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "NeverDispatchedError";
  }
}

export function parseAmountToNanounits(amount: AmountInput): bigint {
  if (typeof amount === "bigint") {
    if (amount < 0n || amount > MAX_INT64) {
      throw new SpendGuardError("Amount out of signed int64 bounds", {
        errorCode: "invalid_amount",
      });
    }
    return amount;
  }
  if (typeof amount !== "string") {
    throw new SpendGuardError(
      "Pass amount as decimal string or bigint (not JS float number) for exact accounting",
      { errorCode: "invalid_amount" }
    );
  }
  const s = amount.trim();
  if (!s || s.startsWith("-") || s.startsWith("+")) {
    throw new SpendGuardError(`Invalid decimal amount: ${amount}`, {
      errorCode: "invalid_amount",
    });
  }
  const parts = s.split(".");
  if (parts.length > 2) {
    throw new SpendGuardError(`Invalid decimal amount: ${amount}`, {
      errorCode: "invalid_amount",
    });
  }
  const wholeStr = parts[0] ?? "";
  const fracStr = parts[1] ?? "";
  if ((!wholeStr && !fracStr) || fracStr.length > 9) {
    throw new SpendGuardError(`Invalid or >9-decimal amount: ${amount}`, {
      errorCode: "invalid_amount",
    });
  }
  if ((wholeStr && !/^\d+$/.test(wholeStr)) || (fracStr && !/^\d+$/.test(fracStr))) {
    throw new SpendGuardError(`Invalid decimal digits: ${amount}`, {
      errorCode: "invalid_amount",
    });
  }
  const whole = wholeStr ? BigInt(wholeStr) * NANOUNITS_PER_UNIT : 0n;
  const frac = fracStr ? BigInt(fracStr.padEnd(9, "0")) : 0n;
  const total = whole + frac;
  if (total < 0n || total > MAX_INT64) {
    throw new SpendGuardError(`Amount out of signed int64 bounds: ${amount}`, {
      errorCode: "invalid_amount",
    });
  }
  return total;
}

export function formatNanounits(nano: bigint): string {
  const neg = nano < 0n;
  const mag = neg ? -nano : nano;
  const whole = mag / NANOUNITS_PER_UNIT;
  const frac = mag % NANOUNITS_PER_UNIT;
  let out: string;
  if (frac === 0n) {
    out = `${whole.toString()}.00`;
  } else {
    let fs = frac.toString().padStart(9, "0").replace(/0+$/, "");
    if (fs.length === 1) fs += "0";
    out = `${whole.toString()}.${fs}`;
  }
  return neg ? `-${out}` : out;
}

export interface GuardReservation {
  idempotency_key: string;
  target: string;
  resource: string;
  rail: string;
  currency: string;
  reserved_nanounits: string;
  settled_nanounits: string | null;
  status: "pending" | "confirmed" | "released";
  created_at: number;
  updated_at: number;
  retry_count: number;
  external_ref?: string | null;
  metadata?: Record<string, unknown>;
}

export interface GuardKillSwitchEvent {
  event_id: string;
  timestamp: number;
  reason: string;
  triggered_by: string;
  rail: string;
  currency: string;
  already_revoked: boolean;
  spent_nanounits: string;
  remaining_nanounits: string;
  pending_idempotency_keys: string[];
  pending_amount_nanounits: string;
  confirmed_count: number;
}

export interface GuardKillSwitchReconciliation {
  reconciliation_id: string;
  parent_event_id: string;
  idempotency_key: string;
  resolved_at: number;
  outcome: "settled" | "proven_not_settled";
  settled_nanounits: string;
  external_ref?: string | null;
}

export interface GuardStateSnapshot {
  guard_id: string;
  rail: string;
  currency: string;
  max_total_nanounits: string;
  max_per_call_nanounits: string;
  allowlist: string[];
  window_seconds: number | null;
  window_started_at: number;
  spent_nanounits: string;
  revoked: boolean;
  reservations: Record<string, GuardReservation>;
  kill_switch_events: GuardKillSwitchEvent[];
  kill_switch_reconciliations: GuardKillSwitchReconciliation[];
}

export interface GuardStorage {
  load(): GuardStateSnapshot | null;
  save(snapshot: GuardStateSnapshot): void;
}

export class MemoryGuardStorage implements GuardStorage {
  private snap: GuardStateSnapshot | null = null;
  load(): GuardStateSnapshot | null {
    return this.snap ? structuredClone(this.snap) : null;
  }
  save(snapshot: GuardStateSnapshot): void {
    this.snap = structuredClone(snapshot);
  }
}

/**
 * Zero-dependency atomic JSON file storage (write temp + renameSync) for Node 20/22/24.
 */
export class JsonFileGuardStorage implements GuardStorage {
  private readonly filePath: string;

  constructor(filePath: string) {
    this.filePath = filePath;
  }

  load(): GuardStateSnapshot | null {
    if (!fs.existsSync(this.filePath)) {
      return null;
    }
    const raw = fs.readFileSync(this.filePath, "utf8");
    return JSON.parse(raw) as GuardStateSnapshot;
  }

  save(snapshot: GuardStateSnapshot): void {
    const dir = path.dirname(this.filePath);
    fs.mkdirSync(dir, { recursive: true });
    const tmp = `${this.filePath}.tmp.${crypto.randomBytes(4).toString("hex")}`;
    fs.writeFileSync(tmp, JSON.stringify(snapshot, null, 2), { encoding: "utf8", mode: 0o600 });
    fs.renameSync(tmp, this.filePath);
  }
}

export interface SpendGuardConfig {
  maxTotal: AmountInput;
  maxPerCall: AmountInput;
  rail?: string;
  currency?: string;
  allowlist?: Iterable<string>;
  windowSeconds?: number;
  guardId?: string;
  statePath?: string;
  storage?: GuardStorage;
  now?: number;
}

export class SpendGuard {
  private guardId: string;
  private rail: string;
  private currency: string;
  private maxTotalNano: bigint;
  private maxPerCallNano: bigint;
  private allowlist: Set<string>;
  private windowSeconds: number | null;
  private windowStartedAt: number;
  private spentNano: bigint;
  private revoked: boolean;
  private reservations: Map<string, GuardReservation>;
  private killSwitchEvents: GuardKillSwitchEvent[];
  private killSwitchReconciliations: GuardKillSwitchReconciliation[];
  private storage: GuardStorage;

  constructor(cfg: SpendGuardConfig) {
    const normRail = (cfg.rail ?? "usd").trim().toLowerCase();
    if (!normRail) {
      throw new SpendGuardError("rail must not be empty", { errorCode: "invalid_config" });
    }
    this.rail = normRail;
    this.currency = (cfg.currency?.trim() || normRail).toUpperCase();
    this.maxTotalNano = parseAmountToNanounits(cfg.maxTotal);
    this.maxPerCallNano = parseAmountToNanounits(cfg.maxPerCall);
    if (this.maxTotalNano <= 0n || this.maxPerCallNano <= 0n || this.maxPerCallNano > this.maxTotalNano) {
      throw new SpendGuardError("Invalid maxTotal / maxPerCall configuration", {
        errorCode: "invalid_config",
        rail: this.rail,
        currency: this.currency,
      });
    }
    if (cfg.windowSeconds !== undefined && cfg.windowSeconds <= 0) {
      throw new SpendGuardError("windowSeconds must be positive", { errorCode: "invalid_config" });
    }
    this.guardId = cfg.guardId?.trim() || `nyxguard_${crypto.randomBytes(8).toString("hex")}`;
    this.allowlist = new Set(
      Array.from(cfg.allowlist ?? [])
        .map((x) => x.trim().toLowerCase())
        .filter(Boolean)
    );
    this.windowSeconds = cfg.windowSeconds ?? null;
    this.windowStartedAt = cfg.now ?? Math.floor(Date.now() / 1000);
    this.spentNano = 0n;
    this.revoked = false;
    this.reservations = new Map();
    this.killSwitchEvents = [];
    this.killSwitchReconciliations = [];
    this.storage = cfg.storage ?? (cfg.statePath ? new JsonFileGuardStorage(cfg.statePath) : new MemoryGuardStorage());

    const existing = this.storage.load();
    if (existing) {
      this.guardId = existing.guard_id;
      this.rail = existing.rail;
      this.currency = existing.currency;
      this.maxTotalNano = BigInt(existing.max_total_nanounits);
      this.maxPerCallNano = BigInt(existing.max_per_call_nanounits);
      this.allowlist = new Set(existing.allowlist);
      this.windowSeconds = existing.window_seconds;
      this.windowStartedAt = existing.window_started_at;
      this.spentNano = BigInt(existing.spent_nanounits);
      this.revoked = Boolean(existing.revoked);
      for (const [k, v] of Object.entries(existing.reservations ?? {})) {
        this.reservations.set(k, v);
      }
      this.killSwitchEvents = existing.kill_switch_events ?? [];
      this.killSwitchReconciliations = existing.kill_switch_reconciliations ?? [];
    } else {
      this.persist();
    }
  }

  private persist(): void {
    const resObj: Record<string, GuardReservation> = {};
    for (const [k, v] of this.reservations.entries()) {
      resObj[k] = v;
    }
    this.storage.save({
      guard_id: this.guardId,
      rail: this.rail,
      currency: this.currency,
      max_total_nanounits: this.maxTotalNano.toString(),
      max_per_call_nanounits: this.maxPerCallNano.toString(),
      allowlist: Array.from(this.allowlist).sort(),
      window_seconds: this.windowSeconds,
      window_started_at: this.windowStartedAt,
      spent_nanounits: this.spentNano.toString(),
      revoked: this.revoked,
      reservations: resObj,
      kill_switch_events: this.killSwitchEvents,
      kill_switch_reconciliations: this.killSwitchReconciliations,
    });
  }

  private maybeResetWindow(ts: number): boolean {
    if (this.windowSeconds === null) return false;
    if (ts >= this.windowStartedAt + this.windowSeconds) {
      let pendingSum = 0n;
      for (const r of this.reservations.values()) {
        if (r.status === "pending") {
          pendingSum += BigInt(r.reserved_nanounits);
        }
      }
      const elapsed = Math.floor((ts - this.windowStartedAt) / this.windowSeconds);
      this.windowStartedAt += elapsed * this.windowSeconds;
      this.spentNano = pendingSum;
      return true;
    }
    return false;
  }

  get remainingNanounits(): bigint {
    if (this.revoked || this.spentNano >= this.maxTotalNano) return 0n;
    return this.maxTotalNano - this.spentNano;
  }

  get resetAt(): number | null {
    return this.windowSeconds !== null ? this.windowStartedAt + this.windowSeconds : null;
  }

  get currentRail(): string {
    return this.rail;
  }

  switchRail(rail: string, currency?: string): { rail: string; currency: string } {
    const norm = rail.trim().toLowerCase();
    if (!norm) {
      throw new SpendGuardError("rail must not be empty", { errorCode: "invalid_config" });
    }
    this.rail = norm;
    this.currency = (currency?.trim() || norm).toUpperCase();
    this.persist();
    return { rail: this.rail, currency: this.currency };
  }

  status(now?: number): Record<string, unknown> {
    const ts = now ?? Math.floor(Date.now() / 1000);
    if (this.maybeResetWindow(ts)) {
      this.persist();
    }
    const pending = Array.from(this.reservations.values()).filter((r) => r.status === "pending");
    const rem = this.remainingNanounits;
    return {
      guard_id: this.guardId,
      rail: this.rail,
      currency: this.currency,
      active: !this.revoked,
      revoked: this.revoked,
      spent_nanounits: this.spentNano.toString(),
      spent: formatNanounits(this.spentNano),
      remaining_nanounits: rem.toString(),
      remaining: formatNanounits(rem),
      allowlist: Array.from(this.allowlist).sort(),
      pending_count: pending.length,
      pending_idempotency_keys: pending.map((p) => p.idempotency_key),
      reset_at: this.resetAt,
      kill_switch_events_count: this.killSwitchEvents.length,
      kill_switch_reconciliations_count: this.killSwitchReconciliations.length,
    };
  }

  reserve(opts: {
    idempotencyKey: string;
    target: string;
    amount: AmountInput;
    resource?: string;
    metadata?: Record<string, unknown>;
    now?: number;
  }): GuardReservation {
    const ts = opts.now ?? Math.floor(Date.now() / 1000);
    if (this.maybeResetWindow(ts)) {
      this.persist();
    }
    const key = opts.idempotencyKey.trim();
    const normTarget = opts.target.trim().toLowerCase();
    if (!key || !normTarget) {
      throw new SpendGuardError("idempotencyKey and target are required", {
        errorCode: "invalid_config",
        rail: this.rail,
        currency: this.currency,
      });
    }
    const amt = parseAmountToNanounits(opts.amount);
    if (amt <= 0n) {
      throw new SpendGuardError("amount must be positive", {
        errorCode: "invalid_amount",
        rail: this.rail,
        currency: this.currency,
        idempotencyKey: key,
      });
    }

    let retryCount = 0;
    const prev = this.reservations.get(key);
    if (prev) {
      if (prev.status === "confirmed") {
        throw new SpendGuardError(`Spend already confirmed for idempotency_key=${key}`, {
          errorCode: "already_confirmed",
          rail: this.rail,
          currency: this.currency,
          remainingNanounits: this.remainingNanounits,
          resetAt: this.resetAt,
          idempotencyKey: key,
        });
      }
      if (prev.status === "pending") {
        throw new SpendGuardError(`Ambiguous pending reservation locked for idempotency_key=${key}`, {
          errorCode: "pending_reservation_ambiguous",
          rail: this.rail,
          currency: this.currency,
          remainingNanounits: this.remainingNanounits,
          resetAt: this.resetAt,
          idempotencyKey: key,
        });
      }
      retryCount = prev.retry_count + 1;
    }

    if (this.revoked) {
      throw new SpendGuardError("SpendGuard permanently revoked by kill switch", {
        errorCode: "mandate_revoked",
        rail: this.rail,
        currency: this.currency,
        remainingNanounits: 0n,
        idempotencyKey: key,
      });
    }
    if (this.allowlist.size > 0 && !this.allowlist.has(normTarget)) {
      throw new SpendGuardError(`Target ${normTarget} not in allowlist`, {
        errorCode: "target_not_allowlisted",
        rail: this.rail,
        currency: this.currency,
        remainingNanounits: this.remainingNanounits,
        resetAt: this.resetAt,
        idempotencyKey: key,
      });
    }
    if (amt > this.maxPerCallNano) {
      throw new SpendGuardError(
        `Amount ${formatNanounits(amt)} ${this.currency} exceeds per-call cap ${formatNanounits(this.maxPerCallNano)}`,
        {
          errorCode: "per_call_cap_exceeded",
          rail: this.rail,
          currency: this.currency,
          remainingNanounits: this.remainingNanounits,
          resetAt: this.resetAt,
          idempotencyKey: key,
        }
      );
    }
    if (this.spentNano + amt > this.maxTotalNano) {
      const resetAt = this.resetAt;
      throw new SpendGuardError(`Cumulative spend exceeds ${formatNanounits(this.maxTotalNano)} ${this.currency}`, {
        errorCode: "budget_exhausted",
        retryable: resetAt !== null,
        rail: this.rail,
        currency: this.currency,
        remainingNanounits: this.remainingNanounits,
        resetAt,
        retryAfterSeconds: resetAt !== null ? Math.max(1, resetAt - ts) : null,
        idempotencyKey: key,
      });
    }

    this.spentNano += amt;
    const res: GuardReservation = {
      idempotency_key: key,
      target: normTarget,
      resource: opts.resource ?? "/",
      rail: this.rail,
      currency: this.currency,
      reserved_nanounits: amt.toString(),
      settled_nanounits: null,
      status: "pending",
      created_at: ts,
      updated_at: ts,
      retry_count: retryCount,
      metadata: opts.metadata ?? {},
    };
    this.reservations.set(key, res);
    this.persist();
    return structuredClone(res);
  }

  private findOpenKillSwitchParent(key: string): string | null {
    for (let i = this.killSwitchEvents.length - 1; i >= 0; i -= 1) {
      if (this.killSwitchEvents[i].pending_idempotency_keys.includes(key)) {
        return this.killSwitchEvents[i].event_id;
      }
    }
    return null;
  }

  confirm(
    idempotencyKey: string,
    opts: { actualAmount?: AmountInput; externalRef?: string; now?: number } = {}
  ): GuardReservation {
    const ts = opts.now ?? Math.floor(Date.now() / 1000);
    const key = idempotencyKey.trim();
    const res = this.reservations.get(key);
    if (!res) {
      throw new SpendGuardError(`Unknown idempotency_key: ${key}`, {
        errorCode: "unknown_reservation",
      });
    }
    if (res.status === "released") {
      throw new SpendGuardError(`Cannot confirm already released reservation: ${key}`, {
        errorCode: "invalid_state_transition",
      });
    }
    if (res.status === "confirmed") {
      return structuredClone(res);
    }
    const reserved = BigInt(res.reserved_nanounits);
    const settled =
      opts.actualAmount !== undefined ? parseAmountToNanounits(opts.actualAmount) : reserved;
    const delta = settled - reserved;
    this.spentNano = this.spentNano + delta > 0n ? this.spentNano + delta : 0n;
    res.settled_nanounits = settled.toString();
    res.status = "confirmed";
    res.updated_at = ts;
    if (opts.externalRef) res.external_ref = opts.externalRef;

    const parentId = this.findOpenKillSwitchParent(key);
    if (parentId) {
      this.killSwitchReconciliations.push({
        reconciliation_id: crypto.randomBytes(12).toString("hex"),
        parent_event_id: parentId,
        idempotency_key: key,
        resolved_at: ts,
        outcome: "settled",
        settled_nanounits: settled.toString(),
        external_ref: res.external_ref ?? null,
      });
    }
    this.persist();
    return structuredClone(res);
  }

  release(
    idempotencyKey: string,
    opts: { externalRef?: string; now?: number } = {}
  ): GuardReservation {
    const ts = opts.now ?? Math.floor(Date.now() / 1000);
    const key = idempotencyKey.trim();
    const res = this.reservations.get(key);
    if (!res) {
      throw new SpendGuardError(`Unknown idempotency_key: ${key}`, {
        errorCode: "unknown_reservation",
      });
    }
    if (res.status !== "pending") {
      throw new SpendGuardError(`Can only release pending reservation (status=${res.status})`, {
        errorCode: "invalid_state_transition",
      });
    }
    const reserved = BigInt(res.reserved_nanounits);
    this.spentNano = this.spentNano > reserved ? this.spentNano - reserved : 0n;
    res.status = "released";
    res.settled_nanounits = "0";
    res.updated_at = ts;
    if (opts.externalRef) res.external_ref = opts.externalRef;

    const parentId = this.findOpenKillSwitchParent(key);
    if (parentId) {
      this.killSwitchReconciliations.push({
        reconciliation_id: crypto.randomBytes(12).toString("hex"),
        parent_event_id: parentId,
        idempotency_key: key,
        resolved_at: ts,
        outcome: "proven_not_settled",
        settled_nanounits: "0",
        external_ref: res.external_ref ?? null,
      });
    }
    this.persist();
    return structuredClone(res);
  }

  reconcile(
    idempotencyKey: string,
    outcome: "settled" | "proven_not_settled" | "could_not_check",
    opts: { actualAmount?: AmountInput; externalRef?: string; now?: number } = {}
  ): { idempotency_key: string; status: string; resolution: string; action: string } {
    const key = idempotencyKey.trim();
    const res = this.reservations.get(key);
    if (!res) {
      throw new SpendGuardError(`Unknown idempotency_key: ${key}`, {
        errorCode: "unknown_reservation",
      });
    }
    if (outcome === "settled") {
      const confirmed = this.confirm(key, opts);
      return {
        idempotency_key: key,
        status: confirmed.status,
        resolution: "settled",
        action: "replay_stored_result",
      };
    }
    if (outcome === "proven_not_settled") {
      const released = this.release(key, opts);
      return {
        idempotency_key: key,
        status: released.status,
        resolution: "proven_not_settled",
        action: "safe_to_retry",
      };
    }
    if (outcome === "could_not_check") {
      return {
        idempotency_key: key,
        status: res.status,
        resolution: res.status === "pending" ? "unknown" : res.status,
        action: res.status === "pending" ? "stay_locked_unknown" : "already_terminal",
      };
    }
    throw new SpendGuardError(`Unsupported reconciliation outcome: ${String(outcome)}`, {
      errorCode: "invalid_reconciliation_outcome",
    });
  }

  killSwitch(
    opts: { reason?: string; triggeredBy?: string; now?: number } = {}
  ): GuardKillSwitchEvent {
    const ts = opts.now ?? Math.floor(Date.now() / 1000);
    const pending = Array.from(this.reservations.values()).filter((r) => r.status === "pending");
    const confirmed = Array.from(this.reservations.values()).filter((r) => r.status === "confirmed");
    let pendingSum = 0n;
    for (const p of pending) pendingSum += BigInt(p.reserved_nanounits);

    const event: GuardKillSwitchEvent = {
      event_id: crypto.randomBytes(12).toString("hex"),
      timestamp: ts,
      reason: opts.reason?.trim() || "manual_revoke",
      triggered_by: opts.triggeredBy?.trim() || "operator",
      rail: this.rail,
      currency: this.currency,
      already_revoked: this.revoked,
      spent_nanounits: this.spentNano.toString(),
      remaining_nanounits: this.remainingNanounits.toString(),
      pending_idempotency_keys: pending.map((p) => p.idempotency_key).sort(),
      pending_amount_nanounits: pendingSum.toString(),
      confirmed_count: confirmed.length,
    };
    this.revoked = true;
    this.killSwitchEvents.push(event);
    this.persist();
    return structuredClone(event);
  }

  getKillSwitchAudit(): {
    events: GuardKillSwitchEvent[];
    reconciliations: GuardKillSwitchReconciliation[];
  } {
    return {
      events: structuredClone(this.killSwitchEvents),
      reconciliations: structuredClone(this.killSwitchReconciliations),
    };
  }

  async execute<T>(
    opts: {
      idempotencyKey: string;
      target: string;
      amount: AmountInput;
      resource?: string;
      costExtractor?: (result: T) => AmountInput | undefined;
      refExtractor?: (result: T) => string | undefined;
    },
    fn: () => Promise<T> | T
  ): Promise<T> {
    this.reserve({
      idempotencyKey: opts.idempotencyKey,
      target: opts.target,
      amount: opts.amount,
      resource: opts.resource,
    });
    let result: T;
    try {
      result = await fn();
    } catch (err) {
      if (err instanceof NeverDispatchedError) {
        this.release(opts.idempotencyKey);
      }
      throw err;
    }
    const actualAmount = opts.costExtractor ? opts.costExtractor(result) : undefined;
    const externalRef = opts.refExtractor ? opts.refExtractor(result) : undefined;
    this.confirm(opts.idempotencyKey, { actualAmount, externalRef });
    return result;
  }
}

export interface GuardedFetchOptions {
  defaultCost?: AmountInput;
  costResolver?: (url: string, init?: RequestInit) => AmountInput;
  fetchImpl?: typeof fetch;
}

/**
 * 1-line drop-in fetch wrapper protecting real OpenAI, Anthropic, Stripe, USDC/x402, or NYX calls.
 * Confirms on 2xx, auto-releases strictly on 400/401/403/404/422, fails closed on timeouts or 5xx.
 */
export function createGuardedFetch(
  guard: SpendGuard,
  options: GuardedFetchOptions = {}
): (input: string | URL, init?: RequestInit & { maxCost?: AmountInput; idempotencyKey?: string }) => Promise<Response> {
  const baseFetch = options.fetchImpl ?? globalThis.fetch;
  return async (input, init = {}) => {
    const urlStr = typeof input === "string" ? input : input.toString();
    const parsed = new URL(urlStr);
    const headers = new Headers(init.headers);
    const cost =
      init.maxCost ??
      headers.get("x-nyx-max-cost") ??
      (options.costResolver ? options.costResolver(urlStr, init) : undefined) ??
      options.defaultCost;
    if (cost === undefined) {
      throw new SpendGuardError("Cost is required via maxCost, X-NYX-Max-Cost, or defaultCost", {
        errorCode: "invalid_amount",
      });
    }
    const idemKey =
      init.idempotencyKey?.trim() ||
      headers.get("idempotency-key")?.trim() ||
      `nyx_${crypto.randomBytes(12).toString("hex")}`;

    headers.set("Idempotency-Key", idemKey);
    headers.set("X-NYX-Guard-Rail", guard.currentRail);

    guard.reserve({
      idempotencyKey: idemKey,
      target: parsed.hostname.toLowerCase(),
      amount: cost,
      resource: parsed.pathname || "/",
    });

    const resp = await baseFetch(urlStr, { ...init, headers });
    if (resp.status >= 200 && resp.status < 300) {
      guard.confirm(idemKey, { externalRef: resp.headers.get("x-request-id") ?? undefined });
    } else if ([400, 401, 403, 404, 422].includes(resp.status)) {
      guard.release(idemKey, { externalRef: `http_${resp.status}` });
    }
    return resp;
  };
}
