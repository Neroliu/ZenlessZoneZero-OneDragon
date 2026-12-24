"""HTTP API & Chinese Web Console server for ZenlessZoneZero-OneDragon Headless Cloud.

Aligned 1:1 with March7thAssistant (m7a) & CloudGameManager API contracts so
CloudGameManager, CloudGameUID, and the built-in Chinese Web Console work seamlessly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from plugins.headless_server import CloudStreamUnavailableError, PLUGIN_VERSION
from plugins.headless_server.runtime import HeadlessRuntime

logger = logging.getLogger("headless_server.server")

STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"


def envelope(success: bool, message: str = "ok", data: Any = None) -> dict[str, Any]:
    """Standard CloudGameManager / M7A JSON response envelope."""
    return {"success": bool(success), "message": message, "data": data}


def build_openapi_spec() -> dict[str, Any]:
    """OpenAPI 3.0 spec exposed at /openapi.json."""
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "ZenlessZoneZero-OneDragon Headless Cloud API",
            "version": PLUGIN_VERSION,
            "description": (
                "云·绝区零原生 WebRTC 无头服务端 HTTP API 与中文配置控制台 "
                "（兼容 CloudGameManager、CloudGameUID 与 March7thAssistant 任务配置协议）。"
            ),
        },
        "paths": {
            "/api/health": {"get": {"summary": "健康检查（免鉴权）"}},
            "/api/auth": {"post": {"summary": "校验访问令牌"}},
            "/api/app/system-info": {"get": {"summary": "系统、云游戏与当前任务状态"}},
            "/api/tasks": {"get": {"summary": "获取绝区零一条龙任务列表（中文）"}},
            "/api/workflows": {"get": {"summary": "获取工作流列表"}},
            "/api/tasks/{task_id}/config": {
                "get": {"summary": "获取任务中文配置项与当前值"},
                "put": {"summary": "保存任务配置到 OneDragon YAML"},
            },
            "/api/tasks/{task_id}/config/reset": {"post": {"summary": "重置任务配置为默认值"}},
            "/api/configs": {"get": {"summary": "列出配置文件"}},
            "/api/configs/{name}": {
                "get": {"summary": "读取聚合任务配置"},
                "put": {"summary": "批量更新聚合任务配置"},
            },
            "/api/task/run": {"post": {"summary": "异步运行一个或多个任务"}},
            "/api/task/single": {"post": {"summary": "异步运行单个任务"}},
            "/api/task/stop": {"post": {"summary": "停止当前运行的任务并断开云游戏"}},
            "/api/task/status": {"get": {"summary": "获取当前或最近一次任务状态"}},
            "/api/runs": {"get": {"summary": "获取近期运行记录"}},
            "/api/runs/{run_id}": {"get": {"summary": "获取单次运行详情"}},
            "/api/backend/stop": {"post": {"summary": "停止任务并关闭云游戏流"}},
            "/api/backend/logs": {"get": {"summary": "获取近期服务端与任务日志"}},
            "/api/backend/logs/stream": {"get": {"summary": "SSE 实时日志流"}},
            "/api/backend/screenshot": {"get": {"summary": "获取当前 1920x1080 云游戏画面 (JPEG)"}},
            "/api/cloudgame/status": {"get": {"summary": "获取云·绝区零登录态、时长与推流状态"}},
            "/api/cloudgame/start": {"post": {"summary": "拉起云·绝区零原生 WebRTC 会话"}},
            "/api/cloudgame/stop": {"post": {"summary": "离开云·绝区零并关闭会话"}},
            "/api/cloudgame/enter": {"post": {"summary": "进入云·绝区零（同 start）"}},
            "/api/cloudgame/qrcode": {"get": {"summary": "获取米游社扫码登录二维码 PNG"}},
            "/api/cloudgame/login/status": {"get": {"summary": "轮询米游社扫码登录与账号状态"}},
            "/api/cloudgame/login/open": {"post": {"summary": "准备登录会话（同 qrcode/start）"}},
            "/api/cloudgame/login/qrcode/start": {"post": {"summary": "创建米游社扫码登录二维码"}},
            "/api/cloudgame/login/qrcode/image": {"get": {"summary": "获取米游社扫码登录二维码 PNG"}},
            "/api/cloudgame/login/qrcode/refresh": {"post": {"summary": "刷新米游社扫码登录二维码"}},
            "/api/cloudgame/session/logout": {"post": {"summary": "注销指定账号的云·绝区零登录态"}},
            "/api/settings": {
                "get": {"summary": "读取无头服务端设置"},
                "put": {"summary": "更新无头服务端设置"},
            },
            "/api/operator/list": {"get": {"summary": "列出远程键鼠交互方法"}},
            "/api/operator/call": {"post": {"summary": "向云·绝区零发送远程点击/拖动/按键/文本"}},
        },
    }


def _enrich_qr_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Ensure both m7a/CloudGameUID and ZZZ field aliases are present in QR responses."""
    out = dict(data)
    qr_avail = bool(out.get("qrcode_available") or out.get("qr_available"))
    out["qrcode_available"] = qr_avail
    out["qr_available"] = qr_avail
    if out.get("url") and not out.get("qr_link"):
        out["qr_link"] = out["url"]
    qr_status = str(out.get("qr_status") or out.get("status") or "")
    out["qr_scanned"] = qr_status == "Scanned" or out.get("stage") == "qr_scanned"
    out["qr_expired"] = qr_status == "Expired" or out.get("stage") == "qr_expired"
    out.setdefault("ok", True)
    return out


class HeadlessApiService:
    """Framework-agnostic API controller backing Starlette and stdlib HTTP servers."""

    def __init__(self, runtime: HeadlessRuntime, access_token: str | None = None):
        self.runtime = runtime
        if access_token is not None:
            self.access_token = access_token.strip()
        elif "ZZZ_ACCESS_TOKEN" in os.environ:
            self.access_token = os.environ["ZZZ_ACCESS_TOKEN"].strip()
        else:
            cfg_token = str((runtime.settings_store.get().get("server") or {}).get("access_token") or "").strip()
            self.access_token = cfg_token

    def is_authorized(
        self,
        *,
        auth_header: str = "",
        x_token_header: str = "",
        query_token: str = "",
    ) -> bool:
        if not self.access_token:
            return True
        candidate = ""
        if auth_header:
            parts = auth_header.strip().split(" ", 1)
            candidate = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else auth_header.strip()
        if not candidate and x_token_header:
            candidate = x_token_header.strip()
        if not candidate and query_token:
            candidate = query_token.strip()
        return bool(candidate) and secrets.compare_digest(candidate, self.access_token)

    def _resolve_account_tag(self, payload: dict[str, Any], query: dict[str, str]) -> str:
        raw = (
            payload.get("account_tag")
            or query.get("account_tag")
            or (self.runtime.settings_store.get().get("cloud") or {}).get("account_tag")
            or "default"
        )
        return str(raw)

    def handle_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        auth_header: str = "",
        x_token_header: str = "",
    ) -> tuple[int, dict[str, Any]]:
        m = method.upper()
        q = query or {}
        p = path.rstrip("/") or "/"
        payload = body if isinstance(body, dict) else {}

        # Unauthenticated endpoints
        if m == "GET" and p == "/api/health":
            return 200, envelope(
                True,
                "healthy",
                {
                    "status": "ok",
                    "app": "ZenlessZoneZero-OneDragon",
                    "game_id": "zzz",
                    "version": self.runtime.get_app_version(),
                    "plugin_version": PLUGIN_VERSION,
                    "transport_mode": "native",
                },
            )
        if m == "GET" and p == "/openapi.json":
            return 200, build_openapi_spec()

        # Token verification
        if m == "POST" and p == "/api/auth":
            tok = str(payload.get("token", ""))
            ok = self.is_authorized(
                auth_header=auth_header,
                x_token_header=x_token_header,
                query_token=tok or q.get("token", ""),
            )
            return (
                (200, envelope(True, "authorized", {"auth_required": bool(self.access_token)}))
                if ok
                else (401, envelope(False, "访问令牌无效"))
            )

        if not self.is_authorized(
            auth_header=auth_header,
            x_token_header=x_token_header,
            query_token=q.get("token", ""),
        ):
            return 401, envelope(False, "未授权：缺少或无效的访问令牌")

        try:
            # App / system info
            if m == "GET" and p == "/api/app/system-info":
                return 200, envelope(True, "ok", self.runtime.get_system_info())

            # Tasks & Chinese task config
            if m == "GET" and p == "/api/tasks":
                return 200, envelope(True, "ok", self.runtime.task_catalog.list_tasks())
            if m == "GET" and p == "/api/workflows":
                return 200, envelope(True, "ok", self.runtime.task_catalog.list_workflows())
            if p.startswith("/api/tasks/"):
                rest = p[len("/api/tasks/") :]
                if m == "POST" and rest.endswith("/config/reset"):
                    task_id = unquote(rest[: -len("/config/reset")])
                    data = self.runtime.task_catalog.reset_task_config(task_id)
                    return 200, envelope(True, f"已恢复默认配置：{data['name']}", data)
                if rest.endswith("/config"):
                    task_id = unquote(rest[: -len("/config")])
                    if m == "GET":
                        data = self.runtime.task_catalog.get_task_config(task_id)
                        return 200, envelope(True, "ok", data)
                    if m == "PUT":
                        data = self.runtime.task_catalog.update_task_config(task_id, payload)
                        return 200, envelope(True, f"已保存任务配置：{data['name']}", data)

            # Task execution & control
            if m == "GET" and p == "/api/task/status":
                return 200, envelope(True, "ok", self.runtime.get_task_status())
            if m == "POST" and p == "/api/task/run":
                tasks = payload.get("tasks") or ["one_dragon"]
                if not isinstance(tasks, list) or not tasks:
                    return 400, envelope(False, "tasks 必须为非空任务列表")
                raw_q_timeout = payload.get("max_queue_time")
                max_q_time = int(raw_q_timeout) if raw_q_timeout is not None else None
                raw_paid = payload.get("use_paid_time")
                use_paid = bool(raw_paid) if raw_paid is not None else None
                res = self.runtime.run_tasks_async(
                    [str(t) for t in tasks],
                    account_tag=self._resolve_account_tag(payload, q),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", False)),
                    max_queue_time=max_q_time,
                    use_paid_time=use_paid,
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "任务已启动"), res
                )
            if m == "POST" and p == "/api/task/single":
                task = payload.get("task")
                if not task:
                    return 400, envelope(False, "缺少 task 参数")
                raw_q_timeout = payload.get("max_queue_time")
                max_q_time = int(raw_q_timeout) if raw_q_timeout is not None else None
                raw_paid = payload.get("use_paid_time")
                use_paid = bool(raw_paid) if raw_paid is not None else None
                res = self.runtime.run_tasks_async(
                    [str(task)],
                    account_tag=self._resolve_account_tag(payload, q),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", False)),
                    max_queue_time=max_q_time,
                    use_paid_time=use_paid,
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "任务已启动"), res
                )
            if m == "POST" and p == "/api/task/stop":
                return 200, envelope(True, "已请求停止任务", self.runtime.stop_task())

            # Run history
            if m == "GET" and p == "/api/runs":
                limit = int(q.get("limit", "20"))
                return 200, envelope(True, "ok", self.runtime.list_runs(limit=limit))
            if m == "GET" and p.startswith("/api/runs/"):
                run_id = unquote(p[len("/api/runs/") :])
                rec = self.runtime.get_run(run_id)
                if rec is None:
                    return 404, envelope(False, f"未找到运行记录 '{run_id}'")
                return 200, envelope(True, "ok", rec)

            # Aggregate configs
            if m == "GET" and p == "/api/configs":
                return 200, envelope(True, "ok", ["default"])
            if p.startswith("/api/configs/"):
                cfg_name = unquote(p[len("/api/configs/") :])
                if cfg_name not in ("default", "Default", "config"):
                    return 404, envelope(False, f"配置 '{cfg_name}' 不存在")
                if m == "GET":
                    return 200, envelope(True, "ok", self.runtime.task_catalog.read_config(mask_secrets=True))
                if m == "PUT":
                    updated = self.runtime.task_catalog.update_config(payload)
                    return 200, envelope(True, "配置已更新", updated)

            # Backend lifecycle & logs
            if m == "POST" and p == "/api/backend/stop":
                self.runtime.stop_task()
                return 200, envelope(True, "已停止任务并断开云游戏", self.runtime.get_cloud_status())
            if m == "GET" and p == "/api/backend/logs":
                limit = int(q.get("limit", "200"))
                return 200, envelope(True, "ok", self.runtime.log_handler.tail(limit=limit))

            # Cloud game control & pure-HTTP Passport QR login
            if m == "GET" and p == "/api/cloudgame/status":
                tag = self._resolve_account_tag(payload, q)
                return 200, envelope(True, "ok", self.runtime.get_cloud_status(tag))
            if m == "POST" and p == "/api/cloudgame/start":
                self.runtime.sync_cloud_settings()
                tag = self._resolve_account_tag(payload, q)
                purpose = str(payload.get("purpose") or "").strip().lower()
                if purpose == "login":
                    self.runtime.cloud_client.prepare_login_session(tag)
                    st = self.runtime.get_cloud_status(tag)
                    st["purpose"] = "login"
                    return 200, envelope(True, "云·绝区零扫码登录环境已就绪", st)
                res = self.runtime.cloud_client.start_stream(tag)
                return 200, envelope(True, "云·绝区零原生流已就绪", res)
            if m == "POST" and p == "/api/cloudgame/enter":
                self.runtime.sync_cloud_settings()
                tag = self._resolve_account_tag(payload, q)
                res = self.runtime.cloud_client.start_stream(tag)
                return 200, envelope(True, "云·绝区零原生流已就绪", res)
            if m == "POST" and p == "/api/cloudgame/stop":
                purpose = str(payload.get("purpose") or "all").strip().lower()
                if purpose == "login":
                    self.runtime.cloud_client.clear_login_session()
                    st = self.runtime.get_cloud_status()
                    st["purpose"] = "login"
                    return 200, envelope(True, "已关闭扫码登录会话", st)
                self.runtime.cloud_client.stop_stream()
                return 200, envelope(True, "已离开云·绝区零", self.runtime.get_cloud_status())

            if m == "GET" and p == "/api/cloudgame/login/status":
                tag = q.get("account_tag") or None
                res = _enrich_qr_payload(self.runtime.cloud_client.poll_login_status(tag))
                return 200, envelope(True, "ok", res)
            if m == "POST" and p in (
                "/api/cloudgame/login/open",
                "/api/cloudgame/login/qrcode/start",
                "/api/cloudgame/login/qrcode/refresh",
            ):
                tag = self._resolve_account_tag(payload, q)
                if p == "/api/cloudgame/login/open" and bool(payload.get("force", False)):
                    self.runtime.cloud_client.clear_login_session()
                res = _enrich_qr_payload(self.runtime.cloud_client.start_qr_login(tag))
                return 200, envelope(True, "已生成米游社扫码二维码，请使用米游社 APP 扫码确认", res)
            if m == "POST" and p == "/api/cloudgame/session/logout":
                tag = self._resolve_account_tag(payload, q)
                removed = self.runtime.cloud_client.logout(tag)
                return 200, envelope(True, "已清除登录态" if removed else "该账号暂无已保存登录态", {"removed": removed})

            # Settings
            if m == "GET" and p == "/api/settings":
                return 200, envelope(True, "ok", self.runtime.settings_store.public_dict())
            if m == "PUT" and p == "/api/settings":
                updated = self.runtime.settings_store.update(payload)
                self.runtime.sync_cloud_settings()
                return 200, envelope(True, "服务端设置已保存", updated)

            # Remote interactive operator (for Web Console preview click/drag/key/text)
            if m == "GET" and p == "/api/operator/list":
                return 200, envelope(True, "Operator methods", self.runtime.operator_list())
            if m == "POST" and p == "/api/operator/call":
                op_method = str(payload.get("method", "")).strip()
                if not op_method:
                    return 400, envelope(False, "method is required")
                ok, msg, res = self.runtime.operator_call(op_method, payload.get("params"))
                return (200 if ok else 400), envelope(ok, msg, res)

            return 404, envelope(False, f"接口不存在: {m} {p}")
        except CloudStreamUnavailableError as err:
            return 503, envelope(False, str(err))
        except ValueError as err:
            return 400, envelope(False, str(err))
        except RuntimeError as err:
            return 409, envelope(False, str(err))
        except Exception as err:
            logger.exception("API error on %s %s", m, p)
            return 500, envelope(False, str(err))

    def get_screenshot_bytes(
        self,
        *,
        quality: int = 75,
        width: int | None = None,
    ) -> tuple[int, bytes, str]:
        if not self.runtime.cloud_client.is_stream_active():
            qstatus = self.runtime.cloud_client.get_queue_status()
            if qstatus:
                qmsg = self.runtime.cloud_client.format_queue_message()
                return (
                    404,
                    json.dumps(
                        envelope(
                            False,
                            qmsg or "云·绝区零正在排队中",
                            {
                                "state": "queuing",
                                "queuing": True,
                                "queue_status": qstatus,
                                "queue_message": qmsg,
                            },
                        ),
                        ensure_ascii=False,
                    ).encode("utf-8"),
                    "application/json",
                )
            return (
                404,
                json.dumps(envelope(False, "云·绝区零尚未启动推流"), ensure_ascii=False).encode("utf-8"),
                "application/json",
            )
        try:
            data = self.runtime.capture_screenshot_jpeg(quality=quality, max_width=int(width or 0))
            if data:
                return 200, data, "image/jpeg"
        except Exception as exc:
            return (
                503,
                json.dumps(envelope(False, f"获取画面失败: {exc}"), ensure_ascii=False).encode("utf-8"),
                "application/json",
            )
        return (
            503,
            json.dumps(envelope(False, "暂未收到视频帧"), ensure_ascii=False).encode("utf-8"),
            "application/json",
        )

    def get_qrcode_bytes(self) -> tuple[int, bytes, str]:
        data = self.runtime.cloud_client.get_qr_png()
        if data:
            return 200, data, "image/png"
        return (
            404,
            json.dumps(envelope(False, "暂无可用二维码，请先点击获取二维码"), ensure_ascii=False).encode("utf-8"),
            "application/json",
        )


def create_starlette_app(runtime: HeadlessRuntime, access_token: str | None = None):
    """Build Starlette ASGI application hosting REST API, SSE logs, and Chinese Web Console."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
    from starlette.routing import Route

    service = HeadlessApiService(runtime, access_token=access_token)

    def _check_auth(request: Request) -> bool:
        return service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            x_token_header=request.headers.get("x-access-token", ""),
            query_token=request.query_params.get("token", ""),
        )

    async def index_page(_request: Request) -> Response:
        if STATIC_INDEX_PATH.is_file():
            return HTMLResponse(STATIC_INDEX_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>绝区零一条龙 · 云游戏控制台</h1><p>未找到前端页面文件。</p>")

    async def screenshot_endpoint(request: Request) -> Response:
        if not _check_auth(request):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        try:
            quality = int(request.query_params.get("quality", "75"))
        except ValueError:
            return JSONResponse(envelope(False, "Invalid quality parameter"), status_code=400)
        width_raw = request.query_params.get("width") or request.query_params.get("max_width")
        width = int(width_raw) if (width_raw and width_raw.isdigit()) else None
        status, data, media = await asyncio.to_thread(
            service.get_screenshot_bytes, quality=quality, width=width
        )
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def qrcode_endpoint(request: Request) -> Response:
        if not _check_auth(request):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        status, data, media = await asyncio.to_thread(service.get_qrcode_bytes)
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def logs_stream_endpoint(request: Request) -> Response:
        if not _check_auth(request):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)

        async def event_gen():
            sub = runtime.log_handler.subscribe()
            ev, q = sub
            keepalive_interval = 15.0
            last_emit = time.monotonic()
            try:
                for entry in runtime.log_handler.tail(limit=80):
                    yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                    last_emit = time.monotonic()
                while not runtime.exit_event.is_set():
                    if await request.is_disconnected():
                        break
                    if q:
                        batch = list(q)
                        q.clear()
                        ev.clear()
                        for entry in batch:
                            yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                        last_emit = time.monotonic()
                    else:
                        if (time.monotonic() - last_emit) >= keepalive_interval:
                            yield ": keepalive\n\n"
                            last_emit = time.monotonic()
                        await asyncio.sleep(0.3)
            finally:
                runtime.log_handler.unsubscribe(sub)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def api_catchall(request: Request) -> Response:
        body: dict[str, Any] = {}
        if request.method in ("POST", "PUT", "PATCH"):
            raw = await request.body()
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return JSONResponse(envelope(False, "Invalid JSON body"), status_code=400)
        status, resp_data = await asyncio.to_thread(
            service.handle_json,
            request.method,
            request.url.path,
            body=body,
            query=dict(request.query_params),
            auth_header=request.headers.get("authorization", ""),
            x_token_header=request.headers.get("x-access-token", ""),
        )
        return JSONResponse(resp_data, status_code=status)

    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/openapi.json", api_catchall, methods=["GET"]),
        Route("/api/backend/screenshot", screenshot_endpoint, methods=["GET"]),
        Route("/api/cloudgame/qrcode", qrcode_endpoint, methods=["GET"]),
        Route("/api/cloudgame/login/qrcode/image", qrcode_endpoint, methods=["GET"]),
        Route("/api/backend/logs/stream", logs_stream_endpoint, methods=["GET"]),
        Route("/api/{rest:path}", api_catchall, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
    ]
    return Starlette(routes=routes)


def run_server(runtime: HeadlessRuntime, host: str = "0.0.0.0", port: int = 15078) -> None:
    """Start HTTP server (Starlette + Uvicorn, with stdlib ThreadingHTTPServer fallback)."""
    try:
        import uvicorn

        app = create_starlette_app(runtime)
        logger.info("Starting ZZZ OneDragon Headless Server (uvicorn) on http://%s:%d", host, port)
        uvicorn.run(app, host=host, port=port, log_level="info")
    except ImportError:
        logger.warning("uvicorn/starlette not installed; falling back to stdlib ThreadingHTTPServer.")
        _run_stdlib_server(runtime, host, port)


def _run_stdlib_server(runtime: HeadlessRuntime, host: str, port: int) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    service = HeadlessApiService(runtime)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("HTTP " + fmt, *args)

        def _dispatch(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
            auth = self.headers.get("Authorization", "")
            x_tok = self.headers.get("X-Access-Token", "")

            if self.command == "GET" and path == "/":
                html = (
                    STATIC_INDEX_PATH.read_bytes()
                    if STATIC_INDEX_PATH.is_file()
                    else "<h1>绝区零一条龙 · 云游戏控制台</h1>".encode("utf-8")
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.command == "GET" and path == "/api/backend/logs/stream":
                if not service.is_authorized(auth_header=auth, x_token_header=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                sub = runtime.log_handler.subscribe()
                ev, q = sub
                last_emit = time.monotonic()
                try:
                    for entry in runtime.log_handler.tail(limit=80):
                        self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_emit = time.monotonic()
                    while not runtime.exit_event.is_set():
                        if q:
                            batch = list(q)
                            q.clear()
                            ev.clear()
                            for entry in batch:
                                self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            last_emit = time.monotonic()
                        else:
                            if (time.monotonic() - last_emit) >= 15.0:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                last_emit = time.monotonic()
                            time.sleep(0.3)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    runtime.log_handler.unsubscribe(sub)
                return

            if self.command == "GET" and path == "/api/backend/screenshot":
                if not service.is_authorized(auth_header=auth, x_token_header=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                try:
                    quality = int(query.get("quality", "75"))
                except ValueError:
                    self._send_json(400, envelope(False, "Invalid quality parameter"))
                    return
                w_raw = query.get("width") or query.get("max_width") or ""
                w = int(w_raw) if w_raw.isdigit() else None
                st, data, media = service.get_screenshot_bytes(quality=quality, width=w)
                self._send_binary(st, data, media)
                return

            if self.command == "GET" and path in ("/api/cloudgame/qrcode", "/api/cloudgame/login/qrcode/image"):
                if not service.is_authorized(auth_header=auth, x_token_header=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                st, data, media = service.get_qrcode_bytes()
                self._send_binary(st, data, media)
                return

            body: dict[str, Any] = {}
            if self.command in ("POST", "PUT", "PATCH"):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except json.JSONDecodeError:
                        self._send_json(400, envelope(False, "Invalid JSON"))
                        return
            st, resp = service.handle_json(
                self.command,
                path,
                body=body,
                query=query,
                auth_header=auth,
                x_token_header=x_tok,
            )
            self._send_json(st, resp)

        def _send_binary(self, status: int, data: bytes, media: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = _dispatch
        do_POST = _dispatch
        do_PUT = _dispatch
        do_DELETE = _dispatch

    srv = ThreadingHTTPServer((host, port), _Handler)
    logger.info("Starting ZZZ OneDragon Headless Server (stdlib) on http://%s:%d", host, port)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
