"""Offline route tests; mocked signed transport and persistence, real validation."""
import sys
import os
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import app

ORG='11111111-1111-4111-8111-111111111111'
SESSION='22222222-2222-4222-8222-222222222222'
ENV={'VERCEL_ENV':'preview','VERCEL_GIT_COMMIT_REF':app.STAFF_UAT_BRANCH,
     'OPSFLOW_ORGANIZATION_BOUND':'true','OPSFLOW_UAT_STAFF_PROVISIONING':'true',
     'OPSFLOW_SUPABASE_URL':'https://'+app.STAGING_PROJECT_REF+'.supabase.co',
     'MYOPS_APP_ID':'opsflow','OPSFLOW_UAT_PROVISION_ORGANIZATION_ID':ORG}
def reply(**kwargs):
    return {'product':'opsflow','organization_id':ORG,'session_id':SESSION,
            'user_ref':'a'*43,'uat_workspace_role':'staff',
            'onboarding_profile':{'display_name':'Test Staff','company_name':'Test Company',
                                  'uat_workspace_provisioning':True},**kwargs}

class StaffUat(unittest.IsolatedAsyncioTestCase):
    async def redeem(self, returned=None, env=None, result=None):
        db=Mock(return_value=result)
        with patch.dict(os.environ,ENV if env is None else env,clear=True),              patch.object(app,'database',db), patch.object(app,'call_myops',return_value=reply() if returned is None else returned):
            try:
                response=await app.redeem(app.Ticket(ticket='b'*43))
            except HTTPException as error:
                response=error
        return response,db
    async def test_cashier_only(self):
        response,db=await self.redeem(result={'role':'cashier','organization_id':ORG})
        self.assertEqual(response['profile']['role'],'cashier')
        self.assertEqual(len(response['access_token']),64)
        self.assertEqual(db.call_count,1)
        self.assertEqual(db.call_args.args[0],'rpc/opsflow_provision_bound_staff_uat')
        self.assertEqual(db.call_args.args[1]['p_central_role'],'staff')
        self.assertNotIn('p_company_name',db.call_args.args[1])
    async def test_no_marker_no_legacy_admin(self):
        payload=reply(); payload.pop('uat_workspace_role')
        response,db=await self.redeem(returned=payload)
        self.assertEqual(response.status_code,403); db.assert_not_called()
    async def test_flag_without_branch_and_marker_fails_closed(self):
        payload=reply(); payload.pop('uat_workspace_role')
        response,db=await self.redeem(returned=payload,env={**ENV,'VERCEL_GIT_COMMIT_REF':''})
        self.assertEqual(response.status_code,403); db.assert_not_called()
    async def test_role_escalation_claim_rejected(self):
        for bad in ['admin','manager','cashier','owner',None]:
            payload=reply(); payload['uat_workspace_role']=bad
            response,db=await self.redeem(returned=payload)
            self.assertEqual(response.status_code,403); db.assert_not_called()
    async def test_missing_flag_wrong_env_and_scope(self):
        for key,bad in [('OPSFLOW_UAT_STAFF_PROVISIONING','false'),('OPSFLOW_SUPABASE_URL','https://wrong.supabase.co'),
                       ('VERCEL_GIT_COMMIT_REF','other'),('VERCEL_ENV','production'),('OPSFLOW_ORGANIZATION_BOUND','false'),
                       ('OPSFLOW_UAT_PROVISION_ORGANIZATION_ID',SESSION),('MYOPS_APP_ID','other')]:
            response,db=await self.redeem(env={**ENV,key:bad})
            self.assertEqual(response.status_code,403); db.assert_not_called()
    async def test_unauthorized_profile_rejected(self):
        payload=reply(); payload['onboarding_profile']['uat_workspace_provisioning']=False
        response,db=await self.redeem(returned=payload)
        self.assertEqual(response.status_code,403); db.assert_not_called()
    async def test_wrong_db_role_or_org_denies_token(self):
        for result in [None,{'role':'admin','organization_id':ORG},{'role':'manager','organization_id':ORG},
                       {'role':'cashier','organization_id':SESSION}]:
            response,db=await self.redeem(result=result)
            self.assertEqual(response.status_code,403); self.assertEqual(db.call_count,1)
    async def test_readiness_bound_probe(self):
        with patch.dict(os.environ,ENV,clear=True),patch.object(app,'call_myops',return_value={'entitled':False,'session_active':False}) as call:
            response=await app.sso_readiness()
        self.assertEqual(response['signed_transport'],'verified')
        self.assertEqual(call.call_args.args[1]['organization_id'],ORG)
    async def test_readiness_malformed_org_fails_closed(self):
        with patch.dict(os.environ,{**ENV,'OPSFLOW_UAT_PROVISION_ORGANIZATION_ID':''},clear=True),patch.object(app,'call_myops') as call:
            with self.assertRaises(HTTPException) as cm: await app.sso_readiness()
            self.assertEqual(cm.exception.status_code,503); call.assert_not_called()

if __name__=='__main__': unittest.main()
