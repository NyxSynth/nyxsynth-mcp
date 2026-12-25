/**
 * Zero-Dependency Node 22+/24 End-to-End Test for @nyxsynth/guard (sdk/typescript/)
 * Runs directly with `node --test sdk/typescript/nyxsynth.test.mjs` (zero npm install needed!).
 */
import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  NeverDispatchedError,
  SpendGuard,
  SpendGuardError,
  createGuardedFetch,
  formatNanounits,
  parseAmountToNanounits,
} from "./guard.ts";
import {
  Nyx402Paywall,
  nyxExpressPaywall,
  nyxExpressSpendGuard,
  withNyxNextPaywall,
  withNyxNextSpendGuard,
} from "./middleware.ts";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const tsSource = fs.readFileSync(path.join(__dirname, "nyxsynth.ts"), "utf8");

test("sdk/typescript/nyxsynth.ts exports all expected NyxSynth v0.4 classes and re-exports", () => {
  for (const sym of [
    "export class NyxSynthClient",
    "export class NyxManagedGatewayClient",
    "export class Nyx402FetchClient",
    "governanceProposals(",
    "marketplaceListings(",
    "/api/v1/gateway/status",
    "/api/v1/gateway/infer",
    "X-NYX-API-KEY",
    "X-Nyx-Payment",
    'export * from "./guard.ts"',
    'export * from "./middleware.ts"',
  ]) {
    assert.ok(tsSource.includes(sym), `Missing expected SDK symbol: ${sym}`);
  }
});

test("Frozen cross-language nanounit parsing vectors match Go and Python byte-for-byte", () => {
  const vecPath = path.resolve(__dirname, "..", "..", "tests", "vectors", "v1_cross_language_vectors.json");
  const vec = JSON.parse(fs.readFileSync(vecPath, "utf8"));
  for (const tc of vec.nanounit_parsing.valid) {
    const got = parseAmountToNanounits(tc.input);
    assert.equal(got.toString(), String(tc.expected_nanounits));
    assert.equal(formatNanounits(got), tc.expected_formatted);
  }
  for (const bad of vec.nanounit_parsing.invalid) {
    assert.throws(() => parseAmountToNanounits(bad), SpendGuardError);
  }
  // Reject JS floats explicitly
  assert.throws(() => parseAmountToNanounits(0.1), SpendGuardError);
});

test("SpendGuard enforces USD caps, allowlists, crash persistence, kill switch, and 1-line rail switch", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "nyx-ts-guard-"));
  const statePath = path.join(tmpDir, "guard.json");
  try {
    const guard = new SpendGuard({
      rail: "usd",
      currency: "USD",
      maxTotal: "10.00",
      maxPerCall: "2.50",
      allowlist: ["api.openai.com", "127.0.0.1"],
      statePath,
    });

    // Host not in allowlist blocked
    assert.throws(
      () => guard.reserve({ idempotencyKey: "bad-host", target: "evil.example", amount: "0.10" }),
      (err) => err instanceof SpendGuardError && err.errorCode === "target_not_allowlisted"
    );

    // Per-call cap enforced
    assert.throws(
      () => guard.reserve({ idempotencyKey: "too-big", target: "api.openai.com", amount: "3.00" }),
      (err) => err instanceof SpendGuardError && err.errorCode === "per_call_cap_exceeded"
    );

    // Actual lower cost refunds unused headroom
    const out = await guard.execute(
      {
        idempotencyKey: "llm-1",
        target: "api.openai.com",
        amount: "2.00",
        costExtractor: (r) => r.cost,
        refExtractor: (r) => r.reqId,
      },
      async () => ({ reqId: "req_ts_1", cost: "0.45" })
    );
    assert.equal(out.reqId, "req_ts_1");
    assert.equal(guard.status().spent, "0.45");

    // NeverDispatchedError releases cleanly
    await assert.rejects(
      guard.execute(
        { idempotencyKey: "local-fail", target: "api.openai.com", amount: "1.00" },
        async () => {
          throw new NeverDispatchedError("bad local args");
        }
      ),
      NeverDispatchedError
    );
    assert.equal(guard.status().spent, "0.45");

    // Timeout fails closed (stays locked pending)
    await assert.rejects(
      guard.execute(
        { idempotencyKey: "timeout-1", target: "api.openai.com", amount: "1.50" },
        async () => {
          throw new Error("socket hang up");
        }
      )
    );
    assert.equal(guard.status().pending_count, 1);

    // Kill switch freezes open key snapshot at time T; reconcile appends reconciliation row
    const ks = guard.killSwitch({ reason: "anomaly", triggeredBy: "ops", now: 2000 });
    assert.deepEqual(ks.pending_idempotency_keys, ["timeout-1"]);

    const unk = guard.reconcile("timeout-1", "could_not_check");
    assert.equal(unk.action, "stay_locked_unknown");

    const rel = guard.reconcile("timeout-1", "proven_not_settled", { externalRef: "stripe_404", now: 2060 });
    assert.equal(rel.action, "safe_to_retry");

    // Switch rail in 1 line & verify crash persistence on reload
    guard.switchRail("nyx", "NYX");
    const reloaded = new SpendGuard({ maxTotal: "10.00", maxPerCall: "2.50", statePath });
    const st = reloaded.status();
    assert.equal(st.rail, "nyx");
    assert.equal(st.currency, "NYX");
    assert.equal(st.revoked, true);
    assert.equal(st.spent, "0.45");
    const audit = reloaded.getKillSwitchAudit();
    assert.deepEqual(audit.events[0].pending_idempotency_keys, ["timeout-1"]);
    assert.equal(audit.reconciliations.length, 1);
    assert.equal(audit.reconciliations[0].parent_event_id, ks.event_id);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("createGuardedFetch confirms 200, releases 422, and fails closed on 504", async () => {
  const srv = http.createServer((req, res) => {
    if (req.url === "/ok") {
      res.writeHead(200, { "Content-Type": "application/json", "X-Request-Id": "fetch-1" });
      res.end(JSON.stringify({ ok: true, rail: req.headers["x-nyx-guard-rail"] }));
      return;
    }
    if (req.url === "/bad") {
      res.writeHead(422);
      res.end("bad");
      return;
    }
    res.writeHead(504);
    res.end("timeout");
  });
  await new Promise((resolve) => srv.listen(0, "127.0.0.1", resolve));
  const { port } = srv.address();
  const base = `http://127.0.0.1:${port}`;
  try {
    const guard = new SpendGuard({
      rail: "usdc",
      currency: "USDC",
      maxTotal: "5.00",
      maxPerCall: "1.00",
      allowlist: ["127.0.0.1"],
    });
    const gFetch = createGuardedFetch(guard, { defaultCost: "0.50" });

    const r200 = await gFetch(`${base}/ok`, { method: "POST", idempotencyKey: "f-1" });
    assert.equal(r200.status, 200);
    assert.equal((await r200.json()).rail, "usdc");
    assert.equal(guard.status().spent, "0.50");

    const r422 = await gFetch(`${base}/bad`, { method: "POST", idempotencyKey: "f-2" });
    assert.equal(r422.status, 422);
    assert.equal(guard.status().spent, "0.50");

    const r504 = await gFetch(`${base}/timeout`, { method: "POST", idempotencyKey: "f-3" });
    assert.equal(r504.status, 504);
    assert.equal(guard.status().spent, "1.00");
    assert.equal(guard.status().pending_count, 1);
  } finally {
    srv.close();
  }
});

test("Express & Next.js App Router 1-line middleware enforce HTTP 402 and SpendGuard", async () => {
  const paywall = new Nyx402Paywall({ priceNyx: "0.05", recipient: "bcp1tsprovider" });

  // 1. Express middleware: unpaid -> 402, paid -> next() with req.nyxReceipt
  const mw = nyxExpressPaywall(paywall);
  let status = 200;
  let body = null;
  const headers = {};
  const makeRes = () => ({
    status(c) { status = c; return this; },
    setHeader(k, v) { headers[k] = v; },
    json(p) { body = p; return this; },
  });

  let nextCalled = false;
  mw({ path: "/v1/infer", headers: {} }, makeRes(), () => { nextCalled = true; });
  assert.equal(nextCalled, false);
  assert.equal(status, 402);
  assert.ok(headers["WWW-Authenticate"]);

  const proof = {
    voucher_id: "v-express-1",
    body: {
      challenge_id: body.challenge_id,
      idempotency_key: "exp-1",
      payer: "bcp1agent",
      recipient: "bcp1tsprovider",
      amount_nnyx: body.price_nnyx,
    },
  };
  const reqPaid = { path: "/v1/infer", headers: { "x-nyx-payment": JSON.stringify(proof) } };
  mw(reqPaid, makeRes(), () => { nextCalled = true; });
  assert.equal(nextCalled, true);
  assert.equal(reqPaid.nyxReceipt.settled, true);

  // Express SpendGuard middleware blocks when cap exceeded
  const expGuard = new SpendGuard({ maxTotal: "0.50", maxPerCall: "0.50", rail: "usd" });
  const sgMw = nyxExpressSpendGuard(expGuard, { cost: "0.50", target: "api.openai.com" });
  let sgNext = 0;
  sgMw({ path: "/ai", headers: { "idempotency-key": "e-1" } }, makeRes(), () => { sgNext += 1; });
  assert.equal(sgNext, 1);
  sgMw({ path: "/ai", headers: { "idempotency-key": "e-2" } }, makeRes(), () => { sgNext += 1; });
  assert.equal(sgNext, 1);
  assert.equal(status, 402);
  assert.equal(body.error_code, "budget_exhausted");

  // 2. Next.js App Router wrappers (Web Request -> Response)
  const nextPaywallHandler = withNyxNextPaywall(paywall, async (_req, ctx) => {
    return Response.json({ ok: true, receipt: ctx.nyxReceipt });
  });
  const nr402 = await nextPaywallHandler(new Request("https://app.example/api/infer", { method: "POST" }));
  assert.equal(nr402.status, 402);
  const nch = await nr402.json();
  const nProof = {
    voucher_id: "v-next-1",
    body: {
      challenge_id: nch.challenge_id,
      idempotency_key: "next-1",
      payer: "bcp1agent",
      recipient: "bcp1tsprovider",
      amount_nnyx: nch.price_nnyx,
    },
  };
  const nr200 = await nextPaywallHandler(
    new Request("https://app.example/api/infer", {
      method: "POST",
      headers: { "x-nyx-payment": JSON.stringify(nProof) },
    })
  );
  assert.equal(nr200.status, 200);
  assert.equal((await nr200.json()).receipt.settled, true);

  // Next.js SpendGuard wrapper confirms 200 and blocks over-cap
  const nextGuard = new SpendGuard({ maxTotal: "0.50", maxPerCall: "0.50", rail: "usd" });
  const nextSafe = withNyxNextSpendGuard(
    nextGuard,
    { cost: "0.50", target: "api.openai.com" },
    async () => new Response(JSON.stringify({ ok: true }), { status: 200 })
  );
  const g1 = await nextSafe(new Request("https://app.example/api/chat", { method: "POST" }));
  assert.equal(g1.status, 200);
  const g2 = await nextSafe(new Request("https://app.example/api/chat", { method: "POST" }));
  assert.equal(g2.status, 402);
  assert.equal((await g2.json()).error_code, "budget_exhausted");
});
