"""SMTP email delivery for account verification and recovery."""

import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import quote, urlsplit

from app.config import get_settings


def email_ready() -> bool:
    settings = get_settings()
    parsed = urlsplit(settings.app_base_url)
    local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}
    encrypted_smtp = settings.smtp_ssl or settings.smtp_starttls
    safe_base = parsed.scheme == "https" and bool(parsed.hostname) or local_http
    return bool(settings.smtp_host and settings.smtp_from_email and safe_base and encrypted_smtp)


def send_account_link(recipient: str, token: str, purpose: str) -> None:
    settings = get_settings()
    if not email_ready():
        raise RuntimeError("Email delivery is not configured with an HTTPS application URL")
    base = settings.app_base_url.rstrip("/")
    if purpose == "verify_email":
        subject = "Verify your JUNGLEGREEN email"
        url = f"{base}/#verify={quote(token)}"
        intro = "Confirm your email address to finish creating your JUNGLEGREEN account."
        expiry = "This link expires in 30 minutes and can be used once."
    else:
        subject = "Reset your JUNGLEGREEN password"
        url = f"{base}/#reset={quote(token)}"
        intro = "A password reset was requested for your JUNGLEGREEN account."
        expiry = "This link expires in 30 minutes and can be used once. If you did not request it, ignore this email."

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"{settings.smtp_from_name} <{settings.smtp_from_email}>"
    message["To"] = recipient
    message.set_content(f"{intro}\n\n{url}\n\n{expiry}\n")
    context = ssl.create_default_context()
    if settings.smtp_ssl:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=15, context=context) as server:
            if settings.smtp_username:
                server.login(settings.smtp_username, settings.smtp_password)
            server.send_message(message)
        return

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
        server.ehlo()
        if settings.smtp_starttls:
            server.starttls(context=context)
            server.ehlo()
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(message)
