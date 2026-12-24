"""Cloud WebRTC controller for ZenlessZoneZero-OneDragon (subclasses ZPcController).

Bridges OneDragon's screenshot & input calls directly to CloudGameManager's cgm-webrtc
sidecar over loopback HTTP, without touching any upstream OneDragon files.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import cv2
import numpy as np

from one_dragon.base.geometry.point import Point
from plugins.headless_server.native_stream import ZzzNativeCloudClient
from zzz_od.controller.zzz_pc_controller import ZPcController

logger = logging.getLogger("headless_server.cloud_controller")

# Map OneDragon key names -> cgm-webrtc input key names
_KEY_ALIAS_MAP: dict[str, str] = {
    "esc": "Escape",
    "escape": "Escape",
    "enter": "Enter",
    "return": "Enter",
    "space": "Space",
    "tab": "Tab",
    "backspace": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "shift": "Shift",
    "shift_l": "Shift",
    "lshift": "Shift",
    "shift_r": "ShiftRight",
    "rshift": "ShiftRight",
    "ctrl": "Control",
    "ctrl_l": "Control",
    "lctrl": "Control",
    "ctrl_r": "ControlRight",
    "rctrl": "ControlRight",
    "alt": "Alt",
    "alt_l": "Alt",
    "lalt": "Alt",
    "alt_r": "AltRight",
    "ralt": "AltRight",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "page_up": "PageUp",
    "page_down": "PageDown",
    "home": "Home",
    "end": "End",
    "caps_lock": "CapsLock",
    "`": "Backquote",
    "~": "Backquote",
    "-": "Minus",
    "=": "Equal",
    "[": "BracketLeft",
    "]": "BracketRight",
    ";": "Semicolon",
    "'": "Quote",
    ",": "Comma",
    ".": "Period",
    "/": "Slash",
    "\\": "Backslash",
}


def normalize_cloud_key(key: str) -> str:
    raw = str(key or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _KEY_ALIAS_MAP:
        return _KEY_ALIAS_MAP[low]
    if low.startswith("f") and low[1:].isdigit():
        return low.upper()
    if len(raw) == 1:
        return raw.upper() if raw.isalpha() else raw
    return raw


class _CloudButtonController:
    """Drop-in replacement for OneDragon's PcButtonController using cgm-webrtc DataChannel."""

    def __init__(self, cloud_client: ZzzNativeCloudClient):
        self.cloud_client = cloud_client
        self._pressed: set[str] = set()
        self.key_press_time: float = 0.02

    def set_key_press_time(self, t: float) -> None:
        self.key_press_time = max(0.01, float(t or 0.02))

    def _mouse_button_name(self, key: str) -> str | None:
        low = str(key or "").strip().lower()
        if low in ("mouse_left", "left"):
            return "left"
        if low in ("mouse_right", "right"):
            return "right"
        if low in ("mouse_middle", "middle"):
            return "middle"
        return None

    def tap(self, key: str) -> None:
        mbtn = self._mouse_button_name(key)
        if mbtn is not None:
            self.cloud_client.send_input({"op": "mouse_click", "button": mbtn, "hold_ms": max(20, int(self.key_press_time * 1000))})
            return
        k = normalize_cloud_key(key)
        if k:
            self.cloud_client.send_input({"op": "key_press", "key": k, "hold_ms": max(25, int(self.key_press_time * 1000))})

    def press(self, key: str, press_time: float | None = None) -> None:
        mbtn = self._mouse_button_name(key)
        if mbtn is not None:
            if press_time is not None and press_time > 0:
                self.cloud_client.send_input({"op": "mouse_down", "button": mbtn})
                time.sleep(press_time)
                self.cloud_client.send_input({"op": "mouse_up", "button": mbtn})
            else:
                self._pressed.add(key)
                self.cloud_client.send_input({"op": "mouse_down", "button": mbtn})
            return
        k = normalize_cloud_key(key)
        if not k:
            return
        if press_time is not None and press_time > 0:
            self.cloud_client.send_input({"op": "key_down", "key": k})
            time.sleep(press_time)
            self.cloud_client.send_input({"op": "key_up", "key": k})
        else:
            self._pressed.add(key)
            self.cloud_client.send_input({"op": "key_down", "key": k})

    def release(self, key: str) -> None:
        self._pressed.discard(key)
        mbtn = self._mouse_button_name(key)
        if mbtn is not None:
            self.cloud_client.send_input({"op": "mouse_up", "button": mbtn})
            return
        k = normalize_cloud_key(key)
        if k:
            self.cloud_client.send_input({"op": "key_up", "key": k})

    def reset(self) -> None:
        for key in list(self._pressed):
            try:
                self.release(key)
            except Exception:
                pass
        self._pressed.clear()


class _CloudGameWindowProxy:
    """Minimal PcGameWindow facade for cloud streaming (always 1920x1080 active)."""

    def __init__(self, cloud_client: ZzzNativeCloudClient, width: int = 1920, height: int = 1080):
        self.cloud_client = cloud_client
        self.standard_width = width
        self.standard_height = height
        self.win_title = "云·绝区零"

    @property
    def is_win_valid(self) -> bool:
        return self.cloud_client.is_stream_active()

    def init_win(self) -> bool:
        return self.is_win_valid

    def active(self) -> bool:
        return self.is_win_valid

    def update_win_title(self, new_title: str) -> None:
        self.win_title = new_title

    def get_win(self) -> None:
        return None

    def get_hwnd(self) -> None:
        return None


class CloudZzzController(ZPcController):
    """ZPcController implementation backed by CloudGameManager's cgm-webrtc native stream."""

    def __init__(
        self,
        *,
        cloud_client: ZzzNativeCloudClient,
        game_config: Any,
        standard_width: int = 1920,
        standard_height: int = 1080,
    ):
        ZPcController.__init__(
            self,
            game_config=game_config,
            screenshot_method="cloud_webrtc",
            standard_width=standard_width,
            standard_height=standard_height,
        )
        self.cloud_client = cloud_client
        self.game_win = _CloudGameWindowProxy(cloud_client, standard_width, standard_height)  # type: ignore[assignment]
        self.cloud_btn = _CloudButtonController(cloud_client)
        self.keyboard_controller = self.cloud_btn  # type: ignore[assignment]
        self.btn_controller = self.cloud_btn  # type: ignore[assignment]
        self.background_mode = False
        self._game_input_mode = "keyboard_mouse"

    @property
    def is_game_window_ready(self) -> bool:
        return self.cloud_client.is_stream_active()

    def init_game_win(self) -> bool:
        return self.is_game_window_ready

    def init_before_context_run(self) -> bool:
        self.background_mode = False
        self._game_input_mode = "keyboard_mouse"
        self.btn_controller = self.cloud_btn
        return self.is_game_window_ready

    def sync_game_config(self, game_config: Any) -> None:
        self.game_config = game_config
        self.action_keys = self.game_config.get_action_keys("keyboard")
        self.background_mode = False
        self.btn_controller = self.cloud_btn

    def active_window(self) -> None:
        pass

    def enable_foreground_mode(self) -> None:
        self.background_mode = False
        self._game_input_mode = "keyboard_mouse"
        self.btn_controller = self.cloud_btn

    def enable_background_mode(self, gamepad_type: str = "xbox") -> None:
        # Cloud ZZZ always uses keyboard/mouse over WebRTC DataChannel
        self.enable_foreground_mode()

    def enable_keyboard(self) -> None:
        self.btn_controller = self.cloud_btn
        self.action_keys = self.game_config.get_action_keys("keyboard")

    def cleanup_after_app_shutdown(self) -> None:
        self.cloud_btn.reset()

    def close_game(self) -> None:
        # Session teardown is orchestrated by HeadlessRuntime after task completion.
        self.cloud_btn.reset()

    def _norm_pos(self, pos: Point | None) -> tuple[float, float] | None:
        if pos is None:
            return None
        w = max(1, int(self.standard_width or 1920))
        h = max(1, int(self.standard_height or 1080))
        nx = max(0.0, min(1.0, float(pos.x) / float(w)))
        ny = max(0.0, min(1.0, float(pos.y) / float(h)))
        return nx, ny

    def get_screenshot(self, independent: bool = False) -> np.ndarray | None:
        if not self.is_game_window_ready:
            raise RuntimeError("云·绝区零流未就绪")
        raw, w, h, _seq = self.cloud_client.fetch_bgr_frame(timeout_ms=3000)
        expected = w * h * 3
        if not raw or len(raw) < expected:
            return None
        bgr = np.frombuffer(raw[:expected], dtype=np.uint8).reshape((h, w, 3))
        # OneDragon's template matching & OCR strictly expect RGB (matching GdiScreencapperBase COLOR_BGRA2RGB).
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        if w != self.standard_width or h != self.standard_height:
            rgb = cv2.resize(rgb, (self.standard_width, self.standard_height), interpolation=cv2.INTER_LINEAR)
        return rgb

    def click(
        self,
        pos: Point | None = None,
        press_time: float = 0,
        pc_alt: bool = False,
        gamepad_key: str | None = None,
    ) -> bool:
        if not self.is_game_window_ready:
            return False
        norm = self._norm_pos(pos)
        if pc_alt:
            self.cloud_client.send_input({"op": "key_down", "key": "Alt"})
            time.sleep(0.05)
        try:
            hold_ms = max(40, int(press_time * 1000)) if press_time and press_time > 0 else 40
            cmd: dict[str, Any] = {"op": "mouse_click", "button": "left", "hold_ms": hold_ms}
            if norm is not None:
                cmd["x"], cmd["y"] = norm
                cmd["has_pos"] = True
            self.cloud_client.send_input(cmd)
            return True
        finally:
            if pc_alt:
                time.sleep(0.04)
                self.cloud_client.send_input({"op": "key_up", "key": "Alt"})

    def btn_tap(self, key: str) -> None:
        self.cloud_btn.tap(key)

    def btn_press(self, key: str, press_time: float | None = None) -> None:
        self.cloud_btn.press(key, press_time)

    def btn_release(self, key: str) -> None:
        self.cloud_btn.release(key)

    def move_mouse_relative(self, dx: float, dy: float) -> None:
        if dx == 0 and dy == 0:
            return
        self.cloud_client.send_input({"op": "mouse_move_rel", "dx": float(dx), "dy": float(dy)})

    def scroll(self, down: int, pos: Point | None = None) -> None:
        if not self.is_game_window_ready:
            return
        cmd: dict[str, Any] = {"op": "mouse_wheel", "delta": int(-120 * down), "ticks": 1}
        norm = self._norm_pos(pos)
        if norm is not None:
            cmd["x"], cmd["y"] = norm
            cmd["has_pos"] = True
        self.cloud_client.send_input(cmd)

    def drag_to(
        self,
        end: Point,
        start: Point | None = None,
        duration: float = 0.5,
        *,
        timing: Any = None,
    ) -> None:
        if not self.is_game_window_ready:
            return
        end_norm = self._norm_pos(end)
        if end_norm is None:
            return
        start_norm = self._norm_pos(start) or (0.5, 0.5)

        if timing is not None:
            pre_delay = float(getattr(timing, "press_delay", 0.05) or 0.05)
            move_dur = max(0.08, float(getattr(timing, "move_duration", duration) or duration))
            post_delay = float(getattr(timing, "release_delay", 0.15) or 0.15)
        else:
            pre_delay = 0.04
            move_dur = max(0.1, float(duration or 0.5))
            post_delay = 0.15

        self.cloud_client.send_input({"op": "mouse_move", "x": start_norm[0], "y": start_norm[1]})
        time.sleep(0.03)
        self.cloud_client.send_input({"op": "mouse_down", "button": "left", "x": start_norm[0], "y": start_norm[1], "has_pos": True})
        time.sleep(pre_delay)

        steps = max(4, min(20, int(move_dur / 0.03)))
        dt = move_dur / float(steps)
        for i in range(1, steps + 1):
            t = i / float(steps)
            cx = start_norm[0] + (end_norm[0] - start_norm[0]) * t
            cy = start_norm[1] + (end_norm[1] - start_norm[1]) * t
            self.cloud_client.send_input({"op": "mouse_move", "x": cx, "y": cy})
            time.sleep(dt)

        time.sleep(post_delay)
        self.cloud_client.send_input({"op": "mouse_up", "button": "left", "x": end_norm[0], "y": end_norm[1], "has_pos": True})

    def input_str(self, to_input: str, interval: float = 0.05) -> None:
        for ch in str(to_input or ""):
            k = normalize_cloud_key(ch)
            if k:
                self.cloud_client.send_input({"op": "key_press", "key": k, "hold_ms": 30})
                if interval > 0:
                    time.sleep(interval)

    def delete_all_input(self) -> None:
        self.cloud_client.send_input({"op": "key_down", "key": "Control"})
        time.sleep(0.03)
        self.cloud_client.send_input({"op": "key_press", "key": "A", "hold_ms": 30})
        time.sleep(0.03)
        self.cloud_client.send_input({"op": "key_up", "key": "Control"})
        time.sleep(0.03)
        self.cloud_client.send_input({"op": "key_press", "key": "Backspace", "hold_ms": 30})


def patch_open_game_for_cloud() -> None:
    """Monkeypatch OpenGame at runtime so cloud sessions skip Windows exe launch & HDR calls."""
    from zzz_od.operation.enter_game import open_game as open_game_mod

    if getattr(open_game_mod.OpenGame, "_cloud_patched", False):
        return

    def _cloud_open_game(self: Any) -> Any:
        if self.ctx.controller is not None and self.ctx.controller.is_game_window_ready:
            return self.round_success("云·绝区零流已就绪")
        return self.round_fail("云·绝区零流尚未连接")

    def _cloud_wait_game(self: Any) -> Any:
        if self.ctx.controller is not None and self.ctx.controller.is_game_window_ready:
            return self.round_success("云·绝区零画面就绪")
        return self.round_retry("等待云·绝区零画面就绪", wait=1)

    open_game_mod.OpenGame.open_game = _cloud_open_game  # type: ignore[method-assign]
    open_game_mod.OpenGame.wait_game = _cloud_wait_game  # type: ignore[method-assign]
    open_game_mod.OpenGame._cloud_patched = True  # type: ignore[attr-defined]
