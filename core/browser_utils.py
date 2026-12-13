"""Browser utilities: dynamic Chrome executable location, process checks, and sessions.
"""
import os
import shutil
import subprocess
from pathlib import Path


def find_chrome_executable() -> str:
    """Find the Chrome executable dynamically using PATH, Windows Registry, or common paths."""
    # 1. Check PATH
    which_chrome = shutil.which("chrome") or shutil.which("chrome.exe")
    if which_chrome and os.path.isfile(which_chrome):
        return which_chrome

    # 2. Check Windows Registry (HKLM & HKCU)
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as key:
                    path, _ = winreg.QueryValueEx(key, "")
                    if path and os.path.isfile(path):
                        return path
            except OSError:
                pass
    except ImportError:
        pass

    # 3. Check standard filesystem locations
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    for p in candidates:
        if p.is_file():
            return str(p)

    return r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def is_chrome_running() -> bool:
    """Check if any chrome.exe process is currently active."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
            capture_output=True, text=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW
        ).stdout or ""
        return "chrome.exe" in out.lower()
    except Exception:
        return False


def cdp_endpoint_up(port: int, cdp_url: str, timeout: float = 1.0) -> bool:
    """Fast TCP probe followed by /json/version check on a debug port."""
    import socket
    import urllib.request
    try:
        with socket.create_connection(("127.0.0.1", port),
                                      timeout=min(0.1, timeout)):
            pass
    except OSError:
        return False
    try:
        with urllib.request.urlopen(f"{cdp_url}/json/version",
                                    timeout=timeout):
            return True
    except Exception:
        return False
