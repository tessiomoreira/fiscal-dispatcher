-- Apply to the existing fiscal database after migrations 013-017.
-- No historical operation is enqueued. Runtime grants are RPC-only.
begin;

do $$ begin
 if not exists(select 1 from pg_roles where rolname='fiscal_dispatcher_runtime') then
  create role fiscal_dispatcher_runtime nologin;
 end if;
end $$;
grant usage on schema public to fiscal_dispatcher_runtime;

alter table public.tb_fiscal_outbox
 add column if not exists ambiente text,
 add column if not exists lease_token uuid,
 add column if not exists lease_until timestamptz,
 add column if not exists send_started_at timestamptz,
 add column if not exists signed_sha256 text,
 add column if not exists completed_at timestamptz;
create unique index if not exists fiscal_dispatcher_one_emission
 on public.tb_fiscal_outbox(operacao_id) where tipo='nfse.emit';
create index if not exists fiscal_dispatcher_due
 on public.tb_fiscal_outbox(ambiente,available_at,created_at) where tipo='nfse.emit' and status in ('pending','failed','leased');

create or replace function public.fiscal_dispatcher_actor_active(p_tenant uuid,p_issuer uuid,p_actor text)
returns boolean language sql stable security definer set search_path=public as $$
 select exists(select 1 from tb_fiscal_oauth_client c
  where c.tenant_id=p_tenant and (c.id::text=p_actor or c.client_id=p_actor)
   and c.status='active' and c.ambiente='homologacao'
   and (c.emitente_id is null or c.emitente_id=p_issuer) and 'nfse:emit'=any(c.scopes))
 or exists(select 1 from tb_fiscal_api_token t where t.tenant_id=p_tenant and t.emitente_id=p_issuer
   and t.id::text=p_actor and t.status='active' and t.ambiente='homologacao'
   and (t.expires_at is null or t.expires_at>now()) and 'nfse:emit'=any(t.scopes));
$$;

create or replace function public.fiscal_dispatcher_enqueue(p jsonb)
returns jsonb language plpgsql volatile security definer set search_path=public as $$
declare r jsonb; j uuid; tenant uuid=(p->>'tenant_id')::uuid; issuer uuid=(p->>'emitente_id')::uuid;
begin
 if p->>'ambiente' is distinct from 'homologacao'
    or p->'pedido'->>'motor_emissao' is distinct from 'nacional_direto'
    or p->'pedido'->'infDPS' ? 'subst' then
  raise exception using errcode='22023',message='async_scenario_unsupported';
 end if;
 if not fiscal_dispatcher_actor_active(tenant,issuer,p->>'actor_id') then
  raise exception using errcode='42501',message='dispatch_authorization_denied';
 end if;
 if not exists(select 1 from tb_fiscal_tenant t join tb_fiscal_emitente e on e.tenant_id=t.id
   where t.id=tenant and e.id=issuer and t.status='active' and e.status='active') then
  raise exception using errcode='42501',message='dispatch_issuer_inactive';
 end if;
 r := fiscal_nfse_claim(tenant,issuer,(p->>'run_id')::uuid,p->>'cnpj','homologacao',
  p->>'chave_idempotencia',p->>'payload_sha256',p->>'referencia',p->>'serie',
  (p->>'numero')::bigint,(p->>'total_centavos')::bigint,p->'snapshot_emitente',
  (p->'pedido')||jsonb_build_object('_dispatch_actor',p->>'actor_id'),24);
 if (r->>'created')::boolean then
  update tb_fiscal_operacao set status='queued',expires_at=null where id=(p->>'run_id')::uuid;
  insert into tb_fiscal_outbox(tenant_id,operacao_id,tipo,idempotency_key,ambiente)
   values(tenant,(p->>'run_id')::uuid,'nfse.emit','nfse.emit','homologacao') returning id into j;
 else
  select id into j from tb_fiscal_outbox where operacao_id=(r->'document'->>'id')::uuid and tipo='nfse.emit';
 end if;
 return jsonb_build_object('created',r->'created','job_id',j,
  'document',fiscal_nfse_document_json((r->'document'->>'id')::uuid));
end $$;

create or replace function public.fiscal_dispatcher_claim(p_environment text,p_lease_seconds integer)
returns jsonb language plpgsql volatile security definer set search_path=public as $$
declare j tb_fiscal_outbox%rowtype;
begin
 if p_environment is distinct from 'homologacao' or p_lease_seconds not between 60 and 600 then
  raise exception using errcode='22023',message='invalid_dispatch_parameters';
 end if;
 -- One claimed item per call: no large batch holding leases while waiting.
 select q.* into j from tb_fiscal_outbox q join tb_fiscal_operacao o on o.id=q.operacao_id and o.tenant_id=q.tenant_id
 where q.tipo='nfse.emit' and q.ambiente=p_environment and o.ambiente=p_environment and o.documento_tipo='nfse'
 and ((q.status in ('pending','failed') and q.available_at<=now()) or (q.status='leased' and q.lease_until<now()))
 order by (select max(x.locked_at) from tb_fiscal_outbox x where x.tenant_id=q.tenant_id and x.tipo='nfse.emit') nulls first,
  q.available_at,q.created_at limit 1 for update of q skip locked;
 if not found then return null; end if;
 update tb_fiscal_outbox set status='leased',locked_at=now(),lease_token=gen_random_uuid(),
  lease_until=now()+make_interval(secs=>p_lease_seconds),tentativas=tentativas+1,updated_at=now()
  where id=j.id returning * into j;
 return jsonb_build_object('job_id',j.id,'lease_token',j.lease_token,'operation_id',j.operacao_id,'environment',j.ambiente);
end $$;

create or replace function public.fiscal_dispatcher_context(p_job uuid,p_lease uuid)
returns jsonb language plpgsql volatile security definer set search_path=public as $$
declare j tb_fiscal_outbox%rowtype; d jsonb;
begin
 select * into j from tb_fiscal_outbox where id=p_job and tipo='nfse.emit' and ambiente='homologacao' for update;
 if not found or j.status<>'leased' or j.lease_token is distinct from p_lease or j.lease_until<=now() then
  raise exception using errcode='55P03',message='dispatch_lease_lost';
 end if;
 d:=fiscal_nfse_document_json(j.operacao_id);
 if d is null or d->>'tenant_id'<>j.tenant_id::text or d->>'ambiente'<>'homologacao' then
  raise exception using errcode='42501',message='dispatch_context_invalid';
 end if;
 return jsonb_build_object('job_id',j.id,'document',d,'attempts',j.tentativas,
  'send_started',j.send_started_at is not null,'signed_sha256',j.signed_sha256);
end $$;

create or replace function public.fiscal_dispatcher_begin_send(p_job uuid,p_lease uuid,p_ref text,p_hash text)
returns jsonb language plpgsql volatile security definer set search_path=public as $$
declare c jsonb; d jsonb;
begin
 c:=fiscal_dispatcher_context(p_job,p_lease);d:=c->'document';
 if (c->>'send_started')::boolean or d->>'operacao_status' in ('authorized','rejected','uncertain','submitting','manual_review') then
  raise exception using errcode='55P03',message='dispatch_send_not_allowed';
 end if;
 if p_ref is distinct from ('nfse/'||(d->>'id')||'/dispatch/'||p_hash||'/dps.xml') or p_hash !~ '^[a-f0-9]{64}$' or p_hash is null then
  raise exception using errcode='22023',message='dispatch_signed_xml_required';
 end if;
 if not fiscal_dispatcher_actor_active((d->>'tenant_id')::uuid,(d->>'emitente_id')::uuid,d->'pedido'->>'_dispatch_actor')
  or not exists(select 1 from tb_fiscal_tenant t join tb_fiscal_emitente e on e.tenant_id=t.id
   where t.id=(d->>'tenant_id')::uuid and e.id=(d->>'emitente_id')::uuid and t.status='active' and e.status='active') then
  raise exception using errcode='42501',message='dispatch_authorization_revoked';
 end if;
 update tb_fiscal_outbox set send_started_at=now(),signed_sha256=p_hash,updated_at=now() where id=p_job;
 return fiscal_nfse_update((d->>'tenant_id')::uuid,(d->>'id')::uuid,'homologacao',
  jsonb_build_object('operacao_status','submitting','xml_dps_ref',p_ref));
end $$;

create or replace function public.fiscal_dispatcher_settle(p_job uuid,p_lease uuid,p_result jsonb,p_done boolean,p_error text)
returns jsonb language plpgsql volatile security definer set search_path=public as $$
declare c jsonb; d jsonb;
begin
 c:=fiscal_dispatcher_context(p_job,p_lease);d:=c->'document';
 d:=fiscal_nfse_update((d->>'tenant_id')::uuid,(d->>'id')::uuid,'homologacao',p_result);
 update tb_fiscal_outbox set status=case when p_done then 'sent' when tentativas>=10 then 'dead_letter' else 'failed' end,
  available_at=now()+make_interval(secs=>least(300,5*(2^least(tentativas,6))::integer)),
  lease_until=null,lease_token=null,completed_at=case when p_done then now() else null end,
  last_error=left(p_error,80),updated_at=now() where id=p_job;
 return d;
end $$;

create or replace function public.fiscal_dispatcher_release(p_job uuid,p_lease uuid,p_error text,p_delay integer)
returns boolean language plpgsql volatile security definer set search_path=public as $$
begin
 if p_delay not between 1 and 600 or p_error not in ('execution_unconfirmed','preflight_failed','bridge_unavailable') then
  raise exception using errcode='22023',message='dispatch_invalid_release';
 end if;
 update tb_fiscal_outbox set status=case when tentativas>=10 then 'dead_letter' else 'failed' end,
  available_at=now()+make_interval(secs=>p_delay),lease_token=null,lease_until=null,
  last_error=p_error,updated_at=now()
  where id=p_job and tipo='nfse.emit' and ambiente='homologacao' and status='leased' and lease_token=p_lease;
 return found;
end $$;

-- A durable accepted operation cannot be purged by the legacy TTL routines.
create or replace function public.fiscal_dispatcher_status(p_tenant uuid,p_cnpj text,p_environment text,p_run uuid)
returns jsonb language sql stable security definer set search_path=public as $$
 select jsonb_build_object('processamento',case
   when q.status='dead_letter' then 'requer_revisao'
   when q.status='sent' then 'concluido'
   when o.status='authorized' then 'recuperando_documentos'
   when q.send_started_at is not null then 'consultando_resultado'
   when q.status='leased' then 'em_execucao' else 'aguardando_execucao' end,
   'documentos_disponiveis',d.xml_nfse_ref is not null and d.pdf_ref is not null)
 from tb_fiscal_outbox q join tb_fiscal_operacao o on o.id=q.operacao_id and o.tenant_id=q.tenant_id
 join tb_fiscal_nfse_documento d on d.operacao_id=o.id and d.tenant_id=o.tenant_id
 join tb_fiscal_emitente e on e.id=o.emitente_id and e.tenant_id=o.tenant_id
 where q.tipo='nfse.emit' and o.tenant_id=p_tenant and e.cnpj=p_cnpj and o.ambiente=p_environment and o.id=p_run;
$$;
revoke all on function public.fiscal_dispatcher_status(uuid,text,text,uuid) from public;
grant execute on function public.fiscal_dispatcher_status(uuid,text,text,uuid) to fiscal_backend;

create or replace function public.fiscal_dispatcher_keep_accepted()
returns trigger language plpgsql security definer set search_path=public as $$
begin
 if exists(select 1 from tb_fiscal_outbox where operacao_id=new.id and tipo='nfse.emit') then new.expires_at:=null; end if;
 return new;
end $$;
drop trigger if exists fiscal_dispatcher_protect_retention on public.tb_fiscal_operacao;
create trigger fiscal_dispatcher_protect_retention before update of expires_at on public.tb_fiscal_operacao
 for each row execute function public.fiscal_dispatcher_keep_accepted();

revoke all on function public.fiscal_dispatcher_actor_active(uuid,uuid,text) from public,fiscal_backend;
revoke all on function public.fiscal_dispatcher_keep_accepted() from public,fiscal_backend;
revoke all on function public.fiscal_dispatcher_enqueue(jsonb) from public;
revoke all on function public.fiscal_dispatcher_claim(text,integer) from public;
revoke all on function public.fiscal_dispatcher_context(uuid,uuid) from public;
revoke all on function public.fiscal_dispatcher_begin_send(uuid,uuid,text,text) from public;
revoke all on function public.fiscal_dispatcher_settle(uuid,uuid,jsonb,boolean,text) from public;
revoke all on function public.fiscal_dispatcher_release(uuid,uuid,text,integer) from public;
grant execute on function public.fiscal_dispatcher_enqueue(jsonb), public.fiscal_dispatcher_context(uuid,uuid),
 public.fiscal_dispatcher_begin_send(uuid,uuid,text,text),public.fiscal_dispatcher_settle(uuid,uuid,jsonb,boolean,text) to fiscal_backend;
grant execute on function public.fiscal_dispatcher_claim(text,integer),public.fiscal_dispatcher_release(uuid,uuid,text,integer) to fiscal_dispatcher_runtime;

commit;
