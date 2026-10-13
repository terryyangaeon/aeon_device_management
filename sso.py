"""Microsoft Entra ID single sign-on (OpenID Connect, authorization code + PKCE).

Only accounts that already exist (and are active, SSO-type) in Account
Management can sign in this way — roles and site grants stay managed there.

Env vars: SSO_TENANT_ID, SSO_CLIENT_ID, SSO_CLIENT_SECRET
          SSO_REDIRECT_URI (optional, default <this host>/api/auth/sso/callback)

Inside OneView's iframe Microsoft's login page can't be framed, so the login
page opens a popup; the popup hands a one-time code back to the iframe, which
redeems it so the session cookie is set in the iframe's own (partitioned) jar.
"""
import base64
import json
import os
import secrets
import time

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import db as dbmod

query = dbmod.query

TENANT = os.environ.get("SSO_TENANT_ID", "")
CLIENT_ID = os.environ.get("SSO_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("SSO_CLIENT_SECRET", "")

STATE_TTL_SEC = 10 * 60
HANDOFF_TTL_SEC = 60
META_TTL_SEC = 60 * 60
HTTP_TIMEOUT = 10


class DirectoryError(Exception):
    def __init__(self, message, status=502, code="directory_unavailable"):
        super().__init__(message)
        self.status = status
        self.code = code


def enabled():
    return bool(TENANT and CLIENT_ID and CLIENT_SECRET)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    s = s + "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s)


_schema_ready = False


def ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    query("""
        CREATE TABLE IF NOT EXISTS sso_tokens (
            id          TEXT PRIMARY KEY,
            kind        TEXT NOT NULL,
            data        JSONB NOT NULL,
            expires_at  DOUBLE PRECISION NOT NULL
        )
    """)
    _schema_ready = True


def _put(kind, data, ttl_sec):
    token_id = _b64url(secrets.token_bytes(24))
    query("DELETE FROM sso_tokens WHERE expires_at < %s", (time.time(),))
    query("INSERT INTO sso_tokens (id, kind, data, expires_at) VALUES (%s,%s,%s,%s)",
          (token_id, kind, json.dumps(data), time.time() + ttl_sec))
    return token_id


def _take(kind, token_id):
    if not token_id:
        return None
    row = query("DELETE FROM sso_tokens WHERE id=%s AND kind=%s RETURNING data, expires_at",
                 (str(token_id), kind), fetchone=True)
    if not row or float(row["expires_at"]) <= time.time():
        return None
    data = row["data"]
    return json.loads(data) if isinstance(data, str) else data


_meta = {"value": None, "at": 0}
_jwks = {"value": None, "at": 0}


def _metadata():
    if not _meta["value"] or time.time() - _meta["at"] > META_TTL_SEC:
        r = requests.get(
            f"https://login.microsoftonline.com/{TENANT}/v2.0/.well-known/openid-configuration",
            timeout=HTTP_TIMEOUT,
        )
        if not r.ok:
            raise RuntimeError(f"Could not load Microsoft sign-in configuration (HTTP {r.status_code}).")
        _meta["value"] = r.json()
        _meta["at"] = time.time()
    return _meta["value"]


def _signing_key(kid):
    def find():
        return next((k for k in (_jwks["value"] or {}).get("keys", []) if k.get("kid") == kid), None)

    if not find() or time.time() - _jwks["at"] > META_TTL_SEC:   # refetch on unknown kid (key rotation)
        r = requests.get(_metadata()["jwks_uri"], timeout=HTTP_TIMEOUT)
        if not r.ok:
            raise RuntimeError("Could not load Microsoft signing keys.")
        _jwks["value"] = r.json()
        _jwks["at"] = time.time()
    jwk = find()
    if not jwk:
        raise RuntimeError("Unknown token signing key.")
    n = int.from_bytes(_b64url_decode(jwk["n"]), "big")
    e = int.from_bytes(_b64url_decode(jwk["e"]), "big")
    return rsa.RSAPublicNumbers(e, n).public_key()


def _verify_id_token(id_token, nonce):
    parts = str(id_token).split(".")
    if len(parts) != 3:
        raise RuntimeError("Malformed ID token.")
    h, p, sig = parts
    header = json.loads(_b64url_decode(h))
    claims = json.loads(_b64url_decode(p))
    if header.get("alg") != "RS256":
        raise RuntimeError("Unexpected token algorithm.")
    pubkey = _signing_key(header.get("kid"))
    try:
        pubkey.verify(_b64url_decode(sig), f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise RuntimeError("ID token signature is invalid.")
    m = _metadata()
    now = time.time()
    if claims.get("iss") != m["issuer"]:
        raise RuntimeError("ID token is from another tenant.")
    if claims.get("aud") != CLIENT_ID:
        raise RuntimeError("ID token is for another application.")
    if claims.get("nonce") != nonce:
        raise RuntimeError("Sign-in nonce mismatch — please try again.")
    if not (claims.get("exp", 0) > now - 60) or claims.get("nbf", 0) > now + 60:
        raise RuntimeError("ID token has expired — please try again.")
    return claims


def redirect_uri(request):
    return os.environ.get("SSO_REDIRECT_URI") or f"{request.url_root.rstrip('/')}/api/auth/sso/callback"


def start_url(request, next_path, popup):
    """→ URL of Microsoft's sign-in page."""
    m = _metadata()
    verifier = _b64url(secrets.token_bytes(32))
    nonce = _b64url(secrets.token_bytes(16))
    redirect = redirect_uri(request)
    state = _put("state", {"verifier": verifier, "nonce": nonce, "next": next_path, "popup": bool(popup), "redirect": redirect}, STATE_TTL_SEC)
    import hashlib
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    params = {
        "client_id": CLIENT_ID, "response_type": "code", "redirect_uri": redirect, "response_mode": "query",
        "scope": "openid profile email", "state": state, "nonce": nonce, "prompt": "select_account",
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    from urllib.parse import urlencode
    return m["authorization_endpoint"] + "?" + urlencode(params)


class SsoError(Exception):
    def __init__(self, message, popup=False):
        super().__init__(message)
        self.popup = popup


def finish(args):
    """Callback from Microsoft → {email, name, next, popup} of the verified user."""
    st = _take("state", args.get("state"))
    if not st:
        raise SsoError("Sign-in link expired — please try again.")
    if args.get("error"):
        raise SsoError(args.get("error_description") or args.get("error"), popup=st.get("popup", False))
    try:
        r = requests.post(
            _metadata()["token_endpoint"],
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "authorization_code",
                "code": str(args.get("code") or ""), "redirect_uri": st["redirect"], "code_verifier": st["verifier"],
                "scope": "openid profile email",
            },
            timeout=15,
        )
        tok = r.json() if r.content else {}
        if not r.ok or not tok.get("id_token"):
            msg = str(tok.get("error_description") or tok.get("error") or r.status_code).split("\r\n")[0]
            raise RuntimeError(f"Microsoft sign-in failed: {msg}")
        claims = _verify_id_token(tok["id_token"], st["nonce"])
        email = str(claims.get("email") or claims.get("preferred_username") or claims.get("upn") or "").strip().lower()
        if not email:
            raise RuntimeError("Your Microsoft account has no email address.")
        return {"email": email, "name": claims.get("name") or "", "next": st.get("next"), "popup": st.get("popup", False)}
    except SsoError:
        raise
    except Exception as e:
        raise SsoError(str(e), popup=st.get("popup", False))


def handoff(email):
    return _put("handoff", {"email": email}, HANDOFF_TTL_SEC)


def redeem(code):
    d = _take("handoff", code)
    return d.get("email") if d else None


# ---- Directory lookup (Microsoft Graph, app-only) --------------------------
# Used when an admin creates an SSO account, to make sure the email is a real,
# enabled user in the company directory. Needs the Microsoft Graph *application*
# permission User.Read.All on the app registration, with admin consent.
_graph_token = {"value": None, "exp": 0}


def _graph_access_token():
    if _graph_token["value"] and time.time() < _graph_token["exp"] - 60:
        return _graph_token["value"]
    r = requests.post(
        f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "client_credentials",
              "scope": "https://graph.microsoft.com/.default"},
        timeout=HTTP_TIMEOUT,
    )
    j = r.json() if r.content else {}
    if not r.ok or not j.get("access_token"):
        msg = str(j.get("error_description") or j.get("error") or r.status_code).split("\r\n")[0]
        raise DirectoryError(f"Could not sign in to Microsoft Graph: {msg}")
    _graph_token["value"] = j["access_token"]
    _graph_token["exp"] = time.time() + j.get("expires_in", 3600)
    return _graph_token["value"]


def directory_user(email):
    """→ {id, displayName, upn, mail, enabled} or None when no such user exists."""
    if not enabled():
        raise DirectoryError("Company-account (SSO) sign-in is not configured on this server.", status=502, code="directory_unavailable")
    e = str(email or "").strip().lower().replace("'", "''")
    from urllib.parse import quote
    filt = quote(f"userPrincipalName eq '{e}' or mail eq '{e}'")
    url = f"https://graph.microsoft.com/v1.0/users?$select=id,displayName,userPrincipalName,mail,accountEnabled&$top=2&$filter={filt}"
    r = requests.get(url, headers={"Authorization": "Bearer " + _graph_access_token()}, timeout=HTTP_TIMEOUT)
    j = r.json() if r.content else {}
    if r.status_code in (401, 403):
        raise DirectoryError(
            "The app is not allowed to read the company directory yet. In Entra admin center → App registrations → "
            "this app → API permissions, add Microsoft Graph › Application › User.Read.All and click “Grant admin consent”.",
            status=502, code="directory_unavailable",
        )
    if not r.ok:
        msg = (j.get("error") or {}).get("message") or f"HTTP {r.status_code}"
        raise DirectoryError(f"Company directory lookup failed: {msg}", status=502, code="directory_unavailable")
    values = j.get("value") or []
    if not values:
        return None
    u = values[0]
    return {
        "id": u.get("id"), "displayName": u.get("displayName") or "",
        "upn": u.get("userPrincipalName") or "", "mail": u.get("mail") or "",
        "enabled": u.get("accountEnabled") is not False,
    }
