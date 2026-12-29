"""Resolve the selected image set and its runtime contract.

Default selection is each project's official public image (no registry login).
``SOVEREIGNAI_IMAGES=dhi`` selects Docker Hardened Images and requires
``docker login dhi.io``. Existing environment files without a recorded
selection keep using DHI so upgrades never silently change images.

In DHI mode an exported, digest-pinned ``LITELLM_IMAGE=dhi.io/litellm:...``
overrides the locked gateway image. The rollback runbook relies on it to start
the previous gateway version against a restored database.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shlex
import sys

ROOT = Path(__file__).resolve().parents[2]
LOCK_FILE = ROOT / "deploy/compose/images.lock.env"
DEFAULT_ENV_FILE = ROOT / "deploy/compose/.env"
ALLOWED_MODES = ("official", "dhi")
PINNED_DHI_LITELLM = re.compile(r"dhi\.io/litellm:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}")

IMAGE_KEYS = (
    "LITELLM_IMAGE",
    "OLLAMA_IMAGE",
    "VLLM_IMAGE",
    "REDIS_IMAGE",
    "LANGFUSE_IMAGE",
    "LANGFUSE_WORKER_IMAGE",
    "CLICKHOUSE_IMAGE",
    "MOONSHOT_BUILD_IMAGE",
    "MOONSHOT_RUNTIME_IMAGE",
)
SHARED_KEYS = ("POSTGRES_IMAGE", "MINIO_IMAGE", "HAPROXY_IMAGE")

# Runtime paths and users that differ between the official images and DHI.
# Both modes keep non-root users, dropped capabilities and no-new-privileges.
RUNTIME = {
    "official": {
        "LITELLM_PYTHON": "/app/.venv/bin/python",
        "LITELLM_BIN": "/app/.venv/bin/litellm",
        "LITELLM_USER": "65532:65532",
        "OLLAMA_BIN": "/usr/bin/ollama",
        "OLLAMA_HOME": "/home/ollama",
        "OLLAMA_USER": "65532:65532",
        "VLLM_PYTHON": "/usr/bin/python3",
        "VLLM_HOME": "/home/vllm",
        "VLLM_CACHE_DIR": "/home/vllm/.cache",
        "VLLM_USER": "2000:0",
        "REDIS_USER": "999:999",
        "CLICKHOUSE_USER": "1001:1001",
    },
    "dhi": {
        "LITELLM_PYTHON": "/opt/litellm/bin/python",
        "LITELLM_BIN": "/usr/bin/litellm",
        "LITELLM_USER": "65532:65532",
        "OLLAMA_BIN": "/usr/bin/ollama",
        "OLLAMA_HOME": "/home/ollama",
        "OLLAMA_USER": "65532:65532",
        "VLLM_PYTHON": "/opt/venv/bin/python",
        "VLLM_HOME": "/home/nonroot",
        "VLLM_CACHE_DIR": "/home/nonroot/.cache",
        "VLLM_USER": "65532:65532",
        "REDIS_USER": "65532:65532",
        "CLICKHOUSE_USER": "1001:1001",
    },
}


class ImageConfigError(ValueError):
    """Invalid image selection or lock file."""


def load_lock(path: Path = LOCK_FILE) -> dict[str, str]:
    entries: dict[str, str] = {}
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ImageConfigError(f"Malformed lock entry: {line}")
        name, value = line.split("=", 1)
        entries[name.strip()] = value.strip()
    return entries


def resolve_images(mode: str, lock: dict[str, str]) -> dict[str, str]:
    if mode not in ALLOWED_MODES:
        raise ImageConfigError("SOVEREIGNAI_IMAGES must be official or dhi.")
    prefix = "OFFICIAL_" if mode == "official" else "DHI_"
    resolved: dict[str, str] = {}
    for key in IMAGE_KEYS + SHARED_KEYS:
        if key in SHARED_KEYS:
            value = lock.get(key)
        else:
            value = lock.get(prefix + key)
        if not value:
            raise ImageConfigError(f"Missing image lock entry for {mode}: {key}")
        resolved[key] = value
    resolved.update(RUNTIME[mode])
    resolved["SOVEREIGNAI_IMAGE_MODE"] = mode
    return resolved


def read_recorded_mode(env_file: Path):
    """Return (present, value) for SOVEREIGNAI_IMAGES in an env file."""
    present = False
    value = ""
    for raw in Path(env_file).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, setting = line.split("=", 1)
        if name.strip() != "SOVEREIGNAI_IMAGES":
            continue
        present = True
        value = setting.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
    return present, value


def resolve(
    env_file: Path = DEFAULT_ENV_FILE,
    environ: dict | None = None,
    lock_path: Path = LOCK_FILE,
) -> dict:
    """Return resolved images, mode, legacy flag and operator messages."""
    environ = os.environ if environ is None else environ
    env_file = Path(env_file)
    warnings: list[str] = []
    explicit = environ.get("SOVEREIGNAI_IMAGES")
    exists = env_file.exists()
    present, recorded = read_recorded_mode(env_file) if exists else (False, "")

    if present and recorded not in ALLOWED_MODES:
        raise ImageConfigError(
            f"Invalid SOVEREIGNAI_IMAGES in {env_file}: use official or dhi."
        )

    if explicit is not None and explicit != "":
        mode = explicit.strip()
        if mode not in ALLOWED_MODES:
            raise ImageConfigError("SOVEREIGNAI_IMAGES must be official or dhi.")
        if present and recorded != mode:
            warnings.append(
                f"SOVEREIGNAI_IMAGES={mode} overrides the value recorded in {env_file}. "
                "Check data-volume UID and path compatibility before switching image sets; "
                "see deploy/compose/IMAGES.md."
            )
        elif exists and not present and mode != "dhi":
            warnings.append(
                f"Existing environment file has no SOVEREIGNAI_IMAGES setting; "
                f"SOVEREIGNAI_IMAGES={mode} switches this installation away from the "
                "DHI default kept for legacy environments. Check data-volume UID and "
                "path compatibility before switching image sets; see "
                "deploy/compose/IMAGES.md."
            )
        legacy = False
    elif exists:
        if present:
            mode = recorded
            legacy = False
        else:
            mode = "dhi"
            legacy = True
            warnings.append(
                "Existing environment file has no SOVEREIGNAI_IMAGES setting; "
                "continuing with DHI images to keep this installation unchanged.\n"
                "To keep DHI and record the choice, add 'SOVEREIGNAI_IMAGES=dhi' to "
                f"{env_file}. To switch to the default public images after checking "
                "volume compatibility, add 'SOVEREIGNAI_IMAGES=official' (or export it).\n"
                "Some DHI and official container UIDs or cache paths are incompatible; "
                "see deploy/compose/IMAGES.md before switching."
            )
    else:
        mode = "official"
        legacy = False

    resolved = resolve_images(mode, load_lock(lock_path))
    pinned = environ.get("LITELLM_IMAGE", "")
    if (
        mode == "dhi"
        and pinned != resolved["LITELLM_IMAGE"]
        and PINNED_DHI_LITELLM.fullmatch(pinned)
    ):
        resolved["LITELLM_IMAGE"] = pinned
        warnings.append(
            f"LITELLM_IMAGE override in use: {pinned}. This is only for the "
            "LiteLLM rollback procedure; unset LITELLM_IMAGE for normal operation."
        )
    return {
        "mode": mode,
        "legacy": legacy,
        "warnings": warnings,
        "env": resolved,
    }


def write_env_file(result: dict, path: Path) -> None:
    lines = []
    for key, value in result["env"].items():
        if not value or any(ch in value for ch in "\r\n "):
            raise ImageConfigError(f"Unsafe value for {key}.")
        lines.append(f"{key}={value}\n")
    Path(path).write_text("".join(lines))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        default=os.environ.get("LLMOPS_ENV_FILE") or str(DEFAULT_ENV_FILE),
    )
    parser.add_argument(
        "--output",
        help="Also write a plain KEY=value environment file for Docker Compose.",
    )
    args = parser.parse_args(argv)
    try:
        result = resolve(Path(args.env_file), os.environ)
        if args.output:
            write_env_file(result, Path(args.output))
    except (ImageConfigError, OSError) as error:
        print(f"Image configuration error: {error}", file=sys.stderr)
        return 2
    for warning in result["warnings"]:
        print(warning, file=sys.stderr)
    for key, value in result["env"].items():
        print(f"{key}={shlex.quote(value)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
