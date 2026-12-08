"""Shared fixtures and fake OCI SDK objects for unit tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from config import (
    AppConfig,
    InstanceSettings,
    NotificationsSettings,
    OciSettings,
    ResourcesSettings,
    RetrySettings,
    SafetySettings,
    TelegramCredentials,
)
from oci_client import OciClientBundle
from resource_discovery import TenancyInventory


@pytest.fixture
def ssh_pub_file(tmp_path: Path) -> Path:
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyForUnitTestsOnly test@localhost\n", encoding="utf-8")
    return pub


@pytest.fixture
def oci_config_file(tmp_path: Path) -> Path:
    key_file = tmp_path / "dummy_api.pem"
    key_file.write_text("DUMMY_TEST_PATH_ONLY", encoding="utf-8")
    cfg = tmp_path / "oci_config"
    cfg.write_text(
        "[DEFAULT]\n"
        "user=ocid1.user.oc1..testuser\n"
        "fingerprint=aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99\n"
        "tenancy=ocid1.tenancy.oc1..testtenancy\n"
        "region=ap-mumbai-1\n"
        f"key_file={key_file}\n",
        encoding="utf-8",
    )
    return cfg


@pytest.fixture
def base_config(tmp_path: Path, ssh_pub_file: Path, oci_config_file: Path) -> AppConfig:
    return AppConfig(
        oci=OciSettings(
            config_file=str(oci_config_file),
            profile="DEFAULT",
            compartment_ocid="ocid1.compartment.oc1..testcomp",
            home_region="ap-mumbai-1",
        ),
        instance=InstanceSettings(
            shape="VM.Standard.A1.Flex",
            display_name="ubuntu-arm-vps",
            image_ocid="ocid1.image.oc1.ap-mumbai-1.testarmimage",
            subnet_ocid="ocid1.subnet.oc1.ap-mumbai-1.testsubnet",
            ssh_public_key_file=str(ssh_pub_file),
            boot_volume_size_gb=50,
            assign_public_ip=True,
        ),
        resources=ResourcesSettings(
            max_ocpus=2,
            max_memory_gb=12,
            max_block_storage_gb=200,
            allow_multiple_a1_instances=False,
        ),
        retry=RetrySettings(
            interval_seconds=120,
            respect_retry_after=True,
            exponential_backoff=True,
            max_backoff_seconds=900,
            lifecycle_poll_interval_seconds=1,
        ),
        notifications=NotificationsSettings(
            enabled=True,
            notify_every_attempt=True,
            notify_on_start=True,
            notify_on_success=True,
            notify_on_fatal_error=True,
            timezone="Asia/Kolkata",
        ),
        safety=SafetySettings(),
        telegram=TelegramCredentials(bot_token="123456:TEST_BOT_TOKEN", chat_id="999999"),
        config_path=tmp_path / "config.yaml",
        env_path=tmp_path / ".env",
    )


@pytest.fixture
def empty_inventory() -> TenancyInventory:
    return TenancyInventory(
        tenancy_ocid="ocid1.tenancy.oc1..testtenancy",
        tenancy_name="test-tenancy",
        home_region="ap-mumbai-1",
        target_compartment_ocid="ocid1.compartment.oc1..testcomp",
        accessible_compartments=["ocid1.tenancy.oc1..testtenancy", "ocid1.compartment.oc1..testcomp"],
        availability_domains=["TEST:AP-MUMBAI-1-AD-1"],
        a1_instances=[],
        total_allocated_ocpus=0.0,
        total_allocated_memory_gb=0.0,
        total_block_storage_gb=0.0,
    )


@pytest.fixture
def mock_clients() -> OciClientBundle:
    import oci

    identity = MagicMock(spec=oci.identity.IdentityClient)
    compute = MagicMock(spec=oci.core.ComputeClient)
    virtual_network = MagicMock(spec=oci.core.VirtualNetworkClient)
    blockstorage = MagicMock(spec=oci.core.BlockstorageClient)
    limits = MagicMock(spec=oci.limits.LimitsClient)

    for method_name in ("list_availability_domains", "list_compartments", "list_fault_domains"):
        getattr(identity, method_name).__name__ = method_name
    for method_name in ("list_instances", "list_images", "list_vnic_attachments", "list_boot_volume_attachments"):
        getattr(compute, method_name).__name__ = method_name
    for method_name in ("list_vcns", "list_subnets"):
        getattr(virtual_network, method_name).__name__ = method_name
    for method_name in ("list_boot_volumes", "list_volumes"):
        getattr(blockstorage, method_name).__name__ = method_name
    limits.list_limit_values.__name__ = "list_limit_values"

    return OciClientBundle(
        oci_config={"tenancy": "ocid1.tenancy.oc1..testtenancy", "region": "ap-mumbai-1"},
        identity=identity,
        compute=compute,
        virtual_network=virtual_network,
        blockstorage=blockstorage,
        limits=limits,
        tenancy_ocid="ocid1.tenancy.oc1..testtenancy",
        configured_region="ap-mumbai-1",
        home_region="ap-mumbai-1",
        home_region_key="BOM",
        tenancy_name="test-tenancy",
    )


def make_oci_response(data):
    import oci

    return oci.response.Response(status=200, headers={}, data=data, request=None)
