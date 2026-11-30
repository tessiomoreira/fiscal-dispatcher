"""Run only against an isolated copy of the fiscal schema, never the live DB."""
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import uuid
from urllib.parse import urlsplit,urlunsplit

import psycopg
import pytest
from psycopg.types.json import Jsonb

URL_FILE = os.getenv("DISPATCH_TEST_DATABASE_URL_FILE")
pytestmark = pytest.mark.skipif(not URL_FILE, reason="isolated fiscal database not supplied")


@pytest.fixture
def db():
    with psycopg.connect(Path(URL_FILE).read_text().strip(), autocommit=True) as conn:
        yield conn


def fixture(db):
    tag = uuid.uuid4().hex
    owner = "dispatcher-test-" + tag
    manage = lambda action, p: db.execute("select fiscal_backend_management_action(%s,%s,%s)", (owner, action, Jsonb(p))).fetchone()[0]
    tenant = manage("create_tenant", {"nome": "Dispatcher isolated test"})["tenant"]["id"]
    issuer = manage("create_emitente", {"tenantId": tenant, "nome": "Synthetic issuer", "cnpj": "12345678000195"})["emitente"]
    db.execute("select fiscal_activate_issuer(%s::uuid,%s)", (tenant, issuer["cnpj"]))
    actor = str(uuid.uuid4())
    db.execute("insert into tb_fiscal_oauth_client(id,tenant_id,emitente_id,ambiente,nome,client_id,secret_hash,scopes) values(%s,%s,%s,'homologacao','test',%s,%s,%s)",
        (actor, tenant, issuer["id"], "fc_" + tag[:24], "a" * 64, ["nfse:emit"]))
    cfg = dict(ambiente="homologacao", codigo_municipio="5300108", provedor="nacional", motor_emissao="nacional_direto", op_simp_nac=3,
        reg_ap_trib_sn=1, reg_esp_trib=0, inscricao_municipal="", serie="901", codigo_tributacao_padrao=None, p_tot_trib_sn="6.00")
    db.execute("select fiscal_nfse_put_config(%s::uuid,%s::uuid,'homologacao',%s)", (tenant, issuer["id"], Jsonb(cfg)))
    return dict(tenant_id=tenant, emitente_id=issuer["id"], run_id=str(uuid.uuid4()), cnpj=issuer["cnpj"], actor_id=actor,
        ambiente="homologacao", chave_idempotencia=tag, payload_sha256=hashlib.sha256(tag.encode()).hexdigest(), referencia=tag,
        serie="901", numero=None, total_centavos=100, snapshot_emitente={"cnpj": issuer["cnpj"]},
        pedido={"infDPS": {}, "motor_emissao": "nacional_direto", "issuer_profile": {}})


def enqueue(db, p):
    return db.execute("select fiscal_dispatcher_enqueue(%s)", (Jsonb(p),)).fetchone()[0]


def claim(db, job_id):
    # Isolate this test's job from earlier tests and copied work. No fiscal work is executed.
    db.execute("update tb_fiscal_outbox set available_at=now()+interval '1 day', lease_until=case when status='leased' then now()+interval '1 day' else lease_until end where tipo='nfse.emit' and id<>%s", (job_id,))
    return db.execute("select fiscal_dispatcher_claim('homologacao',180)").fetchone()[0]


def begin(db, job, doc):
    sha = "b" * 64
    return db.execute("select fiscal_dispatcher_begin_send(%s::uuid,%s::uuid,%s,%s)",
        (job["job_id"], job["lease_token"], f"nfse/{doc}/dispatch/{sha}/dps.xml", sha)).fetchone()[0]


def test_acceptance_replay_conflict_and_no_ttl(db):
    p = fixture(db)
    first, second = enqueue(db, p), enqueue(db, p)
    assert first["created"] and not second["created"] and first["job_id"] == second["job_id"]
    assert db.execute("select expires_at from tb_fiscal_operacao where id=%s", (p["run_id"],)).fetchone()[0] is None
    db.execute("update tb_fiscal_operacao set expires_at=now()-interval '1 day' where id=%s", (p["run_id"],))
    assert db.execute("select expires_at from tb_fiscal_operacao where id=%s", (p["run_id"],)).fetchone()[0] is None
    with pytest.raises(psycopg.errors.UniqueViolation):
        enqueue(db, {**p, "payload_sha256": "c" * 64})


def test_outbox_failure_rolls_back_operation_and_number(db):
    p = fixture(db)
    with db.transaction(force_rollback=True):
        db.execute("create function pg_temp.reject_dispatch() returns trigger language plpgsql as $$ begin raise exception 'injected failure'; end $$")
        db.execute("create trigger inject_outbox_failure before insert on tb_fiscal_outbox for each row execute function pg_temp.reject_dispatch()")
        with pytest.raises(psycopg.errors.RaiseException), db.transaction():
            enqueue(db, p)
        assert not db.execute("select 1 from tb_fiscal_operacao where id=%s", (p["run_id"],)).fetchone()


def test_concurrent_acceptance_is_one_operation(db):
    p = fixture(db)
    def submit(_):
        with psycopg.connect(Path(URL_FILE).read_text().strip(), autocommit=True) as other:
            return enqueue(other, p)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert sum(x["created"] for x in results) == 1
    assert results[0]["job_id"] == results[1]["job_id"]


def test_expired_worker_cannot_send_or_complete_and_recovery_does_not_repost(db):
    p = fixture(db)
    result = enqueue(db, p)
    a = claim(db, result["job_id"])
    db.execute("update tb_fiscal_outbox set lease_until=now()-interval '1 second' where id=%s", (a["job_id"],))
    b = claim(db, result["job_id"])
    with pytest.raises(psycopg.errors.LockNotAvailable):
        begin(db, a, p["run_id"])
    begin(db, b, p["run_id"])
    db.execute("update tb_fiscal_outbox set lease_until=now()-interval '1 second' where id=%s", (b["job_id"],))
    c = claim(db, result["job_id"])
    context = db.execute("select fiscal_dispatcher_context(%s::uuid,%s::uuid)", (c["job_id"],c["lease_token"])).fetchone()[0]
    assert context["send_started"]
    with pytest.raises(psycopg.errors.LockNotAvailable):
        begin(db, c, p["run_id"])
    with pytest.raises(psycopg.errors.LockNotAvailable):
        db.execute("select fiscal_dispatcher_settle(%s::uuid,%s::uuid,'{}',true,null)", (b["job_id"], b["lease_token"]))


def test_revocation_prevents_first_send(db):
    p = fixture(db)
    result = enqueue(db,p)
    j = claim(db,result["job_id"])
    db.execute("update tb_fiscal_oauth_client set status='revoked' where id=%s", (p["actor_id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        begin(db,j,p["run_id"])
    assert db.execute("select send_started_at from tb_fiscal_outbox where id=%s", (j["job_id"],)).fetchone()[0] is None


def test_runtime_has_no_table_or_execution_access(db):
    assert not db.execute("select has_table_privilege('fiscal_dispatcher_runtime','tb_fiscal_outbox','SELECT')").fetchone()[0]
    assert not db.execute("select has_function_privilege('fiscal_dispatcher_runtime','fiscal_dispatcher_context(uuid,uuid)','EXECUTE')").fetchone()[0]
    assert db.execute("select has_function_privilege('fiscal_dispatcher_runtime','fiscal_dispatcher_claim(text,integer)','EXECUTE')").fetchone()[0]
    assert not db.execute("select has_function_privilege('public','fiscal_dispatcher_enqueue(jsonb)','EXECUTE')").fetchone()[0]


def test_pooler_client_can_poll_without_unsupported_startup_options():
    from fiscal_dispatcher.database import Database
    value=Path(URL_FILE).read_text().strip()
    parts=urlsplit(value)
    if '-pooler.' not in parts.netloc:
        first,rest=parts.netloc.rsplit('@',1)
        host,domain=rest.split('.',1)
        value=urlunsplit((parts.scheme,first+'@'+host+'-pooler.'+domain,parts.path,parts.query,''))
    result=Database(value).rpc('fiscal_dispatcher_claim','homologacao',180)
    assert result is None or {'job_id','lease_token'} <= result.keys()
