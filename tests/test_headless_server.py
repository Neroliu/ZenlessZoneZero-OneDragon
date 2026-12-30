"""Unit tests for ZenlessZoneZero-OneDragon zero-invasion headless cloud server."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_string(field_num: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def _pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _pb_bytes(field_num: int, raw: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def test_linux_compat_installs_win32_shims() -> None:
    from plugins.headless_server.linux_compat import install_linux_compat

    install_linux_compat()
    if sys.platform != "win32":
        import ctypes
        import win32api
        import win32gui

        assert hasattr(ctypes, "windll")
        assert hasattr(win32gui, "FindWindow")
        assert hasattr(win32api, "GetSystemMetrics")


def test_native_stream_signing_protobuf_and_wallet() -> None:
    from plugins.headless_server.native_stream import (
        NAP_DISPATCHER_APP_KEY,
        decode_ping_servers,
        decode_sdk_start_game_params,
        parse_wallet_to_cloud_quota,
        sign_mihoyo_hmac,
    )

    sig = sign_mihoyo_hmac({"biz_key": "nap_cn", "ticket": "abc"}, NAP_DISPATCHER_APP_KEY)
    assert len(sig) == 64
    assert sig == sign_mihoyo_hmac({"ticket": "abc", "biz_key": "nap_cn"}, NAP_DISPATCHER_APP_KEY)

    # Protobuf SDKStartGameParams decoding (miHoYo field numbers 1..18)
    pb_sdk = (
        _pb_string(1, "sid_999")
        + _pb_string(2, "ca_1")
        + _pb_string(3, "pod_42")
        + _pb_string(4, "tok_test_123")
        + _pb_string(8, "10.0.0.1")
        + _pb_varint(9, 45678)
        + _pb_string(11, "wss://example.mihoyo.com:12345/rtc")
        + _pb_string(14, "wss://rmq.example.mihoyo.com/ctrl")
        + _pb_string(15, "wss://rmq2.example.mihoyo.com/ctrl")
    )
    decoded = decode_sdk_start_game_params(base64.b64encode(pb_sdk).decode("ascii"))
    assert decoded["token"] == "tok_test_123"
    assert decoded["game_server_wss_url"] == "wss://example.mihoyo.com:12345/rtc"
    assert decoded["sid"] == "sid_999"
    assert decoded["pod_id"] == "pod_42"
    assert decoded["game_svr_addr"] == "10.0.0.1"
    assert decoded["rtc_udp_port"] == 45678
    assert decoded["game_control_channel_url"] == "wss://rmq.example.mihoyo.com/ctrl"
    assert decoded["additional_control_channel_urls"] == ["wss://rmq2.example.mihoyo.com/ctrl"]

    # Protobuf ping server list decoding
    srv_msg = (
        _pb_varint(1, 7)
        + _pb_string(2, "1.2.3.4:9000")
        + _pb_string(3, "上海")
        + _pb_string(4, "cn-sh")
        + _pb_string(7, "node_sh")
    )
    servers = decode_ping_servers(base64.b64encode(_pb_bytes(1, srv_msg)).decode("ascii"))
    assert len(servers) == 1
    assert servers[0]["ping_server_id"] == 7
    assert servers[0]["node_id"] == "node_sh"

    # Wallet quota parsing
    q = parse_wallet_to_cloud_quota(
        {
            "free_time": {"free_time": "180"},
            "coin": {"coin_num": "500"},
            "play_card": {"short_msg": "有效"},
        }
    )
    assert q["checked"] is True
    assert q["has_pass"] is True
    assert q["pass_name"] == "畅玩卡"
    assert q["remaining_minutes"] == 230
    assert "免费 180 分钟" in q["remaining_text"]
    assert q["free_minutes"] == 180
    assert q["coin_num"] == 500
    assert q["paid_minutes"] == 50
    assert q["has_play_card"] is True
    assert q["exhausted"] is False

    q_empty = parse_wallet_to_cloud_quota(
        {
            "free_time": {"free_time": "0"},
            "coin": {"coin_num": "0"},
            "play_card": {"short_msg": "已过期", "remaining_sec": "0"},
        }
    )
    assert q_empty["total_minutes"] == 0
    assert q_empty["has_pass"] is False
    assert q_empty["has_play_card"] is False
    assert q_empty["exhausted"] is True


def test_session_store_roundtrip(tmp_path: Path) -> None:
    from plugins.headless_server.native_stream import ZzzCloudSessionCreds, ZzzNativeSessionStore

    store = ZzzNativeSessionStore(tmp_path)
    creds = ZzzCloudSessionCreds(
        account_tag="user 01!",
        aid="123456",
        open_id="123456",
        combo_token="secret_combo",
        device_id="dev-uuid",
    )
    store.save(creds)
    loaded = store.load("user 01!")
    assert loaded is not None
    assert loaded.aid == "123456"
    assert loaded.combo_token == "secret_combo"
    assert loaded.is_valid()
    assert store.delete("user 01!") is True
    assert store.load("user 01!") is None


def test_task_catalog_chinese_config_crud(tmp_path: Path) -> None:
    from plugins.headless_server.task_catalog import ZzzTaskCatalog

    cat = ZzzTaskCatalog(tmp_path)
    cat.ensure_default_group_exists()

    tasks = cat.list_tasks()
    ids = [t["id"] for t in tasks]
    assert "one_dragon" in ids
    assert "charge_plan" in ids
    assert "suibian_temple" in ids
    assert all(t["name"] and t["group"] for t in tasks)

    # Toggle one_dragon subapp
    od_cfg = cat.get_task_config("one_dragon")
    assert od_cfg["name"] == "一条龙"
    assert od_cfg["values"]["enable_daily_signin"] is True
    assert od_cfg["values"]["enable_lost_void"] is False

    updated_od = cat.update_task_config("one_dragon", {"enable_lost_void": True, "enable_email": False})
    assert updated_od["values"]["enable_lost_void"] is True
    assert updated_od["values"]["enable_email"] is False

    # Update charge_plan and reset
    cp = cat.update_task_config(
        "charge_plan",
        {"loop": False, "restore_charge": "使用储蓄电量", "double_reward": True},
    )
    assert cp["values"]["loop"] is False
    assert cp["values"]["restore_charge"] == "使用储蓄电量"
    assert cp["values"]["double_reward"] is True

    cp_reset = cat.reset_task_config("charge_plan")
    assert cp_reset["values"]["loop"] is True
    assert cp_reset["values"]["restore_charge"] == "不使用"

    # Redemption codes
    rc = cat.update_task_config("redemption_code", {"codes": ["ZZZFREE100", "ZENLESSGIFT"]})
    assert rc["values"]["codes"] == ["ZZZFREE100", "ZENLESSGIFT"]

    # RandomPlay & Coffee transport_point defaults match upstream OneDragon enums (with spaces around '-')
    rp_cfg = cat.get_task_config("random_play")
    assert rp_cfg["values"]["transport_point"] == "录像店 - 柜台"
    rp_legacy = cat.update_task_config("random_play", {"transport_point": "六分街-录像店"})
    assert rp_legacy["values"]["transport_point"] == "录像店 - 柜台"

    cf_cfg = cat.get_task_config("coffee")
    assert cf_cfg["values"]["transport_point"] == "六分街 - 咖啡店"
    cf_legacy = cat.update_task_config("coffee", {"transport_point": "六分街-咖啡店"})
    assert cf_legacy["values"]["transport_point"] == "六分街 - 咖啡店"

    # Legacy YAML value on disk auto-normalizes on read and in-place migration
    rp_yml = tmp_path / "config" / "01" / "one_dragon" / "random_play.yml"
    rp_yml.parent.mkdir(parents=True, exist_ok=True)
    rp_yml.write_text("transport_point: '澄辉坪-录像店营业点'\n", encoding="utf-8")
    rp_reloaded = cat.get_task_config("random_play")
    assert rp_reloaded["values"]["transport_point"] == "澄辉坪 - 录像店营业点"
    assert cat.migrate_legacy_configs() == 1
    assert "澄辉坪 - 录像店营业点" in rp_yml.read_text(encoding="utf-8")


def test_ensure_entered_game_skips_in_world_and_runs_on_title(tmp_path: Path) -> None:
    import types
    import numpy as np

    from plugins.headless_server.runtime import HeadlessRuntime

    rt = HeadlessRuntime(
        repo_root=tmp_path,
        data_dir=tmp_path / "userdata",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )

    class _FakeRes:
        def __init__(self, is_success: bool, status: str = "") -> None:
            self.is_success = is_success
            self.status = status

    clicks: list[tuple[int, int]] = []
    screen_seq: list[str | None] = ["大世界-普通"]

    class _FakeEnterGame:
        def __init__(self, ctx, switch: bool = False) -> None:
            self.ctx = ctx
            self.switch = switch

        def check_and_update_current_screen(self, screen, screen_name_list=None):
            return screen_seq.pop(0) if len(screen_seq) > 1 else screen_seq[0]

        def check_game_data_updated(self, screen, back_to_check_screen: bool = False):
            return None

        def round_by_find_area(self, screen, screen_name: str, area_name: str):
            return _FakeRes(False)

        def is_gray_loading_screen(self, screen) -> bool:
            return False

        def check_enter_click_status_text(self, screen, include_enter_click: bool = False):
            return None, None

        def check_screen_to_interact(self, screen):
            return None

        def match_login_error(self, screen):
            return None

    fake_mod = types.ModuleType("zzz_od.operation.enter_game.enter_game")
    fake_mod.EnterGame = _FakeEnterGame  # type: ignore[attr-defined]

    class _FakePoint:
        def __init__(self, x: int, y: int) -> None:
            self.x = x
            self.y = y

    fake_point_mod = types.ModuleType("one_dragon.base.geometry.point")
    fake_point_mod.Point = _FakePoint  # type: ignore[attr-defined]

    class _FakeCtx:
        class controller:
            @staticmethod
            def get_screenshot():
                return np.zeros((1080, 1920, 3), dtype=np.uint8)

            @staticmethod
            def click(pos):
                clicks.append((pos.x, pos.y))
                return True

            @staticmethod
            def btn_tap(key: str):
                return True

    with mock.patch.dict(
        sys.modules,
        {
            "one_dragon": types.ModuleType("one_dragon"),
            "one_dragon.base": types.ModuleType("one_dragon.base"),
            "one_dragon.base.geometry": types.ModuleType("one_dragon.base.geometry"),
            "one_dragon.base.geometry.point": fake_point_mod,
            "zzz_od": types.ModuleType("zzz_od"),
            "zzz_od.operation": types.ModuleType("zzz_od.operation"),
            "zzz_od.operation.enter_game": types.ModuleType("zzz_od.operation.enter_game"),
            "zzz_od.operation.enter_game.enter_game": fake_mod,
        },
    ), mock.patch.object(rt._stop_event, "wait", return_value=False):
        # 1. Already in big world -> returns immediately without clicking
        screen_seq[:] = ["大世界-普通"]
        ok, err = rt._ensure_entered_game(_FakeCtx(), "r1")
        assert ok is True
        assert err == ""
        assert clicks == []

        # 2. Cloud ZZZ blank TV title screen -> clicks (960, 940), next frame is in big world
        screen_seq[:] = [None, "大世界-普通"]
        ok, err = rt._ensure_entered_game(_FakeCtx(), "r2")
        assert ok is True
        assert err == ""
        assert clicks == [(960, 940)]

        # 3. Stop event cancels cleanly
        rt._stop_event.set()
        screen_seq[:] = [None]
        ok, err = rt._ensure_entered_game(_FakeCtx(), "r3")
        rt._stop_event.clear()
        assert ok is False
        assert "手动停止" in err


def test_execute_single_od_app_uses_run_context(tmp_path: Path) -> None:
    from plugins.headless_server.runtime import HeadlessRuntime

    rt = HeadlessRuntime(
        repo_root=tmp_path,
        data_dir=tmp_path / "userdata",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )

    seen: list[tuple[str, int, str]] = []

    class _FakeRes:
        success = True
        status = "全部领取完成"

    class _FakeApp:
        def execute(self):
            return _FakeRes()

    class _FakeRunCtx:
        current_app_id = None
        current_instance_idx = None
        current_group_id = None
        current_application = None

        def is_app_registered(self, app_id: str) -> bool:
            return app_id == "email"

        def get_application(self, app_id: str, instance_idx: int, group_id: str):
            seen.append((app_id, instance_idx, group_id))
            return _FakeApp()

    class _FakeCtx:
        current_instance_idx = 1
        run_context = _FakeRunCtx()

    ok, err = rt._execute_single_od_app(_FakeCtx(), "email")
    assert ok is True
    assert err == "全部领取完成"
    assert seen == [("email", 1, "one_dragon")]
    assert _FakeCtx.run_context.current_app_id is None

    ok2, err2 = rt._execute_single_od_app(_FakeCtx(), "unknown_app")
    assert ok2 is False
    assert "未在 OneDragon 中找到应用" in err2


def test_cloud_controller_rgb_screenshot_and_inputs() -> None:
    import numpy as np

    from plugins.headless_server.linux_compat import install_linux_compat

    install_linux_compat()
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    from plugins.headless_server.cloud_controller import CloudZzzController

    sent: list[dict] = []

    class _FakeCloudClient:
        def is_stream_active(self) -> bool:
            return True

        def fetch_bgr_frame(self, *, timeout_ms: int = 3000):
            # 1920x1080 image in BGR: B=10, G=20, R=200
            arr = np.zeros((1080, 1920, 3), dtype=np.uint8)
            arr[:, :, 0] = 10
            arr[:, :, 1] = 20
            arr[:, :, 2] = 200
            return arr.tobytes(), 1920, 1080, 1

        def send_input(self, cmd: dict):
            sent.append(cmd)
            return {"ok": True}

    class _FakeGameConfig:
        win_title = "绝区零"
        win_title_other = ""
        key_press_time = 0.02

        def get_action_keys(self, _mode: str = "keyboard"):
            return {}

        def get_gamepad_action_keys(self):
            return {}

    ctrl = CloudZzzController(
        cloud_client=_FakeCloudClient(),
        game_config=_FakeGameConfig(),
        standard_width=1920,
        standard_height=1080,
    )
    rgb = ctrl.get_screenshot()
    assert rgb.shape == (1080, 1920, 3)
    # Must be RGB (R=200, G=20, B=10) matching GdiScreencapperBase
    assert tuple(rgb[0, 0].tolist()) == (200, 20, 10)

    from one_dragon.base.geometry.point import Point

    assert ctrl.click(pos=Point(960, 540), press_time=0.0) is True
    assert sent[0]["op"] == "mouse_click"
    assert sent[0]["button"] == "left"
    assert sent[0]["x"] == pytest.approx(0.5)
    assert sent[0]["y"] == pytest.approx(0.5)
    assert sent[0]["has_pos"] is True

    sent.clear()
    ctrl.btn_tap("space")
    assert sent == [{"op": "key_press", "key": "Space", "hold_ms": 25}]

    sent.clear()
    ctrl.move_mouse_relative(15, -8)
    assert sent == [{"op": "mouse_move_rel", "dx": 15.0, "dy": -8.0}]


def test_headless_api_service_auth_and_endpoints(tmp_path: Path) -> None:
    from plugins.headless_server.runtime import HeadlessRuntime
    from plugins.headless_server.server import STATIC_INDEX_PATH, HeadlessApiService

    rt = HeadlessRuntime(
        repo_root=tmp_path,
        data_dir=tmp_path / "userdata",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    svc = HeadlessApiService(rt, access_token="test-secret-token")

    # Health is unauthenticated
    st, body = svc.handle_json("GET", "/api/health")
    assert st == 200
    assert body["success"] is True
    assert body["data"]["game_id"] == "zzz"
    assert body["data"]["transport_mode"] == "native"

    # Protected route requires token
    st, body = svc.handle_json("GET", "/api/tasks")
    assert st == 401
    assert body["success"] is False

    # Authorized GET /api/tasks
    hdr = "Bearer test-secret-token"
    st, body = svc.handle_json("GET", "/api/tasks", auth_header=hdr)
    assert st == 200
    assert body["success"] is True
    assert any(t["id"] == "one_dragon" and t["name"] == "一条龙" for t in body["data"])

    # GET & PUT Chinese task config
    st, body = svc.handle_json("GET", "/api/tasks/coffee/config", auth_header=hdr)
    assert st == 200
    assert body["data"]["name"] == "咖啡店"
    assert body["data"]["fields"][0]["label"] == "咖啡店传送点"

    st, body = svc.handle_json(
        "PUT",
        "/api/tasks/coffee/config",
        body={"run_charge_plan_afterwards": True},
        auth_header=hdr,
    )
    assert st == 200
    assert body["data"]["values"]["run_charge_plan_afterwards"] is True

    # Settings update & read
    st, body = svc.handle_json(
        "PUT",
        "/api/settings",
        body={"cloud": {"app_version": "3.5.0", "fps": 30}},
        auth_header=hdr,
    )
    assert st == 200
    assert body["data"]["cloud"]["app_version"] == "3.5.0"
    assert body["data"]["cloud"]["fps"] == 30

    # Mocked QR start + PNG fetch
    with mock.patch.object(
        rt.cloud_client,
        "start_qr_login",
        return_value={
            "account_tag": "default",
            "ticket": "t1",
            "url": "https://user.mihoyo.com/qr?t=1",
            "status": "Created",
            "stage": "qr_ready",
            "logged_in": False,
            "qrcode_available": True,
        },
    ):
        st, body = svc.handle_json("POST", "/api/cloudgame/login/qrcode/start", body={}, auth_header=hdr)
        assert st == 200
        assert body["data"]["qr_available"] is True
        assert body["data"]["qr_link"] == "https://user.mihoyo.com/qr?t=1"

    # Chinese static Web Console exists
    assert STATIC_INDEX_PATH.is_file()
    html = STATIC_INDEX_PATH.read_text(encoding="utf-8")
    assert "绝区零一条龙" in html
    assert "任务配置" in html
    assert "扫码登录" in html


def test_main_headless_uses_rotating_file_handler(tmp_path: Path) -> None:
    import logging
    from logging.handlers import RotatingFileHandler

    import main_headless

    root_logger = logging.getLogger()
    orig_handlers = list(root_logger.handlers)
    try:
        root_logger.handlers.clear()
        main_headless._configure_logging("INFO", logs_dir=tmp_path)
        rotating = [h for h in root_logger.handlers if isinstance(h, RotatingFileHandler)]
        assert len(rotating) == 1
        assert rotating[0].maxBytes == 10 * 1024 * 1024
        assert rotating[0].backupCount == 5
        assert Path(rotating[0].baseFilename) == (tmp_path / "headless_server.log").resolve()
    finally:
        for h in list(root_logger.handlers):
            if h not in orig_handlers:
                h.close()
        root_logger.handlers[:] = orig_handlers


def test_cloudgameuid_login_session_handshake(tmp_path: Path) -> None:
    """Verify CloudGameUID zod登录 flow: start(purpose=login) -> login/status -> login/open -> stop(purpose=login)."""
    from plugins.headless_server.runtime import HeadlessRuntime
    from plugins.headless_server.server import HeadlessApiService

    rt = HeadlessRuntime(
        repo_root=tmp_path,
        data_dir=tmp_path / "userdata",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    svc = HeadlessApiService(rt, access_token="tok-login")
    hdr = "Bearer tok-login"

    # 1. start(purpose=login) must succeed for an unauthenticated account without starting WebRTC stream
    with mock.patch.object(rt.cloud_client, "start_stream", side_effect=AssertionError("must not start stream")):
        st, body = svc.handle_json(
            "POST",
            "/api/cloudgame/start",
            body={"account_tag": "zzz_user_01", "purpose": "login"},
            auth_header=hdr,
        )
        assert st == 200
        assert body["success"] is True
        assert body["data"]["purpose"] == "login"
        assert body["data"]["account_tag"] == "zzz_user_01"
        assert body["data"]["logged_in"] is False

    # 2. login/status without query param remembers the prepared account_tag
    st, body = svc.handle_json("GET", "/api/cloudgame/login/status", auth_header=hdr)
    assert st == 200
    assert body["data"]["account_tag"] == "zzz_user_01"
    assert body["data"]["logged_in"] is False

    # 3. login/open creates QR code for that account_tag
    with mock.patch.object(
        rt.cloud_client,
        "start_qr_login",
        return_value={
            "account_tag": "zzz_user_01",
            "ticket": "t-qr-1",
            "url": "https://user.mihoyo.com/qr?t=1",
            "status": "Created",
            "stage": "qr_ready",
            "logged_in": False,
            "qrcode_available": True,
        },
    ):
        st, body = svc.handle_json(
            "POST",
            "/api/cloudgame/login/open",
            body={"account_tag": "zzz_user_01", "force": False},
            auth_header=hdr,
        )
        assert st == 200
        assert body["data"]["qr_available"] is True

    # 4. stop(purpose=login) clears QR state without tearing down any active task stream
    with mock.patch.object(rt.cloud_client, "stop_stream", side_effect=AssertionError("must not stop task stream")):
        st, body = svc.handle_json(
            "POST",
            "/api/cloudgame/stop",
            body={"purpose": "login"},
            auth_header=hdr,
        )
        assert st == 200
        assert body["data"]["purpose"] == "login"


def test_queue_status_and_screenshot_notice_while_queuing(tmp_path: Path) -> None:
    """While Cloud ZZZ is queuing in paasDispatch, cloudgame/status, task/status and screenshot expose queue details."""
    import json as _json
    import time as _time

    from plugins.headless_server.runtime import HeadlessRuntime
    from plugins.headless_server.server import HeadlessApiService

    rt = HeadlessRuntime(
        repo_root=tmp_path,
        data_dir=tmp_path / "userdata",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    svc = HeadlessApiService(rt, access_token="tok-q")
    hdr = "Bearer tok-q"
    cc = rt.cloud_client

    # 1. Simulate entering paasDispatch QUEUED (flat queue_info with real miHoYo keys)
    with cc._lock:
        cc._state = "queuing"
        cc._queue_started_at = _time.monotonic() - 95
        cc._queue_type = ""
        cc._queue_max_time = 2400
        cc._queue_node_name = "华南节点"
        cc._last_queue_info = {
            "queue_rank": 128,
            "queue_length": 220,
            "branch_queue_len": 410,
            "waiting_time_min": 8,
            "node_name": "华南节点",
        }

    qs = cc.get_queue_status()
    assert qs["queuing"] is True
    assert qs["queue_type_label"] == "免费队列"
    assert qs["node_name"] == "华南节点"
    assert qs["position"] == 128
    assert qs["total"] == 220
    assert qs["branch_queue_len"] == 410
    assert qs["wait_minutes"] == 8
    assert qs["elapsed_seconds"] >= 90
    assert qs["max_queue_time"] == 2400

    msg = cc.format_queue_message()
    assert "免费队列" in msg
    assert "华南节点" in msg
    assert "第 128 位 / 共 220 人" in msg
    assert "总队列：410 人" in msg
    assert "预计等待：约 8 分钟" in msg
    assert "超时上限：40分钟" in msg

    # 2. Simulate getDispatchTicketInfo update (nested queue_info, wallet priority queue)
    with cc._lock:
        cc._queue_type = "coin"
        cc._last_queue_info = {
            "ticket_status": "QUEUEING",
            "queue_info": {
                "queue_rank": 3,
                "queue_length": 15,
                "branch_queue_len": 15,
                "waiting_time_min": 0,
            },
        }

    with mock.patch.object(cc, "fetch_wallet_quota", side_effect=AssertionError("must not block status on wallet HTTP")):
        st, body = svc.handle_json("GET", "/api/cloudgame/status", auth_header=hdr)
    assert st == 200
    assert body["data"]["state"] == "queuing"
    assert body["data"]["queuing"] is True
    assert body["data"]["queue_status"]["queue_type_label"] == "钱包优先队列"
    assert body["data"]["queue_status"]["position"] == 3
    assert body["data"]["queue_status"]["total"] == 15
    assert "钱包优先队列" in body["data"]["queue_message"]
    assert "第 3 位 / 共 15 人" in body["data"]["queue_message"]
    assert "约 <1 分钟" in body["data"]["queue_message"]

    # 3. GET /api/task/status and screenshot endpoint also surface queue details
    st_t, body_t = svc.handle_json("GET", "/api/task/status", auth_header=hdr)
    assert st_t == 200
    assert body_t["data"]["queuing"] is True
    assert "第 3 位 / 共 15 人" in body_t["data"]["queue_message"]

    code_ss, raw_ss, ctype_ss = svc.get_screenshot_bytes()
    assert code_ss == 404
    assert ctype_ss == "application/json"
    parsed_ss = _json.loads(raw_ss.decode("utf-8"))
    assert parsed_ss["success"] is False
    assert parsed_ss["data"]["state"] == "queuing"
    assert "第 3 位 / 共 15 人" in parsed_ss["message"]

    # 4. stop_stream resets queue state cleanly
    cc.stop_stream()
    assert cc.get_queue_status() == {}
    assert cc.format_queue_message() == ""


def test_charge_plan_default_plan_list_seeded_and_battery_h264_fallback(tmp_path: Path) -> None:
    """Verify charge_plan.yml always gets a default plan_list on partial updates and H.264 battery OCR fallback works."""
    import sys as _sys
    from types import SimpleNamespace
    import numpy as np
    import yaml

    from plugins.headless_server.runtime import install_cloud_vision_hooks
    from plugins.headless_server.task_catalog import ZzzTaskCatalog

    # 1. Partial update to charge_plan (e.g. toggling double_reward without touching plan_list)
    #    must still seed default plan_list into charge_plan.yml so OneDragon never gets empty plan_list!
    cat = ZzzTaskCatalog(tmp_path)
    cat.update_task_config("charge_plan", {"double_reward": True})
    yml_path = tmp_path / "config" / "01" / "one_dragon" / "charge_plan.yml"
    assert yml_path.is_file()
    doc = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
    assert doc["double_reward"] is True
    assert isinstance(doc.get("plan_list"), list) and len(doc["plan_list"]) >= 1
    assert doc["plan_list"][0]["category_name"] == "实战模拟室"

    # Also ensure_default_group_exists creates charge_plan.yml with loop=True and non-empty plan_list
    cat2 = ZzzTaskCatalog(tmp_path / "fresh")
    cat2.ensure_default_group_exists()
    doc2 = yaml.safe_load((tmp_path / "fresh" / "config" / "01" / "one_dragon" / "charge_plan.yml").read_text(encoding="utf-8"))
    assert doc2["loop"] is True
    assert isinstance(doc2.get("plan_list"), list) and len(doc2["plan_list"]) >= 1

    # 1b. Pre-existing charge_plan.yml with empty plan_list: [] (e.g. saved before default seeding)
    #     must be auto-healed by ensure_default_charge_plan_exists() and must NOT be wiped by PUT {"plan_list": []}!
    cat3 = ZzzTaskCatalog(tmp_path / "empty_existing")
    yml3 = tmp_path / "empty_existing" / "config" / "01" / "one_dragon" / "charge_plan.yml"
    yml3.parent.mkdir(parents=True, exist_ok=True)
    yml3.write_text(yaml.safe_dump({"loop": True, "plan_list": []}, allow_unicode=True), encoding="utf-8")
    cat3.migrate_legacy_configs()
    doc3 = yaml.safe_load(yml3.read_text(encoding="utf-8"))
    assert isinstance(doc3.get("plan_list"), list) and len(doc3["plan_list"]) >= 1

    # Explicit custom non-empty plan_list is preserved (and plan_times <= 0 sanitized to 1)
    custom_plan = [{"tab_name": "训练", "category_name": "区域巡防", "mission_type_name": "铁律与狂徒", "plan_times": 0}]
    cat3.update_task_config("charge_plan", {"plan_list": custom_plan})
    doc3b = yaml.safe_load(yml3.read_text(encoding="utf-8"))
    assert len(doc3b["plan_list"]) == 1
    assert doc3b["plan_list"][0]["category_name"] == "区域巡防"
    assert doc3b["plan_list"][0]["plan_times"] == 1

    # Subsequent PUT with empty plan_list: [] (e.g. stale CloudGameManager override) must keep existing valid plan_list
    cat3.update_task_config("charge_plan", {"plan_list": []})
    doc3c = yaml.safe_load(yml3.read_text(encoding="utf-8"))
    assert len(doc3c["plan_list"]) == 1
    assert doc3c["plan_list"][0]["category_name"] == "区域巡防"

    # 2. Cloud H.264 battery OCR fallback recovers (240, 1200, 5) when upstream '电量检测' returns empty
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    if src_dir not in _sys.path:
        _sys.path.insert(0, src_dir)

    img = np.zeros((1080, 1920, 3), dtype=np.uint8)
    # Paint H.264 near-white text pixels (RGB=(254, 255, 254), HSV=(60, 1, 255)) inside 以太电池 crop [1220:1770, 35:110]
    # Note: upstream 电量检测.yml HSV(160±20, 0±10, 255±100) completely wipes H=60 to black!
    img[50:90, 1360:1430] = (254, 255, 254)

    class _FakeMatch:
        def __init__(self, x: float, w: float = 40.0) -> None:
            self.x = x
            self.w = w

    seen_filtered_nonzero: list[int] = []

    class _FakeOcr:
        def run_ocr(self, crop: np.ndarray) -> dict:
            nz = int(np.count_nonzero(crop))
            seen_filtered_nonzero.append(nz)
            if nz > 0:
                return {
                    "240/240": [_FakeMatch(153.0)],
                    "1200": [_FakeMatch(328.0)],
                    "5": [_FakeMatch(465.0)],
                }
            return {}

    class _FakeCvService:
        def run_pipeline(self, name: str, image: np.ndarray, *a, **kw):
            _ = (name, image, a, kw)
            return SimpleNamespace(ocr_result={})

    fake_ctx = SimpleNamespace(
        cv_service=_FakeCvService(),
        screen_loader=SimpleNamespace(
            get_area=lambda s, a: SimpleNamespace(rect=SimpleNamespace(x1=1220, y1=35, x2=1770, y2=110))
        ),
        ocr=_FakeOcr(),
        controller=None,
    )

    assert install_cloud_vision_hooks(fake_ctx) is True
    assert install_cloud_vision_hooks(fake_ctx) is False  # idempotent
    res = fake_ctx.cv_service.run_pipeline("电量检测", img)
    assert seen_filtered_nonzero and seen_filtered_nonzero[0] > 0
    from plugins.headless_server.runtime import _parse_battery_charge_ocr_dict

    assert _parse_battery_charge_ocr_dict(res.ocr_result) == (240, 1200, 5)


def test_compendium_tab_color_range_widened_for_cloud_h264() -> None:
    """install_cloud_vision_hooks widens compendium selected-TAB yellow color_range in memory without touching assets/."""
    from types import SimpleNamespace
    from plugins.headless_server.runtime import (
        HeadlessRuntime,
        _CLOUD_COMPENDIUM_YELLOW_RANGE,
        _widen_compendium_tab_color_ranges,
        install_cloud_vision_hooks,
    )

    tab_train = SimpleNamespace(area_name="TAB-训练", id_mark=True, color_range=[[200, 160, 0], [255, 210, 60]])
    tab_daily_other = SimpleNamespace(area_name="TAB-日常", id_mark=False, color_range=None)
    tab_daily_mark = SimpleNamespace(area_name="TAB-日常", id_mark=True, color_range=[[200, 160, 0], [255, 210, 60]])
    other_screen_area = SimpleNamespace(area_name="其他", id_mark=True, color_range=[[10, 10, 10], [20, 20, 20]])

    fake_ctx = SimpleNamespace(
        cv_service=SimpleNamespace(run_pipeline=lambda name, img, *a, **kw: SimpleNamespace(ocr_result={})),
        screen_loader=SimpleNamespace(
            screen_info_map={
                "快捷手册-训练": SimpleNamespace(area_list=[tab_train, tab_daily_other]),
                "快捷手册-日常": SimpleNamespace(area_list=[tab_daily_mark]),
                "大世界-普通": SimpleNamespace(area_list=[other_screen_area]),
            }
        ),
    )

    assert _widen_compendium_tab_color_ranges(fake_ctx) == 2
    assert tab_train.color_range == _CLOUD_COMPENDIUM_YELLOW_RANGE
    assert tab_daily_mark.color_range == _CLOUD_COMPENDIUM_YELLOW_RANGE
    assert tab_daily_other.color_range is None
    assert other_screen_area.color_range == [[10, 10, 10], [20, 20, 20]]

    # Also verified when called via install_cloud_vision_hooks and _trim_process_memory runs cleanly
    tab_train.color_range = [[200, 160, 0], [255, 210, 60]]
    assert install_cloud_vision_hooks(fake_ctx) is True
    assert tab_train.color_range == _CLOUD_COMPENDIUM_YELLOW_RANGE
    HeadlessRuntime._trim_process_memory()


def test_battery_ocr_fallback_triggers_when_primary_charge_zero_but_backup_nonzero() -> None:
    """When upstream '电量检测' returns partial (0, 2, 0) (e.g. colored overcapped 300/240 wiped by HSV S<=10),
    cloud fallback MUST still run, escalate past achromatic S<=40 to V-only / raw RGB crop, and recover (300, 2, 0)."""
    from types import SimpleNamespace
    import numpy as np
    from plugins.headless_server.runtime import _parse_battery_charge_ocr_dict, install_cloud_vision_hooks

    class _FakeMatch:
        def __init__(self, x: float, w: float = 40.0) -> None:
            self.x = x
            self.w = w

    # Paint colored bright-green/cyan overcapped battery digits (RGB=(60, 240, 180), S≈191 > 40, V=240)
    # in slot 0 (x=1360..1430) and white backup digit (RGB=(255, 255, 255)) in slot 1 (x=1550..1580).
    img = np.zeros((1080, 1920, 3), dtype=np.uint8)
    img[50:90, 1360:1430] = (60, 240, 180)
    img[50:90, 1550:1580] = (255, 255, 255)

    ocr_calls: list[tuple[int, int]] = []

    class _FakeOcr:
        def run_ocr(self, crop: np.ndarray) -> dict:
            slot0_nz = int(np.count_nonzero(crop[:, 140:210]))
            slot1_nz = int(np.count_nonzero(crop[:, 330:360]))
            ocr_calls.append((slot0_nz, slot1_nz))
            out: dict = {}
            if slot0_nz > 0:
                out["300/240"] = [_FakeMatch(153.0)]
            if slot1_nz > 0:
                out["2"] = [_FakeMatch(328.0)]
            return out

    # Upstream pipeline returns ONLY slot 1 ("2") -> parsed = (0, 2, 0)
    class _FakeCvService:
        def run_pipeline(self, name: str, image: np.ndarray, *a, **kw):
            _ = (name, image, a, kw)
            return SimpleNamespace(ocr_result={"2": [_FakeMatch(328.0)]})

    fake_ctx = SimpleNamespace(
        cv_service=_FakeCvService(),
        screen_loader=SimpleNamespace(
            get_area=lambda s, a: SimpleNamespace(rect=SimpleNamespace(x1=1220, y1=35, x2=1770, y2=110))
        ),
        ocr=_FakeOcr(),
        controller=None,
    )

    assert install_cloud_vision_hooks(fake_ctx) is True
    res = fake_ctx.cv_service.run_pipeline("电量检测", img)
    # Pass 1 (achromatic S<=40) erases saturated slot 0 -> (0, 2, 0); Pass 2 (V>=145) preserves slot 0 -> (300, 2, 0)!
    assert len(ocr_calls) == 2
    assert ocr_calls[0][0] == 0 and ocr_calls[0][1] > 0
    assert ocr_calls[1][0] > 0 and ocr_calls[1][1] > 0
    assert _parse_battery_charge_ocr_dict(res.ocr_result) == (300, 2, 0)




