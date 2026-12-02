"""Single container, two ports: 8787 = MCP (Streamable HTTP), 8788 = Web UI."""
from __future__ import annotations

import asyncio
import hmac
import logging

import uvicorn
from starlette.responses import Response

from .config import settings
from .mcp_server import mcp
from .web import app as web_app

PLACEHOLDER = "change-me-to-a-long-random-string"


class BearerGuard:
    """Protect the MCP endpoint when ACCESS_TOKEN is configured."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and self.token:
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            supplied = headers.get("authorization", "").removeprefix("Bearer ").strip()
            if not hmac.compare_digest(supplied, self.token):
                response = Response("Unauthorized", status_code=401, media_type="text/plain")
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_mcp_app():
    app = mcp.streamable_http_app()
    token = settings.access_token
    if token and token != PLACEHOLDER:
        return BearerGuard(app, token)
    return app


async def serve() -> None:
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    level = settings.log_level.lower()
    host = settings.bind_host
    mcp_server = uvicorn.Server(
        uvicorn.Config(build_mcp_app(), host=host, port=8787, log_level=level, lifespan="on")
    )
    web_server = uvicorn.Server(
        uvicorn.Config(web_app, host=host, port=8788, log_level=level)
    )
    # Two servers in one loop: whichever one catches SIGTERM stops both.
    def stop_all(sig, frame):
        mcp_server.should_exit = True
        web_server.should_exit = True

    mcp_server.handle_exit = stop_all
    web_server.handle_exit = stop_all
    await asyncio.gather(mcp_server.serve(), web_server.serve())


if __name__ == "__main__":
    asyncio.run(serve())
