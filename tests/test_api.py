"""API tests: boot, the session gate, sign-in rules and per-user isolation.

They import the real app, so they need the server's dependencies and a throwaway
Postgres database. `scripts/check.sh` provides both, locally and in CI:

    ./scripts/check.sh

Run any other way they are skipped, unless TEST_DATABASE_URL names a database whose
name ends in `_test`. Nothing here talks to Spotify or Tidal.
"""
import hashlib
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
if not TEST_DATABASE_URL:
    if os.environ.get("REQUIRE_API_TESTS") == "1":
        raise RuntimeError("REQUIRE_API_TESTS=1 but TEST_DATABASE_URL is not set")
    raise unittest.SkipTest("API tests need a test database: run ./scripts/check.sh")
if not TEST_DATABASE_URL.rsplit("/", 1)[-1].split("?")[0].endswith("_test"):
    # These tests create and delete users. Never let them near a real database.
    raise RuntimeError("TEST_DATABASE_URL must name a database ending in `_test`")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.fernet import Fernet  # noqa: E402

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["FERNET_KEY"] = Fernet.generate_key().decode()  # throwaway key for this run

import app as server  # noqa: E402
import auth  # noqa: E402
import crypto  # noqa: E402
import tidal_auth  # noqa: E402
from models import PulseState, Session, User, UserIdentity, db  # noqa: E402
from pulse import library as pulse_library  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_tidal import FakeTidal  # noqa: E402

_no_network = mock.patch(
    "requests.sessions.Session.request",
    side_effect=AssertionError("a test tried to reach the network"),
)


def setUpModule():
    _no_network.start()


def tearDownModule():
    _no_network.stop()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def fake_tidal_session(tidal_id, *, name=("Test", "Listener"), email=None):
    """What tidal_auth reads from a logged-in tidalapi session."""
    return SimpleNamespace(
        user=SimpleNamespace(id=tidal_id, first_name=name[0], last_name=name[1], username=None, email=email),
        access_token=f"access-{uuid.uuid4().hex}",
        refresh_token=f"refresh-{uuid.uuid4().hex}",
        expiry_time=datetime.now(timezone.utc) + timedelta(hours=4),
    )


def new_tidal_id():
    return str(uuid.uuid4().int % 10**12)


class ApiTestCase(unittest.TestCase):
    """Each request gets its own app context, like in production: no context is kept
    open across requests (the resolved user is cached per context)."""

    def setUp(self):
        self.client = server.app.test_client()
        self._user_ids = set()
        self.addCleanup(self._delete_users)

    def _delete_users(self):
        with server.app.app_context():
            for user_id in self._user_ids:
                user = db.session.get(User, user_id)
                if user is not None:
                    db.session.delete(user)
            db.session.commit()

    def track(self, user_id):
        self._user_ids.add(user_id)
        return user_id

    def make_user(self, name="Test User", email=None):
        with server.app.app_context():
            user = User(display_name=name, email=email)
            db.session.add(user)
            db.session.commit()
            return self.track(user.id)

    def sign_in(self, user_id):
        with server.app.app_context():
            return auth.create_session(user_id)

    def connect_tidal(self, user_id, tidal_id=None):
        tidal_id = tidal_id or new_tidal_id()
        with server.app.app_context():
            tidal_auth.upsert_identity(fake_tidal_session(tidal_id), current_user=db.session.get(User, user_id))
        return tidal_id

    def post(self, path, token=None, body=None):
        return self.client.post(path, json=body if body is not None else {}, headers=bearer(token) if token else {})

    def me(self, token):
        return self.post("/auth/me", token)

    def poll_tidal(self, tidal_session, token=None):
        """Finish a Tidal sign-in as if Tidal had just approved the link."""
        with mock.patch.object(tidal_auth, "poll_link_login", return_value=tidal_session):
            response = self.post("/auth/tidal/poll", token, {"login_id": "approved"})
        if response.status_code == 200 and response.json.get("app_user"):
            self.track(response.json["app_user"]["id"])
        return response


# ---- boot -----------------------------------------------------------------------------

class BootTests(ApiTestCase):
    def test_database_is_reachable(self):
        response = self.client.get("/db/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "healthy")

    def test_public_stats_are_counts_only(self):
        response = self.client.get("/db/stats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json), {"users", "migrations", "activities"})
        self.assertTrue(all(isinstance(value, int) for value in response.json.values()))


# ---- a database that was not ready at boot --------------------------------------------

class SchemaSelfHealTests(ApiTestCase):
    """Production, Dec 2026: a deploy booted before its database was reachable, gave up
    creating the new tables, and served `relation "pulse_states" does not exist` while
    its health check said healthy."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.restore_schema)
        user_id = self.make_user()
        self.connect_tidal(user_id)
        self.token = self.sign_in(user_id)

    def restore_schema(self):
        server._schema_ready = False
        server._schema_last_try = float("-inf")
        with server.app.app_context():
            self.assertTrue(server.ensure_schema())

    def boot_without_the_pulse_table(self):
        with server.app.app_context():
            PulseState.__table__.drop(db.engine)
        server._schema_ready = False
        server._schema_last_try = float("-inf")

    def database_refusing_setup(self):
        return mock.patch.object(server.db, "create_all", side_effect=RuntimeError("database unreachable"))

    def test_a_table_missing_after_boot_is_created_by_the_next_request(self):
        self.boot_without_the_pulse_table()
        response = self.post("/pulse/status", self.token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["sync"]["status"], "idle")
        with server.app.app_context():
            self.assertEqual(server._missing_tables(), [])

    def test_while_setup_keeps_failing_requests_get_a_clear_503(self):
        self.boot_without_the_pulse_table()
        with self.database_refusing_setup():
            response = self.post("/pulse/sync", self.token)
        self.assertEqual(response.status_code, 503)
        self.assertIn("not ready", response.json["error"])  # JSON, so the client can show it

    def test_health_is_unhealthy_and_names_the_missing_table(self):
        self.boot_without_the_pulse_table()
        with self.database_refusing_setup():
            response = self.client.get("/db/health")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json["status"], "unhealthy")
        self.assertEqual(response.json["missing_tables"], ["pulse_states"])

    def test_health_recovers_on_its_own_once_setup_works(self):
        self.boot_without_the_pulse_table()
        with self.database_refusing_setup():
            self.assertEqual(self.client.get("/db/health").status_code, 500)
        self.assertEqual(self.client.get("/db/health").status_code, 200)
        self.assertEqual(self.post("/pulse/status", self.token).status_code, 200)

    def test_failed_setup_is_not_retried_on_every_request(self):
        self.boot_without_the_pulse_table()
        with self.database_refusing_setup() as create_all:
            for _ in range(5):
                self.assertEqual(self.post("/pulse/status", self.token).status_code, 503)
        self.assertEqual(create_all.call_count, 1)

    def test_browser_preflight_is_answered_while_not_ready(self):
        self.boot_without_the_pulse_table()
        with self.database_refusing_setup():
            response = self.client.options("/pulse/status", headers={
                "Origin": server.FRONTEND_URL, "Access-Control-Request-Method": "POST"})
        self.assertEqual(response.status_code, 200)


# ---- the session gate -----------------------------------------------------------------

# Routes that answer without a session, and why that is fine. A new route has to be put
# behind the gate (SESSION_PROTECTED_PATHS / _PREFIXES in app.py) or listed here on purpose.
PUBLIC_ROUTES = {
    "/db/health": "liveness probe",
    "/db/stats": "row counts only",
    "/login": "returns the Spotify authorize URL",
    "/callback": "Spotify redirects the browser here; forwards the code to the client",
    "/auth/spotify/exchange": "this is the sign-in",
    "/auth/tidal/start": "this is the sign-in",
    "/auth/tidal/poll": "this is the sign-in",
    "/tidal/login": "legacy name of /auth/tidal/start",
    "/tidal/check_auth": "legacy name of /auth/tidal/poll",
    "/auth/logout": "reads the token itself; must succeed with a dead session",
    # Legacy Tidal routes: not behind the gate, but each one refuses without a Tidal
    # session, which only a signed-in user has (see LegacyTidalRouteTests).
    "/tidal/playlists": "refuses without a Tidal session",
    "/tidal/playlist_tracks": "refuses without a Tidal session",
    "/tidal/delete_playlist": "refuses without a Tidal session",
    "/tidal/merge_playlists": "refuses without a Tidal session",
    "/tidal/search": "refuses without a Tidal session",
    "/tidal/create_playlist": "refuses without a Tidal session",
    "/tidal/liked_songs": "refuses without a Tidal session",
}
TIDAL_SIGN_IN_ROUTES = {"/tidal/login", "/tidal/check_auth"}


def routes():
    """[(path, method)] for every route of the app, minus Flask's static files."""
    found = []
    for rule in server.app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            found.append((rule.rule, method))
    return found


def is_gated(path):
    return path in server.SESSION_PROTECTED_PATHS or path.startswith(server.SESSION_PROTECTED_PREFIXES)


class SessionGateTests(ApiTestCase):
    def test_only_the_listed_routes_are_public(self):
        public = {path for path, _ in routes() if not is_gated(path)}
        self.assertEqual(public, set(PUBLIC_ROUTES))

    def test_gated_routes_refuse_a_request_without_a_session(self):
        gated = [(path, method) for path, method in routes() if is_gated(path)]
        self.assertGreater(len(gated), 30)
        for path, method in gated:
            with self.subTest(path=path, method=method):
                response = self.client.open(path, method=method, json={})
                self.assertEqual(response.status_code, 401)

    def test_gated_routes_refuse_an_unknown_token(self):
        for path, method in routes():
            if is_gated(path):
                with self.subTest(path=path, method=method):
                    response = self.client.open(path, method=method, json={}, headers=bearer("not-a-session"))
                    self.assertEqual(response.status_code, 401)

    def test_a_spotify_code_is_not_a_session(self):
        # The pre-refactor client sent the OAuth code in the body of every request.
        response = self.post("/fetch_playlists", body={"code": "AQD-an-oauth-code"})
        self.assertEqual(response.status_code, 401)


class LegacyTidalRouteTests(ApiTestCase):
    def legacy_routes(self):
        return [path for path, _ in routes() if path.startswith("/tidal/") and path not in TIDAL_SIGN_IN_ROUTES]

    def test_refuse_a_made_up_session_id(self):
        for path in self.legacy_routes():
            with self.subTest(path=path):
                response = self.post(path, body={"session_id": "made-up"})
                self.assertEqual(response.status_code, 400)

    def test_signed_in_without_tidal_is_a_400_not_a_401(self):
        # The client signs the user out on any 401, so "connect Tidal first" must not be one.
        token = self.sign_in(self.make_user())
        for path in self.legacy_routes():
            with self.subTest(path=path):
                response = self.post(path, token, {"session_id": "session"})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.me(token).status_code, 200)


# ---- sessions -------------------------------------------------------------------------

class SessionTests(ApiTestCase):
    def test_each_session_sees_only_its_own_user(self):
        # The bug this guards against: one person signing in and seeing another's account.
        alice, bob = self.make_user("Alice"), self.make_user("Bob")
        alice_token, bob_token = self.sign_in(alice), self.sign_in(bob)
        for _ in range(2):  # interleaved, so nothing cached from one request leaks into the next
            self.assertEqual(self.me(alice_token).json["app_user"]["id"], alice)
            self.assertEqual(self.me(bob_token).json["app_user"]["id"], bob)

    def test_a_new_account_has_no_providers(self):
        payload = self.me(self.sign_in(self.make_user())).json
        self.assertIsNone(payload["spotify_user"])
        self.assertIsNone(payload["tidal_user"])

    def test_only_a_hash_of_the_token_is_stored(self):
        user_id = self.make_user()
        token = self.sign_in(user_id)
        with server.app.app_context():
            stored = [row.token_hash for row in Session.query.filter_by(user_id=user_id)]
        self.assertEqual(stored, [hashlib.sha256(token.encode()).hexdigest()])
        self.assertNotIn(token, stored)

    def test_an_expired_session_is_refused_and_removed(self):
        user_id = self.make_user()
        token = self.sign_in(user_id)
        with server.app.app_context():
            Session.query.filter_by(user_id=user_id).update({"expires_at": datetime.utcnow() - timedelta(minutes=1)})
            db.session.commit()
        self.assertEqual(self.me(token).status_code, 401)
        with server.app.app_context():
            self.assertEqual(Session.query.filter_by(user_id=user_id).count(), 0)

    def test_logout_ends_that_session_only(self):
        user_id = self.make_user()
        phone, laptop = self.sign_in(user_id), self.sign_in(user_id)
        self.assertEqual(self.post("/auth/logout", phone).status_code, 200)
        self.assertEqual(self.me(phone).status_code, 401)
        self.assertEqual(self.me(laptop).status_code, 200)

    def test_logout_succeeds_without_a_session(self):
        self.assertEqual(self.post("/auth/logout").status_code, 200)
        self.assertEqual(self.post("/auth/logout", "not-a-session").status_code, 200)


# ---- signing in with Tidal ------------------------------------------------------------

class TidalSignInTests(ApiTestCase):
    def test_first_sign_in_creates_an_account_and_a_working_session(self):
        tidal_id = new_tidal_id()
        response = self.poll_tidal(fake_tidal_session(tidal_id, name=("Ada", "Lovelace")))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["authenticated"])
        self.assertEqual(response.json["tidal_user"], {"id": tidal_id, "name": "Ada Lovelace"})
        self.assertIsNone(response.json["spotify_user"])
        me = self.me(response.json["session_token"]).json
        self.assertEqual(me["app_user"]["id"], response.json["app_user"]["id"])
        self.assertEqual(me["tidal_user"]["id"], tidal_id)

    def test_signing_in_again_returns_the_same_account(self):
        tidal_id = new_tidal_id()
        first = self.poll_tidal(fake_tidal_session(tidal_id)).json
        again = self.poll_tidal(fake_tidal_session(tidal_id)).json
        self.assertEqual(again["app_user"]["id"], first["app_user"]["id"])
        self.assertNotEqual(again["session_token"], first["session_token"])
        self.assertEqual(self.me(first["session_token"]).status_code, 200)  # the old session still works

    def test_a_signed_in_user_connecting_a_new_tidal_account_keeps_their_account(self):
        user_id = self.make_user("Already Here")
        token = self.sign_in(user_id)
        tidal_id = new_tidal_id()
        response = self.poll_tidal(fake_tidal_session(tidal_id), token).json
        self.assertEqual(response["app_user"]["id"], user_id)
        self.assertEqual(response["session_token"], token)
        self.assertEqual(response["tidal_user"]["id"], tidal_id)

    def test_approving_someone_elses_tidal_account_switches_account_without_merging(self):
        owner = self.poll_tidal(fake_tidal_session(new_tidal_id(), name=("Tidal", "Owner"))).json
        other = self.make_user("Other Person")
        other_token = self.sign_in(other)
        with server.app.app_context():
            owner_tidal_id = UserIdentity.query.filter_by(user_id=owner["app_user"]["id"]).one().provider_user_id

        response = self.poll_tidal(fake_tidal_session(owner_tidal_id), other_token).json

        self.assertEqual(response["app_user"]["id"], owner["app_user"]["id"])
        self.assertNotEqual(response["session_token"], other_token)
        still_other = self.me(other_token).json  # the old session was not re-pointed
        self.assertEqual(still_other["app_user"]["id"], other)
        self.assertIsNone(still_other["tidal_user"])

    def test_accounts_are_never_matched_by_email(self):
        existing = self.make_user("Existing", email=f"{uuid.uuid4().hex}@example.test")
        with server.app.app_context():
            email = db.session.get(User, existing).email
        response = self.poll_tidal(fake_tidal_session(new_tidal_id(), email=email)).json
        self.assertNotEqual(response["app_user"]["id"], existing)

    def test_the_refresh_token_is_encrypted_at_rest(self):
        tidal_session = fake_tidal_session(new_tidal_id())
        user_id = self.poll_tidal(tidal_session).json["app_user"]["id"]
        with server.app.app_context():
            identity = UserIdentity.query.filter_by(user_id=user_id, provider="tidal").one()
            self.assertNotIn(tidal_session.refresh_token, identity.refresh_token)
            self.assertEqual(crypto.decrypt(identity.refresh_token), tidal_session.refresh_token)

    def test_no_secret_reaches_the_client(self):
        tidal_session = fake_tidal_session(new_tidal_id())
        response = self.poll_tidal(tidal_session)
        body = response.get_data(as_text=True)
        self.assertNotIn(tidal_session.access_token, body)
        self.assertNotIn(tidal_session.refresh_token, body)
        self.assertNotIn(tidal_session.access_token, self.me(response.json["session_token"]).get_data(as_text=True))

    def test_a_pending_link_does_not_sign_anyone_in(self):
        with mock.patch.object(tidal_auth, "poll_link_login", return_value=None):
            response = self.post("/auth/tidal/poll", body={"login_id": "pending"})
        self.assertEqual(response.json, {"authenticated": False})

    def test_an_unknown_link_is_reported_as_expired(self):
        for path in ("/auth/tidal/poll", "/tidal/check_auth"):
            response = self.post(path, body={"login_id": "made-up"})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json["authenticated"])
            self.assertTrue(response.json["expired"])

    def test_disconnect_forgets_the_tokens_and_reconnecting_finds_the_same_account(self):
        tidal_id = new_tidal_id()
        first = self.poll_tidal(fake_tidal_session(tidal_id)).json
        token, user_id = first["session_token"], first["app_user"]["id"]

        response = self.post("/auth/tidal/disconnect", token)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json["tidal_user"])
        with server.app.app_context():
            identity = UserIdentity.query.filter_by(user_id=user_id, provider="tidal").one()
            self.assertIsNone(identity.access_token)
            self.assertIsNone(identity.refresh_token)
        self.assertEqual(self.me(token).status_code, 200)  # still signed in to the app

        again = self.poll_tidal(fake_tidal_session(tidal_id), token).json
        self.assertEqual(again["app_user"]["id"], user_id)
        self.assertEqual(again["tidal_user"]["id"], tidal_id)


class CryptoTests(unittest.TestCase):
    def test_round_trip(self):
        secret = "refresh-token-value"
        stored = crypto.encrypt(secret)
        self.assertNotIn(secret, stored)
        self.assertEqual(crypto.decrypt(stored), secret)

    def test_garbage_and_foreign_ciphertext_decrypt_to_nothing(self):
        self.assertIsNone(crypto.decrypt("not-a-token"))
        self.assertIsNone(crypto.decrypt(""))
        foreign = Fernet(Fernet.generate_key()).encrypt(b"secret").decode()  # another key
        self.assertIsNone(crypto.decrypt(foreign))


# ---- Pulse ----------------------------------------------------------------------------

def library_with_one_fresh_like(artist_name):
    liked = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    return {
        "artists": {"a1": {"id": "a1", "name": artist_name, "image": None, "followed_at": None}},
        "albums": {"al1": {"id": "al1", "title": "First LP", "cover": None, "artist_ids": ["a1"],
                           "release_date": None, "liked_at": None}},
        "tracks": [{"id": "t1", "title": "Opening Song", "artist_ids": ["a1"], "album_id": "al1", "added_at": liked}],
    }


class PulseRouteTests(ApiTestCase):
    PULSE_ROUTES = ("/pulse/status", "/pulse/sync", "/pulse/feed")

    def store_library(self, user_id, library):
        with server.app.app_context():
            db.session.merge(PulseState(
                user_id=user_id,
                library=pulse_library.encode_blob(library),
                library_built_at=datetime.utcnow(),
                sync_status="done",
            ))
            db.session.commit()

    def test_without_tidal_every_route_says_so_and_keeps_the_session(self):
        token = self.sign_in(self.make_user())
        for path in self.PULSE_ROUTES:
            with self.subTest(path=path):
                response = self.post(path, token)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json["error"], "tidal_not_connected")
        self.assertEqual(self.me(token).status_code, 200)

    def test_status_before_the_first_sync(self):
        user_id = self.make_user()
        self.connect_tidal(user_id)
        response = self.post("/pulse/status", self.sign_in(user_id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["sync"]["status"], "idle")
        self.assertIsNone(response.json["library"]["built_at"])

    def test_feed_before_the_first_sync_is_no_library(self):
        user_id = self.make_user()
        self.connect_tidal(user_id)
        response = self.post("/pulse/feed", self.sign_in(user_id), {"window_days": 60})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json["error"], "no_library")

    def test_feed_rejects_a_window_it_does_not_offer(self):
        user_id = self.make_user()
        self.connect_tidal(user_id)
        token = self.sign_in(user_id)
        self.assertEqual(self.post("/pulse/feed", token, {"window_days": 45}).status_code, 400)
        self.assertEqual(self.post("/pulse/feed", token, {"window_days": "soon"}).status_code, 400)

    def test_feed_is_built_from_the_stored_library(self):
        user_id = self.make_user()
        self.connect_tidal(user_id)
        self.store_library(user_id, library_with_one_fresh_like("Fresh Band"))
        response = self.post("/pulse/feed", self.sign_in(user_id), {"window_days": 60})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["artist"]["name"] for item in response.json["items"]], ["Fresh Band"])
        self.assertEqual(response.json["items"][0]["liked"][0]["title"], "Opening Song")
        self.assertEqual(response.json["summary"]["likes_in_window"], 1)

    def test_one_users_library_is_never_served_to_another(self):
        alice, bob, carol = self.make_user("Alice"), self.make_user("Bob"), self.make_user("Carol")
        for user_id in (alice, bob, carol):
            self.connect_tidal(user_id)
        self.store_library(alice, library_with_one_fresh_like("Alice Only Band"))
        self.store_library(bob, library_with_one_fresh_like("Bob Only Band"))
        tokens = {user_id: self.sign_in(user_id) for user_id in (alice, bob, carol)}

        def artists(user_id):
            response = self.post("/pulse/feed", tokens[user_id], {"window_days": 60})
            return response.status_code, [item["artist"]["name"] for item in (response.json.get("items") or [])]

        for _ in range(2):
            self.assertEqual(artists(alice), (200, ["Alice Only Band"]))
            self.assertEqual(artists(bob), (200, ["Bob Only Band"]))
            self.assertEqual(artists(carol), (404, []))


# ---- playlist manager -----------------------------------------------------------------

class ManagerRouteTests(ApiTestCase):
    ROUTES = ("/manager/playlists", "/manager/playlist", "/manager/reorder", "/manager/transfer",
              "/manager/remove", "/manager/create", "/manager/delete")

    def signed_in_with_tidal(self):
        """(token, that user's in-memory Tidal account)."""
        user_id = self.make_user()
        self.tidal_accounts[user_id] = FakeTidal(user_id=new_tidal_id())
        return self.sign_in(user_id), self.tidal_accounts[user_id]

    def setUp(self):
        super().setUp()
        self.tidal_accounts = {}

        def session_for(user, **_kwargs):
            if user.id not in self.tidal_accounts:
                raise tidal_auth.TidalNotConnected("Tidal is not connected")
            return self.tidal_accounts[user.id]

        patcher = mock.patch.object(tidal_auth, "get_session_for_user", side_effect=session_for)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def at(ids, *indices):
        return [{"index": index, "id": str(ids[index])} for index in indices]

    def test_these_are_all_the_manager_routes(self):
        self.assertEqual({path for path, _ in routes() if path.startswith("/manager/")}, set(self.ROUTES))

    def test_without_tidal_every_route_says_so_and_keeps_the_session(self):
        token = self.sign_in(self.make_user())
        for path in self.ROUTES:
            with self.subTest(path=path):
                response = self.post(path, token)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json["error"], "tidal_not_connected")
        self.assertEqual(self.me(token).status_code, 200)

    def test_each_user_works_on_their_own_tidal_account(self):
        token_a, tidal_a = self.signed_in_with_tidal()
        token_b, tidal_b = self.signed_in_with_tidal()
        mine = tidal_a.add_playlist("A's vault", (1, 2, 3))
        theirs = tidal_b.add_playlist("B's vault", (4, 5))

        listed_a = self.post("/manager/playlists", token_a).json["playlists"]
        listed_b = self.post("/manager/playlists", token_b).json["playlists"]
        self.assertEqual([p["id"] for p in listed_a], [mine])
        self.assertEqual([p["id"] for p in listed_b], [theirs])
        # A cannot reach B's playlist by naming its id: it is looked up in A's account.
        self.assertEqual(self.post("/manager/playlist", token_a, {"playlist_id": theirs}).status_code, 404)
        self.assertEqual(self.post("/manager/delete", token_a, {"playlist_id": theirs}).status_code, 404)
        self.assertIn(theirs, tidal_b.playlists)

    def test_reads_a_playlist_with_its_songs(self):
        token, tidal = self.signed_in_with_tidal()
        playlist = tidal.add_playlist("Vault", range(1, 151))
        body = self.post("/manager/playlist", token, {"playlist_id": playlist}).json
        self.assertEqual((body["name"], body["tracks_total"], len(body["tracks"])), ("Vault", 150, 150))
        self.assertTrue(body["editable"])
        self.assertEqual({"uid", "id", "name", "artist", "album", "duration_ms", "image"} - set(body["tracks"][0]), set())

    def test_reorders_and_removes_through_the_api(self):
        token, tidal = self.signed_in_with_tidal()
        ids = (1, 2, 3, 4)
        playlist = tidal.add_playlist("Vault", ids)
        moved = self.post("/manager/reorder", token, {"playlist_id": playlist, "items": self.at(ids, 0), "to_index": 4})
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(tidal.ids(playlist), [2, 3, 4, 1])
        removed = self.post("/manager/remove", token, {"playlist_id": playlist, "items": [{"index": 3, "id": "1"}]})
        self.assertEqual(removed.json["playlist"]["tracks_total"], 3)
        self.assertEqual(tidal.ids(playlist), [2, 3, 4])

    def test_a_move_between_playlists_through_the_api(self):
        token, tidal = self.signed_in_with_tidal()
        ids = (1, 2, 3)
        vault, small = tidal.add_playlist("Vault", ids), tidal.add_playlist("Small", ())
        body = self.post("/manager/transfer", token, {
            "source_id": vault, "target_id": small, "items": self.at(ids, 0, 2), "copy": False,
        }).json
        self.assertEqual((tidal.ids(vault), tidal.ids(small)), ([2], [1, 3]))
        self.assertEqual((body["added"], body["removed_indices"]), (["1", "3"], [0, 2]))

    def test_only_an_explicit_move_takes_songs_out_of_the_source(self):
        token, tidal = self.signed_in_with_tidal()
        ids = (1, 2, 3)
        for copy in ("absent", True, "false", 0, None):
            with self.subTest(copy=copy):
                vault, small = tidal.add_playlist("Vault", ids), tidal.add_playlist("Small", ())
                body = {"source_id": vault, "target_id": small, "items": self.at(ids, 0)}
                if copy != "absent":
                    body["copy"] = copy
                self.assertEqual(self.post("/manager/transfer", token, body).status_code, 200)
                self.assertEqual((tidal.ids(vault), tidal.ids(small)), ([1, 2, 3], [1]))

    def test_a_playlist_edited_somewhere_else_is_a_409_the_client_can_recognise(self):
        token, tidal = self.signed_in_with_tidal()
        ids = (1, 2, 3)
        playlist = tidal.add_playlist("Vault", ids)
        tidal.edit_elsewhere(playlist, [3, 2, 1])
        response = self.post("/manager/remove", token, {"playlist_id": playlist, "items": self.at(ids, 0)})
        self.assertEqual((response.status_code, response.json["error"]), (409, "playlist_changed"))
        self.assertEqual(tidal.ids(playlist), [3, 2, 1])

    def test_someone_elses_playlist_cannot_be_changed(self):
        token, tidal = self.signed_in_with_tidal()
        ids = (1, 2, 3)
        followed = tidal.add_playlist("Editorial", ids, owner="999")
        for path, body in (
            ("/manager/remove", {"playlist_id": followed, "items": self.at(ids, 0)}),
            ("/manager/reorder", {"playlist_id": followed, "items": self.at(ids, 0), "to_index": 2}),
            ("/manager/delete", {"playlist_id": followed}),
        ):
            with self.subTest(path=path):
                response = self.post(path, token, body)
                self.assertEqual((response.status_code, response.json["error"]), (403, "not_editable"))
        self.assertEqual(tidal.ids(followed), [1, 2, 3])

    def test_a_malformed_request_is_a_400_not_a_crash(self):
        token, tidal = self.signed_in_with_tidal()
        playlist = tidal.add_playlist("Vault", (1, 2, 3))
        for path, body in (
            ("/manager/playlist", {}),
            ("/manager/remove", {"playlist_id": playlist, "items": "all"}),
            ("/manager/reorder", {"playlist_id": playlist, "items": [{"index": 0, "id": "1"}], "to_index": "end"}),
            ("/manager/transfer", {"source_id": playlist, "target_id": playlist, "items": [{"index": 0, "id": "1"}]}),
            ("/manager/create", {"name": "  "}),
            ("/manager/remove", ["not", "an", "object"]),
        ):
            with self.subTest(path=path, body=str(body)[:40]):
                response = self.post(path, token, body)
                self.assertEqual((response.status_code, response.json["error"]), (400, "bad_request"))
        self.assertEqual(tidal.ids(playlist), [1, 2, 3])

    def test_creates_and_deletes_a_playlist(self):
        token, tidal = self.signed_in_with_tidal()
        created = self.post("/manager/create", token, {"name": "Late night"}).json
        self.assertEqual((created["name"], created["tracks_total"]), ("Late night", 0))
        self.assertEqual(self.post("/manager/delete", token, {"playlist_id": created["id"]}).status_code, 200)
        self.assertEqual(tidal.playlists, {})


if __name__ == "__main__":
    unittest.main()
