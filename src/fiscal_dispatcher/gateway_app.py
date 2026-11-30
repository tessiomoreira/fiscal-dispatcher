"""ASGI app: existing NFS-e API plus two private durable-dispatch endpoints."""
from __future__ import annotations

import hmac
import os
import uuid

from fastapi import Header
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from fiscal_spike.products.nfse.app import create_app, _fiscal_provider_from_environment
from fiscal_spike.products.nfse.contracts import NfseDpsRequest
from fiscal_spike.products.nfse.router import _authorized_context, _bridge_material, _call

from .gateway import execute, submit
from .artifacts import DurableNfseStore
from .service import DurableNfseService

provider = _fiscal_provider_from_environment()
if provider is not None:
    provider = DurableNfseService(provider.settings, DurableNfseStore(provider.store.base),
        provider.adapter, national_adapter=provider.national_adapter)
app = create_app(provider=provider)


@app.post("/v1/internal/nfse-submissions", include_in_schema=False)
async def submission(body: dict, authorization: str | None = Header(None),
    tenant_id: str | None = Header(None, alias="X-Tenant-Id"),
    issuer_id: str | None = Header(None, alias="X-Fiscal-Emitente-Id"),
    cnpj: str | None = Header(None, alias="X-Fiscal-CNPJ"),
    actor: str | None = Header(None, alias="X-Fiscal-Dispatch-Actor"),
    key: str | None = Header(None, alias="Idempotency-Key")):
    context = _authorized_context(os.getenv("NFSE_GATEWAY_SERVICE_TOKEN", ""), authorization, tenant_id, issuer_id, cnpj)
    if provider is None:
        return JSONResponse({"error": "nfse_runtime_unavailable"}, status_code=503)
    try:
        payload, certificate = _bridge_material(body)
        request = NfseDpsRequest.model_validate(payload)
    except Exception:
        return JSONResponse({"error": "requisicao_invalida"}, status_code=422)
    result = await run_in_threadpool(_call, "emissao_assincrona",
        lambda: submit(provider, context, request, certificate, key, actor), secrets=(certificate.password,))
    if isinstance(result, JSONResponse):
        return result
    return JSONResponse(result, status_code=202, headers={"Location": "/nfse/" + result["id"],
        "Preference-Applied": "respond-async", "Cache-Control": "no-store"})


@app.post("/v1/internal/nfse-dispatch-execute", include_in_schema=False)
async def execution(body: dict, authorization: str | None = Header(None)):
    token = os.getenv("NFSE_GATEWAY_SERVICE_TOKEN", "")
    received = (authorization or "").removeprefix("Bearer ")
    if not token or not hmac.compare_digest(received, token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if provider is None:
        return JSONResponse({"error": "nfse_runtime_unavailable"}, status_code=503)
    try:
        payload, certificate = _bridge_material(body)
        job, lease = str(uuid.UUID(payload["jobId"])), str(uuid.UUID(payload["leaseToken"]))
    except Exception:
        return JSONResponse({"error": "requisicao_invalida"}, status_code=422)
    try:
        result = await run_in_threadpool(execute, provider, job, lease, certificate)
        return {"operationId": result["id"], "status": result["status"]}
    except Exception as error:
        if getattr(error.__cause__, "sqlstate", None) == "55P03":
            return JSONResponse({"error": "dispatch_lease_lost"}, status_code=409)
        # No exception detail: HTTP transports and credentials may appear in it.
        return JSONResponse({"error": "dispatch_execution_unconfirmed"}, status_code=502)
