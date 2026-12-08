"""Tests for QuotaGuard Always Free resource limits and existing instance detection."""

from __future__ import annotations

from config import ShapeConfigOption
from quota_guard import QuotaGuard
from resource_discovery import A1InstanceSummary


def test_allows_max_2_ocpu_12_gb_on_empty_inventory(base_config, empty_inventory):
    res = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(2, 12),
        configured_region="ap-mumbai-1",
    )
    assert res.allowed
    assert res.remaining_ocpus == 2.0
    assert res.remaining_memory_gb == 12.0


def test_blocks_when_existing_a1_instance_detected_by_default(base_config, empty_inventory):
    empty_inventory.a1_instances.append(
        A1InstanceSummary(
            id="ocid1.instance.oc1..existing",
            display_name="existing-a1",
            compartment_id="ocid1.compartment.oc1..testcomp",
            availability_domain="TEST:AP-MUMBAI-1-AD-1",
            shape="VM.Standard.A1.Flex",
            ocpus=1.0,
            memory_in_gbs=6.0,
            lifecycle_state="STOPPED",
        )
    )
    empty_inventory.total_allocated_ocpus = 1.0
    empty_inventory.total_allocated_memory_gb = 6.0

    res = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(1, 6),
        configured_region="ap-mumbai-1",
    )
    assert not res.allowed
    assert res.existing_instance_blocked


def test_allows_remaining_resources_when_allow_multiple_enabled(base_config, empty_inventory):
    base_config.resources.allow_multiple_a1_instances = True
    empty_inventory.a1_instances.append(
        A1InstanceSummary(
            id="ocid1.instance.oc1..existing",
            display_name="existing-a1",
            compartment_id="ocid1.compartment.oc1..testcomp",
            availability_domain="TEST:AP-MUMBAI-1-AD-1",
            shape="VM.Standard.A1.Flex",
            ocpus=1.0,
            memory_in_gbs=6.0,
            lifecycle_state="RUNNING",
        )
    )
    empty_inventory.total_allocated_ocpus = 1.0
    empty_inventory.total_allocated_memory_gb = 6.0

    too_big = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(2, 6),
        configured_region="ap-mumbai-1",
    )
    assert not too_big.allowed

    fits = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(1, 6),
        configured_region="ap-mumbai-1",
    )
    assert fits.allowed


def test_blocks_when_block_storage_exceeds_200_gb(base_config, empty_inventory):
    empty_inventory.total_block_storage_gb = 160.0
    res = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(2, 12),
        configured_region="ap-mumbai-1",
    )
    assert not res.allowed
    assert "200 GB" in res.reason


def test_blocks_non_home_region(base_config, empty_inventory):
    res = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(2, 12),
        configured_region="us-ashburn-1",
    )
    assert not res.allowed
    assert "not tenancy home region" in res.reason


def test_excludes_micro_and_paid_shapes_in_guard(base_config, empty_inventory):
    for bad_shape in ["VM.Standard.E2.1.Micro", "VM.Standard.A2.Flex", "VM.Standard.A4.Flex"]:
        base_config.instance.shape = bad_shape
        res = QuotaGuard.check_launch_eligibility(
            config=base_config,
            inventory=empty_inventory,
            candidate=ShapeConfigOption(1, 1),
            configured_region="ap-mumbai-1",
        )
        assert not res.allowed


def test_blocks_non_ubuntu_image_in_guard(base_config, empty_inventory):
    empty_inventory.image_os = "Oracle Linux"
    empty_inventory.image_name = "Oracle-Linux-8.9-aarch64"
    res = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(2, 12),
        configured_region="ap-mumbai-1",
    )
    assert not res.allowed
    assert "Ubuntu" in res.reason


def test_list_arm_images_filters_to_ubuntu_only(mock_clients):
    from types import SimpleNamespace
    from resource_discovery import list_arm_images
    from tests.conftest import make_oci_response

    mock_clients.compute.list_images.return_value = make_oci_response(
        [
            SimpleNamespace(id="img-ol", operating_system="Oracle Linux", display_name="Oracle-Linux-8-aarch64"),
            SimpleNamespace(id="img-ubu-min", operating_system="Canonical Ubuntu", display_name="Canonical-Ubuntu-24.04-Minimal-aarch64"),
            SimpleNamespace(id="img-ubu", operating_system="Canonical Ubuntu", display_name="Canonical-Ubuntu-24.04-aarch64"),
        ]
    )
    imgs = list_arm_images(mock_clients, "ocid1.compartment.oc1..comp", ubuntu_only=True, exclude_minimal=True)
    assert [i.id for i in imgs] == ["img-ubu"]


def test_blocks_minimal_ubuntu_image_in_guard(base_config, empty_inventory):
    empty_inventory.image_os = "Canonical Ubuntu"
    empty_inventory.image_name = "Canonical-Ubuntu-24.04-Minimal-aarch64"
    res = QuotaGuard.check_launch_eligibility(
        config=base_config,
        inventory=empty_inventory,
        candidate=ShapeConfigOption(2, 12),
        configured_region="ap-mumbai-1",
    )
    assert not res.allowed
    assert "Minimal" in res.reason


def test_fetch_account_limits_parses_ocpu_ram_and_storage(mock_clients):
    from types import SimpleNamespace
    from resource_discovery import fetch_account_limits
    from tests.conftest import make_oci_response

    def fake_avail(service_name, limit_name, compartment_id, **kwargs):
        mapping = {
            ("compute", "standard-a1-core-count"): SimpleNamespace(
                effective_quota_value=2, used=0, available=2, fractional_usage=0.0, fractional_availability=2.0
            ),
            ("compute", "standard-a1-memory-count"): SimpleNamespace(
                effective_quota_value=12, used=0, available=12, fractional_usage=0.0, fractional_availability=12.0
            ),
            ("block-storage", "total-storage-gb"): SimpleNamespace(
                effective_quota_value=200, used=50, available=150, fractional_usage=None, fractional_availability=None
            ),
        }
        return make_oci_response(mapping[(service_name, limit_name)])

    mock_clients.limits.get_resource_availability.side_effect = fake_avail
    summary = fetch_account_limits(mock_clients, ["TEST:AP-MUMBAI-1-AD-1"])
    assert summary.a1_ocpu_limit == 2.0
    assert summary.a1_ocpu_available == 2.0
    assert summary.a1_memory_limit_gb == 12.0
    assert summary.a1_memory_available_gb == 12.0
    assert summary.block_storage_limit_gb == 200.0
    assert summary.block_storage_used_gb == 50.0
    assert summary.block_storage_available_gb == 150.0
    formatted = summary.format_line()
    assert "A1 OCPU: limit=2" in formatted
    assert "A1 RAM: limit=12 GB" in formatted
    assert "Block Storage: limit=200 GB" in formatted
