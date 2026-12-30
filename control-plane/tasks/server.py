"""Local management API and a protected MCP endpoint for the ticket ledger."""

import asyncio
import os
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated, Literal

import anyio.to_thread
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from http_limits import (
    BodyLimitMiddleware,
    CONTROL_PATHS,
    MAX_API_BODY_BYTES,
    MAX_MCP_BODY_BYTES,
)
from launch import ADMIN_RULE_MESSAGE, valid_admin
from mcp.server.mcpserver import MCPServer
from mcp_gateway import invoke
from pydantic import BaseModel, ConfigDict, Field
from registry import Registry
from store import CONTROL_OPERATION_BUDGET_SECONDS, Store, _is_locked_error
from console_data import (
    DEFAULT_ACTION_LIMIT,
    DEFAULT_QUEUE_LIMIT,
    DEFAULT_TASK_LIMIT,
    MAX_ACTION_LIMIT,
    MAX_PAGE_OFFSET,
    MAX_QUEUE_LIMIT,
    MAX_TASK_LIMIT,
)
from telemetry import validate_config as validate_langfuse_config
from timeline import timeline
from volume_lock import VolumeLockError

admin = os.environ.get("L3_ADMIN", "")
if not valid_admin(admin):
    raise RuntimeError(ADMIN_RULE_MESSAGE)
validate_langfuse_config()
registry = (
    Registry(os.environ["L3_REGISTRY_DSN"]) if "L3_REGISTRY_DSN" in os.environ else None
)
try:
    store = Store(os.environ.get("L3_DB", "/data/tasks.sqlite"), admin, registry)
except VolumeLockError as error:
    raise SystemExit(f"L3 startup refused: {error}") from None
credential = ContextVar("credential")
mcp = MCPServer("ticket-ledger", log_level="ERROR")
ID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Money = Annotated[int, Field(ge=0, le=100000000)]
Ref = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]

# Credential checks and revoke/disable never share the default executor used by
# MCP tool calls (asyncio.to_thread). Each pool is fixed-size and shut down with
# the FastAPI lifespan.
AUTH_EXECUTOR_MAX_WORKERS = 8
CONTROL_EXECUTOR_MAX_WORKERS = 8
BODY_SCAN_EXECUTOR_MAX_WORKERS = 2
# Threads for the ordinary /v1 operations. They poll for SQLite's one write lock
# and give up after 2 s; with the default of 40 some never get it when a cold
# disk makes commits slow. The rest wait in order for a thread instead.
API_MAX_WORKERS = 16
_executors = {}
_executors_lock = threading.Lock()


def _get_executor(name, max_workers, prefix):
    with _executors_lock:
        executor = _executors.get(name)
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=max_workers, thread_name_prefix=prefix
            )
            _executors[name] = executor
        return executor


def _auth_executor():
    return _get_executor(
        "auth", AUTH_EXECUTOR_MAX_WORKERS, "l3-auth"
    )


def _control_executor():
    return _get_executor(
        "control", CONTROL_EXECUTOR_MAX_WORKERS, "l3-control"
    )


def _body_scan_executor(path):
    if path in CONTROL_PATHS:
        return _control_executor()
    return _get_executor(
        "body-scan", BODY_SCAN_EXECUTOR_MAX_WORKERS, "l3-body"
    )


def shutdown_executors():
    with _executors_lock:
        executors = list(_executors.values())
        _executors.clear()
    for executor in executors:
        executor.shutdown(wait=True)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Tenant(Body):
    tenant: ID


class Identity(Tenant):
    id: ID


class Rotate(Identity):
    ttl: int = Field(default=3600, ge=1, le=86400)


Alias = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")]


class Rebind(Rotate):
    key_alias: Alias


class Issue(Rotate):
    key_alias: Alias | None = None
    role: Literal["user", "agent", "reviewer"]


class Resource(Body):
    name: ID
    owner: ID
    agent: ID
    server_id: ID
    tool: Alias
    arguments: dict[str, object]


class Policy(Tenant):
    expected_revision: int | None = Field(default=None, ge=0, le=2**63 - 1)
    delegates: list[ID] = Field(default_factory=list, max_length=16)
    resources: list[Resource] = Field(default_factory=list, max_length=64)
    ceiling: Money
    enabled: bool


class Ticket(Tenant):
    ticket: ID
    owner: ID
    balance: Money


class Grant(Body):
    delegates: list[ID] = Field(default_factory=list, max_length=16)
    resources: list[ID] = Field(default_factory=list, max_length=64)
    agent: ID
    ceiling: Money = 0
    ttl: int = Field(default=300, ge=1, le=3600)


class Sample(Body):
    owner: ID
    agent: ID
    ceiling: Money = 0
    delegates: list[ID] = Field(default_factory=list, max_length=16)
    resources: list[ID] = Field(default_factory=list, max_length=64)


class Preview(Policy):
    samples: list[Sample] = Field(default_factory=list, max_length=32)


class Delegate(Grant):
    ticket: ID
    tenant: ID | None = None


class Subdelegate(Grant):
    task: Ref
    tenant: ID | None = None


class Queue(Body):
    tenant: ID | None = None
    limit: int = Field(default=DEFAULT_QUEUE_LIMIT, ge=1, le=MAX_QUEUE_LIMIT)
    offset: int = Field(default=0, ge=0, le=MAX_PAGE_OFFSET)


class Review(Body):
    action: Ref
    approve: bool
    tenant: ID | None = None


class Revoke(Body):
    task: Ref
    tenant: ID | None = None


class Console(Tenant):
    limit: int = Field(default=DEFAULT_TASK_LIMIT, ge=1, le=MAX_TASK_LIMIT)
    action_limit: int = Field(
        default=DEFAULT_ACTION_LIMIT, ge=1, le=MAX_ACTION_LIMIT
    )
    action_offset: int = Field(default=0, ge=0, le=MAX_PAGE_OFFSET)


class Audit(Tenant):
    after: int = Field(default=0, ge=0, le=2**63 - 1)


class Timeline(Audit):
    task: Ref


@mcp.tool(structured_output=True)
async def read_ticket(task: Ref) -> dict[str, object]:
    """Read only the delegated ticket reference and remaining balance in cents."""
    return await asyncio.to_thread(store.run, credential.get(), "read", task=task)


@mcp.tool(structured_output=True)
async def propose_refund(
    task: Ref, amount: Annotated[int, Field(strict=True, gt=0, le=100000000)]
) -> dict[str, object]:
    """Request review of a local ledger refund in cents."""
    return await asyncio.to_thread(
        store.run, credential.get(), "propose", task=task, amount=amount
    )


@mcp.tool(structured_output=True)
async def execute_refund(action: Ref) -> dict[str, object]:
    """Consume an approved action once. This cannot initiate a real payment."""
    return await asyncio.to_thread(
        store.run, credential.get(), "execute", action=action
    )


@mcp.tool(structured_output=True)
async def invoke_resource(
    task: Ref, resource: ID, arguments: dict[str, object]
) -> dict[str, object]:
    """Call a delegated read-only resource with its approved arguments."""
    return await invoke(store, credential.get(), task, resource, arguments)


transport = mcp.streamable_http_app(stateless_http=True, json_response=True)
console_enabled = os.path.isfile("/console/index.html")


@asynccontextmanager
async def lifespan(app):
    anyio.to_thread.current_default_thread_limiter().total_tokens = API_MAX_WORKERS
    try:
        async with transport.router.lifespan_context(app):
            yield
    finally:
        shutdown_executors()


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.exception_handler(RecursionError)
async def deeply_nested_json(request: Request, exc: RecursionError):
    return JSONResponse({"outcome": "invalid"}, 400)


MCP_TOOL_FIELDS = {
    "invoke_resource": {"task", "resource", "arguments"},
    "read_ticket": {"task"},
    "propose_refund": {"task", "amount"},
    "execute_refund": {"action"},
}


def validate_mcp_request(body):
    # This MCP SDK may ignore undeclared keyword arguments. Reject them before dispatch.
    if body.get("method") == "tools/call":
        params = body["params"]
        if set(params["arguments"]) != MCP_TOOL_FIELDS[params["name"]]:
            raise ValueError


async def _denied_response(send, status, payload, headers=()):
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"cache-control", b"no-store"),
                (b"content-length", str(len(payload)).encode()),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


class AuthMiddleware:
    """Reject invalid credentials before any request body is read or scanned.

    Also the outermost layer, so it answers when the database stays locked. Each
    operation is one transaction that is rolled back then: nothing was applied.
    """

    def __init__(self, app, store, console_enabled):
        self.app = app
        self.store = store
        self.console_enabled = console_enabled

    async def _in_pool(self, executor, function, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            executor, lambda: function(*args, **kwargs)
        )

    async def _in_auth_pool(self, function, *args, **kwargs):
        return await self._in_pool(_auth_executor(), function, *args, **kwargs)

    async def _in_control_pool(self, function, *args, **kwargs):
        return await self._in_pool(
            _control_executor(), function, *args, **kwargs
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def tracked_send(message):
            nonlocal started
            started = True
            await send(message)

        try:
            await self._handle(scope, receive, tracked_send)
        except sqlite3.OperationalError as error:
            if started or not _is_locked_error(error):
                raise
            await _denied_response(
                send,
                503,
                b'{"detail":"busy_not_applied"}',
                [(b"retry-after", b"1")],
            )

    async def _handle(self, scope, receive, send):
        method = scope.get("method", "")
        path = scope.get("path", "")
        if self.console_enabled and method in ("GET", "HEAD"):
            if path in ("/", "/console"):
                return await RedirectResponse("/console/")(scope, receive, send)
            if path.startswith("/console/"):
                security_headers = [
                    (
                        b"content-security-policy",
                        b"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                        b"frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                    ),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                ]
                blocked = {key for key, _ in security_headers}

                async def send_with_security(message):
                    if message["type"] == "http.response.start":
                        headers = [
                            (key, value)
                            for key, value in message.get("headers", [])
                            if key.lower() not in blocked
                        ]
                        message = {**message, "headers": headers + security_headers}
                    await send(message)

                return await self.app(scope, receive, send_with_security)
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        raw_auth = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, token = raw_auth.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return await _denied_response(send, 401, b'{"outcome":"denied"}')
        if path.startswith("/mcp"):
            result = await self._in_auth_pool(
                self.store.run, token, "authenticate"
            )
            if result["outcome"] != "allowed":
                return await _denied_response(send, 403, b'{"outcome":"denied"}')
        elif path in CONTROL_PATHS:
            deadline = time.monotonic() + CONTROL_OPERATION_BUDGET_SECONDS
            if not await self._in_control_pool(
                self.store.credential_valid, token, deadline=deadline
            ):
                return await _denied_response(
                    send, 403, b'{"detail":"unauthenticated"}'
                )
            scope = {**scope, "l3_control_deadline": deadline}
        elif not await self._in_auth_pool(self.store.credential_valid, token):
            if path.startswith("/v1/"):
                return await _denied_response(
                    send, 403, b'{"detail":"unauthenticated"}'
                )
            return await _denied_response(send, 403, b'{"outcome":"denied"}')

        async def send_with_cache_control(message):
            if message["type"] == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        handle = credential.set(token)
        try:
            await self.app(scope, receive, send_with_cache_control)
        finally:
            credential.reset(handle)


app.add_middleware(
    BodyLimitMiddleware,
    max_body_bytes=MAX_API_BODY_BYTES,
    max_mcp_body_bytes=MAX_MCP_BODY_BYTES,
    json_validator=validate_mcp_request,
    executor=_body_scan_executor,
)
app.add_middleware(AuthMiddleware, store=store, console_enabled=console_enabled)


@app.post("/v1/timeline")
def get_timeline(body: Timeline):
    result = timeline(store, credential.get(), **body.model_dump())
    if result["outcome"] == "denied":
        raise HTTPException(403, result["reason"])
    return result


def endpoint(op, model):
    if op in ("revoke", "disable"):

        async def handle(request: Request, body: model):
            token = credential.get()
            deadline = request.scope.get("l3_control_deadline")
            fields = body.model_dump()
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                _control_executor(),
                lambda: store.run(token, op, _deadline=deadline, **fields),
            )
            if result.get("reason") == "agent_busy":
                return JSONResponse(
                    {
                        "detail": "busy_not_applied",
                        "hint": "Retry. If this entry stays slow, use the revoke entry (port 8094 by default).",
                    },
                    429,
                    {"Retry-After": "1"},
                )
            if result["outcome"] == "denied":
                raise HTTPException(
                    409 if result["reason"] == "revision_conflict" else 403,
                    result["reason"],
                )
            return result

        app.post("/v1/" + op)(handle)
        return

    def handle(body: model):
        result = store.run(credential.get(), op, **body.model_dump())
        if result["outcome"] == "denied":
            raise HTTPException(
                409 if result["reason"] == "revision_conflict" else 403,
                result["reason"],
            )
        return result

    app.post("/v1/" + op)(handle)


for op, model in {
    "console": Console,
    "issue": Issue,
    "rotate": Rotate,
    "rebind": Rebind,
    "policies": Tenant,
    "disable": Identity,
    "publish": Policy,
    "preview": Preview,
    "ticket": Ticket,
    "delegate": Delegate,
    "subdelegate": Subdelegate,
    "review": Review,
    "revoke": Revoke,
    "queue": Queue,
    "audit": Audit,
}.items():
    endpoint(op, model)

if console_enabled:
    app.mount("/console", StaticFiles(directory="/console", html=True))
app.mount("/", transport)


def listen(host):
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, int(os.environ.get("L3_LISTEN_PORT", "8000"))))
    return sock


if __name__ == "__main__":
    import uvicorn

    # Loopback serves emergency_control.py. L3_BIND names this container on the
    # network it shares with the edge proxy only, so peers on other networks
    # cannot bypass the proxy's connection limits.
    sockets = [listen("127.0.0.1")]
    if os.environ.get("L3_BIND"):
        sockets.append(listen(socket.gethostbyname(os.environ["L3_BIND"])))
    uvicorn.Server(
        uvicorn.Config(
            app,
            access_log=False,
            log_level="warning",
            proxy_headers=False,
            timeout_graceful_shutdown=5,
        )
    ).run(sockets=sockets)
