"""Single sign-on through an OpenID Connect provider (for example authentik), without extra dependencies.

Authorization code flow with PKCE, a state and a nonce. The ID token is taken straight from the provider's
token endpoint over verified TLS as a confidential client, so its claims are checked (issuer, audience,
expiry, nonce) instead of its signature (OpenID Connect Core 3.1.3.7, step 6).
"""
import base64
import hashlib
import json
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from django.conf import settings

SESSION_KEY = "mvault_oidc"
FLOW_TTL = 600
_discovery = {}


class OIDCError(Exception):
    """A sign-in that must be refused. The message is safe to log; it never contains tokens or secrets."""


def enabled():
    return bool(settings.OIDC_ISSUER and settings.OIDC_CLIENT_ID and settings.OIDC_CLIENT_SECRET)


def _checked(url):
    """Endpoints come from settings and the discovery document: only https (http only in development)."""
    scheme = urllib.parse.urlsplit(url).scheme
    if scheme != "https" and not (scheme == "http" and (settings.DEBUG or settings.TESTING)):
        raise OIDCError("the provider uses a non-https endpoint")
    return url


def _context():
    return None if settings.OIDC_VERIFY_TLS else ssl._create_unverified_context()  # noqa: S323 - opt-in for private CAs


def _request(url, data=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(_checked(url), data=body, headers={"Accept": "application/json", "User-Agent": "mVault"})  # noqa: S310 - scheme checked
    try:
        with urllib.request.urlopen(request, timeout=10, context=_context()) as response:  # noqa: S310
            return json.loads(response.read(1024 * 1024))
    except urllib.error.HTTPError as exc:
        raise OIDCError(f"provider answered HTTP {exc.code} for {urllib.parse.urlsplit(url).path}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise OIDCError(f"could not reach the provider: {type(exc).__name__}") from None


def discovery():
    issuer = settings.OIDC_ISSUER.rstrip("/")
    cached = _discovery.get(issuer)
    if cached and cached[0] > time.time():
        return cached[1]
    config = _request(f"{issuer}/.well-known/openid-configuration")
    if not isinstance(config, dict) or not all(isinstance(config.get(key), str) for key in ("issuer", "authorization_endpoint", "token_endpoint")):
        raise OIDCError("the discovery document is incomplete")
    if config["issuer"].rstrip("/") != issuer:
        raise OIDCError("the discovery document names a different issuer")
    _discovery[issuer] = (time.time() + 3600, config)
    return config


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def redirect_uri(request):
    path = "/auth/oidc/callback/"
    return f"{settings.BASE_URL}{path}" if settings.BASE_URL else request.build_absolute_uri(path)


def authorization_url(request, purpose):
    """Remember a new flow in the session and return the provider URL to send the browser to."""
    config = discovery()
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    request.session[SESSION_KEY] = {"state": state, "nonce": nonce, "verifier": verifier, "purpose": purpose,
                                    "user_id": request.user.pk if purpose == "link" else None, "expires": time.time() + FLOW_TTL}
    query = {
        "response_type": "code", "client_id": settings.OIDC_CLIENT_ID, "redirect_uri": redirect_uri(request),
        "scope": "openid email profile", "state": state, "nonce": nonce,
        "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
    }
    if purpose == "link":
        query["prompt"] = "login"  # linking binds the account for good: make the provider confirm who is there
    separator = "&" if "?" in config["authorization_endpoint"] else "?"
    return config["authorization_endpoint"] + separator + urllib.parse.urlencode(query)


def _userinfo(url, access_token, subject):
    """Profile claims when the provider leaves them out of the ID token; ignored unless they are for the same subject."""
    try:
        request = urllib.request.Request(_checked(url), headers={"Accept": "application/json", "Authorization": f"Bearer {access_token}", "User-Agent": "mVault"})  # noqa: S310 - scheme checked
        with urllib.request.urlopen(request, timeout=10, context=_context()) as response:  # noqa: S310
            info = json.loads(response.read(1024 * 1024))
    except (OIDCError, urllib.error.URLError, TimeoutError, ValueError):
        return {}
    return info if isinstance(info, dict) and info.get("sub") == subject else {}


def _claims(id_token):
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (AttributeError, IndexError, ValueError):
        raise OIDCError("the ID token is malformed") from None


def complete(request):
    """Finish the flow started by authorization_url. Returns (purpose, user_id, claims)."""
    flow = request.session.pop(SESSION_KEY, None)
    if not flow or flow["expires"] < time.time():
        raise OIDCError("no sign-in is in progress or it expired")
    if not secrets.compare_digest(request.GET.get("state", ""), flow["state"]):
        raise OIDCError("the state does not match")
    if request.GET.get("error"):
        raise OIDCError(f"the provider refused: {request.GET['error'][:60]}")
    code = request.GET.get("code", "")
    if not code:
        raise OIDCError("the provider returned no code")
    config = discovery()
    tokens = _request(config["token_endpoint"], {
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(request),
        "client_id": settings.OIDC_CLIENT_ID, "client_secret": settings.OIDC_CLIENT_SECRET, "code_verifier": flow["verifier"],
    })
    claims = _claims(tokens.get("id_token") if isinstance(tokens, dict) else None)
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if str(claims.get("iss", "")).rstrip("/") != config["issuer"].rstrip("/"):
        raise OIDCError("the ID token has a different issuer")
    if settings.OIDC_CLIENT_ID not in audiences or (len(audiences) > 1 and claims.get("azp") != settings.OIDC_CLIENT_ID):
        raise OIDCError("the ID token is for another client")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < time.time() - 60:
        raise OIDCError("the ID token expired")
    if not secrets.compare_digest(str(claims.get("nonce", "")), flow["nonce"]):
        raise OIDCError("the nonce does not match")
    if not isinstance(claims.get("sub"), str) or not claims["sub"] or len(claims["sub"]) > 255:
        raise OIDCError("the ID token has no usable subject")
    if "email" not in claims and config.get("userinfo_endpoint") and tokens.get("access_token"):
        claims = {**_userinfo(config["userinfo_endpoint"], tokens["access_token"], claims["sub"]), **claims}
    return flow["purpose"], flow["user_id"], claims
