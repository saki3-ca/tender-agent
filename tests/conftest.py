"""Tests never use this PC's real accounts. On 24-25 December 2026 the pipeline tests emailed their made-up City Bank
tenders to the team, because app/utils/config.py loads the SMTP login from .env."""

import os
import smtplib

import pytest

# Set before any app module is imported: load_dotenv() does not replace variables that exist, even empty ones.
for _name in ("SMTP_USER", "SMTP_PASSWORD", "ALERT_EMAIL_TO", "ALERT_EMAIL_FROM", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
              "TELEGRAM_STATUS_CHAT_ID", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "GEMINI_API_KEY",
              "GEMINI_API_KEY_BACKUP", "GEMINI_API_KEY_SECONDARY", "GEMINI_BACKUP_KEY", "GOOGLE_API_KEY",
              "ALLTENDER_USER", "ALLTENDER_PASSWORD", "EPAPER_PROTHOMALO_USER", "EPAPER_PROTHOMALO_PASSWORD"):
    os.environ[_name] = ""


@pytest.fixture(autouse=True)
def no_real_email(monkeypatch):
    """Second lock: a test that reaches the mail server fails instead of sending."""
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to connect to a mail server")
    monkeypatch.setattr(smtplib, "SMTP", refuse)
    monkeypatch.setattr(smtplib, "SMTP_SSL", refuse)
