-- Disposable local PostgreSQL/Supabase clone ONLY, after applying app migrations.
-- Rollback every synthetic row. Never run against shared staging or production.
begin;
do $$
declare
 org uuid:=gen_random_uuid(); other_org uuid:=gen_random_uuid();
 company uuid:=gen_random_uuid(); owner_id uuid:=gen_random_uuid();
 staff_id uuid; sid uuid:=gen_random_uuid(); context jsonb;
 owner_ref text:=repeat('O',43); staff_ref text:=repeat('S',43);
 token text:=repeat('a',64);
begin
 insert into public.opsflow_profiles(id,myops_user_ref,display_name) values(owner_id,owner_ref,'Synthetic owner');
 insert into public.opsflow_companies(id,owner_profile_id,name) values(company,owner_id,'Synthetic company');
 insert into public.opsflow_memberships(company_id,profile_id,role) values(company,owner_id,'admin');
 begin
  perform public.opsflow_provision_bound_staff_uat(staff_ref,sid,token,org,'Synthetic staff','staff');
  raise exception 'FAIL: unmapped org succeeded';
 exception when insufficient_privilege then null; end;
 insert into public.opsflow_organization_companies(organization_id,company_id,enabled) values(org,company,true);
 begin
  perform public.opsflow_provision_bound_staff_uat(staff_ref,sid,token,org,'Synthetic staff','admin');
  raise exception 'FAIL: admin role accepted';
 exception when insufficient_privilege then null; end;
 begin
  perform public.opsflow_provision_bound_staff_uat(owner_ref,sid,token,org,'Synthetic owner','staff');
  raise exception 'FAIL: owner identity accepted as staff';
 exception when insufficient_privilege then null; end;
 context:=public.opsflow_provision_bound_staff_uat(staff_ref,sid,token,org,'Synthetic staff','staff');
 if context->>'role' is distinct from 'cashier' or context->>'companyId' is distinct from company::text then
  raise exception 'FAIL: staff mapping';
 end if;
 staff_id:=(context->>'uid')::uuid;
 if not exists(select 1 from public.opsflow_app_sessions where id=sid and staff_uat and absolute_expires_at=created_at+interval '12 hours') then
  raise exception 'FAIL: capped session not created';
 end if;
 begin
  perform public.opsflow_document_gateway(token,'commit','{"operations":[]}'::jsonb);
  raise exception 'FAIL: staff can commit';
 exception when invalid_parameter_value then null; end;
 begin
  perform public.opsflow_provision_bound_staff_uat(staff_ref,gen_random_uuid(),repeat('b',64),other_org,'Synthetic staff','staff');
  raise exception 'FAIL: unmapped foreign org accepted';
 exception when insufficient_privilege then null; end;
 update public.opsflow_memberships set role='manager' where profile_id=staff_id and company_id=company;
 if public.opsflow_session_context(token) is not null then raise exception 'FAIL: elevated staff session accepted'; end if;
 update public.opsflow_memberships set role='cashier' where profile_id=staff_id and company_id=company;
 update public.opsflow_organization_companies set enabled=false where organization_id=org;
 if public.opsflow_session_context(token) is not null then raise exception 'FAIL: disabled mapping accepted'; end if;
end $$;
rollback;
