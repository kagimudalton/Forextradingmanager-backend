"""Best-effort email notifications (payment received / account approved /
refund requested).

Render's FREE tier blocks outbound SMTP, so the recommended route is Brevo's
HTTPS API (port 443, free plan ~300 emails/day). Set on Render:

    BREVO_API_KEY      the API key from Brevo (SMTP & API -> API Keys)
    MAIL_FROM_EMAIL    a sender address you verified in Brevo
    MAIL_FROM_NAME     optional, defaults to "QUANTIS"

SMTP still works as a fallback on paid hosts (or locally). Configure with
environment variables on Render:

    SMTP_HOST   e.g. smtp.gmail.com   (or smtp-relay.brevo.com)
    SMTP_PORT   587 (STARTTLS, default) or 465 (SSL)
    SMTP_USER   the SMTP login (for Gmail: your address)
    SMTP_PASS   the SMTP password (for Gmail: an App Password)
    SMTP_FROM   optional "QUANTIS <you@gmail.com>"; defaults to SMTP_USER

If these aren't set, sending is silently skipped — signup/approval never
fails because an email couldn't be sent. Emails go out from a background
thread so a slow mail server can't slow down the request."""
from __future__ import annotations

import json
import os
import smtplib
import urllib.request
import threading
from email.message import EmailMessage

FRONTEND_URL = os.getenv("FRONTEND_URL", "").rstrip("/")


def _brevo_on() -> bool:
    return bool(os.getenv("BREVO_API_KEY") and os.getenv("MAIL_FROM_EMAIL"))


def enabled() -> bool:
    return _brevo_on() or bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_USER") and os.getenv("SMTP_PASS"))


def _send_brevo(to: str, subject: str, body: str) -> None:
    payload = {
        "sender": {"name": os.getenv("MAIL_FROM_NAME", "QUANTIS"), "email": os.environ["MAIL_FROM_EMAIL"]},
        "to": [{"email": to}],
        "subject": subject,
        "textContent": body,
    }
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email", data=json.dumps(payload).encode(), method="POST",
        headers={"api-key": os.environ["BREVO_API_KEY"], "accept": "application/json", "content-type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def _send(to: str, subject: str, body: str) -> None:
    try:
        if _brevo_on():
            _send_brevo(to, subject, body)
            return
        host, port = os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587"))
        user, pw = os.environ["SMTP_USER"], os.environ["SMTP_PASS"]
        msg = EmailMessage()
        msg["From"] = os.getenv("SMTP_FROM") or user
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as s:
                s.login(user, pw); s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.starttls(); s.login(user, pw); s.send_message(msg)
    except Exception as e:  # never let mail problems break a request
        print(f"[notify] email to {to} failed: {e}")


def send_email(to: str, subject: str, body: str) -> None:
    if not enabled() or not to:
        return
    threading.Thread(target=_send, args=(to, subject, body), daemon=True).start()


def _login_url() -> str:
    return f"{FRONTEND_URL}/login.html" if FRONTEND_URL else "the QUANTIS sign-in page"


def payment_received(email: str, username: str) -> None:
    send_email(email, "QUANTIS: payment received",
               f"Hi {username},\n\nWe received your payment. Your account is now waiting for admin approval — "
               f"we'll email you again the moment it's approved.\n\n— QUANTIS")


def account_approved(email: str, username: str) -> None:
    send_email(email, "QUANTIS: your account is approved",
               f"Hi {username},\n\nYour QUANTIS account has been approved. You can sign in now with the username "
               f"and password you chose:\n{_login_url()}\n\n— QUANTIS")


def refund_requested(email: str, username: str, amount: float) -> None:
    send_email(email, "QUANTIS: refund requested",
               f"Hi {username},\n\nA refund of {amount:,.0f} has been requested for your QUANTIS payment. It goes back to "
               f"the mobile money number or card you paid with; this can take a few days.\n\n— QUANTIS")
