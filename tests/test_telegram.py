"""Tests for Telegram notifications, formatting, error resilience, and secret redaction."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from config import NotificationsSettings, TelegramCredentials
from telegram_bot import TelegramNotifier


def test_telegram_failed_attempt_notification_format():
    fake_session = MagicMock()
    fake_session.post.return_value = SimpleNamespace(
        status_code=200,
        json=lambda: {"ok": True},
        text="{}",
    )
    notifier = TelegramNotifier(
        credentials=TelegramCredentials(bot_token="12345:SECRET", chat_id="98765"),
        settings=NotificationsSettings(enabled=True, timezone="Asia/Kolkata"),
        session=fake_session,
    )

    ok = notifier.notify_attempt_failed(
        attempt_number=15,
        ocpus=2,
        memory_in_gbs=12,
        region="ap-mumbai-1",
        availability_domain="TEST:AP-MUMBAI-1-AD-1",
        fault_domain="FAULT-DOMAIN-2",
        error_summary="Out of host capacity",
        next_config_label="2 OCPU / 11 GB",
        next_ad="TEST:AP-MUMBAI-1-AD-1",
        next_fd="FAULT-DOMAIN-3",
        next_retry_seconds=120,
        operating_system="Ubuntu",
        image_label="Canonical-Ubuntu-24.04-aarch64",
    )
    notifier.flush()
    assert ok
    sent_payload = fake_session.post.call_args.kwargs["json"]
    assert sent_payload["disable_notification"] is True
    text = sent_payload["text"]
    assert "Attempt: #15" in text
    assert "OCPU: 2" in text
    assert "RAM: 12 GB" in text
    assert "Region: ap-mumbai-1" in text
    assert "Availability Domain: TEST:AP-MUMBAI-1-AD-1" in text
    assert "Fault Domain: FAULT-DOMAIN-2" in text
    assert "OS / Image: Ubuntu (Canonical-Ubuntu-24.04-aarch64)" in text
    assert "Error: Out of host capacity" in text
    assert "Next attempt: 2 OCPU / 11 GB | TEST:AP-MUMBAI-1-AD-1 | FAULT-DOMAIN-3" in text
    assert "Next retry: 120 seconds" in text


def test_telegram_success_notification_format():
    fake_session = MagicMock()
    fake_session.post.return_value = SimpleNamespace(
        status_code=200,
        json=lambda: {"ok": True},
        text="{}",
    )
    notifier = TelegramNotifier(
        credentials=TelegramCredentials(bot_token="12345:SECRET", chat_id="98765"),
        settings=NotificationsSettings(enabled=True),
        session=fake_session,
    )

    ok = notifier.notify_success(
        ocpus=2,
        memory_in_gbs=12,
        region="ap-mumbai-1",
        availability_domain="TEST:AP-MUMBAI-1-AD-1",
        fault_domain="FAULT-DOMAIN-1",
        display_name="ubuntu-arm-vps",
        instance_ocid="ocid1.instance.oc1..xyz",
        lifecycle_state="RUNNING",
        private_ip="10.0.0.10",
        public_ip="140.238.1.2",
        operating_system="Ubuntu",
        image_label="Canonical-Ubuntu-24.04-aarch64",
    )
    assert ok
    sent_payload = fake_session.post.call_args.kwargs["json"]
    assert sent_payload["disable_notification"] is False
    text = sent_payload["text"]
    assert "ORACLE FREE VM CREATED SUCCESSFULLY!" in text
    assert "Region: ap-mumbai-1" in text
    assert "Availability Domain: TEST:AP-MUMBAI-1-AD-1" in text
    assert "Fault Domain: FAULT-DOMAIN-1" in text
    assert "OS / Image: Ubuntu (Canonical-Ubuntu-24.04-aarch64)" in text
    assert "Instance OCID: ocid1.instance.oc1..xyz" in text
    assert "Lifecycle State: RUNNING" in text
    assert "Private IP: 10.0.0.10" in text
    assert "Public IP: 140.238.1.2" in text
    assert "The automatic retry system has been stopped." in text


def test_telegram_network_error_does_not_crash_and_redacts_token():
    fake_session = MagicMock()
    fake_session.post.side_effect = RuntimeError(
        "Connection error for https://api.telegram.org/bot12345:MYSECRETTOKEN/sendMessage"
    )
    notifier = TelegramNotifier(
        credentials=TelegramCredentials(bot_token="12345:MYSECRETTOKEN", chat_id="98765"),
        settings=NotificationsSettings(enabled=True),
        session=fake_session,
        max_delivery_retries=0,
    )

    ok, detail = notifier.send_message("hello")
    assert not ok
    assert "MYSECRETTOKEN" not in detail
    assert "[REDACTED_TOKEN]" in detail
