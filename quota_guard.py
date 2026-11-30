"""Hard safety validation and Always Free resource quota enforcement."""

from __future__ import annotations

from dataclasses import dataclass

from config import (
    ALLOWED_SHAPE,
    AppConfig,
    DISALLOWED_SHAPES,
    MIN_BOOT_VOLUME_GB,
    OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB,
    OCI_ALWAYS_FREE_MAX_MEMORY_GB,
    OCI_ALWAYS_FREE_MAX_OCPUS,
    ShapeConfigOption,
    is_valid_a1_shape_pair,
)
from resource_discovery import TenancyInventory


@dataclass(frozen=True)
class QuotaCheckResult:
    allowed: bool
    reason: str
    remaining_ocpus: float
    remaining_memory_gb: float
    remaining_block_storage_gb: float
    existing_instance_blocked: bool = False


class QuotaGuard:
    """Enforces strict Always Free A1 boundaries prior to every launch attempt."""

    @staticmethod
    def validate_safety_invariants(config: AppConfig, actual_home_region: str | None = None) -> tuple[bool, str]:
        if config.safety.allowed_shape != ALLOWED_SHAPE:
            return False, f"Safety violation: allowed_shape must be {ALLOWED_SHAPE}."
        if not config.safety.always_free_only:
            return False, "Safety violation: always_free_only must be true."
        if not config.safety.never_use_micro:
            return False, "Safety violation: never_use_micro must be true."
        if not config.safety.never_use_paid_shapes:
            return False, "Safety violation: never_use_paid_shapes must be true."
        if not config.safety.require_home_region:
            return False, "Safety violation: require_home_region must be true."
        if not config.safety.stop_after_success:
            return False, "Safety violation: stop_after_success must be true."
        if not config.safety.ubuntu_only:
            return False, "Safety violation: ubuntu_only must be true (only Ubuntu OS is allowed)."
        if config.instance.operating_system.strip().lower() != "ubuntu":
            return (
                False,
                f"Forbidden operating_system '{config.instance.operating_system}'. Only Ubuntu is allowed.",
            )

        shape = config.instance.shape.strip()
        if shape != ALLOWED_SHAPE or shape in DISALLOWED_SHAPES:
            return False, f"Forbidden shape '{shape}'. Only {ALLOWED_SHAPE} is allowed."

        if actual_home_region and config.oci.home_region.strip():
            if config.oci.home_region.strip().lower() != actual_home_region.strip().lower():
                return (
                    False,
                    f"Configured home_region '{config.oci.home_region}' does not match tenancy home region '{actual_home_region}'.",
                )
        return True, "OK"

    @staticmethod
    def check_launch_eligibility(
        config: AppConfig,
        inventory: TenancyInventory,
        candidate: ShapeConfigOption,
        configured_region: str | None = None,
    ) -> QuotaCheckResult:
        """Performs hard pre-launch safety and quota validation."""
        ok, msg = QuotaGuard.validate_safety_invariants(config, actual_home_region=inventory.home_region)
        if not ok:
            return QuotaCheckResult(
                allowed=False,
                reason=msg,
                remaining_ocpus=0.0,
                remaining_memory_gb=0.0,
                remaining_block_storage_gb=0.0,
            )

        if configured_region and configured_region.lower() != inventory.home_region.lower():
            return QuotaCheckResult(
                allowed=False,
                reason=(
                    f"Configured region '{configured_region}' is not tenancy home region "
                    f"'{inventory.home_region}'."
                ),
                remaining_ocpus=0.0,
                remaining_memory_gb=0.0,
                remaining_block_storage_gb=0.0,
            )

        if config.safety.ubuntu_only and (inventory.image_os or inventory.image_name):
            img_desc = f"{inventory.image_os} {inventory.image_name}".lower()
            if "ubuntu" not in img_desc:
                return QuotaCheckResult(
                    allowed=False,
                    reason=(
                        f"Configured image '{inventory.image_name or config.instance.image_ocid}' "
                        f"(OS: '{inventory.image_os or 'unknown'}') is not Ubuntu. "
                        "Only Ubuntu ARM64 images are allowed."
                    ),
                    remaining_ocpus=0.0,
                    remaining_memory_gb=0.0,
                    remaining_block_storage_gb=0.0,
                )
            if config.safety.exclude_minimal_images and "minimal" in img_desc:
                return QuotaCheckResult(
                    allowed=False,
                    reason=(
                        f"Configured image '{inventory.image_name or config.instance.image_ocid}' "
                        "is a Minimal image, which is blocked (safety.exclude_minimal_images=true). "
                        "Select standard Canonical Ubuntu (non-Minimal) ARM64."
                    ),
                    remaining_ocpus=0.0,
                    remaining_memory_gb=0.0,
                    remaining_block_storage_gb=0.0,
                )

        effective_max_ocpus = min(config.resources.max_ocpus, OCI_ALWAYS_FREE_MAX_OCPUS)
        effective_max_mem = min(config.resources.max_memory_gb, OCI_ALWAYS_FREE_MAX_MEMORY_GB)
        effective_max_storage = min(
            config.resources.max_block_storage_gb,
            OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB,
        )

        rem_ocpus = max(0.0, effective_max_ocpus - inventory.total_allocated_ocpus)
        rem_mem = max(0.0, effective_max_mem - inventory.total_allocated_memory_gb)
        rem_storage = max(0.0, effective_max_storage - inventory.total_block_storage_gb)

        if not is_valid_a1_shape_pair(
            candidate.ocpus,
            candidate.memory_in_gbs,
            max_ocpus=effective_max_ocpus,
            max_memory_gb=effective_max_mem,
        ):
            return QuotaCheckResult(
                allowed=False,
                reason=(
                    f"Candidate {candidate.label()} violates Always Free A1 limits "
                    f"(max {effective_max_ocpus} OCPU / {effective_max_mem} GB, memory >= ocpus)."
                ),
                remaining_ocpus=rem_ocpus,
                remaining_memory_gb=rem_mem,
                remaining_block_storage_gb=rem_storage,
            )

        if inventory.non_terminated_a1_count > 0 and not config.resources.allow_multiple_a1_instances:
            return QuotaCheckResult(
                allowed=False,
                reason=(
                    f"Existing non-terminated A1 instance detected ({inventory.non_terminated_a1_count} active). "
                    "Multiple A1 instances are disabled (allow_multiple_a1_instances=false)."
                ),
                remaining_ocpus=rem_ocpus,
                remaining_memory_gb=rem_mem,
                remaining_block_storage_gb=rem_storage,
                existing_instance_blocked=True,
            )

        if inventory.total_allocated_ocpus + candidate.ocpus > effective_max_ocpus:
            return QuotaCheckResult(
                allowed=False,
                reason=(
                    f"Candidate requires {candidate.ocpus} OCPU, but only {rem_ocpus:g} OCPU remain "
                    f"(existing={inventory.total_allocated_ocpus:g}, limit={effective_max_ocpus})."
                ),
                remaining_ocpus=rem_ocpus,
                remaining_memory_gb=rem_mem,
                remaining_block_storage_gb=rem_storage,
            )

        if inventory.total_allocated_memory_gb + candidate.memory_in_gbs > effective_max_mem:
            return QuotaCheckResult(
                allowed=False,
                reason=(
                    f"Candidate requires {candidate.memory_in_gbs} GB RAM, but only {rem_mem:g} GB remain "
                    f"(existing={inventory.total_allocated_memory_gb:g}, limit={effective_max_mem})."
                ),
                remaining_ocpus=rem_ocpus,
                remaining_memory_gb=rem_mem,
                remaining_block_storage_gb=rem_storage,
            )

        boot_gb = config.instance.boot_volume_size_gb
        if boot_gb < MIN_BOOT_VOLUME_GB or boot_gb > effective_max_storage:
            return QuotaCheckResult(
                allowed=False,
                reason=f"Boot volume size {boot_gb} GB is outside safe Always Free bounds ({MIN_BOOT_VOLUME_GB}-{effective_max_storage} GB).",
                remaining_ocpus=rem_ocpus,
                remaining_memory_gb=rem_mem,
                remaining_block_storage_gb=rem_storage,
            )

        if inventory.total_block_storage_gb + boot_gb > effective_max_storage:
            return QuotaCheckResult(
                allowed=False,
                reason=(
                    f"Boot volume ({boot_gb} GB) plus existing block storage ({inventory.total_block_storage_gb:g} GB) "
                    f"exceeds Always Free limit of {effective_max_storage} GB."
                ),
                remaining_ocpus=rem_ocpus,
                remaining_memory_gb=rem_mem,
                remaining_block_storage_gb=rem_storage,
            )

        return QuotaCheckResult(
            allowed=True,
            reason="Within Always Free A1 limits.",
            remaining_ocpus=rem_ocpus,
            remaining_memory_gb=rem_mem,
            remaining_block_storage_gb=rem_storage,
        )

    @staticmethod
    def filter_eligible_configurations(
        candidates: list[ShapeConfigOption],
        config: AppConfig,
        inventory: TenancyInventory,
        configured_region: str | None = None,
    ) -> list[ShapeConfigOption]:
        """Filters priority list down to configurations allowed under current inventory quota."""
        eligible: list[ShapeConfigOption] = []
        for candidate in candidates:
            res = QuotaGuard.check_launch_eligibility(
                config=config,
                inventory=inventory,
                candidate=candidate,
                configured_region=configured_region,
            )
            if res.allowed:
                eligible.append(candidate)
        return eligible
