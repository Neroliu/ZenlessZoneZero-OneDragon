"""Pure-HTTP miHoYo Cloud ZZZ (云·绝区零 / nap_cn) control plane + cgm-webrtc native streaming client.

Zero Chromium dependency:
- Passport QR login via https://passport-api.mihoyo.com (app_id="d47umitaylmo", game_biz="nap_cn")
- Session exchange via webVerifyForGame -> nap-sdk.mihoyo.com/nap_cn/combo/granter/login/webLogin
- Control plane on https://cg-nap-api.mihoyo.com/nap_cn/cg (x-rpc-client_type="1")
- Native WebRTC streaming via CloudGameManager cgm-webrtc sidecar (protocol="mihoyo", terminal_type=1)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from plugins.headless_server import CloudStreamUnavailableError
from plugins.headless_server.settings import sanitize_account_tag

logger = logging.getLogger("headless_server.native_stream")

# Verified live Cloud ZZZ (nap_cn) protocol constants (Phase 0 verified against PC 3.4.0 / iOS 3.4.0)
NAP_PASSPORT_API_BASE = "https://passport-api.mihoyo.com"
NAP_PASSPORT_APP_ID = "d47umitaylmo"
NAP_PASSPORT_CLIENT_TYPE = "22"

NAP_SDK_API_BASE = "https://nap-sdk.mihoyo.com/nap_cn"
NAP_CG_API_BASE = "https://cg-nap-api.mihoyo.com/nap_cn/cg"
NAP_GAME_BIZ = "nap_cn"
NAP_OP_BIZ = "clgm_nap-cn"
NAP_APP_ID = "12"
NAP_CHANNEL_ID = "1"
NAP_COMBO_APP_KEY = "8844b676f3268c082a56021d9f47a206"
NAP_DISPATCHER_APP_KEY = "7511caf05a67bb7ca33b1970ce6222a8"

DEFAULT_NAP_APP_VERSION = "3.4.0"
DEFAULT_NAP_SDK_VERSION = "6.3.0.25"
DEFAULT_NAP_CLIENT_TYPE = "1"
DEFAULT_NAP_TERMINAL_TYPE = 1
DEFAULT_NAP_RESOLUTION = "1920x1080"
DEFAULT_NAP_FPS = 60
DEFAULT_NAP_BIT_RATE = 5120000

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _pick_non_negative_int(*values: Any) -> int | None:
    for val in values:
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, int):
            if val >= 0:
                return val
            continue
        if isinstance(val, float):
            if val >= 0:
                return int(round(val))
            continue
        s = str(val).strip()
        if s.isdigit():
            return int(s)
    return None


def _format_duration_zh(seconds: int | float | None) -> str:
    if seconds is None:
        return ""
    sec = max(0, int(round(float(seconds))))
    if sec < 60:
        return f"{sec}秒"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}分{rem}秒" if rem else f"{mins}分钟"
    hours, mins = divmod(mins, 60)
    return f"{hours}小时{mins}分" if mins else f"{hours}小时"


def sign_mihoyo_hmac(fields: dict[str, Any], app_key: str) -> str:
    msg = "&".join(f"{k}={fields[k]}" for k in sorted(fields.keys())).encode("utf-8")
    return hmac.new(app_key.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def build_combo_token_header(
    *,
    open_id: str,
    combo_token: str,
    app_id: str = NAP_APP_ID,
    channel_id: str = NAP_CHANNEL_ID,
    game_biz: str = NAP_GAME_BIZ,
    combo_app_key: str = NAP_COMBO_APP_KEY,
) -> str:
    fields = {
        "app_id": str(app_id),
        "channel_id": str(channel_id),
        "combo_token": str(combo_token),
        "open_id": str(open_id),
    }
    sig = sign_mihoyo_hmac(fields, combo_app_key)
    return ";".join(
        [
            f"bi={game_biz}",
            f"ai={fields['app_id']}",
            f"ci={fields['channel_id']}",
            f"oi={fields['open_id']}",
            f"ct={fields['combo_token']}",
            f"si={sig}",
        ]
    )


def render_qr_png(url: str) -> bytes:
    """Render a URL to PNG bytes using segno (or Pillow fallback)."""
    try:
        import segno

        qr = segno.make(url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="png", scale=8, border=4)
        return buf.getvalue()
    except Exception:
        pass
    try:
        import qrcode  # type: ignore[import-not-found]

        img = qrcode.make(url)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception as exc:
        raise RuntimeError(f"无法生成二维码图片（请安装 segno 或 qrcode）: {exc}") from exc


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    res = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, pos
        shift += 7


def _parse_pb(buf: bytes) -> list[tuple[int, int, Any]]:
    pos = 0
    out: list[tuple[int, int, Any]] = []
    n = len(buf)
    while pos < n:
        tag, pos = _decode_varint(buf, pos)
        fnum = tag >> 3
        wire = tag & 7
        if wire == 0:
            v, pos = _decode_varint(buf, pos)
            out.append((fnum, wire, v))
        elif wire == 2:
            ln, pos = _decode_varint(buf, pos)
            out.append((fnum, wire, buf[pos : pos + ln]))
            pos += ln
        elif wire == 5:
            out.append((fnum, wire, buf[pos : pos + 4]))
            pos += 4
        elif wire == 1:
            out.append((fnum, wire, buf[pos : pos + 8]))
            pos += 8
        else:
            break
    return out


def decode_ping_servers(sdk_param_b64: str) -> list[dict[str, Any]]:
    if not sdk_param_b64:
        return []
    pad = "=" * ((4 - len(sdk_param_b64.strip()) % 4) % 4)
    raw = base64.b64decode(sdk_param_b64.strip() + pad)
    servers: list[dict[str, Any]] = []
    for fnum, wire, val in _parse_pb(raw):
        if fnum == 1 and wire == 2:
            item: dict[str, Any] = {}
            for sf, sw, sv in _parse_pb(val):
                if sf == 1 and sw == 0:
                    item["ping_server_id"] = int(sv)
                elif sf == 2 and sw == 2:
                    item["addr"] = sv.decode("utf-8", errors="replace")
                elif sf == 3 and sw == 2:
                    item["display_name"] = sv.decode("utf-8", errors="replace")
                elif sf == 4 and sw == 2:
                    item["region_id"] = sv.decode("utf-8", errors="replace")
                elif sf == 7 and sw == 2:
                    item["node_id"] = sv.decode("utf-8", errors="replace")
                elif sf == 8 and sw == 2:
                    item["wss_url"] = sv.decode("utf-8", errors="replace")
            servers.append(item)
    return servers


def decode_sdk_start_game_params(sdk_param_b64: str) -> dict[str, Any]:
    """Decode proto.paas.SdkStartGameParams (fields 1..18, identical across miHoYo Cloud games)."""
    pad = "=" * ((4 - len(sdk_param_b64.strip()) % 4) % 4)
    raw = base64.b64decode(sdk_param_b64.strip() + pad)
    res: dict[str, Any] = {
        "additional_game_svr_addrs": [],
        "additional_game_server_wss_urls": [],
        "additional_control_channel_urls": [],
    }
    for fnum, wire, val in _parse_pb(raw):
        if wire == 0:
            if fnum == 6:
                res["target_fps"] = int(val)
            elif fnum == 9:
                res["rtc_udp_port"] = int(val)
            elif fnum == 13:
                res["big_isp"] = int(val)
            elif fnum == 16:
                res["is_ipv6"] = bool(val)
            elif fnum == 18:
                res["rtc_udp_port_ipv6"] = int(val)
        elif wire == 2:
            txt = val.decode("utf-8", errors="replace")
            if fnum == 1:
                res["sid"] = txt
            elif fnum == 2:
                res["ca_id"] = txt
            elif fnum == 3:
                res["pod_id"] = txt
            elif fnum == 4:
                res["token"] = txt
            elif fnum == 5:
                res["resolution"] = txt
            elif fnum == 7:
                res["cmd_line"] = txt
            elif fnum == 8:
                res["game_svr_addr"] = txt
            elif fnum == 10:
                res["additional_game_svr_addrs"].append(txt)
            elif fnum == 11:
                res["game_server_wss_url"] = txt
            elif fnum == 12:
                res["additional_game_server_wss_urls"].append(txt)
            elif fnum == 14:
                res["game_control_channel_url"] = txt
            elif fnum == 15:
                res["additional_control_channel_urls"].append(txt)
    return res


def parse_wallet_to_cloud_quota(wallet_data: dict[str, Any]) -> dict[str, Any]:
    """Parse /wallet/wallet/get data into CloudGameManager/CloudGameUID standard cloud_quota dict."""
    if not isinstance(wallet_data, dict):
        return {}
    free_obj = wallet_data.get("free_time") or {}
    coin_obj = wallet_data.get("coin") or {}
    play_card = wallet_data.get("play_card") or {}

    def _int_or_zero(v: Any) -> int:
        try:
            return max(0, int(v or 0))
        except (TypeError, ValueError):
            return 0

    free_min = _int_or_zero(free_obj.get("free_time"))
    coin_num = _int_or_zero(coin_obj.get("coin_num"))
    exchange = max(1, _int_or_zero(coin_obj.get("exchange") or 10))
    paid_min = coin_num // exchange
    total_min = _int_or_zero(wallet_data.get("total_time"))
    if total_min == 0 and (free_min > 0 or paid_min > 0):
        total_min = free_min + paid_min
    play_card_sec = _int_or_zero(play_card.get("remaining_sec") or play_card.get("remained_sec"))
    pass_expire_text = str(play_card.get("short_msg") or "").strip()
    _inactive_card_tokens = ("过期", "未开通", "未购买", "无", "到期")
    has_play_card = bool(
        play_card_sec > 0
        or (pass_expire_text and not any(tok in pass_expire_text for tok in _inactive_card_tokens))
    )

    exhausted = bool(total_min <= 0 and not has_play_card)
    summary_parts = [f"免费 {free_min} 分钟"]
    if paid_min > 0:
        summary_parts.append(f"邦邦点 {paid_min} 分钟")
    remaining_text = " + ".join(summary_parts)
    if has_play_card:
        summary_parts.append("畅玩卡有效")
    pass_days_left = (play_card_sec // 86400) if play_card_sec > 0 else None

    return {
        "checked": True,
        "has_pass": has_play_card,
        "pass_name": "畅玩卡",
        "pass_days_left": pass_days_left,
        "pass_expire_text": pass_expire_text,
        "remaining_minutes": total_min,
        "remaining_text": remaining_text,
        "free_minutes": free_min,
        "paid_minutes": paid_min,
        "total_minutes": total_min,
        "coin_num": coin_num,
        "coin_exchange": exchange,
        "play_card_remaining_sec": play_card_sec,
        "has_play_card": has_play_card,
        "exhausted": exhausted,
        "raw_summary": " / ".join(summary_parts),
        "raw": {
            "free_time": free_obj,
            "coin": coin_obj,
            "play_card": play_card,
            "total_time": wallet_data.get("total_time"),
        },
    }


def _direct_opener() -> urllib.request.OpenerDirector:
    """Build an opener that bypasses system proxies for loopback sidecar calls."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 20.0,
    bypass_proxy: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    opener = _direct_opener() if bypass_proxy else urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        set_cookies = resp.headers.get_all("Set-Cookie") or []
    return (json.loads(raw) if raw.strip() else {}), set_cookies


def _parse_set_cookies(set_cookie_headers: list[str]) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for line in set_cookie_headers:
        first = line.split(";", 1)[0].strip()
        if "=" in first:
            k, v = first.split("=", 1)
            k = k.strip()
            if k:
                cookies[k] = v.strip()
    return cookies


@dataclass
class ZzzCloudSessionCreds:
    """Persisted per-account Cloud ZZZ credentials (stored with mode 0600)."""

    account_tag: str = "default"
    aid: str = ""
    open_id: str = ""
    combo_token: str = ""
    app_id: str = NAP_APP_ID
    channel_id: str = NAP_CHANNEL_ID
    device_id: str = ""
    device_fp: str = ""
    passport_cookies: dict[str, str] = field(default_factory=dict)
    combo_login_result: dict[str, Any] = field(default_factory=dict)
    updated_at: float = 0.0

    def is_valid(self) -> bool:
        return bool(self.open_id and self.combo_token) or bool(self.passport_cookies)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_tag": self.account_tag,
            "aid": self.aid,
            "open_id": self.open_id,
            "combo_token": self.combo_token,
            "app_id": self.app_id,
            "channel_id": self.channel_id,
            "device_id": self.device_id,
            "device_fp": self.device_fp,
            "passport_cookies": dict(self.passport_cookies),
            "combo_login_result": dict(self.combo_login_result),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, account_tag: str = "default") -> "ZzzCloudSessionCreds":
        return cls(
            account_tag=sanitize_account_tag(raw.get("account_tag") or account_tag),
            aid=str(raw.get("aid") or raw.get("open_id") or ""),
            open_id=str(raw.get("open_id") or ""),
            combo_token=str(raw.get("combo_token") or ""),
            app_id=str(raw.get("app_id") or NAP_APP_ID),
            channel_id=str(raw.get("channel_id") or NAP_CHANNEL_ID),
            device_id=str(raw.get("device_id") or uuid.uuid4()),
            device_fp=str(raw.get("device_fp") or ""),
            passport_cookies=dict(raw.get("passport_cookies") or {}),
            combo_login_result=dict(raw.get("combo_login_result") or {}),
            updated_at=float(raw.get("updated_at") or 0.0),
        )


class ZzzNativeSessionStore:
    """Stores per-account native credentials under `<data_dir>/native_sessions/<account_tag>.json`."""

    def __init__(self, data_dir: str | Path):
        self.base_dir = Path(data_dir) / "native_sessions"
        self._lock = threading.RLock()

    def _path(self, account_tag: str) -> Path:
        return self.base_dir / f"{sanitize_account_tag(account_tag)}.json"

    def load(self, account_tag: str) -> ZzzCloudSessionCreds | None:
        with self._lock:
            p = self._path(account_tag)
            if not p.is_file():
                return None
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return ZzzCloudSessionCreds.from_dict(raw, account_tag=account_tag)
            except Exception as exc:
                logger.warning("Failed to load native session %s: %s", p.name, exc)
            return None

    def save(self, creds: ZzzCloudSessionCreds) -> Path:
        with self._lock:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            creds.updated_at = time.time()
            if not creds.device_id:
                creds.device_id = str(uuid.uuid4())
            p = self._path(creds.account_tag)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(creds.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, p)
            return p

    def delete(self, account_tag: str) -> bool:
        with self._lock:
            p = self._path(account_tag)
            if p.is_file():
                p.unlink()
                return True
            return False


class NativeSidecarClient:
    """HTTP client for CloudGameManager's cgm-webrtc Go sidecar (always bypasses system proxies)."""

    def __init__(self, base_url: str, token: str = ""):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.token = (token or "").strip()
        self._opener = _direct_opener()

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        h: dict[str, str] = {"Accept": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise CloudStreamUnavailableError("未配置 CGM_NATIVE_SIDECAR_URL，无法启动原生云游戏流")
        url = f"{self.base_url}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(json_body=data is not None), method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise CloudStreamUnavailableError(f"cgm-webrtc {method} {path} HTTP {exc.code}: {err_body}") from exc
        except Exception as exc:
            raise CloudStreamUnavailableError(f"cgm-webrtc {method} {path} 请求失败: {exc}") from exc

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/health", timeout=5.0)

    def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", "/api/sessions", body=payload, timeout=30.0)

    def get_status(self, session_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/api/sessions/{session_id}/status", timeout=8.0)

    def delete_session(self, session_id: str) -> dict[str, Any]:
        return self._request_json("DELETE", f"/api/sessions/{session_id}", timeout=10.0)

    def send_input(self, session_id: str, cmd: dict[str, Any]) -> dict[str, Any]:
        return self._request_json("POST", f"/api/sessions/{session_id}/input", body=cmd, timeout=6.0)

    def fetch_bgr_frame(self, session_id: str, *, timeout_ms: int = 3000) -> tuple[bytes, int, int, int]:
        if not self.base_url:
            raise CloudStreamUnavailableError("未配置 cgm-webrtc 地址")
        url = f"{self.base_url}/api/sessions/{session_id}/frame.bgr?timeout_ms={int(timeout_ms)}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        with self._opener.open(req, timeout=max(5.0, timeout_ms / 1000.0 + 3.0)) as resp:
            raw = resp.read()
            w = int(resp.headers.get("X-Frame-Width") or 1920)
            h = int(resp.headers.get("X-Frame-Height") or 1080)
            seq = int(resp.headers.get("X-Frame-Seq") or 0)
            return raw, w, h, seq

    def fetch_jpeg_frame(self, session_id: str, *, quality: int = 80, max_width: int = 0) -> bytes:
        if not self.base_url:
            raise CloudStreamUnavailableError("未配置 cgm-webrtc 地址")
        qs = f"quality={int(quality)}"
        if max_width > 0:
            qs += f"&max_width={int(max_width)}"
        url = f"{self.base_url}/api/sessions/{session_id}/frame.jpg?{qs}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        with self._opener.open(req, timeout=8.0) as resp:
            return resp.read()


class ZzzNativeCloudClient:
    """High-level controller for Cloud ZZZ QR login, quota checks, dispatch queue, and WebRTC stream."""

    def __init__(
        self,
        *,
        data_dir: str | Path,
        sidecar_url: str = "",
        sidecar_token: str = "",
        app_version: str = DEFAULT_NAP_APP_VERSION,
        sdk_version: str = DEFAULT_NAP_SDK_VERSION,
        client_type: str = DEFAULT_NAP_CLIENT_TYPE,
        terminal_type: int = DEFAULT_NAP_TERMINAL_TYPE,
        fps: int = DEFAULT_NAP_FPS,
        bit_rate: int = DEFAULT_NAP_BIT_RATE,
        resolution: str = DEFAULT_NAP_RESOLUTION,
        use_paid_time: bool = False,
        max_queue_time: int = 1800,
    ):
        self.store = ZzzNativeSessionStore(data_dir)
        self.sidecar_url = sidecar_url.strip()
        self.sidecar_token = sidecar_token.strip()
        self.app_version = app_version.strip() or DEFAULT_NAP_APP_VERSION
        self.sdk_version = sdk_version.strip() or DEFAULT_NAP_SDK_VERSION
        self.client_type = str(client_type or DEFAULT_NAP_CLIENT_TYPE).strip()
        self.terminal_type = int(terminal_type or DEFAULT_NAP_TERMINAL_TYPE)
        self.fps = int(fps or DEFAULT_NAP_FPS)
        self.bit_rate = int(bit_rate or DEFAULT_NAP_BIT_RATE)
        self.resolution = resolution.strip() or DEFAULT_NAP_RESOLUTION
        self.use_paid_time = bool(use_paid_time)
        self.max_queue_time = max(0, int(max_queue_time if max_queue_time is not None else 1800))

        self._lock = threading.RLock()
        self._qr_state: dict[str, Any] = {}
        self._login_account_tag: str = ""
        self._active_session_id: str = ""
        self._active_account_tag: str = ""
        self._active_ticket: str = ""
        self._active_headers: dict[str, str] = {}
        self._state: str = "idle"
        self._last_error: str = ""
        self._last_quota: dict[str, Any] = {}
        self._last_queue_info: dict[str, Any] = {}
        self._queue_started_at: float = 0.0
        self._queue_type: str = ""
        self._queue_max_time: int = 0
        self._queue_node_name: str = ""

    def update_runtime_config(
        self,
        *,
        sidecar_url: str | None = None,
        sidecar_token: str | None = None,
        app_version: str | None = None,
        sdk_version: str | None = None,
        client_type: str | None = None,
        terminal_type: int | None = None,
        fps: int | None = None,
        bit_rate: int | None = None,
        resolution: str | None = None,
        use_paid_time: bool | None = None,
        max_queue_time: int | None = None,
    ) -> None:
        with self._lock:
            if sidecar_url is not None:
                self.sidecar_url = sidecar_url.strip()
            if sidecar_token is not None:
                self.sidecar_token = sidecar_token.strip()
            if app_version:
                self.app_version = app_version.strip()
            if sdk_version:
                self.sdk_version = sdk_version.strip()
            if client_type:
                self.client_type = str(client_type).strip()
            if terminal_type is not None and int(terminal_type) > 0:
                self.terminal_type = int(terminal_type)
            if fps is not None and int(fps) > 0:
                self.fps = int(fps)
            if bit_rate is not None and int(bit_rate) > 0:
                self.bit_rate = int(bit_rate)
            if resolution:
                self.resolution = resolution.strip()
            if use_paid_time is not None:
                self.use_paid_time = bool(use_paid_time)
            if max_queue_time is not None and int(max_queue_time) >= 0:
                self.max_queue_time = int(max_queue_time)

    def _sidecar(self) -> NativeSidecarClient:
        return NativeSidecarClient(self.sidecar_url, self.sidecar_token)

    def _passport_headers(self, device_id: str, cookies: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "x-rpc-app_id": NAP_PASSPORT_APP_ID,
            "x-rpc-client_type": NAP_PASSPORT_CLIENT_TYPE,
            "x-rpc-device_id": device_id,
            "x-rpc-game_biz": NAP_GAME_BIZ,
            "x-rpc-sdk_version": "2.40.0",
            "Origin": "https://user.mihoyo.com",
            "Referer": "https://user.mihoyo.com/",
        }
        if cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return h

    def _cg_headers(self, creds: ZzzCloudSessionCreds) -> dict[str, str]:
        h = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "x-rpc-app_id": str(creds.app_id or NAP_APP_ID),
            "x-rpc-client_type": self.client_type,
            "x-rpc-app_version": self.app_version,
            "x-rpc-sys_version": "Windows 10",
            "x-rpc-channel": "mihoyo",
            "x-rpc-device_id": creds.device_id or str(uuid.uuid4()),
            "x-rpc-device_name": "DESKTOP-CLOUD",
            "x-rpc-device_model": "PC",
            "x-rpc-vendor_id": "2",
            "x-rpc-cg_game_biz": NAP_GAME_BIZ,
            "x-rpc-op_biz": NAP_OP_BIZ,
            "x-rpc-language": "zh-cn",
            "x-rpc-cps": "pc_mihoyo",
            "x-rpc-combo_token": build_combo_token_header(
                open_id=creds.open_id,
                combo_token=creds.combo_token,
                app_id=creds.app_id or NAP_APP_ID,
                channel_id=creds.channel_id or NAP_CHANNEL_ID,
            ),
        }
        if creds.device_fp:
            h["x-rpc-device_fp"] = creds.device_fp
        return h

    def _cg_api(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{NAP_CG_API_BASE}/{path.lstrip('/')}"
        res, _ = _http_json(method, url, headers=headers, body=body, timeout=20.0)
        return res

    # ── Zero-Chromium Passport QR Login ───────────────────────────────────────

    def prepare_login_session(self, account_tag: str = "default") -> dict[str, Any]:
        """Prepare a pure-HTTP QR login session for account_tag without starting a WebRTC game stream."""
        tag = sanitize_account_tag(account_tag)
        with self._lock:
            self._login_account_tag = tag
            if self._qr_state.get("account_tag") and self._qr_state.get("account_tag") != tag:
                self._qr_state = {}
        return self.get_status(tag)

    def clear_login_session(self) -> None:
        """Clear transient QR login state without disturbing any active WebRTC game stream."""
        with self._lock:
            self._qr_state = {}

    def start_qr_login(self, account_tag: str = "default") -> dict[str, Any]:
        tag = sanitize_account_tag(account_tag)
        with self._lock:
            self._login_account_tag = tag
        existing = self.store.load(tag)
        device_id = (existing.device_id if existing and existing.device_id else str(uuid.uuid4()))

        res, _ = _http_json(
            "POST",
            f"{NAP_PASSPORT_API_BASE}/account/ma-cn-passport/web/createQRLogin",
            headers=self._passport_headers(device_id),
            body={},
        )
        if int(res.get("retcode", -1)) != 0:
            raise RuntimeError(f"创建米游社扫码二维码失败: retcode={res.get('retcode')} {res.get('message')}")
        data = res.get("data") or {}
        qr_url = str(data.get("url") or "")
        ticket = str(data.get("ticket") or "")
        if not qr_url or not ticket:
            raise RuntimeError(f"createQRLogin 返回缺少 url/ticket: {res}")

        png_bytes = render_qr_png(qr_url)
        with self._lock:
            self._qr_state = {
                "account_tag": tag,
                "device_id": device_id,
                "ticket": ticket,
                "url": qr_url,
                "png_bytes": png_bytes,
                "status": "Created",
                "created_at": time.time(),
                "error": "",
            }
        return {
            "account_tag": tag,
            "ticket": ticket,
            "url": qr_url,
            "status": "Created",
            "stage": "qr_ready",
            "logged_in": False,
            "qrcode_available": True,
            "png_b64": base64.b64encode(png_bytes).decode("ascii"),
        }

    def get_qr_png(self) -> bytes | None:
        with self._lock:
            data = self._qr_state.get("png_bytes")
            return bytes(data) if isinstance(data, (bytes, bytearray)) else None

    def _exchange_passport_to_combo(
        self,
        *,
        account_tag: str,
        device_id: str,
        cookies: dict[str, str],
    ) -> ZzzCloudSessionCreds:
        # 1. Verify passport session for game
        vr, v_cookies = _http_json(
            "POST",
            f"{NAP_PASSPORT_API_BASE}/account/ma-cn-session/web/webVerifyForGame",
            headers=self._passport_headers(device_id, cookies),
            body={},
        )
        merged_cookies = dict(cookies)
        merged_cookies.update(_parse_set_cookies(v_cookies))
        if int(vr.get("retcode", -1)) != 0:
            raise RuntimeError(f"Passport 会话校验失败: retcode={vr.get('retcode')} {vr.get('message')}")

        # 2. Mint nap_cn combo_token via combo/granter/login/webLogin
        cookie_token = merged_cookies.get("cookie_token_v2") or merged_cookies.get("cookie_token") or ""
        uid = (
            merged_cookies.get("account_id_v2")
            or merged_cookies.get("ltuid_v2")
            or merged_cookies.get("account_id")
            or str(((vr.get("data") or {}).get("user_info") or {}).get("aid") or "")
        )
        if not uid:
            raise RuntimeError("未能从米游社登录态解析账号 ID")

        login_data = json.dumps({"uid": str(uid), "token": cookie_token}, separators=(",", ":"))
        sign_fields = {
            "app_id": NAP_APP_ID,
            "channel_id": NAP_CHANNEL_ID,
            "data": login_data,
            "device": device_id,
        }
        combo_body = {
            "app_id": int(NAP_APP_ID),
            "channel_id": int(NAP_CHANNEL_ID),
            "data": login_data,
            "device": device_id,
            "sign": sign_mihoyo_hmac(sign_fields, NAP_COMBO_APP_KEY),
        }
        cr, _ = _http_json(
            "POST",
            f"{NAP_SDK_API_BASE}/combo/granter/login/webLogin",
            headers={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Cookie": "; ".join(f"{k}={v}" for k, v in merged_cookies.items()),
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            },
            body=combo_body,
        )
        if int(cr.get("retcode", -1)) != 0:
            raise RuntimeError(f"换取绝区零 combo_token 失败: retcode={cr.get('retcode')} {cr.get('message')}")
        cdata = cr.get("data") or {}
        open_id = str(cdata.get("open_id") or uid)
        combo_token = str(cdata.get("combo_token") or "")
        if not combo_token:
            raise RuntimeError("combo/granter/login/webLogin 未返回 combo_token")

        creds = ZzzCloudSessionCreds(
            account_tag=sanitize_account_tag(account_tag),
            aid=str(uid),
            open_id=open_id,
            combo_token=combo_token,
            app_id=NAP_APP_ID,
            channel_id=NAP_CHANNEL_ID,
            device_id=device_id,
            passport_cookies=merged_cookies,
            combo_login_result={
                "combo_id": str(cdata.get("combo_id") or ""),
                "open_id": open_id,
                "combo_token": combo_token,
                "data": cdata.get("data") or json.dumps({"guest": False}),
                "heartbeat": bool(cdata.get("heartbeat", False)),
                "account_type": int(cdata.get("account_type") or 1),
                "app_id": NAP_APP_ID,
                "channel_id": NAP_CHANNEL_ID,
                "device_id": device_id,
                "aid": str(uid),
            },
        )
        self.store.save(creds)
        return creds

    def poll_login_status(self, account_tag: str | None = None) -> dict[str, Any]:
        with self._lock:
            qr = dict(self._qr_state)
            tag = sanitize_account_tag(
                account_tag or qr.get("account_tag") or self._login_account_tag or "default"
            )

        # If a QR login flow is active for this tag, poll queryQRLoginStatus
        if qr and qr.get("ticket") and qr.get("account_tag") == tag and qr.get("status") not in ("Confirmed", "Expired"):
            try:
                res, set_cookies = _http_json(
                    "POST",
                    f"{NAP_PASSPORT_API_BASE}/account/ma-cn-passport/web/queryQRLoginStatus",
                    headers=self._passport_headers(qr["device_id"]),
                    body={"ticket": qr["ticket"]},
                )
                rc = int(res.get("retcode", -1))
                data = res.get("data") or {}
                if rc == 0:
                    st = str(data.get("status") or "Created")
                    with self._lock:
                        self._qr_state["status"] = st
                    if st == "Confirmed":
                        cookies = _parse_set_cookies(set_cookies)
                        creds = self._exchange_passport_to_combo(
                            account_tag=tag,
                            device_id=qr["device_id"],
                            cookies=cookies,
                        )
                        quota = self.fetch_wallet_quota(tag, creds=creds)
                        return {
                            "account_tag": tag,
                            "logged_in": True,
                            "stage": "logged_in",
                            "qr_status": "Confirmed",
                            "qrcode_available": False,
                            "aid": creds.aid,
                            "cloud_quota": quota,
                        }
                    stage_map = {"Created": "qr_ready", "Scanned": "qr_scanned"}
                    return {
                        "account_tag": tag,
                        "logged_in": False,
                        "stage": stage_map.get(st, "qr_ready"),
                        "qr_status": st,
                        "qrcode_available": True,
                    }
                if rc in (-106, -3501, -3505):
                    with self._lock:
                        self._qr_state["status"] = "Expired"
                    return {
                        "account_tag": tag,
                        "logged_in": False,
                        "stage": "qr_expired",
                        "qr_status": "Expired",
                        "qrcode_available": False,
                        "message": str(res.get("message") or "二维码已过期"),
                    }
            except Exception as exc:
                logger.warning("poll_login_status error: %s", exc)
                return {
                    "account_tag": tag,
                    "logged_in": False,
                    "stage": "qr_error",
                    "qr_status": "Error",
                    "qrcode_available": bool(qr.get("png_bytes")),
                    "error": str(exc),
                }

        # Otherwise check stored credentials
        creds = self.store.load(tag)
        if creds and creds.is_valid():
            try:
                verified = self.ensure_valid_creds(tag)
                quota = self.fetch_wallet_quota(tag, creds=verified)
                return {
                    "account_tag": tag,
                    "logged_in": True,
                    "stage": "logged_in",
                    "qr_status": "Confirmed",
                    "qrcode_available": False,
                    "aid": verified.aid,
                    "cloud_quota": quota,
                }
            except Exception as exc:
                return {
                    "account_tag": tag,
                    "logged_in": False,
                    "stage": "login_required",
                    "qr_status": "Idle",
                    "qrcode_available": False,
                    "error": str(exc),
                }

        return {
            "account_tag": tag,
            "logged_in": False,
            "stage": "login_required",
            "qr_status": "Idle",
            "qrcode_available": False,
        }

    def logout(self, account_tag: str = "default") -> bool:
        tag = sanitize_account_tag(account_tag)
        with self._lock:
            if self._qr_state.get("account_tag") == tag:
                self._qr_state = {}
        return self.store.delete(tag)

    # ── Control Plane + Wallet + Dispatch + WebRTC Stream Lifecycle ───────────

    def ensure_valid_creds(self, account_tag: str = "default") -> ZzzCloudSessionCreds:
        tag = sanitize_account_tag(account_tag)
        creds = self.store.load(tag)
        if creds is None or not creds.is_valid():
            raise RuntimeError(f"账号 '{tag}' 尚未登录云·绝区零，请先扫码登录")

        if creds.open_id and creds.combo_token:
            headers = self._cg_headers(creds)
            r = self._cg_api("POST", "/gamer/api/login", headers, {})
            if int(r.get("retcode", -1)) == 0:
                return creds
            logger.info("Cached combo_token rejected (retcode=%s); refreshing via passport cookies...", r.get("retcode"))

        if creds.passport_cookies:
            refreshed = self._exchange_passport_to_combo(
                account_tag=tag,
                device_id=creds.device_id or str(uuid.uuid4()),
                cookies=creds.passport_cookies,
            )
            headers = self._cg_headers(refreshed)
            r2 = self._cg_api("POST", "/gamer/api/login", headers, {})
            if int(r2.get("retcode", -1)) == 0:
                return refreshed
            raise RuntimeError(f"云·绝区零登录态失效 (retcode={r2.get('retcode')} {r2.get('message')})，请重新扫码登录")

        raise RuntimeError(f"账号 '{tag}' 云·绝区零登录态已过期，请重新扫码登录")

    def fetch_wallet_quota(
        self,
        account_tag: str = "default",
        *,
        creds: ZzzCloudSessionCreds | None = None,
    ) -> dict[str, Any]:
        c = creds or self.store.load(sanitize_account_tag(account_tag))
        if c is None or not (c.open_id and c.combo_token):
            return {}
        try:
            r = self._cg_api("GET", "/wallet/wallet/get", self._cg_headers(c))
            if int(r.get("retcode", -1)) == 0:
                quota = parse_wallet_to_cloud_quota(r.get("data") or {})
                with self._lock:
                    self._last_quota = quota
                return quota
        except Exception as exc:
            logger.debug("fetch_wallet_quota failed: %s", exc)
        return {}

    def start_stream(
        self,
        account_tag: str = "default",
        *,
        stop_event: threading.Event | None = None,
        max_queue_time: int | None = None,
        use_paid_time: bool | None = None,
        on_quota: Any = None,
    ) -> dict[str, Any]:
        """Login -> check wallet/status -> dispatch cloud pod -> open cgm-webrtc native session."""
        tag = sanitize_account_tag(account_tag)
        with self._lock:
            if self._active_session_id and self._active_account_tag == tag:
                try:
                    st = self._sidecar().get_status(self._active_session_id)
                    if str(st.get("state") or "").lower() in ("connecting", "streaming"):
                        return {"session_id": self._active_session_id, "status": st, "cloud_quota": self._last_quota}
                except Exception:
                    pass
            self._state = "connecting"
            self._last_error = ""

        # Clean up any prior session before starting a new one
        self.stop_stream()

        creds = self.ensure_valid_creds(tag)
        headers = self._cg_headers(creds)

        # 1. Wallet quota check (report immediately before dispatch/queue wait)
        quota = self.fetch_wallet_quota(tag, creds=creds)
        if quota and callable(on_quota):
            try:
                on_quota(dict(quota))
            except Exception:
                pass
        total_min = int(quota.get("total_minutes") or 0)
        has_card = bool(quota.get("has_play_card"))
        if quota and total_min <= 0 and not has_card:
            self._set_error("云·绝区零剩余时长不足（0 分钟），无法启动")
            raise RuntimeError("no_playtime: 云·绝区零剩余时长为 0 分钟，请先补充免费时长或邦邦点")

        # 2. Maintenance / status check
        st_res = self._cg_api("POST", "/dispatcher/api/statusCheck", headers, {"biz_key": NAP_GAME_BIZ})
        if int(st_res.get("retcode", -1)) != 0:
            raise RuntimeError(f"云·绝区零状态检查失败: {st_res.get('message')}")
        maint = (st_res.get("data") or {}).get("maintenance_info")
        if maint:
            raise RuntimeError(f"云·绝区零服务器维护中: {maint}")

        # 3. Node selection (listPingServer + getNodesInfo)
        r_ping = self._cg_api(
            "POST",
            "/dispatcher/api/listPingServer",
            headers,
            {"biz_key": NAP_GAME_BIZ, "ext_data": json.dumps({"platform": 1})},
        )
        servers = decode_ping_servers((r_ping.get("data") or {}).get("sdk_param", ""))
        ping_list = [
            {
                "ping_server_id": int(s.get("ping_server_id", 0)),
                "rtt": 20,
                "loss": 0,
                "node_id": str(s.get("node_id", "")),
                "region_id": str(s.get("region_id", "")),
            }
            for s in servers
        ]
        r_nodes = self._cg_api(
            "POST",
            "/dispatcher/api/getNodesInfo",
            headers,
            {
                "biz_key": NAP_GAME_BIZ,
                "node": json.dumps({"bandwidth": 50, "ping_results": ping_list}, separators=(",", ":")),
                "speed_client_type": 7,
            },
        )
        nodes = (r_nodes.get("data") or {}).get("nodes") or []
        if not nodes:
            raise RuntimeError(f"未获取到可用云·绝区零调度节点: {r_nodes}")
        best = next((n for n in nodes if n.get("recommend")), nodes[0])
        node_id = str(best.get("node_id") or "")
        regions = list(best.get("region_ids") or [])

        # 4. preDispatchVerify
        pre_sp = {
            "biz_key": NAP_GAME_BIZ,
            "node_id": node_id,
            "regions": json.dumps(regions, ensure_ascii=False, separators=(",", ":")),
        }
        r_pre = self._cg_api(
            "POST",
            "/dispatcher/api/preDispatchVerify",
            headers,
            {**pre_sp, "regions": regions, "sign": sign_mihoyo_hmac(pre_sp, NAP_DISPATCHER_APP_KEY)},
        )
        if int(r_pre.get("retcode", -1)) != 0:
            raise RuntimeError(f"preDispatchVerify 失败: retcode={r_pre.get('retcode')} {r_pre.get('message')}")
        pre_data = r_pre.get("data") or {}
        q_norm = pre_data.get("queue_info") or {}
        norm_len = int(q_norm.get("queue_len") or 0)
        eff_use_paid = self.use_paid_time if use_paid_time is None else bool(use_paid_time)
        has_wallet_time = (
            int(quota.get("coin_num") or 0) >= 10
            or int(quota.get("paid_minutes") or 0) > 0
            or has_card
        )
        if eff_use_paid and not has_wallet_time:
            logger.warning(
                "Cloud ZZZ 用户选择优先使用钱包时长，但当前无可用邦邦点/畅玩卡，自动回退免费队列"
            )
        use_coin = eff_use_paid and has_wallet_time
        queue_type = "coin" if use_coin else ""
        logger.info(
            "Cloud ZZZ dispatch node=%s regions=%s normal_queue=%d use_paid=%s queue_type=%r",
            node_id,
            regions,
            norm_len,
            eff_use_paid,
            queue_type,
        )

        # 5. paasDispatch
        parts = self.resolution.lower().split("x", 1)
        width = int(parts[0]) if parts and parts[0].isdigit() else 1920
        height = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1080
        di_obj = {
            "operationSystem": "Windows 10",
            "deviceName": "DESKTOP-CLOUD",
            "deviceModel": "PC",
            "graphicsDeviceName": "PC",
            "graphicsDeviceType": "Direct3D11",
            "graphicsDeviceVendor": "NVIDIA",
            "graphicsDeviceVersion": "Direct3D 11.0",
            "graphicsMemorySize": 8192,
            "processorCount": os.cpu_count() or 4,
            "processorFrequency": 3000,
            "processorType": "x86_64",
            "systemMemorySize": 16384,
            "safeArea": f"0,0,{width},{height}",
            "DeviceSoC": "unknown",
            "serial_number": f"{creds.device_id}_{creds.aid}",
        }
        di_b64 = base64.b64encode(json.dumps(di_obj, separators=(",", ":")).encode("utf-8")).decode("ascii")
        user_data_str = json.dumps(
            {"dpi": 96, "w": width, "h": height, "lang": "zh-CN", "di": di_b64},
            separators=(",", ":"),
        )
        disp_sp = {
            "bit_rate": self.bit_rate,
            "biz_key": NAP_GAME_BIZ,
            "cmd_line": "",
            "codec_type": 1,  # H.264
            "env": "2",
            "ext_data": "",
            "fps": self.fps,
            "node_id": node_id,
            "regions": json.dumps(regions, ensure_ascii=False, separators=(",", ":")),
            "resolution": self.resolution,
            "user_data": user_data_str,
        }
        disp_body = {
            "net_state": 4,
            "queue_type": queue_type,
            "sign": sign_mihoyo_hmac(disp_sp, NAP_DISPATCHER_APP_KEY),
            "using_new_cmd_line": True,
            "queue_switch": False,
            **disp_sp,
            "regions": regions,
        }
        r_disp = self._cg_api("POST", "/dispatcher/api/paasDispatch", headers, disp_body)
        if int(r_disp.get("retcode", -1)) != 0:
            raise RuntimeError(f"paasDispatch 失败: retcode={r_disp.get('retcode')} {r_disp.get('message')}")

        ddata = r_disp.get("data") or {}
        rc_str = str(ddata.get("result_code") or "").upper()
        finish_result = ddata.get("finish_result") or {}

        if rc_str == "QUEUED":
            qinfo = ddata.get("queue_info") or {}
            ticket = str(ddata.get("ticket") or qinfo.get("ticket") or "")
            if not ticket:
                raise RuntimeError(f"paasDispatch 排队但未返回 ticket: {ddata}")
            eff_timeout = self.max_queue_time if max_queue_time is None else max(0, int(max_queue_time))
            q_type_actual = str(qinfo.get("queue_type") or queue_type or "").strip()
            with self._lock:
                self._state = "queuing"
                self._active_ticket = ticket
                self._active_headers = headers
                self._queue_started_at = time.monotonic()
                self._queue_type = q_type_actual
                self._queue_max_time = eff_timeout
                self._queue_node_name = str(qinfo.get("node_name") or "").strip()
                self._last_queue_info = dict(qinfo)
            queue_succeeded = False
            try:
                finish_result = self._poll_dispatch_queue(
                    headers,
                    ticket,
                    stop_event=stop_event,
                    max_queue_time=eff_timeout,
                )
                queue_succeeded = True
            finally:
                with self._lock:
                    self._active_ticket = ""
                    self._queue_started_at = 0.0
                    self._queue_type = ""
                    self._queue_max_time = 0
                    self._queue_node_name = ""
                    self._last_queue_info = {}
                    if self._state == "queuing":
                        self._state = "connecting" if queue_succeeded else "idle"

        raw_sdk_param = str(finish_result.get("sdk_param") or "")
        if not raw_sdk_param:
            raise RuntimeError(f"paasDispatch 响应缺少 finish_result.sdk_param: {finish_result}")
        sdk = decode_sdk_start_game_params(raw_sdk_param)

        # 6. Open native WebRTC session in cgm-webrtc (terminal_type=1, sdk_version=6.3.0.25)
        mihoyo_cfg: dict[str, Any] = {
            "ws_url": sdk.get("game_server_wss_url", ""),
            "game_token": sdk.get("token", ""),
            "aid": str(creds.aid or creds.open_id),
            "sdk_version": self.sdk_version,
            "terminal_type": self.terminal_type,
            "sid": sdk.get("sid", ""),
            "pod_id": sdk.get("pod_id", ""),
            "game_svr_addr": sdk.get("game_svr_addr", ""),
            "rtc_udp_port": int(sdk.get("rtc_udp_port") or 0),
            "control_channel_url": sdk.get("game_control_channel_url", ""),
            "additional_control_channel_urls": sdk.get("additional_control_channel_urls", []),
            "combo_login_result": creds.combo_login_result,
            "device_id": creds.device_id,
            "app_id": creds.app_id or NAP_APP_ID,
            "channel_id": creds.channel_id or NAP_CHANNEL_ID,
            "open_id": creds.open_id,
            "combo_token": creds.combo_token,
            "auto_accept_agreement": True,
            "bitrate_multiplier": 1.875,
        }
        create_res = self._sidecar().create_session(
            {
                "game_id": "zzz",
                "account_tag": tag,
                "protocol": "mihoyo",
                "width": width,
                "height": height,
                "enable_audio": True,
                "mihoyo": mihoyo_cfg,
            }
        )
        session_id = str(create_res.get("session_id") or "")
        if not session_id:
            raise CloudStreamUnavailableError(f"cgm-webrtc 未返回 session_id: {create_res}")

        with self._lock:
            self._active_session_id = session_id
            self._active_account_tag = tag
            self._active_headers = headers
            self._state = "connecting"

        # Wait up to 25s for first decoded video frame
        deadline = time.monotonic() + 25.0
        last_st: dict[str, Any] = {}
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                self.stop_stream()
                raise RuntimeError("任务已取消")
            last_st = self._sidecar().get_status(session_id)
            st_name = str(last_st.get("state") or "").lower()
            if st_name == "streaming" and int(last_st.get("frame_seq") or 0) > 0:
                with self._lock:
                    self._state = "streaming"
                logger.info(
                    "Cloud ZZZ stream ready: session=%s %sx%s fps=%.1f",
                    session_id,
                    last_st.get("width"),
                    last_st.get("height"),
                    float(last_st.get("fps") or 0),
                )
                return {"session_id": session_id, "status": last_st, "cloud_quota": quota}
            if st_name in ("ended", "error"):
                err_msg = str(last_st.get("last_error") or last_st.get("ended_reason") or st_name)
                self.stop_stream()
                raise CloudStreamUnavailableError(f"云·绝区零流启动失败: {err_msg}")
            time.sleep(0.5)

        self.stop_stream()
        raise CloudStreamUnavailableError(f"等待云·绝区零首帧超时 (last_status={last_st})")

    def _poll_dispatch_queue(
        self,
        headers: dict[str, str],
        ticket: str,
        *,
        stop_event: threading.Event | None = None,
        max_queue_time: int | None = None,
    ) -> dict[str, Any]:
        eff_timeout = self.max_queue_time if max_queue_time is None else max(0, int(max_queue_time))
        deadline = (time.monotonic() + float(eff_timeout)) if eff_timeout > 0 else float("inf")
        start_ts = time.monotonic()
        last_log_ts = 0.0
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                self._leave_queue(headers, ticket)
                raise RuntimeError("排队已取消")
            t_sp = {"biz_key": NAP_GAME_BIZ, "ticket": ticket}
            r_ti = self._cg_api(
                "POST",
                "/dispatcher/api/getDispatchTicketInfo",
                headers,
                {**t_sp, "sign": sign_mihoyo_hmac(t_sp, NAP_DISPATCHER_APP_KEY)},
            )
            tdata = r_ti.get("data") or {}
            ts = str(tdata.get("ticket_status") or "").upper()
            with self._lock:
                self._last_queue_info = dict(tdata)
                nested_q = tdata.get("queue_info") if isinstance(tdata.get("queue_info"), dict) else {}
                if nested_q.get("node_name"):
                    self._queue_node_name = str(nested_q.get("node_name")).strip()
                if nested_q.get("queue_type"):
                    self._queue_type = str(nested_q.get("queue_type")).strip()
            if ts == "SUCCESS":
                a_sp = {"biz_key": NAP_GAME_BIZ, "ticket": ticket}
                self._cg_api(
                    "POST",
                    "/dispatcher/api/ackDispatchTicket",
                    headers,
                    {**a_sp, "sign": sign_mihoyo_hmac(a_sp, NAP_DISPATCHER_APP_KEY)},
                )
                return tdata.get("finish_result") or {}
            if ts in ("FAILED", "GAME_MAINTENANCE", "OP_KICK_OUT", "DEVICE_CONFLICT", "TIMEOUT"):
                raise RuntimeError(f"云·绝区零排队失败: {ts}")
            now_ts = time.monotonic()
            if (now_ts - last_log_ts) >= 15.0:
                last_log_ts = now_ts
                qs = self.get_queue_status()
                pos_str = str(qs["position"]) if qs.get("position") is not None else "?"
                tot_str = str(qs["total"]) if qs.get("total") is not None else "?"
                branch_str = str(qs["branch_queue_len"]) if qs.get("branch_queue_len") is not None else "?"
                if qs.get("wait_minutes") is not None:
                    wait_str = f"{qs['wait_minutes']}m"
                elif qs.get("wait_seconds") is not None:
                    wait_str = f"{qs['wait_seconds']}s"
                else:
                    wait_str = "?"
                logger.info(
                    "Cloud ZZZ 排队中 status=%s rank=%s/%s branch=%s wait=%s elapsed=%ds/%s",
                    ts or "QUEUED",
                    pos_str,
                    tot_str,
                    branch_str,
                    wait_str,
                    int(now_ts - start_ts),
                    f"{eff_timeout}s" if eff_timeout > 0 else "unlimited",
                )
            if stop_event is not None:
                stop_event.wait(2.5)
            else:
                time.sleep(2.5)

        self._leave_queue(headers, ticket)
        raise RuntimeError(f"云·绝区零排队超时 ({eff_timeout}s)")

    def _leave_queue(self, headers: dict[str, str], ticket: str) -> None:
        if not ticket or not headers:
            return
        try:
            l_sp = {"biz_key": NAP_GAME_BIZ, "ticket": ticket}
            self._cg_api(
                "POST",
                "/dispatcher/api/leaveDispatchQueue",
                headers,
                {**l_sp, "sign": sign_mihoyo_hmac(l_sp, NAP_DISPATCHER_APP_KEY), "leave_type": 0},
            )
        except Exception as exc:
            logger.debug("leaveDispatchQueue failed: %s", exc)

    def stop_stream(self) -> None:
        with self._lock:
            sid = self._active_session_id
            ticket = self._active_ticket
            headers = dict(self._active_headers)
            self._active_session_id = ""
            self._active_ticket = ""
            self._queue_started_at = 0.0
            self._queue_type = ""
            self._queue_max_time = 0
            self._queue_node_name = ""
            self._last_queue_info = {}
            self._state = "idle"
        if ticket and headers:
            self._leave_queue(headers, ticket)
        if sid and self.sidecar_url:
            try:
                self._sidecar().delete_session(sid)
            except Exception as exc:
                logger.debug("delete_session(%s) failed: %s", sid, exc)

    def get_queue_status(self) -> dict[str, Any]:
        with self._lock:
            if self._state != "queuing":
                return {}
            raw = dict(self._last_queue_info)
            started_at = self._queue_started_at
            qtype = self._queue_type
            max_q_time = self._queue_max_time
            node_name = self._queue_node_name

        qinfo = raw.get("queue_info") if isinstance(raw.get("queue_info"), dict) else raw
        position = _pick_non_negative_int(
            qinfo.get("queue_rank"),
            qinfo.get("queue_pos"),
            qinfo.get("rank"),
            qinfo.get("position"),
            qinfo.get("queue_position"),
            raw.get("queue_rank"),
            raw.get("queue_pos"),
            raw.get("rank"),
            raw.get("position"),
        )
        total = _pick_non_negative_int(
            qinfo.get("queue_length"),
            qinfo.get("queue_len"),
            qinfo.get("total"),
            qinfo.get("queue_total"),
            raw.get("queue_length"),
            raw.get("queue_len"),
            raw.get("total"),
        )
        branch_len = _pick_non_negative_int(
            qinfo.get("branch_queue_len"),
            raw.get("branch_queue_len"),
        )
        if (total is None or total <= 0) and branch_len is not None and branch_len > 0:
            total = branch_len

        wait_minutes = _pick_non_negative_int(
            qinfo.get("waiting_time_min"),
            raw.get("waiting_time_min"),
        )
        wait_seconds = _pick_non_negative_int(
            qinfo.get("wait_time"),
            qinfo.get("estimated_wait_time"),
            qinfo.get("wait_seconds"),
            raw.get("wait_time"),
            raw.get("estimated_wait_time"),
            raw.get("wait_seconds"),
        )
        if wait_seconds is None and wait_minutes is not None:
            wait_seconds = wait_minutes * 60

        resolved_node = str(qinfo.get("node_name") or raw.get("node_name") or node_name or "").strip()
        resolved_qtype = str(qinfo.get("queue_type") or raw.get("queue_type") or qtype or "").strip()
        qtype_label = "钱包优先队列" if resolved_qtype == "coin" else "免费队列"
        elapsed_seconds = max(0, int(time.monotonic() - started_at)) if started_at > 0 else 0
        ticket_status = str(raw.get("ticket_status") or "QUEUEING").strip().upper()

        return {
            "queuing": True,
            "ticket_status": ticket_status,
            "queue_type": resolved_qtype,
            "queue_type_label": qtype_label,
            "node_name": resolved_node,
            "position": position,
            "total": total,
            "branch_queue_len": branch_len,
            "wait_minutes": wait_minutes,
            "wait_seconds": wait_seconds,
            "elapsed_seconds": elapsed_seconds,
            "max_queue_time": int(max_q_time),
        }

    def format_queue_message(self) -> str:
        qs = self.get_queue_status()
        if not qs:
            return ""
        qlabel = str(qs.get("queue_type_label") or "免费队列")
        node_part = f" · 节点 {qs['node_name']}" if qs.get("node_name") else ""
        lines = [f"⏳ [绝区零] 正在云端排队中（{qlabel}{node_part}），暂未进入游戏画面"]

        pos = qs.get("position")
        total = qs.get("total")
        branch_len = qs.get("branch_queue_len")
        pos_parts: list[str] = []
        if pos is not None and total is not None and total > 0:
            pos_parts.append(f"当前排位：第 {pos} 位 / 共 {total} 人")
        elif pos is not None:
            pos_parts.append(f"当前排位：第 {pos} 位")
        elif total is not None and total > 0:
            pos_parts.append(f"当前队列人数：{total} 人")
        if branch_len is not None and branch_len > 0 and branch_len != total:
            pos_parts.append(f"总队列：{branch_len} 人")
        if pos_parts:
            lines.append(" | ".join(pos_parts))

        time_parts: list[str] = []
        wait_min = qs.get("wait_minutes")
        wait_sec = qs.get("wait_seconds")
        if wait_min is not None:
            time_parts.append("预计等待：约 <1 分钟" if wait_min <= 0 else f"预计等待：约 {wait_min} 分钟")
        elif wait_sec is not None and wait_sec > 0:
            time_parts.append(f"预计等待：约 {_format_duration_zh(wait_sec)}")
        elapsed = int(qs.get("elapsed_seconds") or 0)
        time_parts.append(f"已等待：{_format_duration_zh(elapsed)}")
        max_q = int(qs.get("max_queue_time") or 0)
        if max_q > 0:
            time_parts.append(f"超时上限：{_format_duration_zh(max_q)}")
        if time_parts:
            lines.append(" | ".join(time_parts))
        return "\n".join(lines)

    def is_stream_active(self) -> bool:
        with self._lock:
            return bool(self._active_session_id)

    def get_session_id(self) -> str:
        with self._lock:
            return self._active_session_id

    def send_input(self, cmd: dict[str, Any]) -> dict[str, Any]:
        sid = self.get_session_id()
        if not sid:
            raise CloudStreamUnavailableError("云·绝区零流未连接")
        return self._sidecar().send_input(sid, cmd)

    def fetch_bgr_frame(self, *, timeout_ms: int = 3000) -> tuple[bytes, int, int, int]:
        sid = self.get_session_id()
        if not sid:
            raise CloudStreamUnavailableError("云·绝区零流未连接")
        return self._sidecar().fetch_bgr_frame(sid, timeout_ms=timeout_ms)

    def fetch_jpeg_frame(self, *, quality: int = 80, max_width: int = 0) -> bytes:
        sid = self.get_session_id()
        if not sid:
            raise CloudStreamUnavailableError("云·绝区零流未连接")
        return self._sidecar().fetch_jpeg_frame(sid, quality=quality, max_width=max_width)

    def get_status(self, account_tag: str = "default") -> dict[str, Any]:
        tag = sanitize_account_tag(account_tag)
        creds = self.store.load(tag)
        logged_in = bool(creds and creds.is_valid())
        with self._lock:
            sid = self._active_session_id
            st = self._state
            err = self._last_error
            quota = dict(self._last_quota)
            qinfo = dict(self._last_queue_info)

        sidecar_status: dict[str, Any] = {}
        if sid and self.sidecar_url:
            try:
                sidecar_status = self._sidecar().get_status(sid)
                s_name = str(sidecar_status.get("state") or "").lower()
                if s_name in ("ended", "error"):
                    with self._lock:
                        self._active_session_id = ""
                        self._state = "idle"
                    st = s_name
            except Exception as exc:
                err = str(exc)

        if not quota and st != "queuing" and logged_in and creds is not None:
            quota = self.fetch_wallet_quota(tag, creds=creds)

        queue_status = self.get_queue_status()
        queue_message = self.format_queue_message() if queue_status else ""

        return {
            "transport_mode": "native",
            "account_tag": tag,
            "logged_in": logged_in,
            "aid": creds.aid if creds else "",
            "state": st,
            "queuing": bool(queue_status),
            "connected": bool(sid and str(sidecar_status.get("state") or "").lower() == "streaming"),
            "session_id": sid,
            "sidecar": sidecar_status,
            "cloud_quota": quota,
            "queue_info": qinfo,
            "queue_status": queue_status,
            "queue_message": queue_message,
            "last_error": err,
        }

    def _set_error(self, msg: str) -> None:
        with self._lock:
            self._last_error = msg
            self._state = "error"
