"""Tests for RetryEngine scheduling, AD rotation, crash recovery, and duplicate prevention."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import oci

from config import ALLOWED_SHAPE, ShapeConfigOption
from resource_discovery import A1InstanceSummary
from retry_engine import RetryEngine
from state_manager import ClaimerState, ProcessLock, ProcessLockError, StateManager
from telegram_bot import TelegramNotifier
from tests.conftest import make_oci_response


def _make_notifier(base_config) -> TelegramNotifier:
    notifier = TelegramNotifier(base_config.telegram, base_config.notifications)
    notifier.send_message = MagicMock(return_value=(True, "OK"))
    return notifier


def test_ad_rotation_and_restart_from_largest_config(base_config, empty_inventory, mock_clients, tmp_path: Path):
    base_config.resources.custom_configurations = [
        {"ocpus": 2, "memory_in_gbs": 12},
        {"ocpus": 1, "memory_in_gbs": 6},
    ]
    empty_inventory.availability_domains = ["AD-1", "AD-2"]

    state_mgr = StateManager(tmp_path / "state.json")
    notifier = _make_notifier(base_config)
    sleep_calls: list[float] = []

    attempt_configs: list[tuple[float, float, str]] = []

    def fake_launch(details, opc_retry_token=None):
        attempt_configs.append(
            (details.shape_config.ocpus, details.shape_config.memory_in_gbs, details.availability_domain)
        )
        if len(attempt_configs) <= 4:
            raise oci.exceptions.ServiceError(
                status=500,
                code="InternalError",
                headers={},
                message="Out of host capacity.",
            )
        return make_oci_response(SimpleNamespace(id="ocid1.instance.oc1..win", lifecycle_state="PROVISIONING"))

    mock_clients.compute.launch_instance.side_effect = fake_launch
    mock_clients.compute.get_instance.side_effect = [
        make_oci_response(SimpleNamespace(id="ocid1.instance.oc1..win", lifecycle_state="PROVISIONING")),
        make_oci_response(SimpleNamespace(id="ocid1.instance.oc1..win", lifecycle_state="RUNNING")),
    ]
    mock_clients.compute.list_vnic_attachments.return_value = make_oci_response(
        [SimpleNamespace(lifecycle_state="ATTACHED", vnic_id="ocid1.vnic.1")]
    )
    mock_clients.virtual_network.get_vnic.return_value = make_oci_response(
        SimpleNamespace(private_ip="10.0.0.5", public_ip="129.154.1.10")
    )

    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda sec: sleep_calls.append(sec),
    )

    final_state = engine.run(dry_run=False, once=False)

    # 4 failed attempts covering (2/12 AD1, 2/12 AD2, 1/6 AD1, 1/6 AD2), then wrapped back to 2/12 AD1!
    assert attempt_configs == [
        (2.0, 12.0, "AD-1"),
        (2.0, 12.0, "AD-2"),
        (1.0, 6.0, "AD-1"),
        (1.0, 6.0, "AD-2"),
        (2.0, 12.0, "AD-1"),
    ]
    # 4 failed attempts slept 120s each, plus 1 lifecycle poll sleep
    assert sleep_calls[:4] == [120, 120, 120, 120]
    assert final_state.script_status == "succeeded"
    assert final_state.should_stop is True
    assert final_state.created_instance_ocid == "ocid1.instance.oc1..win"
    assert final_state.last_known_ips == {"private_ip": "10.0.0.5", "public_ip": "129.154.1.10"}

    # Check Telegram got: started + 4 failures + initial PROVISIONING success + final RUNNING success = 7
    assert notifier.send_message.call_count == 7


def test_crash_recovery_resumes_from_state_json_and_prevents_duplicate(
    base_config, empty_inventory, mock_clients, tmp_path: Path
):
    state_mgr = StateManager(tmp_path / "state.json")
    state_mgr.save(
        ClaimerState(
            script_status="succeeded",
            total_attempt_count=12,
            successful_attempt_count=1,
            created_instance_ocid="ocid1.instance.oc1..already",
            instance_lifecycle_state="RUNNING",
            should_stop=True,
        )
    )
    notifier = _make_notifier(base_config)
    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda s: None,
    )
    final_state = engine.run(dry_run=False, once=False)
    mock_clients.compute.launch_instance.assert_not_called()
    assert final_state.created_instance_ocid == "ocid1.instance.oc1..already"


def test_crash_recovery_from_pending_launch_finds_instance(
    base_config, empty_inventory, mock_clients, tmp_path: Path
):
    state_mgr = StateManager(tmp_path / "state.json")
    state_mgr.save(
        ClaimerState(
            script_status="running",
            total_attempt_count=3,
            pending_launch={
                "retry_token": "tok-crash",
                "display_name": "ubuntu-arm-vps",
                "availability_domain": "TEST:AP-MUMBAI-1-AD-1",
                "ocpus": 2,
                "memory_in_gbs": 12,
            },
        )
    )
    empty_inventory.a1_instances = [
        A1InstanceSummary(
            id="ocid1.instance.oc1..crashedmidcall",
            display_name="ubuntu-arm-vps",
            compartment_id="ocid1.compartment.oc1..testcomp",
            availability_domain="TEST:AP-MUMBAI-1-AD-1",
            shape=ALLOWED_SHAPE,
            ocpus=2.0,
            memory_in_gbs=12.0,
            lifecycle_state="RUNNING",
            freeform_tags={"managed_by": "oci-automation"},
        )
    ]
    mock_clients.compute.get_instance.return_value = make_oci_response(
        SimpleNamespace(id="ocid1.instance.oc1..crashedmidcall", lifecycle_state="RUNNING")
    )
    mock_clients.compute.list_vnic_attachments.return_value = make_oci_response([])

    notifier = _make_notifier(base_config)
    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda s: None,
    )
    final_state = engine.run(dry_run=False, once=False)
    mock_clients.compute.launch_instance.assert_not_called()
    assert final_state.created_instance_ocid == "ocid1.instance.oc1..crashedmidcall"
    assert final_state.should_stop is True
    assert final_state.pending_launch is None


def test_dry_run_never_creates_instance_and_respects_once(
    base_config, empty_inventory, mock_clients, tmp_path: Path
):
    state_mgr = StateManager(tmp_path / "state.json")
    notifier = _make_notifier(base_config)
    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda s: None,
    )
    final_state = engine.run(dry_run=True, once=True)
    mock_clients.compute.launch_instance.assert_not_called()
    assert final_state.total_attempt_count == 1
    assert final_state.created_instance_ocid is None


def test_process_lock_prevents_concurrent_instances(tmp_path: Path):
    lock_file = tmp_path / "claimer.lock"
    lock1 = ProcessLock(lock_file)
    lock2 = ProcessLock(lock_file)
    lock1.acquire()
    try:
        try:
            lock2.acquire()
            assert False, "Expected ProcessLockError for second concurrent lock"
        except ProcessLockError:
            pass
    finally:
        lock1.release()


def test_http_429_respects_retry_after_and_live_once_stops(
    base_config, empty_inventory, mock_clients, tmp_path: Path
):
    state_mgr = StateManager(tmp_path / "state.json")
    notifier = _make_notifier(base_config)
    sleep_calls: list[float] = []

    mock_clients.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
        status=429,
        code="TooManyRequests",
        headers={"Retry-After": "240", "opc-request-id": "req-429"},
        message="Too many requests",
    )

    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda sec: sleep_calls.append(sec),
    )

    # First verify --live --once makes at most 1 call and exits without sleeping
    once_state = engine.run(dry_run=False, once=True)
    assert mock_clients.compute.launch_instance.call_count == 1
    assert once_state.total_attempt_count == 1
    assert sleep_calls == []

    # Verify delay calculation respects Retry-After=240s
    from provisioner import ErrorCategory, LaunchAttemptResult

    res_429 = LaunchAttemptResult(
        success=False,
        category=ErrorCategory.THROTTLED,
        retry_after_seconds=240,
    )
    assert engine._compute_next_delay(res_429, consecutive_transient_errors=1) == 240


def test_multi_ad_and_multi_fault_domain_rotation(base_config, empty_inventory, mock_clients, tmp_path: Path):
    base_config.resources.custom_configurations = [
        {"ocpus": 2, "memory_in_gbs": 12},
        {"ocpus": 1, "memory_in_gbs": 6},
    ]
    empty_inventory.availability_domains = ["AD-1", "AD-2"]
    empty_inventory.fault_domains_by_ad = {
        "AD-1": ["FAULT-DOMAIN-1", "FAULT-DOMAIN-2"],
        "AD-2": ["FAULT-DOMAIN-1", "FAULT-DOMAIN-2"],
    }
    empty_inventory.image_os = "Canonical Ubuntu"
    empty_inventory.image_name = "Canonical-Ubuntu-24.04-aarch64"

    state_mgr = StateManager(tmp_path / "state.json")
    notifier = _make_notifier(base_config)
    attempts: list[tuple[float, float, str, str | None]] = []

    def fake_launch(details, opc_retry_token=None):
        attempts.append(
            (
                details.shape_config.ocpus,
                details.shape_config.memory_in_gbs,
                details.availability_domain,
                details.fault_domain,
            )
        )
        # Fail through all 2 configs x 2 ADs x 2 FDs = 8 attempts, succeed on wrap-around attempt #9
        if len(attempts) <= 8:
            raise oci.exceptions.ServiceError(
                status=500,
                code="InternalError",
                headers={},
                message="Out of host capacity.",
            )
        return make_oci_response(
            SimpleNamespace(
                id="ocid1.instance.oc1..fdwin",
                lifecycle_state="RUNNING",
                fault_domain=details.fault_domain,
            )
        )

    mock_clients.compute.launch_instance.side_effect = fake_launch
    mock_clients.compute.get_instance.return_value = make_oci_response(
        SimpleNamespace(id="ocid1.instance.oc1..fdwin", lifecycle_state="RUNNING")
    )
    mock_clients.compute.list_vnic_attachments.return_value = make_oci_response([])

    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda s: None,
    )
    final_state = engine.run(dry_run=False, once=False)

    assert attempts == [
        (2.0, 12.0, "AD-1", "FAULT-DOMAIN-1"),
        (2.0, 12.0, "AD-1", "FAULT-DOMAIN-2"),
        (2.0, 12.0, "AD-2", "FAULT-DOMAIN-1"),
        (2.0, 12.0, "AD-2", "FAULT-DOMAIN-2"),
        (1.0, 6.0, "AD-1", "FAULT-DOMAIN-1"),
        (1.0, 6.0, "AD-1", "FAULT-DOMAIN-2"),
        (1.0, 6.0, "AD-2", "FAULT-DOMAIN-1"),
        (1.0, 6.0, "AD-2", "FAULT-DOMAIN-2"),
        (2.0, 12.0, "AD-1", "FAULT-DOMAIN-1"),
    ]
    assert final_state.script_status == "succeeded"
    assert final_state.last_successful_configuration["fault_domain"] == "FAULT-DOMAIN-1"


def test_fixed_interval_from_config_used_across_attempts(base_config, empty_inventory, mock_clients, tmp_path: Path):
    base_config.retry.interval_seconds = 75
    base_config.retry.exponential_backoff = False
    base_config.resources.custom_configurations = [{"ocpus": 2, "memory_in_gbs": 12}]
    empty_inventory.availability_domains = ["AD-1"]
    empty_inventory.fault_domains_by_ad = {"AD-1": ["FAULT-DOMAIN-1"]}

    state_mgr = StateManager(tmp_path / "state.json")
    notifier = _make_notifier(base_config)
    sleep_calls: list[float] = []
    attempts = 0

    def fake_launch(details, opc_retry_token=None):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise oci.exceptions.ServiceError(
                status=500,
                code="InternalError",
                headers={},
                message="Out of host capacity.",
            )
        return make_oci_response(SimpleNamespace(id="ocid1.instance.oc1..sched", lifecycle_state="RUNNING"))

    mock_clients.compute.launch_instance.side_effect = fake_launch
    mock_clients.compute.get_instance.return_value = make_oci_response(
        SimpleNamespace(id="ocid1.instance.oc1..sched", lifecycle_state="RUNNING")
    )
    mock_clients.compute.list_vnic_attachments.return_value = make_oci_response([])

    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda sec: sleep_calls.append(sec),
    )
    final_state = engine.run(dry_run=False, once=False)

    assert final_state.script_status == "succeeded"
    assert sleep_calls == [75, 75, 75]


def test_allow_multiple_a1_instances_uses_only_remaining_quota_and_ignores_existing_in_recovery(
    base_config, empty_inventory, mock_clients, tmp_path: Path
):
    base_config.resources.allow_multiple_a1_instances = True
    empty_inventory.a1_instances = [
        A1InstanceSummary(
            id="ocid1.instance.oc1..firstvm",
            display_name="ubuntu-arm-vps",
            compartment_id="ocid1.compartment.oc1..testcomp",
            availability_domain="TEST:AP-MUMBAI-1-AD-1",
            shape=ALLOWED_SHAPE,
            ocpus=1.0,
            memory_in_gbs=6.0,
            lifecycle_state="RUNNING",
            freeform_tags={"managed_by": "oci-automation"},
        )
    ]
    empty_inventory.total_allocated_ocpus = 1.0
    empty_inventory.total_allocated_memory_gb = 6.0
    empty_inventory.total_block_storage_gb = 50.0

    state_mgr = StateManager(tmp_path / "state.json")
    # Simulate crash recovery where firstvm was already known before pending second launch
    state_mgr.save(
        ClaimerState(
            script_status="running",
            pending_launch={
                "retry_token": "tok-second",
                "display_name": "ubuntu-arm-vps",
                "availability_domain": "TEST:AP-MUMBAI-1-AD-1",
                "known_instance_ids": ["ocid1.instance.oc1..firstvm"],
            },
        )
    )

    mock_clients.compute.launch_instance.return_value = make_oci_response(
        SimpleNamespace(id="ocid1.instance.oc1..secondvm", lifecycle_state="RUNNING")
    )
    mock_clients.compute.get_instance.return_value = make_oci_response(
        SimpleNamespace(id="ocid1.instance.oc1..secondvm", lifecycle_state="RUNNING")
    )
    mock_clients.compute.list_vnic_attachments.return_value = make_oci_response([])

    notifier = _make_notifier(base_config)
    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda s: None,
    )
    final_state = engine.run(dry_run=False, once=False)

    # First attempt must launch using remaining 1 OCPU / 6 GB (not 2 OCPU / 12 GB) and NOT confuse firstvm!
    launched_details = mock_clients.compute.launch_instance.call_args.args[0]
    assert launched_details.shape_config.ocpus == 1.0
    assert launched_details.shape_config.memory_in_gbs == 6.0
    assert final_state.created_instance_ocid == "ocid1.instance.oc1..secondvm"
    assert final_state.should_stop is True


def test_display_name_appends_attempt_number_each_attempt(
    base_config, empty_inventory, mock_clients, tmp_path: Path
):
    base_config.instance.display_name = "ubuntu-arm-vps"
    base_config.instance.append_attempt_to_display_name = True
    base_config.resources.custom_configurations = [{"ocpus": 2, "memory_in_gbs": 12}]
    empty_inventory.availability_domains = ["AD-1"]
    empty_inventory.fault_domains_by_ad = {"AD-1": ["FAULT-DOMAIN-1"]}

    state_mgr = StateManager(tmp_path / "state.json")
    notifier = _make_notifier(base_config)
    seen_names: list[str] = []

    def fake_launch(details, opc_retry_token=None):
        seen_names.append(details.display_name)
        if len(seen_names) <= 2:
            raise oci.exceptions.ServiceError(
                status=500,
                code="InternalError",
                headers={},
                message="Out of host capacity.",
            )
        return make_oci_response(SimpleNamespace(id="ocid1.instance.oc1..named", lifecycle_state="RUNNING"))

    mock_clients.compute.launch_instance.side_effect = fake_launch
    mock_clients.compute.get_instance.return_value = make_oci_response(
        SimpleNamespace(id="ocid1.instance.oc1..named", lifecycle_state="RUNNING")
    )
    mock_clients.compute.list_vnic_attachments.return_value = make_oci_response([])

    engine = RetryEngine(
        config=base_config,
        clients=mock_clients,
        state_manager=state_mgr,
        notifier=notifier,
        inventory_fn=lambda c, cfg: empty_inventory,
        sleep_fn=lambda s: None,
    )
    final_state = engine.run(dry_run=False, once=False)

    assert seen_names == ["ubuntu-arm-vps-1", "ubuntu-arm-vps-2", "ubuntu-arm-vps-3"]
    assert final_state.last_successful_configuration["display_name"] == "ubuntu-arm-vps-3"
    sent_texts = [call.args[0] for call in notifier.send_message.call_args_list]
    assert any("Instance Name: ubuntu-arm-vps-1" in t for t in sent_texts)
    assert any("Instance Name: ubuntu-arm-vps-2" in t for t in sent_texts)
    assert any("Instance Name: ubuntu-arm-vps-3" in t for t in sent_texts)

