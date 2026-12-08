"""CLI entry point for OCI Always Free Ampere A1 Automatic Capacity Claimer."""

from __future__ import annotations

import argparse
from pathlib import Path
import signal
import sys
from typing import Any

from config import (
    AppConfig,
    MIN_BOOT_VOLUME_GB,
    OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB,
    OCI_ALWAYS_FREE_MAX_MEMORY_GB,
    OCI_ALWAYS_FREE_MAX_OCPUS,
    is_valid_a1_shape_pair,
    load_config,
    update_config_yaml,
    validate_config,
)
from logger import configure_logging, get_logger, register_secret
from oci_client import (
    HomeRegionMismatchError,
    OciAuthenticationError,
    create_oci_clients,
)
from resource_discovery import run_discovery_wizard
from retry_engine import RetryEngine
from state_manager import ProcessLock, ProcessLockError, StateManager
from telegram_bot import TelegramNotifier


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oci-free-a1-claimer",
        description="Automatically claim an Oracle Cloud Always Free Ampere A1 (VM.Standard.A1.Flex) VM.",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to YAML configuration file (default: config.yaml).",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Path to .env file containing Telegram credentials (default: .env).",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check-config",
        action="store_true",
        help="Validate config.yaml, .env, and safety settings without calling OCI.",
    )
    mode.add_argument(
        "--discover",
        action="store_true",
        help="Run interactive OCI resource discovery & setup wizard.",
    )
    mode.add_argument(
        "--test-telegram",
        action="store_true",
        help="Send a test Telegram message to verify bot token and chat ID.",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate the retry workflow without calling CreateInstance (default mode).",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Enable live OCI CreateInstance provisioning attempts.",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Display current state from state/state.json and exit.",
    )

    parser.add_argument(
        "--configure",
        action="store_true",
        help="Interactively configure CPU, RAM, boot volume, retry interval, and save to config.yaml.",
    )

    parser.add_argument("--ocpus", type=int, help="Override target OCPU count (1-4).")
    parser.add_argument("--memory", type=int, help="Override target RAM in GB (1-24).")
    parser.add_argument(
        "--exact-size",
        action="store_true",
        help="Try ONLY the specified --ocpus and --memory without smaller fallbacks.",
    )
    parser.add_argument("--interval", type=int, help="Override retry interval in seconds.")
    parser.add_argument("--boot-gb", type=int, help="Override boot volume size in GB (50-200).")
    parser.add_argument("--display-name", type=str, help="Override VM display name.")
    fd_group = parser.add_mutually_exclusive_group()
    fd_group.add_argument(
        "--fd-auto",
        action="store_true",
        help="Let OCI auto-select any available Fault Domain in one request (fastest).",
    )
    fd_group.add_argument(
        "--fd-rotate",
        action="store_true",
        help="Rotate through Fault Domains one by one.",
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Persist CLI overrides (--ocpus, --memory, --interval, etc.) to config.yaml.",
    )

    parser.add_argument(
        "--once",
        action="store_true",
        help="Execute at most one attempt and exit (useful with --live or --dry-run).",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip interactive confirmation prompt for --live (required for Task Scheduler).",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Run --discover without interactive prompts.",
    )
    return parser


def _print_validation(config: AppConfig, require_launch_fields: bool) -> bool:
    result = validate_config(config, require_launch_fields=require_launch_fields)
    priorities = []
    try:
        priorities = config.build_priority_list()
    except Exception:
        pass

    print("\n=== CONFIGURATION CHECK ===")
    print(f"Config file       : {config.config_path}")
    print(f"OCI config        : {config.oci.resolved_config_file()} (profile: {config.oci.profile})")
    print(f"Shape             : {config.instance.shape}")
    print(f"Operating System  : {config.instance.operating_system} (Ubuntu-only={config.safety.ubuntu_only})")
    print(f"Rotate Fault Dom. : {config.retry.rotate_fault_domains}")
    print(f"Max OCPU / RAM    : {config.resources.max_ocpus} OCPU / {config.resources.max_memory_gb} GB")
    print(f"Boot volume       : {config.instance.boot_volume_size_gb} GB")
    print(f"Retry interval    : {config.retry.interval_seconds} seconds")
    print(f"Priority count    : {len(priorities)} configuration(s)")
    if priorities:
        print(f"Highest priority  : {priorities[0].label()}")
        print(f"Lowest priority   : {priorities[-1].label()}")
    print(f"Telegram ready    : {'Yes' if config.telegram.is_configured else 'No'}")

    if result.warnings:
        print("\nWarnings:")
        for w in result.warnings:
            print(f"  ! {w}")

    if result.errors:
        print("\nErrors:")
        for err in result.errors:
            print(f"  x {err}")
        return False

    print("\nConfiguration validation PASSED.")
    return True


def _print_status(state_manager: StateManager, config: AppConfig) -> int:
    state = state_manager.load()
    print("\n=== OCI A1 CLAIMER STATUS ===")
    print(f"State file        : {state_manager.state_path}")
    print(f"Script status     : {state.script_status}")
    print(f"Total attempts    : {state.total_attempt_count}")
    print(f"Successful        : {state.successful_attempt_count}")
    print(f"Last attempt      : {state.last_attempt_timestamp or 'Never'}")
    print(f"Cursor            : config_index={state.current_config_index}, ad_index={state.current_ad_index}, fd_index={state.current_fd_index}")
    print(f"Should stop       : {state.should_stop}")
    print(f"Instance OCID     : {state.created_instance_ocid or 'None'}")
    print(f"Lifecycle state   : {state.instance_lifecycle_state or 'N/A'}")
    if state.last_successful_configuration:
        print(f"Last success cfg  : {state.last_successful_configuration}")
    if state.last_known_ips:
        print(f"Known IPs         : {state.last_known_ips}")
    if state.last_error:
        print(f"Last error        : {state.last_error}")

    priorities = config.build_priority_list()
    if priorities and 0 <= state.current_config_index < len(priorities):
        print(f"Next config       : {priorities[state.current_config_index].label()}")
    return 0


def _prompt_int(prompt: str, default: int, min_val: int, max_val: int) -> int:
    while True:
        raw = input(f"{prompt} [{default}]: ").strip()
        if raw == "":
            return default
        try:
            val = int(raw)
            if min_val <= val <= max_val:
                return val
        except ValueError:
            pass
        print(f"Please enter an integer between {min_val} and {max_val}.")


def _prompt_bool(prompt: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        raw = input(f"{prompt} [{hint}]: ").strip().lower()
        if raw == "":
            return default
        if raw in {"y", "yes"}:
            return True
        if raw in {"n", "no"}:
            return False
        print("Please enter y or n.")


def _prompt_custom_pairs(max_ocpus: int, max_memory: int) -> list[dict[str, int]]:
    while True:
        raw = input(
            "Enter OCPU:RAM pairs in priority order (e.g. '2:12, 1:6'): "
        ).strip()
        if not raw:
            print("Please enter at least one pair like '2:12'.")
            continue
        pairs: list[dict[str, int]] = []
        valid = True
        for chunk in raw.split(","):
            parts = chunk.strip().split(":")
            if len(parts) != 2:
                valid = False
                break
            try:
                c = int(parts[0].strip())
                m = int(parts[1].strip())
            except ValueError:
                valid = False
                break
            if not is_valid_a1_shape_pair(c, m, max_ocpus=OCI_ALWAYS_FREE_MAX_OCPUS, max_memory_gb=OCI_ALWAYS_FREE_MAX_MEMORY_GB):
                print(f"Invalid Always Free A1 pair {c}:{m} (must satisfy 1<=OCPU<=4, OCPU<=RAM<=24).")
                valid = False
                break
            pairs.append({"ocpus": c, "memory_in_gbs": m})
        if valid and pairs:
            return pairs
        print("Invalid format. Example: '2:12, 2:8, 1:6'")


def run_interactive_configurator(
    config: AppConfig,
    state_manager: StateManager | None = None,
) -> AppConfig:
    """Interactively lets the user customize CPU, RAM, boot volume, retry interval, and FD mode."""
    print("\n=== MANUAL VPS & RETRY CONFIGURATION ===")
    print("Press Enter to keep the current value shown in [brackets].")

    ocpus = _prompt_int(
        "Target OCPU count (Always Free standard max: 2, hard cap: 4)",
        min(max(1, config.resources.max_ocpus), OCI_ALWAYS_FREE_MAX_OCPUS),
        1,
        OCI_ALWAYS_FREE_MAX_OCPUS,
    )
    default_mem = max(ocpus, min(config.resources.max_memory_gb, OCI_ALWAYS_FREE_MAX_MEMORY_GB))
    memory_gb = _prompt_int(
        f"Target RAM in GB (must be {ocpus} to {OCI_ALWAYS_FREE_MAX_MEMORY_GB}, Always Free standard max: 12)",
        default_mem,
        ocpus,
        OCI_ALWAYS_FREE_MAX_MEMORY_GB,
    )

    current_mode = 1 if len(config.resources.custom_configurations) == 1 else (
        3 if len(config.resources.custom_configurations) > 1 else 2
    )
    print("\nCapacity Fallback Mode:")
    print(f"  1. Exact size only ({ocpus} OCPU / {memory_gb} GB) [fastest focus]")
    print(f"  2. Auto-fallback from {ocpus} OCPU / {memory_gb} GB down to 1 OCPU / 1 GB")
    print("  3. Enter custom priority list manually (e.g. 2:12, 1:6)")
    mode_choice = _prompt_int("Choose mode (1-3)", current_mode, 1, 3)

    if mode_choice == 1:
        custom_configs = [{"ocpus": ocpus, "memory_in_gbs": memory_gb}]
        max_ocpus, max_mem = ocpus, memory_gb
    elif mode_choice == 2:
        custom_configs = []
        max_ocpus, max_mem = ocpus, memory_gb
    else:
        custom_configs = _prompt_custom_pairs(ocpus, memory_gb)
        max_ocpus = max(item["ocpus"] for item in custom_configs)
        max_mem = max(item["memory_in_gbs"] for item in custom_configs)

    boot_gb = _prompt_int(
        "Boot volume size in GB (50-200)",
        max(MIN_BOOT_VOLUME_GB, min(config.instance.boot_volume_size_gb, OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB)),
        MIN_BOOT_VOLUME_GB,
        OCI_ALWAYS_FREE_MAX_BLOCK_STORAGE_GB,
    )

    raw_name = input(f"VM Display Name [{config.instance.display_name}]: ").strip()
    display_name = raw_name if raw_name else config.instance.display_name
    append_num = _prompt_bool(
        "Append attempt number to VM name (e.g. name-1, name-2)?",
        config.instance.append_attempt_to_display_name,
    )

    interval = _prompt_int(
        "Retry interval in seconds (recommended: 60-90)",
        max(1, config.retry.interval_seconds),
        1,
        86400,
    )

    fd_default = 2 if config.retry.rotate_fault_domains else 1
    print("\nFault Domain Mode:")
    print("  1. Auto (let OCI check ALL Fault Domains in 1 call - Recommended & Fastest)")
    print("  2. Rotate Fault Domains one-by-one (FD-1 -> FD-2 -> FD-3)")
    fd_choice = _prompt_int("Choose Fault Domain mode (1-2)", fd_default, 1, 2)
    rotate_fd = fd_choice == 2

    assign_public_ip = _prompt_bool("Assign Public IPv4 to VM?", config.instance.assign_public_ip)
    allow_multiple = _prompt_bool(
        "Allow creating a 2nd A1 VM if remaining free quota permits?",
        config.resources.allow_multiple_a1_instances,
    )
    notify_every = _prompt_bool(
        "Send Telegram alert after EVERY failed attempt?",
        config.notifications.notify_every_attempt,
    )

    config.resources.max_ocpus = max_ocpus
    config.resources.max_memory_gb = max_mem
    config.resources.custom_configurations = custom_configs
    config.resources.allow_multiple_a1_instances = allow_multiple
    config.instance.boot_volume_size_gb = boot_gb
    config.instance.display_name = display_name
    config.instance.append_attempt_to_display_name = append_num
    config.instance.assign_public_ip = assign_public_ip
    config.retry.interval_seconds = interval
    config.retry.rotate_fault_domains = rotate_fd
    config.notifications.notify_every_attempt = notify_every

    update_config_yaml(
        config.config_path,
        instance_updates={
            "display_name": display_name,
            "append_attempt_to_display_name": append_num,
            "boot_volume_size_gb": boot_gb,
            "assign_public_ip": assign_public_ip,
        },
        resources_updates={
            "max_ocpus": max_ocpus,
            "max_memory_gb": max_mem,
            "allow_multiple_a1_instances": allow_multiple,
            "custom_configurations": custom_configs,
        },
        retry_updates={
            "interval_seconds": interval,
            "rotate_fault_domains": rotate_fd,
        },
        notifications_updates={
            "notify_every_attempt": notify_every,
        },
    )

    if state_manager is not None:
        st = state_manager.load()
        if not st.created_instance_ocid:
            st.current_config_index = 0
            st.current_ad_index = 0
            st.current_fd_index = 0
            state_manager.save(st)

    print(f"\nSaved manual configuration to {config.config_path}!")
    return config


def apply_cli_overrides(
    config: AppConfig,
    args: argparse.Namespace,
    state_manager: StateManager | None = None,
) -> bool:
    """Applies CLI capacity/retry overrides; returns True if any override was supplied."""
    changed_capacity = False
    instance_updates: dict[str, Any] = {}
    resources_updates: dict[str, Any] = {}
    retry_updates: dict[str, Any] = {}

    if args.ocpus is not None:
        config.resources.max_ocpus = args.ocpus
        resources_updates["max_ocpus"] = args.ocpus
        changed_capacity = True
    if args.memory is not None:
        config.resources.max_memory_gb = args.memory
        resources_updates["max_memory_gb"] = args.memory
        changed_capacity = True
    if args.exact_size:
        pair = [{"ocpus": config.resources.max_ocpus, "memory_in_gbs": config.resources.max_memory_gb}]
        config.resources.custom_configurations = pair
        resources_updates["custom_configurations"] = pair
        changed_capacity = True
    elif args.ocpus is not None or args.memory is not None:
        # Clear stale custom list if user specified new max_ocpus/max_memory without --exact-size
        if config.resources.custom_configurations:
            config.resources.custom_configurations = []
            resources_updates["custom_configurations"] = []

    if args.interval is not None:
        config.retry.interval_seconds = args.interval
        retry_updates["interval_seconds"] = args.interval
    if args.boot_gb is not None:
        config.instance.boot_volume_size_gb = args.boot_gb
        instance_updates["boot_volume_size_gb"] = args.boot_gb
    if args.display_name is not None:
        config.instance.display_name = args.display_name.strip()
        instance_updates["display_name"] = config.instance.display_name
    if args.fd_auto:
        config.retry.rotate_fault_domains = False
        retry_updates["rotate_fault_domains"] = False
        changed_capacity = True
    elif args.fd_rotate:
        config.retry.rotate_fault_domains = True
        retry_updates["rotate_fault_domains"] = True
        changed_capacity = True

    any_override = bool(instance_updates or resources_updates or retry_updates)
    if args.save and any_override:
        update_config_yaml(
            config.config_path,
            instance_updates=instance_updates or None,
            resources_updates=resources_updates or None,
            retry_updates=retry_updates or None,
        )
    if changed_capacity and state_manager is not None:
        st = state_manager.load()
        if not st.created_instance_ocid:
            st.current_config_index = 0
            st.current_ad_index = 0
            st.current_fd_index = 0
            state_manager.save(st)
    return any_override


def _confirm_live_execution(config: AppConfig, once: bool) -> bool:
    priorities = config.build_priority_list()
    print("\n⚠️  LIVE PROVISIONING MODE")
    print(f"Shape         : {config.instance.shape}")
    print(f"Max Limits    : {config.resources.max_ocpus} OCPU / {config.resources.max_memory_gb} GB RAM")
    if len(priorities) == 1:
        print(f"Target Size   : {priorities[0].label()} (exact only)")
    else:
        print(f"Priority List : {len(priorities)} sizes ({priorities[0].label()} -> {priorities[-1].label()})")
    print(f"Boot Volume   : {config.instance.boot_volume_size_gb} GB")
    print(f"Display Name  : {config.instance.display_name}")
    print(f"Fault Domains : {'Rotate FD-1/2/3' if config.retry.rotate_fault_domains else 'Auto (All FDs in 1 call)'}")
    print(f"Retry Interval: {config.retry.interval_seconds} seconds")
    print(f"Mode          : {'Single attempt (--once)' if once else 'Continuous retry loop'}")
    answer = input("Type 'YES' to start live OCI provisioning: ").strip()
    return answer == "YES"


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = load_config(config_path=args.config, env_path=args.env)
    except Exception as exc:
        print(f"Error loading configuration: {exc}", file=sys.stderr)
        return 1

    register_secret(config.telegram.bot_token)
    configure_logging(log_dir="logs", secrets=[config.telegram.bot_token])
    logger = get_logger("main")

    state_manager = StateManager(Path("state") / "state.json")
    notifier = TelegramNotifier(config.telegram, config.notifications)

    if args.status:
        return _print_status(state_manager, config)

    apply_cli_overrides(config, args, state_manager=state_manager)

    if args.configure:
        run_interactive_configurator(config, state_manager=state_manager)
        if not (args.live or args.dry_run):
            _print_validation(config, require_launch_fields=False)
            return 0

    if args.check_config:
        ok = _print_validation(config, require_launch_fields=False)
        launch_ok = validate_config(config, require_launch_fields=True)
        if ok and not launch_ok.is_valid:
            print("\nNote: Additional fields required before --live or --dry-run:")
            for err in launch_ok.errors:
                print(f"  - {err}")
        return 0 if ok else 1

    if args.test_telegram:
        ok, detail = notifier.send_test_message(region=config.oci.home_region)
        if ok:
            print("Telegram test message sent successfully.")
            return 0
        print(f"Telegram test failed: {detail}", file=sys.stderr)
        return 1

    if args.discover:
        base_valid = validate_config(config, require_launch_fields=False)
        if not base_valid.is_valid:
            for err in base_valid.errors:
                print(f"Configuration error: {err}", file=sys.stderr)
            return 1
        try:
            clients = create_oci_clients(config)
        except (OciAuthenticationError, HomeRegionMismatchError) as exc:
            logger.error("OCI connection failed during discovery: %s", exc)
            notifier.notify_fatal_error("AUTHENTICATION_ERROR", str(exc), paused=True)
            return 1
        run_discovery_wizard(clients, config, interactive=not args.non_interactive)
        return 0

    # Default mode is dry-run unless --live is explicitly specified
    dry_run = not args.live

    if not dry_run and not args.yes and not args.configure and not any(
        [args.ocpus, args.memory, args.exact_size, args.interval, args.boot_gb, args.display_name]
    ):
        if _prompt_bool("\nCustomize CPU / RAM / Retry settings manually before starting?", False):
            run_interactive_configurator(config, state_manager=state_manager)

    if not _print_validation(config, require_launch_fields=True):
        logger.error("Configuration validation failed. Fix the errors above before running.")
        return 1

    if not dry_run and not args.yes:
        if not _confirm_live_execution(config, once=args.once):
            print("Live provisioning cancelled by user.")
            return 0

    lock = ProcessLock(Path("state") / "claimer.lock")
    try:
        lock.acquire()
    except ProcessLockError as exc:
        logger.error("%s", exc)
        return 1

    try:
        try:
            clients = create_oci_clients(config)
        except (OciAuthenticationError, HomeRegionMismatchError) as exc:
            logger.error("Authentication / home-region check failed: %s", exc)
            state = state_manager.load()
            state.script_status = "error"
            state.last_error = str(exc)
            state.should_stop = True
            state_manager.save(state)
            notifier.notify_fatal_error(
                error_category="AUTHENTICATION_ERROR"
                if isinstance(exc, OciAuthenticationError)
                else "HOME_REGION_MISMATCH",
                explanation=str(exc),
                paused=True,
            )
            return 1

        engine = RetryEngine(
            config=config,
            clients=clients,
            state_manager=state_manager,
            notifier=notifier,
        )

        def _handle_signal(signum: int, frame: Any) -> None:
            logger.info("Shutdown signal (%s) received; stopping gracefully...", signum)
            engine.request_stop()

        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)

        final_state = engine.run(dry_run=dry_run, once=args.once)
        if final_state.script_status == "error":
            return 1
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
