"""Apply the small dispatcher integration to the current fiscal_vps source.

Fails if expected anchors moved; never replaces whole existing application files.
"""
from pathlib import Path
import shutil
import sys

root = Path(sys.argv[1]).resolve()
source = Path(__file__).resolve().parent

changes = {
    "worker/src/index.ts": [
        ('import { clientObservation } from "./client-observability.ts";',
         'import { clientObservation } from "./client-observability.ts";\nimport { handleNfseDispatch } from "./nfse-dispatch.ts";'),
        ('    const requestId = observation?.requestId ?? crypto.randomUUID();',
         '    const requestId = observation?.requestId ?? crypto.randomUUID();\n    if (path === "/v1/internal/nfse-dispatch") return handleNfseDispatch(request, env);'),
        ('      headers = bridgeForwardHeaders(request, gateway.token, resolution, requestId);',
         '''      headers = bridgeForwardHeaders(request, gateway.token, resolution, requestId);
      if (bridgeProduct === "nfse" && !path.includes("-actions")
        && request.headers.get("Prefer")?.split(",").some(value => value.trim().toLowerCase() === "respond-async")) {
        upstreamUrl = `${gateway.url.replace(/\\/$/, "")}/v1/internal/nfse-submissions`;
        headers.set("X-Fiscal-Dispatch-Actor", resolution.tokenId);
      }'''),
    ],
    "worker-nfse/src/proxy.ts": [
        ('      if (idempotencyKey) bridgeHeaders.set("Idempotency-Key", idempotencyKey);',
         '      if (idempotencyKey) bridgeHeaders.set("Idempotency-Key", idempotencyKey);\n      const preference = request.headers.get("Prefer");\n      if (preference) bridgeHeaders.set("Prefer", preference);'),
    ],
    "worker-nfse/src/http.ts": [
        ('Content-Type, Idempotency-Key");', 'Content-Type, Idempotency-Key, Prefer");'),
        ('"X-Request-Id, Content-Disposition, ETag"', '"X-Request-Id, Content-Disposition, ETag, Location, Preference-Applied"'),
    ],
}
prepared = {}
for name, replacements in changes.items():
    value = (root / name).read_text()
    for before, after in replacements:
        if after in value:
            continue
        if value.count(before) != 1:
            raise RuntimeError(f"Integration anchor changed in {name}")
        value = value.replace(before, after)
    prepared[root / name] = value
for path, value in prepared.items():
    path.write_text(value)
shutil.copyfile(source / "cloudflare/nfse-dispatch.ts", root / "worker/src/nfse-dispatch.ts")
print("Dispatcher integration applied to", root)
