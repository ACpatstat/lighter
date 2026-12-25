"""Lighter v2.3: keep OpenRGB session logs from piling up (keep the newest N)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

KEEP_DEFAULT = 3


def default_log_dir() -> Optional[Path]:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / "OpenRGB" / "logs"


def prune_openrgb_logs(log_dir: Optional[Path] = None, keep: int = KEEP_DEFAULT) -> Dict[str, Any]:
    """Delete OpenRGB *.log files older than the newest `keep` (by modification time).

    Files locked by a running OpenRGB process are skipped silently.
    """
    keep = max(0, int(keep))
    directory = Path(log_dir) if log_dir is not None else default_log_dir()
    result: Dict[str, Any] = {"dir": str(directory) if directory else None, "keep": keep,
                              "found": 0, "kept": [], "deleted": [], "skipped_locked": []}
    if directory is None or not directory.is_dir():
        return result
    files: List[Path] = []
    for p in directory.glob("*.log"):
        try:
            if p.is_file():
                files.append(p)
        except OSError:
            pass

    def mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    files.sort(key=lambda p: (mtime(p), p.name), reverse=True)
    result["found"] = len(files)
    result["kept"] = [p.name for p in files[:keep]]
    for p in files[keep:]:
        try:
            p.unlink()
            result["deleted"].append(p.name)
        except OSError:
            result["skipped_locked"].append(p.name)
    return result
