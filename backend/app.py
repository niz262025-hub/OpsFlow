"""OpsFlow Vercel API. MYOPS is the only authentication authority."""
import hashlib
import json
import logging
import os
import re
import secrets
from uuid import UUID
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from fastapi import FastAPI, HTTPException, Depends, Request as ApiRequest
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from myops_app_access import call_myops, validate_redeem_response, is_launch_ticket, MyopsAccessError, vercel_request_oidc

app = FastAPI(title='OpsFlow API')
bearer = HTTPBearer()


@app.middleware('http')
async def request_security_context(request: ApiRequest, call_next):
    # ContextVar keeps concurrent users' platform identities separate and is
    # propagated by run_in_threadpool. Never log or persist the platform token.
    token = vercel_request_oidc.set(request.headers.get('x-vercel-oidc-token', '')
        if os.getenv('VERCEL_ENV') == 'preview' else '')
    try:
        response = await call_next(request)
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response
    finally:
        vercel_request_oidc.reset(token)


STAGING_PROJECT_REF = 'ojamkplflqafedmxbdxb'
STAFF_UAT_BRANCH = 'uat/opsflow-staging-extra-signing'


def scoped_staff_uat():
    return (os.getenv('VERCEL_ENV') == 'preview'
        and os.getenv('VERCEL_GIT_COMMIT_REF') == STAFF_UAT_BRANCH
        and os.getenv('OPSFLOW_ORGANIZATION_BOUND') == 'true'
        and os.getenv('OPSFLOW_UAT_STAFF_PROVISIONING') == 'true'
        and os.getenv('OPSFLOW_SUPABASE_URL', '').rstrip('/') == 'https://' + STAGING_PROJECT_REF + '.supabase.co'
        and os.getenv('MYOPS_APP_ID') == 'opsflow')


def staff_uat_admitted(reply, bound_org):
    profile = reply.get('onboarding_profile')
    return (scoped_staff_uat() and bool(bound_org)
        and bound_org == os.getenv('OPSFLOW_UAT_PROVISION_ORGANIZATION_ID')
        and reply.get('uat_workspace_role') == 'staff'
        and isinstance(profile, dict)
        and profile.get('uat_workspace_provisioning') is True
        and central_profile(reply) is not None)


def database_config():
    origin = os.getenv('OPSFLOW_SUPABASE_URL', '').rstrip('/')
    key = os.getenv('OPSFLOW_SUPABASE_SECRET_KEY') or os.getenv('OPSFLOW_SUPABASE_SERVICE_ROLE_KEY', '')
    production = os.getenv('VERCEL_ENV') == 'production'
    project_ref = os.getenv('OPSFLOW_SUPABASE_PROJECT_REF', '' if production else STAGING_PROJECT_REF)
    parsed = urlsplit(origin)
    if (not re.fullmatch('[a-z]{20}', project_ref)
        or (production and project_ref == STAGING_PROJECT_REF)
        or (not production and project_ref != STAGING_PROJECT_REF)
        or parsed.scheme != 'https' or parsed.netloc != project_ref + '.supabase.co'
        or parsed.path or parsed.query or parsed.fragment or not key):
        raise HTTPException(503, 'OpsFlow database is not configured for this environment')
    return origin, key


def database(path, body=None, method=None):
    origin, key = database_config()
    headers = {'apikey': key, 'Content-Type': 'application/json', 'Prefer': 'return=representation'}
    if not key.startswith('sb_secret_'):
        headers['Authorization'] = 'Bearer ' + key
    request = Request(origin + '/rest/v1/' + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method or ('POST' if body is not None else 'GET'),
        headers=headers)
    try:
        with urlopen(request, timeout=15) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except HTTPError as error:
        logging.getLogger('opsflow').warning('opsflow_database_http_error status=%s', error.code)
        if error.code == 400 and path == 'rpc/opsflow_trial_document_gateway':
            try:
                failure = json.loads(error.read())
            except (ValueError, OSError):
                failure = {}
            if failure.get('code') == 'P0001' and failure.get('message') == 'Trial usage limit reached':
                raise HTTPException(403, 'Trial limit reached: maximum 30 transaction records and 2 purchase-order workflows. Upgrade your plan in MYOPS to continue.') from None
        # Never return upstream bodies, database details or service credentials.
        if error.code == 400:
            raise HTTPException(409, 'Operation rejected; refresh and retry') from None
        raise HTTPException(503, 'OpsFlow data service is unavailable') from None
    except (URLError, TimeoutError):
        raise HTTPException(503, 'OpsFlow data service is unavailable') from None


def token_hash(credentials: HTTPAuthorizationCredentials = Depends(bearer)):
    token = credentials.credentials
    if len(token) != 64 or any(c not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_' for c in token):
        raise HTTPException(401, 'MYOPS session required')
    return hashlib.sha256(token.encode()).hexdigest()


def session_context(digest):
    result = database('rpc/opsflow_session_context', {'p_token_hash': digest})
    if not result:
        raise HTTPException(401, 'MYOPS session expired')
    return result


def access_context(digest):
    context = database('rpc/opsflow_session_context', {'p_token_hash': digest})
    if not context:
        context = database('rpc/opsflow_onboarding', {'p_action': 'context', 'p_token_hash': digest})
    if not context:
        raise HTTPException(401, 'MYOPS session expired')
    return context


def close_access(digest):
    database('rpc/opsflow_close_session', {'p_token_hash': digest})
    database('rpc/opsflow_onboarding', {'p_action': 'close', 'p_token_hash': digest})


def organization_bound():
    return os.getenv('VERCEL_ENV') in ('preview', 'production') and os.getenv('OPSFLOW_ORGANIZATION_BOUND') == 'true'


def central_organization(context):
    if not organization_bound():
        return {}
    try:
        org = str(UUID(context['organization_id']))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(403, 'Organization session required') from None
    return {'organization_id': org}


def check_central_organization(reply, context):
    if organization_bound() and reply.get('organization_id') != central_organization(context)['organization_id']:
        raise HTTPException(403, 'Organization access denied')


class Ticket(BaseModel):
    ticket: str = Field(max_length=43)


class Refresh(BaseModel):
    activity: bool = False


class CompanyOnboarding(BaseModel):
    model_config = {'extra': 'forbid'}


def central_profile(reply):
    profile = reply.get('onboarding_profile')
    if not isinstance(profile, dict):
        return None
    name, company = profile.get('display_name'), profile.get('company_name')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        return None
    if not isinstance(company, str) or not 1 <= len(company.strip()) <= 200:
        return None
    return {'p_display_name': name.strip(), 'p_company_name': company.strip()}


class DocumentRequest(BaseModel):
    action: str
    payload: dict = Field(default_factory=dict)


@app.get('/api/health')
def health():
    return {'service': 'opsflow', 'authentication': 'MYOPS', 'store': 'Supabase'}


@app.get('/api/ready')
def readiness():
    # Zero-row query checks server credentials without returning profile data.
    database('opsflow_profiles?select=id&limit=0')
    return {'ready': True, 'database': 'reachable'}


@app.get('/api/sso-ready')
async def sso_readiness():
    if os.getenv('VERCEL_ENV') != 'preview':
        raise HTTPException(404, 'Not found')
    probe = {'session_id': '00000000-0000-4000-8000-000000000001',
             'product': 'opsflow', 'activity': False, 'sensitive': False}
    if organization_bound():
        try:
            probe['organization_id'] = str(UUID(os.getenv('OPSFLOW_UAT_PROVISION_ORGANIZATION_ID', '')))
        except ValueError:
            raise HTTPException(503, 'Bound probe configuration unavailable') from None
    try:
        result = await run_in_threadpool(call_myops, '/api/app/entitlement', probe)
    except MyopsAccessError as error:
        # Preview-only readiness diagnostics: expose a bounded category, never URLs,
        # credentials, signed payloads or raw exception messages.
        cause = error.__cause__
        if isinstance(cause, HTTPError):
            reason = f'upstream_http_{cause.code}'
        elif isinstance(cause, TimeoutError) or (isinstance(cause, URLError) and isinstance(cause.reason, TimeoutError)):
            reason = 'timeout'
        elif str(error) in {'MYOPS app access is not configured', 'MYOPS signing key is invalid', 'MYOPS signing key must be Ed25519'}:
            reason = 'configuration'
        else:
            reason = 'transport_unavailable'
        raise HTTPException(503, 'MYOPS signed transport is unavailable', headers={'X-MYOPS-Readiness-Reason': reason}) from None
    if result.get('entitled') is False and result.get('session_active') is False and 'error' not in result:
        return {'ready': True, 'signed_transport': 'verified', 'unknown_session': 'denied'}
    raise HTTPException(503, 'MYOPS signed transport could not be verified')


@app.post('/api/app-access/redeem')
async def redeem(body: Ticket):
    if not is_launch_ticket(body.ticket):
        raise HTTPException(400, 'Invalid MYOPS launch ticket')
    try:
        reply = await run_in_threadpool(call_myops, '/api/app/redeem', {'ticket': body.ticket})
        redeemed = validate_redeem_response(reply, organization_bound=organization_bound())
    except MyopsAccessError:
        raise HTTPException(403, 'MYOPS launch could not be verified') from None
    bound_org = redeemed.get('organization_id')
    token = secrets.token_urlsafe(48)
    digest = hashlib.sha256(token.encode()).hexdigest()
    # The isolated staff preview must never enter legacy owner/admin onboarding,
    # even when the broker returns no marker or a different organization.
    if ((os.getenv('VERCEL_ENV') == 'preview' and os.getenv('VERCEL_GIT_COMMIT_REF') == STAFF_UAT_BRANCH)
            or os.getenv('OPSFLOW_UAT_STAFF_PROVISIONING') == 'true'
            or 'uat_workspace_role' in reply):
        if not staff_uat_admitted(reply, bound_org):
            raise HTTPException(403, 'Staff workspace authorization required')
        context = await run_in_threadpool(database, 'rpc/opsflow_provision_bound_staff_uat', {
            'p_user_ref': redeemed['user_ref'], 'p_session_id': redeemed['session_id'],
            'p_token_hash': digest, 'p_organization_id': bound_org,
            'p_display_name': central_profile(reply)['p_display_name'], 'p_central_role': 'staff'})
        if not context or context.get('organization_id') != bound_org or context.get('role') != 'cashier':
            raise HTTPException(403, 'Staff workspace authorization required')
        return {'access_token': token, 'profile': context, 'onboarding_required': False}
    # Identity is derived only from the verified central ticket, never client email.
    context = await run_in_threadpool(database, 'rpc/opsflow_open_organization_session' if bound_org else 'rpc/opsflow_open_session', {
        'p_user_ref': redeemed['user_ref'], 'p_session_id': redeemed['session_id'], 'p_token_hash': digest, **({'p_organization_id': bound_org} if bound_org else {})})
    if bound_org and context and context.get('organization_id') != bound_org:
        raise HTTPException(403, 'Organization workspace mapping required')
    if not context:
        if bound_org:
            labels = central_profile(reply)
            profile = reply.get('onboarding_profile')
            production_authorized = (os.getenv('VERCEL_ENV') == 'production'
                and isinstance(profile, dict) and profile.get('workspace_provisioning') is True)
            if not production_authorized or not labels:
                raise HTTPException(403, 'Organization workspace mapping required')
            context = await run_in_threadpool(database, 'rpc/opsflow_provision_bound_customer', {
                'p_user_ref': redeemed['user_ref'], 'p_session_id': redeemed['session_id'],
                'p_token_hash': digest, 'p_organization_id': bound_org, **labels})
            if not context or context.get('organization_id') != bound_org:
                raise HTTPException(403, 'Organization workspace mapping required')
            return {'access_token': token, 'profile': context, 'onboarding_required': False}
        pending = await run_in_threadpool(database, 'rpc/opsflow_onboarding', {
            'p_action': 'prepare', 'p_token_hash': digest,
            'p_user_ref': redeemed['user_ref'], 'p_session_id': redeemed['session_id']})
        if not pending:
            raise HTTPException(403, 'OpsFlow membership requires administrator assistance')
        labels = central_profile(reply)
        if labels:
            profile = await run_in_threadpool(database, 'rpc/opsflow_onboarding', {
                'p_action': 'complete', 'p_token_hash': digest, **labels})
            if not profile:
                raise HTTPException(401, 'Reopen OpsFlow from MYOPS')
            return {'access_token': token, 'profile': profile, 'onboarding_required': False}
        return {'access_token': token, 'profile': None, 'onboarding_required': True}
    return {'access_token': token, 'profile': context, 'onboarding_required': False}


@app.post('/api/app-access/refresh')
async def refresh(body: Refresh, digest: str = Depends(token_hash)):
    context = await run_in_threadpool(access_context, digest)
    try:
        reply = await run_in_threadpool(call_myops, '/api/app/entitlement', {
            'session_id': context['session_id'], 'product': 'opsflow',
            'activity': body.activity, 'sensitive': False, **central_organization(context)})
    except MyopsAccessError:
        raise HTTPException(503, 'MYOPS access could not be verified') from None
    check_central_organization(reply, context)
    if reply.get('entitled') is not True or reply.get('session_active') is not True:
        await run_in_threadpool(close_access, digest)
        raise HTTPException(403, 'MYOPS access is no longer active')
    if context.get('onboarding_required'):
        result = await run_in_threadpool(database, 'rpc/opsflow_onboarding', {
            'p_action': 'touch', 'p_token_hash': digest, 'p_activity': body.activity})
    else:
        result = await run_in_threadpool(database, 'rpc/opsflow_touch_session', {'p_token_hash': digest, 'p_activity': body.activity})
    if not result:
        raise HTTPException(401, 'MYOPS session expired')
    return {'entitled': True}


@app.get('/api/auth/me')
async def me(digest: str = Depends(token_hash)):
    return await run_in_threadpool(access_context, digest)


@app.post('/api/auth/logout')
async def logout(digest: str = Depends(token_hash)):
    await run_in_threadpool(close_access, digest)
    return {'logged_out': True}


@app.post('/api/onboarding/company')
async def complete_onboarding(body: CompanyOnboarding, digest: str = Depends(token_hash)):
    # A pending token cannot access data. Recheck central entitlement before provisioning.
    context = await run_in_threadpool(access_context, digest)
    try:
        reply = await run_in_threadpool(call_myops, '/api/app/entitlement', {
            'session_id': context['session_id'], 'product': 'opsflow',
            'activity': True, 'sensitive': True, **central_organization(context)})
    except MyopsAccessError:
        raise HTTPException(503, 'MYOPS access could not be verified') from None
    check_central_organization(reply, context)
    if reply.get('entitled') is not True or reply.get('session_active') is not True:
        await run_in_threadpool(close_access, digest)
        raise HTTPException(403, 'MYOPS access is no longer active')
    labels = central_profile(reply)
    if not labels:
        raise HTTPException(409, 'Lengkapkan nama dan syarikat di akaun MYOPS dahulu.')
    profile = await run_in_threadpool(database, 'rpc/opsflow_onboarding', {
        'p_action': 'complete', 'p_token_hash': digest, **labels})
    if not profile:
        raise HTTPException(401, 'Onboarding session expired; reopen OpsFlow from MYOPS')
    return profile


@app.post('/api/data')
async def data(body: DocumentRequest, digest: str = Depends(token_hash)):
    if body.action not in ('get', 'list', 'commit'):
        raise HTTPException(400, 'Unsupported operation')
    if body.action == 'commit':
        context = await run_in_threadpool(session_context, digest)
        try:
            access = await run_in_threadpool(call_myops, '/api/app/entitlement', {
                'session_id': context['session_id'], 'product': 'opsflow', 'activity': True, 'sensitive': True, **central_organization(context)})
            check_central_organization(access, context)
            if access.get('entitled') is not True or access.get('session_active') is not True:
                raise HTTPException(403, 'MYOPS access is no longer active')
            # Require an explicit central mode; never infer paid access from absence.
            if access.get('access_mode') == 'trial':
                if os.getenv('VERCEL_ENV') not in ('preview', 'production') or os.getenv('OPSFLOW_TRIAL_ENFORCEMENT') != 'true':
                    raise HTTPException(403, 'Trial writes are not enabled for this environment')
                trial = access.get('trial')
                try:
                    if not isinstance(trial, dict) or trial.get('policy_version') != 1:
                        raise ValueError('Missing verified trial policy')
                    trial_id = str(UUID(trial['id']))
                    request_id = str(UUID(body.payload['request_id']))
                    expires = datetime.fromisoformat(trial['expires_at'].replace('Z','+00:00'))
                    if expires.tzinfo is None or expires <= datetime.now(timezone.utc):
                        raise ValueError('Expired trial')
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise HTTPException(403, 'Verified active trial and operation required') from None
                return await run_in_threadpool(database, 'rpc/opsflow_trial_document_gateway', {
                    'p_token_hash': digest, 'p_trial_id': trial_id, 'p_expires_at': trial['expires_at'],
                    'p_request_id': request_id,
                    'p_payload': {key: value for key, value in body.payload.items() if key != 'request_id'}})
            elif access.get('access_mode') != 'paid':
                raise HTTPException(503, 'Central access mode is unavailable')
        except MyopsAccessError:
            raise HTTPException(503, 'MYOPS access could not be verified') from None
    return await run_in_threadpool(database, 'rpc/opsflow_document_gateway', {
        'p_token_hash': digest, 'p_action': body.action, 'p_payload': body.payload})


@app.post('/api/auth/login')
@app.post('/api/auth/register')
@app.post('/api/payments/success')
def central_only():
    raise HTTPException(410, 'Login and subscriptions are managed by MYOPS')
