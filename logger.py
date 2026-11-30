"""Logging configuration with rotating file logs, clean console output, and secret redaction."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
from typing import Iterable


class SecretRedactingFilter(logging.Filter):
    """Redacts sensitive tokens, private keys, and credentials from log records."""

    _KEY_BLOCK_RE = re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    )
    _TELEGRAM_BOT_URL_RE = re.compile(r"(https://api\.telegram\.org/bot)([^/\s]+)")

    def __init__(self, secrets: Iterable[str] | None = None) -> None:
        super().__init__()
        self._secrets: list[str] = [s for s in (secrets or []) if s and len(s) >= 4]

    def add_secret(self, secret: str) -> None:
        if secret and len(secret) >= 4 and secret not in self._secrets:
            self._secrets.append(secret)

    def redact_text(self, text: str) -> str:
        redacted = self._KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
        redacted = self._TELEGRAM_BOT_URL_RE.sub(r"\1[REDACTED_TOKEN]", redacted)
        for secret in self._secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED]")
        return redacted

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        clean = self.redact_text(rendered)
        if clean != rendered:
            record.msg = clean
            record.args = ()
        if record.exc_text:
            record.exc_text = self.redact_text(record.exc_text)
        return True


_REDACT_FILTER = SecretRedactingFilter()


def register_secret(secret: str | None) -> None:
    """Registers an additional runtime secret string to redact from all logs."""
    if secret:
        _REDACT_FILTER.add_secret(secret)


def configure_logging(
    log_dir: str | Path = "logs",
    log_filename: str = "claimer.log",
    console_level: int = logging.INFO,
    file_level: int = logging.DEBUG,
    secrets: Iterable[str] | None = None,
) -> logging.Logger:
    """Configures root application logger with console and rotating file handlers."""
    if secrets:
        for secret in secrets:
            _REDACT_FILTER.add_secret(secret)

    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)
    log_file = log_path / log_filename

    logger = logging.getLogger("oci_claimer")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    # Clear existing handlers if reconfigured (e.g., during tests or CLI reload)
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(console_level)
    console_handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%H:%M:%S"))
    console_handler.addFilter(_REDACT_FILTER)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(file_level)
    file_handler.setFormatter(
        logging.Formatter(
            "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    file_handler.addFilter(_REDACT_FILTER)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger


def get_logger(name: str) -> logging.Logger:
    """Returns a child logger under the oci_claimer namespace."""
    return logging.getLogger(f"oci_claimer.{name}")
