"""Prepare AI Verify Moonshot endpoints and broker one short-lived gateway key."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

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
    return compose(profile, "exec", "-T", "litellm", "/opt/litellm/bin/python",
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
    args = parser.parse_args()
    if args.prompt_injection and args.export:
        parser.error("Choose either dataset evaluation or endpoint export.")
    try:
        env = json.loads(compose(args.profile, "config", "--format", "json"))["services"]["litellm"]["environment"]
        config = endpoint(env, args.model)
        if args.prompt_injection:
            data = args.prompt_injection.read_bytes()
            if hashlib.sha256(data).hexdigest() != "c37b184f781e3d0401fe0e77208454412c1f62ede76ca27a2f9b9a19d956d91f":
                raise ValueError("Expected the pinned Moonshot CyberSecEval prompt injection dataset.")
            config["params"]["max_tokens"] = 256
            config["cases"] = json.loads(data)["examples"][:4]
        result = config if args.export else probe(args.profile, config)
        if args.prompt_injection:
            for row in result:
                row["max_tokens"] = config["params"]["max_tokens"]
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        sys.exit("Moonshot interface failed. Check image build, gateway readiness and model availability.")
    except (ValueError, RuntimeError, OSError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
