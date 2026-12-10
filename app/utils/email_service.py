import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from flask import current_app


def _get_recipients(raw: str) -> list[str]:
    return [r.strip() for r in raw.split(",") if r.strip()]


def monthly_recipients(name: str) -> str:
    """Recipients of one monthly report ('finance', 'hr', …): from the shared
    alert-recipients file edited in the Ops Console, else MAIL_RECIPIENT_<NAME>
    from .env as before."""
    from prax_ops import recipients
    fallback = current_app.config.get(f"MAIL_RECIPIENT_{name.upper()}", "")
    return ",".join(recipients.get(f"monthly_{name}", fallback=fallback))


def send_monthly_report(subject: str, html_body: str, recipients_raw: str) -> None:
    """Send an HTML email via Gmail SMTP using an App Password."""
    recipients = _get_recipients(recipients_raw)
    if not recipients:
        current_app.logger.warning("send_monthly_report: no recipients for '%s', skipping", subject)
        return

    sender       = current_app.config["MAIL_SENDER"]
    app_password = current_app.config["MAIL_APP_PASSWORD"]

    if not app_password:
        current_app.logger.error("MAIL_APP_PASSWORD not set — cannot send monthly report")
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = sender
    msg["To"]      = ", ".join(recipients)

    msg.attach(MIMEText(html_body, "html"))

    ctx = ssl.create_default_context()
    # timeout: without one, a stuck mail server could hold this job forever.
    # breaker: when Gmail is unreachable the remaining reports fail at once.
    from app.utils.resilience import breaker
    with breaker("email").protect():
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=30) as server:
            server.login(sender, app_password)
            server.sendmail(sender, recipients, msg.as_string())

    current_app.logger.info("Monthly report '%s' sent to %s", subject, recipients)


def send_email(recipients, subject: str, html_body: str) -> bool:
    """Send one HTML email now. Returns False (and logs) instead of raising —
    callers use it for notifications that must never break the request."""
    to = [r for r in (recipients or []) if r and "@" in r]
    if not to:
        return False
    sender = current_app.config.get("MAIL_SENDER")
    app_password = current_app.config.get("MAIL_APP_PASSWORD")
    if not sender or not app_password:
        current_app.logger.info("send_email: mail not configured, skipped '%s'", subject)
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = ", ".join(to)
        msg.attach(MIMEText(html_body, "html"))
        ctx = ssl.create_default_context()
        from app.utils.resilience import breaker
        with breaker("email").protect():
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=30) as server:
                server.login(sender, app_password)
                server.sendmail(sender, to, msg.as_string())
        return True
    except Exception:
        current_app.logger.warning("send_email failed for '%s'", subject, exc_info=True)
        return False
