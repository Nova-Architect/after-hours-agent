"""Morning digest -- emails the owner everything that came in overnight.

Run it from cron, a Railway scheduled job, or by hand:

    python digest.py           # send it
    python digest.py --dry-run # print it, send nothing, mark nothing

Without this the enquiries sit in a database nobody opens. This is the piece
that turns stored rows into something the business actually acts on.
"""
import argparse
import logging
from datetime import datetime
from html import escape

import requests

import config
import db

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("afterhours.digest")


def pending_enquiries(session) -> list[tuple[db.Enquiry, db.Conversation]]:
    """Every completed enquiry that hasn't been sent yet.

    Keyed on digest_sent_at rather than a time window on purpose. If the job
    fails to run one morning -- server down, cron misconfigured -- yesterday's
    enquiries are still pending and go out with today's. A "last 12 hours"
    query would drop them silently, which is the worst possible failure for a
    system whose entire job is not losing customer enquiries.
    """
    return (
        session.query(db.Enquiry, db.Conversation)
        .join(db.Conversation, db.Enquiry.conversation_id == db.Conversation.id)
        .filter(
            db.Conversation.status == "complete",
            db.Enquiry.digest_sent_at.is_(None),
        )
        .order_by(db.Enquiry.created_at)
        .all()
    )


def render(rows: list[tuple[db.Enquiry, db.Conversation]]) -> tuple[str, str]:
    """Return (subject, html). Flagged enquiries lead -- they need a human."""
    flagged = [r for r in rows if r[0].needs_review]
    subject = f"{len(rows)} after-hours " + ("enquiry" if len(rows) == 1 else "enquiries")
    if flagged:
        subject += f" ({len(flagged)} need review)"

    parts = [
        "<div style=\"font-family:system-ui,sans-serif;max-width:600px\">",
        f"<h2 style=\"margin-bottom:4px\">{escape(config.BUSINESS_NAME)}</h2>",
        f"<p style=\"color:#666;margin-top:0\">Enquiries received while closed"
        f" &mdash; {datetime.now(config.BUSINESS_TIMEZONE):%A %d %B}</p>",
    ]

    for enquiry, convo in sorted(rows, key=lambda r: not r[0].needs_review):
        border = "#d97706" if enquiry.needs_review else "#e5e7eb"
        parts.append(
            f"<div style=\"border-left:3px solid {border};padding:8px 14px;"
            f"margin:14px 0\">"
        )
        if enquiry.needs_review:
            parts.append(
                "<div style=\"color:#d97706;font-size:12px;font-weight:600\">"
                "NEEDS REVIEW &mdash; no clear reason captured</div>"
            )
        # this text comes from strangers, so escape it before it goes in the email
        name = escape(enquiry.caller_name or "Unknown caller")
        parts.append(f"<strong>{name}</strong> &mdash; {escape(convo.caller_number)}<br>")
        parts.append(f"{escape(enquiry.reason or '(not captured)')}<br>")
        parts.append(
            f"<span style=\"color:#666;font-size:13px\">Callback: "
            f"{escape(enquiry.preferred_time or config.NO_TIME_PREFERENCE)}</span>"
        )
        parts.append("</div>")

    parts.append("</div>")
    return subject, "".join(parts)


def send(subject: str, html: str) -> bool:
    """Send via Resend. Returns True only if the provider accepted it."""
    if not config.RESEND_API_KEY or not config.DIGEST_TO_EMAIL:
        log.warning("Email not configured -- printing instead")
        print(f"\nSUBJECT: {subject}\n\n{html}\n")
        return False

    response = requests.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {config.RESEND_API_KEY}"},
        json={
            "from": config.DIGEST_FROM_EMAIL,
            "to": [config.DIGEST_TO_EMAIL],
            "subject": subject,
            "html": html,
        },
        timeout=20,
    )
    if response.status_code >= 300:
        log.error("Resend rejected the digest: %s %s",
                  response.status_code, response.text)
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with db.get_session() as session:
        rows = pending_enquiries(session)
        if not rows:
            log.info("Nothing to send")
            return

        subject, html = render(rows)

        if args.dry_run:
            print(f"SUBJECT: {subject}\n\n{html}")
            return

        # Mark as sent only after the provider accepts. Marking first would
        # mean a failed send silently loses the enquiries forever -- they'd
        # never appear in any future digest.
        if send(subject, html):
            now = db.utcnow()
            for enquiry, _ in rows:
                enquiry.digest_sent_at = now
            session.commit()
            log.info("Sent %d enquiries", len(rows))


if __name__ == "__main__":
    main()
