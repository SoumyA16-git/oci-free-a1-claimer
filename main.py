"""CLI entry point for OCI Always Free Ampere A1 Automatic Capacity Claimer."""

from __future__ import annotations

import argparse
from pathlib import Path
import signal
import sys
from typing import Any

from config import (
    AppConfig,
    load_config,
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
    if config.retry.transient_backoff_schedule_seconds:
        print(f"Timeout/429 backoff: {config.retry.transient_backoff_schedule_seconds} seconds")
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


def _confirm_live_execution(config: AppConfig, once: bool) -> bool:
    print("\n⚠️  LIVE PROVISIONING MODE")
    print(f"Shape         : {config.instance.shape}")
    print(f"Max Limits    : {config.resources.max_ocpus} OCPU / {config.resources.max_memory_gb} GB RAM")
    print(f"Boot Volume   : {config.instance.boot_volume_size_gb} GB")
    print(f"Display Name  : {config.instance.display_name}")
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
