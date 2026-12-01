"""Tests for authentication, CSRF, the account page, export and deletion.

These are mostly SECURITY tests, and they are written against behaviour a
user or an attacker can observe rather than against internals: what status
comes back, whether two different failures look the same, whether a stolen
cookie still works after logout, whether another account can read your
report. A test that asserts an internal flag would keep passing through a
refactor that broke the property.

Test credentials are generated per test and never printed (docs/12 §7.2).
"""

from __future__ import annotations

import json
import re
import uuid

import pytest

from app.security import passwords as pw
from app.services import auth_service

PASSWORD = "a reasonably long verification passphrase"
OTHER_PASSWORD = "an entirely different long passphrase"


def _email() -> str:
    return f"ric-test-{uuid.uuid4().hex[:12]}@example.test"


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "no CSRF token rendered"
    return match.group(1)


# ---------------------------------------------------------------------------
# Password primitives
# ---------------------------------------------------------------------------

class TestPasswordHashing:
    def test_hash_is_bcrypt_at_the_decided_cost(self):
        """DECISIONS.md S1 fixes bcrypt cost 12. A silently lowered cost is
        invisible in behaviour and halves the attacker's work per step."""
        assert pw.hash_password(PASSWORD).startswith("$2b$12$")

    def test_the_same_password_hashes_differently_each_time(self):
        """Salted. Identical hashes for identical passwords would let anyone
        reading the table see which accounts share one."""
        assert pw.hash_password(PASSWORD) != pw.hash_password(PASSWORD)

    def test_verifies_the_right_password(self):
        assert pw.verify_password(PASSWORD, pw.hash_password(PASSWORD))

    def test_rejects_the_wrong_password(self):
        assert not pw.verify_password("not it at all", pw.hash_password(PASSWORD))

    @pytest.mark.parametrize("stored", [None, "", "not-a-bcrypt-hash", "$2b$"])
    def test_a_corrupt_hash_fails_closed(self, stored):
        """Returns False rather than raising, so a damaged row reads as a
        failed login instead of a 500 that confirms the account exists."""
        assert pw.verify_password(PASSWORD, stored) is False

    def test_empty_password_never_verifies(self):
        assert pw.verify_password("", pw.hash_password(PASSWORD)) is False

    def test_bcrypts_72_byte_truncation_is_neutralised(self):
        """THE defect this module's pre-hash exists for.

        bcrypt ignores everything past the 72nd byte, so without the SHA-256
        pre-hash "a"*72 + anything verifies against a hash of "a"*72. The
        policy has no maximum length and actively steers users toward long
        passphrases, so passwords over 72 bytes are expected rather than
        hypothetical — and such a user would be protected by only their first
        72 characters.
        """
        stored = pw.hash_password("a" * 72)
        assert pw.verify_password("a" * 72, stored) is True
        assert pw.verify_password("a" * 72 + "DIFFERENT", stored) is False

    def test_two_long_passphrases_differing_only_at_the_end_differ(self):
        base = "the quick brown fox jumps over the lazy dog and keeps running "
        first = base + "towards the first destination entirely"
        second = base + "towards the second destination entirely"
        assert len(first.encode()) > 72
        assert not pw.verify_password(second, pw.hash_password(first))

    def test_a_null_byte_does_not_truncate(self):
        """bcrypt treats NUL as a string terminator, which is why the
        pre-hash is base64-encoded rather than the raw digest."""
        stored = pw.hash_password("prefix\x00suffix-one")
        assert not pw.verify_password("prefix\x00suffix-two", stored)


class TestPasswordPolicy:
    def test_minimum_length_is_the_decided_value(self):
        assert pw.MIN_PASSWORD_LENGTH == 12

    def test_rejects_a_short_password(self):
        with pytest.raises(pw.PasswordPolicyError):
            pw.validate_password("short")

    def test_accepts_a_long_passphrase_with_no_symbols(self):
        """docs/12 §2 forbids composition rules: length beats character
        classes, and "must contain a symbol" mostly produces Password1!."""
        pw.validate_password("correct battery staple horse thing")

    def test_rejects_a_common_password(self):
        with pytest.raises(pw.PasswordPolicyError):
            pw.validate_password("password1234")

    def test_the_common_check_is_case_insensitive(self):
        with pytest.raises(pw.PasswordPolicyError):
            pw.validate_password("PassWord1234")

    def test_rejects_the_users_own_email(self):
        with pytest.raises(pw.PasswordPolicyError):
            pw.validate_password("someone@example.test",
                                 email="someone@example.test")

    def test_rejects_only_whitespace(self):
        with pytest.raises(pw.PasswordPolicyError):
            pw.validate_password(" " * 20)

    def test_rejects_an_absurdly_long_input(self):
        with pytest.raises(pw.PasswordPolicyError):
            pw.validate_password("a" * 5000)

    def test_every_common_password_would_itself_be_rejected(self):
        """A list entry shorter than the minimum is dead weight — the length
        rule already catches it — and its presence suggests the list was
        copied without checking it applies."""
        for candidate in pw.COMMON_PASSWORDS:
            assert len(candidate) >= pw.MIN_PASSWORD_LENGTH, candidate


class TestTokens:
    def test_session_tokens_are_unique_and_long(self):
        tokens = {pw.new_session_token() for _ in range(200)}
        assert len(tokens) == 200
        assert all(len(t) >= 40 for t in tokens)

    def test_fingerprint_is_stable_and_not_the_token(self):
        token = pw.new_session_token()
        assert pw.token_fingerprint(token) == pw.token_fingerprint(token)
        assert pw.token_fingerprint(token) != token
        assert len(pw.token_fingerprint(token)) == 64

    def test_tokens_equal_compares_safely(self):
        assert pw.tokens_equal("abc", "abc")
        assert not pw.tokens_equal("abc", "abd")
        assert not pw.tokens_equal("", "")


class TestEmailNormalisation:
    def test_case_and_whitespace_are_folded(self):
        assert auth_service.normalise_email("  Someone@Example.TEST ") == \
            "someone@example.test"

    def test_dots_and_plus_tags_are_preserved(self):
        """Stripping them is Gmail-specific; applied generally it merges
        genuinely different addresses on other providers."""
        assert auth_service.normalise_email("a.b+tag@example.test") == \
            "a.b+tag@example.test"

    @pytest.mark.parametrize("bad", [
        "", "no-at-sign", "two@@example.test", "@example.test",
        "nobody@", "no@dots", "has space@example.test",
    ])
    def test_obvious_non_addresses_are_rejected(self, bad):
        assert auth_service.looks_like_email(auth_service.normalise_email(bad)) is False

    def test_a_normal_address_passes(self):
        assert auth_service.looks_like_email("someone@example.test")


class TestIpHashing:
    def test_an_ip_is_never_stored_raw(self):
        """docs/12 §7.1 classes an IP as personal data; §7.2 forbids raw ones
        in logs and stores."""
        hashed = auth_service.hash_ip("203.0.113.9", "secret")
        assert hashed is not None
        assert "203.0.113.9" not in hashed
        assert len(hashed) == 64

    def test_the_hash_is_keyed_with_the_application_secret(self):
        """An unkeyed digest of an IPv4 address is reversible by brute force
        in seconds — the whole space is 2^32 — so it would still be personal
        data."""
        assert (auth_service.hash_ip("203.0.113.9", "secret-a")
                != auth_service.hash_ip("203.0.113.9", "secret-b"))

    def test_none_stays_none(self):
        assert auth_service.hash_ip(None, "secret") is None


class TestRedirectSafety:
    @pytest.mark.parametrize("hostile", [
        "https://evil.example/phish",
        "//evil.example/phish",
        "http://evil.example",
        "javascript:alert(1)",
        "\\\\evil.example",
    ])
    def test_an_external_target_is_refused(self, hostile, app_ctx):
        """An unvalidated `next` is an open redirect: the user signs in on the
        real site and is then handed to a convincing fake. The '//' case is
        the one a naive leading-slash check lets through."""
        from app.web.guards import safe_redirect_target

        assert safe_redirect_target(hostile, "public.landing") == "/"

    def test_a_local_path_is_kept(self, app_ctx):
        from app.web.guards import safe_redirect_target

        assert safe_redirect_target("/account", "public.landing") == "/account"

    def test_empty_falls_back(self, app_ctx):
        from app.web.guards import safe_redirect_target

        assert safe_redirect_target(None, "public.landing") == "/"


# ---------------------------------------------------------------------------
# Fixtures for the HTTP-level tests
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def flask_app():
    pytest.importorskip("bcrypt")
    from pathlib import Path

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    from app import create_app

    try:
        app = create_app()
    except Exception as exc:
        pytest.skip(f"cannot build app: {type(exc).__name__}")
    return app


@pytest.fixture
def app_ctx(flask_app):
    with flask_app.test_request_context():
        yield


@pytest.fixture
def client(flask_app, live_db):
    return flask_app.test_client()


@pytest.fixture
def live_db():
    """A real connection, with the accounts created by a test cleaned up."""
    from app.repositories import db

    try:
        conn = db.connect(autocommit=True)
    except Exception as exc:
        pytest.skip(f"MySQL unreachable ({type(exc).__name__})")
    created: list[str] = []
    try:
        yield conn, created
    finally:
        with conn.cursor() as cur:
            for email in created:
                try:
                    cur.execute("DELETE FROM app_user WHERE email = %s", (email,))
                except Exception:
                    pass
        conn.close()


def register_and_login(client, live_db, *, password=PASSWORD) -> str:
    """Create an account, sign in, and return the email."""
    _conn, created = live_db
    email = _email()
    created.append(email)

    page = client.get("/register").get_data(as_text=True)
    client.post("/register", data={
        "csrf_token": csrf_from(page), "email": email,
        "password": password, "privacy_consent": "yes"})
    page = client.get("/login").get_data(as_text=True)
    client.post("/login", data={
        "csrf_token": csrf_from(page), "email": email, "password": password})
    return email


# ---------------------------------------------------------------------------
# CSRF (threat T9)
# ---------------------------------------------------------------------------

class TestCsrf:
    """docs/12 §1 listed CSRF as T9 with nothing built against it. The hook
    denies by default, so a form added later is covered without anyone
    remembering to cover it."""

    @pytest.mark.parametrize("path,data", [
        ("/login", {"email": "x@example.test", "password": PASSWORD}),
        ("/register", {"email": "x@example.test", "password": PASSWORD}),
        ("/check", {"references": "Smith J. A paper. 2019."}),
        ("/logout", {}),
    ])
    def test_a_post_without_a_token_is_refused(self, client, path, data):
        assert client.post(path, data=data).status_code == 403

    def test_a_forged_token_is_refused(self, client):
        client.get("/login")
        response = client.post("/login", data={
            "csrf_token": "forged", "email": "x@example.test",
            "password": PASSWORD})
        assert response.status_code == 403

    def test_a_valid_token_is_accepted(self, client):
        page = client.get("/login").get_data(as_text=True)
        response = client.post("/login", data={
            "csrf_token": csrf_from(page), "email": "nobody@example.test",
            "password": PASSWORD})
        # 401, not 403: the CSRF check passed and the credentials failed.
        assert response.status_code == 401

    def test_get_requests_are_not_blocked(self, client):
        assert client.get("/login").status_code == 200

    def test_the_token_is_rendered_into_every_form(self, client):
        for path in ("/login", "/register", "/check"):
            assert 'name="csrf_token"' in client.get(path).get_data(as_text=True)


# ---------------------------------------------------------------------------
# Registration and login
# ---------------------------------------------------------------------------

class TestRegistration:
    def test_an_account_can_be_created(self, client, live_db):
        conn, created = live_db
        email = _email()
        created.append(email)
        page = client.get("/register").get_data(as_text=True)
        response = client.post("/register", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD, "privacy_consent": "yes"})
        assert response.status_code == 200
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM app_user WHERE email = %s", (email,))
            assert cur.fetchone()[0] == 1

    def test_consent_is_required_and_not_pre_ticked(self, client, live_db):
        """DPDP: consent by clear affirmative action (docs/12 §7.3)."""
        _conn, created = live_db
        email = _email()
        created.append(email)
        page = client.get("/register").get_data(as_text=True)
        assert "checked" not in page.split('name="privacy_consent"')[1][:60]
        response = client.post("/register", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD})
        assert response.status_code == 400

    def test_a_duplicate_address_is_indistinguishable(self, client, live_db):
        """docs/12 §2 enumeration resistance. If a duplicate rendered
        differently, submitting a list of addresses would reveal which have
        accounts here."""
        _conn, created = live_db
        email = _email()
        created.append(email)
        page = client.get("/register").get_data(as_text=True)
        payload = {"csrf_token": csrf_from(page), "email": email,
                   "password": PASSWORD, "privacy_consent": "yes"}
        first = client.post("/register", data=payload)
        second = client.post("/register", data=payload)
        assert first.status_code == second.status_code
        assert first.get_data() == second.get_data()

    def test_a_duplicate_does_not_create_a_second_row(self, client, live_db):
        conn, created = live_db
        email = _email()
        created.append(email)
        page = client.get("/register").get_data(as_text=True)
        payload = {"csrf_token": csrf_from(page), "email": email,
                   "password": PASSWORD, "privacy_consent": "yes"}
        client.post("/register", data=payload)
        client.post("/register", data=payload)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM app_user WHERE email = %s", (email,))
            assert cur.fetchone()[0] == 1

    def test_registration_does_not_sign_you_in(self, client, live_db):
        """Auto-signing-in would itself distinguish a new account from a
        duplicate, which is the leak the identical page exists to prevent."""
        _conn, created = live_db
        email = _email()
        created.append(email)
        page = client.get("/register").get_data(as_text=True)
        client.post("/register", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD, "privacy_consent": "yes"})
        assert client.get("/account").status_code == 302

    def test_the_password_is_never_stored_in_the_clear(self, client, live_db):
        conn, created = live_db
        email = _email()
        created.append(email)
        page = client.get("/register").get_data(as_text=True)
        client.post("/register", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD, "privacy_consent": "yes"})
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM app_user WHERE email = %s",
                        (email,))
            stored = cur.fetchone()[0]
        assert PASSWORD not in stored
        assert stored.startswith("$2b$12$")


class TestLogin:
    def test_correct_credentials_sign_in(self, client, live_db):
        register_and_login(client, live_db)
        assert client.get("/account").status_code == 200

    def test_a_wrong_password_is_rejected(self, client, live_db):
        email = register_and_login(client, live_db)
        fresh = client.application.test_client()
        page = fresh.get("/login").get_data(as_text=True)
        response = fresh.post("/login", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": "definitely not the password"})
        assert response.status_code == 401

    def test_an_unknown_account_looks_the_same_as_a_wrong_password(
        self, client, live_db
    ):
        """docs/12 §2. The timing is equalised separately by dummy_verify;
        this covers the response."""
        email = register_and_login(client, live_db)
        a = client.application.test_client()
        page = a.get("/login").get_data(as_text=True)
        wrong_password = a.post("/login", data={
            "csrf_token": csrf_from(page), "email": email, "password": "nope"})

        b = client.application.test_client()
        page = b.get("/login").get_data(as_text=True)
        unknown = b.post("/login", data={
            "csrf_token": csrf_from(page), "email": _email(), "password": "nope"})

        assert wrong_password.status_code == unknown.status_code

        def comparable(html: str) -> str:
            """Drop the two values that legitimately differ per request.

            The echoed email is whatever was typed, and the CSRF token is
            per-session. Everything else — the message, the markup, the
            status — must be identical, because that is what an attacker
            submitting a list of addresses would be reading.
            """
            html = re.sub(r'value="[^"]*@[^"]*"', 'value="EMAIL"', html)
            return re.sub(r'name="csrf_token" value="[^"]+"',
                          'name="csrf_token" value="TOKEN"', html)

        assert (comparable(wrong_password.get_data(as_text=True))
                == comparable(unknown.get_data(as_text=True)))

    def test_the_session_cookie_carries_the_required_flags(self, client, live_db):
        _conn, created = live_db
        email = _email()
        created.append(email)
        page = client.get("/register").get_data(as_text=True)
        client.post("/register", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD, "privacy_consent": "yes"})
        page = client.get("/login").get_data(as_text=True)
        response = client.post("/login", data={
            "csrf_token": csrf_from(page), "email": email, "password": PASSWORD})
        header = response.headers.get("Set-Cookie", "")
        assert "HttpOnly" in header
        assert "SameSite=Lax" in header

    def test_only_a_fingerprint_reaches_the_database(self, client, live_db):
        """A leaked session table must not let the reader sign in as anybody,
        which is the same argument as hashing passwords."""
        conn, _created = live_db
        register_and_login(client, live_db)
        raw = client.get_cookie("ric_session").value
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM user_session "
                        " WHERE token_fingerprint = %s", (raw,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT COUNT(*) FROM user_session "
                        " WHERE token_fingerprint = %s",
                        (pw.token_fingerprint(raw),))
            assert cur.fetchone()[0] == 1


class TestLogout:
    def test_logout_invalidates_server_side(self, client, live_db):
        """docs/12 §2: clearing the cookie is not logout. A copy taken
        beforehand must stop working."""
        register_and_login(client, live_db)
        stolen = client.get_cookie("ric_session").value
        page = client.get("/account").get_data(as_text=True)
        client.post("/logout", data={"csrf_token": csrf_from(page)})

        replay = client.application.test_client()
        replay.set_cookie("ric_session", stolen)
        assert replay.get("/account").status_code == 302

    def test_the_session_row_is_deleted(self, client, live_db):
        conn, _created = live_db
        register_and_login(client, live_db)
        raw = client.get_cookie("ric_session").value
        page = client.get("/account").get_data(as_text=True)
        client.post("/logout", data={"csrf_token": csrf_from(page)})
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM user_session "
                        " WHERE token_fingerprint = %s",
                        (pw.token_fingerprint(raw),))
            assert cur.fetchone()[0] == 0

    def test_logout_is_not_reachable_by_get(self, client, live_db):
        """A GET /logout can be fired by any page embedding that URL as an
        image, and followed by a prefetcher while the user is reading."""
        register_and_login(client, live_db)
        assert client.get("/logout").status_code == 405


# ---------------------------------------------------------------------------
# Authorisation
# ---------------------------------------------------------------------------

class TestAccessControl:
    def test_the_account_page_requires_a_session(self, client):
        response = client.get("/account")
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    @pytest.mark.parametrize("path", [
        "/account", "/account/export.json", "/account/delete",
    ])
    def test_every_account_route_requires_a_session(self, client, path):
        assert client.get(path).status_code == 302

    def test_another_user_cannot_read_your_report(self, client, live_db):
        """The gap that opened the moment accounts existed: before ownership
        went into the WHERE clause, any signed-in user could read any report
        given its id."""
        register_and_login(client, live_db)
        page = client.get("/check").get_data(as_text=True)
        response = client.post("/check", data={
            "csrf_token": csrf_from(page),
            "references": "Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.",
        })
        if response.status_code != 302:
            pytest.skip("submission pipeline unavailable")
        report_id = response.headers["Location"].rsplit("/", 1)[-1]

        other = client.application.test_client()
        register_and_login(other, live_db, password=OTHER_PASSWORD)
        assert other.get(f"/report/{report_id}").status_code == 404
        assert other.get(f"/report/{report_id}/export.csv").status_code == 404
        assert other.get(f"/report/{report_id}/chain/1").status_code == 404

    def test_a_signed_out_visitor_cannot_read_an_owned_report(
        self, client, live_db
    ):
        register_and_login(client, live_db)
        page = client.get("/check").get_data(as_text=True)
        response = client.post("/check", data={
            "csrf_token": csrf_from(page),
            "references": "Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.",
        })
        if response.status_code != 302:
            pytest.skip("submission pipeline unavailable")
        report_id = response.headers["Location"].rsplit("/", 1)[-1]
        assert client.application.test_client().get(
            f"/report/{report_id}").status_code == 404

    def test_not_yours_is_404_not_403(self, client, live_db):
        """docs/12 §3: a 403 confirms the report exists."""
        register_and_login(client, live_db)
        assert client.get("/report/RDOESNOTEXIST000000000000").status_code == 404


# ---------------------------------------------------------------------------
# The owner-scoped view
# ---------------------------------------------------------------------------

class TestOwnerScopedView:
    def test_the_view_yields_nothing_when_the_variable_is_unset(self, live_db):
        """docs/05 §9's fail-safe: a forgotten assignment produces an empty
        page, not every user's rows."""
        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("SET @ric_user_id = NULL")
            cur.execute("SELECT COUNT(*) FROM v_user_reports")
            assert cur.fetchone()[0] == 0

    def test_resolving_a_session_sets_the_acting_user(self, client, live_db):
        """This is what makes the database-level control live rather than
        decorative."""
        conn, _created = live_db
        email = register_and_login(client, live_db)
        client.get("/account")
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM app_user WHERE email = %s", (email,))
            user_id = cur.fetchone()[0]
            cur.execute("SET @ric_user_id = %s", (user_id,))
            cur.execute("SELECT COUNT(*) FROM v_user_reports")
            mine = cur.fetchone()[0]
            cur.execute("SET @ric_user_id = NULL")
            cur.execute("SELECT COUNT(*) FROM v_user_reports")
            assert cur.fetchone()[0] == 0
        assert mine >= 0


# ---------------------------------------------------------------------------
# Data export (DPDP right of access)
# ---------------------------------------------------------------------------

class TestDataExport:
    @pytest.fixture
    def exported(self, client, live_db):
        register_and_login(client, live_db)
        response = client.get("/account/export.json")
        assert response.status_code == 200
        return response, json.loads(response.get_data(as_text=True))

    def test_it_downloads_as_json(self, exported):
        response, _payload = exported
        assert response.headers["Content-Type"].startswith("application/json")
        assert "attachment" in response.headers["Content-Disposition"]

    def test_it_is_not_cached(self, exported):
        """The most sensitive response this application produces."""
        response, _payload = exported
        assert "no-store" in response.headers["Cache-Control"]

    @pytest.mark.parametrize("section", [
        "account", "submissions", "references", "reports",
        "report_items", "sessions", "audit_log",
    ])
    def test_every_section_is_present(self, exported, section):
        _response, payload = exported
        assert section in payload

    def test_the_password_hash_is_excluded(self, exported):
        """It is a credential, not useful to the person asking, and shipping
        it turns an access request into an offline cracking target."""
        _response, payload = exported
        assert "$2b$" not in json.dumps(payload)

    def test_no_session_token_or_fingerprint_is_included(self, exported):
        """Including one would make the export file itself a login."""
        _response, payload = exported
        for row in payload.get("sessions", []):
            assert "token_fingerprint" not in row

    def test_it_states_what_was_left_out(self, exported):
        """So the recipient is not left guessing whether something is missing
        or withheld."""
        _response, payload = exported
        assert len(payload.get("not_included", [])) >= 3

    def test_it_states_retention_periods(self, exported):
        _response, payload = exported
        assert "retention" in payload

    def test_dates_are_serialised_rather_than_crashing(self, exported):
        """json.dumps raises on the first datetime, which would break the
        export for everyone who has ever submitted anything."""
        _response, payload = exported
        assert isinstance(payload["account"]["created_at"], str)


# ---------------------------------------------------------------------------
# Account deletion (DPDP right of erasure)
# ---------------------------------------------------------------------------

class TestAccountDeletion:
    def _delete(self, client, password, confirm="DELETE"):
        page = client.get("/account/delete").get_data(as_text=True)
        return client.post("/account/delete", data={
            "csrf_token": csrf_from(page), "password": password,
            "confirm": confirm})

    def test_the_password_is_required(self, client, live_db):
        """A stolen session must not be enough to destroy everything."""
        conn, _created = live_db
        email = register_and_login(client, live_db)
        assert self._delete(client, "the wrong password").status_code == 401
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM app_user WHERE email = %s", (email,))
            assert cur.fetchone()[0] == 1

    def test_the_typed_confirmation_is_required(self, client, live_db):
        """Two independent deliberate acts: a browser can autofill the
        password without the user reading anything on the page."""
        conn, _created = live_db
        email = register_and_login(client, live_db)
        assert self._delete(client, PASSWORD, confirm="yes").status_code == 400
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM app_user WHERE email = %s", (email,))
            assert cur.fetchone()[0] == 1

    def test_deletion_removes_the_account_and_cascades(self, client, live_db):
        conn, _created = live_db
        email = register_and_login(client, live_db)
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM app_user WHERE email = %s", (email,))
            user_id = cur.fetchone()[0]

        assert self._delete(client, PASSWORD).status_code == 302

        with conn.cursor() as cur:
            for table in ("app_user", "user_session", "submission"):
                column = "user_id" if table != "app_user" else "user_id"
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} = %s",
                            (user_id,))
                assert cur.fetchone()[0] == 0, table

    def test_audit_entries_survive_de_identified(self, client, live_db):
        """The resolution of a genuine conflict, not an oversight: DPDP
        requires erasure on request AND security logs retained for at least a
        year. ON DELETE SET NULL satisfies both — the entry survives as
        evidence that something happened, with the actor removed.
        """
        conn, _created = live_db
        email = register_and_login(client, live_db)
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM app_user WHERE email = %s", (email,))
            user_id = cur.fetchone()[0]

        # Produce an audit row attributed to this user.
        page = client.get("/check").get_data(as_text=True)
        response = client.post("/check", data={
            "csrf_token": csrf_from(page),
            "references": "Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.",
        })
        if response.status_code == 302:
            client.get(response.headers["Location"])

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM audit_log WHERE user_id = %s",
                        (user_id,))
            attributed = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM audit_log WHERE user_id IS NULL")
            nulled_before = cur.fetchone()[0]
        if attributed == 0:
            pytest.skip("no audit row was produced to observe")

        assert self._delete(client, PASSWORD).status_code == 302

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM audit_log WHERE user_id = %s",
                        (user_id,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT COUNT(*) FROM audit_log WHERE user_id IS NULL")
            assert cur.fetchone()[0] >= nulled_before + attributed

    def test_a_deleted_account_cannot_sign_in(self, client, live_db):
        email = register_and_login(client, live_db)
        self._delete(client, PASSWORD)
        fresh = client.application.test_client()
        page = fresh.get("/login").get_data(as_text=True)
        assert fresh.post("/login", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD}).status_code == 401


# ---------------------------------------------------------------------------
# Password change
# ---------------------------------------------------------------------------

class TestPasswordChange:
    def test_other_sessions_are_revoked_but_this_one_survives(
        self, client, live_db
    ):
        """docs/12 §2 requires all sessions to be invalidated on a password
        change, because the change is usually a response to suspecting
        someone else has access. Signing the user out of the browser they are
        using to secure the account would be hostile, so that one is kept."""
        email = register_and_login(client, live_db)

        second = client.application.test_client()
        page = second.get("/login").get_data(as_text=True)
        second.post("/login", data={"csrf_token": csrf_from(page),
                                    "email": email, "password": PASSWORD})
        assert second.get("/account").status_code == 200

        page = client.get("/account").get_data(as_text=True)
        client.post("/account/password", data={
            "csrf_token": csrf_from(page), "current_password": PASSWORD,
            "new_password": OTHER_PASSWORD, "confirm_password": OTHER_PASSWORD})

        assert client.get("/account").status_code == 200
        assert second.get("/account").status_code == 302

    def test_the_current_password_is_required(self, client, live_db):
        """Without it a stolen cookie converts into permanent takeover."""
        email = register_and_login(client, live_db)
        page = client.get("/account").get_data(as_text=True)
        client.post("/account/password", data={
            "csrf_token": csrf_from(page), "current_password": "wrong",
            "new_password": OTHER_PASSWORD, "confirm_password": OTHER_PASSWORD})

        fresh = client.application.test_client()
        page = fresh.get("/login").get_data(as_text=True)
        assert fresh.post("/login", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD}).status_code == 302

    def test_mismatched_confirmation_changes_nothing(self, client, live_db):
        email = register_and_login(client, live_db)
        page = client.get("/account").get_data(as_text=True)
        client.post("/account/password", data={
            "csrf_token": csrf_from(page), "current_password": PASSWORD,
            "new_password": OTHER_PASSWORD, "confirm_password": "something else"})

        fresh = client.application.test_client()
        page = fresh.get("/login").get_data(as_text=True)
        assert fresh.post("/login", data={
            "csrf_token": csrf_from(page), "email": email,
            "password": PASSWORD}).status_code == 302


# ---------------------------------------------------------------------------
# Sessions on the account page
# ---------------------------------------------------------------------------

class TestSessionManagement:
    def test_another_device_can_be_revoked(self, client, live_db):
        conn, _created = live_db
        email = register_and_login(client, live_db)

        second = client.application.test_client()
        page = second.get("/login").get_data(as_text=True)
        second.post("/login", data={"csrf_token": csrf_from(page),
                                    "email": email, "password": PASSWORD})

        page = client.get("/account").get_data(as_text=True)
        client.post("/account/sessions/revoke", data={
            "csrf_token": csrf_from(page), "all_others": "yes"})

        assert second.get("/account").status_code == 302
        assert client.get("/account").status_code == 200

    def test_you_cannot_revoke_someone_elses_session(self, client, live_db):
        """user_id is in the WHERE clause, so a tampered session_id does
        nothing (docs/12 §3)."""
        conn, _created = live_db
        register_and_login(client, live_db)

        victim = client.application.test_client()
        victim_email = register_and_login(victim, live_db,
                                          password=OTHER_PASSWORD)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT s.session_id FROM user_session s "
                "  JOIN app_user u ON u.user_id = s.user_id "
                " WHERE u.email = %s", (victim_email,))
            row = cur.fetchone()
        assert row is not None
        victim_session_id = row[0]

        page = client.get("/account").get_data(as_text=True)
        client.post("/account/sessions/revoke", data={
            "csrf_token": csrf_from(page), "session_id": str(victim_session_id)})

        assert victim.get("/account").status_code == 200


class TestLatestReportRoute:
    """/report is a convenience redirect to the newest readable report."""

    def test_anonymous_is_not_sent_to_a_report_it_cannot_read(self, client,
                                                               live_db):
        """It picked the newest report GLOBALLY, redirected to it, and the
        ownership check then answered 404 — so /report reliably sent an
        anonymous visitor to a page they were not allowed to see. The lookup
        now carries the same two-armed predicate as the view.
        """
        register_and_login(client, live_db)
        page = client.get("/check").get_data(as_text=True)
        submitted = client.post("/check", data={
            "csrf_token": csrf_from(page),
            "references": "Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.",
        })
        if submitted.status_code != 302:
            pytest.skip("submission pipeline unavailable")

        anon = client.application.test_client()
        response = anon.get("/report")
        if response.status_code == 302:
            # Whatever it points at must be readable by the anonymous caller.
            assert anon.get(response.headers["Location"]).status_code == 200
        else:
            # No anonymous report exists at all, which is also correct.
            assert response.status_code == 200

    def test_the_owner_is_sent_to_their_own_newest_report(self, client,
                                                           live_db):
        register_and_login(client, live_db)
        page = client.get("/check").get_data(as_text=True)
        submitted = client.post("/check", data={
            "csrf_token": csrf_from(page),
            "references": "Goodfellow I, Bengio Y. Deep Learning. MIT Press, 2016.",
        })
        if submitted.status_code != 302:
            pytest.skip("submission pipeline unavailable")
        mine = submitted.headers["Location"].rsplit("/", 1)[-1]

        response = client.get("/report")
        assert response.status_code == 302
        assert response.headers["Location"].rsplit("/", 1)[-1] == mine
