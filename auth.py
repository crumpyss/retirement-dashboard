"""Sign-in through any OIDC provider (Authentik, Keycloak, ...): authorization code + PKCE, standard library only.

The ID token comes straight from the provider's token endpoint over TLS, which OIDC Core
3.1.3.7 accepts in place of a signature check; issuer, audience, expiry and nonce are
still checked. Sessions are HMAC-signed cookies (no server-side session store).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

SESSION_COOKIE = "rt_session"
LOGIN_COOKIE = "rt_login"
SESSION_TTL = 12 * 3600
LOGIN_TTL = 600


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Signer:
    def __init__(self, secret: str):
        if len(secret) < 32:
            raise ValueError("SESSION_SECRET must be at least 32 characters")
        self.key = hashlib.sha256(("rt:" + secret).encode()).digest()

    def sign(self, payload: dict) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":")).encode())
        mac = _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{mac}"

    def unsign(self, token: str | None) -> dict | None:
        if not token or "." not in token:
            return None
        body, mac = token.rsplit(".", 1)
        want = _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac, want):
            return None
        try:
            data = json.loads(_unb64(body))
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("exp", 0) < time.time():
            return None
        return data

    def csrf(self, sid: str) -> str:
        return _b64(hmac.new(self.key, ("csrf:" + sid).encode(), hashlib.sha256).digest())


@dataclass
class User:
    username: str
    name: str
    sid: str


class AuthError(Exception):
    pass


class OIDC:
    def __init__(self, issuer: str, client_id: str, client_secret: str, redirect_uri: str,
                 allowed_groups: list[str]):
        self.issuer = issuer.rstrip("/") + "/"
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.allowed_groups = [g for g in allowed_groups if g]
        self._meta: dict | None = None
        self._meta_at = 0.0

    def _get_json(self, req: urllib.request.Request) -> dict:
        try:
            with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
                return json.loads(r.read(1024 * 1024))
        except urllib.error.HTTPError as exc:
            raise AuthError(f"The sign-in provider returned HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise AuthError(f"Couldn't reach the sign-in provider: {exc}") from None

    def meta(self) -> dict:
        if self._meta is None or time.time() - self._meta_at > 3600:
            self._meta = self._get_json(urllib.request.Request(self.issuer + ".well-known/openid-configuration"))
            self._meta_at = time.time()
        return self._meta

    def start(self, signer: Signer, next_path: str) -> tuple[str, str]:
        """Returns (redirect URL, login cookie value)."""
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        cookie = signer.sign({"s": state, "n": nonce, "v": verifier, "next": next_path, "exp": time.time() + LOGIN_TTL})
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "scope": "openid profile email", "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        return f"{self.meta()['authorization_endpoint']}?{q}", cookie

    def finish(self, signer: Signer, login_cookie: str | None, params: dict[str, str]) -> tuple[User, str]:
        """Returns (user, next path). Raises AuthError."""
        st = signer.unsign(login_cookie)
        if not st:
            raise AuthError("Sign-in expired; try again.")
        if params.get("error"):
            raise AuthError(f"The sign-in provider said: {params.get('error_description') or params['error']}")
        if not hmac.compare_digest(params.get("state", ""), st["s"]):
            raise AuthError("Sign-in state mismatch; try again.")
        code = params.get("code")
        if not code:
            raise AuthError("No authorization code.")
        body = urllib.parse.urlencode({
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "code_verifier": st["v"], "client_id": self.client_id, "client_secret": self.client_secret,
        }).encode()
        tok = self._get_json(urllib.request.Request(
            self.meta()["token_endpoint"], data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}))
        idt = tok.get("id_token")
        if not idt or idt.count(".") != 2:
            raise AuthError("No ID token from the sign-in provider.")
        try:
            claims = json.loads(_unb64(idt.split(".")[1]))
        except ValueError:
            raise AuthError("Unreadable ID token.") from None
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if claims.get("iss", "").rstrip("/") + "/" != self.meta().get("issuer", self.issuer).rstrip("/") + "/":
            raise AuthError("ID token issuer mismatch.")
        if self.client_id not in auds:
            raise AuthError("ID token audience mismatch.")
        if claims.get("exp", 0) < time.time() - 60:
            raise AuthError("ID token expired.")
        if not hmac.compare_digest(str(claims.get("nonce", "")), st["n"]):
            raise AuthError("ID token nonce mismatch.")
        if self.allowed_groups:
            groups = claims.get("groups") or []
            if not any(g in groups for g in self.allowed_groups):
                raise AuthError("Your account isn't in a group allowed to see this page.")
        username = str(claims.get("preferred_username") or claims.get("sub"))
        user = User(username=username, name=str(claims.get("name") or username), sid=secrets.token_urlsafe(16))
        return user, st.get("next") or "/"

    def logout_url(self) -> str | None:
        try:
            return self.meta().get("end_session_endpoint")
        except AuthError:
            return None


def session_cookie(signer: Signer, user: User) -> str:
    return signer.sign({"u": user.username, "nm": user.name, "sid": user.sid, "exp": time.time() + SESSION_TTL})


def user_from_cookie(signer: Signer, value: str | None) -> User | None:
    d = signer.unsign(value)
    if not d or "u" not in d:
        return None
    return User(username=d["u"], name=d.get("nm", d["u"]), sid=d.get("sid", ""))
