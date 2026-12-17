"""Safe foreground/detached entry point for the bridge service.

Unlike ``uvicorn --factory``, this entry point does not construct the FastAPI
app at module import time. The Feishu SDK child process can therefore re-import
this module without binding ports or starting another web server.
"""
from __future__ import annotations

import logging
import multiprocessing

import uvicorn

from app.main import create_app

logger = logging.getLogger(__name__)


def create_service_app() -> uvicorn.App:
    """Import-safe factory for external ASGI runners.

    The built-in CLI wires a controlled shutdown callback to its own Uvicorn
    server. External runners can set ``app.state.shutdown_callback`` themselves.
    """
    return create_app()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="启动飞书—TeamX 桥接服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--reload", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.reload:
        logger.warning("开发模式 --reload 不适用于飞书长连接子进程；本次按普通单进程启动")
    multiprocessing.freeze_support()
    state: dict[str, uvicorn.Server] = {}

    def app_factory():
        app = create_app()

        def request_shutdown() -> None:
            server = state.get("server")
            if server is not None:
                server.should_exit = True

        app.state.shutdown_callback = request_shutdown
        return app

    config = uvicorn.Config(
        app_factory,
        host=args.host,
        port=args.port,
        reload=False,
        proxy_headers=False,
        forwarded_allow_ips=None,
    )
    server = uvicorn.Server(config)
    state["server"] = server
    server.run()


if __name__ == "__main__":
    main()
