"""Official OCI Python SDK client initialization, credential loading, and region validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import oci

from config import AppConfig
from logger import get_logger, register_secret

logger = get_logger("oci_client")


class OciClientError(RuntimeError):
    """Base error for OCI SDK initialization and validation."""


class OciAuthenticationError(OciClientError):
    """Raised when OCI API credentials or key files fail validation or authentication."""


class HomeRegionMismatchError(OciClientError):
    """Raised when the configured OCI region is not the tenancy's home region."""


@dataclass
class OciClientBundle:
    """Container holding authenticated OCI service clients and validated tenancy info."""

    oci_config: dict[str, Any]
    identity: Any
    compute: Any
    virtual_network: Any
    blockstorage: Any
    tenancy_ocid: str
    configured_region: str
    limits: Any = None
    home_region: str = ""
    home_region_key: str = ""
    tenancy_name: str = ""


def paginate(list_func: Callable[..., Any], *args: Any, **kwargs: Any) -> list[Any]:
    """Collects all pages from an OCI list API call using official SDK pagination."""
    response = oci.pagination.list_call_get_all_results(list_func, *args, **kwargs)
    return list(response.data or [])


def extract_oci_error_details(exc: Exception) -> dict[str, str | int | None]:
    """Extracts structured fields from an OCI ServiceError or generic exception."""
    if isinstance(exc, oci.exceptions.ServiceError):
        headers = exc.headers or {}
        retry_after = None
        for key, val in headers.items():
            if key.lower() == "retry-after":
                retry_after = val
                break
        request_id = getattr(exc, "request_id", None) or headers.get("opc-request-id")
        return {
            "status": exc.status,
            "code": exc.code,
            "message": exc.message,
            "request_id": request_id,
            "retry_after": retry_after,
        }
    return {
        "status": None,
        "code": type(exc).__name__,
        "message": str(exc),
        "request_id": None,
        "retry_after": None,
    }


def create_oci_clients(app_config: AppConfig) -> OciClientBundle:
    """Loads OCI API signing config, initializes official clients, and validates home region."""
    config_file = app_config.oci.resolved_config_file()
    profile = app_config.oci.profile.strip() or "DEFAULT"

    if not config_file.exists():
        raise OciAuthenticationError(
            f"OCI configuration file not found at '{config_file}'. "
            "Set up ~/.oci/config with your OCI API Signing Key first."
        )

    try:
        oci_cfg = oci.config.from_file(file_location=str(config_file), profile_name=profile)
        oci.config.validate_config(oci_cfg)
    except Exception as exc:
        raise OciAuthenticationError(
            f"Failed to load or validate OCI config profile '{profile}' from '{config_file}': {exc}"
        ) from exc

    # Never log private keys or passphrases
    if oci_cfg.get("pass_phrase"):
        register_secret(str(oci_cfg["pass_phrase"]))
    if oci_cfg.get("key_content"):
        register_secret(str(oci_cfg["key_content"]))

    tenancy_ocid = str(oci_cfg.get("tenancy", "")).strip()
    configured_region = str(oci_cfg.get("region", "")).strip()

    try:
        identity = oci.identity.IdentityClient(oci_cfg)
        compute = oci.core.ComputeClient(oci_cfg)
        virtual_network = oci.core.VirtualNetworkClient(oci_cfg)
        blockstorage = oci.core.BlockstorageClient(oci_cfg)
        limits = oci.limits.LimitsClient(oci_cfg)
    except Exception as exc:
        raise OciAuthenticationError(f"Failed to initialize OCI SDK clients: {exc}") from exc

    bundle = OciClientBundle(
        oci_config=oci_cfg,
        identity=identity,
        compute=compute,
        virtual_network=virtual_network,
        blockstorage=blockstorage,
        limits=limits,
        tenancy_ocid=tenancy_ocid,
        configured_region=configured_region,
    )

    verify_authentication_and_home_region(bundle, app_config)
    return bundle


def verify_authentication_and_home_region(bundle: OciClientBundle, app_config: AppConfig) -> None:
    """Verifies OCI API signing works and confirms the configured region is the home region."""
    try:
        tenancy_resp = bundle.identity.get_tenancy(bundle.tenancy_ocid)
        tenancy = tenancy_resp.data
        bundle.tenancy_name = getattr(tenancy, "name", "") or ""
        bundle.home_region_key = getattr(tenancy, "home_region_key", "") or ""

        subscriptions = bundle.identity.list_region_subscriptions(bundle.tenancy_ocid).data or []
    except oci.exceptions.ServiceError as exc:
        details = extract_oci_error_details(exc)
        raise OciAuthenticationError(
            f"OCI authentication failed (status={details['status']}, code={details['code']}, "
            f"request_id={details['request_id']}): {details['message']}"
        ) from exc
    except Exception as exc:
        raise OciAuthenticationError(f"OCI connection/authentication failed: {exc}") from exc

    home_sub = next((s for s in subscriptions if getattr(s, "is_home_region", False)), None)
    if home_sub is None and bundle.home_region_key:
        home_sub = next(
            (s for s in subscriptions if getattr(s, "region_key", None) == bundle.home_region_key),
            None,
        )

    if home_sub is None:
        raise HomeRegionMismatchError(
            "Unable to determine tenancy home region from OCI region subscriptions."
        )

    bundle.home_region = str(getattr(home_sub, "region_name", "")).strip()

    if app_config.safety.require_home_region:
        if bundle.configured_region.lower() != bundle.home_region.lower():
            raise HomeRegionMismatchError(
                f"Configured OCI region '{bundle.configured_region}' is NOT your tenancy home region "
                f"'{bundle.home_region}'. Always Free A1 provisioning is restricted to your home region."
            )
        expected_cfg_region = app_config.oci.home_region.strip()
        if expected_cfg_region and expected_cfg_region.lower() != bundle.home_region.lower():
            raise HomeRegionMismatchError(
                f"config.yaml oci.home_region '{expected_cfg_region}' does not match your actual "
                f"tenancy home region '{bundle.home_region}'."
            )

    logger.info("OCI authentication successful.")
    logger.info("Home region: %s", bundle.home_region)
