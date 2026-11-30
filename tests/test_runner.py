from dataclasses import replace
from types import SimpleNamespace

import pytest

from fiscal_dispatcher.runner import Consumer, Settings


def settings(**kwargs):
    return Settings("postgres://never-logged", "https://fiscal.example/v1/internal/nfse-dispatch", "a" * 48, **kwargs)


class FakeDatabase:
    def __init__(self, job=None):
        self.job, self.calls = job, []

    def rpc(self, name, *args):
        self.calls.append((name, args))
        return self.job if name.endswith("_claim") else True


def test_idle_poll_does_not_call_gateway():
    db = FakeDatabase()
    client = SimpleNamespace(post=lambda *_a, **_k: pytest.fail("unexpected send"))
    c = Consumer(settings(), db, client)
    assert c.tick() is False
    assert c.last_poll > 0


def test_execution_transports_only_ids_and_service_credential():
    db = FakeDatabase({"job_id": "job", "lease_token": "lease"})
    calls = []
    client = SimpleNamespace(post=lambda *a, **kw: calls.append((a, kw)) or SimpleNamespace(status_code=200))
    c = Consumer(settings(), db, client)
    assert c.tick() is True
    assert calls[0][1]["json"] == {"jobId": "job", "leaseToken": "lease"}
    assert not calls[0][1]["follow_redirects"]
    assert calls[0][1]["headers"]["User-Agent"].startswith("InovaFiscal-Dispatcher/")
    assert len(db.calls) == 1  # settlement belongs to the gateway transaction


def test_lost_response_releases_for_recovery_and_does_not_repeat_post(caplog):
    db = FakeDatabase({"job_id": "job", "lease_token": "lease"})
    def fail(*_, **__):
        raise RuntimeError("SECRET-PFX-TOKEN")
    c = Consumer(settings(), db, SimpleNamespace(post=fail))
    c.tick()
    assert db.calls[-1] == ("fiscal_dispatcher_release", ("job", "lease", "execution_unconfirmed", 30))
    assert "SECRET-PFX-TOKEN" not in caplog.text


@pytest.mark.parametrize("code", [200, 202, 409])
def test_gateway_finalizes_and_stale_claim_is_not_overwritten(code):
    db = FakeDatabase({"job_id": "job", "lease_token": "lease"})
    c = Consumer(settings(), db, SimpleNamespace(post=lambda *_, **__: SimpleNamespace(status_code=code)))
    c.tick()
    assert len(db.calls) == 1


@pytest.mark.parametrize("change", [
    {"environment": "producao"}, {"execute_url": "http://fiscal.example"},
    {"execute_url": "https://user:pass@fiscal.example"}, {"execute_url": "https://fiscal.example?token=x"},
    {"service_token": "short"}, {"lease_seconds": 60}, {"poll_seconds": 0},
])
def test_invalid_runtime_configuration_fails_closed(change):
    with pytest.raises(ValueError):
        replace(settings(), **change)


def test_secret_values_are_not_in_settings_repr():
    value = repr(settings())
    assert "postgres://never-logged" not in value and "a" * 48 not in value
