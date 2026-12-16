begin;
-- OpsFlow-only additive migration. Apply only after Work 2 approves staging.
alter table public.opsflow_app_sessions add column staff_uat boolean not null default false;

-- Existing sessions retain their original behavior; capped staff sessions cannot
-- acquire elevated privileges even if a local membership changes afterwards.
create or replace function public.opsflow_session_context(p_token_hash text) returns jsonb
language sql stable security invoker set search_path=public,pg_temp as $$
 select jsonb_build_object('uid',p.id,'email','','displayName',p.display_name,
 'companyId',s.company_id,'companyName',c.name,'role',m.role,'session_id',s.id,'organization_id',s.organization_id)
 from public.opsflow_app_sessions s
 join public.opsflow_profiles p on p.id=s.profile_id
 join public.opsflow_memberships m on m.profile_id=s.profile_id and m.company_id=s.company_id and m.active
 join public.opsflow_companies c on c.id=s.company_id
 where s.token_hash=p_token_hash and s.revoked_at is null
 and s.last_activity_at > now()-interval '15 minutes' and s.absolute_expires_at > now()
 and (not s.staff_uat or (m.role='cashier' and c.owner_profile_id<>s.profile_id and s.organization_id is not null))
 and (s.organization_id is null or exists(select 1 from public.opsflow_organization_companies map
  where map.organization_id=s.organization_id and map.company_id=s.company_id and map.enabled))
$$;

create function public.opsflow_provision_bound_staff_uat(
 p_user_ref text,p_session_id uuid,p_token_hash text,p_organization_id uuid,
 p_display_name text,p_central_role text
) returns jsonb language plpgsql security invoker set search_path='' as $$
declare v_company uuid; v_owner uuid; v_profile uuid; ctx jsonb;
begin
 if p_central_role is distinct from 'staff'
    or p_user_ref is null or p_user_ref !~ '^[A-Za-z0-9_-]{43}$'
    or p_token_hash is null or p_token_hash !~ '^[a-f0-9]{64}$'
    or p_session_id is null or p_organization_id is null
    or p_display_name is null or length(btrim(p_display_name)) not between 1 and 100 then
  raise exception 'Staff provisioning denied' using errcode='42501';
 end if;
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('opsflow-org:'||p_organization_id::text,0));
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_user_ref,0));
 -- No automatic company creation or assignment of ownership. The mapped
 -- company must already have a legitimate active administrator/owner.
 select c.id,c.owner_profile_id into v_company,v_owner
 from public.opsflow_organization_companies map
 join public.opsflow_companies c on c.id=map.company_id
 join public.opsflow_memberships om on om.company_id=c.id and om.profile_id=c.owner_profile_id
 where map.organization_id=p_organization_id and map.enabled and om.active and om.role='admin'
 for update of map,c,om;
 if v_company is null then raise exception 'Approved workspace mapping required' using errcode='42501'; end if;
 select id into v_profile from public.opsflow_profiles where myops_user_ref=p_user_ref for update;
 if v_profile is null then
  insert into public.opsflow_profiles(myops_user_ref,display_name)
    values(p_user_ref,btrim(p_display_name)) returning id into v_profile;
 else
  perform 1 from public.opsflow_memberships where profile_id=v_profile for update;
  if v_profile=v_owner or exists(select 1 from public.opsflow_companies where owner_profile_id=v_profile)
    or exists(select 1 from public.opsflow_memberships where profile_id=v_profile
       and (company_id<>v_company or role<>'cashier' or not active)) then
   raise exception 'Staff privilege conflict' using errcode='42501';
  end if;
 end if;
 insert into public.opsflow_memberships(company_id,profile_id,role,active)
 values(v_company,v_profile,'cashier',true) on conflict(company_id,profile_id) do nothing;
 insert into public.opsflow_app_sessions(id,profile_id,company_id,organization_id,token_hash,verified_until,absolute_expires_at,staff_uat)
 values(p_session_id,v_profile,v_company,p_organization_id,p_token_hash,now()+interval '30 seconds',now()+interval '12 hours',true);
 ctx:=public.opsflow_session_context(p_token_hash);
 if ctx is null or ctx->>'role' is distinct from 'cashier' or ctx->>'organization_id' is distinct from p_organization_id::text then
  raise exception 'Staff session binding denied' using errcode='42501';
 end if;
 return ctx;
end $$;
revoke all on function public.opsflow_provision_bound_staff_uat(text,uuid,text,uuid,text,text) from public,anon,authenticated;
grant execute on function public.opsflow_provision_bound_staff_uat(text,uuid,text,uuid,text,text) to service_role;
commit;
