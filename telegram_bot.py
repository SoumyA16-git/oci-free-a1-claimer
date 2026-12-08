"""Telegram Bot API client and message formatters for OCI Always Free A1 Claimer."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

import requests

from config import NotificationsSettings, TelegramCredentials
from logger import get_logger, register_secret

logger = get_logger("telegram")


def _sanitize_error(text: str, token: str) -> str:
    cleaned = re.sub(r"(https://api\.telegram\.org/bot)([^/\s]+)", r"\1[REDACTED_TOKEN]", text)
    if token:
        cleaned = cleaned.replace(token, "[REDACTED_TOKEN]")
    return cleaned


def format_timestamp(tz_name: str = "Asia/Kolkata", dt: datetime | None = None) -> str:
    """Formats a timestamp in the configured timezone (default IST)."""
    now = dt or datetime.now(timezone.utc)
    try:
        tz = ZoneInfo(tz_name)
        local_dt = now.astimezone(tz)
        abbr = local_dt.tzname() or tz_name
        return f"{local_dt.strftime('%Y-%m-%d %H:%M:%S')} {abbr}"
    except Exception:
        if tz_name in {"Asia/Kolkata", "IST"}:
            ist = timezone(timedelta(hours=5, minutes=30), "IST")
            return f"{now.astimezone(ist).strftime('%Y-%m-%d %H:%M:%S')} IST"
        local_dt = now.astimezone()
        return local_dt.strftime("%Y-%m-%d %H:%M:%S %Z").strip()


class TelegramNotifier:
    """Sends notifications to Telegram via the official Bot API without crashing the claimer."""

    API_BASE = "https://api.telegram.org"

    def __init__(
        self,
        credentials: TelegramCredentials,
        settings: NotificationsSettings,
        session: Any | None = None,
        timeout_seconds: float = 10.0,
        max_delivery_retries: int = 2,
    ) -> None:
        self.credentials = credentials
        self.settings = settings
        self.session = session or requests
        self.timeout_seconds = timeout_seconds
        self.max_delivery_retries = max_delivery_retries
        self._pending_threads: list[threading.Thread] = []
        self._thread_lock = threading.Lock()
        if self.credentials.bot_token:
            register_secret(self.credentials.bot_token)

    @property
    def is_ready(self) -> bool:
        return self.settings.enabled and self.credentials.is_configured

    def send_message(
        self,
        text: str,
        force: bool = False,
        disable_notification: bool = False,
    ) -> tuple[bool, str]:
        """Sends a message safely. Returns (success, detail_message)."""
        if not force and not self.settings.enabled:
            return False, "Notifications disabled in config.yaml"
        if not self.credentials.is_configured:
            logger.debug("Telegram credentials missing; skipping notification.")
            return False, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured"

        url = f"{self.API_BASE}/bot{self.credentials.bot_token}/sendMessage"
        payload = {
            "chat_id": self.credentials.chat_id,
            "text": text,
            "disable_web_page_preview": True,
            "disable_notification": bool(disable_notification),
        }

        last_err = ""
        for attempt in range(1, self.max_delivery_retries + 2):
            try:
                response = self.session.post(url, json=payload, timeout=self.timeout_seconds)
                if response.status_code == 200:
                    data = response.json()
                    if data.get("ok", True):
                        logger.info("Telegram notification sent.")
                        return True, "OK"
                    last_err = f"Telegram API returned ok=false: {data.get('description', 'unknown')}"
                else:
                    last_err = f"HTTP {response.status_code}: {response.text[:200]}"
            except Exception as exc:
                last_err = _sanitize_error(str(exc), self.credentials.bot_token)

            if attempt <= self.max_delivery_retries:
                time.sleep(min(2 * attempt, 5))

        safe_err = _sanitize_error(last_err, self.credentials.bot_token)
        logger.warning("Failed to deliver Telegram notification: %s", safe_err)
        return False, safe_err

    def send_message_async(
        self,
        text: str,
        force: bool = False,
        disable_notification: bool = False,
    ) -> bool:
        """Queues a Telegram message in a background thread so the retry loop never stalls."""
        if not force and not self.settings.enabled:
            return False
        if not self.credentials.is_configured:
            return False

        def _worker() -> None:
            self.send_message(text, force=force, disable_notification=disable_notification)

        thread = threading.Thread(target=_worker, daemon=True)
        with self._thread_lock:
            self._pending_threads = [t for t in self._pending_threads if t.is_alive()]
            self._pending_threads.append(thread)
        thread.start()
        return True

    def flush(self, timeout: float = 5.0) -> None:
        """Waits briefly for background Telegram notification threads to finish."""
        with self._thread_lock:
            threads = list(self._pending_threads)
        deadline = time.monotonic() + timeout
        for t in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if t.is_alive():
                t.join(timeout=remaining)
        with self._thread_lock:
            self._pending_threads = [t for t in self._pending_threads if t.is_alive()]

    def send_test_message(self, region: str = "") -> tuple[bool, str]:
        """Tests Telegram connectivity explicitly (used by --test-telegram)."""
        region_line = f"\nRegion: {region}" if region else ""
        msg = (
            "✅ OCI A1 FREE CLAIMER — TELEGRAM TEST\n\n"
            "Your Telegram bot connection is working properly."
            f"{region_line}\n"
            f"Time: {format_timestamp(self.settings.timezone)}"
        )
        return self.send_message(msg, force=True)

    def notify_started(
        self,
        region: str,
        max_ocpus: int,
        max_memory_gb: int,
        interval_seconds: int,
        mode: str = "LIVE",
        availability_domains: list[str] | None = None,
        fault_domains_by_ad: dict[str, list[str]] | None = None,
        operating_system: str = "Ubuntu",
        image_label: str = "",
        boot_volume_gb: int = 50,
        display_name: str = "ubuntu-arm-vps",
        account_limits_line: str = "",
    ) -> bool:
        if not self.is_ready or not self.settings.notify_on_start:
            return False
        prefix = "🧪 [DRY RUN] " if mode.upper() == "DRY_RUN" else "🚀 "
        ads_str = ", ".join(availability_domains) if availability_domains else "Auto"
        fd_lines: list[str] = []
        if fault_domains_by_ad:
            for ad, fds in fault_domains_by_ad.items():
                fd_lines.append(f"  - {ad}: {', '.join(fds) if fds else 'Auto'}")
        fd_section = "\nFault Domains:\n" + "\n".join(fd_lines) if fd_lines else ""
        os_line = f"{operating_system} ({image_label})" if image_label else operating_system
        limits_line = f"\nAccount Limits: {account_limits_line}" if account_limits_line else ""

        msg = (
            f"{prefix}OCI A1 FREE CLAIMER STARTED\n\n"
            f"Region: {region}\n"
            f"Availability Domains: {ads_str}"
            f"{fd_section}\n"
            f"Instance Name: {display_name}\n"
            "Target Shape: VM.Standard.A1.Flex\n"
            f"OS / Image: {os_line}\n"
            f"Maximum OCPU: {max_ocpus}\n"
            f"Maximum RAM: {max_memory_gb} GB\n"
            f"Boot Volume: {boot_volume_gb} GB"
            f"{limits_line}\n"
            f"Retry interval: {interval_seconds} seconds\n"
            f"Time: {format_timestamp(self.settings.timezone)}\n\n"
            "Monitoring Oracle Cloud capacity..."
        )
        ok, _ = self.send_message(msg)
        return ok

    def notify_attempt_failed(
        self,
        attempt_number: int,
        ocpus: int,
        memory_in_gbs: int,
        region: str,
        availability_domain: str,
        error_summary: str,
        next_config_label: str,
        next_retry_seconds: int,
        fault_domain: str | None = None,
        operating_system: str = "Ubuntu",
        image_label: str = "",
        boot_volume_gb: int = 50,
        display_name: str = "ubuntu-arm-vps",
        next_ad: str = "",
        next_fd: str | None = None,
    ) -> bool:
        if not self.is_ready or not self.settings.notify_every_attempt:
            return False
        os_line = f"{operating_system} ({image_label})" if image_label else operating_system
        next_target_parts = [next_config_label]
        if next_ad:
            next_target_parts.append(next_ad)
        if next_fd:
            next_target_parts.append(next_fd)
        next_target = " | ".join(next_target_parts)

        msg = (
            "❌ OCI A1 LAUNCH ATTEMPT FAILED\n\n"
            f"Attempt: #{attempt_number}\n\n"
            f"Instance Name: {display_name}\n"
            "Shape: VM.Standard.A1.Flex\n"
            f"OS / Image: {os_line}\n"
            f"OCPU: {ocpus}\n"
            f"RAM: {memory_in_gbs} GB\n"
            f"Boot Volume: {boot_volume_gb} GB\n\n"
            f"Region: {region}\n"
            f"Availability Domain: {availability_domain}\n"
            f"Fault Domain: {fault_domain or 'Auto'}\n\n"
            f"Error: {error_summary}\n\n"
            f"Next attempt: {next_target}\n"
            f"Next retry: {next_retry_seconds} seconds\n\n"
            f"Time: {format_timestamp(self.settings.timezone)}"
        )
        return self.send_message_async(msg, disable_notification=self.settings.silent_on_failure)

    def notify_success(
        self,
        ocpus: int,
        memory_in_gbs: int,
        region: str,
        availability_domain: str,
        display_name: str,
        instance_ocid: str,
        lifecycle_state: str,
        private_ip: str | None = None,
        public_ip: str | None = None,
        fault_domain: str | None = None,
        operating_system: str = "Ubuntu",
        image_label: str = "",
        boot_volume_gb: int = 50,
    ) -> bool:
        if not self.is_ready or not self.settings.notify_on_success:
            return False
        priv = private_ip or "Pending"
        pub = public_ip or "Not Assigned"
        os_line = f"{operating_system} ({image_label})" if image_label else operating_system
        msg = (
            "🎉 ORACLE FREE VM CREATED SUCCESSFULLY!\n\n"
            "Shape: VM.Standard.A1.Flex\n"
            f"OS / Image: {os_line}\n"
            f"OCPU: {ocpus}\n"
            f"RAM: {memory_in_gbs} GB\n"
            f"Boot Volume: {boot_volume_gb} GB\n\n"
            f"Region: {region}\n"
            f"Availability Domain: {availability_domain}\n"
            f"Fault Domain: {fault_domain or 'Auto'}\n\n"
            f"Instance Name: {display_name}\n"
            f"Instance OCID: {instance_ocid}\n"
            f"Lifecycle State: {lifecycle_state}\n\n"
            f"Private IP: {priv}\n"
            f"Public IP: {pub}\n"
            f"Time: {format_timestamp(self.settings.timezone)}\n\n"
            "The automatic retry system has been stopped."
        )
        ok, _ = self.send_message(msg)
        return ok

    def notify_fatal_error(
        self,
        error_category: str,
        explanation: str,
        oci_error_code: str | None = None,
        oci_request_id: str | None = None,
        paused: bool = True,
        region: str = "",
        availability_domain: str = "",
        fault_domain: str | None = None,
    ) -> bool:
        if not self.is_ready or not self.settings.notify_on_fatal_error:
            return False
        status_text = (
            "Automatic attempts have been PAUSED/STOPPED."
            if paused
            else "Automatic attempts are still running."
        )
        loc_lines = ""
        if region:
            loc_lines += f"Region: {region}\n"
        if availability_domain:
            loc_lines += f"Availability Domain: {availability_domain}\n"
        if fault_domain:
            loc_lines += f"Fault Domain: {fault_domain}\n"

        msg = (
            "🛑 OCI A1 CLAIMER ERROR\n\n"
            f"{loc_lines}"
            f"Category: {error_category}\n"
            f"OCI Error Code: {oci_error_code or 'N/A'}\n"
            f"OCI Request ID: {oci_request_id or 'N/A'}\n"
            f"Explanation: {explanation}\n"
            f"Action: {status_text}\n"
            f"Time: {format_timestamp(self.settings.timezone)}"
        )
        ok, _ = self.send_message(msg, disable_notification=False)
        return ok

    def notify_existing_instance(
        self,
        instance_ocid: str,
        display_name: str,
        lifecycle_state: str,
        ocpus: float,
        memory_in_gbs: float,
    ) -> bool:
        if not self.is_ready or not self.settings.notify_on_fatal_error:
            return False
        msg = (
            "ℹ️ EXISTING A1 INSTANCE DETECTED\n\n"
            f"Instance Name: {display_name}\n"
            f"Instance OCID: {instance_ocid}\n"
            f"Lifecycle State: {lifecycle_state}\n"
            f"Allocated: {ocpus:g} OCPU / {memory_in_gbs:g} GB RAM\n\n"
            "Automatic creation was skipped because allow_multiple_a1_instances is false.\n"
            f"Time: {format_timestamp(self.settings.timezone)}"
        )
        ok, _ = self.send_message(msg, disable_notification=False)
        return ok
