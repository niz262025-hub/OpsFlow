begin;

-- Server-only provisioning from an authorized Central customer grant.
create function public.opsflow_provision_bound_customer(
  p_user_ref text, p_session_id uuid, p_token_hash text, p_organization_id uuid,
  p_company_name text, p_display_name text
) returns jsonb
language plpgsql security invoker set search_path = '' as $$
declare
  ctx jsonb;
  new_company uuid;
begin
  if p_user_ref is null or p_user_ref !~ '^[A-Za-z0-9_-]{43}$'
    or p_token_hash is null or p_token_hash !~ '^[a-f0-9]{64}$'
    or p_session_id is null or p_organization_id is null then
    raise exception 'Invalid bound provisioning input' using errcode = '22023';
  end if;

  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('opsflow-org:' || p_organization_id::text,0));
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_user_ref,0));
  if exists (select 1 from public.opsflow_organization_companies where organization_id=p_organization_id) then
    ctx := public.opsflow_open_organization_session(p_user_ref,p_session_id,p_token_hash,p_organization_id);
    if ctx is not null and ctx->>'organization_id'=p_organization_id::text then return ctx; end if;
    raise exception 'Workspace already assigned' using errcode = '42501';
  end if;

  ctx := public.opsflow_onboarding('prepare',p_token_hash,p_user_ref,p_session_id);
  if ctx is null or ctx->>'onboarding_required' is distinct from 'true' then
    raise exception 'New identity required' using errcode = '42501';
  end if;
  ctx := public.opsflow_onboarding('complete',p_token_hash,
    p_company_name => p_company_name, p_display_name => p_display_name);
  new_company := (ctx->>'companyId')::uuid;
  if new_company is null then
    raise exception 'Workspace provisioning failed' using errcode = '42501';
  end if;

  insert into public.opsflow_organization_companies(organization_id,company_id,enabled)
    values (p_organization_id,new_company,true);
  update public.opsflow_app_sessions set organization_id=p_organization_id
    where id=p_session_id and company_id=new_company and token_hash=p_token_hash;
  if not found then raise exception 'Session binding failed' using errcode = '42501'; end if;

  ctx := public.opsflow_session_context(p_token_hash);
  if ctx is null or ctx->>'organization_id' is distinct from p_organization_id::text then
    raise exception 'Session binding failed' using errcode = '42501';
  end if;
  return ctx;
end;
$$;

revoke all on function public.opsflow_provision_bound_customer(text,uuid,text,uuid,text,text) from public,anon,authenticated;
grant execute on function public.opsflow_provision_bound_customer(text,uuid,text,uuid,text,text) to service_role;

commit;
