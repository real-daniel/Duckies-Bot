"""Regression tests for the service's optional Steam configuration step."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from duckies_companion.steam_launch_options import _add_condebug, enable_condebug
from duckies_companion.windows_service import main


_CONFIG = '''"UserLocalConfigStore" {
    "Software" { "valve" { "Steam" { "apps" {
        "123" { "LaunchOptions" "-windowed" }
        "1422450" { "LaunchOptions" "-novid +name \\"My Name\\"" }
    } } } }
}
'''


@unittest.skipUnless(sys.platform == "win32", "Windows Steam setup")
class SteamLaunchOptionsTests(unittest.TestCase):
    def test_preserves_existing_options_and_unrelated_bytes(self) -> None:
        original = "\ufeff" + _CONFIG.replace("\n", "\r\n")
        expected = original.replace(r'My Name\""', r'My Name\" -condebug"')
        updated = _add_condebug(original)
        self.assertEqual(updated, expected)
        self.assertEqual(_add_condebug(updated), updated)

    def test_creates_missing_deadlock_app_and_launch_option(self) -> None:
        original = '"UserLocalConfigStore" { "Software" { "valve" {} } }'
        updated = _add_condebug(original)
        self.assertIn('"1422450"', updated)
        self.assertIn('"-condebug"', updated)
        self.assertEqual(_add_condebug(updated), updated)

    def test_changes_only_the_explicit_account(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = (
                root / "userdata" / account / "config" / "localconfig.vdf"
                for account in ("101", "102")
            )
            for path in (first, second):
                path.parent.mkdir(parents=True)
                path.write_bytes(_CONFIG.encode())

            with patch("duckies_companion.steam_launch_options._require_steam_closed"):
                self.assertEqual(
                    main(["enable-condebug", "--steam-root", str(root), "--steam-account-id", "102"]),
                    0,
                )

            self.assertEqual(first.read_bytes(), _CONFIG.encode())
            self.assertIn(b"-condebug", second.read_bytes())

    def test_defaults_to_all_detected_profiles(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            configs = [
                root / "userdata" / account / "config" / "localconfig.vdf"
                for account in ("101", "102")
            ]
            for path in configs:
                path.parent.mkdir(parents=True)
                path.write_bytes(_CONFIG.encode())

            with patch("duckies_companion.steam_launch_options._require_steam_closed"):
                self.assertEqual(enable_condebug(root), ("101", "102"))
                self.assertEqual(enable_condebug(root), ("101", "102"))

            for path in configs:
                self.assertEqual(path.read_bytes().count(b"-condebug"), 1)

    def test_running_steam_leaves_config_alone(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "userdata" / "101" / "config" / "localconfig.vdf"
            config.parent.mkdir(parents=True)
            config.write_bytes(_CONFIG.encode())
            with patch("duckies_companion.steam_launch_options.subprocess.run") as run:
                run.return_value.stdout = b'"steam.exe","1234","Console","1","1 K"'
                with self.assertRaisesRegex(RuntimeError, "Exit Steam"):
                    enable_condebug(root)
            self.assertEqual(config.read_bytes(), _CONFIG.encode())
