"""
Tidal as a first-class identity provider.

Before this module, Tidal logins lived in an in-memory dict (`tidal_sessions`) keyed by a
client-held id: lost on every restart/deploy and invisible to the other gunicorn worker.
Now a Tidal login works like the Spotify one:

- The device-link login is STATELESS on our side. The pending device code travels to the
  client inside a Fernet token (`login_id`) and comes back on each poll, so any worker can
  complete it.
- On approval the tokens are stored on `user_identities` (refresh token Fernet-encrypted)
  and the client gets one of our opaque session tokens.
- Each request rebuilds the user's tidalapi session from the DB, refreshing the access
  token when it is about to expire.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import tidalapi
from tidalapi.exceptions import AuthenticationError

from crypto import decrypt, encrypt
from models import User, UserIdentity, db

ACCESS_TOKEN_REFRESH_MARGIN_S = 120
TIDAL_SCOPE = "r_usr w_usr w_sub"


class TidalNotConnected(Exception):
    """The user has no usable Tidal identity (never connected, or tokens are dead)."""


class TidalLinkExpired(Exception):
    """The device link expired (or the login_id is invalid) before it was approved."""


# ==================== DEVICE-LINK LOGIN ====================

def start_link_login() -> dict:
    """Ask Tidal for a device link. Returns what the client needs to show and poll."""
    link = tidalapi.Session().get_link_login()
    uri = link.verification_uri_complete
    if not uri.startswith("http"):
        uri = f"https://{uri}"
    pending = {"device_code": link.device_code, "exp": time.time() + float(link.expires_in)}
    return {
        "login_id": encrypt(json.dumps(pending)),
        "verification_uri": uri,
        "user_code": link.user_code,
        "expires_in": link.expires_in,
        "interval": link.interval,
    }


def poll_link_login(login_id: str) -> tidalapi.Session | None:
    """Check ONCE whether the link was approved.

    Returns a logged-in tidalapi session, or None while approval is still pending.
    Raises TidalLinkExpired when the link can no longer succeed.
    """
    raw = decrypt(login_id) if login_id else None
    if not raw:
        raise TidalLinkExpired("Unknown login")
    pending = json.loads(raw)
    if time.time() > pending["exp"]:
        raise TidalLinkExpired("Link expired")

    session = tidalapi.Session()
    response = session.request_session.post(
        session.config.api_oauth2_token,
        {
            "client_id": session.config.client_id,
            "client_secret": session.config.client_secret,
            "device_code": pending["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "scope": TIDAL_SCOPE,
        },
    )
    if response.ok:
        session.process_auth_token(response.json(), is_pkce_token=False)
        return session

    try:
        error = response.json().get("error")
    except ValueError:
        error = None
    if error == "expired_token":
        raise TidalLinkExpired("Link expired")
    return None  # authorization_pending


# ==================== IDENTITY ====================

def tidal_display_name(tidal_user) -> str:
    first = getattr(tidal_user, "first_name", None)
    last = getattr(tidal_user, "last_name", None)
    full = " ".join(part for part in (first, last) if part)
    return full or getattr(tidal_user, "username", None) or f"Tidal {tidal_user.id}"


def upsert_identity(session: tidalapi.Session, current_user: User | None = None) -> User:
    """Store the session's tokens on the Tidal identity and return its user.

    - Known Tidal account            -> that account's user (this is a login).
    - Unknown + `current_user` given -> link Tidal to the already signed-in user.
    - Unknown + nobody signed in     -> create a new user.

    We deliberately do not match on e-mail: linking accounts by an address a provider
    reports is an account-takeover vector.
    """
    tidal_user = session.user
    provider_user_id = str(tidal_user.id)
    name = tidal_display_name(tidal_user)

    identity = UserIdentity.query.filter_by(
        provider="tidal", provider_user_id=provider_user_id
    ).first()
    if identity:
        user = identity.user
    else:
        user = current_user
        if user is None:
            user = User(display_name=name)
            db.session.add(user)
            db.session.flush()
        identity = UserIdentity(
            user_id=user.id, provider="tidal", provider_user_id=provider_user_id
        )
        db.session.add(identity)

    if not user.display_name:
        user.display_name = name
    user.last_login_at = datetime.utcnow()
    _store_tokens(identity, session)
    db.session.commit()
    return user


def _naive_utc(value: datetime | None) -> datetime | None:
    """The DB columns hold naive UTC; tidalapi hands out timezone-aware datetimes."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _store_tokens(identity: UserIdentity, session: tidalapi.Session) -> None:
    """Copy the session's tokens onto the identity (caller commits).

    The refresh token is written every time: Tidal may rotate it on a refresh, and the
    old one then stops working.
    """
    identity.access_token = session.access_token
    if session.refresh_token:
        identity.refresh_token = encrypt(session.refresh_token)
    identity.token_expires_at = _naive_utc(session.expiry_time)
    identity.token_scope = TIDAL_SCOPE


def disconnect(user: User) -> bool:
    """Forget the user's Tidal tokens (the identity row stays so a re-login maps back)."""
    identity = UserIdentity.query.filter_by(user_id=user.id, provider="tidal").first()
    if not identity:
        return False
    identity.access_token = None
    identity.refresh_token = None
    identity.token_expires_at = None
    db.session.commit()
    with _cache_lock:
        _session_cache.pop(user.id, None)
    return True


def has_identity(user: User) -> bool:
    identity = UserIdentity.query.filter_by(user_id=user.id, provider="tidal").first()
    return bool(identity and identity.refresh_token)


# ==================== PER-USER SESSION ====================

# Process-local cache so we don't pay Tidal's `GET sessions` round-trip on every request.
# The DB stays the source of truth: an entry is only reused while it still matches the
# stored access token and that token is not about to expire.
_session_cache: dict[str, tidalapi.Session] = {}
_cache_lock = threading.Lock()


def get_session_for_user(
    user: User, *, use_cache: bool = True, min_validity_s: int = ACCESS_TOKEN_REFRESH_MARGIN_S
) -> tidalapi.Session:
    """Return a logged-in tidalapi session for the user, refreshing tokens if needed.

    use_cache=False gives a private session object (for a background thread).
    min_validity_s: refresh now unless the access token lives at least this long; a long
    job passes its expected duration so the token does not run out halfway.
    """
    identity = UserIdentity.query.filter_by(user_id=user.id, provider="tidal").first()
    if not identity or not identity.refresh_token:
        raise TidalNotConnected("Tidal is not connected")

    fresh = bool(
        identity.access_token
        and identity.token_expires_at
        and datetime.utcnow() < identity.token_expires_at - timedelta(seconds=min_validity_s)
    )

    if use_cache and fresh:
        with _cache_lock:
            cached = _session_cache.get(user.id)
        if cached is not None and cached.access_token == identity.access_token:
            return cached

    refresh_token = decrypt(identity.refresh_token)
    if not refresh_token:
        raise TidalNotConnected("Stored Tidal token could not be decrypted")

    session = tidalapi.Session()
    session.token_type = "Bearer"
    session.refresh_token = refresh_token
    session.is_pkce = False

    if not fresh:
        _refresh(session, identity)
    if not _load(session, identity):
        # The stored access token was rejected even though it looked fresh: refresh once.
        _refresh(session, identity)
        if not _load(session, identity):
            raise TidalNotConnected("Tidal rejected the stored session")

    if use_cache:
        with _cache_lock:
            _session_cache[user.id] = session
    return session


def _load(session: tidalapi.Session, identity: UserIdentity) -> bool:
    """Log the session in with the identity's stored tokens. False if Tidal refuses them."""
    expires_at = identity.token_expires_at
    if expires_at is not None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    try:
        return bool(
            session.load_oauth_session(
                "Bearer", identity.access_token, session.refresh_token, expires_at
            )
        )
    except AuthenticationError:
        return False


def _refresh(session: tidalapi.Session, identity: UserIdentity) -> None:
    """Get a new access token and store it. A network failure propagates as-is; only
    Tidal refusing the refresh token means the user has to connect again."""
    try:
        ok = session.token_refresh(session.refresh_token)
    except AuthenticationError as exc:
        raise TidalNotConnected(f"Tidal session expired: {exc}") from exc
    if not ok:
        raise TidalNotConnected("Tidal session expired")
    _store_tokens(identity, session)
    db.session.commit()


def persist_refreshed_tokens(user_id: str, session: tidalapi.Session) -> bool:
    """Store the session's tokens if tidalapi refreshed them on its own mid-request.

    tidalapi refreshes an expiring access token by itself, and the refresh token can
    rotate with it; without this the DB would be left holding a dead refresh token.
    Returns True when something was written.
    """
    identity = UserIdentity.query.filter_by(user_id=user_id, provider="tidal").first()
    if not identity or not identity.refresh_token or not session.access_token:
        return False
    if identity.access_token == session.access_token:
        return False
    _store_tokens(identity, session)
    db.session.commit()
    return True


def profile_for(user: User) -> dict | None:
    """Small profile dict for the client, or None when Tidal is not connected.

    Reads only the DB, so it is safe to call on every /auth/me.
    """
    identity = UserIdentity.query.filter_by(user_id=user.id, provider="tidal").first()
    if not identity or not identity.refresh_token:
        return None
    return {"id": identity.provider_user_id, "name": user.display_name or "Tidal user"}
