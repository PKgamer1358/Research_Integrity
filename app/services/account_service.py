"""The account page, data export and account deletion (docs/12 §7.3).

These are DPDP data-subject rights made self-service rather than a manual
scramble: access (export), and erasure (delete). docs/12 §7.3 requires a
response within 90 days; doing it in the UI means the answer is immediate and
nobody has to run a query by hand against production.

Holds no SQL; it orchestrates user_repo.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.services.auth_service import SESSION_IDLE_DAYS

logger = logging.getLogger(__name__)

EXPORT_FORMAT_VERSION = "1"

# What the export deliberately leaves out, stated in the file itself so the
# recipient is not left guessing whether something is missing or withheld.
EXPORT_EXCLUSIONS = [
    "Your password hash. It is a credential, not useful to you, and shipping "
    "it in a downloadable file would turn an access request into an offline "
    "cracking target.",
    "Session tokens. The export lists when and roughly from where you signed "
    "in, but not the tokens themselves — including one would make this file "
    "itself usable as a login.",
    "Uploaded manuscripts. These are deleted within 24 hours of extraction "
    "and never retained, so there is nothing held to export.",
    "Raw upstream API responses. These are public bibliographic records "
    "about papers, held for 90 days for reprocessing, and are not personal "
    "data about you.",
]


@dataclass
class SessionView:
    """One live session, for the account page's device list."""

    session_id: int
    created_at: datetime | None
    last_seen_at: datetime | None
    absolute_expires_at: datetime | None
    user_agent: str | None
    is_current: bool = False

    @property
    def device_label(self) -> str:
        """A readable guess at the device, from the user-agent.

        Client-supplied and therefore never used for a decision — it exists
        so a user can recognise their own sessions and notice one they do not
        recognise. Deliberately coarse: pretending to know the exact browser
        version would imply a precision the string does not support.
        """
        agent = (self.user_agent or "").lower()
        if not agent:
            return "Unknown device"
        if "android" in agent:
            platform = "Android"
        elif "iphone" in agent or "ipad" in agent:
            platform = "iOS"
        elif "windows" in agent:
            platform = "Windows"
        elif "mac os" in agent or "macintosh" in agent:
            platform = "macOS"
        elif "linux" in agent:
            platform = "Linux"
        else:
            platform = "Unknown platform"

        if "edg/" in agent:
            browser = "Edge"
        elif "chrome" in agent and "chromium" not in agent:
            browser = "Chrome"
        elif "firefox" in agent:
            browser = "Firefox"
        elif "safari" in agent:
            browser = "Safari"
        else:
            browser = "Unknown browser"
        return f"{browser} on {platform}"


@dataclass
class AccountView:
    """Everything the account page needs."""

    public_id: str
    email: str
    display_name: str | None
    role: str
    is_email_verified: bool
    created_at: datetime | None
    last_login_at: datetime | None

    submission_count: int = 0
    report_count: int = 0
    reference_count: int = 0
    latest_report_public_id: str | None = None
    latest_report_at: datetime | None = None

    sessions: list[SessionView] = field(default_factory=list)

    @property
    def other_session_count(self) -> int:
        return sum(1 for s in self.sessions if not s.is_current)

    @property
    def has_data_to_export(self) -> bool:
        return self.submission_count > 0


def load_account(conn, user, *, current_session_id: int | None = None
                 ) -> AccountView | None:
    """Assemble the account page.

    Counts come from the user's own rows, scoped by user_id in SQL.
    """
    from app.repositories import user_repo

    record = user_repo.find_by_id(conn, user.user_id)
    if record is None:
        return None

    submissions = user_repo.export_submissions(conn, user.user_id)
    reports = user_repo.export_reports(conn, user.user_id)
    references = user_repo.export_references(conn, user.user_id)

    latest = max(reports, key=lambda r: r["created_at"]) if reports else None

    sessions = [
        SessionView(
            session_id=int(row["session_id"]),
            created_at=row.get("created_at"),
            last_seen_at=row.get("last_seen_at"),
            absolute_expires_at=row.get("absolute_expires_at"),
            user_agent=row.get("user_agent"),
            is_current=(current_session_id is not None
                        and int(row["session_id"]) == int(current_session_id)),
        )
        for row in user_repo.sessions_for_user(conn, user.user_id,
                                               idle_days=SESSION_IDLE_DAYS)
    ]

    return AccountView(
        public_id=record["public_id"],
        email=record["email"],
        display_name=record.get("display_name"),
        role=record.get("role") or "user",
        is_email_verified=bool(record.get("is_email_verified")),
        created_at=record.get("created_at"),
        last_login_at=record.get("last_login_at"),
        submission_count=len(submissions),
        report_count=len(reports),
        reference_count=len(references),
        latest_report_public_id=(latest or {}).get("report_public_id"),
        latest_report_at=(latest or {}).get("created_at"),
        sessions=sessions,
    )


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    """Convert database types JSON cannot represent.

    Dates become ISO 8601 strings and Decimals become floats. Without this
    json.dumps raises on the first datetime, which would make the export fail
    for every user who has ever submitted anything — i.e. everyone who has a
    reason to use it.
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    raise TypeError(f"not JSON-serialisable: {type(value).__name__}")


def _parse_details(raw: Any) -> Any:
    """Return details_json as a nested object rather than a string.

    The column holds JSON. Passing it through as text would give the
    recipient a string containing escaped JSON — technically complete,
    practically unusable without a second parse.
    """
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def build_export(conn, user) -> dict:
    """Assemble the full data-subject export for one account.

    Every query is scoped by user_id in SQL (docs/12 §3). Nothing here filters
    a wider result set down afterwards, because that is the pattern that
    leaks the first time someone edits it.
    """
    from app.repositories import user_repo

    account = user_repo.export_account(conn, user.user_id)
    if account is None:
        raise ValueError("account not found")

    items = user_repo.export_report_items(conn, user.user_id)
    for item in items:
        item["details_json"] = _parse_details(item.get("details_json"))

    return {
        "export_format_version": EXPORT_FORMAT_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "generated_by": "Research Integrity Checker",
        "about_this_file": (
            "Everything this service holds that relates to your account, "
            "exported under your right of access. One object per table."
        ),
        "not_included": EXPORT_EXCLUSIONS,
        "retention": {
            "reports_and_references": "12 months from creation",
            "uploaded_files": "deleted within 24 hours of extraction",
            "audit_log": "1 year",
            "account_and_email": "until you delete your account",
        },
        "account": account,
        "submissions": user_repo.export_submissions(conn, user.user_id),
        "references": user_repo.export_references(conn, user.user_id),
        "reports": user_repo.export_reports(conn, user.user_id),
        "report_items": items,
        "sessions": user_repo.export_sessions(conn, user.user_id),
        "audit_log": user_repo.export_audit_log(conn, user.user_id),
    }


def export_to_json(conn, user) -> str:
    """The export as formatted JSON text.

    indent=2 and ensure_ascii=False on purpose: the person receiving this
    should be able to read it. ensure_ascii=False keeps an accented author
    name as itself rather than as \\u00f1 escapes, which matters when the
    whole point is showing someone their own data.
    """
    return json.dumps(
        build_export(conn, user),
        default=_jsonable, indent=2, ensure_ascii=False, sort_keys=False,
    )


# ---------------------------------------------------------------------------
# Deletion
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DeletionPreview:
    """What deleting this account will destroy, shown before confirming."""

    submissions: int
    reports: int
    references: int
    sessions: int

    @property
    def total_rows(self) -> int:
        return (self.submissions + self.reports + self.references
                + self.sessions)


def deletion_preview(conn, user) -> DeletionPreview:
    """Count what will go, so the confirmation is specific.

    "This cannot be undone" is easy to click past. "This deletes 3
    submissions and 3 reports" is not, and it is also how a user notices they
    are about to delete the wrong account.
    """
    from app.repositories import user_repo

    return DeletionPreview(
        submissions=len(user_repo.export_submissions(conn, user.user_id)),
        reports=len(user_repo.export_reports(conn, user.user_id)),
        references=len(user_repo.export_references(conn, user.user_id)),
        sessions=len(user_repo.sessions_for_user(conn, user.user_id,
                                                 idle_days=SESSION_IDLE_DAYS)),
    )


def delete_account(conn, *, user_id: int, password: str) -> None:
    """Erase an account after re-authenticating.

    THE PASSWORD IS REQUIRED even though the user is signed in. Deletion is
    irreversible and destroys everything, so a stolen cookie must not be
    enough to do it — this is the same argument as for changing a password,
    with a worse outcome if it is wrong.

    One DELETE; the schema does the rest. submission.user_id cascades through
    submissions, references, reports, report_items and report_access, and
    user_session cascades too. audit_log.user_id is ON DELETE SET NULL
    instead, which resolves a genuine conflict rather than being an oversight:
    docs/12 §7.3 requires erasure on request AND security logs retained for at
    least a year. SET NULL satisfies both — the entry survives as evidence
    that something happened, with the actor de-identified.

    Raises InvalidCredentials if the password is wrong.
    """
    from app.repositories import user_repo
    from app.services.auth_service import InvalidCredentials
    from app.security.passwords import verify_password

    record = user_repo.find_credentials_by_id(conn, user_id)
    if record is None:
        raise InvalidCredentials()
    if not verify_password(password, record.get("password_hash")):
        raise InvalidCredentials()

    deleted = user_repo.delete_user(conn, user_id)
    if deleted == 0:
        raise ValueError("account not found")

    # Logged WITHOUT the email address — docs/12 §7.2 forbids emails in
    # application logs, and the point of this line is that a deletion
    # happened, which the audit_log row already records properly.
    logger.info("account deleted (user_id redacted from message)")
