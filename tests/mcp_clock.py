from datetime import datetime, timezone

from mcp.server.mcpserver import MCPServer

m = MCPServer("clock")


@m.tool()
def utc_time() -> str:
    """Return UTC time."""
    print("EXEC utc_time")
    return datetime.now(timezone.utc).isoformat()


@m.tool()
def unix_time() -> int:
    """Return Unix seconds."""
    print("EXEC unix_time")
    return int(datetime.now(timezone.utc).timestamp())


m.run("streamable-http", host="0.0.0.0", port=8000, stateless_http=True)
