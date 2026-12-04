import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {PGlite} from '@electric-sql/pglite';

const root = new URL('../../supabase/migrations/', import.meta.url);
const migrations = ["20261029183440_opsflow_staging_foundation.sql","20261029183829_opsflow_document_gateway.sql","20261030042828_opsflow_company_onboarding.sql","20261124080531_opsflow_central_organization_binding.sql","20261204000100_opsflow_bound_customer.sql"];
const id = n => '00000000-0000-4000-8000-' + String(n).padStart(12,'0');
const db = new PGlite();
try {
  await db.exec('create role anon; create role authenticated; create role service_role bypassrls;');
  const apply = async name => db.exec(await readFile(new URL(name,root),'utf8'));
  for (const migration of migrations.slice(0,-1)) await apply(migration);
  await db.query("insert into opsflow_profiles(id,myops_user_ref) values($1,$2)",[id(1),'a'.repeat(43)]);
  await db.query("insert into opsflow_companies(id,owner_profile_id,name) values($1,$2,'Existing workspace')",[id(2),id(1)]);
  await db.query("insert into opsflow_memberships(company_id,profile_id,role) values($1,$2,'admin')",[id(2),id(1)]);

  await apply(migrations.at(-1));
  const provision = (ref, session, hash, org) => db.query(
    'select opsflow_provision_bound_customer($1,$2,$3,$4,$5,$6) as workspace',
    [ref,id(session),hash,id(org),'Synthetic company','Synthetic owner'],
  ).then(result=>result.rows[0].workspace);
  await db.exec('set role service_role');
  await assert.rejects(provision('a'.repeat(43),3,'a'.repeat(64),4),/New identity required/);
  const first=await provision('b'.repeat(43),5,'b'.repeat(64),6);
  const retry=await provision('b'.repeat(43),7,'c'.repeat(64),6);
  assert.equal(first.organization_id,id(6));
  assert.equal(first.companyId,retry.companyId);
  await assert.rejects(provision('c'.repeat(43),8,'d'.repeat(64),6),/Workspace already assigned/);
  await assert.rejects(provision('b'.repeat(43),9,'e'.repeat(64),10),/New identity required/);
  await db.exec('reset role; set role authenticated');
  await assert.rejects(provision('d'.repeat(43),11,'f'.repeat(64),12),/permission denied/);
  await db.exec('reset role');
  await db.exec('drop function public.opsflow_provision_bound_customer(text,uuid,text,uuid,text,text)');
  const preserved=await db.query('select name from opsflow_companies where id=$1',[id(2)]);
  assert.equal(preserved.rows[0].name,'Existing workspace');
  assert.equal((await db.query('select count(*)::int as count from opsflow_companies')).rows[0].count,2);
  const reopened=await db.query('select opsflow_open_organization_session($1,$2,$3,$4) as workspace',['b'.repeat(43),id(13),'0'.repeat(64),id(6)]);
  assert.equal(reopened.rows[0].workspace.companyId,first.companyId);
  console.log('OpsFlow SQL upgrade, retry, conflict rejection and rollback PASS');
} finally {
  await db.close();
}
