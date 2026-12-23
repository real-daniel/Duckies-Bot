"""Machine-level settings for the headless Windows companion service."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Callable


@dataclass(frozen=True, slots=True)
class ServiceSettings:
    log_path: Path
    endpoint: str
    token: str
    poll_seconds: float = 0.5

    def validate(self) -> None:
        if not self.endpoint.casefold().startswith("https://"):
            raise ValueError("The companion endpoint must use HTTPS.")
        if not self.token:
            raise ValueError("A companion pairing token is required.")
        if self.poll_seconds <= 0:
            raise ValueError("poll_seconds must be greater than zero.")


def service_settings_path() -> Path:
    base = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    return base / "Duckies Companion" / "service-settings.json"


def protect_token(token: str) -> str:
    """Protect a token for machine-wide use by the LocalSystem service."""

    import win32crypt

    flags = getattr(win32crypt, "CRYPTPROTECT_LOCAL_MACHINE", 0x4)
    protected = win32crypt.CryptProtectData(
        token.encode("utf-8"),
        "Duckies Companion service token",
        None,
        None,
        None,
        flags,
    )
    return base64.b64encode(protected).decode("ascii")


def unprotect_token(value: str) -> str:
    import win32crypt

    protected = base64.b64decode(value, validate=True)
    clear = win32crypt.CryptUnprotectData(protected, None, None, None, 0)[1]
    return clear.decode("utf-8")


def save_service_settings(
    settings: ServiceSettings,
    path: str | Path | None = None,
    *,
    protector: Callable[[str], str] = protect_token,
    restrictor: Callable[[Path], None] | None = None,
) -> Path:
    settings.validate()
    target = Path(path) if path is not None else service_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "log_path": str(settings.log_path),
        "endpoint": settings.endpoint.rstrip("/"),
        "token_protected": protector(settings.token),
        "poll_seconds": settings.poll_seconds,
    }
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    (restrictor or _restrict_settings_file)(temporary)
    temporary.replace(target)
    return target


def load_service_settings(
    path: str | Path | None = None,
    *,
    unprotector: Callable[[str], str] = unprotect_token,
) -> ServiceSettings:
    target = Path(path) if path is not None else service_settings_path()
    try:
        content = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Service configuration is missing at {target}. "
            "Run DuckiesCompanionService.exe configure from an administrator PowerShell."
        ) from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Could not read service configuration from {target}: {exc}") from exc
    try:
        payload = json.loads(content)
        settings = ServiceSettings(
            log_path=Path(_required_string(payload, "log_path")),
            endpoint=_required_string(payload, "endpoint").rstrip("/"),
            token=unprotector(_required_string(payload, "token_protected")),
            poll_seconds=float(payload.get("poll_seconds", 0.5)),
        )
        settings.validate()
        return settings
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise RuntimeError(
            f"Could not load service configuration from {target}: {exc}"
        ) from exc


def _required_string(payload: object, key: str) -> str:
    if not isinstance(payload, dict):
        raise ValueError("The service configuration must be a JSON object.")
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"Missing service setting: {key}")
    return value


def _restrict_settings_file(path: Path) -> None:
    """Allow only LocalSystem and administrators to read service secrets."""

    import ntsecuritycon
    import win32security

    dacl = win32security.ACL()
    for sid_type in (
        win32security.WinLocalSystemSid,
        win32security.WinBuiltinAdministratorsSid,
    ):
        sid = win32security.CreateWellKnownSid(sid_type, None)
        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION,
            ntsecuritycon.FILE_ALL_ACCESS,
            sid,
        )
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorDacl(True, dacl, False)
    descriptor.SetSecurityDescriptorControl(
        win32security.SE_DACL_PROTECTED,
        win32security.SE_DACL_PROTECTED,
    )
    win32security.SetFileSecurity(
        str(path),
        win32security.DACL_SECURITY_INFORMATION,
        descriptor,
    )
