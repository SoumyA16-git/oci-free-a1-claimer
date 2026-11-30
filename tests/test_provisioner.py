"""Tests for OCI client auth/home-region checks and InstanceProvisioner."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import oci
import pytest

from config import ALLOWED_SHAPE, ShapeConfigOption
from oci_client import HomeRegionMismatchError, OciAuthenticationError, verify_authentication_and_home_region
from provisioner import ErrorCategory, InstanceProvisioner
from tests.conftest import make_oci_response


def test_authentication_failure_raises_error(base_config, mock_clients):
    mock_clients.identity.get_tenancy.side_effect = oci.exceptions.ServiceError(
        status=401,
        code="NotAuthenticated",
        headers={"opc-request-id": "req-auth-1"},
        message="The required information to complete authentication was not provided.",
    )
    with pytest.raises(OciAuthenticationError, match="NotAuthenticated"):
        verify_authentication_and_home_region(mock_clients, base_config)


def test_home_region_mismatch_raises_error(base_config, mock_clients):
    mock_clients.configured_region = "us-ashburn-1"
    mock_clients.identity.get_tenancy.return_value = make_oci_response(
        SimpleNamespace(name="my-tenancy", home_region_key="BOM")
    )
    mock_clients.identity.list_region_subscriptions.return_value = make_oci_response(
        [
            SimpleNamespace(region_key="BOM", region_name="ap-mumbai-1", is_home_region=True),
            SimpleNamespace(region_key="IAD", region_name="us-ashburn-1", is_home_region=False),
        ]
    )
    with pytest.raises(HomeRegionMismatchError, match="ap-mumbai-1"):
        verify_authentication_and_home_region(mock_clients, base_config)


def test_dry_run_never_calls_launch_instance(base_config, empty_inventory, mock_clients):
    provisioner = InstanceProvisioner(mock_clients, base_config)
    result = provisioner.attempt_launch(
        inventory=empty_inventory,
        availability_domain="TEST:AP-MUMBAI-1-AD-1",
        shape_option=ShapeConfigOption(2, 12),
        dry_run=True,
    )
    assert not result.success
    assert not result.api_called
    mock_clients.compute.launch_instance.assert_not_called()


def test_out_of_host_capacity_classification(base_config, empty_inventory, mock_clients):
    mock_clients.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
        status=500,
        code="InternalError",
        headers={"opc-request-id": "req-cap-1"},
        message="Out of host capacity.",
    )
    provisioner = InstanceProvisioner(mock_clients, base_config)
    result = provisioner.attempt_launch(
        inventory=empty_inventory,
        availability_domain="TEST:AP-MUMBAI-1-AD-1",
        shape_option=ShapeConfigOption(2, 12),
        dry_run=False,
    )
    assert not result.success
    assert result.api_called
    assert result.category == ErrorCategory.OUT_OF_CAPACITY
    assert not result.fatal


def test_successful_launch_uses_a1_flex_and_retry_token(base_config, empty_inventory, mock_clients):
    mock_clients.compute.launch_instance.return_value = make_oci_response(
        SimpleNamespace(id="ocid1.instance.oc1.ap-mumbai-1.newvm", lifecycle_state="PROVISIONING")
    )
    provisioner = InstanceProvisioner(mock_clients, base_config)
    result = provisioner.attempt_launch(
        inventory=empty_inventory,
        availability_domain="TEST:AP-MUMBAI-1-AD-1",
        shape_option=ShapeConfigOption(2, 12),
        retry_token="fixed-token-123",
        dry_run=False,
    )
    assert result.success
    assert result.instance_ocid == "ocid1.instance.oc1.ap-mumbai-1.newvm"
    assert result.lifecycle_state == "PROVISIONING"

    call_args = mock_clients.compute.launch_instance.call_args
    payload = call_args.args[0]
    assert payload.shape == ALLOWED_SHAPE
    assert payload.shape_config.ocpus == 2.0
    assert payload.shape_config.memory_in_gbs == 12.0
    assert payload.source_details.boot_volume_size_in_gbs == 50
    assert payload.freeform_tags["managed_by"] == "oci-free-claimer"
    assert call_args.kwargs["opc_retry_token"] == "fixed-token-123"


def test_ambiguous_timeout_recovers_existing_instance(base_config, empty_inventory, mock_clients, monkeypatch):
    mock_clients.compute.launch_instance.side_effect = oci.exceptions.RequestException("Read timed out")

    from dataclasses import replace
    from resource_discovery import A1InstanceSummary

    recovered_inventory = replace(
        empty_inventory,
        a1_instances=[
            A1InstanceSummary(
                id="ocid1.instance.oc1..recovered",
                display_name="OCI-Free-A1-Claimer",
                compartment_id="ocid1.compartment.oc1..testcomp",
                availability_domain="TEST:AP-MUMBAI-1-AD-1",
                shape=ALLOWED_SHAPE,
                ocpus=2.0,
                memory_in_gbs=12.0,
                lifecycle_state="PROVISIONING",
                freeform_tags={"managed_by": "oci-free-claimer"},
            )
        ],
    )
    monkeypatch.setattr("provisioner.discover_inventory", lambda clients, cfg: recovered_inventory)

    provisioner = InstanceProvisioner(mock_clients, base_config)
    result = provisioner.attempt_launch(
        inventory=empty_inventory,
        availability_domain="TEST:AP-MUMBAI-1-AD-1",
        shape_option=ShapeConfigOption(2, 12),
        dry_run=False,
    )
    assert result.success
    assert result.instance_ocid == "ocid1.instance.oc1..recovered"
