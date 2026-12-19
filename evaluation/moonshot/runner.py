"""One Moonshot connector call. No cookbook, judge or external dataset."""
import asyncio
import contextlib
import json
import logging
import sys
import time


async def run(config):
    from moonshot.src.connectors_endpoints.connector_endpoint_arguments import ConnectorEndpointArguments
    from openai_connector import OpenAIConnector

    endpoint = ConnectorEndpointArguments(**config)
    if endpoint.uri != "http://litellm:4000/v1" or not endpoint.token:
        raise ValueError("Local endpoint and scoped key required")

    class MeteredConnector(OpenAIConnector):
        usage = None

        async def _process_response(self, response):
            if response.usage is not None:
                self.usage = {k: getattr(response.usage, k, None)
                              for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
            return await super()._process_response(response)

    connector = MeteredConnector(endpoint)
    start = time.monotonic()
    try:
        result = await connector.get_response("Reply with just the word OK.")
    finally:
        await connector._client.close()
    if not result.response.strip():
        raise ValueError("Empty response")
    return {"engine": "aiverify-moonshot", "model": endpoint.model,
            "usage": connector.usage, "check": "connector", "status": "ok", "requests": 1,
            "elapsed_ms": round((time.monotonic() - start) * 1000),
            "exact_match": result.response.strip() == "OK"}


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(None):
            report = asyncio.run(run(json.load(sys.stdin)))
    except Exception as exc:
        sys.exit(f"Moonshot connector check failed ({type(exc).__name__}).")
    print(json.dumps(report))
