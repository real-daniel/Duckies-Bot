"""Windows Service host and administration CLI for the companion worker."""

from __future__ import annotations

import argparse
import getpass
from pathlib import Path
import sys
import threading

from .service_settings import ServiceSettings, save_service_settings
from .service_worker import run_service_worker
from .settings import console_log_from_steamapps, load_settings, validate_steamapps_path
from .steam_launch_options import enable_condebug


SERVICE_NAME = "DuckiesCompanionService"
SERVICE_DISPLAY_NAME = "Duckies Companion Match Detector"


def build_configure_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="DuckiesCompanionService configure",
        description="Configure the headless Duckies Companion Windows Service.",
    )
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--steamapps", type=Path)
    location.add_argument("--log-path", type=Path)
    parser.add_argument("--endpoint")
    parser.add_argument("--token")
    parser.add_argument("--poll-seconds", type=float, default=0.5)
    return parser


def configure(argv: list[str]) -> int:
    args = build_configure_parser().parse_args(argv)
    desktop = load_settings()
    steamapps = args.steamapps or (Path(desktop.steamapps_path) if desktop.steamapps_path else None)
    if args.log_path is not None:
        log_path = args.log_path.expanduser().resolve()
    elif steamapps is not None:
        log_path = console_log_from_steamapps(validate_steamapps_path(steamapps)).resolve()
    else:
        raise ValueError("Provide --steamapps or --log-path, or configure the desktop app first.")

    endpoint = (args.endpoint or desktop.endpoint).strip().rstrip("/")
    token = (args.token or desktop.token).strip()
    if not token:
        token = getpass.getpass("Pairing token: ").strip()
    target = save_service_settings(
        ServiceSettings(log_path, endpoint, token, args.poll_seconds)
    )
    print(f"Service configuration saved to {target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "enable-condebug":
        parser = argparse.ArgumentParser(
            prog="DuckiesCompanionService enable-condebug",
            description="Add -condebug to Deadlock's saved Steam launch options.",
        )
        parser.add_argument("--steam-root", type=Path, help="Steam installation folder")
        parser.add_argument(
            "--steam-account-id", help="Target one numeric Steam userdata folder (default: all profiles)"
        )
        args = parser.parse_args(arguments[1:])
        try:
            accounts = enable_condebug(args.steam_root, args.steam_account_id)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Could not enable console logging: {exc}", file=sys.stderr)
            return 1
        print("Deadlock's Steam launch options include -condebug for userdata IDs "
              + ", ".join(accounts) + ".")
        return 0

    if arguments and arguments[0] == "configure":
        try:
            return configure(arguments[1:])
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Could not configure service: {exc}", file=sys.stderr)
            return 1

    try:
        import servicemanager
        import win32service
        import win32serviceutil
    except ImportError as exc:
        print("The Windows service requires pywin32.", file=sys.stderr)
        return 1

    class DuckiesCompanionService(win32serviceutil.ServiceFramework):
        _svc_name_ = SERVICE_NAME
        _svc_display_name_ = SERVICE_DISPLAY_NAME
        _svc_description_ = (
            "Detects Deadlock matches from the local console log and reports them "
            "to the paired Duckies Discord bot."
        )

        def __init__(self, service_args: list[str]) -> None:
            super().__init__(service_args)
            self._stop_event = threading.Event()

        def SvcStop(self) -> None:
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            self._stop_event.set()

        def SvcDoRun(self) -> None:
            from .service_settings import load_service_settings

            servicemanager.LogInfoMsg(f"{SERVICE_DISPLAY_NAME} starting")
            try:
                settings = load_service_settings()
                run_service_worker(
                    settings,
                    self._stop_event,
                    log_info=servicemanager.LogInfoMsg,
                    log_error=servicemanager.LogErrorMsg,
                )
            except Exception as exc:
                servicemanager.LogErrorMsg(f"Service stopped after an error: {exc}")
                raise
            finally:
                servicemanager.LogInfoMsg(f"{SERVICE_DISPLAY_NAME} stopped")

    if getattr(sys, "frozen", False) and not arguments:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(DuckiesCompanionService)
        servicemanager.StartServiceCtrlDispatcher()
        return 0

    result = win32serviceutil.HandleCommandLine(
        DuckiesCompanionService,
        argv=[sys.argv[0], *arguments],
    )
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())
