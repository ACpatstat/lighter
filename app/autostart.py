r"""Zero-admin Auto-Start with Windows (Lighter v2.1).

Creates/removes ``Lighter.lnk`` in the current user's Startup folder, pointing to
``wscript.exe "<repo>\launch_lighter.vbs"``. No admin rights needed and fully
reversible. Auto-start is OFF by default: nothing here runs unless the user
toggles it from the UI, the API, or Toggle-AutoStart.ps1.

On non-Windows systems every call is a safe no-op returning ``supported: False``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IS_WINDOWS = sys.platform.startswith("win")
_lock = threading.Lock()


def _startup_dir() -> Optional[Path]:
    if not IS_WINDOWS:
        return None
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(1024)
        # CSIDL_STARTUP = 0x0007 (same folder as [Environment]::GetFolderPath('Startup'))
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0007, None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return None


def shortcut_path() -> Optional[Path]:
    d = _startup_dir()
    return (d / "Lighter.lnk") if d else None


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _create_shortcut(lnk: Path) -> None:
    vbs = PROJECT_ROOT / "launch_lighter.vbs"
    # Build PowerShell: $s.Arguments = '"' + '<vbs path>' + '"'
    dq = "'" + chr(34) + "'"
    args_expr = dq + " + " + _ps_quote(str(vbs)) + " + " + dq
    script = (
        "$ErrorActionPreference='Stop';"
        "$ws = New-Object -ComObject WScript.Shell;"
        "$s = $ws.CreateShortcut(" + _ps_quote(str(lnk)) + ");"
        "$s.TargetPath = Join-Path $env:WINDIR 'System32\\wscript.exe';"
        "$s.Arguments = " + args_expr + ";"
        "$s.WorkingDirectory = " + _ps_quote(str(PROJECT_ROOT)) + ";"
        "$s.WindowStyle = 7;"
        "$s.Description = 'Start Lighter with Windows';"
        "$s.Save()"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        timeout=20,
        creationflags=flags,
    )
    if res.returncode != 0 or not lnk.exists():
        raise RuntimeError((res.stderr or res.stdout or "shortcut creation failed").strip())


def status() -> Dict[str, Any]:
    if not IS_WINDOWS:
        return {"supported": False, "enabled": False, "path": None, "platform": sys.platform}
    lnk = shortcut_path()
    return {
        "supported": lnk is not None,
        "enabled": bool(lnk and lnk.exists()),
        "path": str(lnk) if lnk else None,
        "platform": sys.platform,
    }


def set_enabled(enabled: bool) -> Dict[str, Any]:
    if not IS_WINDOWS:
        out = status()
        out["ok"] = True
        out["note"] = "Auto-start with Windows is only available on Windows."
        return out
    with _lock:
        lnk = shortcut_path()
        if lnk is None:
            out = status()
            out["ok"] = False
            out["error"] = "Could not locate the Startup folder."
            return out
        try:
            if enabled:
                lnk.parent.mkdir(parents=True, exist_ok=True)
                _create_shortcut(lnk)
            elif lnk.exists():
                lnk.unlink()
        except Exception as exc:
            out = status()
            out["ok"] = False
            out["error"] = str(exc)
            return out
    out = status()
    out["ok"] = out["enabled"] == bool(enabled)
    return out
