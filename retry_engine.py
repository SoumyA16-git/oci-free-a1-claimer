"""Persistent retry engine with AD rotation, backoff, crash recovery, and Telegram alerts."""

from __future__ import annotations

from datetime import datetime, timezone
import threading
import time
from typing import Callable

from config import AppConfig, ShapeConfigOption
from logger import get_logger
from oci_client import OciClientBundle
from provisioner import (
    ErrorCategory,
    InstanceDetailsResult,
    InstanceProvisioner,
    LaunchAttemptResult,
    find_matching_managed_instance,
)
from quota_guard import QuotaGuard
from resource_discovery import TenancyInventory, discover_inventory
from state_manager import ClaimerState, StateManager
from telegram_bot import TelegramNotifier

logger = get_logger("retry_engine")


class RetryEngine:
    """Coordinates A1 capacity claim retries, quota checks, state persistence, and monitoring."""

    def __init__(
        self,
        config: AppConfig,
        clients: OciClientBundle,
        state_manager: StateManager,
        notifier: TelegramNotifier,
        provisioner: InstanceProvisioner | None = None,
        inventory_fn: Callable[[OciClientBundle, AppConfig], TenancyInventory] = discover_inventory,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self.clients = clients
        self.state_manager = state_manager
        self.notifier = notifier
        self.provisioner = provisioner or InstanceProvisioner(clients, config)
        self.inventory_fn = inventory_fn
        self._stop_event = threading.Event()
        self._sleep_fn = sleep_fn or self._interruptible_sleep

    def request_stop(self) -> None:
        """Signals the retry loop to stop cleanly on Ctrl+C or shutdown."""
        self._stop_event.set()

    def is_stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def _interruptible_sleep(self, seconds: float) -> None:
        self._stop_event.wait(timeout=max(0.0, seconds))

    def _compute_next_delay(
        self,
        result: LaunchAttemptResult,
        consecutive_transient_errors: int,
    ) -> int:
        base = max(1, int(self.config.retry.interval_seconds))
        delay = base

        if result.category == ErrorCategory.THROTTLED:
            if self.config.retry.respect_retry_after and result.retry_after_seconds:
                delay = max(base, result.retry_after_seconds)
            elif self.config.retry.exponential_backoff:
                delay = base * (2 ** min(consecutive_transient_errors, 4))
        elif result.category in {ErrorCategory.TRANSIENT_ERROR, ErrorCategory.NETWORK_AMBIGUOUS}:
            if self.config.retry.exponential_backoff:
                delay = base * (2 ** min(max(0, consecutive_transient_errors - 1), 3))

        cap = max(base, int(self.config.retry.max_backoff_seconds))
        return min(delay, cap)

    @staticmethod
    def _fault_domains_for_ad(
        inventory: TenancyInventory,
        ad_name: str,
        rotate_fault_domains: bool,
    ) -> list[str | None]:
        if not rotate_fault_domains:
            return [None]
        fds = inventory.fault_domains_by_ad.get(ad_name, [])
        return list(fds) if fds else [None]

    @staticmethod
    def _advance_cursor(
        state: ClaimerState,
        num_configs: int,
        availability_domains: list[str],
        inventory: TenancyInventory,
        rotate_fault_domains: bool,
    ) -> tuple[int, int, int]:
        """Rotates (config_index, ad_index, fd_index), restarting from (0, 0, 0) after full cycle."""
        cur_ad = state.current_ad_index if state.current_ad_index < len(availability_domains) else 0
        current_fds = RetryEngine._fault_domains_for_ad(
            inventory,
            availability_domains[cur_ad],
            rotate_fault_domains,
        )
        next_fd = state.current_fd_index + 1
        next_ad = cur_ad
        next_cfg = state.current_config_index

        if next_fd >= len(current_fds):
            next_fd = 0
            next_ad += 1
        if next_ad >= len(availability_domains):
            next_ad = 0
            next_cfg += 1
        if next_cfg >= num_configs:
            next_cfg = 0
            next_ad = 0
            next_fd = 0
        return next_cfg, next_ad, next_fd

    def _recover_pending_or_existing_launch(
        self,
        state: ClaimerState,
        inventory: TenancyInventory,
        dry_run: bool,
    ) -> bool:
        """Checks state.json for prior success or crash-interrupted pending launch.

        Returns True if an instance already exists / was recovered and launching must stop.
        """
        if state.created_instance_ocid and (state.should_stop or state.script_status in {"succeeded", "provisioning"}):
            logger.info(
                "Existing claimed instance found in state.json: %s (status=%s). Skipping new launches.",
                state.created_instance_ocid,
                state.instance_lifecycle_state,
            )
            if not dry_run and state.script_status == "provisioning":
                self._monitor_and_finalize(state, inventory.target_compartment_ocid)
            return True

        if state.pending_launch and not dry_run:
            pending_ad = state.pending_launch.get("availability_domain")
            pending_name = state.pending_launch.get("display_name") or self.config.instance.display_name
            exclude_ids = set(state.pending_launch.get("known_instance_ids") or [])
            matched = find_matching_managed_instance(
                inventory,
                display_name=pending_name,
                availability_domain=pending_ad,
                exclude_ids=exclude_ids,
            )
            if matched is not None:
                logger.info(
                    "Crash recovery detected instance %s [%s] from interrupted launch!",
                    matched.id,
                    matched.lifecycle_state,
                )
                cfg_opt = ShapeConfigOption(
                    ocpus=int(round(matched.ocpus)) or 1,
                    memory_in_gbs=int(round(matched.memory_in_gbs)) or 1,
                )
                self._record_launch_accepted(
                    state=state,
                    instance_ocid=matched.id,
                    lifecycle_state=matched.lifecycle_state,
                    availability_domain=matched.availability_domain,
                    fault_domain=state.pending_launch.get("fault_domain"),
                    config_option=cfg_opt,
                    compartment_id=inventory.target_compartment_ocid,
                    image_label=inventory.image_name,
                    display_name=matched.display_name or pending_name,
                )
                return True
            # Pending launch did not create an instance; clear stale pending marker
            state.pending_launch = None
            self.state_manager.save(state)

        return False

    def _record_launch_accepted(
        self,
        state: ClaimerState,
        instance_ocid: str,
        lifecycle_state: str,
        availability_domain: str,
        config_option: ShapeConfigOption,
        compartment_id: str,
        fault_domain: str | None = None,
        image_label: str = "",
        display_name: str | None = None,
    ) -> None:
        effective_name = (display_name or self.config.instance.display_name).strip()
        state.pending_launch = None
        state.successful_attempt_count += 1
        state.created_instance_ocid = instance_ocid
        state.instance_lifecycle_state = lifecycle_state
        state.last_successful_configuration = {
            "ocpus": config_option.ocpus,
            "memory_in_gbs": config_option.memory_in_gbs,
            "availability_domain": availability_domain,
            "fault_domain": fault_domain,
            "image": image_label,
            "display_name": effective_name,
        }
        state.should_stop = bool(self.config.safety.stop_after_success)
        state.script_status = "provisioning" if lifecycle_state != "RUNNING" else "succeeded"
        state.last_error = None
        self.state_manager.save(state)

        initial_details = self.provisioner.fetch_instance_network_details(compartment_id, instance_ocid)
        state.instance_lifecycle_state = initial_details.lifecycle_state
        state.last_known_ips = {
            "private_ip": initial_details.private_ip,
            "public_ip": initial_details.public_ip,
        }
        self.state_manager.save(state)

        self.notifier.notify_success(
            ocpus=config_option.ocpus,
            memory_in_gbs=config_option.memory_in_gbs,
            region=self.clients.home_region,
            availability_domain=availability_domain,
            fault_domain=fault_domain,
            display_name=effective_name,
            instance_ocid=instance_ocid,
            lifecycle_state=initial_details.lifecycle_state,
            private_ip=initial_details.private_ip,
            public_ip=initial_details.public_ip,
            operating_system=self.config.instance.operating_system,
            image_label=image_label,
            boot_volume_gb=self.config.instance.boot_volume_size_gb,
        )

        if initial_details.lifecycle_state != "RUNNING":
            self._monitor_and_finalize(state, compartment_id)
        else:
            state.script_status = "succeeded"
            self.state_manager.save(state)

    def _monitor_and_finalize(self, state: ClaimerState, compartment_id: str) -> None:
        if not state.created_instance_ocid:
            return
        final: InstanceDetailsResult = self.provisioner.wait_for_running(
            compartment_id=compartment_id,
            instance_ocid=state.created_instance_ocid,
            poll_interval_seconds=self.config.retry.lifecycle_poll_interval_seconds,
            sleep_fn=self._sleep_fn,
            stop_requested=self.is_stop_requested,
        )
        state.instance_lifecycle_state = final.lifecycle_state
        state.last_known_ips = {
            "private_ip": final.private_ip,
            "public_ip": final.public_ip,
        }
        if final.failed:
            state.script_status = "error"
            state.last_error = final.failure_reason
            state.should_stop = True
            self.state_manager.save(state)
            self.notifier.notify_fatal_error(
                error_category="PROVISIONING_FAILED",
                explanation=(
                    f"{final.failure_reason} Instance {state.created_instance_ocid} was NOT deleted; "
                    "no new VM will be launched automatically."
                ),
                paused=True,
                region=self.clients.home_region,
            )
            return

        if final.lifecycle_state == "RUNNING":
            state.script_status = "succeeded"
            state.should_stop = True
            self.state_manager.save(state)
            cfg = state.last_successful_configuration or {}
            self.notifier.notify_success(
                ocpus=int(cfg.get("ocpus", 0)),
                memory_in_gbs=int(cfg.get("memory_in_gbs", 0)),
                region=self.clients.home_region,
                availability_domain=str(cfg.get("availability_domain", "")),
                fault_domain=cfg.get("fault_domain"),
                display_name=str(cfg.get("display_name") or self.config.instance.display_name),
                instance_ocid=state.created_instance_ocid,
                lifecycle_state=final.lifecycle_state,
                private_ip=final.private_ip,
                public_ip=final.public_ip,
                operating_system=self.config.instance.operating_system,
                image_label=str(cfg.get("image", "")),
                boot_volume_gb=self.config.instance.boot_volume_size_gb,
            )

    def run(self, dry_run: bool = True, once: bool = False) -> ClaimerState:
        """Runs the capacity claiming loop (dry-run by default)."""
        state = self.state_manager.load()
        inventory = self.inventory_fn(self.clients, self.config)

        if self._recover_pending_or_existing_launch(state, inventory, dry_run=dry_run):
            return self.state_manager.load()

        if not inventory.availability_domains:
            state.script_status = "error"
            state.last_error = "No availability domains found in tenancy."
            self.state_manager.save(state)
            self.notifier.notify_fatal_error(
                error_category="DISCOVERY_ERROR",
                explanation=state.last_error,
                paused=True,
            )
            return state

        all_configs = self.config.build_priority_list()
        eligible_configs = QuotaGuard.filter_eligible_configurations(
            candidates=all_configs,
            config=self.config,
            inventory=inventory,
            configured_region=self.clients.configured_region,
        )

        if not eligible_configs:
            # Determine exact blocking reason using first config
            first_check = QuotaGuard.check_launch_eligibility(
                config=self.config,
                inventory=inventory,
                candidate=all_configs[0],
                configured_region=self.clients.configured_region,
            )
            state.script_status = "stopped"
            state.last_error = first_check.reason
            state.should_stop = True
            self.state_manager.save(state)
            logger.warning("Provisioning blocked by quota guard: %s", first_check.reason)
            if first_check.existing_instance_blocked and inventory.a1_instances:
                inst = inventory.a1_instances[0]
                self.notifier.notify_existing_instance(
                    instance_ocid=inst.id,
                    display_name=inst.display_name,
                    lifecycle_state=inst.lifecycle_state,
                    ocpus=inst.ocpus,
                    memory_in_gbs=inst.memory_in_gbs,
                )
            else:
                self.notifier.notify_fatal_error(
                    error_category=ErrorCategory.SAFETY_BLOCKED,
                    explanation=first_check.reason,
                    paused=True,
                )
            return state

        state.should_stop = False
        state.script_status = "dry_run" if dry_run else "running"
        self.state_manager.save(state)

        image_label = inventory.image_name or self.config.instance.image_ocid
        limits_line = inventory.account_limits.format_line() if inventory.account_limits else ""
        self.notifier.notify_started(
            region=self.clients.home_region,
            max_ocpus=self.config.resources.max_ocpus,
            max_memory_gb=self.config.resources.max_memory_gb,
            interval_seconds=self.config.retry.interval_seconds,
            mode="DRY_RUN" if dry_run else "LIVE",
            availability_domains=inventory.availability_domains,
            fault_domains_by_ad=inventory.fault_domains_by_ad,
            operating_system=self.config.instance.operating_system,
            image_label=image_label,
            boot_volume_gb=self.config.instance.boot_volume_size_gb,
            display_name=self.config.instance.display_name,
            account_limits_line=limits_line,
        )

        consecutive_transient = 0
        while not self.is_stop_requested():
            num_cfgs = len(eligible_configs)
            num_ads = len(inventory.availability_domains)
            if state.current_config_index >= num_cfgs:
                state.current_config_index = 0
            if state.current_ad_index >= num_ads:
                state.current_ad_index = 0

            cfg_opt = eligible_configs[state.current_config_index]
            ad_name = inventory.availability_domains[state.current_ad_index]
            ad_fds = self._fault_domains_for_ad(
                inventory,
                ad_name,
                self.config.retry.rotate_fault_domains,
            )
            if state.current_fd_index >= len(ad_fds):
                state.current_fd_index = 0
            fault_domain = ad_fds[state.current_fd_index]
            attempt_num = state.total_attempt_count + 1
            base_name = self.config.instance.display_name.strip()
            attempt_display_name = (
                f"{base_name}-{attempt_num}"
                if self.config.instance.append_attempt_to_display_name
                else base_name
            )

            logger.info("Starting capacity attempt #%d", attempt_num)
            logger.info(
                "Target: %s (%s) | OS: %s | Region: %s | AD: %s | FD: %s",
                attempt_display_name,
                cfg_opt.label(),
                self.config.instance.operating_system,
                self.clients.home_region,
                ad_name,
                fault_domain or "Auto",
            )

            def _record_pending(token: str) -> None:
                state.pending_launch = {
                    "retry_token": token,
                    "display_name": attempt_display_name,
                    "availability_domain": ad_name,
                    "fault_domain": fault_domain,
                    "ocpus": cfg_opt.ocpus,
                    "memory_in_gbs": cfg_opt.memory_in_gbs,
                    "known_instance_ids": [inst.id for inst in inventory.a1_instances],
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
                self.state_manager.save(state)

            result = self.provisioner.attempt_launch(
                inventory=inventory,
                availability_domain=ad_name,
                shape_option=cfg_opt,
                fault_domain=fault_domain,
                display_name_override=attempt_display_name,
                dry_run=dry_run,
                before_api_call=None if dry_run else _record_pending,
            )

            state.total_attempt_count = attempt_num
            state.last_attempt_timestamp = datetime.now(timezone.utc).isoformat()
            state.pending_launch = None

            if result.success and result.instance_ocid:
                logger.info(
                    "Launch request accepted! Instance OCID: %s (%s) | Name: %s | AD: %s | FD: %s",
                    result.instance_ocid,
                    result.lifecycle_state,
                    attempt_display_name,
                    ad_name,
                    result.fault_domain or fault_domain or "Auto",
                )
                self._record_launch_accepted(
                    state=state,
                    instance_ocid=result.instance_ocid,
                    lifecycle_state=result.lifecycle_state or "PROVISIONING",
                    availability_domain=ad_name,
                    fault_domain=result.fault_domain or fault_domain,
                    config_option=cfg_opt,
                    compartment_id=inventory.target_compartment_ocid,
                    image_label=image_label,
                    display_name=attempt_display_name,
                )
                break

            state.last_error = result.error_message
            logger.info("Launch request failed: %s", result.error_message)

            if result.category in {ErrorCategory.THROTTLED, ErrorCategory.TRANSIENT_ERROR, ErrorCategory.NETWORK_AMBIGUOUS}:
                consecutive_transient += 1
            else:
                consecutive_transient = 0

            # Handle fatal / permanent / quota errors
            if result.fatal or result.should_pause:
                state.script_status = "error" if result.fatal else "paused"
                state.should_stop = True
                self.state_manager.save(state)
                self.notifier.notify_fatal_error(
                    error_category=result.category or ErrorCategory.UNKNOWN_ERROR,
                    explanation=result.error_message,
                    oci_error_code=result.oci_error_code,
                    oci_request_id=result.oci_request_id,
                    paused=True,
                    region=self.clients.home_region,
                    availability_domain=ad_name,
                    fault_domain=fault_domain,
                )
                break

            if result.category == ErrorCategory.QUOTA_EXCEEDED:
                logger.info("Quota exceeded reported by OCI; refreshing inventory and filtering configurations.")
                inventory = self.inventory_fn(self.clients, self.config)
                eligible_configs = QuotaGuard.filter_eligible_configurations(
                    candidates=all_configs,
                    config=self.config,
                    inventory=inventory,
                    configured_region=self.clients.configured_region,
                )
                if not eligible_configs:
                    state.script_status = "stopped"
                    state.should_stop = True
                    self.state_manager.save(state)
                    self.notifier.notify_fatal_error(
                        error_category=ErrorCategory.QUOTA_EXCEEDED,
                        explanation="No eligible A1 configurations fit remaining Always Free quota.",
                        oci_error_code=result.oci_error_code,
                        oci_request_id=result.oci_request_id,
                        paused=True,
                        region=self.clients.home_region,
                    )
                    break
                state.current_config_index = 0
                state.current_ad_index = 0
                state.current_fd_index = 0
            else:
                next_cfg_idx, next_ad_idx, next_fd_idx = self._advance_cursor(
                    state,
                    num_configs=len(eligible_configs),
                    availability_domains=inventory.availability_domains,
                    inventory=inventory,
                    rotate_fault_domains=self.config.retry.rotate_fault_domains,
                )
                state.current_config_index = next_cfg_idx
                state.current_ad_index = next_ad_idx
                state.current_fd_index = next_fd_idx

            next_cfg = eligible_configs[state.current_config_index]
            next_ad = inventory.availability_domains[state.current_ad_index]
            next_ad_fds = self._fault_domains_for_ad(
                inventory,
                next_ad,
                self.config.retry.rotate_fault_domains,
            )
            next_fd = next_ad_fds[state.current_fd_index] if state.current_fd_index < len(next_ad_fds) else None
            next_delay = self._compute_next_delay(
                result,
                consecutive_transient_errors=consecutive_transient,
            )
            self.state_manager.save(state)

            # Notify Telegram after every actual launch attempt
            if result.api_called:
                self.notifier.notify_attempt_failed(
                    attempt_number=attempt_num,
                    ocpus=cfg_opt.ocpus,
                    memory_in_gbs=cfg_opt.memory_in_gbs,
                    region=self.clients.home_region,
                    availability_domain=ad_name,
                    fault_domain=fault_domain,
                    error_summary=result.error_message,
                    next_config_label=next_cfg.label(),
                    next_ad=next_ad,
                    next_fd=next_fd,
                    next_retry_seconds=next_delay,
                    operating_system=self.config.instance.operating_system,
                    image_label=image_label,
                    boot_volume_gb=self.config.instance.boot_volume_size_gb,
                    display_name=attempt_display_name,
                )

            if once:
                state.script_status = "idle"
                self.state_manager.save(state)
                break

            logger.info("Next attempt scheduled in %d seconds.", next_delay)
            self._sleep_fn(next_delay)

        if self.is_stop_requested() and state.script_status in {"running", "dry_run"}:
            state.script_status = "stopped"
            self.state_manager.save(state)

        self.notifier.flush()
        return state
