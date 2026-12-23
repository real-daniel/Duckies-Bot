"""Tests for the headless companion service worker and configuration."""

from __future__ import annotations

from importlib.util import find_spec
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from duckies_companion.service_settings import (
    ServiceSettings,
    load_service_settings,
    save_service_settings,
)
from duckies_companion.service_worker import run_service_worker
from duckies_companion.windows_service import configure


class ServiceSettingsTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI")
    def test_windows_dpapi_settings_round_trip(self) -> None:
        if find_spec("win32crypt") is None:
            self.skipTest("pywin32 is needed for the Windows service")

        settings = ServiceSettings(Path("console.log"), "https://example.test", "test-token")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service-settings.json"
            save_service_settings(settings, path, restrictor=lambda _path: None)
            self.assertEqual(load_service_settings(path), settings)

    def test_round_trip_uses_protected_token_field(self) -> None:
        settings = ServiceSettings(
            Path(r"D:\SteamLibrary\steamapps\common\Deadlock\game\citadel\console.log"),
            "https://example.test/v1/companion/matches",
            "secret-token",
            0.75,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "service-settings.json"
            save_service_settings(
                settings,
                path,
                protector=lambda token: f"protected:{token}",
                restrictor=lambda _path: None,
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            loaded = load_service_settings(
                path,
                unprotector=lambda value: value.removeprefix("protected:"),
            )

        self.assertNotIn("token", payload)
        self.assertEqual(payload["token_protected"], "protected:secret-token")
        self.assertEqual(loaded, settings)

    def test_rejects_insecure_endpoint(self) -> None:
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            ServiceSettings(Path("console.log"), "http://example.test", "token").validate()


class ServiceWorkerTests(unittest.TestCase):
    def test_reports_matches_until_stopped(self) -> None:
        settings = ServiceSettings(
            Path("console.log"),
            "https://example.test/v1/companion/matches",
            "token",
            0.01,
        )
        stop_event = MagicMock(spec=threading.Event)
        stop_event.wait.side_effect = (False, False, True)
        stop_event.is_set.return_value = False
        tailer = MagicMock()
        tailer.read_available.side_effect = ((), (100141930,), ())

        with (
            patch("duckies_companion.service_worker.MatchLogTailer", return_value=tailer),
            patch("duckies_companion.service_worker.report_match") as report,
        ):
            run_service_worker(settings, stop_event)

        report.assert_called_once_with(
            100141930,
            "https://example.test/v1/companion/matches",
            "token",
        )

    def test_delivery_failure_is_logged_and_worker_continues(self) -> None:
        settings = ServiceSettings(
            Path("console.log"),
            "https://example.test/v1/companion/matches",
            "token",
            0.01,
        )
        stop_event = MagicMock(spec=threading.Event)
        stop_event.wait.side_effect = (False, False, False, False, False, True)
        stop_event.is_set.return_value = False
        tailer = MagicMock()
        tailer.read_available.side_effect = ((), (42,))
        log_error = MagicMock()

        with (
            patch("duckies_companion.service_worker.MatchLogTailer", return_value=tailer),
            patch(
                "duckies_companion.service_worker.report_match",
                side_effect=RuntimeError("offline"),
            ),
        ):
            run_service_worker(settings, stop_event, log_error=log_error)

        log_error.assert_called_once_with("Could not report match 42: offline")


class ServiceConfigureTests(unittest.TestCase):
    def test_configure_accepts_explicit_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            steamapps = Path(temp_dir) / "steamapps"
            (steamapps / "common" / "Deadlock").mkdir(parents=True)
            saved = MagicMock()
            with (
                patch("duckies_companion.windows_service.load_settings") as desktop,
                patch("duckies_companion.windows_service.save_service_settings", saved),
            ):
                desktop.return_value.steamapps_path = ""
                desktop.return_value.endpoint = ""
                desktop.return_value.token = ""
                saved.return_value = Path("service-settings.json")
                result = configure(
                    [
                        "--steamapps",
                        str(steamapps),
                        "--endpoint",
                        "https://example.test/v1/companion/matches",
                        "--token",
                        "secret",
                    ]
                )

        self.assertEqual(result, 0)
        configured = saved.call_args.args[0]
        self.assertEqual(configured.token, "secret")
        self.assertEqual(
            configured.log_path,
            (steamapps / "common" / "Deadlock" / "game" / "citadel" / "console.log").resolve(),
        )


if __name__ == "__main__":
    unittest.main()
