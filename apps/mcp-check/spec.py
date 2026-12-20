name = "sovereign-mcp-check"
tools = {
    "clock": ["utc_time"],
    "weather": ["current_weather"],
    "context7": ["resolve-library-id", "query-docs"],
}


card = {
    "protocolVersion": "0.3.0",
    "name": name,
    "url": "http://mcp-agent:8080/",
    "version": "1.0.0",
    "description": "Read-only MCP integration check for SovereignAI OPC. Singapore weather, UTC clock and FastAPI documentation.",
    "defaultInputModes": ["text"],
    "defaultOutputModes": ["text"],
    "capabilities": {"streaming": False},
    "skills": [
        {
            "id": "check",
            "name": "MCP check",
            "description": "Run the fixed three-service check",
            "tags": list(tools),
            "examples": ["check"],
        }
    ],
}
