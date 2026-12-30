"""Singleton runtime orchestrating Cloud ZZZ native streaming, QR login, and OneDragon task execution."""

from __future__ import annotations

import collections
import ctypes
import gc
import logging
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from plugins.headless_server import CloudStreamUnavailableError, PLUGIN_VERSION
from plugins.headless_server.linux_compat import install_linux_compat
from plugins.headless_server.native_stream import ZzzNativeCloudClient
from plugins.headless_server.settings import PluginSettingsStore, sanitize_account_tag
from plugins.headless_server.task_catalog import ZzzTaskCatalog

logger = logging.getLogger("headless_server.runtime")


def _parse_battery_charge_ocr_dict(ocr_result: dict[str, Any] | None) -> tuple[int, int, int]:
    """Mirror ChargePlanApp._parse_battery_charge_ocr without importing heavy OneDragon modules."""
    import re

    field_centers = (173.0, 348.0, 485.0)
    items: list[tuple[float, int]] = []
    for text, match_list in (ocr_result or {}).items():
        if not match_list:
            continue
        left = str(text).split("/", 1)[0]
        m = re.search(r"\d+", left)
        if not m:
            continue
        val = int(m.group(0))
        for match in match_list:
            mx = float(getattr(match, "x", 0.0))
            mw = float(getattr(match, "w", 0.0))
            items.append((mx + mw / 2.0, val))

    slots: list[tuple[float, int] | None] = [None, None, None]
    for x_center, val in items:
        idx = min(range(3), key=lambda i: abs(x_center - field_centers[i]))
        cur = slots[idx]
        if cur is None or abs(x_center - field_centers[idx]) < abs(cur[0] - field_centers[idx]):
            slots[idx] = (x_center, val)
    return (
        slots[0][1] if slots[0] is not None else 0,
        slots[1][1] if slots[1] is not None else 0,
        slots[2][1] if slots[2] is not None else 0,
    )


def _battery_parse_rank(parsed: tuple[int, int, int]) -> tuple[int, int, int]:
    """Rank battery OCR parses: non-zero primary charge first, then non-zero slot count, then primary value."""
    return (1 if parsed[0] > 0 else 0, sum(1 for v in parsed if v > 0), parsed[0])


def _fallback_battery_charge_ocr(
    ctx: Any,
    image: Any,
    *,
    parse_fn: Any = _parse_battery_charge_ocr_dict,
    retry_screenshot: bool = True,
) -> tuple[dict[str, Any], tuple[int, int, int]]:
    """Cloud H.264-safe OCR fallback for OneDragon's '电量检测' pipeline.

    Upstream '电量检测.yml' filters HSV (160±20, 0±10, 255±100), which drops H.264
    near-white pixels (chroma shift) AND colored/overcapped primary battery text
    (e.g. 300/240 right after drinking coffee), sometimes leaving only slot 1
    ('储蓄电量') visible as (0, 2, 0). Always escalate through achromatic bright mask,
    V-only bright mask (preserving colored digits), raw RGB crop, and one fresh-frame
    retry until primary battery charge (slot 0) > 0.
    """
    import cv2
    import numpy as np

    area = ctx.screen_loader.get_area("快捷手册", "以太电池")
    rect = area.rect
    x1, y1, x2, y2 = int(rect.x1), int(rect.y1), int(rect.x2), int(rect.y2)

    def _try_image(img: Any) -> tuple[dict[str, Any], tuple[int, int, int]]:
        if img is None or not hasattr(img, "shape") or len(img.shape) < 3:
            return {}, (0, 0, 0)
        h, w = int(img.shape[0]), int(img.shape[1])
        cx1, cy1 = max(0, min(w, x1)), max(0, min(h, y1))
        cx2, cy2 = max(cx1, min(w, x2)), max(cy1, min(h, y2))
        crop = img[cy1:cy2, cx1:cx2]
        if crop.size == 0:
            return {}, (0, 0, 0)

        hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)

        # 1. Hue-agnostic bright achromatic text filter (S <= 40, V >= 150)
        achro_mask = cv2.inRange(hsv, np.array([0, 0, 150], dtype=np.uint8), np.array([179, 40, 255], dtype=np.uint8))
        achro_crop = cv2.bitwise_and(crop, crop, mask=achro_mask)
        best_ocr: dict[str, Any] = ctx.ocr.run_ocr(achro_crop) or {}
        best_parsed: tuple[int, int, int] = parse_fn(best_ocr)
        if best_parsed[0] > 0:
            return best_ocr, best_parsed

        # 2. Brightness-only mask (V >= 145, any saturation): preserves colored/overcapped battery text (e.g. 300/240)
        val_mask = cv2.inRange(hsv, np.array([0, 0, 145], dtype=np.uint8), np.array([179, 255, 255], dtype=np.uint8))
        val_crop = cv2.bitwise_and(crop, crop, mask=val_mask)
        val_ocr = ctx.ocr.run_ocr(val_crop) or {}
        val_parsed = parse_fn(val_ocr)
        if _battery_parse_rank(val_parsed) > _battery_parse_rank(best_parsed):
            best_ocr, best_parsed = val_ocr, val_parsed
        if best_parsed[0] > 0:
            return best_ocr, best_parsed

        # 3. Direct OCR on raw RGB crop (handles dimmer/tinted overlay text)
        raw_ocr = ctx.ocr.run_ocr(crop) or {}
        raw_parsed = parse_fn(raw_ocr)
        if _battery_parse_rank(raw_parsed) > _battery_parse_rank(best_parsed):
            best_ocr, best_parsed = raw_ocr, raw_parsed
        return best_ocr or raw_ocr, best_parsed

    best_ocr, best_parsed = _try_image(image)
    if best_parsed[0] > 0 or not retry_screenshot:
        return best_ocr, best_parsed

    # 4. Single fresh-frame retry in case UI was still fading in after switching to 快捷手册-训练
    ctrl = getattr(ctx, "controller", None)
    if ctrl is not None:
        time.sleep(0.35)
        fresh = None
        if hasattr(ctrl, "get_screenshot"):
            fresh = ctrl.get_screenshot()
        elif hasattr(ctrl, "screenshot"):
            _, fresh = ctrl.screenshot()
        if fresh is not None:
            ocr_res2, parsed2 = _try_image(fresh)
            if _battery_parse_rank(parsed2) > _battery_parse_rank(best_parsed):
                return ocr_res2, parsed2

    return best_ocr, best_parsed


_COMPENDIUM_TAB_SCREENS = frozenset({
    "快捷手册-训练",
    "快捷手册-日常",
    "快捷手册-目标",
    "快捷手册-作战",
    "快捷手册-战术",
})
_CLOUD_COMPENDIUM_YELLOW_RANGE: list[list[int]] = [[185, 145, 0], [255, 255, 85]]


def _widen_compendium_tab_color_ranges(ctx: Any) -> int:
    """Widen compendium selected-TAB yellow color_range in memory for Cloud H.264/BT.709 streams.

    Upstream ``compendium_*.yml`` caps the green channel at 210 (``[200,160,0]..[255,210,60]``),
    which misses ZZZ's brighter yellow selected/hovered TAB highlight (median G≈224 on cloud
    streams) and causes ``ChargePlanApp`` to fail with ``未能识别当前画面`` right after clicking
    ``TAB-训练``. Mutating only the in-memory ``ScreenArea`` objects keeps ``src/`` and ``assets/``
    100% untouched.
    """
    screen_loader = getattr(ctx, "screen_loader", None)
    if screen_loader is None:
        return 0
    screen_map = getattr(screen_loader, "screen_info_map", None) or {}
    patched = 0
    for sname in _COMPENDIUM_TAB_SCREENS:
        info = screen_map.get(sname)
        if info is None:
            continue
        for area in getattr(info, "area_list", ()) or ():
            if not getattr(area, "id_mark", False):
                continue
            cr = getattr(area, "color_range", None)
            if (
                isinstance(cr, (list, tuple))
                and len(cr) == 2
                and len(cr[0]) == 3
                and len(cr[1]) == 3
            ):
                area.color_range = [
                    list(_CLOUD_COMPENDIUM_YELLOW_RANGE[0]),
                    list(_CLOUD_COMPENDIUM_YELLOW_RANGE[1]),
                ]
                patched += 1
    if patched:
        logger.info(
            "云端快捷手册 TAB 黄色识别范围已放宽 (%d 个画面, color_range=%s)",
            patched,
            _CLOUD_COMPENDIUM_YELLOW_RANGE,
        )
    return patched


def install_cloud_vision_hooks(ctx: Any) -> bool:
    """Wrap ctx.cv_service.run_pipeline and widen compendium TAB color_range (zero invasion on src/)."""
    _widen_compendium_tab_color_ranges(ctx)
    cv_service = getattr(ctx, "cv_service", None)
    if cv_service is None or getattr(cv_service, "_cloud_vision_hooked", False):
        return False

    orig_run_pipeline = cv_service.run_pipeline

    def _cloud_run_pipeline(
        pipeline_name: str,
        image: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        res = orig_run_pipeline(pipeline_name, image, *args, **kwargs)
        if pipeline_name == "电量检测" and res is not None:
            try:
                raw_orig_ocr = getattr(res, "ocr_result", None)
                parsed = _parse_battery_charge_ocr_dict(raw_orig_ocr)
                if parsed[0] <= 0:
                    fb_ocr, fb_parsed = _fallback_battery_charge_ocr(
                        ctx,
                        image,
                        parse_fn=_parse_battery_charge_ocr_dict,
                        retry_screenshot=True,
                    )
                    if _battery_parse_rank(fb_parsed) > _battery_parse_rank(parsed):
                        res.ocr_result = fb_ocr
                        logger.info(
                            "云端 H.264 电量检测兜底识别成功: %s -> 电量=%d 储蓄=%d 以太电池=%d (ocr=%s)",
                            parsed,
                            fb_parsed[0],
                            fb_parsed[1],
                            fb_parsed[2],
                            list((fb_ocr or {}).keys()),
                        )
                    else:
                        logger.info(
                            "云端 H.264 电量检测兜底后主电量仍为0: orig=%s orig_ocr=%s fb=%s fb_ocr=%s",
                            parsed,
                            list((raw_orig_ocr or {}).keys()),
                            fb_parsed,
                            list((fb_ocr or {}).keys()),
                        )
            except Exception as exc:
                logger.warning("电量检测云端兜底失败: %s", exc)
        return res

    cv_service.run_pipeline = _cloud_run_pipeline
    cv_service._cloud_vision_hooked = True
    return True


class LogRingHandler(logging.Handler):
    """Captures server & OneDragon logs into an in-memory ring buffer with SSE pub/sub."""

    def __init__(self, maxlen: int = 800):
        super().__init__()
        self._buf: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._lock = threading.RLock()
        self._seq = 0
        self._subs: list[tuple[threading.Event, list[dict[str, Any]]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            self._buf.append(entry)
            for ev, q in list(self._subs):
                q.append(entry)
                if len(q) > 400:
                    del q[: len(q) - 400]
                ev.set()

    def tail(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._buf)
            return items[-max(1, int(limit)) :]

    def subscribe(self) -> tuple[threading.Event, list[dict[str, Any]]]:
        ev = threading.Event()
        q: list[dict[str, Any]] = []
        with self._lock:
            self._subs.append((ev, q))
        return ev, q

    def unsubscribe(self, pair: tuple[threading.Event, list[dict[str, Any]]]) -> None:
        with self._lock:
            try:
                self._subs.remove(pair)
            except ValueError:
                pass


class HeadlessRuntime:
    """Thread-safe runtime backing HeadlessApiService for ZenlessZoneZero-OneDragon."""

    def __init__(
        self,
        *,
        repo_root: str | Path,
        data_dir: str | Path = "userdata",
        configs_dir: str | Path = "configs",
        logs_dir: str | Path = "logs",
    ):
        self.repo_root = Path(repo_root).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.configs_dir = Path(configs_dir).resolve()
        self.logs_dir = Path(logs_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.configs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self.settings_store = PluginSettingsStore(self.configs_dir / "headless_server.json")
        self.task_catalog = ZzzTaskCatalog(self.repo_root, instance_idx=1, group_id="one_dragon")
        self.task_catalog.ensure_default_group_exists()

        cloud_cfg = (self.settings_store.get().get("cloud") or {})
        self.cloud_client = ZzzNativeCloudClient(
            data_dir=self.data_dir,
            sidecar_url=str(cloud_cfg.get("native_sidecar_url") or ""),
            sidecar_token=str(cloud_cfg.get("native_sidecar_token") or ""),
            app_version=str(cloud_cfg.get("app_version") or "3.4.0"),
            sdk_version=str(cloud_cfg.get("sdk_version") or "6.3.0.25"),
            client_type=str(cloud_cfg.get("client_type") or "1"),
            terminal_type=int(cloud_cfg.get("terminal_type") or 1),
            fps=int(cloud_cfg.get("fps") or 60),
            bit_rate=int(cloud_cfg.get("bit_rate") or 5120000),
            resolution=str(cloud_cfg.get("resolution") or "1920x1080"),
            use_paid_time=bool(cloud_cfg.get("use_paid_time", False)),
            max_queue_time=int(cloud_cfg.get("max_queue_time") if cloud_cfg.get("max_queue_time") is not None else 1800),
        )

        self.log_handler = LogRingHandler(maxlen=1000)
        self.log_handler.setFormatter(logging.Formatter("%(message)s"))
        root_logger = logging.getLogger()
        if self.log_handler not in root_logger.handlers:
            root_logger.addHandler(self.log_handler)

        self._task_lock = threading.RLock()
        self._active_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.exit_event = threading.Event()
        self._active_ctx: Any = None
        self._runs: collections.deque[dict[str, Any]] = collections.deque(maxlen=50)
        self._current_run: dict[str, Any] = {
            "run_id": "",
            "status": "idle",
            "state": "idle",
            "tasks": [],
            "current_task": "",
            "account_tag": "default",
            "started_at": 0.0,
            "finished_at": 0.0,
            "error": "",
            "last_error": "",
            "last_exit_code": None,
            "last_result": "",
            "cloud_quota": {},
        }

    def sync_cloud_settings(self) -> None:
        cfg = self.settings_store.get().get("cloud") or {}
        self.cloud_client.update_runtime_config(
            sidecar_url=str(cfg.get("native_sidecar_url") or ""),
            sidecar_token=str(cfg.get("native_sidecar_token") or ""),
            app_version=str(cfg.get("app_version") or "3.4.0"),
            sdk_version=str(cfg.get("sdk_version") or "6.3.0.25"),
            client_type=str(cfg.get("client_type") or "1"),
            terminal_type=int(cfg.get("terminal_type") or 1),
            fps=int(cfg.get("fps") or 60),
            bit_rate=int(cfg.get("bit_rate") or 5120000),
            resolution=str(cfg.get("resolution") or "1920x1080"),
            use_paid_time=bool(cfg.get("use_paid_time", False)),
            max_queue_time=int(cfg.get("max_queue_time") if cfg.get("max_queue_time") is not None else 1800),
        )

    def get_app_version(self) -> str:
        return PLUGIN_VERSION

    def get_cloud_status(self, account_tag: str | None = None) -> dict[str, Any]:
        self.sync_cloud_settings()
        acct = sanitize_account_tag(
            account_tag or str((self.settings_store.get().get("cloud") or {}).get("account_tag") or "default")
        )
        st = self.cloud_client.get_status(acct)
        quota = st.get("cloud_quota") or {}
        st["remaining_free_minutes"] = quota.get("free_minutes")
        st["remaining_paid_minutes"] = quota.get("paid_minutes")
        return st

    def get_system_info(self) -> dict[str, Any]:
        self.sync_cloud_settings()
        acct = str((self.settings_store.get().get("cloud") or {}).get("account_tag") or "default")
        return {
            "app": "ZenlessZoneZero-OneDragon",
            "game_id": "zzz",
            "version": self.get_app_version(),
            "plugin_version": PLUGIN_VERSION,
            "transport_mode": "native",
            "cloud": self.get_cloud_status(acct),
            "task": self.get_task_status(),
        }

    def get_task_status(self) -> dict[str, Any]:
        with self._task_lock:
            cur = dict(self._current_run)
        if cur["started_at"] and not cur["finished_at"]:
            elapsed = round(max(0.0, time.time() - cur["started_at"]), 1)
        elif cur["started_at"] and cur["finished_at"]:
            elapsed = round(max(0.0, cur["finished_at"] - cur["started_at"]), 1)
        else:
            elapsed = 0.0
        cur["elapsed_sec"] = elapsed
        cur["elapsed_seconds"] = elapsed
        cur["running"] = cur["status"] in ("queued", "running")
        cur["last_error"] = cur.get("error") or ""
        qstatus = self.cloud_client.get_queue_status()
        cur["queuing"] = bool(qstatus)
        cur["queue_status"] = qstatus
        cur["queue_message"] = self.cloud_client.format_queue_message() if qstatus else ""
        return cur

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._task_lock:
            items = list(reversed(self._runs))
            return items[: max(1, int(limit))]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._task_lock:
            if self._current_run.get("run_id") == run_id:
                return dict(self._current_run)
            for r in self._runs:
                if r.get("run_id") == run_id:
                    return dict(r)
        return None

    def run_tasks_async(
        self,
        tasks: list[str],
        *,
        account_tag: str = "default",
        exit_browser_after: bool = True,
        notify: bool = False,
        max_queue_time: int | None = None,
        use_paid_time: bool | None = None,
    ) -> dict[str, Any]:
        self.sync_cloud_settings()
        resolved = [self.task_catalog.resolve_task_id(t) for t in tasks]
        default_acct = str((self.settings_store.get().get("cloud") or {}).get("account_tag") or "default")
        tag = sanitize_account_tag(account_tag or default_acct)

        with self._task_lock:
            if self._active_thread is not None and self._active_thread.is_alive():
                return {
                    "started": False,
                    "message": "当前已有任务正在运行，请先等待完成或停止后再启动",
                    **self.get_task_status(),
                }
            run_id = f"zzz-{uuid.uuid4().hex[:12]}"
            self._stop_event.clear()
            self._current_run = {
                "run_id": run_id,
                "status": "running",
                "state": "running",
                "tasks": resolved,
                "task": ",".join(resolved),
                "current_task": resolved[0] if resolved else "",
                "account_tag": tag,
                "started_at": time.time(),
                "finished_at": 0.0,
                "error": "",
                "last_error": "",
                "last_exit_code": None,
                "last_result": "",
                "cloud_quota": {},
                "exit_browser_after": bool(exit_browser_after),
                "notify": bool(notify),
            }
            th = threading.Thread(
                target=self._run_worker,
                args=(run_id, resolved, tag, bool(exit_browser_after), max_queue_time, use_paid_time),
                name=f"zzz-runner-{run_id}",
                daemon=True,
            )
            self._active_thread = th
            th.start()
            return {
                "started": True,
                "message": f"已启动任务: {', '.join(resolved)}",
                "running": True,
                **dict(self._current_run),
            }

    def run_tasks_blocking(
        self,
        tasks: list[str],
        *,
        account_tag: str = "default",
        exit_browser_after: bool = True,
        notify: bool = False,
    ) -> int:
        res = self.run_tasks_async(
            tasks,
            account_tag=account_tag,
            exit_browser_after=exit_browser_after,
            notify=notify,
        )
        if not res.get("started"):
            return 1
        th = self._active_thread
        if th is not None:
            th.join()
        st = self.get_task_status()
        return 0 if st.get("last_exit_code") == 0 else 1

    def stop_task(self) -> dict[str, Any]:
        self._stop_event.set()
        ctx = self._active_ctx
        if ctx is not None:
            try:
                ctx.run_context.stop_running()
            except Exception as exc:
                logger.warning("stop_running failed: %s", exc)
        try:
            self.cloud_client.stop_stream()
        except Exception:
            pass
        return self.get_task_status()

    @staticmethod
    def _trim_process_memory() -> None:
        """Run Python GC and glibc malloc_trim to return freed ONNX/OCR/OpenCV pages to OS."""
        try:
            gc.collect()
        except Exception:
            pass
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.malloc_trim(0)
            except Exception:
                pass

    def _run_worker(
        self,
        run_id: str,
        tasks: list[str],
        account_tag: str,
        exit_after: bool,
        max_queue_time: int | None = None,
        use_paid_time: bool | None = None,
    ) -> None:
        final_status = "completed"
        final_err = ""
        ctx = None
        try:
            logger.info("[ZZZ:%s] 开始执行任务 %s (账号=%s)", run_id, tasks, account_tag)

            def _on_quota(q: dict[str, Any]) -> None:
                if q:
                    with self._task_lock:
                        self._current_run["cloud_quota"] = dict(q)

            start_info = self.cloud_client.start_stream(
                account_tag,
                stop_event=self._stop_event,
                max_queue_time=max_queue_time,
                use_paid_time=use_paid_time,
                on_quota=_on_quota,
            )
            with self._task_lock:
                self._current_run["cloud_quota"] = dict(start_info.get("cloud_quota") or self._current_run.get("cloud_quota") or {})

            if tasks == ["game"]:
                logger.info("[ZZZ:%s] 云·绝区零已就绪（仅启动模式）", run_id)
                return

            ctx = self._create_cloud_context()
            self._active_ctx = ctx
            ctx.run_context.start_running()

            if not self._stop_event.is_set():
                entered, enter_err = self._ensure_entered_game(ctx, run_id)
                if not entered:
                    final_status = "cancelled" if self._stop_event.is_set() else "failed"
                    final_err = enter_err or "进入云·绝区零大世界失败"
                    logger.error("[ZZZ:%s] 进入游戏失败: %s", run_id, final_err)
                    return

            for tid in tasks:
                if self._stop_event.is_set():
                    final_status = "cancelled"
                    final_err = "任务已手动停止"
                    break
                with self._task_lock:
                    self._current_run["current_task"] = tid
                logger.info("[ZZZ:%s] 启动 OneDragon 应用: %s", run_id, tid)
                ok, err = self._execute_single_od_app(ctx, tid)
                if not ok:
                    final_status = "cancelled" if self._stop_event.is_set() else "failed"
                    final_err = err or f"任务 {tid} 执行失败"
                    logger.error("[ZZZ:%s] 任务 %s 失败: %s", run_id, tid, final_err)
                    break
                logger.info("[ZZZ:%s] 任务 %s 执行完成", run_id, tid)
        except Exception as exc:
            msg = str(exc)
            if self._stop_event.is_set():
                final_status = "cancelled"
            elif "no_playtime" in msg:
                final_status = "no_playtime"
            elif "尚未登录" in msg or "登录态" in msg:
                final_status = "login_required"
            else:
                final_status = "failed"
            final_err = msg
            logger.exception("[ZZZ:%s] 运行异常: %s", run_id, msg)
        finally:
            self._active_ctx = None
            if ctx is not None:
                try:
                    ctx.run_context.stop_running()
                except Exception:
                    pass
                try:
                    ctx.after_app_shutdown()
                except Exception:
                    pass
                ctx = None
            if exit_after or final_status != "completed":
                try:
                    self.cloud_client.stop_stream()
                except Exception:
                    pass
            self._trim_process_memory()
            # Refresh wallet quota after run
            quota = self.cloud_client.fetch_wallet_quota(account_tag)
            exit_code = 0 if final_status == "completed" else 1
            with self._task_lock:
                self._current_run["status"] = final_status
                self._current_run["state"] = final_status
                self._current_run["last_result"] = final_status
                self._current_run["last_exit_code"] = exit_code
                self._current_run["exit_code"] = exit_code
                self._current_run["error"] = final_err
                self._current_run["last_error"] = final_err
                self._current_run["finished_at"] = time.time()
                if quota:
                    self._current_run["cloud_quota"] = quota
                self._runs.append(dict(self._current_run))
            logger.info("[ZZZ:%s] 任务结束 status=%s err=%s", run_id, final_status, final_err)

    def _create_cloud_context(self) -> Any:
        self.task_catalog.migrate_legacy_configs()
        try:
            cp_cfg = self.task_catalog.get_task_config("charge_plan").get("values", {})
            cp_plans = cp_cfg.get("plan_list") or []
            first_plan = cp_plans[0] if cp_plans and isinstance(cp_plans[0], dict) else {}
            logger.info(
                "ZZZ charge_plan 已就绪: loop=%s plans=%d first=%s/%s/%s",
                cp_cfg.get("loop"),
                len(cp_plans),
                first_plan.get("category_name", "-"),
                first_plan.get("mission_type_name", "-"),
                first_plan.get("mission_name", "-"),
            )
        except Exception:
            pass
        install_linux_compat()
        src_dir = str(self.repo_root / "src")
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        os.chdir(self.repo_root)

        from plugins.headless_server.cloud_controller import CloudZzzController, patch_open_game_for_cloud
        from zzz_od.context.zzz_context import ZContext

        patch_open_game_for_cloud()
        ctx = ZContext()
        ctx.init()

        cloud_ctrl = CloudZzzController(
            cloud_client=self.cloud_client,
            game_config=ctx.game_config,
            standard_width=ctx.project_config.screen_standard_width,
            standard_height=ctx.project_config.screen_standard_height,
        )
        ctx.controller = cloud_ctrl
        ctx.init_for_application()
        install_cloud_vision_hooks(ctx)
        return ctx

    def _ensure_entered_game(
        self,
        ctx: Any,
        run_id: str,
        *,
        timeout_s: float = 180.0,
    ) -> tuple[bool, str]:
        """Ensure Cloud ZZZ has passed the title/login screen and reached the normal world.

        Unlike local PC ZZZ, Cloud ZZZ (`-platform_type cloud_pc`) auto-logs in via RMQ
        and often renders the TV title screen without the `点击进入游戏` label — clicking
        the title screen area `(960, 940)` immediately starts loading into the world.
        This loop combines OneDragon's `EnterGame` detectors (big world, loading, data
        update, monthly card / event popups) with Cloud ZZZ title-click fallback.
        """
        from one_dragon.base.geometry.point import Point
        from zzz_od.operation.enter_game.enter_game import EnterGame

        world_screens = ["大世界-普通", "大世界-勘域"]
        op = EnterGame(ctx, switch=False)
        deadline = time.monotonic() + max(30.0, float(timeout_s))
        title_clicks = 0
        last_status = ""

        while time.monotonic() < deadline:
            if self._stop_event.is_set():
                return False, "任务已手动停止"

            screen = ctx.controller.get_screenshot()
            if screen is None:
                self._stop_event.wait(1.0)
                continue

            # 1. Already in the big world?
            cur = op.check_and_update_current_screen(screen, screen_name_list=world_screens)
            if cur in world_screens:
                logger.info("[ZZZ:%s] 已进入游戏大世界 (%s)", run_id, cur)
                return True, ""

            # 2. Game data updated prompt
            upd = op.check_game_data_updated(screen, back_to_check_screen=False)
            if upd is not None:
                last_status = str(getattr(upd, "status", "游戏数据更新"))
                logger.info("[ZZZ:%s] 进入游戏处理提示: %s", run_id, last_status)
                self._stop_event.wait(2.5)
                continue

            # 3. Loading screen / gray transition screen
            loading_res = op.round_by_find_area(screen, "加载中", "加载中")
            if getattr(loading_res, "is_success", False) or op.is_gray_loading_screen(screen):
                if last_status != "加载中":
                    logger.info("[ZZZ:%s] 正在加载进入游戏大世界...", run_id)
                last_status = "加载中"
                self._stop_event.wait(2.0)
                continue

            # 4. Explicit title-screen status text (`点击进入游戏` / `加载配置数据中` / etc.)
            match_word, _ = op.check_enter_click_status_text(screen, include_enter_click=True)
            if match_word is not None:
                last_status = match_word
                if match_word == "点击进入游戏":
                    title_clicks += 1
                    logger.info("[ZZZ:%s] 识别到「点击进入游戏」，执行点击 (第 %d 次)", run_id, title_clicks)
                    ctx.controller.click(Point(960, 940))
                    self._stop_event.wait(2.5)
                else:
                    logger.info("[ZZZ:%s] 等待进入游戏状态: %s", run_id, match_word)
                    self._stop_event.wait(2.0)
                continue

            # 5. Post-login popups (monthly card, 10-pull event, anniversary, reconnect, back btn)
            interact = op.check_screen_to_interact(screen)
            if interact is not None:
                last_status = str(getattr(interact, "status", "弹窗交互"))
                logger.info("[ZZZ:%s] 进入游戏处理弹窗: %s", run_id, last_status)
                self._stop_event.wait(1.5)
                continue

            # 6. Login error prompts (`确定` / `重试`)
            err_res = op.match_login_error(screen)
            if err_res is not None:
                last_status = str(getattr(err_res, "status", "登录提示"))
                logger.info("[ZZZ:%s] 进入游戏处理提示按钮: %s", run_id, last_status)
                self._stop_event.wait(1.5)
                continue

            # 7. Cloud ZZZ TV title screen (no `点击进入游戏` text rendered) or unknown modal:
            # click the VCR/enter area (960, 940) which avoids bottom-left settings/notice icons.
            title_clicks += 1
            if title_clicks > 1 and title_clicks % 4 == 0:
                logger.info("[ZZZ:%s] 仍未进入大世界，尝试按 ESC 关闭可能存在的未知弹窗 (第 %d 次)", run_id, title_clicks)
                ctx.controller.btn_tap("esc")
                last_status = "尝试ESC关闭弹窗"
                self._stop_event.wait(2.0)
            else:
                logger.info("[ZZZ:%s] 点击云·绝区零标题画面进入游戏 (第 %d 次)", run_id, title_clicks)
                ctx.controller.click(Point(960, 940))
                last_status = "点击标题画面"
                self._stop_event.wait(3.0)

        return False, f"进入云·绝区零大世界超时 (最后状态: {last_status or '未知画面'})"

    def _execute_single_od_app(self, ctx: Any, app_id: str) -> tuple[bool, str]:
        if app_id == "one_dragon":
            from zzz_od.application.one_dragon_app.zzz_one_dragon_app import ZOneDragonApp

            app = ZOneDragonApp(ctx)
            res = app.execute()
            return bool(res.success), str(res.status or "")

        # Resolve any registered OneDragon application via run_context
        instance_idx = ctx.current_instance_idx
        group_id = "one_dragon"
        if not ctx.run_context.is_app_registered(app_id):
            return False, f"未在 OneDragon 中找到应用: {app_id}"
        app = ctx.run_context.get_application(app_id, instance_idx, group_id)
        ctx.run_context.current_app_id = app_id
        ctx.run_context.current_instance_idx = instance_idx
        ctx.run_context.current_group_id = group_id
        ctx.run_context.current_application = app
        try:
            res = app.execute()
        finally:
            ctx.run_context.current_app_id = None
            ctx.run_context.current_instance_idx = None
            ctx.run_context.current_group_id = None
            ctx.run_context.current_application = None
        return bool(res.success), str(res.status or "")

    # ── Interactive remote input & screenshot helpers ─────────────────────────

    def capture_screenshot_jpeg(self, *, quality: int = 80, max_width: int = 0) -> bytes:
        return self.cloud_client.fetch_jpeg_frame(quality=quality, max_width=max_width)

    def send_remote_input(self, cmd: dict[str, Any]) -> dict[str, Any]:
        return self.cloud_client.send_input(cmd)

    def operator_list(self) -> list[str]:
        return ["click", "drag", "key_press", "type_text", "scroll", "mouse_move_rel"]

    def operator_call(self, method: str, params: dict[str, Any] | None = None) -> tuple[bool, str, Any]:
        p = params if isinstance(params, dict) else {}
        m = (method or "").strip().lower()
        if m == "click":
            x = int(p.get("x", 960))
            y = int(p.get("y", 540))
            btn = str(p.get("button", "left")).lower()
            res = self.cloud_client.send_input(
                {"op": "mouse_click", "button": btn, "x": x, "y": y, "has_pos": True, "hold_ms": 40}
            )
            return True, f"已点击 ({x}, {y})", res
        if m == "drag":
            x1, y1 = int(p.get("x1", 960)), int(p.get("y1", 540))
            x2, y2 = int(p.get("x2", 960)), int(p.get("y2", 540))
            steps = max(4, min(30, int(p.get("steps", 10))))
            self.cloud_client.send_input({"op": "mouse_move", "x": x1, "y": y1})
            self.cloud_client.send_input({"op": "mouse_down", "button": "left", "x": x1, "y": y1, "has_pos": True})
            for i in range(1, steps + 1):
                cx = int(round(x1 + (x2 - x1) * i / steps))
                cy = int(round(y1 + (y2 - y1) * i / steps))
                self.cloud_client.send_input({"op": "mouse_move", "x": cx, "y": cy})
                time.sleep(0.02)
            res = self.cloud_client.send_input({"op": "mouse_up", "button": "left", "x": x2, "y": y2, "has_pos": True})
            return True, f"已拖动 ({x1},{y1}) -> ({x2},{y2})", res
        if m == "key_press":
            key = str(p.get("key") or "").strip()
            if not key:
                return False, "key is required", None
            key_aliases = {
                "esc": "Escape",
                "escape": "Escape",
                "enter": "Enter",
                "space": "Space",
                "tab": "Tab",
                "backspace": "Backspace",
            }
            norm_key = key_aliases.get(key.lower(), key.upper() if len(key) == 1 and key.isalpha() else key)
            res = self.cloud_client.send_input({"op": "key_press", "key": norm_key, "hold_ms": 50})
            return True, f"已按键 {norm_key}", res
        if m == "type_text":
            text = str(p.get("text") or "")
            if not text:
                return False, "text is required", None
            for ch in text:
                if "a" <= ch.lower() <= "z":
                    k = ch.upper()
                elif "0" <= ch <= "9":
                    k = ch
                elif ch == " ":
                    k = "Space"
                elif ch in ("-", "."):
                    k = "Minus" if ch == "-" else "Period"
                else:
                    continue
                self.cloud_client.send_input({"op": "key_press", "key": k, "hold_ms": 30})
                time.sleep(0.02)
            return True, f"已输入 {len(text)} 个字符", {"length": len(text)}
        if m == "scroll":
            dy = int(p.get("delta_y", p.get("dy", -120)))
            res = self.cloud_client.send_input({"op": "mouse_wheel", "delta": dy, "ticks": 1})
            return True, f"已滚动 {dy}", res
        if m == "mouse_move_rel":
            dx = float(p.get("dx", 0))
            dy = float(p.get("dy", 0))
            res = self.cloud_client.send_input({"op": "mouse_move_rel", "dx": dx, "dy": dy})
            return True, f"已相对移动 ({dx}, {dy})", res
        return False, f"不支持的远程操作: {method}", None

    def shutdown(self) -> None:
        self.exit_event.set()
        self.stop_task()
        self.cloud_client.stop_stream()
