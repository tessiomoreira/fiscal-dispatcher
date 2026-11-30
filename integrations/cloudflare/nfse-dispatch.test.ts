import assert from "node:assert/strict";
import test from "node:test";
import { dispatchTokenMatches, handleNfseDispatch } from "../src/nfse-dispatch.ts";

test("dispatcher token comparison rejects missing, short and incorrect credentials", async () => {
  assert.equal(await dispatchTokenMatches("", ""), false);
  assert.equal(await dispatchTokenMatches("a".repeat(48), "a".repeat(48)), true);
  assert.equal(await dispatchTokenMatches("b".repeat(48), "a".repeat(48)), false);
});

test("unauthorized or production dispatcher request cannot reach the database", async () => {
  const req = new Request("https://f.test/v1/internal/nfse-dispatch", { method: "POST", body: "{}" });
  assert.equal((await handleNfseDispatch(req, { ENVIRONMENT: "homologacao" } as Env)).status, 401);
  assert.equal((await handleNfseDispatch(req, { ENVIRONMENT: "producao" } as unknown as Env)).status, 401);
});

test("only job and lease identifiers can be supplied by the consumer", async () => {
  const env = { ENVIRONMENT: "homologacao", FISCAL_DISPATCHER_TOKEN: "a".repeat(48) } as Env;
  const req = new Request("https://f.test/v1/internal/nfse-dispatch", {
    method: "POST", headers: { Authorization: "Bearer " + "a".repeat(48) },
    body: JSON.stringify({ jobId: "bad", leaseToken: "bad", tenantId: "forged" }),
  });
  assert.equal((await handleNfseDispatch(req, env)).status, 422);
});
