"""Standalone zero-invasion entrypoint for ZenlessZoneZero-OneDragon Headless Cloud Server.

Usage examples:
  # 1. Start HTTP API + Chinese Web Console (default :15078)
  python main_headless.py --serve --host 127.0.0.1 --port 15078 --no-scheduler

  # 2. Run OneDragon daily routine headlessly and exit
  python main_headless.py --task one_dragon --exit
"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _configure_logging(level_name: str, logs_dir: Path | None = None) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if logs_dir is not None:
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            handlers.append(
                RotatingFileHandler(
                    logs_dir / "headless_server.log",
                    maxBytes=10 * 1024 * 1024,
                    backupCount=5,
                    encoding="utf-8",
                )
            )
        except Exception:
            pass
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ZenlessZoneZero-OneDragon Headless Cloud Server")
    parser.add_argument("--serve", action="store_true", help="Run HTTP API server & Chinese Web Console")
    parser.add_argument("--host", default="", help="HTTP server bind host (default from settings/env)")
    parser.add_argument("--port", type=int, default=0, help="HTTP server bind port (default 15078)")
    parser.add_argument("--task", "-t", action="append", default=[], help="Task ID/name to run (repeatable)")
    parser.add_argument("--exit", "-e", action="store_true", help="Leave cloud game after task(s)")
    parser.add_argument("--account", default="", help="Cloud account tag (session isolation)")
    parser.add_argument("--no-scheduler", action="store_true", help="Disable built-in scheduler (managed by CloudGameManager)")
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR)")
    parser.add_argument("--data-dir", default="", help="Persistent ZZZ userdata directory (ZZZ_DATA_DIR)")
    parser.add_argument("--configs-dir", default="", help="Headless plugin configs directory")
    parser.add_argument("--logs-dir", default="", help="Headless server logs directory")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logs_dir = Path(args.logs_dir).expanduser().resolve() if args.logs_dir else (REPO_ROOT / "logs")
    _configure_logging(args.log_level, logs_dir=logs_dir)

    if args.data_dir:
        os.environ["ZZZ_DATA_DIR"] = str(Path(args.data_dir).expanduser().resolve())

    # Install Windows API shims early when running on Linux
    from plugins.headless_server.linux_compat import install_linux_compat

    install_linux_compat()

    from plugins.headless_server.runtime import HeadlessRuntime

    runtime = HeadlessRuntime(
        repo_root=REPO_ROOT,
        data_dir=args.data_dir or os.environ.get("ZZZ_DATA_DIR") or (REPO_ROOT / "userdata"),
        configs_dir=args.configs_dir or (REPO_ROOT / "configs"),
        logs_dir=logs_dir,
    )

    if args.account:
        runtime.settings_store.update({"cloud": {"account_tag": args.account}})
        runtime.sync_cloud_settings()

    def _handle_sig(_signum, _frame):
        runtime.exit_event.set()
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_sig)
        except Exception:
            pass

    if args.serve or not args.task:
        from plugins.headless_server.server import run_server

        server_cfg = runtime.settings_store.get().get("server") or {}
        host = args.host or str(server_cfg.get("host") or "0.0.0.0")
        port = args.port or int(server_cfg.get("port") or 15078)
        try:
            run_server(runtime, host=host, port=port)
        finally:
            runtime.shutdown()
        return 0

    try:
        return runtime.run_tasks_blocking(
            args.task,
            account_tag=args.account or "default",
            exit_browser_after=bool(args.exit),
        )
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
