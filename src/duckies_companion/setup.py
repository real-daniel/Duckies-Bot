"""Graphical setup for the Duckies Companion Windows service."""

from __future__ import annotations

from ctypes import create_unicode_buffer, windll
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import shutil
import subprocess
import sys
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit

import pywintypes
import win32service
import win32serviceutil
from winerror import ERROR_SERVICE_DOES_NOT_EXIST

from .service_settings import ServiceSettings, save_service_settings
from .settings import console_log_from_steamapps, load_settings, validate_steamapps_path
from .steam_launch_options import enable_condebug
from .windows_service import SERVICE_NAME


SERVICE_EXE = "DuckiesCompanionService.exe"
SETUP_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, pywintypes.error)


def parse_pairing(text: str) -> tuple[str, str]:
    values = dict(re.findall(
        r'^\s*\$env:DUCKIES_COMPANION_(ENDPOINT|TOKEN)\s*=\s*"([^"\r\n]+)"\s*$',
        text,
        flags=re.MULTILINE,
    ))
    if "ENDPOINT" not in values or "TOKEN" not in values:
        raise ValueError("Copy the code block from the bot’s companion-pair reply, then try again.")
    return values["ENDPOINT"], values["TOKEN"]


def make_settings(steamapps: str, endpoint: str, token: str) -> ServiceSettings:
    if not steamapps.strip():
        raise ValueError("Choose the Steam library folder that contains Deadlock.")
    library = validate_steamapps_path(steamapps.strip())
    endpoint = endpoint.strip().rstrip("/")
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.hostname.casefold() == "your-domain"
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path != "/v1/companion/matches"
    ):
        raise ValueError("Use the complete HTTPS endpoint from the bot’s companion-pair reply.")
    settings = ServiceSettings(console_log_from_steamapps(library).resolve(), endpoint, token.strip())
    settings.validate()
    return settings


def service_state() -> int | None:
    try:
        return win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
    except pywintypes.error as exc:
        if exc.winerror == ERROR_SERVICE_DOES_NOT_EXIST:
            return None
        raise


def install_and_start(settings: ServiceSettings, configure_steam: bool) -> None:
    if configure_steam:
        enable_condebug()

    state = service_state()
    if state is None:
        # Use Windows' Program Files location so standard users cannot replace the service.
        program_files = create_unicode_buffer(260)
        if windll.shell32.SHGetFolderPathW(None, 0x0026, None, 0, program_files):
            raise RuntimeError("Windows could not find the Program Files folder.")
        target = Path(program_files.value) / "Duckies Companion" / SERVICE_EXE
        source = Path(getattr(sys, "_MEIPASS", Path.cwd() / "dist")) / SERVICE_EXE
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        try:
            shutil.copyfile(source, temporary)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

        save_service_settings(settings)
        result = subprocess.run(
            [str(target), "--startup", "delayed", "install"],
            capture_output=True,
            text=True,
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=30,
        )
        if result.returncode or service_state() is None:
            detail = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(detail or "Windows could not install the service.")
    else:
        save_service_settings(settings)
        if state in (win32service.SERVICE_START_PENDING, win32service.SERVICE_CONTINUE_PENDING):
            win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_RUNNING, 30)
            state = win32service.SERVICE_RUNNING
        if state == win32service.SERVICE_STOP_PENDING:
            win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_STOPPED, 30)
        elif state != win32service.SERVICE_STOPPED:
            win32serviceutil.StopService(SERVICE_NAME)
            win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_STOPPED, 30)

    win32serviceutil.StartService(SERVICE_NAME)
    win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_RUNNING, 30)


class SetupWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.results: SimpleQueue[str | None] = SimpleQueue()
        self.installing = False
        desktop = load_settings()
        self.steamapps = tk.StringVar(value=desktop.steamapps_path)
        self.endpoint = tk.StringVar(value=desktop.endpoint)
        self.token = tk.StringVar(value=desktop.token)
        self.configure_steam = tk.BooleanVar(value=True)
        self.status = tk.StringVar()

        root.title("Duckies Companion Setup")
        root.resizable(True, False)
        root.protocol("WM_DELETE_WINDOW", self.close)
        panel = ttk.Frame(root, padding=24)
        panel.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        panel.columnconfigure(0, weight=1)

        ttk.Label(panel, text="Set up Deadlock match monitoring", font=("Segoe UI", 17, "bold")).grid(sticky="w")
        ttk.Label(
            panel,
            text="Run /deadlock companion-pair in Discord and copy the code block from the bot’s reply.",
            wraplength=490,
        ).grid(sticky="w", pady=(8, 8))
        ttk.Button(panel, text="Paste Discord pairing", command=self.paste_pairing).grid(sticky="w")

        ttk.Label(panel, text="Companion endpoint").grid(sticky="w", pady=(15, 3))
        ttk.Entry(panel, textvariable=self.endpoint, width=60).grid(columnspan=2, sticky="ew")
        ttk.Label(panel, text="Pairing token").grid(sticky="w", pady=(10, 3))
        ttk.Entry(panel, textvariable=self.token, show="•").grid(columnspan=2, sticky="ew")
        ttk.Label(panel, text="Steam library (steamapps folder)").grid(sticky="w", pady=(10, 3))
        ttk.Entry(panel, textvariable=self.steamapps).grid(row=8, column=0, sticky="ew")
        ttk.Button(panel, text="Browse…", command=self.browse).grid(row=8, column=1, padx=(8, 0))
        ttk.Checkbutton(
            panel, text="Enable Deadlock logging for this PC’s Steam profiles", variable=self.configure_steam,
        ).grid(columnspan=2, sticky="w", pady=(14, 2))
        ttk.Label(
            panel,
            text="Exit Steam first. If you already added -condebug in Steam, clear this checkbox.",
            wraplength=490,
        ).grid(columnspan=2, sticky="w")
        ttk.Label(panel, textvariable=self.status, wraplength=490).grid(columnspan=2, sticky="w", pady=(14, 8))
        self.install_button = ttk.Button(panel, text="Install and start", command=self.install)
        self.install_button.grid(columnspan=2, sticky="e")
        root.update_idletasks()
        root.minsize(root.winfo_reqwidth(), root.winfo_reqheight())

    def browse(self) -> None:
        folder = filedialog.askdirectory(parent=self.root, initialdir=self.steamapps.get() or None)
        if folder:
            self.steamapps.set(folder)

    def paste_pairing(self) -> None:
        try:
            endpoint, token = parse_pairing(self.root.clipboard_get())
        except (tk.TclError, ValueError):
            messagebox.showinfo(
                "Pair Duckies in Discord",
                "Copy the code block from the bot’s /deadlock companion-pair reply, then try again.",
                parent=self.root,
            )
            return
        self.endpoint.set(endpoint)
        self.token.set(token)

    def install(self) -> None:
        try:
            settings = make_settings(self.steamapps.get(), self.endpoint.get(), self.token.get())
        except ValueError as exc:
            self.status.set(str(exc))
            return
        self.installing = True
        self.install_button.state(["disabled"])
        self.status.set("Installing and starting the Windows service…")
        Thread(target=self.run_install, args=(settings, self.configure_steam.get()), daemon=True).start()
        self.root.after(100, self.check_result)

    def run_install(self, settings: ServiceSettings, configure_steam: bool) -> None:
        try:
            install_and_start(settings, configure_steam)
        except SETUP_ERRORS as exc:
            self.results.put(str(exc))
        else:
            self.results.put(None)

    def check_result(self) -> None:
        try:
            error = self.results.get_nowait()
        except Empty:
            self.root.after(100, self.check_result)
            return
        self.installing = False
        self.install_button.state(["!disabled"])
        if error:
            self.status.set(error)
            return
        self.token.set("")
        self.status.set("Monitoring is running. Start a new Deadlock match and check your Discord channel.")
        self.install_button.configure(text="Close", command=self.close)

    def close(self) -> None:
        if not self.installing:
            self.root.destroy()


def main() -> None:
    root = tk.Tk()
    SetupWindow(root)
    root.mainloop()
