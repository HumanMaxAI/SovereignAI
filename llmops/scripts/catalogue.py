"""Render non-secret Compose overrides for the selected inference catalogue."""
from ipaddress import IPv4Network
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy/compose"


def reservation(devices):
    if not isinstance(devices, list) or not devices or not all(
        isinstance(g, str) and re.fullmatch(r"[0-9]+", g) for g in devices
    ):
        raise ValueError("Expected a list of GPU indices")
    return {"resources": {"reservations": {"devices": [
        {"driver": "nvidia", "device_ids": devices, "capabilities": ["gpu"]}
    ]}}}


def worker_settings(online):
    settings = json.loads((DEPLOY / "vllm.worker.json").read_text())
    if online:
        settings["environment"].update(HF_HUB_OFFLINE="0", TRANSFORMERS_OFFLINE="0")
    return settings


def worker(model, entry, prefix, online):
    devices = entry["gpus"]
    deploy = reservation(devices)
    command = [model, "--revision", "${" + prefix + "_REVISION:-main}",
               "--host", "0.0.0.0", "--port", "8000", "--disable-log-requests",
               "--tensor-parallel-size", str(len(devices)),
               "--max-model-len", "${" + prefix + "_MAX_MODEL_LEN:-4096}",
               "--gpu-memory-utilization", "${" + prefix + "_GPU_UTILIZATION:-0.80}"]
    if entry["type"] in ("embedding", "rerank"):
        command += ["--runner", "pooling"]
    return {
        **worker_settings(online),
        "command": command,
        "networks": ["inference"] + (["provisioning"] if online else []),
        "deploy": deploy,
    }


def network_overrides(cidr, online, langfuse):
    try:
        block = IPv4Network(cidr)
        if block.prefixlen != 24 or not any(block.subnet_of(IPv4Network(pool))
                                            for pool in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            raise ValueError
    except ValueError:
        sys.exit("LLMOPS_NETWORK_CIDR requires an unused RFC1918 IPv4 /24 network.")
    # Reserve slots even when features are disabled to keep existing subnets stable.
    names = ["gateway", "evaluation", "coordination", "inference", "database",
             "provisioning" if online else None]
    names.extend(["lf-link", "lf-data", "lf-ui"] if langfuse else [None] * 3)
    if os.getenv("LLMOPS_MCP") == "1":
        names.extend(["tools", "agents", "weather-egress"])
    names.append("l3-link")
    return {name: {"ipam": {"config": [{"subnet": str(subnet)}]}}
            for name, subnet in zip(names, block.subnets(new_prefix=28)) if name}


def render(profile, catalogue, online):
    opc = profile == "opc"
    entries = catalogue[profile]
    env = {"EXTRA_ROUTES": ",".join(entries)}
    gateway = {"environment": env, "depends_on": {}}
    services = {"litellm": gateway}
    volumes = {}
    devices = []
    if not opc:
        devices = list(catalogue.get("chat_gpus", ["0"]))
        services["inference"] = {**worker_settings(online), "deploy": reservation(devices)}
    config = (ROOT / "llmops/routing/litellm/config.yaml").read_text()
    switch = "${OPC_RESPONSE_CACHE:-true}" if opc else "${ENTERPRISE_RESPONSE_CACHE:-false}"
    vllm_cache = os.getenv("VLLM_CACHE_DIR", "/home/nonroot/.cache")
    guardrails = os.getenv("LLMOPS_GUARDRAILS", "0")
    if guardrails not in ("0", "1"):
        sys.exit("LLMOPS_GUARDRAILS must be 0 or 1")
    if guardrails == "1":
        # Avoid replaying unfiltered responses or caching raw model output.
        switch = "false"
        config += "\n" + (ROOT / "control-plane/guardrails/litellm.yaml").read_text()
    env["RESPONSE_CACHE_ENABLED"] = switch
    config = config.replace("RESPONSE_CACHE_ENABLED", switch)
    if os.getenv("LLMOPS_LANGFUSE") == "1":
        env.update(LANGFUSE_PUBLIC_KEY="pk-lf-${LF_PUBLIC:?}", LANGFUSE_SECRET_KEY="sk-lf-${LF_SECRET:?}")
        gateway["volumes"] = ["../../llmops/routing/litellm/lf_export.py:/etc/sovereignai/lf_export.py:ro"]
        gateway["networks"] = ["lf-link"]
        config = config.replace('["cache_policy.handler"]', '["cache_policy.handler", "lf_export.handler"]')
    if os.getenv("LLMOPS_MCP") == "1":
        gateway.setdefault("networks", []).extend(["tools", "agents"])
    if guardrails == "1":
        env["CUSTOMER_PLAINTEXT_AGENTS"] = "${CUSTOMER_PLAINTEXT_AGENTS:-}"
        env["CUSTOMER_INTERNAL_BASES"] = "${CUSTOMER_INTERNAL_BASES:-}"
        gateway.setdefault("volumes", []).append(
            "../../control-plane/guardrails/customer_policy.py:/etc/sovereignai/customer_policy.py:ro"
        )
        config = config.replace('callbacks: [', 'callbacks: ["customer_policy.handler", ', 1)
    routes = []
    for name, entry in entries.items():
        kind = entry["type"]
        if not re.fullmatch(r"[a-z][a-z0-9]{0,30}", name) or name in ("chat", "inference", "served"):
            raise ValueError("Invalid route name")
        if kind not in ("chat", "reasoning", "embedding", "rerank") or (opc and kind == "rerank"):
            raise ValueError("Unsupported route type")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", entry["model"]):
            raise ValueError("Invalid model ID")
        key = name.upper()
        prefix = ("OLLAMA_" if opc else "VLLM_") + key
        model = "${" + prefix + "_MODEL:-" + entry["model"] + "}"
        if opc:
            provider = "ollama" if kind == "embedding" else "ollama_chat"
            base = "http://inference:11434"
        else:
            service = "inference-" + name
            backend = worker(model, entry, prefix, online)
            devices.extend(entry["gpus"])
            volume = "vllm-" + name + "-cache"
            volumes[volume] = {}
            backend["volumes"] = [volume + ":" + vllm_cache]
            services[service] = backend
            gateway["depends_on"][service] = {"condition": "service_healthy"}
            provider = "hosted_vllm" if kind == "rerank" else "openai"
            base = f"http://{service}:8000" + ("" if kind == "rerank" else "/v1")
        env[key + "_MODEL"] = model
        env[key + "_TYPE"] = kind
        env[key + "_ROUTE"] = provider + "/" + model
        routes.append({"model_name": "os.environ/" + key + "_MODEL",
                       "litellm_params": {"model": "os.environ/" + key + "_ROUTE",
                                          "api_base": base, "api_key": "os.environ/INFERENCE_API_KEY"},
                       "model_info": {"mode": "chat" if kind == "reasoning" else kind}})
    if len(devices) != len(set(devices)):
        raise ValueError("GPU indices must be unique")
    extra = "".join("  - " + json.dumps(route) + "\n" for route in routes)
    config = config.replace("# Additional catalogue routes", extra.rstrip())
    result = {"services": services, "volumes": volumes, "configs": {"routes": {"content": config}}}
    if online:
        services.setdefault("inference", {})["networks"] = ["provisioning"]
        result["networks"] = {"provisioning": {}}
    if cidr := os.getenv("LLMOPS_NETWORK_CIDR"):
        result["networks"] = network_overrides(cidr, online, os.getenv("LLMOPS_LANGFUSE") == "1")
    return result


if __name__ == "__main__":
    path = Path(os.environ.get("LLMOPS_CATALOGUE", DEPLOY / "models.json"))
    try:
        profile, online = sys.argv[1:]
        print(json.dumps(render(profile, json.loads(path.read_text()), online == "1")))
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        sys.exit("Invalid model catalogue. Check the selected profile, model IDs, types and GPUs.")
