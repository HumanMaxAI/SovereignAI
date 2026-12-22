"""Local management API and a protected MCP endpoint for the ticket ledger."""

import os
from contextvars import ContextVar
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, ConfigDict, Field
from store import Store

admin = os.environ["L3_ADMIN"]
if len(admin) < 32:
    raise RuntimeError("Set a random L3_ADMIN credential")
store = Store(os.environ.get("L3_DB", "/data/tasks.sqlite"), admin)
credential = ContextVar("credential")
mcp = MCPServer("ticket-ledger", log_level="ERROR")
ID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Money = Annotated[int, Field(ge=0, le=100000000)]
Ref = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Tenant(Body):
    tenant: ID


class Identity(Tenant):
    id: ID


class Rotate(Identity):
    ttl: int = Field(default=3600, ge=1, le=86400)


class Issue(Rotate):
    role: Literal["user", "agent", "reviewer"]


class Policy(Tenant):
    ceiling: Money
    enabled: bool


class Ticket(Tenant):
    ticket: ID
    owner: ID
    balance: Money


class Delegate(Body):
    ticket: ID
    agent: ID
    ceiling: Money = 0
    ttl: int = Field(default=300, ge=1, le=3600)


class Review(Body):
    action: Ref
    approve: bool


class Revoke(Body):
    task: Ref


class Audit(Tenant):
    after: int = Field(default=0, ge=0)


@mcp.tool(structured_output=True)
async def read_ticket(task: Ref) -> dict[str, object]:
    """Read only the delegated ticket reference and remaining balance in cents."""
    return store.run(credential.get(), "read", task=task)


@mcp.tool(structured_output=True)
async def propose_refund(
    task: Ref, amount: Annotated[int, Field(strict=True, gt=0, le=100000000)]
) -> dict[str, object]:
    """Request review of a local ledger refund in cents."""
    return store.run(credential.get(), "propose", task=task, amount=amount)


@mcp.tool(structured_output=True)
async def execute_refund(action: Ref) -> dict[str, object]:
    """Consume an approved action once. This cannot initiate a real payment."""
    return store.run(credential.get(), "execute", action=action)


transport = mcp.streamable_http_app(stateless_http=True, json_response=True)
app = FastAPI(
    lifespan=transport.router.lifespan_context,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def auth(request: Request, call_next):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return JSONResponse({"outcome": "denied"}, 401)
    if (
        request.url.path.startswith("/mcp")
        and store.run(token, "authenticate")["outcome"] != "allowed"
    ):
        return JSONResponse({"outcome": "denied"}, 403)
    # This MCP SDK may ignore undeclared keyword arguments. Reject them before dispatch.
    if request.url.path == "/mcp" and request.method == "POST":
        try:
            body = await request.json()
            if body.get("method") == "tools/call":
                params = body["params"]
                fields = {
                    "read_ticket": {"task"},
                    "propose_refund": {"task", "amount"},
                    "execute_refund": {"action"},
                }
                if set(params["arguments"]) != fields[params["name"]]:
                    raise ValueError
        except (ValueError, KeyError, AttributeError, TypeError):
            return JSONResponse({"outcome": "invalid"}, 400)
    handle = credential.set(token)
    try:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response
    finally:
        credential.reset(handle)


def endpoint(op, model):
    def handle(body: model):
        result = store.run(credential.get(), op, **body.model_dump())
        if result["outcome"] == "denied":
            raise HTTPException(403, result["reason"])
        return result

    app.post("/v1/" + op)(handle)


for op, model in {
    "issue": Issue,
    "rotate": Rotate,
    "policies": Tenant,
    "disable": Identity,
    "publish": Policy,
    "ticket": Ticket,
    "delegate": Delegate,
    "review": Review,
    "revoke": Revoke,
    "queue": Body,
    "audit": Audit,
}.items():
    endpoint(op, model)

app.mount("/", transport)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False)
