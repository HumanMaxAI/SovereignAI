"""Host-side provisioning and end-to-end check for the active OPC project."""

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from spec import card, name, tools

deploy = Path(__file__).resolve().parents[2] / "deploy/compose"


def settings(path):
    return dict(
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )


def configure():
    global base, private, master
    env = settings(Path(os.getenv("LLMOPS_ENV_FILE", deploy / ".env")))
    port = os.getenv("MCP_PORT") or env["LITELLM_PORT"]
    base = f"http://127.0.0.1:{int(port)}"
    master = os.getenv("LITELLM_MASTER_KEY") or env["LITELLM_MASTER_KEY"]
    project = os.getenv("LLMOPS_PROJECT_NAME") or "sovereignai-opc"
    private = Path(os.getenv("LLMOPS_AGENT_FILE", deploy / f".env.mcp-agent.{project}"))


endpoints = {
    "clock": "http://clock:8000/mcp",
    "weather": "http://weather:8000/mcp",
    "context7": "https://mcp.context7.com/mcp",
}

# LiteLLM authenticates master-key requests as LITELLM_PROXY_ADMIN_NAME and
# records that user_id in LiteLLM_AgentsTable.created_by.
agent_owner = "default_user_id"
default_lock_timeout = 60.0
# A key request may still commit after its setup process was killed, so an
# unfinished attempt is looked up again until any key it made has expired (24h).
attempt_retention = 25 * 3600


@contextmanager
def credential_lock(path, timeout=None):
    if timeout is None:
        raw = os.getenv("LLMOPS_AGENT_LOCK_TIMEOUT", str(default_lock_timeout))
        try:
            timeout = float(raw)
        except ValueError:
            raise SystemExit(
                "LLMOPS_AGENT_LOCK_TIMEOUT must be a positive number of seconds"
            ) from None
        if not timeout > 0:
            raise SystemExit("LLMOPS_AGENT_LOCK_TIMEOUT must be positive")
    lock_path = Path(str(path) + ".lock")
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SystemExit(
                f"Refusing to follow symlink for agent setup lock: {lock_path}"
            ) from None
        raise SystemExit(
            f"Cannot open agent setup lock {lock_path}: {error.strerror}"
        ) from None
    locked = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SystemExit(f"Agent setup lock is not a regular file: {lock_path}")
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SystemExit(
                        f"Timed out after {timeout:g}s waiting for agent setup lock: {lock_path}"
                    ) from None
                time.sleep(0.05)
        yield fd
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class KeyLedger:
    """Key-generation attempts of one credential file, kept in its lock file.

    Every attempt gets a random ID that is on disk before the gateway is asked
    for a key and is also stored in that key's metadata. Only keys carrying an
    ID recorded here are ever revoked, so another credential file, host or
    container is never affected, even with the same path. The file is
    append-only: a forced exit can tear the last line but cannot lose an ID that
    was already used. Records hold no key, only the SHA-256 the gateway stores.
    """

    record = re.compile(
        r"(?:pending ([0-9a-f]{32}) ([0-9]{1,12})"
        r"|bound ([0-9a-f]{32}) ([0-9a-f]{64})"
        r"|gone ([0-9a-f]{32}))"
    )

    def __init__(self, fd):
        self.fd = fd
        self.attempts = {}
        data = b""
        while chunk := os.pread(fd, 65536, len(data)):
            data += chunk
        self.size = len(data)
        self.torn = bool(data) and not data.endswith(b"\n")
        for line in data.decode("ascii", "replace").split("\n")[:-1]:
            match = self.record.fullmatch(line)
            if not match:
                continue
            pending, started, bound, digest, gone = match.groups()
            if pending:
                self.attempts[pending] = (int(started), None)
            elif bound in self.attempts:
                self.attempts[bound] = (self.attempts[bound][0], digest)
            elif gone:
                self.attempts.pop(gone, None)

    def append(self, line):
        data = (("\n" if self.torn else "") + line + "\n").encode()
        self.torn = True
        written = os.pwrite(self.fd, data, self.size)
        self.size += written
        if written != len(data):
            raise OSError(errno.EIO, "short write to agent setup lock file")
        os.fsync(self.fd)
        self.torn = False

    def begin(self):
        attempt, now = uuid4().hex, int(time.time())
        self.append(f"pending {attempt} {now}")
        self.attempts[attempt] = (now, None)
        return attempt

    def bind(self, attempt, digest):
        self.append(f"bound {attempt} {digest}")
        self.attempts[attempt] = (self.attempts[attempt][0], digest)

    def forget(self, attempt):
        self.append(f"gone {attempt}")
        self.attempts.pop(attempt, None)


def key_digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def attempt_alias(attempt):
    return f"{name}-{attempt}"


def attempt_keys(attempt):
    """Return the stored hashes of keys made by one recorded attempt."""
    alias = attempt_alias(attempt)
    query = urlencode({"key_alias": alias, "return_full_object": "true", "size": 100})
    try:
        rows = api("/key/list?" + query)["keys"]
        tokens = [
            row["token"]
            for row in rows
            if row["key_alias"] == alias
            and (row.get("metadata") or {}).get("setup_id") == attempt
        ]
        if not all(re.fullmatch(r"[0-9a-f]{64}", token) for token in tokens):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit(
            f"Cannot look up the key of an earlier setup (alias {alias}); rerun setup"
        ) from None
    return tokens


def revoke_unreferenced_keys(ledger, current):
    """Revoke keys of earlier attempts that the credential file does not hold."""
    digest = key_digest(current) if current else None
    for attempt, (started, bound) in list(ledger.attempts.items()):
        if bound and bound == digest:
            continue
        tokens = attempt_keys(attempt)
        if digest in tokens:
            # Killed after writing the credentials but before recording it.
            ledger.bind(attempt, digest)
            continue
        for token in tokens:
            revoke_key(token)
        if tokens:
            # The gateway's own listing decides, not the delete response.
            if attempt_keys(attempt):
                raise SystemExit(
                    "Failed to revoke the unused key of an earlier setup "
                    f"(alias {attempt_alias(attempt)}); rerun setup"
                )
            print("Revoked unused agent key", attempt_alias(attempt))
        if tokens or bound or time.time() - started > attempt_retention:
            ledger.forget(attempt)


def api(path, data=None, key=None, trace=None, method=None):
    headers = {
        "Authorization": "Bearer " + (key or master),
        "Content-Type": "application/json",
    }
    if trace:
        headers["x-litellm-trace-id"] = trace
    req = Request(
        base + path,
        headers=headers,
        data=None if data is None else json.dumps(data).encode(),
        method=method,
    )
    with urlopen(req, timeout=100) as response:
        return json.load(response)


def ensure_servers():
    registered = {s["server_name"]: s for s in api("/v1/mcp/server")}
    for label, url in endpoints.items():
        if label not in registered:
            try:
                api(
                    "/v1/mcp/server",
                    {"server_name": label, "url": url, "transport": "http"},
                )
            except HTTPError as error:
                with error:
                    if error.code not in (400, 409):
                        raise
                current = {s["server_name"]: s for s in api("/v1/mcp/server")}
                server = current.get(label, {})
                if (
                    (server.get("url") or "").rstrip("/") != url
                    or server.get("transport") != "http"
                ):
                    raise SystemExit(
                        f"Missing or conflicting MCP endpoint: {label}"
                    ) from None
    current = {s["server_name"]: s for s in api("/v1/mcp/server")}
    for label, url in endpoints.items():
        server = current.get(label, {})
        if (server.get("url") or "").rstrip("/") != url or server.get(
            "transport"
        ) != "http":
            raise SystemExit(f"Missing or conflicting MCP endpoint: {label}")
    return {label: current[label]["server_id"] for label in endpoints}


def find_agent(creds):
    agents = api("/v1/agents")
    matches = [agent for agent in agents if agent.get("agent_name") == name]
    if len(matches) > 1:
        raise SystemExit(f"Multiple agents named {name}")
    if matches:
        return matches[0], False
    recorded = creds.get("AGENT_ID")
    if not recorded:
        return None, False
    try:
        agent = api("/v1/agents/" + recorded)
    except HTTPError as error:
        with error:
            if error.code == 404:
                return None, False
        raise
    if agent.get("agent_id") != recorded:
        raise SystemExit("Agent lookup returned a different ID")
    return agent, True


def check_agent(agent, scope):
    if agent.get("agent_name") != name:
        raise SystemExit("Unexpected agent name")
    if agent.get("created_by") != agent_owner:
        raise SystemExit("Unexpected agent owner")
    if not agent.get("enabled", True):
        raise SystemExit("Unexpected disabled agent")
    agent_card = agent.get("agent_card_params") or {}
    if agent_card.get("url") != card["url"] or agent_card.get("name") != card["name"]:
        raise SystemExit("Unexpected agent card")
    params = agent.get("litellm_params") or {}
    if (
        params.get("make_public") is not False
        or params.get("require_trace_id_on_calls_by_agent") is not True
    ):
        raise SystemExit("Unexpected agent call policy")
    permission = agent.get("object_permission") or {}
    if set(permission.get("mcp_servers") or []) != set(scope["mcp_servers"]):
        raise SystemExit("Unexpected agent MCP servers")
    expected = scope["mcp_tool_permissions"]
    actual = permission.get("mcp_tool_permissions") or {}
    if not isinstance(actual, dict) or set(actual) != set(expected):
        raise SystemExit("Unexpected agent MCP tool permissions")
    for server, allowed in expected.items():
        if not isinstance(actual.get(server), list) or set(actual[server]) != set(allowed):
            raise SystemExit("Unexpected agent MCP tool permissions")
    if permission.get("agents"):
        raise SystemExit("Unexpected agent delegation permissions")


def revoke_key(key):
    try:
        result = api("/key/delete", {"keys": [key]})
    except Exception:
        return False
    if isinstance(result, dict):
        if result.get("deleted") is False:
            return False
        if "deleted_keys" in result and not result["deleted_keys"]:
            return False
    return True


def write_credentials(aid, key):
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=private.parent, delete=False) as f:
            temp = Path(f.name)
            f.write(f"AGENT_ID={aid}\nAGENT_KEY={key}\n")
        os.replace(temp, private)
    except BaseException:
        if temp is not None:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
        raise


def setup():
    with credential_lock(private) as fd:
        ledger = KeyLedger(fd)
        creds = settings(private) if private.exists() else {}
        _setup_locked(creds, ledger)


def _setup_locked(creds, ledger):
    servers = ensure_servers()
    permissions = {servers[s]: v for s, v in tools.items()}
    scope = {
        "mcp_servers": list(permissions),
        "mcp_tool_permissions": permissions,
        "agents": [],
    }
    agent, sync_registry = find_agent(creds)
    if agent is None:
        try:
            agent = api(
                "/v1/agents",
                {
                    "agent_name": name,
                    "agent_card_params": card,
                    "object_permission": scope,
                    "litellm_params": {
                        "make_public": False,
                        "require_trace_id_on_calls_by_agent": True,
                    },
                },
            )
        except HTTPError as error:
            with error:
                if error.code != 409:
                    raise
            agent, sync_registry = find_agent(creds)
            if agent is None:
                raise SystemExit(
                    f"Agent {name} already exists but cannot be verified; refusing to continue"
                ) from None
        else:
            print("Created agent")
    else:
        print("Reusing existing agent")
    check_agent(agent, scope)
    aid = agent["agent_id"]
    if sync_registry:
        # A restarted gateway does not load database agents into its in-memory
        # registry when store_model_in_db is disabled. Re-putting the verified
        # agent through PATCH refreshes that registry without changing policy,
        # so the key's trace-id requirement is enforced again.
        agent = api("/v1/agents/" + aid, {}, method="PATCH")
        check_agent(agent, scope)
        print("Loaded existing agent into gateway registry")
    print("Agent", aid)
    revoke_unreferenced_keys(ledger, creds.get("AGENT_KEY"))
    if creds.get("AGENT_ID") == aid and creds.get("AGENT_KEY"):
        try:
            # A valid agent key must be rejected when the trace header is absent.
            api("/mcp-rest/tools/list", key=creds["AGENT_KEY"])
        except HTTPError as error:
            with error:
                detail = error.read().decode(errors="replace")
            if error.code == 400 and "x-litellm-trace-id" in detail:
                print("Reusing trace-bound agent key")
                return
            if error.code != 401:
                raise
        else:
            raise SystemExit("Agent key accepted without required trace ID")

    attempt = ledger.begin()
    k = api(
        "/key/generate",
        {
            "agent_id": aid,
            "key_alias": attempt_alias(attempt),
            "duration": "24h",
            "allowed_routes": ["/mcp-rest/tools/list", "/mcp-rest/tools/call"],
            "object_permission": scope,
            "metadata": {
                "purpose": "MCP integration check",
                "owner": "SovereignAI OPC",
                "setup_id": attempt,
            },
        },
    )
    key = k.get("key")
    alias = k.get("key_alias") or "unknown"
    if k.get("agent_id") != aid or not key:
        if key and not revoke_key(key):
            raise SystemExit(
                f"Missing key binding and failed to revoke key alias {alias}; revoke it manually"
            )
        raise SystemExit("Missing key binding")
    try:
        write_credentials(aid, key)
    except Exception:
        if revoke_key(key):
            raise SystemExit(
                f"Failed to write agent credentials; revoked newly generated key {alias}"
            ) from None
        raise SystemExit(
            f"Failed to write agent credentials and failed to revoke key alias {alias}; revoke it manually"
        ) from None
    ledger.bind(attempt, key_digest(key))
    print("Bound", k.get("key_alias"), k.get("expires"))
    revoke_unreferenced_keys(ledger, key)


def verify():
    creds = dict(line.split("=", 1) for line in private.read_text().splitlines())
    aid = creds["AGENT_ID"]
    key = creds["AGENT_KEY"]
    agent = api("/v1/agents/" + aid)
    if (
        agent["agent_name"] != name
        or not agent["enabled"]
        or agent["agent_card_params"]["url"] != card["url"]
    ):
        raise SystemExit("Unexpected or disabled registration")

    def denied(code, reason, *args, **kwargs):
        try:
            api(*args, key=key, **kwargs)
        except HTTPError as e:
            if e.code == code and reason in e.read().decode():
                print("Denied", code, reason)
                return
            raise
        raise SystemExit("Expected rejection")

    denied(400, "x-litellm-trace-id", "/mcp-rest/tools/list")
    ids = {s["server_name"]: s["server_id"] for s in api("/v1/mcp/server")}
    for server, tool, args in [
        ("clock", "unix_time", {}),
        ("weather", "daily_forecast", {"latitude": 1.35, "longitude": 103.82}),
    ]:
        denied(
            403,
            tool,
            "/mcp-rest/tools/call",
            {"server_id": ids[server], "name": tool, "arguments": args},
            trace=str(uuid4()),
        )
    trace = str(uuid4())
    msg = {
        "kind": "message",
        "messageId": trace,
        "role": "user",
        "parts": [{"kind": "text", "text": "check"}],
    }
    response = api(
        "/a2a/" + aid,
        {
            "jsonrpc": "2.0",
            "id": trace,
            "method": "message/send",
            "params": {"message": msg},
        },
        trace=trace,
    )
    result = json.loads(response["result"]["parts"][0]["text"])
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["agent_id"] != aid or result["trace_id"] != trace:
        raise SystemExit("Agent or trace mismatch")


if __name__ == "__main__":
    configure()
    if sys.argv[1:] == ["servers"]:
        ensure_servers()
    elif sys.argv[1:] == ["setup"]:
        setup()
    elif sys.argv[1:] == ["check"]:
        verify()
    else:
        raise SystemExit("manage.py setup | check")
