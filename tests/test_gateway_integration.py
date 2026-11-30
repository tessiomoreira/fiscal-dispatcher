"""Compatibility tests with the owning fiscal gateway and simulated authorizer."""
import copy
import importlib
import json
import os
from pathlib import Path
import sys

import pytest

ROOT = os.getenv("FISCAL_GATEWAY_ROOT")
if not ROOT:
    pytest.skip("owning gateway source not supplied", allow_module_level=True)
sys.path.insert(0, str(Path(ROOT) / "tests/products/nfse"))
fixtures = importlib.import_module("test_fiscal_service")

from fiscal_dispatcher import gateway
from fiscal_spike.acbr.nfse_response import NfseOutcome
from fiscal_spike.products.nfse.ports import NfseInvalid


@pytest.fixture
def harness(tmp_path, monkeypatch):
    provider, adapter, store = fixtures.build(tmp_path)
    store.config["motor_emissao"] = "nacional_direto"
    provider.national_adapter = adapter
    created = fixtures.emit(provider)
    doc = store.docs[created["id"]]
    doc.update(tenant_id=fixtures.CTX.tenant_id, emitente_id=fixtures.CTX.emitente_id,
        status="processando", operacao_status="queued", chave=None, xml_nfse_ref=None, pdf_ref=None)
    task = {"document": doc, "send_started": False, "attempts": 1}
    events = []
    def rpc(_provider, action, *args):
        events.append(action)
        if action == "context": return copy.deepcopy(task)
        if action == "begin_send":
            assert "signed_persisted" in events
            task["send_started"] = True
            return doc
        if action == "settle":
            doc.update(json.loads(args[2]))
            return doc
        raise AssertionError(action)
    monkeypatch.setattr(gateway, "rpc", rpc)
    def signed(run, data):
        events.append("signed_persisted")
        return f"nfse/{run}/dispatch/" + "a" * 64 + "/dps.xml"
    store.put_signed = signed
    def send(*_):
        assert task["send_started"]
        events.append("post")
        return NfseOutcome(True, fixtures.CHAVE, "7", fixtures.CHAVE, None, []), b"<NFSe/>"
    monkeypatch.setattr(gateway, "transmit_signed", send)
    return provider, adapter, store, task, events


def test_persisted_dps_and_fenced_transition_precede_transmission(harness):
    provider, _, _, _, events = harness
    result = gateway.execute(provider, "job", "lease", fixtures.CERT)
    assert result["status"] == "autorizada"
    assert events.index("signed_persisted") < events.index("begin_send") < events.index("post") < events.index("settle")


def test_lost_response_is_uncertain_and_recovery_only_queries(harness, monkeypatch):
    provider, adapter, _, task, events = harness
    def timeout(*_):
        events.append("post")
        raise TimeoutError()
    monkeypatch.setattr(gateway, "transmit_signed", timeout)
    assert gateway.execute(provider, "job", "lease", fixtures.CERT)["status"] == "pendente"
    assert task["send_started"]
    result = gateway.execute(provider, "job", "lease", fixtures.CERT)
    assert result["status"] == "autorizada"
    assert events.count("post") == 1 and adapter.consult_calls == 1


def test_signed_storage_failure_never_starts_transmission(harness):
    provider, _, store, _, events = harness
    def failed(*_): raise RuntimeError("storage unavailable")
    store.put_signed = failed
    with pytest.raises(RuntimeError): gateway.execute(provider, "job", "lease", fixtures.CERT)
    assert "begin_send" not in events and "post" not in events


def test_lost_lease_before_send_prevents_post(harness, monkeypatch):
    provider, _, _, _, events = harness
    original = gateway.rpc
    def rpc(*args):
        if args[1] == "begin_send": raise RuntimeError("lease lost")
        return original(*args)
    monkeypatch.setattr(gateway, "rpc", rpc)
    with pytest.raises(RuntimeError): gateway.execute(provider, "job", "lease", fixtures.CERT)
    assert "post" not in events


def test_authorization_survives_artifact_failure(harness):
    provider, _, store, _, _ = harness
    def failed(*_): raise RuntimeError("storage unavailable")
    store.put_artifact = failed
    result = gateway.execute(provider, "job", "lease", fixtures.CERT)
    assert result["status"] == "autorizada" and result["chave"] == fixtures.CHAVE
    assert not result["xml_nfse_ref"]


def test_not_found_after_possible_send_never_posts(harness):
    provider, adapter, _, task, events = harness
    task["send_started"] = True
    adapter.behaviour["consult_dps"] = None
    result = gateway.execute(provider, "job", "lease", fixtures.CERT)
    assert result["status"] == "pendente"
    assert "post" not in events


def test_submit_requires_key_and_supported_engine(harness, monkeypatch):
    provider, _, store, _, _ = harness
    monkeypatch.setenv("NFSE_ASYNC_ENABLED", "true")
    monkeypatch.setenv("NFSE_ASYNC_TENANTS", "*")
    with pytest.raises(NfseInvalid, match="idempotency"):
        gateway.submit(provider, fixtures.CTX, fixtures.request(referencia=None), fixtures.CERT, None, "actor")
    store.config["motor_emissao"] = "acbr"
    with pytest.raises(NfseInvalid, match="scenario"):
        gateway.submit(provider, fixtures.CTX, fixtures.request(referencia="new"), fixtures.CERT, "new", "actor")
