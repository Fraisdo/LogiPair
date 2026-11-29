from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import replace
from pathlib import Path

from .diagnostics import export_diagnostics
from .edge import WindowsEdgeSwitch

log = logging.getLogger(__name__)

WM_TRAY = 0x8001
WM_TRAY_STATUS = 0x8002
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205

NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2
NIF_MESSAGE = 1
NIF_ICON = 2
NIF_TIP = 4
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

MF_GRAYED = 1
MF_CHECKED = 0x0008
MF_POPUP = 0x0010
MF_SEPARATOR = 0x0800
MENU_LOGS = 1
MENU_EXPORT = 2
MENU_EXIT = 3
MENU_EDGE_TOGGLE = 10
EDGE_SIDES = {11: "left", 12: "right"}
EDGE_CHANNELS = {21: 1, 22: 2, 23: 3}


class _NotifyIconData(ctypes.Structure):
    # Shell accepts the version-2 layout ending immediately before guidItem.
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_ubyte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


def _pair_label(status: dict) -> str:
    if not status.get("running", True):
        return "Stopped"
    if status.get("pair") == "PAIR_READY":
        return "Ready"
    devices = [status.get(role) or {} for role in ("keyboard", "mouse")]
    if all(device.get("away_expected") and not device.get("observer_capable") for device in devices):
        return "On another host"
    if status.get("pair") == "RECOVERING":
        return "Reconnecting"
    return "Waiting for devices"


def _device_label(name: str, device: dict | None) -> str:
    if device is None:
        return f"{name} - Not detected"
    state = device.get("state", "DISCONNECTED")
    state = "Away" if state == "EXPECTED_DISCONNECTED" else state.replace("_", " ").capitalize()
    return f"{name} - {state}"


class WindowsTray:
    """Explorer notification icon owned by the existing lifecycle window."""

    def __init__(self, data_dir: Path, stop: Callable[[], None], *, edge: WindowsEdgeSwitch) -> None:
        self._data_dir = data_dir
        self._stop = stop
        self._edge = edge
        self._status = {}
        self._hwnd = None
        self._added = False
        self._exporting = threading.Lock()
        self._icon = None
        self._icon_owned = False
        self._taskbar_created = 0

    def attach(self, hwnd) -> None:
        user32 = self._user32 = ctypes.WinDLL("user32")
        shell32 = ctypes.WinDLL("shell32")
        self._notify = shell32.Shell_NotifyIconW
        self._notify.argtypes = [wintypes.DWORD, ctypes.POINTER(_NotifyIconData)]
        self._notify.restype = wintypes.BOOL
        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadIconW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL
        user32.CreatePopupMenu.argtypes = []
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        user32.AppendMenuW.restype = wintypes.BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p
        ]
        user32.TrackPopupMenu.restype = wintypes.UINT
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.DestroyMenu.restype = wintypes.BOOL
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        user32.MessageBoxW.restype = ctypes.c_int
        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        asset_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2] / "assets"))
        icon_path = asset_dir / "logipair.ico"
        self._icon = user32.LoadImageW(None, str(icon_path), 1, 0, 0, 0x0050)  # icon from file, default size
        self._icon_owned = bool(self._icon)
        if not self._icon:
            self._icon = user32.LoadIconW(None, 32512)  # IDI_APPLICATION, shared
        self._hwnd = hwnd
        self.retry_registration()

    def detach(self) -> None:
        if self._added:
            self._send(NIM_DELETE)
        self._hwnd = None
        self._added = False
        if self._icon_owned:
            self._user32.DestroyIcon(self._icon)
            self._icon_owned = False

    def update(self, status: dict) -> None:
        old_label = _pair_label(self._status)
        self._status = status
        if self._hwnd and _pair_label(status) != old_label:
            self._user32.PostMessageW(self._hwnd, WM_TRAY_STATUS, 0, 0)

    def retry_registration(self) -> None:
        if self._hwnd and not self._added and self._send(NIM_ADD):
            self._added = True
            log.info("Notification icon registered")

    def handle_message(self, message: int, lparam: int) -> bool:
        if self._taskbar_created and message == self._taskbar_created:
            self._added = False
            self.retry_registration()
        elif message == WM_TRAY_STATUS:
            if self._added and not self._send(NIM_MODIFY):
                self._added = False
            self.retry_registration()
        elif message == WM_TRAY:
            if lparam in (WM_LBUTTONUP, WM_RBUTTONUP):
                self._show_menu()
        else:
            return False
        return True

    def _send(self, action: int) -> bool:
        data = _NotifyIconData()
        data.cbSize = _NotifyIconData.guidItem.offset
        data.hWnd = self._hwnd
        data.uID = 1
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        data.uCallbackMessage = WM_TRAY
        data.hIcon = self._icon
        data.szTip = f"LogiPair - {_pair_label(self._status)}"
        return bool(self._notify(action, ctypes.byref(data)))

    def _show_menu(self) -> None:
        user32 = self._user32
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        status = self._status
        try:
            for label in (
                f"LogiPair - {_pair_label(status)}",
                _device_label("Keyboard", status.get("keyboard")),
                _device_label("Mouse", status.get("mouse")),
            ):
                user32.AppendMenuW(menu, MF_GRAYED, 0, label)
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self._append_edge_settings(menu)
            user32.AppendMenuW(menu, 0, MENU_LOGS, "Open logs folder")
            user32.AppendMenuW(menu, 0, MENU_EXPORT, "Export diagnostics ZIP")
            user32.AppendMenuW(menu, 0, MENU_EXIT, "Quit LogiPair")
            point = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(point))
            user32.SetForegroundWindow(self._hwnd)
            flags = TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON
            command = user32.TrackPopupMenu(menu, flags, point.x, point.y, 0, self._hwnd, None)
            user32.PostMessageW(self._hwnd, 0, 0, 0)
        finally:
            user32.DestroyMenu(menu)
        if command == MENU_LOGS:
            try:
                os.startfile(self._data_dir / "logs")
            except OSError:
                log.exception("Could not open the logs folder")
        elif command == MENU_EXPORT and self._exporting.acquire(blocking=False):
            threading.Thread(target=self._export, args=(status,), name="DiagnosticsExport", daemon=True).start()
        elif command == MENU_EXIT:
            self._stop()
        elif command == MENU_EDGE_TOGGLE or command in EDGE_SIDES or command in EDGE_CHANNELS:
            self._update_edge_setting(command)

    def _append_edge_settings(self, menu) -> None:
        user32 = self._user32
        settings_menu = user32.CreatePopupMenu()
        if not settings_menu:
            return
        if not user32.AppendMenuW(menu, MF_POPUP, settings_menu, "Settings"):
            user32.DestroyMenu(settings_menu)
            return
        settings = self._edge.settings
        toggle_flags = MF_CHECKED if settings.enabled else 0
        if settings.channel is None:
            toggle_flags |= MF_GRAYED
        user32.AppendMenuW(settings_menu, toggle_flags, MENU_EDGE_TOGGLE, "Enable Ctrl + screen edge")
        if settings.enabled and not self._edge.listening:
            user32.AppendMenuW(settings_menu, MF_GRAYED, 0, "Screen edge input unavailable")
        user32.AppendMenuW(settings_menu, MF_SEPARATOR, 0, None)
        for command, side in EDGE_SIDES.items():
            flags = MF_CHECKED if settings.side == side else 0
            user32.AppendMenuW(settings_menu, flags, command, f"Other PC is on the {side}")
        user32.AppendMenuW(settings_menu, MF_SEPARATOR, 0, None)
        for command, channel in EDGE_CHANNELS.items():
            flags = MF_CHECKED if settings.channel == channel else 0
            user32.AppendMenuW(settings_menu, flags, command, f"Other PC uses Easy-Switch {channel}")

    def _update_edge_setting(self, command: int) -> None:
        settings = self._edge.settings
        try:
            if command == MENU_EDGE_TOGGLE:
                settings = replace(settings, enabled=not settings.enabled)
            elif command in EDGE_SIDES:
                settings = replace(settings, side=EDGE_SIDES[command])
            else:
                settings = replace(settings, channel=EDGE_CHANNELS[command])
            self._edge.configure(settings)
        except (OSError, ValueError) as error:
            log.warning("Could not update screen edge settings: %s", error)
            self._user32.MessageBoxW(self._hwnd, str(error), "LogiPair settings", 0x10)

    def _export(self, status: dict) -> None:
        try:
            destination = export_diagnostics(self._data_dir, status)
            log.info("Diagnostic archive written: %s", destination.name)
            os.startfile(destination.parent)
        except Exception as error:
            log.exception("Could not export diagnostics")
            self._user32.MessageBoxW(None, str(error), "LogiPair diagnostics", 0x10)
        finally:
            self._exporting.release()
