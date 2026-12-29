# Lighter

**Lighter** is a lightweight, 100% local RGB lighting controller for your keyboards and PC, built on top of **OpenRGB**—no Razer Synapse, no Armoury Crate, no NZXT CAM, and no cloud accounts.

## What It Does
- **Unified Device Sync:** Controls your keyboards, headset stand, motherboard, GPU, RAM, and NZXT controllers together through OpenRGB (`127.0.0.1:6742`). Toggle any device on or off individually.
- **Themes & Presets:** 9 curated themes (*Cyberpunk Neon*, *Spurs Fiesta*, *Chivas Rojo*, *Texans Steel*, *SpaceX Night Launch*, *Shoegaze Dusk*, *Christmas Eve*, *Clean White*, *Stealth Off*) + a custom 2-color picker with `Static`, `Breathing`, `Wave`, and `Gradient` effects.
- **Ambient Screen Sync:** Mirrors your primary monitor's colors smoothly across your keyboard and PC at ~16 FPS with adjustable smoothing and saturation boost.
- **Live PC Status:** Reads your live CPU load and NVIDIA RTX 3090 temperature/utilization and smoothly shifts colors from **Cool Cyan → Emerald → Amber → Crimson**.
- **Audio Reactive:** Pulses your desk lighting with your system music using Windows WASAPI loopback (`pyaudiowpatch`).
- **Alert Flash Hook:** External apps and scripts (like **SysWatch v2**) can flash all synced lights for alerts and automatically restore your previous lighting mode.
- **Preview Mode:** Even if OpenRGB detects 0 devices (for example, before a reboot), Lighter still opens cleanly with a live animated LED preview bar.

## How to Launch
- Double-click the **Lighter** shortcut on your Desktop, **or**
- Double-click `launch_lighter.vbs` inside `C:\Users\donta\AI-Apps\Lighter\`.

It automatically starts OpenRGB minimized in server mode, starts Lighter on `http://127.0.0.1:8742`, and opens a clean app window in Microsoft Edge.

## Global Shortcuts
Lighter registers native Windows global hotkeys (via the standard Win32 `RegisterHotKey` API, no keyboard hooks), so you can switch lighting modes from anywhere, even mid-game:

| Shortcut | Action |
|---|---|
| `Ctrl+Alt+1` | Ambient Screen Sync (match game / screen colors) |
| `Ctrl+Alt+2` | Audio / Music Reactive |
| `Ctrl+Alt+3` | Live PC Status (CPU/GPU temps) |
| `Ctrl+Alt+4` | Christmas Eve bright crimson & emerald wave |
| `Ctrl+Alt+N` | Next curated theme (skips Stealth Off) |
| `Ctrl+Alt+0` | Stealth Off (all lights blackout) |

Check registration status anytime at `http://127.0.0.1:8742/api/hotkeys` or in the **Global Shortcuts** card in the Lighter window. Hotkeys are released automatically when Lighter closes.

## How to Customize or Add Themes
Open `app/themes.py` in any editor and add a new entry to the `THEMES` list:

```python
{
    "id": "my_custom_vibe",
    "name": "My Custom Vibe",
    "subtitle": "Electric teal & sunset gold",
    "style": "wave",  # static | breathing | wave | gradient
    "colors": ["#00F0FF", "#FFB020"],
    "speed": 1.0,
}
```

Restart Lighter and your new theme card appears automatically in the dashboard.

## Alert Hook API (for SysWatch v2 & Custom Scripts)
Send a local `POST` request to `http://127.0.0.1:8742/api/alert`:

```json
{
  "level": "critical",
  "message": "GPU temperature crossed 82°C",
  "duration": 6
}
```

- `level`: `"critical"` (red), `"warning"` (amber), or `"info"` (blue)
- `duration`: seconds to flash before restoring your previous mode (1–60)

PowerShell example:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8742/api/alert" `
  -ContentType "application/json" `
  -Body '{"level":"warning","message":"High CPU load","duration":5}'
```

## Local-Only Safety
Lighter binds strictly to `127.0.0.1:8742` and has zero external CDN dependencies, so it works 100% offline.

## Undo, Redo and Recently Deleted (v3.2)
The Custom Scene Editor has **Undo last change** and **Redo** (up to 20 steps each). While editing, use Ctrl+Z to undo and Ctrl+Y or Ctrl+Shift+Z to redo.
The **Undo** and **Redo** buttons below Scenes also reverse saving, renaming, duplicating, deleting and restoring custom scenes and saved looks.
Deleted items stay in **Recently Deleted** for 30 days. **Restore** brings one back and offers to restore its schedule and Favorite links.
Run the browser test with `python tests/browser_v32.py` (requires Node, Playwright and Chromium).

## Smarter Scene Schedule (v3.3)
The Time-of-Day Scene Scheduler lets each row choose days of the week and turn itself on or off.
The main switch stays off by default. **Skip next** skips only the next scheduled change, and **Undo skip** cancels that skip.
The schedule pauses while the Custom Scene Editor, Game Mode or Away Mode is active.
