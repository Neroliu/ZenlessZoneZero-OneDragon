"""Linux headless compatibility shims for Windows-only dependencies in ZenlessZoneZero-OneDragon.

Allows importing and running ``one_dragon`` and ``zzz_od`` cleanly on headless Linux
without modifying any upstream OneDragon source files.
"""

from __future__ import annotations

import ctypes
from enum import Enum
import sys
import types
from typing import Any

_INSTALLED = False


class _DummyCallable:
    """No-op callable / attribute proxy for Windows DLL handles (user32/gdi32/kernel32)."""

    def __getattr__(self, _name: str) -> "_DummyCallable":
        return self

    def __call__(self, *_args: Any, **_kwargs: Any) -> int:
        return 0


class _DummyWinDLL:
    def __getattr__(self, _name: str) -> _DummyCallable:
        return _DummyCallable()


def _install_ctypes_wintypes() -> None:
    if not hasattr(ctypes, "windll"):
        ctypes.windll = _DummyWinDLL()  # type: ignore[attr-defined]
    if "ctypes.wintypes" not in sys.modules:
        mod = types.ModuleType("ctypes.wintypes")

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        mod.RECT = RECT  # type: ignore[attr-defined]
        mod.POINT = POINT  # type: ignore[attr-defined]
        mod.DWORD = ctypes.c_uint32  # type: ignore[attr-defined]
        mod.WORD = ctypes.c_uint16  # type: ignore[attr-defined]
        mod.SHORT = ctypes.c_int16  # type: ignore[attr-defined]
        mod.WCHAR = ctypes.c_wchar  # type: ignore[attr-defined]
        mod.UINT = ctypes.c_uint32  # type: ignore[attr-defined]
        mod.HANDLE = ctypes.c_void_p  # type: ignore[attr-defined]
        mod.HWND = ctypes.c_void_p  # type: ignore[attr-defined]
        mod.LPARAM = ctypes.c_long  # type: ignore[attr-defined]
        mod.WPARAM = ctypes.c_ulong  # type: ignore[attr-defined]
        mod.BOOL = ctypes.c_int  # type: ignore[attr-defined]
        sys.modules["ctypes.wintypes"] = mod
        ctypes.wintypes = mod  # type: ignore[attr-defined]


def _install_pynput_stub() -> None:
    if "pynput" in sys.modules:
        return

    pynput_mod = types.ModuleType("pynput")
    kb_mod = types.ModuleType("pynput.keyboard")
    ms_mod = types.ModuleType("pynput.mouse")

    class Key(Enum):
        alt = "alt"
        alt_l = "alt_l"
        alt_r = "alt_r"
        backspace = "backspace"
        caps_lock = "caps_lock"
        cmd = "cmd"
        ctrl = "ctrl"
        ctrl_l = "ctrl_l"
        ctrl_r = "ctrl_r"
        delete = "delete"
        down = "down"
        end = "end"
        enter = "enter"
        esc = "esc"
        f1 = "f1"
        f2 = "f2"
        f3 = "f3"
        f4 = "f4"
        f5 = "f5"
        f6 = "f6"
        f7 = "f7"
        f8 = "f8"
        f9 = "f9"
        f10 = "f10"
        f11 = "f11"
        f12 = "f12"
        home = "home"
        insert = "insert"
        left = "left"
        page_down = "page_down"
        page_up = "page_up"
        right = "right"
        shift = "shift"
        shift_l = "shift_l"
        shift_r = "shift_r"
        space = "space"
        tab = "tab"
        up = "up"

    class KeyCode:
        def __init__(self, vk: int | None = None, char: str | None = None):
            self.vk = vk
            self.char = char

        @classmethod
        def from_vk(cls, vk: int) -> "KeyCode":
            return cls(vk=vk)

        @classmethod
        def from_char(cls, char: str) -> "KeyCode":
            return cls(char=char)

        def __repr__(self) -> str:
            return f"KeyCode(vk={self.vk!r}, char={self.char!r})"

    class _DummyKBController:
        def tap(self, _key: Any) -> None:
            pass

        def press(self, _key: Any) -> None:
            pass

        def release(self, _key: Any) -> None:
            pass

        def type(self, _text: str) -> None:
            pass

    class _DummyListener:
        def __init__(self, *_args: Any, **_kwargs: Any):
            self._running = False

        def start(self) -> None:
            self._running = True

        def stop(self) -> None:
            self._running = False

        def join(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def is_alive(self) -> bool:
            return False

    class Button(Enum):
        left = "left"
        right = "right"
        middle = "middle"
        x1 = "x1"
        x2 = "x2"

    class _DummyMouseController:
        position = (0, 0)

        def click(self, _btn: Any, _count: int = 1) -> None:
            pass

        def press(self, _btn: Any) -> None:
            pass

        def release(self, _btn: Any) -> None:
            pass

        def move(self, _dx: int, _dy: int) -> None:
            pass

        def scroll(self, _dx: int, _dy: int) -> None:
            pass

    kb_mod.Key = Key  # type: ignore[attr-defined]
    kb_mod.KeyCode = KeyCode  # type: ignore[attr-defined]
    kb_mod.Controller = _DummyKBController  # type: ignore[attr-defined]
    kb_mod.Listener = _DummyListener  # type: ignore[attr-defined]

    ms_mod.Button = Button  # type: ignore[attr-defined]
    ms_mod.Controller = _DummyMouseController  # type: ignore[attr-defined]
    ms_mod.Listener = _DummyListener  # type: ignore[attr-defined]

    pynput_mod.keyboard = kb_mod  # type: ignore[attr-defined]
    pynput_mod.mouse = ms_mod  # type: ignore[attr-defined]

    sys.modules["pynput"] = pynput_mod
    sys.modules["pynput.keyboard"] = kb_mod
    sys.modules["pynput.mouse"] = ms_mod


def _install_pyautogui_stub() -> None:
    if "pyautogui" in sys.modules:
        return
    mod = types.ModuleType("pyautogui")
    mod.PAUSE = 0.001  # type: ignore[attr-defined]
    mod.FAILSAFE = False  # type: ignore[attr-defined]
    mod.PRIMARY = "left"  # type: ignore[attr-defined]
    mod.SECONDARY = "right"  # type: ignore[attr-defined]
    mod.moveTo = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    mod.mouseDown = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    mod.mouseUp = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    mod.click = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    mod.scroll = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    mod.position = lambda: (0, 0)  # type: ignore[attr-defined]
    mod.screenshot = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    mod.getWindowsWithTitle = lambda _t: []  # type: ignore[attr-defined]
    sys.modules["pyautogui"] = mod


def _install_pygetwindow_stub() -> None:
    if "pygetwindow" in sys.modules:
        return
    mod = types.ModuleType("pygetwindow")

    class Win32Window:
        def __init__(self, hWnd: int = 0):
            self._hWnd = hWnd
            self.left = 0
            self.top = 0
            self.width = 1920
            self.height = 1080
            self.title = "ZenlessZoneZero"
            self.isActive = True

        def activate(self) -> None:
            pass

    mod.Win32Window = Win32Window  # type: ignore[attr-defined]
    mod.getWindowsWithTitle = lambda _t: []  # type: ignore[attr-defined]
    sys.modules["pygetwindow"] = mod


def _install_win32_stubs() -> None:
    if "win32con" not in sys.modules:
        con = types.ModuleType("win32con")
        con.WM_ACTIVATE = 0x0006  # type: ignore[attr-defined]
        con.WA_ACTIVE = 1  # type: ignore[attr-defined]
        con.WM_LBUTTONDOWN = 0x0201  # type: ignore[attr-defined]
        con.WM_LBUTTONUP = 0x0202  # type: ignore[attr-defined]
        con.MK_LBUTTON = 0x0001  # type: ignore[attr-defined]
        con.CF_UNICODETEXT = 13  # type: ignore[attr-defined]
        con.SRCCOPY = 0x00CC0020  # type: ignore[attr-defined]
        sys.modules["win32con"] = con

    if "winreg" not in sys.modules:
        wr = types.ModuleType("winreg")
        wr.HKEY_CURRENT_USER = 0x80000001  # type: ignore[attr-defined]
        wr.HKEY_LOCAL_MACHINE = 0x80000002  # type: ignore[attr-defined]
        wr.KEY_READ = 0x20019  # type: ignore[attr-defined]
        wr.KEY_WRITE = 0x20006  # type: ignore[attr-defined]
        wr.KEY_ALL_ACCESS = 0xF003F  # type: ignore[attr-defined]
        wr.REG_SZ = 1  # type: ignore[attr-defined]
        wr.REG_DWORD = 4  # type: ignore[attr-defined]
        wr.__getattr__ = lambda _attr: _DummyCallable()  # type: ignore[method-assign]
        sys.modules["winreg"] = wr

    for name in ("win32gui", "win32api", "win32ui", "win32clipboard", "win32process", "pywintypes"):
        if name not in sys.modules:
            m = types.ModuleType(name)
            m.error = type("error", (Exception,), {})  # type: ignore[attr-defined]
            m.__getattr__ = lambda _attr: _DummyCallable()  # type: ignore[method-assign]
            sys.modules[name] = m


def _install_pygit2_fallback() -> None:
    """Install a no-op pygit2 fallback when pygit2/libgit2 is absent (CloudGameManager handles git updates)."""
    if "pygit2" in sys.modules:
        return
    try:
        import pygit2  # noqa: F401
        return
    except ImportError:
        pass

    mod = types.ModuleType("pygit2")
    enums_mod = types.ModuleType("pygit2.enums")

    class _DummyType:
        def __init__(self, *_a: Any, **_kw: Any):
            pass

    for cls_name in ("Blob", "Commit", "Oid", "Remote", "RemoteCallbacks", "Repository", "Walker"):
        setattr(mod, cls_name, _DummyType)
    mod.discover_repository = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    mod.init_repository = lambda *_a, **_kw: _DummyType()  # type: ignore[attr-defined]
    mod.settings = _DummyCallable()  # type: ignore[attr-defined]

    for enum_name in ("CheckoutStrategy", "ConfigLevel", "ResetMode", "SortMode"):
        setattr(enums_mod, enum_name, _DummyCallable())

    mod.enums = enums_mod  # type: ignore[attr-defined]
    sys.modules["pygit2"] = mod
    sys.modules["pygit2.enums"] = enums_mod


def install_linux_compat() -> None:
    """Install lightweight Windows-module stubs on non-Windows hosts before importing OneDragon."""
    global _INSTALLED
    if _INSTALLED or sys.platform == "win32":
        return
    _install_ctypes_wintypes()
    _install_pynput_stub()
    _install_pyautogui_stub()
    _install_pygetwindow_stub()
    _install_win32_stubs()
    _install_pygit2_fallback()
    _INSTALLED = True
