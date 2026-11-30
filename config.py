"""Configuration loading, dynamic A1 priority generation, and validation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import yaml

ALLOWED_SHAPE = "VM.Standard.A1.Flex"
OCI_ALWAYS_FREE_MAX_OCPUS = 4
OCI_ALWAYS_FREE_MAX_MEMORY_GB = 24
OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB = 200
MIN_BOOT_VOLUME_GB = 50

DISALLOWED_SHAPES = {
    "VM.Standard.E2.1.Micro",
    "VM.Standard.E2.2",
    "VM.Standard.A2.Flex",
    "VM.Standard.A4.Flex",
}


@dataclass(frozen=True)
class ShapeConfigOption:
    """Represents a candidate Ampere A1 OCPU and memory configuration."""

    ocpus: int
    memory_in_gbs: int

    def label(self) -> str:
        return f"{self.ocpus} OCPU / {self.memory_in_gbs} GB"

    def to_dict(self) -> dict[str, int]:
        return {"ocpus": self.ocpus, "memory_in_gbs": self.memory_in_gbs}


@dataclass
class OciSettings:
    config_file: str = "%USERPROFILE%/.oci/config"
    profile: str = "DEFAULT"
    compartment_ocid: str = ""
    home_region: str = ""

    def resolved_config_file(self) -> Path:
        return expand_user_path(self.config_file)


@dataclass
class InstanceSettings:
    shape: str = ALLOWED_SHAPE
    operating_system: str = "Ubuntu"
    display_name: str = "ubuntu-arm-vps"
    image_ocid: str = ""
    subnet_ocid: str = ""
    ssh_public_key_file: str = ""
    boot_volume_size_gb: int = 50
    assign_public_ip: bool = False

    def resolved_ssh_public_key_file(self) -> Path | None:
        if not self.ssh_public_key_file.strip():
            return None
        return expand_user_path(self.ssh_public_key_file)


@dataclass
class ResourcesSettings:
    max_ocpus: int = 2
    max_memory_gb: int = 12
    max_block_storage_gb: int = 200
    allow_multiple_a1_instances: bool = False
    custom_configurations: list[dict[str, int]] = field(default_factory=list)


@dataclass
class RetrySettings:
    interval_seconds: int = 30
    delay_schedule_seconds: list[int] = field(default_factory=lambda: [30, 60, 90, 120])
    respect_retry_after: bool = True
    exponential_backoff: bool = True
    max_backoff_seconds: int = 900
    lifecycle_poll_interval_seconds: int = 30
    rotate_fault_domains: bool = True


@dataclass
class NotificationsSettings:
    enabled: bool = True
    notify_every_attempt: bool = True
    notify_on_start: bool = True
    notify_on_success: bool = True
    notify_on_fatal_error: bool = True
    timezone: str = "Asia/Kolkata"


@dataclass
class SafetySettings:
    allowed_shape: str = ALLOWED_SHAPE
    always_free_only: bool = True
    never_use_micro: bool = True
    never_use_paid_shapes: bool = True
    require_home_region: bool = True
    stop_after_success: bool = True
    ubuntu_only: bool = True
    exclude_minimal_images: bool = True


@dataclass
class TelegramCredentials:
    bot_token: str = ""
    chat_id: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token.strip() and self.chat_id.strip())


@dataclass
class AppConfig:
    oci: OciSettings = field(default_factory=OciSettings)
    instance: InstanceSettings = field(default_factory=InstanceSettings)
    resources: ResourcesSettings = field(default_factory=ResourcesSettings)
    retry: RetrySettings = field(default_factory=RetrySettings)
    notifications: NotificationsSettings = field(default_factory=NotificationsSettings)
    safety: SafetySettings = field(default_factory=SafetySettings)
    telegram: TelegramCredentials = field(default_factory=TelegramCredentials)
    config_path: Path = field(default_factory=lambda: Path("config.yaml"))
    env_path: Path = field(default_factory=lambda: Path(".env"))

    def build_priority_list(self) -> list[ShapeConfigOption]:
        return generate_a1_configurations(
            max_ocpus=self.resources.max_ocpus,
            max_memory_gb=self.resources.max_memory_gb,
            custom_configurations=self.resources.custom_configurations,
        )


@dataclass
class ValidationResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return len(self.errors) == 0


def expand_user_path(raw_path: str) -> Path:
    """Expands Windows %ENV% vars, POSIX $ENV vars, and ~ user home."""
    expanded = os.path.expandvars(raw_path.strip())
    # Handle %USERPROFILE% on non-Windows test hosts if USERPROFILE isn't set
    if "%USERPROFILE%" in expanded:
        expanded = expanded.replace("%USERPROFILE%", str(Path.home()))
    return Path(expanded).expanduser()


def is_valid_a1_shape_pair(
    ocpus: int,
    memory_in_gbs: int,
    max_ocpus: int = OCI_ALWAYS_FREE_MAX_OCPUS,
    max_memory_gb: int = OCI_ALWAYS_FREE_MAX_MEMORY_GB,
) -> bool:
    """Checks whether an OCPU/RAM pair is valid for Always Free VM.Standard.A1.Flex."""
    if ocpus < 1 or memory_in_gbs < 1:
        return False
    if ocpus > OCI_ALWAYS_FREE_MAX_OCPUS or memory_in_gbs > OCI_ALWAYS_FREE_MAX_MEMORY_GB:
        return False
    if ocpus > max_ocpus or memory_in_gbs > max_memory_gb:
        return False
    # A1.Flex requires at least 1 GB RAM per OCPU and at most 64 GB RAM per OCPU
    if memory_in_gbs < ocpus or memory_in_gbs > (64 * ocpus):
        return False
    return True


def generate_a1_configurations(
    max_ocpus: int = 2,
    max_memory_gb: int = 12,
    custom_configurations: list[dict[str, Any]] | None = None,
) -> list[ShapeConfigOption]:
    """Generates prioritized A1 configurations (OCPU first, memory second) or parses custom ones."""
    if custom_configurations:
        parsed: list[ShapeConfigOption] = []
        seen: set[tuple[int, int]] = set()
        for item in custom_configurations:
            ocpus = int(item["ocpus"])
            memory_gb = int(item.get("memory_in_gbs", item.get("memory_gb", 0)))
            if not is_valid_a1_shape_pair(ocpus, memory_gb, max_ocpus=max_ocpus, max_memory_gb=max_memory_gb):
                raise ValueError(
                    f"Invalid custom A1 configuration ({ocpus} OCPU / {memory_gb} GB): "
                    f"must satisfy 1 <= ocpus <= {min(max_ocpus, OCI_ALWAYS_FREE_MAX_OCPUS)}, "
                    f"ocpus <= memory <= {min(max_memory_gb, OCI_ALWAYS_FREE_MAX_MEMORY_GB)}."
                )
            pair = (ocpus, memory_gb)
            if pair not in seen:
                seen.add(pair)
                parsed.append(ShapeConfigOption(ocpus=ocpus, memory_in_gbs=memory_gb))
        return parsed

    capped_ocpus = min(int(max_ocpus), OCI_ALWAYS_FREE_MAX_OCPUS)
    capped_mem = min(int(max_memory_gb), OCI_ALWAYS_FREE_MAX_MEMORY_GB)
    configs: list[ShapeConfigOption] = []
    for ocpus in range(capped_ocpus, 0, -1):
        for memory_gb in range(capped_mem, ocpus - 1, -1):
            if is_valid_a1_shape_pair(ocpus, memory_gb, max_ocpus=capped_ocpus, max_memory_gb=capped_mem):
                configs.append(ShapeConfigOption(ocpus=ocpus, memory_in_gbs=memory_gb))
    return configs


def _merge_dataclass(cls: type[Any], data: dict[str, Any] | None) -> Any:
    defaults = asdict(cls())
    if data:
        for key, value in data.items():
            if key in defaults and value is not None:
                defaults[key] = value
    return cls(**defaults)


def load_config(
    config_path: str | Path = "config.yaml",
    env_path: str | Path = ".env",
) -> AppConfig:
    """Loads configuration from YAML and Telegram credentials from .env/environment."""
    cfg_file = Path(config_path)
    if not cfg_file.exists():
        raise FileNotFoundError(
            f"Configuration file not found: {cfg_file}. "
            "Copy config.example.yaml to config.yaml or run scripts/setup.ps1."
        )

    env_file = Path(env_path)
    if env_file.exists():
        load_dotenv(dotenv_path=env_file, override=False)

    with cfg_file.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ValueError(f"Configuration file {cfg_file} must contain a YAML mapping.")

    oci_settings = _merge_dataclass(OciSettings, raw.get("oci"))
    instance_settings = _merge_dataclass(InstanceSettings, raw.get("instance"))
    resources_settings = _merge_dataclass(ResourcesSettings, raw.get("resources"))
    retry_settings = _merge_dataclass(RetrySettings, raw.get("retry"))
    notifications_settings = _merge_dataclass(NotificationsSettings, raw.get("notifications"))
    safety_settings = _merge_dataclass(SafetySettings, raw.get("safety"))

    telegram = TelegramCredentials(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
    )

    return AppConfig(
        oci=oci_settings,
        instance=instance_settings,
        resources=resources_settings,
        retry=retry_settings,
        notifications=notifications_settings,
        safety=safety_settings,
        telegram=telegram,
        config_path=cfg_file,
        env_path=env_file,
    )


def read_ssh_public_key(ssh_key_path: Path) -> str:
    """Reads and validates an SSH public key file, rejecting private keys."""
    if not ssh_key_path.exists():
        raise FileNotFoundError(f"SSH public key file not found: {ssh_key_path}")
    content = ssh_key_path.read_text(encoding="utf-8").strip()
    if not content:
        raise ValueError(f"SSH public key file is empty: {ssh_key_path}")
    if "PRIVATE KEY" in content:
        raise ValueError(
            f"Refusing to load {ssh_key_path}: file appears to contain a PRIVATE key. "
            "Provide only your .pub public key file."
        )
    valid_prefixes = ("ssh-rsa ", "ssh-ed25519 ", "ecdsa-sha2-", "sk-ssh-", "ssh-dss ")
    if not any(content.startswith(prefix) for prefix in valid_prefixes):
        raise ValueError(
            f"File {ssh_key_path} does not look like a standard OpenSSH public key (.pub)."
        )
    return content


def validate_config(config: AppConfig, require_launch_fields: bool = True) -> ValidationResult:
    """Validates config safety constraints, numeric bounds, and required OCI/instance fields."""
    result = ValidationResult()

    # Safety invariants (must never be weakened)
    if config.safety.allowed_shape != ALLOWED_SHAPE:
        result.errors.append(
            f"safety.allowed_shape must be '{ALLOWED_SHAPE}', got '{config.safety.allowed_shape}'."
        )
    if not config.safety.always_free_only:
        result.errors.append("safety.always_free_only must be true.")
    if not config.safety.never_use_micro:
        result.errors.append("safety.never_use_micro must be true.")
    if not config.safety.never_use_paid_shapes:
        result.errors.append("safety.never_use_paid_shapes must be true.")
    if not config.safety.require_home_region:
        result.errors.append("safety.require_home_region must be true.")
    if not config.safety.stop_after_success:
        result.errors.append("safety.stop_after_success must be true.")
    if not config.safety.ubuntu_only:
        result.errors.append("safety.ubuntu_only must be true (only Ubuntu OS is allowed).")
    if config.instance.operating_system.strip().lower() != "ubuntu":
        result.errors.append(
            f"instance.operating_system must be 'Ubuntu', got '{config.instance.operating_system}'."
        )

    # Shape restriction
    shape = config.instance.shape.strip()
    if shape != ALLOWED_SHAPE or shape in DISALLOWED_SHAPES:
        result.errors.append(
            f"instance.shape '{shape}' is forbidden. Only '{ALLOWED_SHAPE}' is permitted."
        )

    # Resource bounds
    if not (1 <= config.resources.max_ocpus <= OCI_ALWAYS_FREE_MAX_OCPUS):
        result.errors.append(
            f"resources.max_ocpus must be between 1 and {OCI_ALWAYS_FREE_MAX_OCPUS}, "
            f"got {config.resources.max_ocpus}."
        )
    if not (1 <= config.resources.max_memory_gb <= OCI_ALWAYS_FREE_MAX_MEMORY_GB):
        result.errors.append(
            f"resources.max_memory_gb must be between 1 and {OCI_ALWAYS_FREE_MAX_MEMORY_GB}, "
            f"got {config.resources.max_memory_gb}."
        )
    if config.resources.max_memory_gb < config.resources.max_ocpus:
        result.errors.append(
            "resources.max_memory_gb cannot be less than resources.max_ocpus for A1.Flex."
        )
    if not (MIN_BOOT_VOLUME_GB <= config.resources.max_block_storage_gb <= OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB):
        result.errors.append(
            f"resources.max_block_storage_gb must be between {MIN_BOOT_VOLUME_GB} and "
            f"{OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB}."
        )
    if not (MIN_BOOT_VOLUME_GB <= config.instance.boot_volume_size_gb <= config.resources.max_block_storage_gb):
        result.errors.append(
            f"instance.boot_volume_size_gb must be between {MIN_BOOT_VOLUME_GB} and "
            f"{config.resources.max_block_storage_gb}."
        )

    # Priority list validation
    try:
        configs = config.build_priority_list()
        if not configs:
            result.errors.append("No valid A1 configurations could be generated from resources settings.")
    except (ValueError, KeyError, TypeError) as exc:
        result.errors.append(f"Invalid resources.custom_configurations: {exc}")

    # Retry settings
    if config.retry.interval_seconds < 1:
        result.errors.append("retry.interval_seconds must be at least 1 second.")
    if config.retry.delay_schedule_seconds:
        try:
            delays = [int(d) for d in config.retry.delay_schedule_seconds]
            if any(d < 1 for d in delays):
                result.errors.append("All values in retry.delay_schedule_seconds must be >= 1 second.")
            elif min(delays) < 15:
                result.warnings.append(
                    f"retry.delay_schedule_seconds starts very low ({min(delays)}s) and may trigger OCI HTTP 429 throttling."
                )
        except (TypeError, ValueError):
            result.errors.append("retry.delay_schedule_seconds must be a list of integers (seconds).")
    elif config.retry.interval_seconds < 15:
        result.warnings.append(
            f"retry.interval_seconds ({config.retry.interval_seconds}s) is aggressive and may trigger OCI HTTP 429 throttling."
        )
    if config.retry.lifecycle_poll_interval_seconds < 5:
        result.errors.append("retry.lifecycle_poll_interval_seconds must be at least 5 seconds.")

    # Timezone check
    if config.notifications.timezone not in {"Asia/Kolkata", "IST", "UTC"}:
        try:
            ZoneInfo(config.notifications.timezone)
        except Exception:
            result.warnings.append(
                f"Unknown notifications.timezone '{config.notifications.timezone}'; UTC/local fallback may be used."
            )

    # OCI config file check
    oci_cfg_path = config.oci.resolved_config_file()
    if not oci_cfg_path.exists():
        msg = f"OCI config file not found at '{oci_cfg_path}'."
        if require_launch_fields:
            result.errors.append(msg)
        else:
            result.warnings.append(msg)

    if config.notifications.enabled and not config.telegram.is_configured:
        result.warnings.append(
            "Telegram notifications are enabled in config.yaml, but TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing in .env."
        )

    if require_launch_fields:
        if not config.instance.display_name.strip():
            result.errors.append("instance.display_name must not be empty.")
        if not config.instance.image_ocid.strip().startswith("ocid1.image."):
            result.errors.append(
                "instance.image_ocid is missing or invalid (expected 'ocid1.image...'). Run --discover to pick an ARM64 image."
            )
        if not config.instance.subnet_ocid.strip().startswith("ocid1.subnet."):
            result.errors.append(
                "instance.subnet_ocid is missing or invalid (expected 'ocid1.subnet...'). Run --discover to pick an existing subnet."
            )
        ssh_path = config.instance.resolved_ssh_public_key_file()
        if ssh_path is None:
            result.errors.append(
                "instance.ssh_public_key_file is missing. Provide the path to your SSH .pub key file."
            )
        else:
            try:
                read_ssh_public_key(ssh_path)
            except (FileNotFoundError, ValueError) as exc:
                result.errors.append(str(exc))

    return result


def update_config_yaml(
    config_path: str | Path,
    oci_updates: dict[str, Any] | None = None,
    instance_updates: dict[str, Any] | None = None,
) -> None:
    """Updates selected fields in config.yaml while preserving existing keys."""
    path = Path(config_path)
    data: dict[str, Any] = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}

    if oci_updates:
        data.setdefault("oci", {})
        data["oci"].update(oci_updates)
    if instance_updates:
        data.setdefault("instance", {})
        data["instance"].update(instance_updates)

    with path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, sort_keys=False, default_flow_style=False)
