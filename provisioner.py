"""OCI Ampere A1 instance provisioning, error classification, and lifecycle monitoring."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any, Callable
import uuid

import oci

from config import ALLOWED_SHAPE, AppConfig, ShapeConfigOption, read_ssh_public_key
from logger import get_logger
from oci_client import OciClientBundle, extract_oci_error_details, paginate
from quota_guard import QuotaGuard
from resource_discovery import A1InstanceSummary, TenancyInventory, discover_inventory

logger = get_logger("provisioner")

MANAGED_TAGS = {
    "managed_by": "oci-automation",
    "project": "ubuntu-arm-vps",
}


class ErrorCategory:
    OUT_OF_CAPACITY = "OUT_OF_CAPACITY"
    THROTTLED = "THROTTLED"
    TRANSIENT_ERROR = "TRANSIENT_ERROR"
    NETWORK_AMBIGUOUS = "NETWORK_AMBIGUOUS"
    AUTH_ERROR = "AUTH_ERROR"
    PERMISSION_ERROR = "PERMISSION_ERROR"
    INVALID_CONFIG = "INVALID_CONFIG"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    SAFETY_BLOCKED = "SAFETY_BLOCKED"
    UNKNOWN_ERROR = "UNKNOWN_ERROR"


@dataclass
class LaunchAttemptResult:
    success: bool
    category: str | None = None
    instance_ocid: str | None = None
    lifecycle_state: str | None = None
    availability_domain: str = ""
    fault_domain: str | None = None
    config_option: ShapeConfigOption | None = None
    error_message: str = ""
    oci_error_code: str | None = None
    oci_request_id: str | None = None
    retry_after_seconds: int | None = None
    fatal: bool = False
    should_pause: bool = False
    api_called: bool = False


@dataclass
class InstanceDetailsResult:
    lifecycle_state: str
    private_ip: str | None = None
    public_ip: str | None = None
    failed: bool = False
    failure_reason: str = ""


def classify_oci_error(exc: Exception) -> tuple[str, dict[str, Any]]:
    """Classifies an OCI SDK or transport exception into actionable retry behavior."""
    if isinstance(exc, oci.exceptions.ServiceError):
        details = extract_oci_error_details(exc)
        status = details["status"]
        code = str(details["code"] or "")
        msg = str(details["message"] or "")
        combined = f"{code} {msg}".lower()

        if status == 401 or code in {"NotAuthenticated", "InvalidSignature"}:
            return ErrorCategory.AUTH_ERROR, details
        if "out of host capacity" in combined or "out of capacity" in combined:
            return ErrorCategory.OUT_OF_CAPACITY, details
        if status == 429 or "toomanyrequests" in combined or "throttl" in combined:
            return ErrorCategory.THROTTLED, details
        if "quotaexceeded" in combined or "limitexceeded" in combined or "exceeded your service limit" in combined:
            return ErrorCategory.QUOTA_EXCEEDED, details
        if (
            "image" in combined
            or "subnet" in combined
            or code in {"InvalidParameter", "RelatedResourceNotAuthorizedOrNotFound"}
        ) and status in {400, 404}:
            return ErrorCategory.INVALID_CONFIG, details
        if status == 403 or code in {"NotAuthorized", "NotAuthorizedOrNotFound", "InsufficientServicePermissions"}:
            return ErrorCategory.PERMISSION_ERROR, details
        if status in {500, 502, 503, 504}:
            return ErrorCategory.TRANSIENT_ERROR, details
        return ErrorCategory.UNKNOWN_ERROR, details

    if isinstance(exc, (oci.exceptions.RequestException, TimeoutError, ConnectionError, OSError)):
        return ErrorCategory.NETWORK_AMBIGUOUS, {
            "status": None,
            "code": type(exc).__name__,
            "message": str(exc),
            "request_id": None,
            "retry_after": None,
        }

    return ErrorCategory.UNKNOWN_ERROR, {
        "status": None,
        "code": type(exc).__name__,
        "message": str(exc),
        "request_id": None,
        "retry_after": None,
    }


def parse_retry_after(raw_header: str | int | None) -> int | None:
    if raw_header is None:
        return None
    try:
        val = int(str(raw_header).strip())
        return max(1, val)
    except ValueError:
        return None


def build_launch_instance_details(
    config: AppConfig,
    compartment_id: str,
    availability_domain: str,
    shape_option: ShapeConfigOption,
    ssh_public_key: str,
    fault_domain: str | None = None,
    display_name_override: str | None = None,
) -> oci.core.models.LaunchInstanceDetails:
    """Constructs the official OCI LaunchInstanceDetails payload strictly for A1.Flex."""
    if config.instance.shape != ALLOWED_SHAPE:
        raise ValueError(f"Refusing to build launch payload for forbidden shape '{config.instance.shape}'.")

    effective_name = (display_name_override or config.instance.display_name).strip()
    kwargs: dict[str, Any] = {
        "compartment_id": compartment_id,
        "availability_domain": availability_domain,
        "display_name": effective_name,
        "shape": ALLOWED_SHAPE,
        "shape_config": oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=float(shape_option.ocpus),
            memory_in_gbs=float(shape_option.memory_in_gbs),
        ),
        "source_details": oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=config.instance.image_ocid.strip(),
            boot_volume_size_in_gbs=int(config.instance.boot_volume_size_gb),
        ),
        "create_vnic_details": oci.core.models.CreateVnicDetails(
            subnet_id=config.instance.subnet_ocid.strip(),
            assign_public_ip=bool(config.instance.assign_public_ip),
        ),
        "metadata": {
            "ssh_authorized_keys": ssh_public_key,
        },
        "freeform_tags": dict(MANAGED_TAGS),
    }
    if fault_domain:
        kwargs["fault_domain"] = fault_domain

    return oci.core.models.LaunchInstanceDetails(**kwargs)


def find_matching_managed_instance(
    inventory: TenancyInventory,
    display_name: str,
    availability_domain: str | None = None,
    exclude_ids: set[str] | None = None,
) -> A1InstanceSummary | None:
    """Finds a newly created non-terminated A1 instance managed by this tool."""
    excluded = exclude_ids or set()
    for inst in inventory.a1_instances:
        if inst.id in excluded:
            continue
        tag_match = inst.freeform_tags.get("managed_by") == MANAGED_TAGS["managed_by"]
        name_match = inst.display_name == display_name
        ad_match = availability_domain is None or inst.availability_domain == availability_domain
        if (tag_match or name_match) and ad_match:
            return inst
    return None


class InstanceProvisioner:
    """Handles safe A1 instance creation, idempotency, and lifecycle monitoring."""

    def __init__(self, clients: OciClientBundle, config: AppConfig) -> None:
        self.clients = clients
        self.config = config

    def attempt_launch(
        self,
        inventory: TenancyInventory,
        availability_domain: str,
        shape_option: ShapeConfigOption,
        fault_domain: str | None = None,
        display_name_override: str | None = None,
        retry_token: str | None = None,
        dry_run: bool = False,
        before_api_call: Callable[[str], None] | None = None,
    ) -> LaunchAttemptResult:
        """Validates quota/safety and sends at most one CreateInstance (launch_instance) request."""
        quota = QuotaGuard.check_launch_eligibility(
            config=self.config,
            inventory=inventory,
            candidate=shape_option,
            configured_region=self.clients.configured_region,
        )
        if not quota.allowed:
            return LaunchAttemptResult(
                success=False,
                category=ErrorCategory.SAFETY_BLOCKED,
                availability_domain=availability_domain,
                fault_domain=fault_domain,
                config_option=shape_option,
                error_message=quota.reason,
                fatal=quota.existing_instance_blocked or ("not Ubuntu" in quota.reason),
                should_pause=quota.existing_instance_blocked or ("not Ubuntu" in quota.reason),
                api_called=False,
            )

        ssh_path = self.config.instance.resolved_ssh_public_key_file()
        if ssh_path is None:
            return LaunchAttemptResult(
                success=False,
                category=ErrorCategory.INVALID_CONFIG,
                availability_domain=availability_domain,
                fault_domain=fault_domain,
                config_option=shape_option,
                error_message="SSH public key file path is not configured.",
                should_pause=True,
                api_called=False,
            )
        ssh_key = read_ssh_public_key(ssh_path)

        details = build_launch_instance_details(
            config=self.config,
            compartment_id=inventory.target_compartment_ocid,
            availability_domain=availability_domain,
            shape_option=shape_option,
            ssh_public_key=ssh_key,
            fault_domain=fault_domain,
            display_name_override=display_name_override,
        )

        # Final hard shape assertion directly on the payload object before dispatch
        if details.shape != ALLOWED_SHAPE:
            return LaunchAttemptResult(
                success=False,
                category=ErrorCategory.SAFETY_BLOCKED,
                availability_domain=availability_domain,
                fault_domain=fault_domain,
                config_option=shape_option,
                error_message=f"Payload shape '{details.shape}' failed final safety check.",
                fatal=True,
                should_pause=True,
                api_called=False,
            )

        if dry_run:
            logger.info(
                "[DRY RUN] Would launch %s (%s, Ubuntu) in %s / %s [no API call made].",
                ALLOWED_SHAPE,
                shape_option.label(),
                availability_domain,
                fault_domain or "Auto",
            )
            return LaunchAttemptResult(
                success=False,
                category=ErrorCategory.OUT_OF_CAPACITY,
                availability_domain=availability_domain,
                fault_domain=fault_domain,
                config_option=shape_option,
                error_message="Dry-run simulation (CreateInstance not called)",
                api_called=False,
            )

        token = retry_token or uuid.uuid4().hex
        if before_api_call is not None:
            before_api_call(token)

        try:
            response = self.clients.compute.launch_instance(
                details,
                opc_retry_token=token,
            )
            instance = response.data
            return LaunchAttemptResult(
                success=True,
                instance_ocid=str(getattr(instance, "id", "")),
                lifecycle_state=str(getattr(instance, "lifecycle_state", "PROVISIONING")),
                availability_domain=availability_domain,
                fault_domain=getattr(instance, "fault_domain", None) or fault_domain,
                config_option=shape_option,
                api_called=True,
            )
        except Exception as exc:
            category, err_info = classify_oci_error(exc)

            # Ambiguous network/timeout: verify whether OCI actually created the instance!
            if category == ErrorCategory.NETWORK_AMBIGUOUS:
                logger.warning(
                    "Ambiguous network/timeout during launch_instance (%s); checking existing instances...",
                    err_info["message"],
                )
                try:
                    known_ids = {inst.id for inst in inventory.a1_instances}
                    refreshed = discover_inventory(self.clients, self.config)
                    found = find_matching_managed_instance(
                        refreshed,
                        display_name=(display_name_override or self.config.instance.display_name).strip(),
                        availability_domain=availability_domain,
                        exclude_ids=known_ids,
                    )
                    if found is not None:
                        logger.info(
                            "Recovered created instance %s [%s] after ambiguous timeout!",
                            found.id,
                            found.lifecycle_state,
                        )
                        return LaunchAttemptResult(
                            success=True,
                            instance_ocid=found.id,
                            lifecycle_state=found.lifecycle_state,
                            availability_domain=found.availability_domain,
                            fault_domain=fault_domain,
                            config_option=shape_option,
                            api_called=True,
                        )
                except Exception as check_exc:
                    logger.warning("Failed post-timeout inventory check: %s", check_exc)

            fatal = category in {ErrorCategory.AUTH_ERROR, ErrorCategory.PERMISSION_ERROR}
            should_pause = category in {ErrorCategory.INVALID_CONFIG, ErrorCategory.SAFETY_BLOCKED}
            return LaunchAttemptResult(
                success=False,
                category=category,
                availability_domain=availability_domain,
                fault_domain=fault_domain,
                config_option=shape_option,
                error_message=str(err_info["message"] or category),
                oci_error_code=str(err_info["code"]) if err_info["code"] else None,
                oci_request_id=str(err_info["request_id"]) if err_info["request_id"] else None,
                retry_after_seconds=parse_retry_after(err_info["retry_after"]),
                fatal=fatal,
                should_pause=should_pause,
                api_called=True,
            )

    def fetch_instance_network_details(
        self,
        compartment_id: str,
        instance_ocid: str,
    ) -> InstanceDetailsResult:
        """Fetches instance lifecycle state and VNIC private/public IPs."""
        inst = self.clients.compute.get_instance(instance_ocid).data
        lifecycle = str(getattr(inst, "lifecycle_state", "UNKNOWN")).upper()
        private_ip: str | None = None
        public_ip: str | None = None

        if lifecycle in {"TERMINATED", "TERMINATING"}:
            return InstanceDetailsResult(
                lifecycle_state=lifecycle,
                failed=True,
                failure_reason=f"Instance entered {lifecycle} state after creation.",
            )

        try:
            attachments = paginate(
                self.clients.compute.list_vnic_attachments,
                compartment_id,
                instance_id=instance_ocid,
            )
            attached = [
                a for a in attachments if str(getattr(a, "lifecycle_state", "")).upper() == "ATTACHED"
            ] or attachments
            if attached:
                vnic_id = getattr(attached[0], "vnic_id", None)
                if vnic_id:
                    vnic = self.clients.virtual_network.get_vnic(vnic_id).data
                    private_ip = getattr(vnic, "private_ip", None)
                    public_ip = getattr(vnic, "public_ip", None)
        except Exception as exc:
            logger.debug("VNIC details not ready yet for %s: %s", instance_ocid, exc)

        return InstanceDetailsResult(
            lifecycle_state=lifecycle,
            private_ip=private_ip,
            public_ip=public_ip,
        )

    def wait_for_running(
        self,
        compartment_id: str,
        instance_ocid: str,
        poll_interval_seconds: int = 30,
        max_wait_seconds: int = 1800,
        sleep_fn: Callable[[float], None] = time.sleep,
        stop_requested: Callable[[], bool] | None = None,
    ) -> InstanceDetailsResult:
        """Polls instance lifecycle every 30s until RUNNING or terminal failure."""
        deadline = time.monotonic() + max_wait_seconds
        while True:
            details = self.fetch_instance_network_details(compartment_id, instance_ocid)
            logger.info("Instance %s lifecycle state: %s", instance_ocid, details.lifecycle_state)
            if details.lifecycle_state == "RUNNING":
                return details
            if details.failed:
                return details
            if stop_requested and stop_requested():
                return details
            if time.monotonic() >= deadline:
                return InstanceDetailsResult(
                    lifecycle_state=details.lifecycle_state,
                    private_ip=details.private_ip,
                    public_ip=details.public_ip,
                    failed=False,
                    failure_reason="Timed out waiting for RUNNING state (instance still provisioning).",
                )
            sleep_fn(poll_interval_seconds)
