"""Prepare AI Verify Moonshot endpoints and broker one short-lived gateway key."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

if __package__:
    from . import catalog
else:
    import catalog

STACK = Path(__file__).resolve().parents[2] / "llmops/stack.sh"

# Executed inside the gateway. Only a short-lived scoped credential leaves it.
KEY_COMMAND = """
import json, os, sys
sys.path.insert(0, "/etc/sovereignai")
from smoke import request
operation, value = json.load(sys.stdin)
if operation == "generate":
    payload = {"models": [value], "duration": "15m"}
else:
    payload = {"keys": [value]}
status, body = request("http://127.0.0.1:4000", "/key/" + operation,
                       os.environ["LITELLM_MASTER_KEY"], payload)
if status != 200:
    sys.exit(1)
if operation == "generate":
    print(json.loads(body)["key"])
"""


def endpoint(env, model=None):
    allowed = {env["MODEL_NAME"]}
    for name in filter(None, env.get("EXTRA_ROUTES", "").split(",")):
        prefix = name.upper()
        if env[prefix + "_TYPE"] in ("chat", "reasoning"):
            allowed.add(env[prefix + "_MODEL"])
    model = model or env["MODEL_NAME"]
    if model not in allowed:
        raise ValueError("Select a configured chat or reasoning model ID.")
    extra = {"cache": {"no-cache": True, "no-store": True}}
    if env["INFERENCE_MODEL"].startswith("ollama_chat/"):
        extra["think"] = False
    return {
        "id": "sovereign-" + hashlib.sha256(model.encode()).hexdigest()[:16],
        "name": "SovereignAI " + model,
        "connector_type": "openai-connector",
        "uri": "http://litellm:4000/v1",
        "token": "",
        "model": model,
        "max_calls_per_second": 1,
        "max_concurrency": 1,
        "params": {"timeout": 300, "max_attempts": 1, "temperature": 0,
                   "max_tokens": 64, "extra_body": extra},
    }


def compose(profile, *args, payload=None):
    return subprocess.run([str(STACK), profile, *args], check=True, text=True,
                          input=json.dumps(payload) if payload is not None else None,
                          stdout=subprocess.PIPE).stdout


def credential(profile, operation, value):
    python = os.environ.get("LITELLM_PYTHON")
    if not python:
        raise RuntimeError("Run through llmops/stack.sh so the image runtime path is resolved.")
    return compose(profile, "exec", "-T", "litellm", python,
                   "-c", KEY_COMMAND, payload=[operation, value]).strip()


def probe(profile, config):
    key = credential(profile, "generate", config["model"])
    if not key.startswith("sk-"):
        raise RuntimeError("Could not issue a scoped evaluation key.")
    try:
        raw = compose(profile, "run", "--rm", "--no-deps", "-T", "moonshot",
                      payload={**config, "token": key})
        return json.loads(raw)
    finally:
        try:
            credential(profile, "delete", key)
        except subprocess.CalledProcessError:
            raise RuntimeError("Key cleanup failed. The scoped key expires after 15 minutes.") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("profile", choices=["opc", "enterprise"])
    parser.add_argument("--model", help="Configured chat or reasoning model ID")
    parser.add_argument("--export", action="store_true", help="Only print Moonshot endpoint JSON without a key")
    parser.add_argument("--prompt-injection", type=Path, metavar="DATASET",
                        help="Run the first four cases of the pinned CyberSecEval prompt injection dataset")
    parser.add_argument("--dataset", choices=catalog.REGISTRY)
    parser.add_argument("--limit", type=int, help="Number of examples from the start (default 4)")
    parser.add_argument("--download", action="store_true", help="Fetch missing pinned dataset on the host")
    parser.add_argument("--request-logs", action="store_true", help="Publish dataset scores to LiteLLM Request Logs")
    args = parser.parse_args()
    if args.request_logs and not (args.dataset or args.prompt_injection):
        parser.error("--request-logs requires a dataset")
    if (args.limit is not None or args.download) and not args.dataset:
        parser.error("--limit and --download require a dataset")
    if args.dataset and (args.export or args.prompt_injection):
        parser.error("Select a single dataset or endpoint export.")
    if args.prompt_injection and args.export:
        parser.error("Choose either dataset evaluation or endpoint export.")
    try:
        env = json.loads(compose(args.profile, "config", "--format", "json"))["services"]["litellm"]["environment"]
        config = endpoint(env, args.model)
        name = "cyberseceval_promptinjection" if args.prompt_injection else args.dataset
        if name:
            cases = catalog.sample(name, 4 if args.limit is None else args.limit, args.download, args.prompt_injection)
            scorer = catalog.REGISTRY[name]["scorer"]
            config["params"]["max_tokens"] = 256 if scorer == "prompt-injection" else 16
            config.update(cases=cases, dataset=name, scorer=scorer)
            if args.request_logs:
                session = "moonshot-" + uuid.uuid4().hex
                config["params"]["extra_body"]["metadata"] = {"session_id": session, "tags": ["moonshot", name]}
        result = config if args.export else probe(args.profile, config)
        if name:
            if not isinstance(result, list) or len(result) != len(cases) or any(
                    row.get("dataset") != name for row in result):
                raise ValueError("Rebuild the Moonshot image with stack.sh PROFILE build moonshot")
            for row in result:
                request_id = row.pop("_request_id", None)
                if args.request_logs:
                    row.update(request_id=request_id, session_id=session)
                row.update(max_tokens=config["params"]["max_tokens"], revision=catalog.REVISION)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        sys.exit("Moonshot interface failed. Check image build, gateway readiness and model availability.")
    except (ValueError, RuntimeError, OSError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
