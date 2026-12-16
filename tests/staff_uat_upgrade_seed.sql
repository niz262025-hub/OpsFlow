-- Synthetic local fixture; runs before staff migration.
set role service_role;
do $$
declare a jsonb; b jsonb;
begin
 a:=public.opsflow_provision_bound_customer(repeat('A',43),'00000000-0000-4000-8000-000000000003',repeat('1',64),'00000000-0000-4000-8000-000000000001','Synthetic company A','Synthetic owner A');
 b:=public.opsflow_provision_bound_customer(repeat('B',43),'00000000-0000-4000-8000-000000000004',repeat('2',64),'00000000-0000-4000-8000-000000000002','Synthetic company B','Synthetic owner B');
 if a->>'role' is distinct from 'admin' or b->>'role' is distinct from 'admin' or a->>'companyId'=b->>'companyId' then raise exception 'invalid synthetic owner seed'; end if;
 insert into public.opsflow_documents(company_id,collection,id,data) values
 ((a->>'companyId')::uuid,'products','local-a','{"synthetic":"A"}'),
 ((b->>'companyId')::uuid,'products','local-b','{"synthetic":"B"}');
end $$;
reset role;
