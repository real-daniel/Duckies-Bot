"""PyInstaller entry point for the headless Windows companion service."""

from duckies_companion.windows_service import main


if __name__ == "__main__":
    raise SystemExit(main())
