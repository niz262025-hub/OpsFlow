-- Only disposable native cluster; fixed synthetic IDs and token hashes.
begin;
do $$
begin
 if has_function_privilege('anon','public.opsflow_provision_bound_staff_uat(text,uuid,text,uuid,text,text)','EXECUTE')
  or has_function_privilege('authenticated','public.opsflow_provision_bound_staff_uat(text,uuid,text,uuid,text,text)','EXECUTE')
  or not has_function_privilege('service_role','public.opsflow_provision_bound_staff_uat(text,uuid,text,uuid,text,text)','EXECUTE') then raise exception 'invalid execute grants'; end if;
 if exists(select 1 from pg_proc where oid='public.opsflow_provision_bound_staff_uat(text,uuid,text,uuid,text,text)'::regprocedure and prosecdef) then raise exception 'must remain SECURITY INVOKER'; end if;
end $$;
set local role service_role;
do $$
declare a uuid; b uuid; staff jsonb; retry jsonb; own jsonb; foreign_doc jsonb;
 org_a uuid:='00000000-0000-4000-8000-000000000001';
 org_b uuid:='00000000-0000-4000-8000-000000000002';
begin
 select company_id into a from public.opsflow_organization_companies where organization_id=org_a;
 select company_id into b from public.opsflow_organization_companies where organization_id=org_b;
 staff:=public.opsflow_provision_bound_staff_uat(repeat('S',43),'00000000-0000-4000-8000-000000000005',repeat('5',64),org_a,'Synthetic staff','staff');
 retry:=public.opsflow_provision_bound_staff_uat(repeat('S',43),'00000000-0000-4000-8000-000000000006',repeat('6',64),org_a,'Synthetic staff','staff');
 if staff->>'role' is distinct from 'cashier' or staff->>'companyId' is distinct from a::text or retry->>'uid' is distinct from staff->>'uid' then raise exception 'staff mapping/relaunch failed'; end if;
 if (select count(*) from public.opsflow_companies)<>2 then raise exception 'staff created workspace'; end if;
 own:=public.opsflow_document_gateway(repeat('5',64),'get',jsonb_build_object('companyId',a,'collection','products','id','local-a'));
 if own->'data'->>'synthetic' is distinct from 'A' then raise exception 'own read denied'; end if;
 foreign_doc:=public.opsflow_document_gateway(repeat('5',64),'get','{"collection":"products","id":"local-b"}');
 if foreign_doc is not null then raise exception 'foreign data leaked'; end if;
 begin
  perform public.opsflow_document_gateway(repeat('5',64),'get',jsonb_build_object('companyId',b,'collection','products','id','local-b'));
  raise exception 'cross-company read accepted';
 exception when invalid_parameter_value then null; end;
 begin
  perform public.opsflow_document_gateway(repeat('5',64),'commit',jsonb_build_object('companyId',a,'operations',jsonb_build_array()));
  raise exception 'staff write accepted';
 exception when invalid_parameter_value then null; end;
 begin
  perform public.opsflow_provision_bound_staff_uat(repeat('S',43),gen_random_uuid(),repeat('9',64),org_b,'Synthetic staff','staff');
  raise exception 'foreign mapped company accepted';
 exception when insufficient_privilege then null; end;
 begin
  perform public.opsflow_provision_bound_staff_uat(repeat('A',43),gen_random_uuid(),repeat('9',64),org_a,'Synthetic owner','staff');
  raise exception 'owner conflict accepted';
 exception when insufficient_privilege then null; end;
 update public.opsflow_memberships set active=false where profile_id=(staff->>'uid')::uuid and company_id=a;
 if public.opsflow_session_context(repeat('5',64)) is not null then raise exception 'inactive staff retained access'; end if;
 begin
  perform public.opsflow_provision_bound_staff_uat(repeat('S',43),gen_random_uuid(),repeat('9',64),org_a,'Synthetic staff','staff');
  raise exception 'inactive membership reactivated';
 exception when insufficient_privilege then null; end;
end $$;
rollback;
