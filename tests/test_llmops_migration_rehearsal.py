"""Fake-Docker and stack.sh contract tests for the upgrade/rollback tool.

These tests never invoke real Docker. They run the real llmops/stack.sh and
llmops/routing/litellm/upgrade.py against a fake docker command, a private
throwaway PostgreSQL 17 cluster, and local HTTP stubs on loopback ports.
"""
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


STACK_FAKE_DOCKER = r'''#!/bin/sh
trace=${FAKE_TRACE:?}
printf 'DOCKER %s\n' "$*" >> "$trace"
case "$1" in
  compose)
    case "$*" in
      *"up -d --wait litellm clock weather"*)
        if [ "${FAKE_COMPOSE_AUTO_FAIL:-0}" = 1 ]; then echo "simulated auto-start failure" >&2; exit 8; fi
        ;;
    esac
    case "$*" in
      *"config --format json"*)
        cat <<'JSON'
{"volumes":{"ollama-models":{"name":"synthetic-models"}},"services":{"litellm":{"image":"pinned","environment":{"MODEL_NAME":"synthetic-chat","EXTRA_ROUTES":""}}}}
JSON
        ;;
      *"port litellm 4000"*) echo "127.0.0.1:4000" ;;
      *"ps -q postgres"*) echo "pg-container-1" ;;
      *"ps -q litellm"*) echo "gw-container-1" ;;
    esac
    ;;
  volume)
    if [ "$2" = inspect ]; then
      case "$3" in
        synthetic-stack-contract*) echo "Error response from daemon: get $3: no such volume" >&2; exit 1 ;;
        *) echo "Error response from daemon: simulated inspect failure" >&2; exit 1 ;;
      esac
    fi
    ;;
  run|ps|stop) ;;
  *) ;;
esac
exit 0
'''

STACK_FAKE_PYTHON = r'''#!/bin/sh
case "$1" in
  */apps/mcp-check/manage.py)
    printf 'MANAGE %s\n' "$2" >> "$FAKE_TRACE"
    if [ "${FAKE_MANAGE_FAIL:-0}" = 1 ]; then exit 9; fi
    exit 0
    ;;
esac
exec "__PYTHON__" "$@"
'''



FAKE_DOCKER = r'''#!/usr/bin/env python3
import contextlib
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import signal
import subprocess
import sys
import time
import uuid

STATE = os.environ["FAKE_STATE"]
PGSOCK = os.environ["FAKE_PG_SOCKET"]
PGBIN = os.environ["FAKE_PG_BIN"]
NS = os.environ["FAKE_NS"]


def dbname(project):
    return NS + "_" + project.replace("-", "_")


def lock_file():
    handle = open(os.path.join(STATE, "lock"), "w")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def rd(name, default):
    path = os.path.join(STATE, name)
    try:
        with open(path, encoding="utf-8") as h:
            return json.load(h)
    except (OSError, ValueError):
        return default


def wr(name, data):
    path = os.path.join(STATE, name)
    tmp = path + ".t%d.%s" % (os.getpid(), uuid.uuid4().hex[:4])
    with open(tmp, "w", encoding="utf-8") as h:
        json.dump(data, h)
    os.replace(tmp, path)


def event(kind, **fields):
    with open(os.path.join(STATE, "events.jsonl"), "a", encoding="utf-8") as h:
        h.write(json.dumps({"event": kind, **fields}, sort_keys=True) + "\n")


def record_call(argv):
    with open(os.path.join(STATE, "calls.jsonl"), "a", encoding="utf-8") as h:
        h.write(json.dumps(argv) + "\n")


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def image_id(ref):
    if "1.110.0" in ref or "8bdd746" in ref:
        return "sha256:oldpinned"
    if "1.115.1" in ref or "67285f" in ref:
        return "sha256:newpinned"
    if "postgres" in ref:
        return "sha256:pgpinned"
    if "redis" in ref:
        return "sha256:redispinned"
    if "ollama" in ref:
        return "sha256:ollamapinned"
    return "sha256:other" + hashlib.sha256(ref.encode()).hexdigest()[:8]


def image_ref_from_id(iid):
    return {"sha256:oldpinned": os.environ.get("FAKE_OLD_IMAGE", "old"),
            "sha256:newpinned": os.environ.get("FAKE_NEW_IMAGE", "new"),
            "sha256:pgpinned": "postgres:19",
            "sha256:redispinned": "redis:8",
            "sha256:ollamapinned": "ollama:0"}.get(iid, iid)


def pg_env():
    return {"LC_ALL": "C", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}


def psql_bin():
    return os.path.join(PGBIN, "psql")


def run_pg_cmd(tool, db, args, stdin=None, stdout=None, stderr=None):
    binary = os.path.join(PGBIN, tool)
    cmd = [binary] + args
    return subprocess.run(cmd, env=pg_env(), input=stdin, stdout=stdout, stderr=stderr)


def sql(db, query):
    r = subprocess.run([psql_bin(), "-X", "-At", "-h", PGSOCK, "-U", "postgres", "-d", db, "-c", query],
                       env=pg_env(), capture_output=True, text=True)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
    return r


def ensure_db(project):
    db = dbname(project)
    role = sql("postgres", "SELECT 1 FROM pg_roles WHERE rolname='litellm'")
    if role.returncode != 0:
        raise SystemExit("fake docker: cannot query postgres")
    if "1" not in role.stdout.split():
        sql("postgres", "CREATE ROLE litellm LOGIN PASSWORD 'synthetic' NOSUPERUSER NOCREATEDB NOCREATEROLE")
    exists = sql("postgres", "SELECT 1 FROM pg_database WHERE datname='%s'" % db)
    if "1" not in exists.stdout.split():
        r = run_pg_cmd("createdb", "postgres", ["-h", PGSOCK, "-U", "postgres", db])
        if r.returncode != 0:
            raise SystemExit("fake docker: createdb failed")
    return db


def block(stage):
    if os.environ.get("FAKE_BLOCK_STAGE") != stage:
        return
    marker = os.environ.get("FAKE_BLOCK_MARKER")
    if marker:
        with open(marker, "w", encoding="utf-8") as h:
            h.write(str(os.getpid()) + "\n")
    release = os.environ.get("FAKE_BLOCK_RELEASE")
    deadline = time.time() + 90
    while time.time() < deadline:
        if release and os.path.exists(release):
            return
        time.sleep(0.02)
    sys.stderr.write("fake docker: block timeout\n")
    raise SystemExit(124)


def container_by_ref(containers, ref):
    for name, ctr in containers.items():
        if name == ref or ctr.get("Id") == ref or ctr.get("Name") == "/" + ref or ctr.get("Name") == ref:
            return ctr
    return None


def make_container(name, project, service, image_ref, mounts=(), running=True, started_at=None):
    iid = image_id(image_ref) if image_ref.startswith("sha256:") else image_id(image_ref)
    ip = "172.30.%d.%d" % ((abs(hash(name)) % 200) + 1, (abs(hash(service)) % 200) + 1)
    env = []
    if service == "litellm":
        env = ["DISABLE_SCHEMA_UPDATE=true", "LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true"]
    return {
        "Id": "id-" + uuid.uuid4().hex[:24],
        "Name": "/" + name,
        "Config": {"Image": image_ref, "Labels": {"com.docker.compose.project": project,
                                                  "com.docker.compose.service": service},
                   "Env": env},
        "Image": iid,
        "State": {"Running": bool(running), "StartedAt": started_at or now_iso()},
        "Mounts": [{"Type": "volume", "Name": m} for m in mounts],
        "NetworkSettings": {"Networks": {"default": {"IPAddress": ip}},
                            "Ports": {"4000/tcp": [{"HostIp": "127.0.0.1", "HostPort": os.environ.get("LITELLM_PORT", "4000")}]}
                            if service == "litellm" else {}},
    }


def child_migration(argv):
    # argv: --migration-child project
    project = argv[1]
    db = dbname(project)
    delay = float(os.environ.get("FAKE_MIGRATE_DELAY", "0.05"))
    fail_after = os.environ.get("FAKE_MIGRATE_FAIL_AFTER")
    rc_only = os.environ.get("FAKE_MIGRATE_RC_ONLY")
    total = int(os.environ.get("FAKE_MIGRATE_TOTAL", "5"))
    if rc_only:
        time.sleep(delay)
        return int(rc_only)
    have = 0
    r = sql(db, "SELECT count(*) FROM _prisma_migrations")
    if r.returncode == 0:
        with contextlib.suppress(ValueError):
            have = int(r.stdout.strip() or "0")
    inserted = 0
    for i in range(have, total + 1):
        time.sleep(delay)
        r = sql(db, "INSERT INTO _prisma_migrations VALUES (%d) ON CONFLICT DO NOTHING" % i)
        if r.returncode != 0:
            return 2
        inserted += 1
        if fail_after is not None and inserted >= int(fail_after):
            return int(os.environ.get("FAKE_MIGRATE_RC", "7"))
    return 0


def cmd_compose(argv):
    project = ""
    profiles = []
    env_files = []
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in ("--project-name", "-p"):
            project = argv[i + 1]; i += 2
        elif argv[i] == "--profile":
            profiles.append(argv[i + 1]); i += 2
        elif argv[i] == "--env-file":
            env_files.append(argv[i + 1]); i += 2
        elif argv[i] in ("-f", "--file"):
            i += 2
        else:
            i += 1
    sub = argv[i:] if i < len(argv) else []
    if not sub:
        return 1
    action = sub[0]
    if action == "config" and "--format" in sub:
        if os.environ.get("FAKE_CONFIG_FAIL"):
            sys.stderr.write("fake compose config failed\n")
            return 1
        image = os.environ.get("LITELLM_IMAGE", "")
        if not image:
            image = os.environ.get("FAKE_DEFAULT_IMAGE", "dhi.io/litellm:1.115.1-debian13@sha256:67285f")
        port = os.environ.get("LITELLM_PORT", "4000")
        g = os.environ.get("LLMOPS_GUARDRAILS", "0")
        mcp = os.environ.get("LLMOPS_MCP", "0")
        agent = os.environ.get("LLMOPS_AGENT", "0")
        langfuse = os.environ.get("LLMOPS_LANGFUSE", "0")
        cidr = os.environ.get("LLMOPS_NETWORK_CIDR", "")
        model_volume = os.environ.get("LLMOPS_MODEL_VOLUME") or "sovereignai-ollama-models"
        routes = "model_list: []\n"
        if g == "1":
            routes += "callbacks: [\"customer_policy.handler\"]\n"
        if langfuse == "1":
            routes += "callbacks: [\"lf_export.handler\"]\n"
        cfg = {
            "name": project,
            "services": {
                "litellm": {"image": image, "environment": {"DISABLE_SCHEMA_UPDATE": "true",
                                                              "LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS": "true",
                                                              "MODEL_NAME": "qwen3.5:2b", "EXTRA_ROUTES": ""},
                            "ports": [{"host_ip": "127.0.0.1", "published": str(port), "target": 4000, "protocol": "tcp"}]},
                "litellm-migrate": {"image": image, "environment": {"DISABLE_SCHEMA_UPDATE": "false"}},
                "postgres": {"image": "postgres:19"},
                "redis": {"image": "redis:8"},
                "inference": {"image": "ollama:0"},
            },
            "configs": {"routes": {"content": routes}},
            "volumes": {
                "postgres19-data": {"name": project + "_postgres19-data"},
                "ollama-models": {"name": model_volume, "external": True},
            },
            "networks": {},
        }
        if g == "1":
            cfg["services"]["litellm"]["volumes"] = ["customer_policy.py"]
        if langfuse == "1":
            cfg["services"]["langfuse"] = {}
            cfg["services"]["lf-worker"] = {}
        if mcp == "1" or agent == "1":
            cfg["services"]["clock"] = {}
            cfg["services"]["weather"] = {}
        if agent == "1":
            cfg["services"]["mcp-agent"] = {}
        net_names = ["gateway", "evaluation", "coordination", "inference", "database"]
        if mcp == "1" or agent == "1":
            net_names += ["tools", "agents", "weather-egress"]
        if langfuse == "1":
            net_names += ["lf-link", "lf-data", "lf-ui"]
        if cidr:
            try:
                block_net = ipaddress.IPv4Network(cidr)
                for name, subnet in zip(net_names, block_net.subnets(new_prefix=28)):
                    cfg["networks"][name] = {"ipam": {"config": [{"subnet": str(subnet)}]}}
            except ValueError:
                cfg["networks"]["bad"] = {"ipam": {"config": [{"subnet": cidr}]}}
        else:
            for name in net_names:
                cfg["networks"][name] = {}
        extra = os.environ.get("FAKE_RENDER_PATCH_JSON")
        if extra:
            patch = json.loads(extra)
            def merge(dst, src):
                for k, v in src.items():
                    if isinstance(v, dict) and isinstance(dst.get(k), dict):
                        merge(dst[k], v)
                    else:
                        dst[k] = v
            merge(cfg, patch)
        sys.stdout.write(json.dumps(cfg))
        return 0
    if action == "port":
        port = os.environ.get("LITELLM_PORT", "4000")
        sys.stdout.write("127.0.0.1:%s\n" % port)
        return 0
    if action == "ps":
        containers = rd("containers.json", {})
        service = sub[-1] if sub else ""
        for ctr in containers.values():
            if ctr.get("Config", {}).get("Labels", {}).get("com.docker.compose.project") == project and \
                    ctr.get("Config", {}).get("Labels", {}).get("com.docker.compose.service") == service:
                sys.stdout.write(ctr["Id"] + "\n")
                return 0
        return 0
    if action == "up":
        image = os.environ.get("LITELLM_IMAGE", "old")
        flags = [x for x in sub[1:]]
        services = []
        j = 0
        while j < len(flags):
            f = flags[j]
            if f in ("--wait-timeout", "-t", "--timeout", "--scale") and j + 1 < len(flags):
                j += 2; continue
            if f.startswith("-"):
                j += 1; continue
            services.append(f); j += 1
        nodeps = "--no-deps" in flags
        if not services:
            services = ["postgres", "redis", "inference", "litellm"]
            if os.environ.get("LLMOPS_MCP") == "1" or os.environ.get("LLMOPS_AGENT") == "1":
                services += ["clock", "weather"]
            if os.environ.get("LLMOPS_AGENT") == "1":
                services += ["mcp-agent"]
        containers = rd("containers.json", {})
        volumes = rd("volumes.json", {})
        networks = rd("networks.json", {})
        for svc in services:
            if svc == "postgres":
                vol_name = project + "_postgres19-data"
                if vol_name not in volumes:
                    volumes[vol_name] = {"Name": vol_name, "Labels": {"com.docker.compose.project": project,
                                                                      "com.docker.compose.volume": "postgres19-data"}}
                ensure_db(project)
                cname = project + "-postgres"
                existing = containers.get(cname)
                if existing is None:
                    containers[cname] = make_container(cname, project, "postgres", "postgres:19",
                                                      mounts=[vol_name])
                else:
                    existing["State"]["Running"] = True
                    existing["State"]["StartedAt"] = now_iso()
                    existing["Mounts"] = [{"Type": "volume", "Name": vol_name}]
            elif svc == "redis":
                cname = project + "-redis"
                existing = containers.get(cname)
                if existing is None:
                    containers[cname] = make_container(cname, project, "redis", "redis:8")
                else:
                    existing["State"]["Running"] = True
                    existing["State"]["StartedAt"] = now_iso()
            elif svc == "inference":
                cname = project + "-inference"
                existing = containers.get(cname)
                if existing is None:
                    containers[cname] = make_container(cname, project, "inference", "ollama:0")
                else:
                    existing["State"]["Running"] = True
                    existing["State"]["StartedAt"] = now_iso()
            elif svc == "litellm":
                cname = project + "-litellm"
                existing = containers.get(cname)
                ref = image
                wanted_port = [{"HostIp": "127.0.0.1", "HostPort": os.environ.get("LITELLM_PORT", "4000")}]
                if existing is None or existing["Config"]["Image"] != ref \
                        or existing["NetworkSettings"]["Ports"].get("4000/tcp") != wanted_port:
                    containers[cname] = make_container(cname, project, "litellm", ref)
                else:
                    existing["State"]["Running"] = True
                    existing["State"]["StartedAt"] = now_iso()
                wr("containers.json", containers)
                wr("volumes.json", volumes)
                wr("networks.json", networks)
                event("up", project=project, services=services, image=ref)
                if os.environ.get("FAKE_BLOCK_STAGE") == "up_litellm":
                    block("up_litellm")
                if os.environ.get("FAKE_FAIL_UP"):
                    sys.stderr.write("fake compose up failed: unhealthy\n")
                    return 1
            else:
                cname = project + "-" + svc
                if cname not in containers:
                    containers[cname] = make_container(cname, project, svc, "dhi.io/litellm:1.115.1-debian13@sha256:67285f")
                else:
                    containers[cname]["State"]["Running"] = True
                    containers[cname]["State"]["StartedAt"] = now_iso()
        wr("containers.json", containers)
        wr("volumes.json", volumes)
        wr("networks.json", networks)
        event("up", project=project, services=services, image=image)
        return 0
    if action == "run":
        args = sub[1:]
        name = None
        rm = "--rm" in args
        service = None
        j = 0
        while j < len(args):
            if args[j] == "--name":
                name = args[j + 1]; j += 2
            elif args[j].startswith("-"):
                j += 1
            else:
                service = args[j]; j += 1
        if service == "postgres-init":
            if os.environ.get("FAKE_FAIL_INIT"):
                return 1
            ensure_db(project)
            sql(dbname(project), "ALTER DATABASE %s OWNER TO litellm" % dbname(project))
            event("postgres_init", project=project)
            return 0
        if service == "litellm-migrate":
            image = os.environ.get("LITELLM_IMAGE", "new")
            if not name:
                name = project + "-migrate-" + uuid.uuid4().hex[:6]
            containers = rd("containers.json", {})
            if name in containers:
                sys.stderr.write('Conflict. The container name "/%s" is already in use\n' % name)
                return 125
            ctr = make_container(name, project, "litellm-migrate", image)
            containers[name] = ctr
            wr("containers.json", containers)
            ev = {"event": "migrate_start", "project": project, "name": name, "id": ctr["Id"], "image": image}
            event("migrate_start", project=project, name=name, id=ctr["Id"], image=image)
            with open(os.path.join(STATE, "migrating"), "w") as h:
                h.write(name)
            # Run migration in a detached child that survives the CLI, like a container.
            child_env = dict(os.environ)
            proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--migration-child", project],
                                    env=child_env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            procs = rd("migration_procs.json", {})
            procs[name] = proc.pid
            wr("migration_procs.json", procs)
            rc = proc.wait()
            containers = rd("containers.json", {})
            if name in containers:
                containers[name]["State"]["Running"] = False
                containers[name]["State"]["ExitCode"] = rc if rc >= 0 else 137
                wr("containers.json", containers)
            event("migrate_end", project=project, name=name, rc=rc)
            sys.stdout.write("synthetic migration output %s\n" % os.environ.get("FAKE_MIGRATE_OUTPUT", ""))
            if rc < 0:
                return 137
            return rc
        sys.stderr.write("fake compose run: unsupported service %r\n" % service)
        return 1
    sys.stderr.write("fake compose: unsupported action %r\n" % action)
    return 1


def main():
    argv = sys.argv[1:]
    if argv and argv[0] == "--migration-child":
        return child_migration(argv)
    record_call(argv)
    if not argv:
        return 1
    if argv[0] == "info":
        return 1 if os.environ.get("FAKE_DOCKER_DOWN") else 0
    if argv[0] == "image" and len(argv) >= 2 and argv[1] == "inspect":
        ref = argv[2] if len(argv) > 2 else ""
        if os.environ.get("FAKE_MISSING_IMAGE") and os.environ["FAKE_MISSING_IMAGE"] in ref:
            sys.stderr.write("Error response from daemon: No such image: %s\n" % ref)
            return 1
        iid = image_id(ref)
        if "old" in ref.lower() and os.environ.get("FAKE_MISSING_OLD_IMAGE"):
            sys.stderr.write("No such image\n"); return 1
        sys.stdout.write(json.dumps([{"Id": iid, "RepoTags": [ref]}]))
        return 0
    if argv[0] == "compose":
        return cmd_compose(argv[1:])
    if argv[0] == "inspect":
        ref = argv[-1]
        containers = rd("containers.json", {})
        ctr = container_by_ref(containers, ref)
        if ctr is None:
            if os.environ.get("FAKE_INSPECT_AMBIGUOUS"):
                sys.stderr.write("Error response from daemon: daemon busy\n"); return 1
            sys.stderr.write("Error response from daemon: No such container: %s\n" % ref)
            return 1
        sys.stdout.write(json.dumps([ctr]))
        return 0
    if argv[0] == "volume" and len(argv) >= 2:
        if argv[1] == "inspect":
            name = argv[-1]
            if os.environ.get("FAKE_VOLUME_INSPECT_ERROR"):
                sys.stderr.write("Error response from daemon: volume driver error\n"); return 1
            volumes = rd("volumes.json", {})
            if name not in volumes:
                sys.stderr.write("Error response from daemon: no such volume: %s\n" % name)
                return 1
            sys.stdout.write(json.dumps([volumes[name]]))
            return 0
        if argv[1] == "ls":
            wanted = None
            if "--filter" in argv:
                f = argv[argv.index("--filter") + 1]
                if f.startswith("label=com.docker.compose.project="):
                    wanted = f.split("=", 2)[2]
            volumes = rd("volumes.json", {})
            for name, data in sorted(volumes.items()):
                if wanted is None or (data.get("Labels") or {}).get("com.docker.compose.project") == wanted:
                    sys.stdout.write(name + "\n")
            return 0
        if argv[1] == "create":
            name = argv[-1]
            label = None
            if "--label" in argv:
                label = argv[argv.index("--label") + 1]
            volumes = rd("volumes.json", {})
            if name not in volumes:
                labels = {}
                if label and "=" in label:
                    k, v = label.split("=", 1); labels[k] = v
                volumes[name] = {"Name": name, "Labels": labels}
                wr("volumes.json", volumes)
            sys.stdout.write(name + "\n")
            return 0
        if argv[1] == "rm":
            if os.environ.get("FAKE_BLOCK_STAGE") == "cleanup_rm":
                block("cleanup_rm")
            name = argv[2]
            if os.environ.get("FAKE_FAIL_VOLUME_RM") == name:
                sys.stderr.write("simulated volume remove failure\n"); return 1
            volumes = rd("volumes.json", {})
            if name not in volumes:
                sys.stderr.write("no such volume\n"); return 1
            volumes.pop(name)
            wr("volumes.json", volumes)
            event("volume_rm", name=name)
            return 0
    if argv[0] == "network" and len(argv) >= 2:
        if argv[1] == "inspect":
            name = argv[-1]
            networks = rd("networks.json", {})
            if name not in networks:
                sys.stderr.write("Error response from daemon: network %s not found\n" % name)
                return 1
            sys.stdout.write(json.dumps([networks[name]]))
            return 0
        if argv[1] == "ls":
            wanted = None
            if "--filter" in argv:
                f = argv[argv.index("--filter") + 1]
                if f.startswith("label=com.docker.compose.project="):
                    wanted = f.split("=", 2)[2]
            networks = rd("networks.json", {})
            for name, data in sorted(networks.items()):
                if wanted is None or (data.get("Labels") or {}).get("com.docker.compose.project") == wanted:
                    sys.stdout.write(name + "\n")
            return 0
        if argv[1] == "rm":
            name = argv[2]
            if os.environ.get("FAKE_FAIL_NETWORK_RM") == name:
                sys.stderr.write("simulated network remove failure\n"); return 1
            networks = rd("networks.json", {})
            if name not in networks:
                sys.stderr.write("no such network\n"); return 1
            networks.pop(name)
            wr("networks.json", networks)
            event("network_rm", name=name)
            return 0
    if argv[0] == "ps":
        filters = []
        for idx, val in enumerate(argv):
            if val == "--filter" and idx + 1 < len(argv):
                filters.append(argv[idx + 1])
        containers = rd("containers.json", {})
        for ctr in containers.values():
            labels = ctr.get("Config", {}).get("Labels", {})
            ok = True
            for f in filters:
                if f.startswith("label="):
                    k, v = f[len("label="):].split("=", 1)
                    if labels.get(k) != v:
                        ok = False
                elif f.startswith("volume="):
                    v = f[len("volume="):]
                    if not any(m.get("Name") == v for m in ctr.get("Mounts", [])):
                        ok = False
            if ok:
                sys.stdout.write(ctr["Id"] + "\n")
        return 0
    if argv[0] == "stop":
        ref = argv[-1]
        containers = rd("containers.json", {})
        ctr = container_by_ref(containers, ref)
        if ctr is None:
            sys.stderr.write("Error response from daemon: No such container: %s\n" % ref)
            return 1
        if os.environ.get("FAKE_FAIL_STOP"):
            sys.stderr.write("simulated stop failure\n"); return 1
        ctr["State"]["Running"] = False
        wr("containers.json", containers)
        event("stop", id=ctr["Id"], name=ctr.get("Name", "").lstrip("/"),
              project=ctr.get("Config", {}).get("Labels", {}).get("com.docker.compose.project"))
        return 0
    if argv[0] == "kill":
        ref = argv[-1]
        containers = rd("containers.json", {})
        ctr = container_by_ref(containers, ref)
        if ctr is None:
            sys.stderr.write("Error response from daemon: No such container: %s\n" % ref)
            return 1
        if os.environ.get("FAKE_NOKILL"):
            sys.stderr.write("simulated kill failure\n"); return 1
        name = ctr.get("Name", "").lstrip("/")
        procs = rd("migration_procs.json", {})
        if name in procs:
            with contextlib.suppress(OSError):
                os.kill(procs[name], signal.SIGKILL)
        ctr["State"]["Running"] = False
        ctr["State"]["ExitCode"] = 137
        wr("containers.json", containers)
        event("kill", id=ctr["Id"], name=name,
              project=ctr.get("Config", {}).get("Labels", {}).get("com.docker.compose.project"))
        return 0
    if argv[0] == "rm":
        if os.environ.get("FAKE_BLOCK_STAGE") == "cleanup_rm":
            block("cleanup_rm")
        ref = argv[-1]
        containers = rd("containers.json", {})
        ctr = container_by_ref(containers, ref)
        if ctr is None:
            sys.stderr.write("no such container\n"); return 1
        name = ctr.get("Name", "").lstrip("/")
        if os.environ.get("FAKE_FAIL_RM_CONTAINER") == name:
            sys.stderr.write("simulated container remove failure\n"); return 1
        containers.pop(name, None)
        wr("containers.json", containers)
        event("rm", id=ctr["Id"], name=name,
              project=ctr.get("Config", {}).get("Labels", {}).get("com.docker.compose.project"))
        return 0
    if argv[0] == "run":
        # stack.sh prepare_models runs the pinned model-cache helper with stdin.
        if os.environ.get("FAKE_BLOCK_STAGE") == "prepare_models":
            block("prepare_models")
        if "-i" in argv:
            with contextlib.suppress(Exception):
                sys.stdin.buffer.read()
            return 0
        return 0
    if argv[0] == "exec":
        i = 1
        while i < len(argv) and argv[i].startswith("-"):
            if argv[i] == "-e" and i + 1 < len(argv):
                i += 2
            else:
                i += 1
        ref = argv[i]
        command = argv[i + 1:]
        containers = rd("containers.json", {})
        ctr = container_by_ref(containers, ref)
        if ctr is None:
            sys.stderr.write("Error response from daemon: No such container: %s\n" % ref)
            return 1
        project = ctr.get("Config", {}).get("Labels", {}).get("com.docker.compose.project", "")
        db = dbname(project)
        if command and command[0] == "pg_dump":
            if os.environ.get("FAKE_BLOCK_STAGE") == "pg_dump":
                block("pg_dump")
            args = []
            j = 1
            while j < len(command):
                if command[j] == "-h":
                    args += ["-h", PGSOCK]; j += 2
                elif command[j] == "-p":
                    j += 2
                elif command[j] == "-d" and j + 1 < len(command) and command[j + 1] == "litellm":
                    args += ["-d", db]; j += 2
                else:
                    args.append(command[j]); j += 1
            if os.environ.get("FAKE_FAIL_PGDUMP"):
                sys.stderr.write("simulated pg_dump failure\n"); return 1
            result = run_pg_cmd("pg_dump", db, args)
            return result.returncode
        if command and command[0] == "pg_restore":
            if "--list" in command:
                if os.environ.get("FAKE_FAIL_PGDUMP_LIST"):
                    sys.stderr.write("simulated pg_restore list failure\n"); return 1
                result = run_pg_cmd("pg_restore", db, command[1:])
                return result.returncode
            if os.environ.get("FAKE_BLOCK_STAGE") == "restore":
                block("restore")
            args = []
            j = 1
            while j < len(command):
                if command[j] == "-h":
                    args += ["-h", PGSOCK]; j += 2
                elif command[j] == "-U" and j + 1 < len(command) and command[j + 1] == "postgres":
                    args += ["-U", "postgres"]; j += 2
                elif command[j] == "-d" and j + 1 < len(command) and command[j + 1] == "litellm":
                    args += ["-d", db]; j += 2
                else:
                    args.append(command[j]); j += 1
            # remove -U duplication? psql env trust; keep args
            if os.environ.get("FAKE_FAIL_RESTORE"):
                sys.stderr.write("simulated pg_restore failure\n"); return 1
            result = run_pg_cmd("pg_restore", db, args)
            return result.returncode
        if command and command[0] == "psql":
            joined = " ".join(command)
            if "current_database(), current_user" in joined:
                sys.stdout.write("litellm|postgres\n")
                return 0
            if "pg_stat_activity" in joined:
                rogue = os.environ.get("FAKE_PG_ROGUE_CLIENT")
                if rogue:
                    sys.stdout.write(rogue + "\n")
                    return 0
                # A running migration container is a database client, as with a real engine.
                for other in containers.values():
                    labels = other["Config"]["Labels"]
                    if labels.get("com.docker.compose.project") == project and other["State"]["Running"] \
                            and labels.get("com.docker.compose.service") == "litellm-migrate":
                        sys.stdout.write("77|172.30.9.9|litellm|migrate\n")
                        return 0
            args = []
            j = 1
            while j < len(command):
                if command[j] == "-h":
                    args += ["-h", PGSOCK]; j += 2
                elif command[j] == "-p":
                    j += 2
                elif command[j] == "-d" and j + 1 < len(command) and command[j + 1] == "litellm":
                    args += ["-d", db]; j += 2
                else:
                    args.append(command[j]); j += 1
            result = run_pg_cmd("psql", db, args)
            return result.returncode
        if command and command[0] == "pg_isready":
            return 0
        sys.stderr.write("fake docker exec: unsupported command %r\n" % (command[:1],))
        return 1
    sys.stderr.write("fake docker: unhandled %r\n" % (argv,))
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''

class StackUpServiceContracts(unittest.TestCase):
    """Real stack.sh + fake docker: explicit service starts must not auto-up MCP."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.trace = self.base / "trace.log"
        docker = self.bin / "docker"
        docker.write_text(STACK_FAKE_DOCKER, encoding="utf-8")
        docker.chmod(0o755)
        python = self.bin / "python3"
        python.write_text(STACK_FAKE_PYTHON.replace("__PYTHON__", sys.executable), encoding="utf-8")
        python.chmod(0o755)
        self.env_file = self.base / ".env"
        self.env_file.write_text(
            "SOVEREIGNAI_IMAGES=dhi\n"
            "LITELLM_MASTER_KEY=sk-synthetic-stack-contract\n"
            "POSTGRES_PASSWORD=synthetic\n"
            "LITELLM_DB_PASSWORD=synthetic\n"
            "LITELLM_SALT_KEY=synthetic\n"
            "REDIS_PASSWORD=synthetic\n",
            encoding="utf-8",
        )
        self.env_file.chmod(0o600)
        self.env = {
            "PATH": os.pathsep.join([str(self.bin), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]),
            "HOME": str(self.base),
            "TMPDIR": str(self.base),
            "FAKE_TRACE": str(self.trace),
            "LLMOPS_ENV_FILE": str(self.env_file),
            "LLMOPS_PROJECT_NAME": "synthetic-stack-contract",
            "LLMOPS_GUARDRAILS": "1",
            "LLMOPS_MCP": "1",
            "LLMOPS_AGENT": "1",
            "LLMOPS_LANGFUSE": "0",
            "LC_ALL": "C",
        }

    def run_stack(self, args, flags=None):
        if self.trace.exists():
            self.trace.unlink()
        env = dict(self.env)
        if flags:
            env.update(flags)
        result = subprocess.run(
            ["/bin/sh", str(ROOT / "llmops/stack.sh"), "opc", *args],
            env=env,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.trace.read_text(encoding="utf-8").splitlines()

    def test_explicit_service_up_does_not_auto_start_mcp_services(self):
        for mcp in ("1", "0"):
            flags = {
                "LLMOPS_MCP": mcp,
                "LLMOPS_AGENT": "1" if mcp == "1" else "0",
                "LLMOPS_GUARDRAILS": "1",
                "LLMOPS_LANGFUSE": "0",
            }
            for service in ("postgres", "redis", "litellm"):
                with self.subTest(mcp=mcp, service=service):
                    lines = self.run_stack(["up", "-d", "--wait", "--no-deps", service], flags)
                    up_lines = [line for line in lines if line.startswith("DOCKER compose") and " up " in line]
                    self.assertEqual(len(up_lines), 1, lines)
                    self.assertIn("up -d --wait --no-deps " + service, up_lines[0])
                    self.assertFalse(any("litellm clock weather" in line for line in lines), lines)
                    self.assertFalse(any(line.startswith("MANAGE ") for line in lines), lines)

    def test_full_up_still_runs_implicit_mcp_start_but_no_deps_is_preserved(self):
        lines = self.run_stack(["up", "-d", "--wait"])
        auto = [i for i, line in enumerate(lines) if line.startswith("DOCKER compose") and "up -d --wait litellm clock weather" in line]
        main = [i for i, line in enumerate(lines) if line.startswith("DOCKER compose") and line.endswith(" up -d --wait")]
        self.assertEqual(len(auto), 1, lines)
        self.assertEqual(len(main), 1, lines)
        self.assertLess(auto[0], main[0], lines)
        self.assertEqual([line for line in lines if line.startswith("MANAGE ")], ["MANAGE setup"])
        lines = self.run_stack(["up", "-d", "--wait", "--wait-timeout", "180"])
        self.assertTrue(any("up -d --wait litellm clock weather" in line for line in lines))
        self.assertTrue(any(line.endswith(" up -d --wait --wait-timeout 180") for line in lines))
        lines = self.run_stack(["up", "-d", "--wait", "--no-deps"])
        self.assertFalse(any("litellm clock weather" in line for line in lines), lines)
        self.assertTrue(any(line.endswith(" up -d --wait --no-deps") for line in lines), lines)
        self.assertFalse(any(line.startswith("MANAGE ") for line in lines), lines)



class StackUpParserContracts(unittest.TestCase):
    """Real stack.sh + fake docker tests for the up parser, presets and hints."""

    setUp = StackUpServiceContracts.setUp

    def run_stack_result(self, args, flags=None, mode="opc"):
        if self.trace.exists():
            self.trace.unlink()
        env = dict(self.env)
        if flags:
            env.update(flags)
        return subprocess.run(
            ["/bin/sh", str(ROOT / "llmops/stack.sh"), *mode.split(), *args],
            env=env,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        ), (self.trace.read_text(encoding="utf-8").splitlines() if self.trace.exists() else [])

    def assert_full_auto(self, lines, result, args):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        auto = [line for line in lines if line.startswith("DOCKER compose") and "up -d --wait litellm clock weather" in line]
        main = [line for line in lines if line.startswith("DOCKER compose") and line.endswith(" " + " ".join(args))]
        self.assertEqual(len(auto), 1, lines)
        self.assertEqual(len(main), 1, lines)
        self.assertEqual(result.stderr, "")
        self.assertEqual([line for line in lines if line.startswith("MANAGE ")], ["MANAGE setup"])

    def assert_skipped(self, lines, result, args):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(any("litellm clock weather" in line for line in lines), lines)
        main = [line for line in lines if line.startswith("DOCKER compose") and line.endswith(" " + " ".join(args))]
        self.assertEqual(len(main), 1, lines)
        self.assertFalse(any(line.startswith("MANAGE ") for line in lines), lines)
        hint_lines = [line for line in result.stderr.splitlines() if "MCP auto-start skipped" in line]
        self.assertEqual(len(hint_lines), 1, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("Agent key binding", hint_lines[0])
        self.assertIn("trace-ID", hint_lines[0])
        self.assertIn("full 'up'", hint_lines[0])

    def test_explicit_services_and_no_deps_skip_with_stderr_hint(self):
        cases = [
            ["up", "-d", "--wait", "postgres"],
            ["up", "-d", "--wait", "litellm"],
            ["up", "-d", "--wait", "clock"],
            ["up", "-d", "--wait", "weather"],
            ["up", "-d", "--wait", "mcp-agent"],
            ["up", "-d", "--wait", "--", "litellm"],
            ["up", "-d", "--wait", "--no-deps"],
            ["up", "-d", "--wait", "--no-deps=true"],
            ["up", "-d", "--wait", "--no-deps=1"],
        ]
        for args in cases:
            with self.subTest(args=args):
                result, lines = self.run_stack_result(args)
                self.assert_skipped(lines, result, args)

    def test_no_deps_false_is_full_start(self):
        for value in ("false", "0"):
            args = ["up", "-d", "--wait", "--no-deps=" + value]
            with self.subTest(value=value):
                result, lines = self.run_stack_result(args)
                self.assert_full_auto(lines, result, args)

    def test_short_option_value_forms_are_full_start(self):
        cases = [
            ["up", "-dt", "5"],
            ["up", "-dt5"],
            ["up", "-d", "-t", "5"],
            ["up", "-d", "-t5"],
            ["up", "-t", "5"],
            ["up", "-t5"],
            ["up", "-d", "--wait", "-dt", "5"],
        ]
        for args in cases:
            with self.subTest(args=args):
                result, lines = self.run_stack_result(args)
                self.assert_full_auto(lines, result, args)

    def test_value_option_matrix_is_full_start(self):
        cases = [
            ["up", "--wait-timeout", "180"],
            ["up", "--wait-timeout=180"],
            ["up", "--scale", "x=1"],
            ["up", "--scale=x=1"],
            ["up", "--timeout", "5"],
            ["up", "--timeout=5"],
            ["up", "--pull", "always"],
            ["up", "--pull=always"],
            ["up", "--attach", "x"],
            ["up", "--attach=x"],
            ["up", "--no-attach", "x"],
            ["up", "--no-attach=x"],
            ["up", "--exit-code-from", "x"],
            ["up", "--exit-code-from=x"],
            ["up", "--"],
        ]
        for args in cases:
            with self.subTest(args=args):
                result, lines = self.run_stack_result(args)
                self.assert_full_auto(lines, result, args)

    def test_profile_before_up_does_not_auto_start(self):
        result, lines = self.run_stack_result(["--profile", "mcp", "up"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(any("litellm clock weather" in line for line in lines), lines)
        self.assertEqual(result.stderr, "")
        self.assertTrue(any(line.startswith("DOCKER compose") and "--profile mcp up" in line for line in lines), lines)

    def test_presets_standard_advanced_minimal_unified_enterprise(self):
        with self.subTest(mode="standard_full"):
            result, lines = self.run_stack_result(["up", "-d", "--wait"], mode="opc standard")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(any("--profile standard" in line for line in lines), lines)
            self.assertTrue(any("up -d --wait litellm clock weather" in line for line in lines), lines)
            self.assertEqual(result.stderr, "")
        with self.subTest(mode="standard_explicit_service"):
            args = ["up", "-d", "--wait", "postgres"]
            result, lines = self.run_stack_result(args, mode="opc standard")
            self.assert_skipped(lines, result, args)
            self.assertTrue(any("--profile standard" in line for line in lines), lines)
        with self.subTest(mode="advanced_full"):
            result, lines = self.run_stack_result(["up", "-d", "--wait"], mode="opc advanced")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(any("--profile advanced" in line for line in lines), lines)
            self.assertTrue(any("up -d --wait litellm clock weather" in line for line in lines), lines)
            self.assertTrue(any("--env-file" in line and ".env.langfuse" in line for line in lines), lines)
            self.assertEqual(result.stderr, "")
        with self.subTest(mode="advanced_explicit_service"):
            args = ["up", "-d", "--wait", "--no-deps", "postgres"]
            result, lines = self.run_stack_result(args, mode="opc advanced")
            self.assert_skipped(lines, result, args)
        with self.subTest(mode="minimal_full"):
            result, lines = self.run_stack_result(["up", "-d", "--wait"], mode="opc minimal", flags={"LLMOPS_MCP": "0", "LLMOPS_AGENT": "0"})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(any("litellm clock weather" in line for line in lines), lines)
            self.assertFalse(any(line.startswith("MANAGE ") for line in lines), lines)
            self.assertEqual(result.stderr, "")
            self.assertTrue(any("--profile" not in line and "up -d --wait" in line for line in lines), lines)
        with self.subTest(mode="unified_full"):
            result, lines = self.run_stack_result(["up", "-d", "--wait"], mode="opc unified")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(any("--profile advanced" in line for line in lines), lines)
            self.assertTrue(any("up -d --wait litellm clock weather" in line for line in lines), lines)
            self.assertEqual(result.stderr, "")
        with self.subTest(mode="enterprise_full"):
            flags = {"LLMOPS_MCP": "0", "LLMOPS_AGENT": "0", "LLMOPS_LANGFUSE": "0"}
            result, lines = self.run_stack_result(["up", "-d", "--wait"], mode="enterprise", flags=flags)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(any("compose.enterprise.yaml" in line for line in lines), lines)
            self.assertFalse(any("litellm clock weather" in line for line in lines), lines)
            self.assertEqual(result.stderr, "")

    def test_agent_implies_mcp_auto_start_and_skip_hint(self):
        flags = {"LLMOPS_MCP": "0", "LLMOPS_AGENT": "1", "LLMOPS_LANGFUSE": "0"}
        with self.subTest(case="full"):
            result, lines = self.run_stack_result(["up", "-d", "--wait"], flags=flags)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(any("up -d --wait litellm clock weather" in line for line in lines), lines)
            self.assertEqual(result.stderr, "")
        with self.subTest(case="explicit"):
            args = ["up", "-d", "--wait", "mcp-agent"]
            result, lines = self.run_stack_result(args, flags=flags)
            self.assert_skipped(lines, result, args)

    def test_registration_and_auto_start_failures_stop_before_main_up(self):
        with self.subTest(case="registration_failure"):
            result, lines = self.run_stack_result(["up", "-d", "--wait"], flags={"FAKE_MANAGE_FAIL": "1"})
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(any(line.startswith("MANAGE setup") for line in lines), lines)
            self.assertFalse(any(line.startswith("DOCKER compose") and line.endswith(" up -d --wait") for line in lines), lines)
        with self.subTest(case="auto_start_failure"):
            result, lines = self.run_stack_result(["up", "-d", "--wait"], flags={"FAKE_COMPOSE_AUTO_FAIL": "1"})
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(any("up -d --wait litellm clock weather" in line for line in lines), lines)
            self.assertFalse(any(line.startswith("MANAGE ") for line in lines), lines)
            self.assertFalse(any(line.startswith("DOCKER compose") and line.endswith(" up -d --wait") for line in lines), lines)




import contextlib
import fcntl
import hashlib
import importlib.util
import socket
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "llmops/routing/litellm/upgrade.sh"
PGBIN = "/opt/homebrew/opt/postgresql@17/bin"
OLD_IMAGE = "dhi.io/litellm:1.110.0-debian13@sha256:8bdd746eecced28bdda7147c577ec3219e45747ec373572cea4a5ed2178142a6"
NEW_IMAGE = "dhi.io/litellm:1.115.1-debian13@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc"
MASTER_KEY = "synthetic-master-token"


def token_for(alias):
    return hashlib.sha256(("synthetic-key-" + alias).encode()).hexdigest()


def db_name(ns, project):
    return ns + "_" + project.replace("-", "_")


def now_iso():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def image_id(ref):
    if "1.110.0" in ref or "8bdd746" in ref:
        return "sha256:oldpinned"
    if "1.115.1" in ref or "67285f" in ref:
        return "sha256:newpinned"
    if "postgres" in ref:
        return "sha256:pgpinned"
    if "redis" in ref:
        return "sha256:redispinned"
    if "ollama" in ref:
        return "sha256:ollamapinned"
    return "sha256:other" + hashlib.sha256(ref.encode()).hexdigest()[:8]


def _handler(control):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            control["requests"] = control.get("requests", 0) + 1
            delay = control.get("delay", 0.0)
            if delay:
                time.sleep(delay)
            if self.path.startswith("/health/readiness"):
                code = control.get("health", 200)
                body = b'{"db":"connected","status":"healthy"}' if code == 200 else b'{"db":"error"}'
            elif self.path.startswith("/health/liveliness"):
                code = 200
                body = b'{"status":"healthy"}'
            elif self.path.startswith("/key/list"):
                auth = self.headers.get("Authorization", "")
                code = 200 if auth == "Bearer " + control["master"] else 401
                if code == 200:
                    code = control.get("admin", 200)
                body = b'{"data":[]}' if code == 200 else b'{"error":"unauthorized"}'
            else:
                code = 404
                body = b'{}'
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return Handler


class ToolBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (Path(PGBIN) / "initdb").exists():
            raise unittest.SkipTest("private PostgreSQL 17 binaries are required for fake-docker tests")
        cls._class_tmp = tempfile.TemporaryDirectory(prefix="upgrade-tool-pg-")
        cdir = Path(cls._class_tmp.name)
        os.chmod(cdir, 0o700)
        cls.pg_sock = cdir / "socket"
        cls.pg_data = cdir / "data"
        cls.pg_sock.mkdir()
        subprocess.run([PGBIN + "/initdb", "-D", str(cls.pg_data), "-U", "postgres", "-A", "trust"],
                       check=True, capture_output=True)
        subprocess.run([PGBIN + "/pg_ctl", "-D", str(cls.pg_data), "-o",
                        "-k %s -c listen_addresses='' -c fsync=off -c max_connections=200" % cls.pg_sock,
                        "-l", str(cdir / "pg.log"), "-w", "start"], check=True, capture_output=True)
        subprocess.run([PGBIN + "/psql", "-X", "-h", str(cls.pg_sock), "-U", "postgres",
                        "-c", "CREATE ROLE litellm LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE"],
                       check=True, capture_output=True)
        cls.http_control = {"health": 200, "admin": 200, "delay": 0.0, "master": MASTER_KEY}
        cls.servers = []
        cls.ports = []
        for _ in range(2):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            server = ThreadingHTTPServer(("127.0.0.1", port), _handler(cls.http_control))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.servers.append(server)
            cls.ports.append(port)
        cls.upgrade_port, cls.rollback_port = cls.ports

    @classmethod
    def tearDownClass(cls):
        for server in getattr(cls, "servers", []):
            server.shutdown()
            server.server_close()
        if hasattr(cls, "pg_data") and (cls.pg_data / "postmaster.pid").exists():
            subprocess.run([PGBIN + "/pg_ctl", "-D", str(cls.pg_data), "-m", "fast", "stop"],
                           capture_output=True)
        if hasattr(cls, "_class_tmp"):
            cls._class_tmp.cleanup()

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="upgrade-tool-case-")
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        os.chmod(self.base, 0o700)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.fake_state = self.base / "fake"
        self.fake_state.mkdir()
        self.tmpdir = self.base / "tmp"
        self.tmpdir.mkdir(mode=0o700)
        (self.base / "home").mkdir()
        fake_script = self.base / "fake_docker.py"
        fake_script.write_text(FAKE_DOCKER, encoding="utf-8")
        docker_wrapper = self.bin / "docker"
        docker_wrapper.write_text('#!/bin/sh\nexec "%s" -I "%s" "$@"\n' % (sys.executable, fake_script),
                                  encoding="utf-8")
        docker_wrapper.chmod(0o755)
        python_wrapper = self.bin / "python3"
        python_wrapper.write_text('#!/bin/sh\nexec "%s" "$@"\n' % sys.executable, encoding="utf-8")
        python_wrapper.chmod(0o755)
        self.env_file = self.base / "private.env"
        self.env_file.write_text(
            "LITELLM_MASTER_KEY=%s\n"
            "POSTGRES_PASSWORD=synthetic-pg-password\n"
            "LITELLM_DB_PASSWORD=synthetic-db-password\n"
            "LITELLM_SALT_KEY=synthetic-salt\n"
            "REDIS_PASSWORD=synthetic-redis-password\n"
            "OLLAMA_MODEL=qwen3.5:2b\n"
            "LITELLM_PORT=%d\n" % (MASTER_KEY, self.upgrade_port), encoding="utf-8")
        self.env_file.chmod(0o600)
        self.ns = "ns" + uuid.uuid4().hex[:8]
        self.project = "sai-upg-" + uuid.uuid4().hex[:6]
        self.state_dir = self.base / "state"
        self.model_volume = "sai-model-" + uuid.uuid4().hex[:8]
        self.write_fake("containers.json", {})
        self.write_fake("volumes.json", {self.model_volume: {"Name": self.model_volume, "Labels": {}}})
        self.write_fake("networks.json", {})
        self.env = {
            "PATH": os.pathsep.join([str(self.bin), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]),
            "HOME": str(self.base / "home"),
            "TMPDIR": str(self.tmpdir),
            "FAKE_STATE": str(self.fake_state),
            "FAKE_PG_SOCKET": str(self.pg_sock),
            "FAKE_PG_BIN": PGBIN,
            "FAKE_NS": self.ns,
            "LC_ALL": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.http_control.update({"health": 200, "admin": 200, "delay": 0.0})
        self.assertEqual(shutil.which("docker", path=self.env["PATH"]), str(docker_wrapper))

    @staticmethod
    def tool_module():
        spec = importlib.util.spec_from_file_location("upgrade_tool_mod", ROOT / "llmops/routing/litellm/upgrade.py")
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(mod)
        return mod

    def write_fake(self, name, data):
        (self.fake_state / name).write_text(json.dumps(data), encoding="utf-8")

    def read_fake(self, name, default=None):
        path = self.fake_state / name
        if not path.exists():
            return {} if default is None else default
        return json.loads(path.read_text(encoding="utf-8"))

    def events(self):
        path = self.fake_state / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def calls(self):
        path = self.fake_state / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def clear_logs(self):
        for name in ("events.jsonl", "calls.jsonl"):
            target = self.fake_state / name
            if target.exists():
                target.unlink()

    def mutating_events(self):
        return [e for e in self.events() if e.get("event") in (
            "stop", "kill", "rm", "volume_rm", "network_rm", "up", "migrate_start", "postgres_init")]

    def psql(self, project, query, timeout=60):
        db = db_name(self.ns, project)
        result = subprocess.run([PGBIN + "/psql", "-X", "-At", "-v", "ON_ERROR_STOP=1",
                                 "-h", str(self.pg_sock), "-U", "postgres", "-d", db, "-c", query],
                                env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, capture_output=True,
                                text=True, timeout=timeout)
        if result.returncode != 0:
            raise AssertionError("psql failed: %s\n%s" % (query[:200], result.stderr))
        return result.stdout.strip()

    def create_database(self, project):
        db = db_name(self.ns, project)
        result = subprocess.run([PGBIN + "/createdb", "-h", str(self.pg_sock), "-U", "postgres", db],
                                env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        if result.returncode != 0:
            raise AssertionError("createdb failed: " + result.stderr)

    def make_container(self, name, project, service, image_ref, running=True, mounts=(), started_at=None):
        return {
            "Id": "id-" + uuid.uuid4().hex[:24],
            "Name": "/" + name,
            "Config": {"Image": image_ref,
                       "Labels": {"com.docker.compose.project": project,
                                  "com.docker.compose.service": service},
                       "Env": ["DISABLE_SCHEMA_UPDATE=true", "LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true"] if service == "litellm" else []},
            "Image": image_id(image_ref),
            "State": {"Running": bool(running), "StartedAt": started_at or now_iso()},
            "Mounts": [{"Type": "volume", "Name": m} for m in mounts],
            "NetworkSettings": {"Networks": {"default": {"IPAddress": "172.30.1.%d" % (abs(hash(name)) % 200 + 2)}},
                                "Ports": {"4000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(self.upgrade_port)}]}},
        }

    def setup_project(self, project=None, keys=("a", "b"), blocked_keys=(), forced_blocked=(),
                      teams=(("t1", "team one", False, 100),),
                      users=(("u1", "u1@example.invalid", 100),),
                      agents=(("ag1", "agent one", True),),
                      aliases=None, migrations=1, empty_db=False):
        project = project or self.project
        aliases = aliases or {}
        self.create_database(project)
        self.psql(project, '''
CREATE TABLE "LiteLLM_VerificationToken"(token text primary key, key_alias text, blocked boolean,
  expires timestamp, team_id text, user_id text, max_budget double precision, models text[],
  metadata jsonb, permissions jsonb, object_permission_id text);
CREATE TABLE "LiteLLM_TeamTable"(team_id text primary key, team_alias text, blocked boolean,
  max_budget double precision, models text[], metadata jsonb);
CREATE TABLE "LiteLLM_UserTable"(user_id text primary key, user_email text, user_alias text,
  user_role text, max_budget double precision, models text[], team_id text, metadata jsonb);
CREATE TABLE "LiteLLM_AgentsTable"(agent_id text primary key, agent_name text, enabled boolean,
  kill_switch jsonb, litellm_params jsonb, static_headers jsonb);
CREATE TABLE "LiteLLM_AgentIdentity"(agent_id text primary key, active boolean, provider text);
CREATE TABLE "LiteLLM_OrganizationTable"(organization_id text primary key, organization_alias text,
  blocked boolean, max_budget double precision);
CREATE TABLE "LiteLLM_TeamMembership"(user_id text, team_id text, budget_id text);
CREATE TABLE "LiteLLM_MCPServerTable"(server_id text primary key, server_name text, status text);
CREATE TABLE "_prisma_migrations"(id int primary key);
''')
        if empty_db:
            keys = ()
            teams = ()
            users = ()
            agents = ()
        else:
            for i in range(migrations):
                self.psql(project, "INSERT INTO _prisma_migrations VALUES (%d);" % i)
        for key in keys:
            alias = aliases.get(key, key)
            blocked = "true" if (key in blocked_keys or key in forced_blocked) else "false"
            alias_sql = alias.replace("'", "''")
            self.psql(project, 'INSERT INTO "LiteLLM_VerificationToken"(token,key_alias,blocked,user_id,team_id,models) '
                               "VALUES ('%s','%s',%s,'u1','t1','{synthetic}');" % (token_for(key), alias_sql, blocked))
        for team_id, alias, blocked, budget in teams:
            self.psql(project, 'INSERT INTO "LiteLLM_TeamTable"(team_id,team_alias,blocked,max_budget,models) '
                               "VALUES ('%s','%s',%s,%s,'{synthetic}');" % (
                                   team_id, alias.replace("'", "''"), "true" if blocked else "false", budget))
        for user_id, email, budget in users:
            self.psql(project, 'INSERT INTO "LiteLLM_UserTable"(user_id,user_email,user_role,max_budget,models) '
                               "VALUES ('%s','%s','internal_user',%s,'{synthetic}');" % (user_id, email.replace("'", "''"), budget))
        for agent_id, name, enabled in agents:
            self.psql(project, 'INSERT INTO "LiteLLM_AgentsTable"(agent_id,agent_name,enabled,kill_switch) '
                               "VALUES ('%s','%s',%s,'{}');" % (agent_id, name.replace("'", "''"), "true" if enabled else "false"))
            self.psql(project, 'INSERT INTO "LiteLLM_AgentIdentity"(agent_id,active,provider) '
                               "VALUES ('%s',%s,'synthetic');" % (agent_id, "true" if enabled else "false"))
        if not empty_db:
            self.psql(project, 'INSERT INTO "LiteLLM_OrganizationTable"(organization_id,organization_alias,blocked,max_budget) '
                               "VALUES ('org1','org one',false,100);")
        containers = self.read_fake("containers.json")
        volumes = self.read_fake("volumes.json")
        networks = self.read_fake("networks.json")
        volume = project + "_postgres19-data"
        volumes[volume] = {"Name": volume, "Labels": {"com.docker.compose.project": project,
                                                       "com.docker.compose.volume": "postgres19-data"}}
        # The inference service of every existing installation already mounts this volume.
        home = project + "_ollama-home"
        volumes[home] = {"Name": home, "Labels": {"com.docker.compose.project": project,
                                                   "com.docker.compose.volume": "ollama-home"}}
        network = project + "_gateway"
        networks[network] = {"Name": network, "Labels": {"com.docker.compose.project": project}}
        containers[project + "-postgres"] = self.make_container(project + "-postgres", project, "postgres", "postgres:19", mounts=[volume])
        containers[project + "-redis"] = self.make_container(project + "-redis", project, "redis", "redis:8")
        containers[project + "-inference"] = self.make_container(project + "-inference", project, "inference", "ollama:0")
        containers[project + "-litellm"] = self.make_container(project + "-litellm", project, "litellm", OLD_IMAGE)
        self.write_fake("containers.json", containers)
        self.write_fake("volumes.json", volumes)
        self.write_fake("networks.json", networks)
        return project

    def base_args(self, project, state_dir=None, upgrade_cidr="10.61.0.0/24",
                  rollback_cidr="10.62.0.0/24", rollback_port=None):
        return [
            "--project", project,
            "--state-dir", str(state_dir or self.state_dir),
            "--env-file", str(self.env_file),
            "--upgrade-cidr", upgrade_cidr,
            "--rollback-cidr", rollback_cidr,
            "--model-volume", self.model_volume,
            "--rollback-port", str(rollback_port or self.rollback_port),
        ]

    def run_tool(self, command, project=None, state_dir=None, extra=(), env_extra=None,
                 shell="/bin/sh", timeout=90, upgrade_cidr="10.61.0.0/24",
                 rollback_cidr="10.62.0.0/24", rollback_port=None):
        project = project or self.project
        args = self.base_args(project, state_dir, upgrade_cidr, rollback_cidr, rollback_port)
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.run([shell, str(TOOL), command, *args, *extra], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, timeout=timeout)

    def popen_tool(self, command, project=None, state_dir=None, extra=(), env_extra=None,
                   shell="/bin/sh", new_session=True, upgrade_cidr="10.61.0.0/24",
                   rollback_cidr="10.62.0.0/24", rollback_port=None):
        project = project or self.project
        args = self.base_args(project, state_dir, upgrade_cidr, rollback_cidr, rollback_port)
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.Popen([shell, str(TOOL), command, *args, *extra], cwd=str(ROOT), env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=new_session)

    def wait_marker(self, path, process=None, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if Path(path).exists():
                return Path(path).read_text(encoding="utf-8").strip()
            if process is not None and process.poll() is not None:
                break
            time.sleep(0.02)
        raise AssertionError("marker %s did not appear (rc=%r)" % (path, process.poll() if process else None))

    def state(self, state_dir=None):
        path = Path(state_dir or self.state_dir) / "state.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def state_file(self, state_dir=None):
        return Path(state_dir or self.state_dir) / "state.json"

    def rewrite_state(self, mutate, state_dir=None):
        path = self.state_file(state_dir)
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        core = {k: v for k, v in data.items() if k != "integrity"}
        data["integrity"] = hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True,
                                                      separators=(",", ":")).encode("utf-8")).hexdigest()
        path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)

    def backup_paths(self, state_dir=None):
        st = self.state(state_dir)
        b = st["backup"]
        cfg = st["config"]
        return {
            "enc": b["enc"], "sha": b["sha256"], "manifest": b["manifest"],
            "pass_file": cfg["passphrase_file"], "hmac_key": cfg["hmac_key_file"],
            "backup_dir": cfg["backup_dir"], "key_dir": cfg["key_dir"],
        }

    def prepare_backup(self, project=None, state_dir=None, **setup_kwargs):
        project = project or self.project
        self.setup_project(project, **setup_kwargs)
        result = self.run_tool("backup", project=project, state_dir=state_dir)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def prepare_upgrade_verify(self, project=None, state_dir=None, **setup_kwargs):
        project = project or self.project
        self.prepare_backup(project=project, state_dir=state_dir, **setup_kwargs)
        self.assertEqual(self.run_tool("upgrade", project=project, state_dir=state_dir).returncode, 0)
        r = self.run_tool("verify", project=project, state_dir=state_dir)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.state(state_dir)

    def resurrect_litellm(self, project, image_ref=OLD_IMAGE):
        containers = self.read_fake("containers.json")
        name = project + "-litellm"
        existing = containers.get(name)
        if existing is None:
            existing = self.make_container(name, project, "litellm", image_ref)
            containers[name] = existing
        else:
            existing["Config"]["Image"] = image_ref
            existing["Image"] = image_id(image_ref)
            existing["State"]["Running"] = True
            existing["State"]["StartedAt"] = now_iso()
        self.write_fake("containers.json", containers)
        return existing

    def container(self, name):
        return self.read_fake("containers.json").get(name)

    def kill_pid_from_marker(self, marker):
        pid = int(Path(marker).read_text().strip())
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            os.waitpid(pid, os.WNOHANG)


class CheckContracts(ToolBase):
    def test_check_is_readonly_and_validates_project_env_and_lock(self):
        missing_project = subprocess.run(
            ["/bin/sh", str(TOOL), "check", "--state-dir", str(self.state_dir)],
            cwd=str(ROOT), env=self.env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(missing_project.returncode, 0)
        self.assertIn("--project", missing_project.stderr)
        self.assertFalse(self.state_dir.exists())
        bad_name = self.run_tool("check", project="Bad Name")
        self.assertNotEqual(bad_name.returncode, 0)
        self.assertFalse(self.state_dir.exists())
        self.setup_project()
        result = self.run_tool("check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("read-only", result.stdout)
        self.assertFalse(self.state_dir.exists())
        self.assertFalse((self.base / "backups").exists())
        # Environment file permission, missing key and symlink checks.
        self.env_file.chmod(0o644)
        self.assertNotEqual(self.run_tool("check").returncode, 0)
        self.env_file.chmod(0o600)
        original = self.env_file.read_text()
        self.env_file.write_text("\n".join(line for line in original.splitlines() if not line.startswith("LITELLM_SALT_KEY=")) + "\n")
        self.assertNotEqual(self.run_tool("check").returncode, 0)
        self.env_file.write_text(original)
        link = self.base / "env-link"
        link.symlink_to(self.env_file)
        self.assertNotEqual(self.run_tool("check", extra=["--env-file", str(link)]).returncode, 0)
        # Symlinked state directory and state directory inside the repository.
        real_state = self.base / "real-state"
        real_state.mkdir(mode=0o700)
        os.chmod(real_state, 0o700)
        state_link = self.base / "state-link"
        state_link.symlink_to(real_state)
        self.assertNotEqual(self.run_tool("check", extra=["--state-dir", str(state_link)]).returncode, 0)
        inside_repo = ROOT / "tmp-upgrade-state-inside-repo"
        self.assertFalse(inside_repo.exists())
        self.assertNotEqual(self.run_tool("check", extra=["--state-dir", str(inside_repo)]).returncode, 0)
        self.assertFalse(inside_repo.exists())
        # A held lock is rejected without modifying state.
        locked_state = self.base / "locked-state"
        locked_state.mkdir(mode=0o700)
        os.chmod(locked_state, 0o700)
        lock_path = locked_state / "lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.chmod(lock_path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = self.run_tool("check", extra=["--state-dir", str(locked_state)])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("lock", result.stderr.lower())
            self.assertFalse((locked_state / "state.json").exists())
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_check_rejects_effective_agent_langfuse_and_presets(self):
        self.setup_project()
        for extra in ({"LLMOPS_AGENT": "1"}, {"LLMOPS_LANGFUSE": "1"},
                      {"LLMOPS_AGENT": "1", "LLMOPS_LANGFUSE": "1"},
                      {"LLMOPS_PRESET": "standard"}, {"LLMOPS_PRESET": "advanced"},
                      {"LLMOPS_PRESET": "unified"}):
            with self.subTest(env=extra):
                result = self.run_tool("check", env_extra=extra)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("LLMOPS_", result.stderr)
                self.assertFalse(self.state_dir.exists())
        original = self.env_file.read_text()
        self.env_file.write_text(original + "LLMOPS_AGENT=1\n")
        self.assertNotEqual(self.run_tool("check").returncode, 0)
        self.env_file.write_text(original)
        ok = self.run_tool("check", env_extra={"LLMOPS_PRESET": "minimal"})
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_check_rejects_bad_config_cidr_port_render_and_model_volume(self):
        self.setup_project()
        original_env = self.env_file.read_text()
        self.env_file.write_text(original_env.replace("LITELLM_PORT=%d" % self.upgrade_port, "LITELLM_PORT=04000"))
        self.assertNotEqual(self.run_tool("check").returncode, 0)
        self.env_file.write_text(original_env)
        for upgrade_cidr, rollback_cidr in (("0.0.0.0/0", "10.62.0.0/24"), ("10.61.0.0/16", "10.62.0.0/24"),
                                            ("8.8.8.0/24", "10.62.0.0/24"), ("10.61.0.0/24", ""),
                                            ("10.61.0.0/24", "10.61.0.0/24")):
            with self.subTest(upgrade=upgrade_cidr, rollback=rollback_cidr):
                result = self.run_tool("check", upgrade_cidr=upgrade_cidr, rollback_cidr=rollback_cidr)
                self.assertNotEqual(result.returncode, 0)
        alt = self.run_tool("check", upgrade_cidr="10.61.0.0/255.255.255.0")
        self.assertEqual(alt.returncode, 0, alt.stdout + alt.stderr)
        missing_volume = self.run_tool("check", extra=["--model-volume", "missing-model-volume"])
        self.assertNotEqual(missing_volume.returncode, 0)
        patches = [
            {"services": {"langfuse": {}}},
            {"configs": {"routes": {"content": "lf_export.handler"}}},
            {"services": {"litellm": {"ports": [
                {"host_ip": "127.0.0.1", "published": str(self.upgrade_port), "target": 4000, "protocol": "tcp"},
                {"host_ip": "0.0.0.0", "published": "4999", "target": 4000, "protocol": "tcp"}]}}},
            {"networks": {"evil": {"ipam": {"config": [{"subnet": "10.99.0.0/24"}]}}}},
            {"services": {"litellm": {"image": "unexpected/image:tag"}}},
            {"services": {"litellm": {"environment": {"DISABLE_SCHEMA_UPDATE": "false"}}}},
        ]
        for patch in patches:
            with self.subTest(patch=patch):
                result = self.run_tool("check", env_extra={"FAKE_RENDER_PATCH_JSON": json.dumps(patch)})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("render check failed", result.stderr)
        down = self.run_tool("check", env_extra={"FAKE_DOCKER_DOWN": "1"})
        self.assertNotEqual(down.returncode, 0)
        missing_image = self.run_tool("check", env_extra={"FAKE_MISSING_IMAGE": "1.110.0"})
        self.assertNotEqual(missing_image.returncode, 0)
        # Values are parsed as data, never executed by a shell.
        marker = self.base / "injected"
        self.env_file.write_text(original_env.replace("POSTGRES_PASSWORD=synthetic-pg-password",
                                                      "POSTGRES_PASSWORD=$(touch %s)" % marker))
        result = self.run_tool("check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(marker.exists())
        self.env_file.write_text(original_env)


class ImageChoiceContracts(ToolBase):
    """The tool moves between two pinned DHI images and never switches the image set."""

    def images_used(self):
        return {event["image"] for event in self.events() if event.get("event") in ("up", "migrate_start")}

    def test_pinned_images_match_the_lock_file(self):
        lock = dict(line.split("=", 1) for line in (ROOT / "deploy/compose/images.lock.env").read_text().splitlines()
                    if "=" in line and not line.startswith("#"))
        self.assertEqual(self.tool_module().NEW_IMAGE, lock["DHI_LITELLM_IMAGE"])
        self.assertEqual(self.tool_module().OLD_IMAGE, OLD_IMAGE)

    def test_legacy_and_recorded_dhi_installs_stay_on_dhi_through_upgrade_and_rollback(self):
        original = self.env_file.read_text()
        self.assertNotIn("SOVEREIGNAI_IMAGES", original)
        for name, recorded in (("legacy", ""), ("dhi", "SOVEREIGNAI_IMAGES=dhi\n")):
            with self.subTest(install=name):
                self.env_file.write_text(original + recorded)
                before = self.env_file.read_text()
                project, state_dir = self.project + "-" + name, self.base / ("state-" + name)
                self.clear_logs()
                self.prepare_upgrade_verify(project=project, state_dir=state_dir)
                self.assertIn(NEW_IMAGE, self.images_used())
                result = self.run_tool("rollback", project=project, state_dir=state_dir)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                target = self.state(state_dir)["rollback"]["new_project"]
                self.assertEqual(self.container(target + "-litellm")["Config"]["Image"], OLD_IMAGE)
                self.assertEqual(self.images_used(), {OLD_IMAGE, NEW_IMAGE})
                self.assertEqual(self.env_file.read_text(), before)

    def test_official_install_is_refused_by_every_command_without_changes(self):
        self.prepare_backup()
        original = self.env_file.read_text()
        cases = (("SOVEREIGNAI_IMAGES=official\n", {}),
                 ("SOVEREIGNAI_IMAGES='official'\n", {}),
                 ("SOVEREIGNAI_IMAGES=official\n", {"SOVEREIGNAI_IMAGES": "dhi"}),
                 ("SOVEREIGNAI_IMAGES=dhi\n", {"SOVEREIGNAI_IMAGES": "official"}),
                 ("", {"SOVEREIGNAI_IMAGES": "official"}))
        for recorded, exported in cases:
            self.env_file.write_text(original + recorded)
            for command in ("check", "backup", "upgrade", "verify", "rollback", "cleanup"):
                with self.subTest(recorded=recorded, exported=exported, command=command):
                    self.clear_logs()
                    state = self.state_file().read_bytes()
                    result = self.run_tool(command, env_extra=exported)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("never switches the image set", result.stderr)
                    self.assertEqual(self.mutating_events(), [])
                    self.assertEqual(self.state_file().read_bytes(), state)
        self.env_file.write_text(original + "SOVEREIGNAI_IMAGES=other\n")
        result = self.run_tool("check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("image selection is invalid", result.stderr)

    def test_missing_postgres_or_redis_image_is_refused_before_the_gateway_stops(self):
        self.setup_project()
        for name in ("postgres", "redis"):
            for command in ("check", "backup"):
                with self.subTest(image=name, command=command):
                    result = self.run_tool(command, env_extra={"FAKE_MISSING_IMAGE": name})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("does not pull", result.stderr)
                    self.assertEqual(self.mutating_events(), [])

    def test_compose_error_is_shown_despite_image_notices(self):
        self.setup_project()
        result = self.run_tool("check", env_extra={"FAKE_CONFIG_FAIL": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fake compose config failed", result.stderr)

    def test_verify_fails_when_the_running_gateway_allows_destructive_migrations(self):
        self.prepare_backup()
        self.assertEqual(self.run_tool("upgrade").returncode, 0)
        containers = self.read_fake("containers.json")
        env = containers[self.project + "-litellm"]["Config"]["Env"]
        for replacement in ([], ["LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=false"]):
            with self.subTest(env=replacement):
                containers[self.project + "-litellm"]["Config"]["Env"] = [
                    item for item in env if not item.startswith("LITELLM_DISABLE_DESTRUCTIVE")] + replacement
                self.write_fake("containers.json", containers)
                self.rewrite_state(lambda data: data.update(phase="upgrade_complete"))
                result = self.run_tool("verify")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS is not true", result.stdout + result.stderr)
                self.assertEqual(self.state()["phase"], "verify_failed")


class BackupGateContracts(ToolBase):
    def test_upgrade_requires_verified_backup_and_rejects_wrong_project(self):
        self.setup_project()
        self.clear_logs()
        result = self.run_tool("upgrade")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("state directory does not exist", result.stderr)
        self.assertEqual(self.mutating_events(), [])
        self.assertFalse(self.state_dir.exists())
        self.assertEqual(self.run_tool("backup").returncode, 0)
        self.clear_logs()
        other = "sai-other-" + uuid.uuid4().hex[:6]
        self.setup_project(other)
        result = self.run_tool("upgrade", project=other)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("belongs to project", result.stderr)
        self.assertEqual(self.mutating_events(), [])
        # Rollback before migration also refuses when state is absent.
        self.assertNotEqual(self.run_tool("rollback", project=other).returncode, 0)

    def test_backup_files_hmac_permissions_separation_and_tamper(self):
        self.prepare_backup()
        st = self.state()
        paths = self.backup_paths()
        self.assertEqual(st["phase"], "backup_complete")
        self.assertTrue(st["backup"]["verified"])
        cfg = st["config"]
        self.assertEqual(cfg["flags"], {"guardrails": "0", "mcp": "0", "agent": "0", "langfuse": "0"})
        manifest = json.loads(Path(paths["manifest"]).read_text(encoding="utf-8"))
        for field in ("project", "operation_id", "created_at", "old_gateway_stopped_at",
                      "db_system_id", "table_counts", "table_hashes", "plain_sha256",
                      "enc_sha256", "hmac_sha256"):
            self.assertIn(field, manifest)
        self.assertGreater(manifest["created_at"], manifest["old_gateway_stopped_at"])
        self.assertEqual(manifest["project"], self.project)
        pass_value = Path(paths["pass_file"]).read_text().strip()
        hmac_value = Path(paths["hmac_key"]).read_text().strip()
        state_text = Path(self.state_file()).read_text()
        manifest_text = Path(paths["manifest"]).read_text()
        for secret in ("synthetic-pg-password", "synthetic-db-password", "synthetic-salt",
                       "synthetic-redis-password", MASTER_KEY, pass_value, hmac_value):
            self.assertNotIn(secret, state_text)
            self.assertNotIn(secret, manifest_text)
        for path in (paths["enc"], paths["sha"], paths["manifest"], paths["pass_file"], paths["hmac_key"]):
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        for directory in (cfg["backup_dir"], cfg["key_dir"], cfg["state_dir"]):
            self.assertEqual(Path(directory).stat().st_mode & 0o777, 0o700)
        protected = [paths["enc"], paths["sha"], paths["manifest"], paths["pass_file"], paths["hmac_key"]]
        originals = {p: (Path(p).read_bytes(), Path(p).stat().st_mode & 0o777) for p in protected}
        state_original = Path(self.state_file()).read_bytes()

        def restore():
            for p, (data, mode) in originals.items():
                if os.path.lexists(p) and os.path.islink(p):
                    os.unlink(p)
                Path(p).write_bytes(data)
                Path(p).chmod(mode)
            Path(self.state_file()).write_bytes(state_original)

        def expect_reject(label, mutator):
            try:
                mutator()
                self.clear_logs()
                result = self.run_tool("upgrade")
                self.assertNotEqual(result.returncode, 0, label + " " + result.stdout)
                self.assertEqual(self.mutating_events(), [], label)
            finally:
                restore()

        enc = Path(paths["enc"])
        enc_bytes = originals[str(enc)][0]
        expect_reject("enc-flip", lambda: enc.write_bytes(enc_bytes[:20] + bytes([enc_bytes[20] ^ 1]) + enc_bytes[21:]))
        expect_reject("enc-truncate", lambda: enc.write_bytes(enc_bytes[:-16]))
        expect_reject("sha-wrong", lambda: Path(paths["sha"]).write_text("0" * 64 + "\n"))
        expect_reject("sha-empty", lambda: Path(paths["sha"]).write_text(""))
        manifest_obj = json.loads(Path(paths["manifest"]).read_text())
        expect_reject("hmac-tamper", lambda: Path(paths["manifest"]).write_text(
            json.dumps(dict(manifest_obj, hmac_sha256="0" * 64))))
        expect_reject("manifest-project", lambda: Path(paths["manifest"]).write_text(
            json.dumps(dict(manifest_obj, project="another-project"))))
        expect_reject("pass-wrong", lambda: Path(paths["pass_file"]).write_text("wrong-passphrase\n"))
        expect_reject("hmac-key-wrong", lambda: Path(paths["hmac_key"]).write_text("11" * 32 + "\n"))
        expect_reject("pass-missing", lambda: Path(paths["pass_file"]).unlink())
        expect_reject("hmac-missing", lambda: Path(paths["hmac_key"]).unlink())
        for path, mode in ((paths["enc"], 0o644), (paths["enc"], 0o666), (paths["sha"], 0o666),
                           (paths["manifest"], 0o644), (paths["pass_file"], 0o644),
                           (paths["hmac_key"], 0o644)):
            expect_reject("mode-%s-%o" % (os.path.basename(path), mode),
                          lambda p=path, m=mode: Path(p).chmod(m))
        expect_reject("backup-dir-mode", lambda: Path(cfg["backup_dir"]).chmod(0o755))
        expect_reject("key-dir-mode", lambda: Path(cfg["key_dir"]).chmod(0o755))
        # Symlinked encrypted backup.
        def symlink_enc():
            real = self.base / "enc-real"
            shutil.copy2(paths["enc"], real)
            os.chmod(real, 0o600)
            enc.unlink()
            enc.symlink_to(real)
        expect_reject("enc-symlink", symlink_enc)
        # Backup created at/before old gateway stop time, with valid HMAC and state integrity.
        def rewrite_time():
            key = Path(paths["hmac_key"]).read_text().strip().encode()
            obj = json.loads(Path(paths["manifest"]).read_text())
            obj["created_at"] = obj["old_gateway_stopped_at"]
            core = {k: v for k, v in obj.items() if k != "hmac_sha256"}
            obj["hmac_sha256"] = __import__("hmac").new(key, json.dumps(core, ensure_ascii=False, sort_keys=True,
                                                                       separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
            Path(paths["manifest"]).write_text(json.dumps(obj, sort_keys=True))
            self.rewrite_state(lambda s: s["backup"].update(created_at=obj["created_at"], hmac_sha256=obj["hmac_sha256"]))
            self.rewrite_state(lambda s: s["backup"].update())
        expect_reject("time-order", rewrite_time)
        # State integrity tamper without recomputing digest.
        try:
            data = json.loads(Path(self.state_file()).read_text())
            data["backup"]["verified"] = False
            Path(self.state_file()).write_text(json.dumps(data))
            self.assertNotEqual(self.run_tool("upgrade").returncode, 0)
            self.assertIn("integrity", self.run_tool("upgrade").stderr)
        finally:
            restore()
        # Backup/key directory separation is checked before any mutation.
        self.clear_logs()
        same_dir = self.base / "same-dir"
        same_dir.mkdir(mode=0o700)
        os.chmod(same_dir, 0o700)
        result = self.run_tool("backup", project="sai-sep-" + uuid.uuid4().hex[:6],
                               extra=["--backup-dir", str(same_dir), "--key-dir", str(same_dir)])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must not", result.stderr)
        self.assertEqual(self.mutating_events(), [])
        nested = same_dir / "keys"
        result = self.run_tool("backup", project="sai-sep2-" + uuid.uuid4().hex[:6],
                               extra=["--backup-dir", str(same_dir), "--key-dir", str(nested)])
        self.assertNotEqual(result.returncode, 0)
        result = self.run_tool("backup", project="sai-sep3-" + uuid.uuid4().hex[:6],
                               extra=["--backup-dir", str(same_dir), "--passphrase-file", str(same_dir / "pass")])
        self.assertNotEqual(result.returncode, 0)

    def test_backup_gate_old_gateway_restart_data_drift_db_clients_and_rollback_gate(self):
        self.prepare_backup()
        st = self.state()
        backup = st["backup"]
        old_ctr = self.container(self.project + "-litellm")
        original_started = old_ctr["State"]["StartedAt"]
        # Old gateway restarted after the backup -> refuse.
        containers = self.read_fake("containers.json")
        containers[self.project + "-litellm"]["State"]["Running"] = True
        self.write_fake("containers.json", containers)
        self.assertNotEqual(self.run_tool("upgrade").returncode, 0)
        containers[self.project + "-litellm"]["State"]["Running"] = False
        containers[self.project + "-litellm"]["State"]["StartedAt"] = "2099-01-01T00:00:00Z"
        self.write_fake("containers.json", containers)
        result = self.run_tool("upgrade")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("StartedAt", result.stderr)
        containers[self.project + "-litellm"]["State"]["StartedAt"] = original_started
        self.write_fake("containers.json", containers)
        # Data written after backup -> table hash mismatch until a fresh backup is taken.
        self.psql(self.project, 'UPDATE "LiteLLM_VerificationToken" SET key_alias=\'a2\' WHERE key_alias=\'a\'')
        result = self.run_tool("upgrade")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changed since backup", result.stderr)
        self.clear_logs()
        self.assertEqual(self.run_tool("backup").returncode, 0)
        self.assertNotEqual(self.state()["backup"]["operation_id"], backup["operation_id"])
        # Another database client blocks the upgrade gate.
        rogue = "9999|192.0.2.99|rogue|psql"
        result = self.run_tool("upgrade", env_extra={"FAKE_PG_ROGUE_CLIENT": rogue})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("another database client", result.stderr)
        self.assertEqual(self.mutating_events(), [])
        # With the rogue client gone the upgrade succeeds.
        result = self.run_tool("upgrade")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Rollback performs the same backup gate before stopping the new gateway.
        self.assertEqual(self.run_tool("verify").returncode, 0)
        enc = Path(self.backup_paths()["enc"])
        good_enc = enc.read_bytes()
        enc.write_bytes(good_enc[:20] + bytes([good_enc[20] ^ 1]) + good_enc[21:])
        self.clear_logs()
        result = self.run_tool("rollback")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.mutating_events(), [])
        self.assertTrue(self.container(self.project + "-litellm")["State"]["Running"])
        enc.write_bytes(good_enc)


class LifecycleContracts(ToolBase):
    def test_full_flow_auto_replay_alias_pending_token_and_confirm(self):
        self.setup_project(
            keys=("a", "b", "pre", "space", "quote", "pipe", "cn", "slash"),
            blocked_keys=("pre",),
            aliases={"space": "my key", "quote": "o'x", "pipe": "a|b", "cn": "测试", "slash": "team/a"},
        )
        self.assertEqual(self.run_tool("check").returncode, 0)
        # Key created after check but before backup must be part of the stopped-gateway snapshot.
        self.psql(self.project, 'INSERT INTO "LiteLLM_VerificationToken"(token,key_alias,blocked,user_id,team_id,models) '
                                "VALUES ('%s','late',false,'u1','t1','{synthetic}');" % token_for("late"))
        self.assertEqual(self.run_tool("backup").returncode, 0)
        st = self.state()
        snapshot = json.loads(Path(st["backup"]["snapshot_path"]).read_text(encoding="utf-8"))
        self.assertIn(token_for("late"), snapshot["entities"]["keys"]["rows"])
        self.assertEqual(self.run_tool("upgrade").returncode, 0)
        self.assertEqual(self.run_tool("verify").returncode, 0)
        # Tighten/delete/block state in the migrated database after the backup.
        self.psql(self.project, 'UPDATE "LiteLLM_VerificationToken" SET blocked=true WHERE token=\'%s\'' % token_for("space"))
        self.psql(self.project, 'DELETE FROM "LiteLLM_VerificationToken" WHERE key_alias=\'late\'')
        self.psql(self.project, 'UPDATE "LiteLLM_VerificationToken" SET expires=now()-interval \'1 hour\' WHERE token=\'%s\'' % token_for("quote"))
        self.psql(self.project, 'UPDATE "LiteLLM_VerificationToken" SET key_alias=\'a-renamed\' WHERE key_alias=\'a\'')
        self.psql(self.project, 'UPDATE "LiteLLM_TeamTable" SET blocked=true WHERE team_id=\'t1\'')
        self.psql(self.project, 'UPDATE "LiteLLM_AgentsTable" SET enabled=false WHERE agent_id=\'ag1\'')
        self.psql(self.project, 'INSERT INTO "LiteLLM_VerificationToken"(token,key_alias,blocked) VALUES (\'%s\',\'new-key\',false)' % token_for("new-key"))
        self.psql(self.project, 'INSERT INTO "LiteLLM_TeamTable"(team_id,team_alias,blocked) VALUES (\'t2\',\'new team\',false)')
        self.psql(self.project, 'INSERT INTO "LiteLLM_AgentsTable"(agent_id,agent_name,enabled,kill_switch) VALUES (\'ag2\',\'new agent\',true,\'{}\')')
        self.psql(self.project, 'UPDATE "LiteLLM_UserTable" SET max_budget=50 WHERE user_id=\'u1\'')
        self.clear_logs()
        result = self.run_tool("rollback")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("confirmation token:", result.stdout)
        st = self.state()
        self.assertEqual(st["phase"], "rollback_awaiting_confirmation")
        rb = st["rollback"]["new_project"]
        pending = st["rollback"]["pending_confirmations"]
        kinds = {(p["entity"], p["kind"]) for p in pending}
        self.assertIn(("keys", "new_entity_lost"), kinds)
        self.assertIn(("teams", "new_entity_lost"), kinds)
        self.assertIn(("agents", "new_entity_lost"), kinds)
        self.assertIn(("users", "unknown_or_stricter_diff"), kinds)
        replayed = st["rollback"]["comparison_result"]["replayed"]
        reasons = {(r["entity"], r["reason"]) for r in replayed}
        self.assertIn(("keys", "blocked_after_backup"), reasons)
        self.assertIn(("keys", "deleted_after_backup"), reasons)
        self.assertIn(("keys", "expires_tightened"), reasons)
        self.assertIn(("keys", "alias_changed"), reasons)
        self.assertIn(("teams", "blocked_after_backup"), reasons)
        self.assertIn(("agents", "agent_disabled"), reasons)
        for item in replayed:
            if item["entity"] == "keys":
                self.assertRegex(item["id"], r"^[0-9a-f]{64}$")
        self.assertIsNone(self.container(rb + "-litellm"))
        self.assertEqual(self.psql(rb, 'SELECT blocked FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("a")), "t")
        self.assertEqual(self.psql(rb, 'SELECT blocked FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("space")), "t")
        self.assertEqual(self.psql(rb, 'SELECT blocked FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("late")), "t")
        self.assertEqual(self.psql(rb, 'SELECT blocked FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("quote")), "t")
        self.assertEqual(self.psql(rb, 'SELECT blocked FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("pipe")), "f")
        self.assertEqual(self.psql(rb, 'SELECT blocked FROM "LiteLLM_TeamTable" WHERE team_id=\'t1\''), "t")
        self.assertEqual(self.psql(rb, 'SELECT enabled FROM "LiteLLM_AgentsTable" WHERE agent_id=\'ag1\''), "f")
        self.assertEqual(self.psql(rb, 'SELECT key_alias FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("space")), "my key")
        self.assertEqual(self.psql(rb, 'SELECT key_alias FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("quote")), "o'x")
        self.assertEqual(self.psql(rb, 'SELECT key_alias FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("pipe")), "a|b")
        self.assertEqual(self.psql(rb, 'SELECT key_alias FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("cn")), "测试")
        self.assertEqual(self.psql(rb, 'SELECT key_alias FROM "LiteLLM_VerificationToken" WHERE token=\'%s\'' % token_for("slash")), "team/a")
        token = [line.split("confirmation token: ")[1].strip() for line in result.stdout.splitlines()
                 if "confirmation token: " in line][0]
        self.assertNotIn("synthetic-key-", Path(self.state_file()).read_text())
        wrong = self.run_tool("rollback", extra=["--confirm-pending", "deadbeef"])
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIsNone(self.container(rb + "-litellm"))
        # Changing the pending list invalidates the token.
        self.psql(rb, 'UPDATE "LiteLLM_TeamTable" SET team_alias=\'changed team\' WHERE team_id=\'t1\'')
        invalid = self.run_tool("rollback", extra=["--confirm-pending", token])
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIsNone(self.container(rb + "-litellm"))
        self.psql(rb, 'UPDATE "LiteLLM_TeamTable" SET team_alias=\'team one\' WHERE team_id=\'t1\'')
        confirmed = self.run_tool("rollback", extra=["--confirm-pending", token])
        self.assertEqual(confirmed.returncode, 0, confirmed.stdout + confirmed.stderr)
        st = self.state()
        self.assertEqual(st["phase"], "rollback_complete")
        self.assertTrue(st["rollback"]["old_gateway_health"])
        self.assertTrue(st["rollback"]["confirmation_used"])
        gw = self.container(rb + "-litellm")
        self.assertIsNotNone(gw)
        self.assertTrue(gw["State"]["Running"])
        self.assertEqual(gw["Image"], "sha256:oldpinned")
        self.assertEqual(list((Path(st["config"]["state_dir"]) / "tmp").iterdir()), [])
        late = self.run_tool("verify")
        self.assertNotEqual(late.returncode, 0)

    def test_verify_failure_attempt_mismatch_and_old_success_rejected(self):
        self.prepare_backup()
        self.assertEqual(self.run_tool("upgrade").returncode, 0)
        # Rerunning upgrade after a completed migration is rejected.
        rerun = self.run_tool("upgrade")
        self.assertNotEqual(rerun.returncode, 0)
        self.assertIn("rollback", rerun.stderr)
        state_bytes = Path(self.state_file()).read_bytes()
        self.rewrite_state(lambda s: s["migration"].update(attempt_id="stale-attempt"))
        stale = self.run_tool("verify")
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("attempt", stale.stderr)
        Path(self.state_file()).write_bytes(state_bytes)
        rc_path = Path(self.state()["migration"]["rc_file"])
        original_rc = rc_path.read_text()
        rc_path.write_text("1\n")
        bad_rc = self.run_tool("verify")
        self.assertNotEqual(bad_rc.returncode, 0)
        rc_path.write_text(original_rc)
        self.http_control["health"] = 503
        failed = self.run_tool("verify")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.state()["phase"], "verify_failed")
        self.http_control["health"] = 200
        self.assertNotEqual(self.run_tool("verify").returncode, 0)
        rolled = self.run_tool("rollback")
        self.assertEqual(rolled.returncode, 0, rolled.stdout + rolled.stderr)
        self.assertEqual(self.state()["phase"], "rollback_complete")
        self.assertNotEqual(self.run_tool("verify").returncode, 0)

    def test_abandon_before_migration_restarts_old_gateway_only(self):
        self.prepare_backup()
        self.clear_logs()
        before_containers = self.read_fake("containers.json")
        before_volumes = self.read_fake("volumes.json")
        before_networks = self.read_fake("networks.json")
        migrations_before = self.psql(self.project, 'SELECT count(*) FROM _prisma_migrations')
        result = self.run_tool("rollback")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        st = self.state()
        self.assertEqual(st["phase"], "rollback_abandoned")
        self.assertTrue(st["rollback"]["abandoned"])
        self.assertIsNone(st["rollback"]["new_project"])
        gw = self.container(self.project + "-litellm")
        self.assertTrue(gw["State"]["Running"])
        self.assertEqual(gw["Image"], "sha256:oldpinned")
        events = self.events()
        self.assertFalse(any(e["event"] in ("kill", "volume_rm", "network_rm") for e in events))
        self.assertFalse(any(e["event"] == "up" and e.get("project") != self.project for e in events))
        self.assertFalse(any(e["event"] == "postgres_init" for e in events))
        self.assertEqual(set(self.read_fake("volumes.json")), set(before_volumes))
        self.assertEqual(set(self.read_fake("networks.json")), set(before_networks))
        self.assertEqual(set(self.read_fake("containers.json")), set(before_containers))
        self.assertEqual(self.psql(self.project, 'SELECT count(*) FROM _prisma_migrations'), migrations_before)
        self.assertNotEqual(self.run_tool("upgrade").returncode, 0)
        again = self.run_tool("backup")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.state()["phase"], "backup_complete")

    def test_path_a_and_path_b_reupgrade_and_p18_cleanup(self):
        self.prepare_backup()
        self.assertEqual(self.run_tool("upgrade").returncode, 0)
        self.assertEqual(self.run_tool("verify").returncode, 0)
        first = self.run_tool("rollback")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        st = self.state()
        rb = st["rollback"]["new_project"]
        self.assertEqual(st["phase"], "rollback_complete")
        # Path A: re-upgrade the promoted rollback project in place.
        state_rb = self.base / "state-rb"
        self.assertEqual(self.run_tool("check", project=rb, state_dir=state_rb).returncode, 0)
        self.assertEqual(self.run_tool("backup", project=rb, state_dir=state_rb).returncode, 0)
        self.assertEqual(self.run_tool("upgrade", project=rb, state_dir=state_rb).returncode, 0)
        self.assertEqual(self.run_tool("verify", project=rb, state_dir=state_rb).returncode, 0)
        st_rb = self.state(state_rb)
        self.assertEqual(st_rb["phase"], "verified")
        self.assertEqual(self.container(rb + "-litellm")["Image"], "sha256:newpinned")
        # Path B: move to a new canonical project by restoring RB's backup into it and re-upgrading.
        rb2 = "sai-next-" + uuid.uuid4().hex[:6]
        second = self.run_tool("rollback", project=rb, state_dir=state_rb, extra=["--rollback-project", rb2])
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        st_rb = self.state(state_rb)
        self.assertEqual(st_rb["rollback"]["new_project"], rb2)
        state_rb2 = self.base / "state-rb2"
        self.assertEqual(self.run_tool("check", project=rb2, state_dir=state_rb2).returncode, 0)
        self.assertEqual(self.run_tool("backup", project=rb2, state_dir=state_rb2).returncode, 0)
        self.assertEqual(self.run_tool("upgrade", project=rb2, state_dir=state_rb2).returncode, 0)
        self.assertEqual(self.run_tool("verify", project=rb2, state_dir=state_rb2).returncode, 0)
        self.assertEqual(self.container(rb2 + "-litellm")["Image"], "sha256:newpinned")
        # P-18: cleanup with an explicit current project (rb2) and its fresh verified backup.
        fresh = self.backup_paths(state_rb2)
        cleanup = self.run_tool("cleanup", extra=[
            "--current-project", rb2,
            "--backup-enc", fresh["enc"],
            "--backup-pass-file", fresh["pass_file"],
            "--backup-sha-file", fresh["sha"],
            "--manifest", fresh["manifest"],
            "--hmac-key-file", fresh["hmac_key"],
        ])
        self.assertEqual(cleanup.returncode, 0, cleanup.stdout + cleanup.stderr)
        self.assertEqual(self.state()["phase"], "cleanup_complete")
        volumes = self.read_fake("volumes.json")
        self.assertNotIn(self.project + "_postgres19-data", volumes)
        self.assertIn(rb2 + "_postgres19-data", volumes)
        self.assertEqual(self.container(rb2 + "-litellm")["Image"], "sha256:newpinned")
        self.assertTrue(self.container(rb2 + "-litellm")["State"]["Running"])
        self.assertEqual(self.psql(rb2, 'SELECT count(*) FROM "LiteLLM_VerificationToken"'), "2")




class InterruptAndCleanupContracts(ToolBase):
    def test_agent_langfuse_rejected_by_all_commands(self):
        self.prepare_backup()
        commands = [
            ("backup", []), ("upgrade", []), ("verify", []), ("rollback", []),
            ("cleanup", ["--backup-enc", "/x/a", "--backup-pass-file", "/x/p",
                         "--backup-sha-file", "/x/s", "--manifest", "/x/m"]),
        ]
        for cmd, extra in commands:
            for flags in ({"LLMOPS_AGENT": "1"}, {"LLMOPS_LANGFUSE": "1"}, {"LLMOPS_PRESET": "unified"}):
                with self.subTest(command=cmd, flags=flags):
                    self.clear_logs()
                    result = self.run_tool(cmd, extra=extra, env_extra=flags)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("LLMOPS_", result.stderr)
                    self.assertEqual(self.mutating_events(), [])
        self.assertEqual(self.state()["phase"], "backup_complete")

    def test_migration_interrupted_by_hup(self):
        self.interrupt_migration(signal.SIGHUP, group=True, do_rollback=True)

    def test_migration_interrupted_by_term(self):
        self.interrupt_migration(signal.SIGTERM, group=False, do_rollback=True)

    def test_migration_interrupted_by_int(self):
        self.interrupt_migration(signal.SIGINT, group=True, do_rollback=False)

    def test_migration_interrupted_by_quit(self):
        self.interrupt_migration(signal.SIGQUIT, group=True, do_rollback=False)

    def interrupt_migration(self, sig, group, do_rollback):
        name = "sig-%s-%s" % (int(sig), "g" if group else "p")
        project = "sai-" + name + "-" + uuid.uuid4().hex[:4]
        state_dir = self.base / ("state-" + name)
        self.prepare_backup(project=project, state_dir=state_dir)
        marker = self.fake_state / "migrating"
        if marker.exists():
            marker.unlink()
        proc = self.popen_tool("upgrade", project=project, state_dir=state_dir,
                               env_extra={"FAKE_MIGRATE_DELAY": "0.4"})
        self.wait_marker(marker, proc)
        time.sleep(0.15)
        if group:
            os.killpg(os.getpgid(proc.pid), sig)
        else:
            os.kill(proc.pid, sig)
        proc.communicate(timeout=30)
        expected = 128 + int(sig)
        self.assertEqual(proc.returncode, expected, name)
        st = self.state(state_dir)
        self.assertIn(st["phase"], ("migration_interrupted", "migration_failed"))
        self.assertEqual(st["migration"]["rc"], expected)
        self.assertEqual(Path(st["migration"]["rc_file"]).read_text().strip(), str(expected))
        mctr = self.container(st["migration"]["container_name"])
        self.assertIsNotNone(mctr)
        self.assertFalse(mctr["State"]["Running"])
        kill_events = [e for e in self.events() if e["event"] == "kill" and e.get("name") == st["migration"]["container_name"]]
        self.assertTrue(kill_events, name)
        self.assertEqual(kill_events[0]["id"], mctr["Id"])
        self.assertNotEqual(self.run_tool("verify", project=project, state_dir=state_dir).returncode, 0)
        self.assertNotEqual(self.run_tool("upgrade", project=project, state_dir=state_dir).returncode, 0)
        if do_rollback:
            rolled = self.run_tool("rollback", project=project, state_dir=state_dir)
            self.assertEqual(rolled.returncode, 0, rolled.stdout + rolled.stderr)
            self.assertEqual(self.state(state_dir)["phase"], "rollback_complete")

    def test_migration_kill9_leaves_foreign_containers_alone(self):
        project = "sai-kill9-" + uuid.uuid4().hex[:4]
        state_dir = self.base / "state-kill9"
        self.prepare_backup(project=project, state_dir=state_dir)
        foreign = "foreign-" + uuid.uuid4().hex[:4]
        containers = self.read_fake("containers.json")
        containers[foreign] = self.make_container(foreign, "other-project-" + foreign, "litellm-migrate",
                                                  NEW_IMAGE)
        self.write_fake("containers.json", containers)
        marker = self.fake_state / "migrating"
        if marker.exists():
            marker.unlink()
        proc = self.popen_tool("upgrade", project=project, state_dir=state_dir,
                               env_extra={"FAKE_MIGRATE_DELAY": "3.0"})
        self.wait_marker(marker, proc)
        time.sleep(0.2)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        pre = self.state(state_dir)
        self.assertTrue(pre["migration"]["started"])
        self.assertNotEqual(self.run_tool("verify", project=project, state_dir=state_dir).returncode, 0)
        self.assertNotEqual(self.run_tool("upgrade", project=project, state_dir=state_dir).returncode, 0)
        rolled = self.run_tool("rollback", project=project, state_dir=state_dir)
        self.assertEqual(rolled.returncode, 0, rolled.stdout + rolled.stderr)
        self.assertEqual(self.state(state_dir)["phase"], "rollback_complete")
        containers = self.read_fake("containers.json")
        self.assertTrue(containers[foreign]["State"]["Running"])
        self.assertEqual(containers[foreign]["Config"]["Labels"]["com.docker.compose.project"],
                         "other-project-" + foreign)
        our_mig = self.container(pre["migration"]["container_name"])
        self.assertFalse(our_mig["State"]["Running"])
        killed = [e for e in self.events() if e["event"] == "kill"]
        self.assertTrue(any(e["id"] == our_mig["Id"] for e in killed))
        self.assertFalse(any(e["id"] == containers[foreign]["Id"] for e in killed))

    def test_upgrade_prestart_and_backup_interrupts_and_residue(self):
        # Interrupt upgrade while it is still before the migration container is created.
        project = "sai-pre-" + uuid.uuid4().hex[:4]
        state_dir = self.base / "state-pre"
        self.prepare_backup(project=project, state_dir=state_dir)
        marker = self.fake_state / "pre_marker"
        proc = self.popen_tool("upgrade", project=project, state_dir=state_dir,
                               env_extra={"FAKE_BLOCK_STAGE": "prepare_models",
                                          "FAKE_BLOCK_MARKER": str(marker)})
        self.wait_marker(marker, proc)
        time.sleep(0.1)
        os.killpg(os.getpgid(proc.pid), signal.SIGINT)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130)
        st = self.state(state_dir)
        self.assertEqual(st["phase"], "migration_interrupted")
        self.assertTrue(st["migration"]["started"])
        self.assertFalse(any(e["event"] == "migrate_start" for e in self.events()))
        self.assertNotEqual(self.run_tool("verify", project=project, state_dir=state_dir).returncode, 0)
        rolled = self.run_tool("rollback", project=project, state_dir=state_dir)
        self.assertEqual(rolled.returncode, 0, rolled.stdout + rolled.stderr)
        self.assertEqual(self.state(state_dir)["phase"], "rollback_complete")
        # SIGQUIT during backup cleans temporary plaintext immediately and leaves no final files.
        project2 = "sai-bk-" + uuid.uuid4().hex[:4]
        state_dir2 = self.base / "state-bk"
        self.setup_project(project2)
        marker2 = self.fake_state / "bk_marker"
        proc = self.popen_tool("backup", project=project2, state_dir=state_dir2,
                               env_extra={"FAKE_BLOCK_STAGE": "pg_dump", "FAKE_BLOCK_MARKER": str(marker2)})
        self.wait_marker(marker2, proc)
        time.sleep(0.1)
        os.killpg(os.getpgid(proc.pid), signal.SIGQUIT)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 131)
        self.assertFalse((state_dir2 / "state.json").exists())
        self.assertEqual(list((state_dir2 / "tmp").glob("plain-*")), [])
        backup_dir = state_dir2 / "backups"
        self.assertEqual(list(backup_dir.glob("*.enc")) + list(backup_dir.glob("*.manifest.json")), [])
        retry = self.run_tool("backup", project=project2, state_dir=state_dir2)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        # kill -9 during backup leaves a private temporary file; the next run reports and removes it.
        project3 = "sai-bk9-" + uuid.uuid4().hex[:4]
        state_dir3 = self.base / "state-bk9"
        self.setup_project(project3)
        marker3 = self.fake_state / "bk9_marker"
        proc = self.popen_tool("backup", project=project3, state_dir=state_dir3,
                               env_extra={"FAKE_BLOCK_STAGE": "pg_dump", "FAKE_BLOCK_MARKER": str(marker3)})
        self.wait_marker(marker3, proc)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        self.kill_pid_from_marker(marker3)
        leftovers = list((state_dir3 / "tmp").glob("plain-*"))
        self.assertTrue(leftovers)
        for path in leftovers:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        retry = self.run_tool("backup", project=project3, state_dir=state_dir3)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("cleaned residual", retry.stderr)
        self.assertEqual(list((state_dir3 / "tmp").glob("plain-*")), [])

    def test_restore_interrupted_by_signal_resumes(self):
        # SIGQUIT during restore cleans temporary plaintext and a rerun succeeds once.
        project = "sai-rq-" + uuid.uuid4().hex[:4]
        state_dir = self.base / "state-rq"
        self.prepare_upgrade_verify(project=project, state_dir=state_dir)
        marker = self.fake_state / "restore_marker"
        proc = self.popen_tool("rollback", project=project, state_dir=state_dir,
                               env_extra={"FAKE_BLOCK_STAGE": "restore", "FAKE_BLOCK_MARKER": str(marker)})
        self.wait_marker(marker, proc)
        time.sleep(0.1)
        os.killpg(os.getpgid(proc.pid), signal.SIGQUIT)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 131)
        self.assertEqual(self.state(state_dir)["phase"], "rollback_restoring")
        self.assertEqual(list((state_dir / "tmp").glob("plain-*")), [])
        retry = self.run_tool("rollback", project=project, state_dir=state_dir)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(self.state(state_dir)["phase"], "rollback_complete")
        self.assertNotEqual(self.run_tool("rollback", project=project, state_dir=state_dir).returncode, 0)

    def test_restore_kill9_cleans_plaintext_and_resumes(self):
        project2 = "sai-r9-" + uuid.uuid4().hex[:4]
        state_dir2 = self.base / "state-r9"
        self.prepare_upgrade_verify(project=project2, state_dir=state_dir2)
        marker2 = self.fake_state / "restore9_marker"
        proc = self.popen_tool("rollback", project=project2, state_dir=state_dir2,
                               env_extra={"FAKE_BLOCK_STAGE": "restore", "FAKE_BLOCK_MARKER": str(marker2)})
        self.wait_marker(marker2, proc)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        self.kill_pid_from_marker(marker2)
        self.assertTrue(list((state_dir2 / "tmp").glob("plain-*")))
        retry = self.run_tool("rollback", project=project2, state_dir=state_dir2)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("cleaned residual", retry.stderr)
        self.assertEqual(list((state_dir2 / "tmp").glob("plain-*")), [])

    def test_interrupted_verify_can_be_repeated(self):
        project3 = "sai-vi-" + uuid.uuid4().hex[:4]
        state_dir3 = self.base / "state-vi"
        self.prepare_backup(project=project3, state_dir=state_dir3)
        self.assertEqual(self.run_tool("upgrade", project=project3, state_dir=state_dir3).returncode, 0)
        self.http_control["delay"] = 1.5
        self.http_control["requests"] = 0
        proc = self.popen_tool("verify", project=project3, state_dir=state_dir3)
        deadline = time.time() + 30
        while not self.http_control["requests"] and time.time() < deadline:
            time.sleep(0.02)
        os.killpg(os.getpgid(proc.pid), signal.SIGINT)
        proc.communicate(timeout=30)
        self.http_control["delay"] = 0.0
        self.assertEqual(proc.returncode, 130)
        self.assertEqual(self.state(state_dir3)["phase"], "verify_interrupted")
        retry = self.run_tool("verify", project=project3, state_dir=state_dir3)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(self.state(state_dir3)["phase"], "verified")

    def test_second_upgrade_is_refused_by_the_lock(self):
        project4 = "sai-lock-" + uuid.uuid4().hex[:4]
        state_dir4 = self.base / "state-lock"
        self.prepare_backup(project=project4, state_dir=state_dir4)
        marker4 = self.fake_state / "migrating"
        if marker4.exists():
            marker4.unlink()
        first = self.popen_tool("upgrade", project=project4, state_dir=state_dir4,
                                env_extra={"FAKE_MIGRATE_DELAY": "0.5"})
        self.wait_marker(marker4, first)
        second = self.run_tool("upgrade", project=project4, state_dir=state_dir4)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("lock", second.stderr.lower())
        starts = [e for e in self.events() if e["event"] == "migrate_start" and e.get("project") == project4]
        self.assertEqual(len(starts), 1)
        os.killpg(os.getpgid(first.pid), signal.SIGINT)
        first.communicate(timeout=30)
        self.assertEqual(first.returncode, 130)

    def test_p8_failed_or_unhealthy_old_gateway_is_stopped(self):
        project = "sai-p8-" + uuid.uuid4().hex[:4]
        state_dir = self.base / "state-p8"
        self.prepare_upgrade_verify(project=project, state_dir=state_dir)
        st = self.state(state_dir)
        rb = st["rollback"].get("new_project")
        # First start fails; the tool must auto-stop the old gateway.
        self.clear_logs()
        failed = self.run_tool("rollback", project=project, state_dir=state_dir,
                               env_extra={"FAKE_FAIL_UP": "1"})
        self.assertNotEqual(failed.returncode, 0)
        st = self.state(state_dir)
        self.assertEqual(st["phase"], "rollback_start_failed")
        rb = st["rollback"]["new_project"]
        gw = self.container(rb + "-litellm")
        self.assertFalse(gw["State"]["Running"])
        self.assertTrue(any(e["event"] == "stop" and e.get("name") == rb + "-litellm" for e in self.events()))
        # Second start succeeds but readiness is unhealthy; the old gateway is stopped again.
        self.http_control["health"] = 503
        failed2 = self.run_tool("rollback", project=project, state_dir=state_dir)
        self.assertNotEqual(failed2.returncode, 0)
        self.assertEqual(self.state(state_dir)["phase"], "rollback_start_failed")
        self.assertFalse(self.container(rb + "-litellm")["State"]["Running"])
        self.http_control["health"] = 200
        ok = self.run_tool("rollback", project=project, state_dir=state_dir)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(self.state(state_dir)["phase"], "rollback_complete")
        self.assertTrue(self.container(rb + "-litellm")["State"]["Running"])

    def test_p8_signal_while_old_gateway_starts_stops_it(self):
        project2 = "sai-p8s-" + uuid.uuid4().hex[:4]
        state_dir2 = self.base / "state-p8s"
        self.prepare_upgrade_verify(project=project2, state_dir=state_dir2)
        marker = self.fake_state / "up_marker"
        proc = self.popen_tool("rollback", project=project2, state_dir=state_dir2,
                               env_extra={"FAKE_BLOCK_STAGE": "up_litellm", "FAKE_BLOCK_MARKER": str(marker)})
        self.wait_marker(marker, proc)
        time.sleep(0.1)
        os.killpg(os.getpgid(proc.pid), signal.SIGINT)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130)
        st2 = self.state(state_dir2)
        self.assertEqual(st2["phase"], "rollback_start_failed")
        rb2 = st2["rollback"]["new_project"]
        self.assertFalse(self.container(rb2 + "-litellm")["State"]["Running"])
        self.assertTrue(any(e["event"] == "stop" and e.get("name") == rb2 + "-litellm" for e in self.events()))

    def test_cleanup_p6_negatives_safety_and_interrupts(self):
        self.prepare_backup()
        self.assertEqual(self.run_tool("upgrade").returncode, 0)
        self.assertEqual(self.run_tool("verify").returncode, 0)
        rolled = self.run_tool("rollback")
        self.assertEqual(rolled.returncode, 0, rolled.stdout + rolled.stderr)
        st = self.state()
        rb = st["rollback"]["new_project"]
        state_rb = self.base / "state-rb"
        self.assertEqual(self.run_tool("backup", project=rb, state_dir=state_rb).returncode, 0)
        self.resurrect_litellm(rb, OLD_IMAGE)
        fresh = self.backup_paths(state_rb)

        def cleanup_extra(paths, current=None):
            return (["--current-project", current] if current else []) + [
                "--backup-enc", paths["enc"], "--backup-pass-file", paths["pass_file"],
                "--backup-sha-file", paths["sha"], "--manifest", paths["manifest"],
                "--hmac-key-file", paths["hmac_key"]]

        self.clear_logs()
        missing = self.run_tool("cleanup")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--backup-enc", missing.stderr)
        self.assertFalse(any(e["event"] in ("rm", "volume_rm", "network_rm") for e in self.events()))
        for key in ("enc", "sha", "manifest", "pass_file"):
            with self.subTest(missing=key):
                partial = dict(fresh)
                partial[key] = ""
                result = self.run_tool("cleanup", extra=cleanup_extra(partial))
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(e["event"] in ("rm", "volume_rm", "network_rm") for e in self.events()))
        # Wrong passphrase and tampered copied backup files are rejected.
        wrong_key_dir = self.base / "wrongkeys"
        wrong_key_dir.mkdir(mode=0o700)
        os.chmod(wrong_key_dir, 0o700)
        wrong_pass = wrong_key_dir / "wrong.pass"
        wrong_pass.write_text("wrong-passphrase\n")
        wrong_pass.chmod(0o600)
        bad_pass = dict(fresh, pass_file=str(wrong_pass))
        self.assertNotEqual(self.run_tool("cleanup", extra=cleanup_extra(bad_pass)).returncode, 0)
        copybk = self.base / "copybk"
        copybk.mkdir(mode=0o700)
        os.chmod(copybk, 0o700)
        for old, new in ((fresh["enc"], copybk / "b.enc"), (fresh["sha"], copybk / "b.sha256"),
                         (fresh["manifest"], copybk / "b.manifest.json")):
            shutil.copy2(old, new)
            os.chmod(new, 0o600)
        copied = dict(fresh, enc=str(copybk / "b.enc"), sha=str(copybk / "b.sha256"),
                      manifest=str(copybk / "b.manifest.json"))
        bad_sha = dict(copied)
        Path(copied["sha"]).write_text("0" * 64 + "\n")
        self.assertNotEqual(self.run_tool("cleanup", extra=cleanup_extra(bad_sha)).returncode, 0)
        good_manifest = Path(copied["manifest"]).read_text()
        Path(copied["manifest"]).write_text(good_manifest.replace(rb, "another-project"))
        self.assertNotEqual(self.run_tool("cleanup", extra=cleanup_extra(copied)).returncode, 0)
        Path(copied["manifest"]).write_text(good_manifest)
        self.http_control["health"] = 503
        self.assertNotEqual(self.run_tool("cleanup", extra=cleanup_extra(fresh)).returncode, 0)
        self.http_control["health"] = 200
        # Current database must be non-empty.
        empty = "sai-empty-" + uuid.uuid4().hex[:4]
        self.setup_project(empty, empty_db=True)
        self.resurrect_litellm(empty, NEW_IMAGE)
        empty_result = self.run_tool("cleanup", extra=cleanup_extra(fresh, current=empty))
        self.assertNotEqual(empty_result.returncode, 0)
        self.assertIn("empty", empty_result.stderr)
        # Forged labels fail closed before any deletion.
        volumes = self.read_fake("volumes.json")
        other = "other-project-" + uuid.uuid4().hex[:4]
        volumes["forged-volume"] = {"Name": "forged-volume", "Labels": {"com.docker.compose.project": self.project}}
        volumes["foreign-volume"] = {"Name": "foreign-volume", "Labels": {"com.docker.compose.project": other}}
        volumes["nolabel-volume"] = {"Name": "nolabel-volume", "Labels": {}}
        self.write_fake("volumes.json", volumes)
        containers = self.read_fake("containers.json")
        containers["foreign-container"] = self.make_container("foreign-container", other, "postgres", "postgres:19")
        self.write_fake("containers.json", containers)
        networks = self.read_fake("networks.json")
        networks["foreign-network"] = {"Name": "foreign-network", "Labels": {"com.docker.compose.project": other}}
        self.write_fake("networks.json", networks)
        forged = self.run_tool("cleanup", extra=cleanup_extra(fresh))
        self.assertNotEqual(forged.returncode, 0)
        self.assertFalse(any(e["event"] in ("rm", "volume_rm", "network_rm") for e in self.events()))
        volumes = self.read_fake("volumes.json")
        volumes.pop("forged-volume")
        self.write_fake("volumes.json", volumes)
        # SIGINT during cleanup records interruption; a rerun continues.
        marker = self.fake_state / "cleanup_marker"
        proc = self.popen_tool("cleanup", extra=cleanup_extra(fresh),
                               env_extra={"FAKE_BLOCK_STAGE": "cleanup_rm",
                                          "FAKE_BLOCK_MARKER": str(marker)})
        self.wait_marker(marker, proc)
        time.sleep(0.1)
        os.killpg(os.getpgid(proc.pid), signal.SIGINT)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130)
        self.assertEqual(self.state()["phase"], "cleanup_interrupted")
        marker2 = self.fake_state / "cleanup_marker2"
        proc2 = self.popen_tool("cleanup", extra=cleanup_extra(fresh),
                                env_extra={"FAKE_BLOCK_STAGE": "cleanup_rm",
                                           "FAKE_BLOCK_MARKER": str(marker2)})
        self.wait_marker(marker2, proc2)
        os.kill(proc2.pid, signal.SIGKILL)
        proc2.wait(timeout=10)
        self.kill_pid_from_marker(marker2)
        # A simulated volume-removal failure leaves the volume and returns non-zero.
        fail = self.run_tool("cleanup", extra=cleanup_extra(fresh),
                             env_extra={"FAKE_FAIL_VOLUME_RM": self.project + "_postgres19-data"})
        self.assertNotEqual(fail.returncode, 0)
        self.assertEqual(self.state()["phase"], "cleanup_partial")
        self.assertIn(self.project + "_postgres19-data", self.read_fake("volumes.json"))
        ok = self.run_tool("cleanup", extra=cleanup_extra(fresh))
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(self.state()["phase"], "cleanup_complete")
        volumes = self.read_fake("volumes.json")
        self.assertNotIn(self.project + "_postgres19-data", volumes)
        self.assertIn(rb + "_postgres19-data", volumes)
        self.assertIn("foreign-volume", volumes)
        self.assertIn("nolabel-volume", volumes)
        self.assertIn(self.model_volume, volumes)
        containers = self.read_fake("containers.json")
        self.assertIn("foreign-container", containers)
        self.assertTrue(containers["foreign-container"]["State"]["Running"])
        self.assertTrue(containers[rb + "-litellm"]["State"]["Running"])
        self.assertNotIn(self.project + "-postgres", containers)
        self.assertIn("foreign-network", self.read_fake("networks.json"))
        self.assertTrue(any(e["event"] == "volume_rm" and e["name"] == self.project + "_postgres19-data"
                            for e in self.events()))
        self.assertFalse(any("prune" in " ".join(call) for call in self.calls()))


class RecoveryContracts(ToolBase):
    """The three required examples, plus interruptions that used to leave no way forward."""

    def dump(self, project):
        """Every row of every table, for before/after comparisons."""
        tables = self.psql(project, "SELECT table_name FROM information_schema.tables "
                                    "WHERE table_schema='public' ORDER BY 1").splitlines()
        return {t: sorted(self.psql(project, 'SELECT row_to_json(t)::text FROM "%s" t' % t).splitlines())
                for t in tables}

    def ok(self, command, **kwargs):
        result = self.run_tool(command, **kwargs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def refused(self, command, text, **kwargs):
        result = self.run_tool(command, **kwargs)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(text, result.stdout + result.stderr)
        return result

    def kill9_at(self, command, stage, **env):
        marker = self.fake_state / ("marker-" + uuid.uuid4().hex)
        proc = self.popen_tool(command, env_extra={"FAKE_BLOCK_STAGE": stage, "FAKE_BLOCK_MARKER": str(marker), **env})
        self.wait_marker(marker, proc)
        os.kill(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=10)
        self.kill_pid_from_marker(marker)

    def test_example_1_empty_or_damaged_backup_blocks_migration(self):
        self.prepare_backup()
        before = self.dump(self.project)
        for key in ("enc", "sha", "manifest"):
            for content in (b"", b"damaged"):
                with self.subTest(file=key, content=content):
                    path = Path(self.backup_paths()[key])
                    good = path.read_bytes()
                    path.write_bytes(content)
                    self.clear_logs()
                    self.refused("upgrade", "error: ")
                    self.assertEqual(self.mutating_events(), [])
                    path.write_bytes(good)
        self.assertEqual(self.dump(self.project), before)
        self.assertEqual(self.state()["phase"], "backup_complete")

    def test_example_2_backup_of_another_project_is_not_restored(self):
        other, other_state = "sai-other-" + uuid.uuid4().hex[:6], self.base / "state-other"
        self.prepare_backup(project=other, state_dir=other_state, keys=("foreign",))
        self.prepare_upgrade_verify()
        before = self.dump(self.project)
        containers, volumes = self.read_fake("containers.json"), self.read_fake("volumes.json")
        foreign = self.state(other_state)

        def use_foreign(state):
            state["backup"] = foreign["backup"]
            state["operation_id"] = foreign["operation_id"]
            state["migration"]["operation_id"] = foreign["operation_id"]
            for key in ("backup_dir", "key_dir", "hmac_key_file", "passphrase_file"):
                state["config"][key] = foreign["config"][key]
        self.rewrite_state(use_foreign)
        self.clear_logs()
        self.refused("rollback", "belongs to project")
        self.assertEqual(self.mutating_events(), [])
        self.assertEqual(self.read_fake("containers.json"), containers)
        self.assertEqual(self.read_fake("volumes.json"), volumes)
        self.assertEqual(self.dump(self.project), before)

    def test_example_3_killed_migration_is_recognised_and_rolled_back(self):
        self.setup_project()
        before = self.dump(self.project)
        self.ok("backup")
        proc = self.popen_tool("upgrade", env_extra={"FAKE_MIGRATE_DELAY": "1.5"})
        self.wait_marker(self.fake_state / "migrating", proc)
        deadline = time.time() + 20
        while len(self.dump(self.project)["_prisma_migrations"]) < 2 and time.time() < deadline:
            time.sleep(0.1)
        os.kill(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=10)
        self.assertNotEqual(self.dump(self.project), before)
        check = self.ok("check")
        self.assertIn("phase=migration_starting", check.stdout)
        self.assertIn(" rollback", check.stdout.splitlines()[-1])
        self.refused("upgrade", "rollback")
        # The orphaned migration is still connected to the database; rollback must stop it first.
        self.ok("rollback")
        state = self.state()
        self.assertFalse(self.container(state["migration"]["container_name"])["State"]["Running"])
        self.assertEqual(self.dump(state["rollback"]["new_project"]), before)
        self.assertIn(self.project + "_postgres19-data", self.read_fake("volumes.json"))
        self.assertTrue(Path(state["backup"]["enc"]).exists())

    def test_abandon_can_be_retried_after_failed_or_killed_start(self):
        self.prepare_backup()
        before = self.dump(self.project)
        self.refused("rollback", "unhealthy", env_extra={"FAKE_FAIL_UP": "1"})
        self.assertEqual(self.state()["phase"], "rollback_start_failed")
        self.kill9_at("rollback", "up_litellm")
        self.assertEqual(self.state()["phase"], "rollback_starting_old_gateway")
        self.ok("rollback")
        self.assertEqual(self.state()["phase"], "rollback_abandoned")
        self.assertTrue(self.container(self.project + "-litellm")["State"]["Running"])
        self.assertEqual(self.dump(self.project), before)
        self.ok("backup")

    def test_rollback_resumes_after_interruptions_between_steps(self):
        self.setup_project()
        before = self.dump(self.project)
        self.ok("backup")
        self.ok("upgrade")
        self.ok("verify")
        # Stopped after the database was stopped but before the state was written.
        containers = self.read_fake("containers.json")
        containers[self.project + "-postgres"]["State"]["Running"] = False
        self.write_fake("containers.json", containers)
        self.refused("rollback", "postgres-init failed", env_extra={"FAKE_FAIL_INIT": "1"})
        rb = self.state()["rollback"]["new_project"]
        self.kill9_at("rollback", "up_litellm")
        self.assertEqual(self.dump(rb), before)
        self.assertTrue(self.container(rb + "-litellm")["State"]["Running"])
        self.ok("rollback")
        self.assertEqual(self.state()["rollback"]["new_project"], rb)
        self.assertEqual(self.state()["phase"], "rollback_complete")

    def test_unusable_restore_target_can_be_replaced(self):
        self.prepare_upgrade_verify()
        self.refused("rollback", "postgres-init failed", env_extra={"FAKE_FAIL_INIT": "1"})
        rb = self.state()["rollback"]["new_project"]
        self.psql(rb, "CREATE TABLE unexpected(id int)")
        self.refused("rollback", "--rollback-project")
        replacement = "sai-replace-" + uuid.uuid4().hex[:6]
        self.ok("rollback", extra=["--rollback-project", replacement])
        self.assertTrue(self.container(replacement + "-litellm")["State"]["Running"])
        self.assertIn(rb + "_postgres19-data", self.read_fake("volumes.json"))

    def test_changed_pending_list_gets_a_new_token(self):
        self.prepare_upgrade_verify()
        self.psql(self.project, "UPDATE \"LiteLLM_UserTable\" SET max_budget=1")
        first = self.run_tool("rollback")
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        rb = self.state()["rollback"]["new_project"]
        self.psql(rb, "UPDATE \"LiteLLM_UserTable\" SET max_budget=7")

        def token(result):
            return re.search(r"confirmation token: (\w+)", result.stdout)[1]
        self.refused("rollback", "invalid confirmation token", extra=["--confirm-pending", token(first)])
        second = self.run_tool("rollback")
        self.assertEqual(second.returncode, 2)
        self.assertNotEqual(token(first), token(second))
        self.ok("rollback", extra=["--confirm-pending", token(second)])

    def test_secrets_never_reach_output_state_logs_or_arguments(self):
        self.setup_project()
        self.psql(self.project, "UPDATE \"LiteLLM_AgentsTable\" SET litellm_params='{\"api_key\":\"provider-secret-1\"}'")
        outputs = [self.ok("backup"),
                   self.ok("upgrade", env_extra={"FAKE_MIGRATE_OUTPUT": "synthetic-db-password"}),
                   self.ok("verify")]
        self.psql(self.project, "UPDATE \"LiteLLM_AgentsTable\" SET litellm_params='{\"api_key\":\"provider-secret-2\"}'")
        rollback = self.run_tool("rollback")
        self.assertEqual(rollback.returncode, 2, rollback.stdout + rollback.stderr)
        self.assertIn("litellm_params", rollback.stdout)
        outputs.append(rollback)
        paths = self.backup_paths()
        secrets = ["synthetic-pg-password", "synthetic-db-password", "synthetic-salt", "synthetic-redis-password",
                   MASTER_KEY, "provider-secret", Path(paths["pass_file"]).read_text().strip(),
                   Path(paths["hmac_key"]).read_text().strip()]
        text = {"output": "".join(o.stdout + o.stderr for o in outputs), "arguments": json.dumps(self.calls())}
        for path in self.state_dir.rglob("*"):
            if path.is_file() and Path(paths["key_dir"]) not in path.parents:
                text[str(path)] = path.read_bytes().decode("utf-8", "replace")
        self.assertIn("[hidden]", "".join(text.values()))
        for name, content in text.items():
            for secret in secrets:
                self.assertNotIn(secret, content, name)

    def test_hidden_database_client_blocks_upgrade(self):
        self.prepare_backup()
        client = subprocess.Popen(
            [PGBIN + "/psql", "-X", "-h", str(self.pg_sock), "-U", "postgres", "-d", db_name(self.ns, self.project)],
            env={"LC_ALL": "C", "PGAPPNAME": "a|b|not a client"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            client.stdin.write(b"SELECT 1;\n")
            client.stdin.flush()
            client.stdout.readline()
            self.clear_logs()
            self.refused("upgrade", "another database client")
            self.assertFalse(any(e["event"] == "migrate_start" for e in self.events()))
        finally:
            client.communicate()

    def test_cleanup_needs_backup_of_the_current_database_and_idle_target(self):
        self.prepare_upgrade_verify()
        self.ok("rollback")
        rb, state_rb = self.state()["rollback"]["new_project"], self.base / "state-rb"
        self.ok("backup", project=rb, state_dir=state_rb)
        self.ok("rollback", project=rb, state_dir=state_rb)
        paths = self.backup_paths(state_rb)
        extra = ["--backup-enc", paths["enc"], "--backup-pass-file", paths["pass_file"],
                 "--backup-sha-file", paths["sha"], "--manifest", paths["manifest"], "--hmac-key-file", paths["hmac_key"]]
        manifest = Path(paths["manifest"])
        good = manifest.read_text()
        forged = dict(json.loads(good), db_system_id="1")
        forged["hmac_sha256"] = self.tool_module().compute_manifest_hmac(
            Path(paths["hmac_key"]).read_text().strip().encode(), forged)
        manifest.write_text(json.dumps(forged))
        self.refused("cleanup", "not taken from the current database", extra=extra)
        manifest.write_text(good)
        containers = self.read_fake("containers.json")
        containers[self.project + "-postgres"]["State"]["Running"] = True
        self.write_fake("containers.json", containers)
        self.refused("cleanup", "still in use", extra=extra)
        self.assertIn(self.project + "_postgres19-data", self.read_fake("volumes.json"))
        containers[self.project + "-postgres"]["State"]["Running"] = False
        self.write_fake("containers.json", containers)
        # Langfuse volumes are not in the gateway backup, so nothing at all is removed.
        for name in ("pg19", "redis", "clickhouse", "minio"):
            with self.subTest(langfuse_volume=name):
                volume = self.project + "_lf-v4-" + name
                volumes = self.read_fake("volumes.json")
                self.write_fake("volumes.json", dict(volumes, **{volume: {
                    "Name": volume, "Labels": {"com.docker.compose.project": self.project}}}))
                self.clear_logs()
                self.refused("cleanup", "holds Langfuse data", extra=extra)
                self.assertEqual(self.mutating_events(), [])
                self.write_fake("volumes.json", volumes)
        self.ok("cleanup", extra=extra)
        self.assertNotIn(self.project + "_postgres19-data", self.read_fake("volumes.json"))

    def test_shells_give_the_same_result(self):
        self.setup_project()
        results = {(r.returncode, r.stdout, r.stderr) for r in (
            self.run_tool("check", shell=shell) for shell in ("/bin/sh", "/bin/bash", "/bin/zsh"))}
        self.assertEqual(len(results), 1, results)
        self.assertEqual(results.pop()[0], 0)

    def test_comparison_reports_every_security_relevant_change(self):
        compare = self.tool_module().compare_snapshots

        def run(entity, restored, migrated):
            return compare({"entities": {entity: {"rows": restored}}}, {"entities": {entity: {"rows": migrated}}})
        base = {"blocked": False, "allowed_routes": [], "tpm_limit": None}
        # A field nobody listed, a limit of zero, and a filled column that the migration added.
        for change in ({"allowed_routes": ["/x"]}, {"tpm_limit": 0}, {"allowed_ips": "hidden:1"}, {"future": 3}):
            self.assertTrue(run("keys", {"k": base}, {"k": {**base, **change}})["pending"], change)
        # Empty columns added by the migration and null -> false are not restrictions.
        for change in ({"allowed_ips": []}, {"new_flag": False}):
            result = run("keys", {"k": base}, {"k": {**base, **change}})
            self.assertFalse(result["pending"] or result["replays"], change)
        self.assertFalse(run("teams", {"t": {"blocked": False}}, {"t": {"blocked": None}})["replays"])
        for entity in ("keys", "teams", "end_users", "projects"):
            self.assertTrue(run(entity, {"x": {"blocked": False}}, {"x": {"blocked": True}})["replays"], entity)
            self.assertTrue(run(entity, {"x": {"blocked": False}}, {})["replays"], entity)
        for entity in ("users", "budgets", "team_members", "object_permissions"):
            self.assertTrue(run(entity, {"x": {}}, {})["pending"], entity)
        # Once an agent is disabled, its kill switch needs no second replay.
        agent = {"enabled": False, "kill_switch": None}
        self.assertFalse(run("agents", {"a": agent}, {"a": {**agent, "kill_switch": "hidden:1"}})["replays"])


class PrivatePermissionContracts(ToolBase):
    def test_private_file_and_directory_owner_mode_checks(self):
        mod = self.tool_module()
        private_file = self.base / "secret"
        private_file.write_text("synthetic")
        private_file.chmod(0o600)
        mod.check_private_file(private_file, "secret", 0o600)
        private_file.chmod(0o644)
        with self.assertRaises(mod.UpgradeError):
            mod.check_private_file(private_file, "secret", 0o600)
        private_file.chmod(0o600)
        link = self.base / "secret-link"
        link.symlink_to(private_file)
        with self.assertRaises(mod.UpgradeError):
            mod.check_private_file(link, "secret", 0o600)
        with mock.patch("os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(mod.UpgradeError):
                mod.check_private_file(private_file, "secret", 0o600)
        private_dir = self.base / "private"
        private_dir.mkdir(mode=0o700)
        os.chmod(private_dir, 0o700)
        mod.check_private_dir(private_dir, "private")
        os.chmod(private_dir, 0o755)
        with self.assertRaises(mod.UpgradeError):
            mod.check_private_dir(private_dir, "private")
        os.chmod(private_dir, 0o700)
        dir_link = self.base / "private-link"
        dir_link.symlink_to(private_dir)
        with self.assertRaises(mod.UpgradeError):
            mod.check_private_dir(dir_link, "private")
        with mock.patch("os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(mod.UpgradeError):
                mod.check_private_dir(private_dir, "private")




if __name__ == "__main__":
    unittest.main()
