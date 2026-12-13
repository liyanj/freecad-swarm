"""Local HTTP MCP endpoint with a single Bearer credential."""

import os
import re
from contextlib import asynccontextmanager
from hashlib import sha256
from secrets import compare_digest

from starlette.applications import Starlette
from starlette.responses import JSONResponse

from .server import MCP_PATH, create_server
from .service import Swarm

TOKEN_ENV = "FREECAD_SWARM_TOKEN"
BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def load_token_digest() -> bytes:
    token = os.environ.get(TOKEN_ENV, "")
    if not 32 <= len(token) <= 256 or not BEARER_TOKEN.fullmatch(token):
        raise ValueError(f"Set {TOKEN_ENV} to a strong random Bearer token (generate with secrets.token_hex(32))")
    return sha256(token.encode("ascii")).digest()


def create_http_app(swarm: Swarm, port: int, token_digest: bytes, *, allow_execute_python: bool = False):
    app = create_server(swarm, port, allow_execute_python=allow_execute_python).streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        async with app.router.lifespan_context(app):
            try:
                yield
            finally:
                await swarm.shutdown()

    router = Starlette(routes=app.routes, lifespan=lifespan)
    router.router.redirect_slashes = False

    async def authenticate(scope, receive, send):
        if scope["type"] != "http":
            await router(scope, receive, send)
            return
        if scope["path"] != MCP_PATH:
            await JSONResponse({"error": "Not found"}, 404)(scope, receive, send)
            return
        headers = [value for key, value in scope["headers"] if key == b"authorization"]
        if len(headers) == 1:
            scheme, _, provided = headers[0].partition(b" ")
            if scheme.lower() == b"bearer" and compare_digest(sha256(provided.lstrip(b" ")).digest(), token_digest):
                await router(scope, receive, send)
                return
        response = JSONResponse({"error": "Unauthorized"}, 401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)

    return authenticate
