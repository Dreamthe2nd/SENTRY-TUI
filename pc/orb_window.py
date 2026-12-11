"""Chromeless 320x320 App-Mode Browser Launcher for the WebGL 3D Sentry Orb."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

_BROWSER_CANDIDATES = [
    ("brave.exe", [
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"{LOCALAPPDATA}\BraveSoftware\Brave-Browser\Application\brave.exe",
    ]),
    ("vivaldi.exe", [
        r"C:\Program Files\Vivaldi\Application\vivaldi.exe",
        r"{LOCALAPPDATA}\Vivaldi\Application\vivaldi.exe",
    ]),
    ("chrome.exe", [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"{LOCALAPPDATA}\Google\Chrome\Application\chrome.exe",
    ]),
    ("msedge.exe", [
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]),
]


def get_work_area() -> tuple[int, int, int, int]:
    """Query primary monitor logical work area (left, top, right, bottom) via SPI_GETWORKAREA."""
    if sys.platform == "win32":
        try:
            rect = ctypes.wintypes.RECT()
            ok = ctypes.windll.user32.SystemParametersInfoW(
                0x0030, 0, ctypes.byref(rect), 0
            )
            if ok:
                return rect.left, rect.top, rect.right, rect.bottom
        except Exception:
            pass
    return 0, 0, 1280, 720


def compute_orb_position(win_w: int = 320, win_h: int = 320) -> tuple[int, int, tuple[int, int, int, int]]:
    """Compute clamped bottom-right coordinates strictly inside SPI_GETWORKAREA."""
    left, top, right, bottom = get_work_area()
    x = max(left + 16, right - win_w - 24)
    y = max(top + 16, bottom - win_h - 24)
    return x, y, (left, top, right, bottom)


def find_app_browser() -> str | None:
    """Locate Brave, Vivaldi, Chrome, or Edge executable on Windows."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    for exe_name, paths in _BROWSER_CANDIDATES:
        found = shutil.which(exe_name)
        if found:
            return found
        for raw_path in paths:
            candidate = Path(raw_path.replace("{LOCALAPPDATA}", local_app))
            if candidate.is_file():
                return str(candidate)
    return None


def launch_orb_window(
    url: str = "http://127.0.0.1:8765",
    width: int = 320,
    height: int = 320,
    x: int | None = None,
    y: int | None = None,
) -> tuple[bool, str]:
    """Launch a chromeless 320x320 Chromium app-mode window clamped inside the work area."""
    browser = find_app_browser()
    if not browser:
        return False, "No Chromium browser found (brave/vivaldi/chrome/msedge)"

    if x is None or y is None:
        calc_x, calc_y, _ = compute_orb_position(width, height)
        x = calc_x if x is None else x
        y = calc_y if y is None else y

    profile_dir = Path(tempfile.gettempdir()) / "sentry-orb-profile"
    shutil.rmtree(profile_dir, ignore_errors=True)
    profile_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        browser,
        f"--app={url}",
        f"--window-size={width},{height}",
        f"--window-position={x},{y}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--disable-extensions",
    ]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True, f"Launched {Path(browser).name} ({width}x{height} @ {x},{y})"
    except Exception as exc:
        return False, str(exc)
