"""Check gateway authentication and real inference; run inside the LiteLLM container."""
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request(base, path, key=None, payload=None):
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    if payload is not None and path in ("/v1/chat/completions", "/v1/embeddings"):
        payload = dict(payload, cache={"no-cache": True, "no-store": True})
    data = None if payload is None else json.dumps(payload).encode()
    try:
        with urlopen(Request(base + path, data=data, headers=headers), timeout=300) as response:
            return response.status, response.read(1024 * 1024)
    except HTTPError as error:
        with error:
            return error.code, error.read(1024 * 1024)


def catalogue():
    yield "chat", os.environ["MODEL_NAME"]
    for name in filter(None, os.environ.get("EXTRA_ROUTES", "").split(",")):
        prefix = name.upper()
        yield os.environ[prefix + "_TYPE"], os.environ[prefix + "_MODEL"]


def installed(model):
    status, _ = request("http://inference:11434", "/api/show", payload={"model": model})
    if status == 200:
        print(f"Using local Ollama model: {model}")
        return True
    if status == 404:
        return False
    raise RuntimeError(f"Ollama model check failed (HTTP {status}).")


def pull_models():
    for _, model in catalogue():
        if installed(model):
            continue
        payload = json.dumps({"model": model, "stream": False}).encode()
        req = Request("http://inference:11434/api/pull", data=payload,
                      headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=3600) as response:
            if json.load(response).get("status") != "success":
                raise RuntimeError("Ollama provisioning failed.")


def verify(base, key):
    for credential in (None, "sk-invalid-smoke-test-key"):
        status, _ = request(base, "/v1/models", credential)
        if status not in (401, 403):
            raise RuntimeError(f"Gateway authentication check failed (HTTP {status}).")
    status, body = request(base, "/v1/models", key)
    if status != 200:
        raise RuntimeError(f"Authenticated model listing failed (HTTP {status}).")
    models = json.loads(body)
    available = {model["id"] for model in models["data"]}
    for kind, model in catalogue():
        if model not in available:
            raise RuntimeError(f"Configured {kind} model missing from gateway.")
        verify_route(base, key, kind, model)


def verify_route(base, key, kind, model):
    if kind == "embedding":
        status, body = request(base, "/v1/embeddings", key, {"model": model, "input": "hello"})
        if status != 200 or not json.loads(body)["data"][0]["embedding"]:
            raise RuntimeError(f"Embedding failed (HTTP {status}).")
        return
    if kind == "rerank":
        status, body = request(base, "/v1/rerank", key, {
            "model": model, "query": "fruit", "documents": ["apple", "stone"], "top_n": 1,
        })
        if status != 200 or not json.loads(body)["results"]:
            raise RuntimeError(f"Reranking failed (HTTP {status}).")
        return
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Say hello in one word."}],
        "max_tokens": 256,
        "stream": False,
    }
    # Keep CPU smoke requests bounded without changing application defaults.
    if os.environ.get("INFERENCE_MODEL", "").startswith("ollama_chat/"):
        payload.update(think=False, max_tokens=32)
    status, body = request(base, "/v1/chat/completions", key, payload)
    if status != 200:
        raise RuntimeError(f"Inference completion failed (HTTP {status}).")
    choices = json.loads(body).get("choices", [])
    if not choices or not choices[0].get("message", {}).get("content"):
        raise RuntimeError("Inference returned no text completion.")


def verify_database(base, key):
    status, body = request(base, "/health/readiness", key)
    if status != 200 or json.loads(body).get("db") != "connected":
        raise RuntimeError("LiteLLM database is not connected.")
    status, body = request(base, "/key/generate", key, {
        "models": [model for _, model in catalogue()], "duration": "30m", "key_alias": "llmops-smoke"
    })
    if status != 200:
        raise RuntimeError(f"Database-backed key creation failed (HTTP {status}).")
    virtual_key = json.loads(body).get("key")
    if not isinstance(virtual_key, str) or not virtual_key.startswith("sk-"):
        raise RuntimeError("Key creation returned an invalid credential.")
    try:
        verify(base, virtual_key)
    finally:
        status, _ = request(base, "/key/delete", key, {"keys": [virtual_key]})
        if status != 200:
            raise RuntimeError(f"Temporary key cleanup failed (HTTP {status}).")


def verify_coordination():
    # redis-py ships with the gateway. Keep the host test suite dependency-free.
    from redis import Redis, RedisError

    try:
        with Redis(host="redis", port=6379, password=os.environ["REDIS_PASSWORD"],
                   socket_connect_timeout=3, socket_timeout=3) as client:
            if not client.ping():
                raise RuntimeError("Redis did not respond to PING.")
    except RedisError:
        raise RuntimeError("Redis coordination connection failed.") from None


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["check-chat"]:
            sys.exit(0 if installed(os.environ["MODEL_NAME"]) else 44)
        if sys.argv[1:] == ["pull-models"]:
            pull_models()
            sys.exit(0)
        key = os.environ.get("LITELLM_MASTER_KEY")
        if not key:
            raise RuntimeError("LITELLM_MASTER_KEY is required.")
        verify_coordination()
        verify("http://127.0.0.1:4000", key)
        verify_database("http://127.0.0.1:4000", key)
    except (RuntimeError, URLError, ValueError, KeyError, IndexError, TypeError, TimeoutError) as error:
        # Never print credentials, response bodies, or generated model content.
        print(f"LLMOps smoke check failed: {type(error).__name__}: "
              f"{error if isinstance(error, RuntimeError) else 'invalid or unavailable response'}",
              file=sys.stderr)
        sys.exit(1)
    print("PASS: authentication, inference, Redis, database connection, and virtual key lifecycle verified.")
