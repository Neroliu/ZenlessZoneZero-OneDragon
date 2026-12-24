"""Headless Cloud Gaming HTTP API & Chinese Web Console plugin for ZenlessZoneZero-OneDragon.

Zero-invasion integration:
- Uses native miHoYo Cloud ZZZ (nap_cn) HTTP + cgm-webrtc protocol (zero Chromium).
- Exposes OK-WW / M7A / CloudGameManager / CloudGameUID aligned HTTP API & Chinese Web Console.
"""

from __future__ import annotations

PLUGIN_VERSION = "1.0.0"


class CloudStreamUnavailableError(RuntimeError):
    """Raised when the native WebRTC sidecar or cloud stream session is unavailable."""


__all__ = ["PLUGIN_VERSION", "CloudStreamUnavailableError"]
