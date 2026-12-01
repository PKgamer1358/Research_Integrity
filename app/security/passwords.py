"""Password hashing and policy (docs/12 §2, DECISIONS.md S1/S2).

bcrypt at cost 12, which DECISIONS.md S1 fixed. Measured on the development
machine at roughly 370 ms per hash and per verify — deliberately slow, and the
reason login needs throttling (docs/12 §2): each attempt costs the server a
third of a second of CPU whether or not the password is right.

NOTHING HERE MAY BE LOGGED. docs/12 §7.2 names passwords, hashes and tokens
explicitly, so this module raises and returns values but never logs them, and
no caller should either.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

import bcrypt

# DECISIONS.md S1.
BCRYPT_COST = 12

# DECISIONS.md S2: minimum 12 characters, and deliberately NO composition
# rules. docs/12 §2 is explicit that length beats character classes, and
# "must contain a symbol" mostly produces Password1! — which is both harder to
# remember and trivially guessable.
MIN_PASSWORD_LENGTH = 12

# An upper bound exists only to stop a megabyte of input reaching the hash
# function. It is far above any real passphrase.
MAX_PASSWORD_LENGTH = 1024

# The most common passwords, for the check docs/12 §2 requires. A deliberately
# small embedded list rather than a 100k-line file: these cover the
# overwhelming majority of real-world credential-stuffing attempts, and the
# 12-character minimum already excludes most of the classic set.
#
# EVERY ENTRY IS AT LEAST MIN_PASSWORD_LENGTH LONG, and a test asserts it.
# The length check runs first in validate_password, so a shorter entry can
# never be reached — it is dead weight that makes the list look like it was
# copied from somewhere without checking which half applies here. "password",
# "qwerty" and "123456789" were in this list for exactly that reason and have
# been removed; what remains are the ones people actually choose when told to
# use twelve characters.
COMMON_PASSWORDS = frozenset({
    "123456789012", "1234567890123", "password1234", "passwordpassword",
    "password12345", "qwertyuiop123", "1q2w3e4r5t6y", "letmein12345",
    "iloveyou1234", "welcome12345", "admin1234567", "administrator",
    "football1234", "baseball1234", "trustno1no1no", "monkey123456",
    "dragon123456", "sunshine1234", "princess1234", "qazwsxedcrfv",
    "asdfghjkl123", "zxcvbnm12345", "111111111111", "000000000000",
    "aaaaaaaaaaaa", "abcdefghijkl", "abcd1234abcd", "1234qwerasdf",
    "passw0rd1234", "p@ssw0rd1234", "changeme1234", "secret123456",
    "research1234", "university12", "student12345", "thisismypassword",
    "correcthorsebatterystaple",  # the xkcd example, now a common choice
})


class PasswordPolicyError(ValueError):
    """Raised when a password fails policy. The message is shown to the user."""


def validate_password(password: str, *, email: str | None = None) -> None:
    """Raise PasswordPolicyError if `password` is not acceptable.

    Checks are ordered so the message a user sees names the most useful
    problem first, rather than the first one a loop happens to hit.
    """
    if password is None or not isinstance(password, str):
        raise PasswordPolicyError("Enter a password.")

    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Use at least {MIN_PASSWORD_LENGTH} characters. "
            "A short phrase of ordinary words is both stronger and easier to "
            "remember than a short password with symbols in it."
        )

    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(
            f"Keep it under {MAX_PASSWORD_LENGTH} characters."
        )

    if password.strip() == "":
        raise PasswordPolicyError("A password of only spaces will not do.")

    folded = password.strip().casefold()
    if folded in COMMON_PASSWORDS:
        raise PasswordPolicyError(
            "That is one of the most commonly used passwords, so it is "
            "among the first things an attacker tries. Choose something else."
        )

    # A password equal to the email, or to its local part, survives every
    # length rule and is the first thing anyone guesses for a known account.
    if email:
        candidates = {email.casefold(), email.split("@")[0].casefold()}
        if folded in candidates:
            raise PasswordPolicyError(
                "Your password cannot be your email address."
            )


def _prehash(password: str) -> bytes:
    """SHA-256 then base64, so bcrypt never sees more than 44 bytes.

    THIS IS NOT BELT-AND-BRACES, it fixes a real defect. bcrypt silently
    truncates its input at 72 bytes, so without this step

        "a" * 72 + "DIFFERENT"

    verifies successfully against a hash of "a" * 72 — anything past the 72nd
    byte is ignored. DECISIONS.md S2 sets no maximum length and docs/12 §2
    actively steers users toward long passphrases, so passwords over 72 bytes
    are expected rather than hypothetical, and a user who typed a 90-character
    sentence would be protected by only its first 72.

    base64 of the digest rather than the raw digest, because bcrypt also
    treats a NUL byte as a string terminator and a raw SHA-256 digest contains
    one about 12% of the time — which would truncate the input again.

    The same construction is used by passlib and Django for the same reasons.
    """
    digest = hashlib.sha256(password.encode("utf-8")).digest()
    return base64.b64encode(digest)


def hash_password(password: str) -> str:
    """Hash a password for storage. Returns the full modular-crypt string."""
    hashed = bcrypt.hashpw(_prehash(password),
                           bcrypt.gensalt(rounds=BCRYPT_COST))
    return hashed.decode("ascii")


def verify_password(password: str, stored_hash: str | None) -> bool:
    """Check a password against a stored hash, in constant time.

    Returns False rather than raising on a malformed or missing hash, so a
    corrupt row behaves as a failed login instead of a 500 that tells an
    attacker the account exists.
    """
    if not stored_hash or not password:
        return False
    try:
        return bcrypt.checkpw(_prehash(password),
                              stored_hash.encode("ascii"))
    except (ValueError, TypeError):
        return False


def dummy_verify() -> None:
    """Burn one bcrypt verification against a throwaway hash.

    Called when a login names an account that does not exist. Without it a
    missing account returns in under a millisecond while a real one takes
    ~370 ms, and that difference is a reliable account-existence oracle —
    which defeats the enumeration resistance docs/12 §2 requires at exactly
    the point it matters most.
    """
    bcrypt.checkpw(_prehash("timing-equaliser"), _DUMMY_HASH)


# Computed once at import, not per call: generating it per call would double
# the work and make the equaliser slower than the real path, which is the same
# oracle in reverse.
_DUMMY_HASH = bcrypt.hashpw(_prehash("timing-equaliser"),
                            bcrypt.gensalt(rounds=BCRYPT_COST))


def new_session_token() -> str:
    """A session token with 256 bits of entropy.

    token_urlsafe, not uuid4: a session token is a credential, and uuid4
    carries 122 bits from a generator that is not documented to be
    cryptographically secure on every platform.
    """
    return secrets.token_urlsafe(32)


def token_fingerprint(token: str) -> str:
    """The SHA-256 of a session token, which is what gets stored.

    The database holds a fingerprint rather than the token itself for the same
    reason it holds a password hash rather than a password: a leaked session
    table should not let the reader log in as anybody. Lookup is by
    fingerprint, so the raw token exists only in the user's cookie.

    Plain SHA-256 rather than bcrypt, deliberately. The token is 256 bits of
    random data, so there is no dictionary to attack and no need for a slow
    hash — and this runs on every authenticated request, where 370 ms would be
    unacceptable.
    """
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def tokens_equal(left: str, right: str) -> bool:
    """Constant-time comparison, for CSRF tokens and the like.

    Two empty values are NOT equal here. compare_digest("", "") is True,
    which is correct as arithmetic and wrong as an authorisation primitive:
    "neither side presented a token" must never read as "the tokens match".
    Callers do guard against empties, but a primitive that fails safe on its
    own does not depend on every caller remembering to.
    """
    if not left or not right:
        return False
    return hmac.compare_digest(str(left), str(right))
