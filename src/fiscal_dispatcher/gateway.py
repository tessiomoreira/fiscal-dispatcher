"""Compatibility layer for the existing private fiscal_spike gateway.

Imports are lazy so the standalone consumer never loads fiscal engines.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from decimal import Decimal


def rpc(provider, name, *args):
    return provider.store.base._rpc("fiscal_dispatcher_" + name, *args)


def enabled(tenant):
    return os.getenv("NFSE_ASYNC_ENABLED", "false").lower() == "true" and (
        os.getenv("NFSE_ASYNC_TENANTS", "").strip() == "*"
        or tenant in os.getenv("NFSE_ASYNC_TENANTS", "").split(","))


def submit(provider, context, request, certificate, key, actor):
    from fiscal_spike.products.nfse.fiscal_service import public_document
    from fiscal_spike.products.nfse.ports import NfseConflict, NfseInvalid

    if not enabled(context.tenant_id):
        raise NfseInvalid("nfse_async_disabled")
    reference = (request.referencia or "").strip()
    key = (key or reference).strip()
    if not key or len(key) > 255 or (reference and key != reference):
        raise NfseInvalid("nfse_async_idempotency_required")
    if request.ambiente != "homologacao" or not actor or len(actor) > 200:
        raise NfseInvalid("nfse_async_authorization_required")
    run_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
        f"fiscal-nfse:homologacao:{context.tenant_id}:{context.emitente_id}:{key}"))
    payload_hash = hashlib.sha256(json.dumps({"ambiente": request.ambiente, "infDPS": request.infDPS},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    old = provider.store.get(context.tenant_id, context.cnpj, run_id)
    if old:
        # Hash comparison still goes through the transactional claim below.
        inf = old["pedido"]["infDPS"]
        profile = provider._document_profile(context, old)
        series, number, cents = str(old["serie"]), old["numero_dps"], old["total_centavos"]
        engine = old["pedido"].get("motor_emissao")
    else:
        config = provider._config(context)
        inf, profile, series, number, cents = provider._prepare(request, context, config)
        engine = provider._selected_engine(config)
        if engine != "nacional_direto" or inf.get("subst"):
            raise NfseInvalid("nfse_async_scenario_unsupported")
        with provider._workspace(context, certificate) as workspace:
            provider._preflight(provider._adapter_for(engine), workspace, profile, inf, series, number or 1)
    if engine != "nacional_direto":
        raise NfseInvalid("nfse_async_scenario_unsupported")
    prepared = dict(tenant_id=context.tenant_id, emitente_id=context.emitente_id, run_id=run_id,
        cnpj=context.cnpj, ambiente="homologacao", chave_idempotencia=key, payload_sha256=payload_hash,
        referencia=request.referencia, serie=series, numero=number, total_centavos=cents,
        snapshot_emitente={"cnpj": context.cnpj, "nome_razao_social": profile.razao_social}, actor_id=actor,
        pedido={"infDPS": inf, "motor_emissao": engine, "issuer_profile": {
            **profile.__dict__, "p_tot_trib_sn": str(profile.p_tot_trib_sn) if profile.p_tot_trib_sn is not None else None}})
    try:
        result = rpc(provider, "enqueue", json.dumps(prepared))
    except Exception as error:
        import psycopg
        if isinstance(error.__cause__, psycopg.errors.UniqueViolation):
            raise NfseConflict("nfse_idempotency_conflict") from error
        raise
    doc = result["document"]
    return {**public_document(doc), "processamento": "aguardando_execucao" if doc["operacao_status"] == "queued" else doc["operacao_status"]}


def transmit_signed(adapter, workspace, profile, signed):
    """Transmit the exact persisted bytes using the existing transport and validators."""
    from lxml import etree
    from fiscal_spike.products.nfse.national.adapter import _pack, _json, _rejection, _unpack, _homologation_nfse
    from fiscal_spike.products.nfse.national.xml import NS
    from fiscal_spike.acbr.nfse_response import NfseOutcome, NfseResponseError, nfse_fields

    info = etree.fromstring(signed, etree.XMLParser(resolve_entities=False, no_network=True))[0]
    response = adapter._request(workspace, "POST", "/nfse", {"dpsXmlGZipB64": _pack(signed)})
    data = _json(response)
    errors = _rejection(data)
    if 400 <= response.status_code < 500 and errors:
        return NfseOutcome(False, None, None, None, None, errors), None
    if response.status_code != 201:
        raise NfseResponseError("resposta inconclusiva")
    xml = _unpack(data.get("nfseXmlGZipB64"))
    _homologation_nfse(xml)
    fields = nfse_fields(xml)
    taker = info.findtext(f"{{{NS}}}toma/{{{NS}}}CNPJ") or info.findtext(f"{{{NS}}}toma/{{{NS}}}CPF")
    if (fields.dps_id != info.get("Id") or fields.prest_cnpj != profile.cnpj
        or fields.toma_documento != taker
        or fields.v_serv != Decimal(info.findtext(f"{{{NS}}}valores/{{{NS}}}vServPrest/{{{NS}}}vServ"))
        or (data.get("chaveAcesso") and data["chaveAcesso"] != fields.chave)):
        raise NfseResponseError("resposta divergente")
    return NfseOutcome(True, fields.chave, fields.numero, fields.chave, None), xml


def execute(provider, job_id, lease, certificate):
    from fiscal_spike.products.nfse.ports import NfseRequestContext

    task = rpc(provider, "context", job_id, lease)
    doc = task["document"]
    context = NfseRequestContext(doc["tenant_id"], doc["emitente_id"], doc["cnpj"])
    profile = provider._document_profile(context, doc)
    adapter = provider._document_adapter(doc)
    with provider._workspace(context, certificate) as workspace:
        if doc["status"] in ("rejeitada", "cancelada"):
            return rpc(provider, "settle", job_id, lease, "{}", True, None)
        if doc["status"] == "autorizada" or task["send_started"]:
            return recover(provider, task, context, profile, adapter, workspace, job_id, lease)
        ini = provider._ini(doc["pedido"]["infDPS"], profile, str(doc["serie"]), int(doc["numero_dps"]))
        signed = adapter.prepare(workspace, profile, ini)
        source = provider.store.put_signed(doc["id"], signed)
        # This transition fences late workers and durably marks possible transmission.
        rpc(provider, "begin_send", job_id, lease, source, hashlib.sha256(signed).hexdigest())
        try:
            outcome, xml = transmit_signed(adapter, workspace, profile, signed)
        except Exception:
            result = {"operacao_status": "uncertain", "status": "pendente", "mensagens": [
                {"codigo": "resultado_incerto", "descricao": "Aguardando consulta da DPS; não reenvie com outra referência.", "correcao": ""}]}
            return rpc(provider, "settle", job_id, lease, json.dumps(result), False, "reconciliation_required")
        if not outcome.success:
            return rpc(provider, "settle", job_id, lease, json.dumps({"operacao_status": "rejected", "status": "rejeitada",
                "xml_dps_ref": source, "mensagens": outcome.mensagens}), True, None)
        # Fiscal evidence is settled even if an artifact upload fails. The same job
        # then recovers documents by query; it must never transmit a second note.
        result = dict(operacao_status="authorized", status="autorizada", chave=outcome.chave,
            numero_nfse=outcome.numero_nfse, codigo_verificacao=outcome.codigo_verificacao,
            protocolo=outcome.protocolo, mensagens=[], xml_dps_ref=source)
        try:
            result["xml_nfse_ref"] = provider.store.put_artifact(doc["id"], "nfse.xml", xml)
            pdf = adapter.render_pdf(workspace, profile, xml)
            if pdf:
                result["pdf_ref"] = provider.store.put_artifact(doc["id"], "nfse.pdf", pdf)
        except Exception:
            pass
        done = bool(result.get("xml_nfse_ref")) and bool(result.get("pdf_ref"))
        return rpc(provider, "settle", job_id, lease, json.dumps(result), done, None if done else "documents_pending")


def recover(provider, task, context, profile, adapter, workspace, job_id, lease):
    from fiscal_spike.products.nfse.ini import dps_id

    doc = task["document"]
    result = {}
    try:
        identifier = dps_id(context.cnpj, str(doc["serie"]), int(doc["numero_dps"]), profile.codigo_municipio)
        key = doc.get("chave") or adapter.consult_dps(workspace, profile, identifier)
        if not key:
            raise ValueError("unresolved")
        outcome, xml = adapter.consult_nfse(workspace, profile, key)
        if not provider._matches(context, doc, provider._read_nfse(xml), identifier, key):
            raise ValueError("divergent")
        result = dict(operacao_status="authorized", status="autorizada", chave=key,
            numero_nfse=outcome.numero_nfse, codigo_verificacao=outcome.codigo_verificacao,
            protocolo=outcome.protocolo, mensagens=[])
        result["xml_nfse_ref"] = provider.store.put_artifact(doc["id"], "nfse.xml", xml)
        pdf = adapter.render_pdf(workspace, profile, xml)
        if pdf:
            result["pdf_ref"] = provider.store.put_artifact(doc["id"], "nfse.pdf", pdf)
    except Exception:
        if not result and doc["status"] != "autorizada":
            result = dict(operacao_status="manual_review" if task["attempts"] >= 10 else "uncertain",
                status="pendente", mensagens=[{"codigo": "reconciliacao_pendente", "descricao":
                    "Resultado não confirmado; consulte a operação antes de qualquer reenvio.", "correcao": ""}])
    done = bool(result.get("xml_nfse_ref")) and bool(result.get("pdf_ref"))
    # Fenced settlement is the ONLY result mutation in this recovery path.
    return rpc(provider, "settle", job_id, lease, json.dumps(result), done,
        None if done else "reconciliation_required")
