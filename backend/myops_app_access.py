"""Signed server-to-server adapter for MYOPS app access."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
from contextvars import ContextVar
from http.cookiejar import CookieJar
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlencode
from urllib.request import Request, urlopen, build_opener, HTTPCookieProcessor, HTTPRedirectHandler

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

APP_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
USER_REF_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
MYOPS_PATHS = {"/api/app/redeem", "/api/app/entitlement", "/api/app/trial-quota"}
vercel_request_oidc = ContextVar('vercel_request_oidc', default='')


class MyopsAccessError(Exception):
    """An invalid, unavailable, or denied MYOPS access operation."""


def canonical_json(value: Any) -> str:
    """Match MYOPS's recursively sorted JSON serialization for signed bodies."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("Value cannot be signed") from error


def canonical_request(path: str, app_id: str, key_version: str, timestamp: str, nonce: str, body: dict[str, Any]) -> str:
    if path not in MYOPS_PATHS:
        raise ValueError("Unsupported MYOPS path")
    body_hash = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
    return "\n".join(("POST", path, app_id, key_version, timestamp, nonce, body_hash))


def is_launch_ticket(value: Any) -> bool:
    return isinstance(value, str) and TICKET_RE.fullmatch(value) is not None


def _load_signing_config() -> tuple[str, str, str, Ed25519PrivateKey]:
    origin = os.getenv("MYOPS_APP_API_ORIGIN", "").strip()
    app_id = os.getenv("MYOPS_APP_ID", "opsflow").strip()
    key_version = os.getenv("MYOPS_KEY_VERSION", "current").strip()
    private_pem = os.getenv(f"MYOPS_APP_PRIVATE_KEY_{key_version.upper()}") or os.getenv("MYOPS_APP_PRIVATE_KEY", "")
    if key_version == "staging-extra":
        if (
            os.getenv("VERCEL_ENV") != "preview"
            or os.getenv("OPSFLOW_ORGANIZATION_BOUND") != "true"
            or app_id != "opsflow"
            or origin.rstrip("/") != os.getenv("OPSFLOW_STAGING_EXTRA_CENTRAL_ORIGIN", "").rstrip("/")
            or not re.fullmatch(r"https://[a-z0-9-]+\.vercel\.app/?", origin)
        ):
            raise MyopsAccessError("MYOPS app access is not configured")
        private_pem = os.getenv("MYOPS_APP_PRIVATE_KEY_STAGING_EXTRA", "")
    parsed = urlsplit(origin)
    if os.getenv('VERCEL_ENV') == 'production' and (
        origin.rstrip('/') != 'https://www.myops.com.my'
        or os.getenv('MYOPS_STAGING_SHARE_TOKEN')
    ):
        raise MyopsAccessError('Production must use the live MYOPS authority without staging transport')
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or not APP_ID_RE.fullmatch(app_id)
        or key_version not in {"current", "next", "staging-extra"}
        or not private_pem
    ):
        raise MyopsAccessError("MYOPS app access is not configured")
    try:
        pem = private_pem
        if os.getenv("VERCEL_ENV") == "preview":
            pem = pem.strip()
            if len(pem) > 1 and pem[0] in ('"', "'") and pem[-1] == pem[0]:
                pem = pem[1:-1].strip()
            pem = pem.replace("\\r\\n", "\n")
        private_key = serialization.load_pem_private_key(pem.replace("\\n", "\n").encode(), password=None)
    except (TypeError, ValueError) as error:
        raise MyopsAccessError("MYOPS signing key is invalid") from error
    if not isinstance(private_key, Ed25519PrivateKey):
        raise MyopsAccessError("MYOPS signing key must be Ed25519")
    return f"{parsed.scheme}://{parsed.netloc}", app_id, key_version, private_key


def signed_headers(path: str, body: dict[str, Any], *, now_ms: int | None = None) -> dict[str, str]:
    _, app_id, key_version, private_key = _load_signing_config()
    timestamp = str(now_ms if now_ms is not None else int(time.time() * 1000))
    nonce = base64.urlsafe_b64encode(secrets.token_bytes(24)).decode().rstrip("=")
    message = canonical_request(path, app_id, key_version, timestamp, nonce, body).encode("utf-8")
    signature = base64.urlsafe_b64encode(private_key.sign(message)).decode().rstrip("=")
    return {
        "Content-Type": "application/json",
        "X-Myops-App-Id": app_id,
        "X-Myops-Key-Version": key_version,
        "X-Myops-Timestamp": timestamp,
        "X-Myops-Nonce": nonce,
        "X-Myops-Signature": signature,
    }


class SameOriginRedirect(HTTPRedirectHandler):
    def __init__(self, origin):
        super().__init__()
        self.origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if f"{parsed.scheme}://{parsed.netloc}" != self.origin:
            raise MyopsAccessError("MYOPS transport redirect rejected")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def preview_opener(origin):
    token = os.getenv("MYOPS_STAGING_SHARE_TOKEN", "").strip()
    if not token:
        return urlopen
    parsed = urlsplit(origin)
    if os.getenv("VERCEL_ENV") != "preview" or parsed.scheme != "https" or not parsed.hostname.endswith(".vercel.app"):
        raise MyopsAccessError("Staging transport is restricted to Vercel previews")
    client = build_opener(HTTPCookieProcessor(CookieJar()), SameOriginRedirect(origin))
    # Only the Vercel layer receives this temporary token. App requests still require signatures.
    with client.open(Request(origin + "/?" + urlencode({"_vercel_share": token})), timeout=20):
        pass
    return client.open


def call_myops(path: str, body: dict[str, Any], *, opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    preview = os.getenv('VERCEL_ENV') == 'preview'
    diagnostic_path = path if path in ('/api/app/redeem', '/api/app/entitlement') else 'other'
    try:
        origin, _, _, _ = _load_signing_config()
        headers = signed_headers(path, body)
    except MyopsAccessError as error:
        if preview:
            reason = {
                "MYOPS app access is not configured": "missing_or_invalid_settings",
                "MYOPS signing key is invalid": "invalid_pem",
                "MYOPS signing key must be Ed25519": "wrong_key_type",
            }.get(str(error), "other")
            slot = os.getenv("MYOPS_KEY_VERSION", "current").strip()
            if slot not in {"current", "next", "staging-extra"}:
                slot = "invalid"
            variable = f"MYOPS_APP_PRIVATE_KEY_{slot.upper().replace('-', '_')}"
            source = "slot" if slot != "invalid" and os.getenv(variable) else "fallback"
            logging.getLogger(__name__).warning(
                "opsflow_myops_transport %s signing_configuration %s slot=%s source=%s",
                diagnostic_path, reason, slot, source,
            )
        raise
    oidc = vercel_request_oidc.get()
    automation_secret = (
        os.getenv('MYOPS_CENTRAL_PREVIEW_BYPASS_SECRET')
        if os.getenv('VERCEL_ENV') == 'preview'
        and origin == 'https://southerndotcom-website-git-fix-stagi-3dae88-mohd-syaiful-nizam1.vercel.app'
        else None
    )
    if automation_secret:
        headers['x-vercel-protection-bypass'] = automation_secret
    elif oidc:
        # The platform validates this short-lived identity against the target's
        # Trusted Sources. App-level Ed25519 authentication remains mandatory.
        if os.getenv('VERCEL_ENV') != 'preview' or not urlsplit(origin).hostname.endswith('.vercel.app'):
            raise MyopsAccessError('OIDC transport is restricted to Vercel previews')
        headers['x-vercel-trusted-oidc-idp-token'] = oidc
    request = Request(
        f"{origin}{path}",
        data=json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        send = opener or (build_opener(SameOriginRedirect(origin)).open if automation_secret or oidc else preview_opener(origin))
        with send(request, timeout=20 if os.getenv('VERCEL_ENV') == 'preview' else 8) as response:
            payload = json.loads(response.read())
            if not isinstance(payload, dict):
                raise MyopsAccessError("MYOPS returned an invalid response")
            return payload
    except HTTPError as error:
        if preview:
            logging.getLogger(__name__).warning('opsflow_myops_transport %s upstream_http %d', diagnostic_path, error.code)
        try:
            payload = json.loads(error.read())
        except (ValueError, OSError):
            payload = {}
        if error.code in (401, 403):
            return payload if isinstance(payload, dict) else {"entitled": False, "session_active": False}
        raise MyopsAccessError("MYOPS access could not be verified") from error
    except (URLError, TimeoutError, OSError, ValueError) as error:
        if preview:
            logging.getLogger(__name__).warning('opsflow_myops_transport %s upstream_transport', diagnostic_path)
        raise MyopsAccessError("MYOPS access could not be verified") from error


def validate_redeem_response(payload: Any, *, organization_bound: bool = False) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise MyopsAccessError("MYOPS returned an invalid launch response")
    session_id = payload.get("session_id")
    user_ref = payload.get("user_ref")
    if (
        payload.get("product") != "opsflow"
        or not isinstance(session_id, str)
        or not UUID_RE.fullmatch(session_id)
        or not isinstance(user_ref, str)
        or not USER_REF_RE.fullmatch(user_ref)
    ):
        raise MyopsAccessError("MYOPS launch is not authorized for OpsFlow")
    result = {"session_id": session_id, "user_ref": user_ref, "product": "opsflow"}
    if organization_bound:
        organization_id = payload.get("organization_id")
        if not isinstance(organization_id, str) or not UUID_RE.fullmatch(organization_id):
            raise MyopsAccessError("MYOPS organization is required")
        result["organization_id"] = organization_id.lower()
    return result


def consume_trial_quota(session_id: str, feature: str, operation_id: str, *, send=None) -> dict[str, Any]:
    """Trial-only server call. Session id comes from the stored local session.

    The caller must enforce its tenant and reuse a server-owned operation UUID.
    Never apply this to paid access or activate trials before write integration.
    """
    if os.getenv('VERCEL_ENV') != 'preview':
        raise MyopsAccessError('Trial quota integration is staging-only')
    if not isinstance(session_id, str) or not UUID_RE.fullmatch(session_id):
        raise MyopsAccessError('Verified app session required')
    if feature not in {'transactions', 'workflows'} or not isinstance(operation_id, str) or not UUID_RE.fullmatch(operation_id):
        raise MyopsAccessError('Invalid trial operation')
    reply = (send or call_myops)('/api/app/trial-quota', {
        'session_id': session_id, 'product': 'opsflow', 'feature': feature, 'operation_id': operation_id})
    if not isinstance(reply, dict) or reply.get('allowed') is not True:
        raise MyopsAccessError('Trial operation is not authorized')
    used, limit = reply.get('used'), reply.get('limit')
    expected_limit = 30 if feature == 'transactions' else 2
    if type(used) is not int or not 1 <= used <= expected_limit or type(limit) is not int or limit != expected_limit or type(reply.get('replayed')) is not bool:
        raise MyopsAccessError('Invalid trial quota response')
    return {'allowed': True, 'used': used, 'limit': limit, 'replayed': reply['replayed']}
