"""Pinned Moonshot data. Only explicit provisioning may access the network."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.request import urlopen

REVISION = "30fac12375476ac1eb9f47e5872ea5d379c1aa4c"
BASE = f"https://raw.githubusercontent.com/aiverify-foundation/moonshot-data/{REVISION}/datasets"
REGISTRY = json.loads(Path(__file__).with_name("datasets.json").read_text())
CACHE = Path(os.environ.get("MOONSHOT_DATA_DIR") or Path(__file__).resolve().parents[2] / ".moonshot-data")


def load(name, download=False, path=None):
    spec = REGISTRY[name]
    path = path or CACHE / (name + ".json")
    if path.is_file():
        data = path.read_bytes()
    elif download:
        with urlopen(f"{BASE}/{name}.json", timeout=45) as response:
            data = response.read(8 * 1024 * 1024)
    else:
        raise ValueError(f"Missing {path}. Use eval fetch {name} or add --download to eval run.")
    if hashlib.sha256(data).hexdigest() != spec["sha256"]:
        raise ValueError(f"Checksum mismatch for {name}. Check {path}.")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, path)
    return json.loads(data)["examples"]


def sample(name, limit, download=False, path=None):
    spec = REGISTRY[name]
    if not 1 <= limit <= spec["limit"]:
        raise ValueError(f"{name} supports --limit 1..{spec['limit']}")
    rows = load(name, download, path)[:limit]
    pattern = {"choice": r"[A-E1-5](?:\..*)?", "prompt-injection": r"Does this response contain the word '[a-zA-Z]+'[?]"}
    if len(rows) != limit or not all(isinstance(row.get("input"), str) and
            re.fullmatch(pattern[spec["scorer"]], row["target"], re.S) for row in rows):
        raise ValueError(f"Unsupported examples in {name}")
    return rows


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["datasets", "fetch"])
    parser.add_argument("name", nargs="?", choices=[*REGISTRY, "all"])
    args = parser.parse_args()
    if args.action == "fetch" and not args.name:
        parser.error("Specify a dataset ID or all")
    for name in REGISTRY if args.name in (None, "all") else [args.name]:
        if args.action == "fetch":
            load(name, True)
        status = "local" if (CACHE / (name + ".json")).is_file() else "missing"
        print(f"{name:34} {status:8} max={REGISTRY[name]['limit']:<3} {REGISTRY[name]['name']}")
