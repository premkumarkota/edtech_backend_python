"""
Email via Mailgun's HTTP API (same integration as LuxeHome's backend).

Mailgun wants a multipart form: from / to / subject / html / text, plus
`attachment` files. Auth is HTTP Basic with user "api" and the API key as
the password. Sync httpx because the rest of this backend is sync; callers
run it from a background task so a request never waits on Mailgun.
"""
from __future__ import annotations

import logging

import httpx

from app.config import settings

log = logging.getLogger(__name__)


class EmailError(Exception):
    """Mailgun refused or could not be reached. The message is safe to show
    to admins (it never contains the API key)."""


def is_configured() -> bool:
    return bool(settings.MAILGUN_API_KEY and settings.MAILGUN_DOMAIN)


def send_email(
    *,
    to: str,
    subject: str,
    html: str,
    text: str,
    attachments: list[tuple[str, bytes, str]] | None = None,
) -> str:
    """Send one email. `attachments` = [(filename, bytes, mime_type)].
    Returns Mailgun's message id. Raises EmailError on any failure."""
    if not is_configured():
        raise EmailError("Email is not configured (MAILGUN_API_KEY / MAILGUN_DOMAIN)")

    url = f"{settings.MAILGUN_BASE_URL.rstrip('/')}/v3/{settings.MAILGUN_DOMAIN}/messages"
    data = {
        "from": settings.MAILGUN_FROM,
        "to": to,
        "subject": subject,
        "html": html,
        "text": text,
        "h:Reply-To": settings.INVOICE_SUPPORT_EMAIL,
    }
    files = [
        ("attachment", (name, content, mime))
        for name, content, mime in (attachments or [])
    ]
    try:
        with httpx.Client(timeout=20) as client:
            res = client.post(
                url,
                auth=("api", settings.MAILGUN_API_KEY),
                data=data,
                files=files or None,
            )
    except httpx.HTTPError as exc:
        raise EmailError(f"Could not reach Mailgun: {type(exc).__name__}") from exc

    if res.status_code != 200:
        # 401 = wrong key, 403/404 = wrong domain or region, 400 = bad address.
        detail = res.text[:300]
        log.warning("Mailgun %s: %s", res.status_code, detail)
        raise EmailError(f"Mailgun error {res.status_code}: {detail}")
    try:
        return res.json().get("id", "")
    except ValueError:
        return ""
