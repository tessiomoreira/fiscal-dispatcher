import { Pool } from "pg";
import { certificateStorageLocation } from "./certificate-handlers.ts";
import { createCertificateObjectStorage } from "./certificate-object-storage.ts";
import { base64Encode, clearDecryptedCertificate, loadDecryptedCertificate } from "./certificate-storage.ts";
import { readBoundedRequestBody } from "./http.ts";

type DispatchEnvironment = Env & { FISCAL_DISPATCHER_TOKEN?: string };
const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;

export async function dispatchTokenMatches(received: string, expected: string): Promise<boolean> {
  if (expected.length < 32 || received.length > 256) return false;
  const digest = async (v: string) => new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(v)));
  const [a, b] = await Promise.all([digest(received), digest(expected)]);
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

export async function handleNfseDispatch(request: Request, env: DispatchEnvironment): Promise<Response> {
  const respond = (error: string, status: number) => Response.json({ error }, { status, headers: { "Cache-Control": "no-store" } });
  const received = request.headers.get("Authorization")?.replace(/^Bearer /, "") ?? "";
  if (env.ENVIRONMENT !== "homologacao" || request.method !== "POST"
    || !await dispatchTokenMatches(received, env.FISCAL_DISPATCHER_TOKEN ?? "")) return respond("unauthorized", 401);
  let payload: { jobId: string; leaseToken: string };
  try {
    payload = JSON.parse(new TextDecoder().decode(await readBoundedRequestBody(request, 2048)));
    if (!payload || !uuid.test(payload.jobId) || !uuid.test(payload.leaseToken)
      || Object.keys(payload).some(k => !["jobId", "leaseToken"].includes(k))) return respond("invalid_job", 422);
  } catch { return respond("invalid_job", 422); }
  const connection = env.HYPERDRIVE?.connectionString || env.NEON_DATABASE_URL;
  if (!connection || !env.FISCAL_NFSE_GATEWAY_TOKEN || !env.FISCAL_NFSE_GATEWAY_URL) return respond("dispatch_not_configured", 503);
  const pool = new Pool({ connectionString: connection, max: 1, connectionTimeoutMillis: 3000, query_timeout: 10000 });
  let certificate: Awaited<ReturnType<typeof loadDecryptedCertificate>> = null;
  let body: Uint8Array | null = null;
  try {
    const result = await pool.query("select public.fiscal_dispatcher_context($1::uuid,$2::uuid) as context", [payload.jobId, payload.leaseToken]);
    const doc = result.rows[0].context.document;
    if (doc.ambiente !== "homologacao") return respond("dispatch_environment_denied", 403);
    const resolution = { tenantId: doc.tenant_id, emitenteId: doc.emitente_id, cnpj: doc.cnpj,
      ambiente: "homologacao" as const, tokenId: "dispatcher", scopes: ["nfse:emit"], expiresAt: null };
    const location = await certificateStorageLocation(request, resolution, doc.cnpj);
    certificate = await loadDecryptedCertificate(createCertificateObjectStorage(env), env.FISCAL_CERT_ENCRYPTION_SECRET, location.key);
    if (!certificate) return respond("dispatch_certificate_unavailable", 428);
    body = new TextEncoder().encode(JSON.stringify({ payload, certificate: base64Encode(certificate.pfx), password: certificate.password }));
    return await fetch(env.FISCAL_NFSE_GATEWAY_URL.replace(/\/$/, "") + "/v1/internal/nfse-dispatch-execute", {
      method: "POST", headers: { Authorization: "Bearer " + env.FISCAL_NFSE_GATEWAY_TOKEN, "Content-Type": "application/json" },
      body, redirect: "manual", signal: AbortSignal.timeout(95_000),
    });
  } catch (error) {
    const code = error && typeof error === "object" && "code" in error ? String(error.code) : "";
    return respond(code === "55P03" ? "dispatch_lease_lost" : "dispatch_unconfirmed", code === "55P03" ? 409 : 502);
  } finally {
    clearDecryptedCertificate(certificate);
    body?.fill(0);
    await pool.end().catch(() => undefined);
  }
}
