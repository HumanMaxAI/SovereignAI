"""Select one existing Ollama store using only manifests and file sizes."""
import json
import os
from pathlib import Path
import re
import sys


def inventory(store):
    if not store.is_dir() or store.resolve() != store:
        return set()
    found = set()
    for manifest in (store / "manifests").glob("**/*"):
        if not manifest.is_file() or manifest.resolve() != manifest:
            continue
        try:
            data = json.loads(manifest.read_bytes())
            for layer in [data["config"], *data["layers"]]:
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", layer["digest"]):
                    raise ValueError
                blob = store / "blobs" / layer["digest"].replace(":", "-")
                if blob.resolve() != blob or not blob.is_file() or blob.stat().st_size != layer["size"]:
                    raise ValueError
        except (ValueError, TypeError, KeyError, FileNotFoundError):
            continue
        path = manifest.relative_to(store / "manifests")
        name = str(path.parent).removeprefix("registry.ollama.ai/").removeprefix("library/")
        found.add(f"{name}:{path.name}")
    return found


def select(shared, legacy, requested):
    wanted = {name if ":" in name.split("/")[-1] else name + ":latest" for name in requested}
    primary = requested[0]
    if ":" not in primary.split("/")[-1]:
        primary += ":latest"
    stores = [(None, inventory(shared))]
    for home in sorted(legacy.glob("*")):
        stores.append((home.name, inventory(home / ".ollama/models")))
    def score(item):
        name, models = item
        return primary in models, len(wanted & models), len(models), name is None
    return max(stores, key=score)[0]


def override(selected):
    if not selected:
        return {}
    return {
        "volumes": {"ollama-models": {"name": selected, "external": True}},
        "services": {"inference": {"volumes": [{
            "type": "volume", "source": "ollama-models", "target": "/models",
            "volume": {"subpath": ".ollama/models", "nocopy": True}
        }]}}
    }


if __name__ == "__main__":
    shared = Path("/models")
    os.chown(shared, 65532, 65532)
    home = Path("/home/ollama")
    if home.is_dir():
        status = home.stat()
        if (status.st_uid, status.st_gid) != (65532, 65532):
            os.chown(home, 65532, 65532)
    os.setgroups([])
    os.setgid(65532)
    os.setuid(65532)
    selected = select(shared, Path("/legacy"), sys.argv[1:])
    if selected:
        print(f"Reusing {selected} (.ollama/models only, no copy)", file=sys.stderr)
    print(json.dumps(override(selected)))
