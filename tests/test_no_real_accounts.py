import smtplib

import pytest

from app.alerts.email import EmailAlerter
from app.alerts.telegram import TelegramAlerter
from app.db.supabase import Store
from app.utils.config import config


def test_tests_have_no_real_accounts():
    assert not (config.smtp_user or config.smtp_password or config.alert_email_to or config.telegram_bot_token)
    store = Store()
    assert not store.is_connected and not EmailAlerter(store).enabled and not TelegramAlerter(store).enabled
    with pytest.raises(AssertionError):
        smtplib.SMTP("localhost", 25)
