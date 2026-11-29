"""Ctrl + screen edge switching, adapted from CleverSwitch #159 (GPL-3.0-or-later)."""

from __future__ import annotations

import ctypes
import json
import logging
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import asdict, dataclass
from pathlib import Path

from .storage import atomic_write_json

log = logging.getLogger(__name__)

WM_INPUT = 0x00FF
QS_RAWINPUT = 0x0400
RIDEV_REMOVE = 0x0001
RIDEV_INPUTSINK = 0x0100
SM_XVIRTUALSCREEN = 76
SM_CXVIRTUALSCREEN = 78
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4

VK_CONTROL = 0x11
# Shift, Alt, Windows keys and the five mouse buttons.
OTHER_KEYS = (0x10, 0x12, 0x5B, 0x5C, 0x01, 0x02, 0x04, 0x05, 0x06)


@dataclass(frozen=True)
class EdgeSettings:
    enabled: bool = False
    side: str = "right"
    channel: int | None = None

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or self.side not in ("left", "right"):
            raise ValueError("Invalid screen edge settings")
        if self.channel is not None and (type(self.channel) is not int or self.channel not in (1, 2, 3)):
            raise ValueError("Invalid Easy-Switch channel")
        if self.enabled and self.channel is None:
            raise ValueError("Choose an Easy-Switch channel first")

    @classmethod
    def load(cls, path: Path) -> EdgeSettings:
        try:
            return cls(**json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError, TypeError) as error:
            log.warning("Could not load edge switch settings: %s", error)
            return cls()


class EdgeDetector:
    """One switch per Ctrl hold after moving onto a configured outer edge."""

    def __init__(self, *, cooldown_seconds: float = 1.0) -> None:
        self._cooldown = cooldown_seconds
        self._next_switch = float("-inf")
        self.reset()

    def reset(self) -> None:
        self._was_off_edge = False
        self._latched = False

    def sample(self, *, ctrl_down: bool, gesture_valid: bool, at_edge: bool, now: float) -> bool:
        if not ctrl_down:
            self.reset()
            return False
        if not gesture_valid or self._latched:
            self._was_off_edge = False
            return False
        if not at_edge:
            self._was_off_edge = True
            return False
        entered = self._was_off_edge
        self._was_off_edge = False
        if not entered or now < self._next_switch:
            return False
        self._latched = True
        self._next_switch = now + self._cooldown
        return True


class _RawInputDevice(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class WindowsEdgeSwitch:
    """Raw Input runs on the existing Windows lifecycle thread."""

    def __init__(self, path: Path, submit: Callable[[int, float], None], changed: Callable[[], None]) -> None:
        self._path = path
        self._settings = EdgeSettings.load(path)
        self._submit = submit
        self._changed = changed
        self._detector = EdgeDetector()
        self._registered = False
        self._hwnd = None
        self._cursor = wintypes.POINT()

    @property
    def settings(self) -> EdgeSettings:
        return self._settings

    @property
    def listening(self) -> bool:
        return self._registered

    def status(self) -> dict:
        return {**asdict(self._settings), "listening": self._registered}

    def attach(self, hwnd) -> None:
        user32 = self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.RegisterRawInputDevices.argtypes = [
            ctypes.POINTER(_RawInputDevice), wintypes.UINT, wintypes.UINT,
        ]
        user32.RegisterRawInputDevices.restype = wintypes.BOOL
        user32.GetQueueStatus.argtypes = [wintypes.UINT]
        user32.GetQueueStatus.restype = wintypes.DWORD
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        self._hwnd = hwnd
        self._register(self._settings.enabled)

    def detach(self) -> None:
        self._register(False)
        self._hwnd = None

    def configure(self, settings: EdgeSettings) -> None:
        if settings == self._settings and settings.enabled == self._registered:
            return
        previous_registration = self._registered
        self._register(settings.enabled)
        try:
            atomic_write_json(self._path, asdict(settings))
        except OSError:
            self._register(previous_registration)
            raise
        self._settings = settings
        self._detector.reset()
        self._changed()
        log.info(
            "Screen edge switch settings enabled=%s edge=%s channel=%s",
            settings.enabled,
            settings.side,
            settings.channel,
        )

    def _register(self, enabled: bool) -> None:
        if enabled == self._registered:
            return
        if self._hwnd is None:
            raise OSError("The input window is unavailable")
        flags = RIDEV_INPUTSINK if enabled else RIDEV_REMOVE
        hwnd = self._hwnd if enabled else None
        # Generic desktop usage IDs for mouse and keyboard.
        devices = (_RawInputDevice * 2)(*(_RawInputDevice(1, usage, flags, hwnd) for usage in (2, 6)))
        if not self._user32.RegisterRawInputDevices(devices, len(devices), ctypes.sizeof(_RawInputDevice)):
            raise ctypes.WinError(ctypes.get_last_error())
        self._registered = enabled
        self._changed()
        log.info("Screen edge Raw Input %s", "enabled" if enabled else "disabled")

    def on_input(self) -> None:
        settings = self._settings
        if not self._registered or not settings.enabled or settings.channel is None:
            return
        user32 = self._user32
        if user32.GetQueueStatus(QS_RAWINPUT) >> 16 & QS_RAWINPUT:
            return
        ctrl_down = user32.GetAsyncKeyState(VK_CONTROL) < 0
        gesture_valid = ctrl_down and all(user32.GetAsyncKeyState(key) >= 0 for key in OTHER_KEYS)
        at_edge = False
        if gesture_valid:
            if not user32.GetCursorPos(ctypes.byref(self._cursor)):
                return
            left = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
            width = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
            if width <= 1:
                return
            at_edge = self._cursor.x == (left if settings.side == "left" else left + width - 1)
        now = time.monotonic()
        if self._detector.sample(ctrl_down=ctrl_down, gesture_valid=gesture_valid, at_edge=at_edge, now=now):
            log.info("Screen edge switch requested edge=%s channel=%d", settings.side, settings.channel)
            self._submit(settings.channel - 1, now)
