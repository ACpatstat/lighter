"""Live CPU, RAM, and NVIDIA GPU telemetry for ACBLD."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Any, Dict, Optional

import psutil

from .themes import RGB, lerp_rgb, rgb_to_hex

_NVIDIA_SMI_CANDIDATES = [
    r"C:\Windows\System32\nvidia-smi.exe",
    r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
]


def _find_nvidia_smi() -> Optional[str]:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    for path in _NVIDIA_SMI_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


class TelemetryReader:
    def __init__(self, cache_seconds: float = 0.75) -> None:
        self._cache_seconds = cache_seconds
        self._last_read = 0.0
        self._cached: Dict[str, Any] = {}
        self._nvidia_smi = _find_nvidia_smi()
        # Prime psutil cpu_percent
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

    def _read_gpu(self) -> Dict[str, Any]:
        if not self._nvidia_smi:
            self._nvidia_smi = _find_nvidia_smi()
        if not self._nvidia_smi:
            return {
                "gpu_available": False,
                "gpu_name": "NVIDIA GPU",
                "gpu_temp_c": None,
                "gpu_util_pct": None,
            }
        try:
            creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
            out = subprocess.check_output(
                [
                    self._nvidia_smi,
                    "--query-gpu=name,temperature.gpu,utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                creationflags=creationflags,
                text=True,
            ).strip()
            first_line = out.splitlines()[0] if out else ""
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 3:
                return {
                    "gpu_available": True,
                    "gpu_name": parts[0],
                    "gpu_temp_c": float(parts[1]),
                    "gpu_util_pct": float(parts[2]),
                }
        except Exception:
            pass
        return {
            "gpu_available": False,
            "gpu_name": "NVIDIA GPU",
            "gpu_temp_c": None,
            "gpu_util_pct": None,
        }

    def read(self, force: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        if not force and self._cached and (now - self._last_read) < self._cache_seconds:
            return dict(self._cached)

        cpu_pct = round(float(psutil.cpu_percent(interval=None)), 1)
        ram_pct = round(float(psutil.virtual_memory().percent), 1)
        gpu = self._read_gpu()

        heat_score = self._compute_heat_score(cpu_pct, gpu.get("gpu_temp_c"), gpu.get("gpu_util_pct"))
        color = self.heat_to_rgb(heat_score)

        data = {
            "cpu_pct": cpu_pct,
            "ram_pct": ram_pct,
            **gpu,
            "heat_score": round(heat_score, 3),
            "status_color": rgb_to_hex(color),
            "status_label": self._heat_label(heat_score),
            "timestamp": time.time(),
        }
        self._cached = data
        self._last_read = now
        return dict(data)

    @staticmethod
    def _compute_heat_score(
        cpu_pct: float,
        gpu_temp_c: Optional[float],
        gpu_util_pct: Optional[float],
    ) -> float:
        """Returns 0.0 (cool/idle) to 1.0 (hot/heavy load)."""
        scores = [min(1.0, max(0.0, cpu_pct / 100.0))]
        if gpu_temp_c is not None:
            # 35C -> 0.0, 83C -> 1.0
            scores.append(min(1.0, max(0.0, (gpu_temp_c - 35.0) / 48.0)))
        if gpu_util_pct is not None:
            scores.append(min(1.0, max(0.0, gpu_util_pct / 100.0)) * 0.85)
        return max(scores)

    @staticmethod
    def heat_to_rgb(score: float) -> RGB:
        """Cool Cyan -> Emerald -> Amber -> Crimson."""
        s = max(0.0, min(1.0, float(score)))
        cyan = (6, 182, 212)      # #06B6D4
        emerald = (16, 185, 129)  # #10B981
        amber = (245, 158, 11)    # #F59E0B
        crimson = (239, 68, 68)   # #EF4444
        if s < 0.33:
            return lerp_rgb(cyan, emerald, s / 0.33)
        if s < 0.66:
            return lerp_rgb(emerald, amber, (s - 0.33) / 0.33)
        return lerp_rgb(amber, crimson, (s - 0.66) / 0.34)

    @staticmethod
    def _heat_label(score: float) -> str:
        if score < 0.33:
            return "Cool"
        if score < 0.66:
            return "Warm"
        if score < 0.85:
            return "Hot"
        return "Peak"
