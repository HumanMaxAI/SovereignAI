#!/usr/bin/env python3
"""Safe backup, upgrade, verification and rollback helper for the LiteLLM gateway.

The tool keeps private state under a 0700 directory and never prints secrets.
All Compose commands go through llmops/stack.sh with an explicit project name.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

OLD_IMAGE = "dhi.io/litellm:1.110.0-debian13@sha256:8bdd746eecced28bdda7147c577ec3219e45747ec373572cea4a5ed2178142a6"
NEW_IMAGE = "dhi.io/litellm:1.115.1-debian13@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc"
TOOL_VERSION = "1.0.0"
SCHEMA_VERSION = 1
ROOT = Path(__file__).resolve().parents[3]
STACK = ROOT / "llmops/stack.sh"
sys.path.insert(0, str(ROOT / "llmops/scripts"))
import images  # noqa: E402  (shared image selection rules)

REPO_ROOT = ROOT

# Access-control tables compared after a rollback, with their primary keys.
ENTITY_TABLES = {
    "keys": ("LiteLLM_VerificationToken", ("token",)),
    "teams": ("LiteLLM_TeamTable", ("team_id",)),
    "users": ("LiteLLM_UserTable", ("user_id",)),
    "end_users": ("LiteLLM_EndUserTable", ("user_id",)),
    "agents": ("LiteLLM_AgentsTable", ("agent_id",)),
    "agent_identities": ("LiteLLM_AgentIdentity", ("agent_id",)),
    "organizations": ("LiteLLM_OrganizationTable", ("organization_id",)),
    "projects": ("LiteLLM_ProjectTable", ("project_id",)),
    "team_members": ("LiteLLM_TeamMembership", ("user_id", "team_id")),
    "organization_members": ("LiteLLM_OrganizationMembership", ("user_id", "organization_id")),
    "budgets": ("LiteLLM_BudgetTable", ("budget_id",)),
    "object_permissions": ("LiteLLM_ObjectPermissionTable", ("object_permission_id",)),
}
KEY_TABLES = {table for table, _ in ENTITY_TABLES.values()} | {"LiteLLM_MCPServerTable"}
# Usage counters and bookkeeping that change without any administrator decision.
VOLATILE_COLUMNS = {
    "created_at", "updated_at", "created_by", "updated_by", "settings_updated_at", "last_active",
    "spend", "total_spend", "model_spend", "soft_budget_cooldown", "budget_reset_at",
    "budget_reset_count", "key_id", "key_rotation_at", "last_rotation_at", "rotation_count",
    "last_breach_check_at", "last_authenticated_at", "revision",
}
# Shown as they are; every other non-empty value is replaced by a keyed digest.
PLAIN_FIELDS = {
    "token", "key_alias", "team_id", "team_alias", "user_id", "user_alias", "user_email", "user_role",
    "agent_id", "agent_name", "organization_id", "organization_alias", "project_id", "project_alias",
    "alias", "budget_id", "object_permission_id", "blocked", "enabled", "active", "expires", "models",
    "allowed_models", "allowed_routes", "max_budget", "soft_budget", "budget_duration", "tpm_limit",
    "rpm_limit", "tpd_limit", "max_parallel_requests", "provider",
}
SECRET_KEYS = ("LITELLM_MASTER_KEY", "POSTGRES_PASSWORD", "LITELLM_DB_PASSWORD", "LITELLM_SALT_KEY",
               "REDIS_PASSWORD")
PRIVATE_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
TIMEOUT_DEFAULT = 180


class UpgradeError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


class Terminated(BaseException):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def signal_code(signum):
    return 128 + int(signum)


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def iso_now():
    return now_utc().isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_iso(value):
    if not isinstance(value, str):
        raise ValueError("not a timestamp string")
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_relative_to(path, parent):
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def emit(args, payload, lines):
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    for line in lines:
        print(line)
    if not lines and not payload.get("ok"):
        print("error: %s stopped in phase %s: %s" % (
            payload.get("command"), payload.get("phase"), payload.get("error") or "see the state file and logs"),
            file=sys.stderr)
        if payload.get("next"):
            print("next: %s" % payload["next"], file=sys.stderr)


# ---------- private paths, files and state ----------


def check_private_dir(path, label):
    p = Path(path)
    if p.is_symlink():
        raise UpgradeError("refusing symlinked %s: %s" % (label, p))
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        raise UpgradeError("missing %s: %s" % (label, p)) from None
    if not stat.S_ISDIR(st.st_mode):
        raise UpgradeError("%s must be a real directory: %s" % (label, p))
    if st.st_uid != os.geteuid():
        raise UpgradeError("%s must be owned by the current user: %s" % (label, p))
    if stat.S_IMODE(st.st_mode) & 0o077 or stat.S_IMODE(st.st_mode) & 0o700 != 0o700:
        raise UpgradeError("%s must be mode 0700: %s" % (label, p))
    if is_relative_to(p, REPO_ROOT):
        raise UpgradeError("%s must be outside the repository: %s" % (label, p))


def check_private_file(path, label, mode=0o600):
    p = Path(path)
    if p.is_symlink():
        raise UpgradeError("refusing symlinked %s: %s" % (label, p))
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        raise UpgradeError("missing %s: %s" % (label, p)) from None
    if not stat.S_ISREG(st.st_mode):
        raise UpgradeError("%s must be a regular file: %s" % (label, p))
    if st.st_uid != os.geteuid():
        raise UpgradeError("%s must be owned by the current user: %s" % (label, p))
    actual = stat.S_IMODE(st.st_mode)
    if actual != mode:
        raise UpgradeError("%s must be mode %04o, got %04o: %s" % (label, mode, actual, p))


def no_symlink_components(path, label):
    p = Path(os.path.abspath(os.path.expanduser(str(path))))
    # Reject symlinks in existing path components without resolving through them.
    parts = p.parts
    current = Path(parts[0])
    for part in parts[1:]:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            if current.parent == Path("/"):
                # Allow system aliases such as /tmp -> /private/tmp and /var -> /private/var.
                continue
            raise UpgradeError("%s path must not contain symlinks: %s" % (label, current))
    real = Path(os.path.realpath(p))
    if is_relative_to(real, REPO_ROOT):
        raise UpgradeError("%s must be outside the repository: %s" % (label, p))
    return p


def ensure_private_dir(path, label):
    p = Path(path)
    if p.is_symlink():
        raise UpgradeError("refusing symlinked %s: %s" % (label, p))
    if p.exists():
        check_private_dir(p, label)
        return p
    parent = p.parent
    if not parent.exists():
        # Create missing parents privately as well.
        parent_stack = []
        q = parent
        while not q.exists():
            if q.is_symlink():
                raise UpgradeError("refusing symlinked parent of %s" % label)
            parent_stack.append(q)
            q = q.parent
        for component in reversed(parent_stack):
            os.mkdir(component, 0o700)
            os.chmod(component, 0o700)
    elif parent.is_symlink():
        raise UpgradeError("refusing symlinked parent of %s" % label)
    os.mkdir(p, 0o700)
    os.chmod(p, 0o700)
    check_private_dir(p, label)
    return p


def mkstemp_private(directory, prefix):
    fd, name = tempfile.mkstemp(prefix=prefix, dir=str(directory))
    os.fchmod(fd, 0o600)
    return fd, Path(name)


def atomic_write_bytes(path, data, mode=0o600):
    path = Path(path)
    directory = path.parent
    fd, tmp = mkstemp_private(directory, "." + path.name + ".tmp.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        os.chmod(path, mode)
        try:
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def atomic_write_json(path, obj, mode=0o600):
    atomic_write_bytes(path, (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8"), mode)


def state_dir_path(args):
    return Path(os.path.abspath(os.path.expanduser(
        args.state_dir or ("~/.local/state/sovereignai-l3-upgrade/" + args.project))))


def default_config(args):
    def path(value, default):
        return Path(os.path.abspath(os.path.expanduser(value))) if value else default

    state_dir = state_dir_path(args)
    key_dir = path(args.key_dir, state_dir / "keys")
    env = os.environ
    return {
        "state_dir": str(state_dir),
        "backup_dir": str(path(args.backup_dir, state_dir / "backups")),
        "key_dir": str(key_dir),
        "env_file": str(path(args.env_file, ROOT / "deploy/compose/.env")),
        "hmac_key_file": str(path(args.hmac_key_file, key_dir / "hmac.key")),
        "passphrase_file": str(path(args.passphrase_file, key_dir / "backup.pass")),
        "upgrade_cidr": normalize_cidr(args.upgrade_cidr if args.upgrade_cidr is not None else env.get("LLMOPS_NETWORK_CIDR", ""), "upgrade CIDR"),
        "rollback_cidr": normalize_cidr(args.rollback_cidr if args.rollback_cidr is not None else env.get("ROLLBACK_NETWORK_CIDR", ""), "rollback CIDR"),
        "model_volume": args.model_volume or env.get("LLMOPS_MODEL_VOLUME") or None,
        "rollback_port": args.rollback_port,
        "flags": effective_flags(),
    }


def recorded_config(args, state, state_dir):
    """Return the recorded configuration; explicit options must agree with it."""
    recorded = dict(state.get("config") or {})
    explicit = {
        "backup_dir": args.backup_dir, "key_dir": args.key_dir, "env_file": args.env_file,
        "passphrase_file": args.passphrase_file, "hmac_key_file": args.hmac_key_file,
        "upgrade_cidr": args.upgrade_cidr, "rollback_cidr": args.rollback_cidr,
        "model_volume": args.model_volume, "rollback_port": args.rollback_port,
    }
    for key, value in explicit.items():
        # Cleanup names the HMAC key of the fresh backup, which may belong to another project.
        if value is None or (args.command == "cleanup" and key == "hmac_key_file"):
            continue
        if key.endswith(("_dir", "_file")):
            value = os.path.abspath(os.path.expanduser(str(value)))
        elif key.endswith("_cidr"):
            value = normalize_cidr(value, key)
        elif key == "rollback_port":
            value = parse_port(value, label="rollback port", forbid_4000=True)
        if value != recorded.get(key):
            raise UpgradeError("option %s does not match recorded state configuration" % key.replace("_", "-"))
    recorded["state_dir"] = str(state_dir)
    return recorded


def load_config_from_state(args):
    state_dir = state_dir_path(args)
    if not state_dir.exists():
        raise UpgradeError("state directory does not exist: %s; run backup first" % state_dir)
    check_private_dir(state_dir, "state directory")
    state = load_state(state_dir, args.project)
    return recorded_config(args, state, state_dir), state


def state_integrity(state):
    core = {k: v for k, v in state.items() if k != "integrity"}
    return sha256_bytes(canonical_json(core).encode("utf-8"))


def save_state(state_dir, state):
    state = dict(state)
    state["updated_at"] = iso_now()
    core = {k: v for k, v in state.items() if k != "integrity"}
    state["integrity"] = sha256_bytes(canonical_json(core).encode("utf-8"))
    state_file = Path(state_dir) / "state.json"
    atomic_write_json(state_file, state)
    return state


def load_state(state_dir, project):
    state_file = Path(state_dir) / "state.json"
    check_private_file(state_file, "state file", 0o600)
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise UpgradeError("state file is unreadable, truncated or invalid JSON: %s" % state_file)
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise UpgradeError("unsupported or invalid state file schema")
    if data.get("integrity") != state_integrity(data):
        raise UpgradeError("state file integrity check failed: %s" % state_file)
    if data.get("project") != project:
        raise UpgradeError("state file belongs to project %r, not %r" % (data.get("project"), project))
    return data


def acquire_lock(state_dir, readonly=False):
    state_dir = Path(state_dir)
    lock_path = state_dir / "lock"
    if readonly:
        if not lock_path.exists():
            return None
        if lock_path.is_symlink():
            raise UpgradeError("refusing symlinked lock file")
        fd = os.open(lock_path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise UpgradeError("another operation is in progress (lock is held)")
        return fd
    if lock_path.exists():
        check_private_file(lock_path, "lock file", 0o600)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(lock_path, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise UpgradeError("another operation is in progress (lock is held)")
    return fd


def release_lock(fd):
    if fd is not None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def cleanup_residue(state_dir):
    """Remove only our own leftover private temporary files after an interrupted run."""
    state_dir = Path(state_dir)
    removed = []
    for directory, prefixes in ((state_dir / "tmp", ("plain-", "part-enc-")),
                                (state_dir / "snapshots", (".",)),
                                (state_dir, (".state.json.tmp.",))):
        if not directory.is_dir() or directory.is_symlink():
            continue
        for entry in directory.iterdir():
            if entry.is_symlink() or not entry.is_file() or not entry.name.startswith(prefixes):
                continue
            if os.lstat(entry).st_uid != os.geteuid():
                raise UpgradeError("refusing residual temporary file owned by another user: %s" % entry)
            entry.unlink()
            removed.append(entry.name)
    return removed


def report_residue(removed):
    if removed:
        print("note: cleaned residual private temporary file(s) from an interrupted run: %s" % ", ".join(sorted(removed)), file=sys.stderr)


# ---------- config validation ----------

def normalize_cidr(value, label):
    value = (value or "").strip()
    if not value:
        return ""
    try:
        net = ipaddress.IPv4Network(value, strict=True)
    except ValueError:
        raise UpgradeError("%s must be a canonical RFC1918 IPv4 /24 network (host bits must be zero): %s" % (label, value))
    if net.prefixlen != 24:
        raise UpgradeError("%s must be an RFC1918 IPv4 /24 network" % label)
    private = [ipaddress.IPv4Network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    if not any(net.subnet_of(p) for p in private):
        raise UpgradeError("%s must be an RFC1918 IPv4 /24 network" % label)
    return str(net)


def parse_port(value, label="port", forbid_4000=False):
    text = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,4}", text):
        raise UpgradeError("%s must be a canonical decimal port without leading zeros" % label)
    port = int(text)
    if port > 65535 or (forbid_4000 and port == 4000):
        raise UpgradeError("%s is out of range or forbidden" % label)
    return port


def effective_flags(values=None):
    """Feature flags from an environment mapping; presets count as if their flags were set."""
    values = os.environ if values is None else values
    preset = (values.get("LLMOPS_PRESET") or "custom").strip()
    if preset not in ("custom", "minimal", "standard", "advanced", "unified"):
        raise UpgradeError("unsupported LLMOPS_PRESET value: %s" % preset)
    flags = {}
    for name in ("guardrails", "mcp", "agent", "langfuse"):
        flags[name] = values.get("LLMOPS_" + name.upper(), "0")
        if flags[name] not in ("0", "1"):
            raise UpgradeError("LLMOPS_%s must be 0 or 1" % name.upper())
    if preset in ("standard", "advanced", "unified"):
        flags["agent"] = "1"
    if preset in ("advanced", "unified"):
        flags["langfuse"] = "1"
    return flags


def check_feature_flags(env_values):
    for flags in (effective_flags(), effective_flags(env_values)):
        if flags["agent"] == "1":
            raise UpgradeError("refusing: LLMOPS_AGENT=1 is not supported yet (a preset or environment setting enables it); wait for the Agent setup fix before upgrading")
        if flags["langfuse"] == "1":
            raise UpgradeError("refusing: LLMOPS_LANGFUSE=1 is not verified yet (a preset or environment setting enables it); wait until Langfuse upgrades are verified")


def read_env_file(path):
    no_symlink_components(path, "environment file")
    check_private_file(path, "environment file", 0o600)
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if key in values:
            raise UpgradeError("duplicate key in environment file: %s" % key)
        values[key] = value
    missing = [key for key in SECRET_KEYS if not values.get(key)]
    if missing:
        raise UpgradeError("environment file is missing required keys: %s" % ", ".join(missing))
    for key, value in values.items():
        if re.search(r"KEY|PASSWORD|SECRET|TOKEN", key) and len(value) >= 8:
            _SECRETS.update((value, urllib.parse.quote(value, safe="")))
    return values


def check_image_choice(env_file):
    """Only DHI installations (recorded, or older ones without a record) are supported; never switch."""
    try:
        recorded = images.read_recorded_mode(Path(env_file))[1]
        selected = images.resolve(Path(env_file), dict(os.environ, LITELLM_IMAGE=""))
    except (images.ImageConfigError, OSError) as error:
        raise UpgradeError("image selection is invalid: %s" % error)
    if recorded == "official" or selected["mode"] != "dhi":
        raise UpgradeError("refusing: this installation uses the official images (SOVEREIGNAI_IMAGES=official), but this "
                           "tool only moves between two pinned DHI gateway images; it never switches the image set")
    for name in ("POSTGRES_IMAGE", "REDIS_IMAGE"):
        if not docker_image_id(selected["env"][name]):
            raise UpgradeError("missing pinned image locally (this tool does not pull): %s" % selected["env"][name])


def validate_images():
    for label, image in (("old", OLD_IMAGE), ("new", NEW_IMAGE)):
        if not docker_image_id(image):
            raise UpgradeError("missing pinned %s image locally: %s" % (label, image))


def validate_config(cfg, project, require_model_volume=True):
    env_values = read_env_file(cfg["env_file"])
    check_feature_flags(env_values)
    check_image_choice(cfg["env_file"])
    if cfg["upgrade_cidr"]:
        if not cfg["rollback_cidr"]:
            raise UpgradeError("when a fixed upgrade CIDR is used, --rollback-cidr must also be set to a different RFC1918 /24")
        if ipaddress.IPv4Network(cfg["upgrade_cidr"]).overlaps(ipaddress.IPv4Network(cfg["rollback_cidr"])):
            raise UpgradeError("rollback CIDR must differ from and not overlap the upgrade CIDR")
    cfg["port"] = parse_port(env_values.get("LITELLM_PORT", "4000"), label="LITELLM_PORT in environment file")
    if cfg.get("rollback_port") is not None:
        cfg["rollback_port"] = parse_port(cfg["rollback_port"], label="rollback port", forbid_4000=True)
        if cfg["rollback_port"] == cfg["port"]:
            raise UpgradeError("rollback port must differ from the upgrade project port")
    name = cfg.get("model_volume")
    if require_model_volume and name:
        if not VOLUME_NAME_RE.fullmatch(name):
            raise UpgradeError("invalid model volume name: %r" % name)
        if name == "sovereignai-l3":
            raise UpgradeError("refusing to use the shared model volume name")
        volume = docker_volume_inspect(name)
        if volume is None:
            raise UpgradeError("model volume does not exist: %s" % name)
        if (volume.get("Labels") or {}).get("com.docker.compose.project", project) != project:
            raise UpgradeError("model volume %s is labelled with another project" % name)


def stack_env(cfg, project, image, port, cidr):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LLMOPS_") and key not in SECRET_KEYS}
    env.update({
        "LLMOPS_PROJECT_NAME": project,
        "LLMOPS_ENV_FILE": cfg["env_file"],
        "LLMOPS_GUARDRAILS": cfg["flags"]["guardrails"],
        "LLMOPS_MCP": cfg["flags"]["mcp"],
        "LLMOPS_AGENT": "0",
        "LLMOPS_LANGFUSE": "0",
        "LLMOPS_ONLINE": "0",
        "COMPOSE_PROFILES": "",
        # Checked by check_image_choice: the installation already uses DHI.
        "SOVEREIGNAI_IMAGES": "dhi",
        "LITELLM_IMAGE": image,
        "LITELLM_PORT": str(port),
    })
    if cidr:
        env["LLMOPS_NETWORK_CIDR"] = cidr
    if cfg.get("model_volume"):
        env["LLMOPS_MODEL_VOLUME"] = cfg["model_volume"]
    return env


# ---------- subprocess, docker, HTTP ----------


class CmdResult:
    def __init__(self, rc, out, err):
        self.rc = rc
        self.out = out
        self.err = err


_SECRETS = set()


def scrub(text):
    """Remove known secret values before text reaches output, state or logs."""
    for secret in _SECRETS:
        text = text.replace(secret, "[hidden]")
    return text


def scrub_file(path):
    path = Path(path)
    if path.is_file() and not path.is_symlink():
        text = path.read_bytes().decode("utf-8", "surrogateescape")
        clean = scrub(text)
        if clean != text:
            atomic_write_bytes(path, clean.encode("utf-8", "surrogateescape"))


def kill_group(proc):
    """Stop a helper and everything it started, so no orphan can create containers later."""
    for signum, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signum)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=wait)


def run_cmd(cmd, env=None, timeout=None, input_bytes=None, stdin_path=None, stdout_path=None,
            merge_stderr=False):
    with contextlib.ExitStack() as files:
        stdin = subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL
        stdout = subprocess.PIPE
        if stdin_path is not None:
            stdin = files.enter_context(open(stdin_path, "rb"))
        if stdout_path is not None:
            stdout = files.enter_context(open(stdout_path, "wb"))
            os.chmod(stdout_path, 0o600)
        try:
            proc = subprocess.Popen(cmd, env=env, stdin=stdin, stdout=stdout, start_new_session=True,
                                    stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE)
        except FileNotFoundError:
            raise UpgradeError("required command not found: %s" % cmd[0])
        try:
            out, err = proc.communicate(input_bytes, timeout=timeout)
        except BaseException:
            kill_group(proc)
            raise
    return CmdResult(proc.returncode, (out or b"").decode("utf-8", "replace"),
                     scrub((err or b"").decode("utf-8", "replace")))


_PG_CACHE = {}
_SCHEMA_CACHE = {}


def stack_cmd(cfg, project, image, args, port=None, cidr=None, timeout=TIMEOUT_DEFAULT):
    _PG_CACHE.clear()
    _SCHEMA_CACHE.clear()
    env = stack_env(cfg, project, image, port, cidr)
    return run_cmd(["/bin/sh", str(STACK), "opc", *args], env=env, timeout=timeout)


def docker(args, timeout=60):
    return run_cmd(["docker", *args], timeout=timeout)


def docker_inspect_object(kind, name_or_id):
    args = ["docker", "inspect", name_or_id] if kind == "container" else ["docker", kind, "inspect", name_or_id]
    result = run_cmd(args, timeout=60)
    if result.rc == 0:
        try:
            data = json.loads(result.out)
        except ValueError:
            raise UpgradeError("unexpected JSON from docker %s inspect" % kind)
        return data[0] if isinstance(data, list) and data else None
    err = result.err or ""
    if re.search(r"no such|not found|does not exist", err, re.I):
        return None
    raise UpgradeError("docker %s inspect failed (not a clear not-found error): %s" % (kind, err.strip()[:200]))


def docker_container_inspect(ref):
    return docker_inspect_object("container", ref)


def docker_volume_inspect(name):
    return docker_inspect_object("volume", name)


def docker_image_id(image):
    data = docker_inspect_object("image", image)
    return data.get("Id") if isinstance(data, dict) else None


def check_docker():
    result = docker(["info"], timeout=30)
    if result.rc != 0:
        raise UpgradeError("Docker is unavailable; start the engine and retry")
    return True


def container_project(ctr):
    labels = (ctr.get("Config") or {}).get("Labels") or {}
    return labels.get("com.docker.compose.project")


def container_service(ctr):
    labels = (ctr.get("Config") or {}).get("Labels") or {}
    return labels.get("com.docker.compose.service")


def container_name(ctr):
    return str(ctr.get("Name") or "").lstrip("/")


def container_env(ctr):
    values = {}
    for entry in (ctr.get("Config") or {}).get("Env") or []:
        if isinstance(entry, str) and "=" in entry:
            key, value = entry.split("=", 1)
            values[key] = value
    return values


def container_ip_addresses(ctr):
    networks = ((ctr.get("NetworkSettings") or {}).get("Networks") or {})
    ips = set()
    for network in networks.values():
        if isinstance(network, dict):
            ip = network.get("IPAddress") or network.get("GlobalIPv6Address")
            if ip:
                ips.add(ip)
    return ips


def container_volume_mounts(ctr):
    mounts = []
    for mount in ctr.get("Mounts") or []:
        if isinstance(mount, dict) and mount.get("Type") == "volume" and mount.get("Name"):
            mounts.append(mount["Name"])
    return mounts


def list_project_container_ids(project, service=None):
    args = ["ps", "-aq", "--filter", "label=com.docker.compose.project=%s" % project]
    if service:
        args += ["--filter", "label=com.docker.compose.service=%s" % service]
    result = docker(args)
    if result.rc != 0:
        raise UpgradeError("docker ps failed")
    return [line.strip() for line in result.out.splitlines() if line.strip()]


def list_project_volumes(project):
    result = docker(["volume", "ls", "-q", "--filter", "label=com.docker.compose.project=%s" % project])
    if result.rc != 0:
        raise UpgradeError("docker volume ls failed")
    return [line.strip() for line in result.out.splitlines() if line.strip()]


def list_project_networks(project):
    result = docker(["network", "ls", "--filter", "label=com.docker.compose.project=%s" % project, "--format", "{{.Name}}"])
    if result.rc != 0:
        raise UpgradeError("docker network ls failed")
    return [line.strip() for line in result.out.splitlines() if line.strip()]


def project_containers(project, service=None):
    result = []
    for cid in list_project_container_ids(project, service=service):
        ctr = docker_container_inspect(cid)
        if ctr is None:
            continue
        if container_project(ctr) != project:
            raise UpgradeError("container %s does not belong to project %s" % (container_name(ctr) or cid, project))
        result.append(ctr)
    return result


def find_service_container(project, service):
    matches = [ctr for ctr in project_containers(project, service=service) if container_service(ctr) == service]
    if len(matches) > 1:
        raise UpgradeError("multiple %s containers found for project %s" % (service, project))
    return matches[0] if matches else None


def stop_container_verified(ctr, project, timeout=30):
    if container_project(ctr) != project:
        raise UpgradeError("refusing to stop a container from another project")
    cid = ctr.get("Id")
    if not cid:
        raise UpgradeError("container has no ID")
    if (ctr.get("State") or {}).get("Running"):
        _PG_CACHE.clear()
        result = docker(["stop", "-t", str(timeout), cid], timeout=timeout + 30)
        if result.rc != 0:
            raise UpgradeError("failed to stop container %s: %s" % (cid[:12], (result.err or "").strip()[:160]))
    refreshed = docker_container_inspect(cid)
    if refreshed is None:
        raise UpgradeError("container disappeared after stop: %s" % cid[:12])
    if (refreshed.get("State") or {}).get("Running"):
        raise UpgradeError("container is still running after stop: %s" % cid[:12])
    return refreshed


def kill_container_verified(ctr, project):
    if container_project(ctr) != project:
        raise UpgradeError("refusing to kill a container from another project")
    cid = ctr.get("Id")
    if not cid:
        raise UpgradeError("container has no ID")
    if (ctr.get("State") or {}).get("Running"):
        _PG_CACHE.clear()
        docker(["kill", cid], timeout=30)
    refreshed = docker_container_inspect(cid)
    return refreshed if refreshed is not None else ctr


def http_status(url, headers=None, timeout=15):
    request = urllib.request.Request(url, headers=headers or {})
    # Loopback only: never hand the admin key to a proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read(1024 * 1024)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read(1024 * 1024)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None, b""


def loopback_port(gateway):
    bindings = ((gateway.get("NetworkSettings") or {}).get("Ports") or {}).get("4000/tcp") or []
    if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
        raise UpgradeError("gateway is not published on exactly one loopback port")
    return str(bindings[0].get("HostPort"))


# ---------- compose render validation ----------


def render_project(cfg, project, image, port, cidr):
    result = stack_cmd(cfg, project, image, ["config", "--format", "json"], port=port, cidr=cidr, timeout=90)
    if result.rc != 0:
        raise UpgradeError("compose config render failed for project %s: %s" % (project, result.err.strip()[-240:]))
    try:
        config = json.loads(result.out)
    except ValueError:
        raise UpgradeError("compose config render returned invalid JSON for project %s" % project)
    return validate_render(config, project, image, port, cidr, cfg.get("model_volume"), cfg["flags"])


def validate_render(config, project, image, port, cidr, model_volume, flags):
    services = config.get("services") or {}
    litellm = services.get("litellm") or {}
    migrate = services.get("litellm-migrate") or {}
    content = ((config.get("configs") or {}).get("routes") or {}).get("content", "") or ""
    env = litellm.get("environment") or {}
    menv = migrate.get("environment") or {}
    ports = litellm.get("ports") or []
    published = []
    for entry in ports:
        if isinstance(entry, dict):
            published.append((str(entry.get("host_ip") or ""), str(entry.get("published") or ""),
                              str(entry.get("target") or ""), str(entry.get("protocol") or "tcp")))
    volumes = config.get("volumes") or {}
    pg_volume = (volumes.get("postgres19-data") or {}).get("name")
    model_name = (volumes.get("ollama-models") or {}).get("name")
    subnets = []
    for net in (config.get("networks") or {}).values():
        for cfg_item in (((net or {}).get("ipam") or {}).get("config") or []):
            if isinstance(cfg_item, dict) and cfg_item.get("subnet"):
                subnets.append(str(cfg_item["subnet"]))
    checks = {
        "project": config.get("name") == project,
        "litellm_image": litellm.get("image") == image,
        "migrate_image": migrate.get("image") == image,
        "litellm_schema_update_disabled": str(env.get("DISABLE_SCHEMA_UPDATE")) == "true",
        "litellm_destructive_migrations_disabled": str(env.get("LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS")) == "true",
        "migrate_schema_update_enabled": str(menv.get("DISABLE_SCHEMA_UPDATE")) == "false",
        "guardrails_render_matches_flag": ("customer_policy.handler" in content) == (flags.get("guardrails") == "1"),
        "langfuse_render_matches_flag": ("lf_export.handler" in content) == (flags.get("langfuse") == "1"),
        "langfuse_services_absent": not any(name == "langfuse" or name.startswith("lf-") for name in services),
        "mcp_services_render_matches_flag": ({"clock", "weather"} <= set(services)) == (flags.get("mcp") == "1" or flags.get("agent") == "1"),
        "agent_service_render_matches_flag": ("mcp-agent" in services) == (flags.get("agent") == "1"),
        "postgres_volume_name": pg_volume == project + "_postgres19-data",
        "loopback_port_binding": published == [("127.0.0.1", str(port), "4000", "tcp")],
    }
    if model_volume:
        checks["model_volume_name"] = model_name == model_volume
    if cidr:
        try:
            wanted = ipaddress.ip_network(cidr)
            checks["networks_within_cidr"] = bool(subnets) and all(
                ipaddress.ip_network(s, strict=False).subnet_of(wanted) for s in subnets)
        except ValueError:
            checks["networks_within_cidr"] = False
    else:
        checks["no_fixed_subnets_when_cidr_empty"] = not subnets
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        raise UpgradeError("compose render check failed: %s" % ", ".join(sorted(failed)))
    return {
        "volumes": sorted({
            (v or {}).get("name") for v in volumes.values()
            if isinstance(v, dict) and (v.get("name") or "").startswith(project + "_")
        }),
    }


def validate_project_resources(project):
    """The database volume of a project must carry that project's label (if it exists)."""
    volume = docker_volume_inspect(project + "_postgres19-data")
    if volume is not None and (volume.get("Labels") or {}).get("com.docker.compose.project") != project:
        raise UpgradeError("volume %s_postgres19-data has no matching project label" % project)


# ---------- backup file permissions, separation, HMAC ----------


def paths_conflict(key_path, backup_paths, backup_dir):
    key_real = Path(os.path.realpath(str(key_path)))
    key_dir = key_real.parent
    dirs = [Path(os.path.realpath(str(backup_dir)))] if backup_dir else []
    dirs.extend(Path(os.path.realpath(str(p))).parent for p in backup_paths if p)
    for bdir in dirs:
        if key_dir == bdir or is_relative_to(key_dir, bdir) or is_relative_to(bdir, key_dir):
            return True
    for bp in backup_paths:
        if bp and Path(os.path.realpath(str(bp))) == key_real:
            return True
    return False


def check_backup_separation(key_files, backup_dir, backup_files):
    if any(paths_conflict(key_file, backup_files, backup_dir) for key_file in key_files):
        raise UpgradeError("passphrase/HMAC key and backup files must not share a directory or be nested together")
    if len({os.path.realpath(str(key_file)) for key_file in key_files}) != len(key_files):
        raise UpgradeError("passphrase and HMAC key must be separate files")


def check_backup_dirs(cfg):
    check_private_dir(cfg["backup_dir"], "backup directory")
    check_private_dir(cfg["key_dir"], "key directory")


def manifest_core(manifest):
    return {k: v for k, v in manifest.items() if k != "hmac_sha256"}


def compute_manifest_hmac(key_bytes, manifest):
    return hmac.new(key_bytes, canonical_json(manifest_core(manifest)).encode("utf-8"), hashlib.sha256).hexdigest()


def read_key_material(path, label):
    check_private_file(path, label, 0o600)
    data = Path(path).read_bytes()
    if data.endswith(b"\n"):
        data = data[:-1]
    if not data:
        raise UpgradeError("%s is empty" % label)
    return data


def verify_manifest_hmac(manifest, key_file):
    key_bytes = read_key_material(key_file, "HMAC key file")
    if not isinstance(manifest.get("hmac_sha256"), str) or not HEX64_RE.fullmatch(manifest["hmac_sha256"]):
        raise UpgradeError("backup manifest is missing a valid HMAC-SHA256 value")
    expected = compute_manifest_hmac(key_bytes, manifest)
    if not hmac.compare_digest(expected, manifest["hmac_sha256"]):
        raise UpgradeError("backup manifest HMAC-SHA256 verification failed")
    return manifest["hmac_sha256"]


@contextlib.contextmanager
def decrypted_backup(enc_path, pass_file, plain_sha256, tmp_dir, timeout=600):
    """Yield the checked plaintext archive; it is always removed afterwards."""
    ensure_private_dir(tmp_dir, "temporary directory")
    fd, temp_path = mkstemp_private(tmp_dir, "plain-")
    os.close(fd)
    try:
        result = run_cmd([
            "openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
            "-md", "sha256", "-in", str(enc_path), "-out", str(temp_path),
            "-pass", "file:" + str(pass_file),
        ], timeout=timeout)
        if result.rc != 0:
            raise UpgradeError("backup decryption failed (wrong passphrase or corrupted ciphertext)")
        if sha256_file(temp_path) != plain_sha256:
            raise UpgradeError("decrypted backup SHA-256 mismatch; refusing to continue")
        check_archive_header(temp_path)
        yield temp_path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)


def check_archive_header(path):
    with open(path, "rb") as handle:
        if handle.read(5) != b"PGDMP":
            raise UpgradeError("backup is not a PostgreSQL custom archive")


MANIFEST_FIELDS = ("project", "operation_id", "created_at", "old_gateway_stopped_at",
                   "old_gateway_container_id", "old_gateway_started_at", "db_system_id",
                   "table_counts", "table_hashes", "snapshot_sha256", "plain_sha256",
                   "enc_sha256", "hmac_sha256")


def verify_backup_set(enc, sha_path, manifest_path, pass_file, hmac_key, project, tmp_dir):
    """Check permissions, ownership by project, HMAC, hashes and an actual decryption."""
    for label, path in (("encrypted backup", enc), ("backup SHA-256 file", sha_path),
                        ("backup manifest", manifest_path), ("passphrase file", pass_file),
                        ("HMAC key file", hmac_key)):
        if not os.path.isabs(str(path)):
            raise UpgradeError("%s path must be absolute" % label)
        check_private_file(path, label, 0o600)
        check_private_dir(Path(path).parent, label + " directory")
    check_backup_separation([pass_file, hmac_key], None, [enc, sha_path, manifest_path])
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise UpgradeError("backup manifest is unreadable or truncated")
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise UpgradeError("unsupported backup manifest schema")
    missing = [field for field in MANIFEST_FIELDS if field not in manifest]
    if missing:
        raise UpgradeError("backup manifest is missing fields: %s" % ", ".join(missing))
    if manifest["project"] != project:
        raise UpgradeError("backup manifest belongs to project %r, not %r" % (manifest["project"], project))
    verify_manifest_hmac(manifest, hmac_key)
    try:
        in_order = parse_iso(manifest["created_at"]) > parse_iso(manifest["old_gateway_stopped_at"])
    except ValueError:
        raise UpgradeError("backup manifest timestamps are invalid")
    if not in_order:
        raise UpgradeError("backup was not created after the old gateway was stopped; take a new backup")
    if Path(sha_path).read_text(encoding="utf-8").strip() != manifest["plain_sha256"]:
        raise UpgradeError("backup SHA-256 file does not match the manifest")
    if sha256_file(enc) != manifest["enc_sha256"]:
        raise UpgradeError("encrypted backup SHA-256 does not match the manifest")
    with decrypted_backup(enc, pass_file, manifest["plain_sha256"], tmp_dir):
        pass
    return manifest


def validate_backup_files(cfg, state, project, tmp_dir, require_verified=True):
    backup = state.get("backup") or {}
    paths = [backup.get(name) for name in ("enc", "sha256", "manifest")]
    if not all(isinstance(p, str) and p for p in paths):
        raise UpgradeError("backup paths are missing from state; run backup first")
    if require_verified and backup.get("verified") is not True:
        raise UpgradeError("backup is not marked verified; run backup first")
    check_backup_dirs(cfg)
    manifest = verify_backup_set(*paths, cfg["passphrase_file"], cfg["hmac_key_file"], project, tmp_dir)
    if manifest["operation_id"] != state.get("operation_id"):
        raise UpgradeError("backup manifest operation id does not match the current operation")
    for field in MANIFEST_FIELDS:
        if backup.get(field) != manifest[field]:
            raise UpgradeError("backup manifest field %s does not match recorded state" % field)
    load_snapshot_file(backup.get("snapshot_path") or "", manifest["snapshot_sha256"])
    return manifest


def validate_explicit_fresh_backup(cfg, args, current_project, state, tmp_dir):
    given = {"backup-enc": args.backup_enc, "backup-sha-file": args.backup_sha_file,
             "manifest": args.manifest, "backup-pass-file": args.backup_pass_file}
    for option, value in given.items():
        if not value or not os.path.isabs(value):
            raise UpgradeError("cleanup requires an absolute --%s path for the fresh verified backup" % option)
    hmac_key = os.path.abspath(os.path.expanduser(args.hmac_key_file or cfg["hmac_key_file"]))
    manifest = verify_backup_set(*given.values(), hmac_key, current_project, tmp_dir)
    if parse_iso(state["backup"]["created_at"]) >= parse_iso(manifest["created_at"]):
        raise UpgradeError("cleanup requires a fresh backup newer than the pre-upgrade backup")
    if manifest["db_system_id"] != db_system_id(current_project):
        raise UpgradeError("the fresh backup was not taken from the current database")
    return manifest


# ---------- database helpers ----------


def require_postgres(project):
    cached = _PG_CACHE.get(project)
    if cached is not None:
        return cached
    ctr = find_service_container(project, "postgres")
    if ctr is None:
        raise UpgradeError("postgres container not found for project %s" % project)
    if container_project(ctr) != project:
        raise UpgradeError("postgres container does not belong to project %s" % project)
    if not (ctr.get("State") or {}).get("Running"):
        raise UpgradeError("postgres container is not running for project %s" % project)
    _PG_CACHE[project] = ctr
    return ctr


def psql_query(project, sql, timeout=120):
    pg = require_postgres(project)
    result = run_cmd([
        "docker", "exec", pg["Id"], "psql", "-X", "-At", "-v", "ON_ERROR_STOP=1",
        "-h", "/var/run/postgresql", "-p", "5432", "-U", "postgres", "-d", "litellm", "-c", sql,
    ], timeout=timeout)
    if result.rc != 0:
        raise UpgradeError("database query failed for project %s" % project)
    return result.out


def query_lines(project, sql, timeout=120):
    return [line for line in psql_query(project, sql, timeout=timeout).split("\n") if line]


def psql_script(project, script, timeout=180):
    pg = require_postgres(project)
    result = run_cmd([
        "docker", "exec", "-i", pg["Id"], "psql", "-X", "-At", "-v", "ON_ERROR_STOP=1",
        "-h", "/var/run/postgresql", "-p", "5432", "-U", "postgres", "-d", "litellm", "-f", "-",
    ], input_bytes=script.encode("utf-8"), timeout=timeout)
    if result.rc != 0:
        raise UpgradeError("database script failed for project %s" % project)
    return result.out


def get_schema_columns(project):
    cached = _SCHEMA_CACHE.get(project)
    if cached is not None:
        return cached
    lines = query_lines(project, "SELECT table_name || '|' || column_name FROM information_schema.columns "
                                 "WHERE table_schema='public' ORDER BY table_name, ordinal_position")
    columns = {}
    for line in lines:
        table, sep, column = line.partition("|")
        if sep:
            columns.setdefault(table, []).append(column)
    _SCHEMA_CACHE[project] = columns
    return columns


def db_system_id(project):
    lines = query_lines(project, "SELECT system_identifier FROM pg_control_system()")
    if not lines:
        raise UpgradeError("could not read database system identifier")
    return lines[0].strip()


def public_tables(project):
    return set(get_schema_columns(project))


def compute_table_snapshot(project):
    """Row counts of every table, plus content hashes of the access-control tables."""
    tables = sorted(get_schema_columns(project))
    script = []
    for table in tables:
        quoted = '"%s"' % table.replace('"', '""')
        script.append("SELECT '__TABLE__%s';" % table.replace("'", "''"))
        script.append("SELECT count(*) FROM %s;" % quoted if table not in KEY_TABLES
                      else "SELECT row_to_json(t)::text FROM %s t;" % quoted)
    counts, hashes, rows = {}, {}, {}
    current = None
    for line in psql_script(project, "\n".join(script) + "\n").split("\n"):
        if line.startswith("__TABLE__"):
            current = line[len("__TABLE__"):]
            rows[current] = []
        elif current is not None and line:
            rows[current].append(line)
    for table in tables:
        if table in KEY_TABLES:
            counts[table] = len(rows[table])
            hashes[table] = sha256_bytes("\n".join(sorted(rows[table])).encode("utf-8"))
        else:
            counts[table] = int(rows[table][0])
    return {"tables": tables, "table_counts": counts, "table_hashes": hashes}


def is_empty(value):
    return value is None or value is False or value in (0, "", [], {})


def export_snapshot(cfg, project, path):
    """Export access-control rows. Values that may hold secrets are stored only as keyed digests."""
    key = read_key_material(cfg["hmac_key_file"], "HMAC key file")
    columns_map = get_schema_columns(project)
    entities = {}
    for entity, (table, pk) in ENTITY_TABLES.items():
        if table not in columns_map:
            entities[entity] = {"present": False, "rows": {}}
            continue
        selected = [c for c in columns_map[table] if c not in VOLATILE_COLUMNS]
        rows = {}
        for line in query_lines(project, 'SELECT row_to_json(t)::text FROM (SELECT %s FROM "%s") t' % (
                ", ".join('"%s"' % c.replace('"', '""') for c in selected), table)):
            row = json.loads(line)
            ident = "/".join(str(row[c]) for c in pk)
            if ident in rows:
                raise UpgradeError("duplicate entity id in %s" % entity)
            for field, value in row.items():
                if field not in PLAIN_FIELDS and not is_empty(value):
                    row[field] = "hidden:" + hmac.new(key, canonical_json(value).encode("utf-8"),
                                                      hashlib.sha256).hexdigest()[:24]
            rows[ident] = row
        entities[entity] = {"present": True, "rows": rows}
    ensure_private_dir(Path(path).parent, "snapshot directory")
    atomic_write_json(path, {"entities": entities})
    return sha256_file(path)


def load_snapshot_file(path, expected_sha=None):
    check_private_file(path, "snapshot file", 0o600)
    if expected_sha is not None and sha256_file(path) != expected_sha:
        raise UpgradeError("snapshot file SHA-256 mismatch: %s" % path)
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise UpgradeError("snapshot file is unreadable or invalid JSON")


def parse_timestamp_value(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("timestamp is not a string")
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def display_value(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def entity_display(entity, row):
    for field in ("key_alias", "team_alias", "project_alias", "organization_alias", "alias",
                  "user_email", "user_alias", "agent_name", "user_id"):
        if row.get(field):
            return str(row[field])
    return ""


def diff_fields(left, right):
    """Fields that differ; a column added by the migration counts only when it holds a value."""
    diffs = []
    for field in sorted(set(left) | set(right)):
        lv, rv = left.get(field), right.get(field)
        if (field not in left and is_empty(rv)) or (field not in right and is_empty(lv)):
            continue
        if canonical_json(lv) != canonical_json(rv):
            diffs.append((field, lv, rv))
    return diffs


def restrict_field(entity):
    """The switch that disables an entity in the old version, and its disabled value."""
    return {"keys": ("blocked", True), "teams": ("blocked", True), "end_users": ("blocked", True),
            "projects": ("blocked", True), "agents": ("enabled", False)}.get(entity)


def is_restricted(entity, row):
    field, value = restrict_field(entity)
    return field in row and row[field] is value


def expiry_tightened(restored, migrated):
    r_exp = parse_timestamp_value(restored.get("expires"))
    m_exp = parse_timestamp_value(migrated.get("expires"))
    return m_exp is not None and (r_exp is None or m_exp < r_exp)


def compare_snapshots(restored_snapshot, migrated_snapshot):
    """Sort differences into restrictions to replay, items to confirm, and harmless loosening."""
    replays, pending, safe_looser = [], [], []
    for entity in ENTITY_TABLES:
        restored = (restored_snapshot.get("entities") or {}).get(entity) or {}
        migrated = (migrated_snapshot.get("entities") or {}).get(entity) or {}
        r_rows, m_rows = restored.get("rows") or {}, migrated.get("rows") or {}
        for ident in sorted(set(r_rows) | set(m_rows)):
            r_row, m_row = r_rows.get(ident), m_rows.get(ident)
            item = {"entity": entity, "id": ident, "display": entity_display(entity, r_row or m_row or {})}
            if r_row is None:
                pending.append(dict(item, kind="new_entity_lost",
                                    reason="created after backup; it will disappear after rollback"))
                continue
            switch = restrict_field(entity)
            can_replay = switch is not None and switch[0] in r_row
            restricted = can_replay and is_restricted(entity, r_row)
            if m_row is None:
                if restricted:
                    safe_looser.append(dict(item, field=switch[0], note="deleted after backup; stays disabled"))
                elif can_replay:
                    replays.append(dict(item, reason="deleted_after_backup"))
                else:
                    pending.append(dict(item, kind="removed_during_upgrade",
                                        reason="present in backup but missing after upgrade; rollback would restore it"))
                continue
            remaining = []
            for field, lv, rv in diff_fields(r_row, m_row):
                reason = None
                if can_replay and field == switch[0]:
                    if is_restricted(entity, m_row):
                        reason = "agent_disabled" if entity == "agents" else "blocked_after_backup"
                    else:
                        safe_looser.append(dict(item, field=field, note="rollback keeps the stricter state"))
                        continue
                elif entity == "keys" and field == "key_alias":
                    reason = "alias_changed"
                elif entity == "agents" and field == "kill_switch" and not is_empty(rv):
                    reason = "agent_kill_switch"
                elif entity == "keys" and field == "expires":
                    try:
                        tightened = expiry_tightened(r_row, m_row)
                    except ValueError:
                        remaining.append((field, lv, rv))
                        continue
                    if not tightened:
                        safe_looser.append(dict(item, field=field, note="rollback keeps the earlier expiry"))
                        continue
                    reason = "expires_tightened"
                if reason is None:
                    remaining.append((field, lv, rv))
                elif restricted:
                    safe_looser.append(dict(item, field=field, note="restored entry is already disabled"))
                else:
                    replays.append(dict(item, reason=reason))
            if remaining:
                pending.append(dict(item, kind="unknown_or_stricter_diff",
                                    reason="cannot be replayed automatically (%s)" % ", ".join(
                                        "%s: %s -> %s" % (f, display_value(lv), display_value(rv))
                                        for f, lv, rv in remaining)))
    # One replay per entity is enough: they all set the same switch.
    unique = {}
    for item in replays:
        unique.setdefault((item["entity"], item["id"]), item)
    return {"replays": list(unique.values()), "pending": pending, "safe_looser": safe_looser}


def sql_literal(value):
    text = str(value)
    if "\x00" in text:
        raise UpgradeError("refusing SQL value containing a NUL byte")
    return "'" + text.replace("'", "''") + "'"


def apply_replays(project, replays):
    """Disable restricted entities in one transaction; identifiers are data, aliases are never used."""
    by_entity = {}
    for item in replays:
        by_entity.setdefault(item["entity"], []).append(item["id"])
    script = ["BEGIN;"]
    for entity, ids in by_entity.items():
        if entity == "keys" and not all(HEX64_RE.fullmatch(i) for i in ids):
            raise UpgradeError("refusing invalid key token hash in rollback block list")
        table, pk = ENTITY_TABLES[entity]
        field, value = restrict_field(entity)
        script.append('UPDATE "%s" SET "%s" = %s WHERE "%s" IN (%s);' % (
            table, field, "true" if value else "false", pk[0], ", ".join(sql_literal(i) for i in ids)))
    psql_script(project, "\n".join(script + ["COMMIT;"]) + "\n")


def pending_hash(pending):
    return sha256_bytes(canonical_json(pending).encode("utf-8"))


def pending_token(operation_id, pending):
    digest = pending_hash(pending)
    return sha256_bytes(("%s:%s" % (operation_id, digest)).encode("utf-8"))[:32]


def check_no_db_clients(project, allow_gateway=False):
    allowed_ips = set()
    if allow_gateway:
        gw = find_service_container(project, "litellm")
        if gw is not None and (gw.get("State") or {}).get("Running"):
            allowed_ips = container_ip_addresses(gw)
    # Free-text columns come last, so a client cannot hide behind a separator in its name.
    sql = ("SELECT pid::text || '|' || coalesce(host(client_addr),'local') || '|' || "
           "coalesce(usename,'') || '|' || coalesce(application_name,'') FROM pg_stat_activity "
           "WHERE datname = current_database() AND backend_type = 'client backend' "
           "AND pid <> pg_backend_pid()")
    for line in query_lines(project, sql):
        pid, addr = line.split("|")[:2]
        if addr not in allowed_ips:
            raise UpgradeError("refusing: another database client is connected (pid=%s addr=%s)" % (pid, addr))


def check_live_tables_match_manifest(project, manifest):
    live_system = db_system_id(project)
    if live_system != manifest["db_system_id"]:
        raise UpgradeError("database system identifier changed since backup; take a new backup")
    snap = compute_table_snapshot(project)
    if snap["table_counts"] != manifest["table_counts"] or snap["table_hashes"] != manifest["table_hashes"]:
        raise UpgradeError("key table row counts or hashes changed since backup; run backup again before upgrading")
    return snap


def verify_gateway_http(port, env_file):
    base = "http://127.0.0.1:%s" % port
    status, body = http_status(base + "/health/readiness")
    if status != 200:
        raise UpgradeError("gateway readiness check failed (HTTP %s)" % status)
    with contextlib.suppress(ValueError):
        payload = json.loads(body)
        if isinstance(payload, dict) and payload.get("db", "connected") not in ("connected", "healthy"):
            raise UpgradeError("gateway reports database is not connected")
    master = read_env_file(env_file)["LITELLM_MASTER_KEY"]
    status, _ = http_status(base + "/key/list", headers={"Authorization": "Bearer " + master})
    if status != 200:
        raise UpgradeError("gateway admin authentication check failed (HTTP %s)" % status)


def verify_gateway_container(project, image, port):
    gw = find_service_container(project, "litellm")
    if gw is None or not (gw.get("State") or {}).get("Running"):
        raise UpgradeError("gateway container is not running for project %s" % project)
    if gw.get("Image") != docker_image_id(image):
        raise UpgradeError("gateway container is not running the expected pinned image")
    if container_env(gw).get("DISABLE_SCHEMA_UPDATE") != "true":
        raise UpgradeError("gateway container DISABLE_SCHEMA_UPDATE is not true")
    if container_env(gw).get("LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS") != "true":
        raise UpgradeError("gateway container LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS is not true")
    if loopback_port(gw) != str(port):
        raise UpgradeError("gateway is not published on 127.0.0.1:%s" % port)
    return gw


def project_mount_volume(ctr, expected):
    mounts = container_volume_mounts(ctr)
    if expected not in mounts:
        raise UpgradeError("container is not mounting expected volume %s" % expected)
    return mounts


def available_loopback_port(avoid):
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in (4000, avoid):
            return port


# ---------- project state and backup gate helpers ----------


def precheck_path_location(path, label):
    p = Path(os.path.abspath(os.path.expanduser(str(path))))
    no_symlink_components(p, label)
    if is_relative_to(os.path.realpath(str(p)), REPO_ROOT):
        raise UpgradeError("%s must be outside the repository: %s" % (label, p))
    return p


def get_commit():
    result = run_cmd(["git", "-C", str(ROOT), "rev-parse", "HEAD"], timeout=10)
    return result.out.strip() if result.rc == 0 else "unknown"


def record_step(state, step, started, rc, result, note=""):
    state.setdefault("steps", []).append({
        "step": step,
        "operation_id": state.get("operation_id"),
        "attempt_id": state.get("attempt_id"),
        "started_at": started,
        "finished_at": iso_now(),
        "rc": rc,
        "result": result,
        "note": note,
    })


def validate_postgres_volume(project):
    pg = require_postgres(project)
    wanted = project + "_postgres19-data"
    project_mount_volume(pg, wanted)
    volume = docker_volume_inspect(wanted)
    if volume is None:
        raise UpgradeError("expected postgres volume %s is missing" % wanted)
    labels = volume.get("Labels") or {}
    if labels.get("com.docker.compose.project") != project:
        raise UpgradeError("postgres volume %s does not carry project label %s" % (wanted, project))
    return pg


def ensure_postgres_running(cfg, project, image, port, cidr):
    ctr = find_service_container(project, "postgres")
    if ctr is not None and (ctr.get("State") or {}).get("Running"):
        return validate_postgres_volume(project)
    result = stack_cmd(cfg, project, image,
                       ["up", "-d", "--wait", "--no-deps", "postgres"], port=port, cidr=cidr, timeout=TIMEOUT_DEFAULT)
    if result.rc != 0:
        raise UpgradeError("failed to start postgres for project %s: %s" % (project, (result.err or "").strip()[-200:]))
    return validate_postgres_volume(project)


def ensure_redis_running(cfg, project, image, port, cidr):
    ctr = find_service_container(project, "redis")
    if ctr is not None and (ctr.get("State") or {}).get("Running"):
        return ctr
    result = stack_cmd(cfg, project, image,
                       ["up", "-d", "--wait", "--no-deps", "redis"], port=port, cidr=cidr, timeout=TIMEOUT_DEFAULT)
    if result.rc != 0:
        raise UpgradeError("failed to start redis for project %s: %s" % (project, (result.err or "").strip()[-200:]))
    ctr = find_service_container(project, "redis")
    if ctr is None or not (ctr.get("State") or {}).get("Running"):
        raise UpgradeError("redis did not start for project %s" % project)
    return ctr


def verify_old_gateway_stopped(state, project):
    backup = state.get("backup") or {}
    cid, started = backup.get("old_gateway_container_id"), backup.get("old_gateway_started_at")
    if not cid or not isinstance(started, str):
        raise UpgradeError("old gateway identity is missing from state; take a new backup")
    ctr = find_service_container(project, "litellm")
    if ctr is None or ctr.get("Id") != cid:
        raise UpgradeError("old gateway container changed or disappeared since backup; take a new backup")
    cstate = ctr.get("State") or {}
    if cstate.get("Running"):
        raise UpgradeError("old gateway is running again; the backup window is invalid, take a new backup")
    if cstate.get("StartedAt") != started:
        raise UpgradeError("old gateway container was restarted since backup (StartedAt changed); take a new backup")


def verify_backup_gate_upgrade(cfg, state, project, tmp_dir):
    # Nothing is started or changed until the backup itself has been checked.
    manifest = validate_backup_files(cfg, state, project, tmp_dir)
    verify_old_gateway_stopped(state, project)
    ensure_postgres_running(cfg, project, OLD_IMAGE, cfg["port"], cfg["upgrade_cidr"])
    check_no_db_clients(project)
    check_live_tables_match_manifest(project, manifest)
    return manifest


def warn_if_old_gateway_restarted(state, project):
    """After a migration the backup is the only way back, so a restart is reported, not refused."""
    if (state.get("migration") or {}).get("new_gateway_attempted"):
        return
    try:
        verify_old_gateway_stopped(state, project)
    except UpgradeError as error:
        print("warning: %s; anything written after the backup will not be restored" %
              str(error).split(";")[0], file=sys.stderr)


def ensure_key_files(cfg):
    ensure_private_dir(cfg["backup_dir"], "backup directory")
    ensure_private_dir(cfg["key_dir"], "key directory")
    for path, label in ((cfg["passphrase_file"], "passphrase file"), (cfg["hmac_key_file"], "HMAC key file")):
        if os.path.lexists(path):
            read_key_material(path, label)
        else:
            create_new_private_file(path, secrets.token_hex(32) + "\n")


def create_new_private_file(path, data):
    path = Path(path)
    if path.exists() or path.is_symlink():
        raise UpgradeError("refusing to overwrite existing file: %s" % path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data if isinstance(data, bytes) else data.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


def cli_base(args, project, cfg):
    parts = ["llmops/routing/litellm/upgrade.sh", "--project", project, "--state-dir", cfg["state_dir"]]
    # After backup the remaining options are read from the state file.
    for option, value in (("--env-file", args.env_file and cfg["env_file"]),
                          ("--backup-dir", args.backup_dir and cfg["backup_dir"]),
                          ("--key-dir", args.key_dir and cfg["key_dir"]),
                          ("--upgrade-cidr", args.upgrade_cidr and cfg["upgrade_cidr"]),
                          ("--rollback-cidr", args.rollback_cidr and cfg["rollback_cidr"]),
                          ("--model-volume", args.model_volume and cfg["model_volume"]),
                          ("--rollback-port", args.rollback_port)):
        if value:
            parts += [option, str(value)]
    return shlex.join(parts)


# ---------- check ----------


@contextlib.contextmanager
def open_operation(args, require_model_volume=True):
    """Load the recorded state, check the environment and hold the lock for one command."""
    cfg, _ = load_config_from_state(args)
    check_docker()
    validate_images()
    validate_config(cfg, args.project, require_model_volume)
    state_dir = Path(cfg["state_dir"])
    lock_fd = acquire_lock(state_dir)
    try:
        report_residue(cleanup_residue(state_dir))
        # Read again under the lock: another command may just have finished.
        state = load_state(state_dir, args.project)
        yield cfg, state, state_dir, ensure_private_dir(state_dir / "tmp", "temporary directory")
    finally:
        release_lock(lock_fd)


def check_renders(cfg, project):
    render_project(cfg, project, NEW_IMAGE, cfg["port"], cfg["upgrade_cidr"])
    render_project(cfg, project + "-rollback-check", OLD_IMAGE, cfg["rollback_port"], cfg["rollback_cidr"])


def cmd_check(args):
    project = args.project
    state_dir = precheck_path_location(state_dir_path(args), "state directory")
    state = None
    if state_dir.exists():
        check_private_dir(state_dir, "state directory")
        if os.path.lexists(state_dir / "state.json"):
            state = load_state(state_dir, project)
        release_lock(acquire_lock(state_dir, readonly=True))
    cfg = recorded_config(args, state, state_dir) if state else default_config(args)
    check_docker()
    validate_images()
    validate_config(cfg, project)
    if cfg.get("rollback_port") is None:
        cfg["rollback_port"] = available_loopback_port(cfg["port"])
    validate_project_resources(project)
    if state is None and find_service_container(project, "litellm") is None:
        raise UpgradeError("no gateway found for project %s; deploy the old stack first" % project)
    check_renders(cfg, project)
    if state is not None:
        next_cmd = next_step_hint(args, project, cfg, state)
        lines = ["check: ok (project=%s phase=%s)" % (project, state["phase"])]
    else:
        next_cmd = cli_base(args, project, cfg) + " backup"
        lines = ["check: ok (project=%s, read-only; no state was created)" % project]
    lines.append("next: %s" % next_cmd)
    emit(args, {"ok": True, "command": "check", "project": project,
                "phase": state["phase"] if state else None, "next": next_cmd}, lines)
    return 0


def next_step_hint(args, project, cfg, state):
    phase = state.get("phase")
    base = cli_base(args, project, cfg)
    if phase in ("backup_complete",):
        return base + " upgrade"
    if phase in ("upgrade_complete", "verify_interrupted"):
        return base + " verify"
    if phase == "rollback_abandoned":
        return base + " backup"
    if phase == "rollback_complete" or str(phase).startswith("cleanup_"):
        return ("no action needed" if phase == "cleanup_complete" else
                base + " cleanup (needs a fresh verified backup of the current project)")
    return base + " rollback"


# ---------- backup ----------


def stop_old_gateway_for_backup(project):
    """Stop the old gateway and return the identity that must stay unchanged until migration."""
    gateway = find_service_container(project, "litellm")
    if gateway is None:
        raise UpgradeError("old gateway container not found for project %s; deploy the old stack first" % project)
    if gateway.get("Image") != docker_image_id(OLD_IMAGE):
        raise UpgradeError("current gateway is not running the pinned old image; refusing to back up")
    started_at = (gateway.get("State") or {}).get("StartedAt")
    if not isinstance(started_at, str) or not started_at:
        raise UpgradeError("could not determine the old gateway start time")
    gateway = stop_container_verified(gateway, project)
    if (gateway.get("State") or {}).get("StartedAt") != started_at:
        raise UpgradeError("old gateway start time changed while stopping it")
    return {"old_gateway_stopped_at": iso_now(), "old_gateway_container_id": gateway["Id"],
            "old_gateway_started_at": started_at}


def dump_and_encrypt(cfg, project, tmp_dir, enc_path):
    """Write the encrypted dump to its final name and return the plaintext SHA-256."""
    fd, dump_path = mkstemp_private(tmp_dir, "plain-dump-")
    os.close(fd)
    fd, enc_part = mkstemp_private(tmp_dir, "part-enc-")
    os.close(fd)
    try:
        pg = require_postgres(project)
        dump = run_cmd(["docker", "exec", "-i", pg["Id"], "pg_dump", "-h", "/var/run/postgresql",
                        "-p", "5432", "-U", "postgres", "-d", "litellm", "-Fc"],
                       stdout_path=dump_path, timeout=600)
        if dump.rc != 0:
            raise UpgradeError("database dump failed")
        check_archive_header(dump_path)
        if run_cmd(["docker", "exec", "-i", pg["Id"], "pg_restore", "--list"],
                   stdin_path=dump_path, timeout=120).rc != 0:
            raise UpgradeError("database dump archive catalog verification failed")
        plain_sha = sha256_file(dump_path)
        encrypted = run_cmd([
            "openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt",
            "-md", "sha256", "-in", str(dump_path), "-out", str(enc_part),
            "-pass", "file:" + cfg["passphrase_file"],
        ], timeout=600)
        if encrypted.rc != 0:
            raise UpgradeError("backup encryption failed")
        publish_new_file(enc_part, enc_path)
        return plain_sha
    finally:
        for path in (dump_path, enc_part):
            with contextlib.suppress(OSError):
                os.unlink(path)


def cmd_backup(args):
    project = args.project
    cfg = default_config(args)
    check_docker()
    validate_images()
    validate_config(cfg, project)
    if cfg.get("rollback_port") is None:
        cfg["rollback_port"] = available_loopback_port(cfg["port"])
    for key in ("state_dir", "backup_dir", "key_dir", "env_file", "passphrase_file", "hmac_key_file"):
        precheck_path_location(cfg[key], key.replace("_", " "))
    check_backup_separation([cfg["passphrase_file"], cfg["hmac_key_file"]], cfg["backup_dir"], [])
    validate_project_resources(project)
    check_renders(cfg, project)
    state_dir = ensure_private_dir(cfg["state_dir"], "state directory")
    lines = []
    started = iso_now()
    gateway = None
    lock_fd = acquire_lock(state_dir)
    try:
        report_residue(cleanup_residue(state_dir))
        previous = {}
        if os.path.lexists(state_dir / "state.json"):
            previous = load_state(state_dir, project)
            if previous["phase"] != "backup_complete" and not (previous.get("rollback") or {}).get("abandoned"):
                raise UpgradeError("state phase %s does not allow a new backup on this project; use rollback/cleanup or a new project" % previous["phase"])
        ensure_key_files(cfg)
        snapshots_dir = ensure_private_dir(state_dir / "snapshots", "snapshot directory")
        tmp_dir = ensure_private_dir(state_dir / "tmp", "temporary directory")
        ensure_private_dir(state_dir / "logs", "logs directory")
        gateway = stop_old_gateway_for_backup(project)
        ensure_postgres_running(cfg, project, OLD_IMAGE, cfg["port"], cfg["upgrade_cidr"])
        check_no_db_clients(project)
        operation_id = "op-" + now_utc().strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        prefix = Path(cfg["backup_dir"]) / ("litellm-upgrade-" + operation_id)
        paths = {"enc": "%s.dump.enc" % prefix, "sha256": "%s.sha256" % prefix,
                 "manifest": "%s.manifest.json" % prefix,
                 "snapshot_path": str(snapshots_dir / ("backup-%s.json" % operation_id))}
        snapshot_sha = export_snapshot(cfg, project, paths["snapshot_path"])
        tables = compute_table_snapshot(project)
        plain_sha = dump_and_encrypt(cfg, project, tmp_dir, paths["enc"])
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "tool_version": TOOL_VERSION,
            "git_commit": get_commit(),
            "project": project,
            "operation_id": operation_id,
            "created_at": iso_now(),
            **gateway,
            "old_gateway_image": OLD_IMAGE,
            "db_system_id": db_system_id(project),
            "database": "litellm",
            "public_tables": tables["tables"],
            "table_counts": tables["table_counts"],
            "table_hashes": tables["table_hashes"],
            "snapshot_sha256": snapshot_sha,
            "plain_sha256": plain_sha,
            "enc_sha256": sha256_file(paths["enc"]),
            "cipher": "aes-256-cbc-pbkdf2-sha256-200000",
        }
        manifest["hmac_sha256"] = compute_manifest_hmac(read_key_material(cfg["hmac_key_file"], "HMAC key file"), manifest)
        create_new_private_file(paths["sha256"], plain_sha + "\n")
        create_new_private_file(paths["manifest"], json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
        state = {
            "schema_version": SCHEMA_VERSION,
            "tool_version": TOOL_VERSION,
            "project": project,
            "operation_id": operation_id,
            "created_at": manifest["created_at"],
            "phase": "backup_complete",
            "last_completed": "backup",
            "attempt_id": None,
            "config": cfg,
            "steps": [],
            "history": (previous.get("history") or []) + (previous.get("steps") or []),
            "backup": {**{field: manifest[field] for field in MANIFEST_FIELDS}, **paths, "verified": False},
            "migration": {},
            "verify": {},
            "rollback": {},
            "cleanup": {},
        }
        # Same checks as before a migration, including a real decryption of the published file.
        validate_backup_files(cfg, state, project, tmp_dir, require_verified=False)
        state["backup"]["verified"] = True
        record_step(state, "backup", started, 0, "ok", note="verified encrypted backup and HMAC-SHA256 manifest")
        save_state(state_dir, state)
    except (UpgradeError, subprocess.TimeoutExpired, Terminated):
        if gateway is not None:
            print("note: the old gateway is stopped and the database is unchanged; rerun backup, "
                  "or start the gateway again with llmops/stack.sh", file=sys.stderr)
        raise
    finally:
        release_lock(lock_fd)
    next_cmd = next_step_hint(args, project, cfg, state)
    lines = ["backup: ok (project=%s operation=%s)" % (project, operation_id), "next: %s" % next_cmd]
    emit(args, {"ok": True, "command": "backup", "project": project, "operation_id": operation_id,
                "phase": "backup_complete", "next": next_cmd}, lines)
    return 0


def publish_new_file(source, destination):
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise UpgradeError("refusing to overwrite existing file: %s" % destination)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(destination, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(destination)
        raise


def find_migration_container(state, project):
    name = (state.get("migration") or {}).get("container_name")
    for ctr in project_containers(project, service="litellm-migrate"):
        if name and container_name(ctr) == name:
            return ctr
    return None


def stop_project_migration_containers(state, project):
    """Stop every migration container that carries this project's label."""
    for ctr in project_containers(project, service="litellm-migrate"):
        if (ctr.get("State") or {}).get("Running"):
            ctr = kill_container_verified(ctr, project)
            if (ctr.get("State") or {}).get("Running"):
                raise UpgradeError("migration container is still running: %s" % container_name(ctr))


def check_migration_record(state, project):
    """Accept only the successful record of the current attempt, project and container."""
    attempt = state.get("attempt_id")
    mig = state.get("migration") or {}
    if not attempt or mig.get("attempt_id") != attempt:
        raise UpgradeError("migration attempt does not match the current state attempt; refusing stale success record")
    if mig.get("project") != project or mig.get("operation_id") != state.get("operation_id"):
        raise UpgradeError("migration record belongs to another project or operation; refusing stale success record")
    check_private_file(mig.get("rc_file") or "", "migration rc file")
    check_private_file(mig.get("log") or "", "migration log")
    if mig.get("rc") != 0 or Path(mig["rc_file"]).read_text(encoding="utf-8").strip() != "0":
        raise UpgradeError("the recorded migration exit code is not 0")
    ctr = find_migration_container(state, project)
    if ctr is None or ctr.get("Id") != mig.get("container_id"):
        raise UpgradeError("recorded migration container is missing or different; refusing stale success record")
    if (ctr.get("State") or {}).get("Running"):
        raise UpgradeError("migration container is still running; refusing to verify")
    return attempt


# ---------- upgrade ----------


def run_migration(cfg, state, state_dir, container_name):
    """Run the migration container; return (exit code, signal name). No container is left running."""
    project = state["project"]
    log_path = state["migration"]["log"]
    env = stack_env(cfg, project, NEW_IMAGE, cfg["port"], cfg["upgrade_cidr"])
    rc, signame = 1, None
    try:
        rc = run_cmd(["/bin/sh", str(STACK), "opc", "run", "--name", container_name, "litellm-migrate"],
                     env=env, stdout_path=log_path, merge_stderr=True).rc
    except Terminated as term:
        rc, signame = signal_code(term.signum), signal.Signals(term.signum).name
    ctr = find_migration_container(state, project)
    if rc != 0:
        stop_project_migration_containers(state, project)
        # The engine may still finish a create request that was already accepted.
        time.sleep(1)
        stop_project_migration_containers(state, project)
        ctr = ctr or find_migration_container(state, project)
    state["migration"]["container_id"] = ctr.get("Id") if ctr else None
    scrub_file(log_path)
    return rc, signame


def cmd_upgrade(args):
    project = args.project
    lines = []
    started = iso_now()
    with open_operation(args) as (cfg, state, state_dir, tmp_dir):
        if state["phase"] != "backup_complete" or (state.get("migration") or {}).get("started"):
            raise UpgradeError("upgrade requires phase backup_complete, got %r; next: %s" % (
                state["phase"], next_step_hint(args, project, cfg, state)))
        verify_backup_gate_upgrade(cfg, state, project, tmp_dir)
        render_project(cfg, project, NEW_IMAGE, cfg["port"], cfg["upgrade_cidr"])
        validate_project_resources(project)
        attempt_id = "att-" + now_utc().strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        container_name = "litellm-migrate-upgrade-%s-%s" % (project, uuid.uuid4().hex[:8])
        logs_dir = ensure_private_dir(state_dir / "logs", "logs directory")
        state["attempt_id"] = attempt_id
        state["migration"] = migration = {
            "attempt_id": attempt_id,
            "operation_id": state["operation_id"],
            "project": project,
            "container_name": container_name,
            "container_id": None,
            "log": str(logs_dir / ("migration-%s.log" % attempt_id)),
            "rc_file": str(logs_dir / ("migration-%s.rc" % attempt_id)),
            "rc": None,
            "started": True,
            "started_at": iso_now(),
            "finished_at": None,
            "signal": None,
            "new_gateway_attempted": False,
        }
        state["phase"] = "migration_starting"
        record_step(state, "upgrade_migration_start", started, 0, "in_progress")
        # Written before the container exists: from here on, rollback always restores the backup.
        save_state(state_dir, state)

        def failed(phase, step, rc, error):
            state["phase"] = phase
            record_step(state, step, started, rc, "failed", note=error[:200])
            save_state(state_dir, state)
            emit(args, {"ok": False, "command": "upgrade", "project": project, "phase": phase, "rc": rc,
                        "error": error, "next": next_step_hint(args, project, cfg, state)}, lines)
            return rc

        rc, signame = run_migration(cfg, state, state_dir, container_name)
        create_new_private_file(migration["rc_file"], "%d\n" % rc)
        migration.update(rc=rc, signal=signame, finished_at=iso_now())
        if rc != 0:
            return failed("migration_interrupted" if signame else "migration_failed", "upgrade_migration", rc,
                          "migration %s; migration container stopped; log: %s" % (
                              "interrupted by " + signame if signame else "failed with exit code %d" % rc, migration["log"]))
        migration["new_gateway_attempted"] = True
        state["phase"] = "new_gateway_starting"
        record_step(state, "upgrade_migration", started, 0, "ok")
        save_state(state_dir, state)
        try:
            gw = start_gateway(cfg, project, NEW_IMAGE, cfg["port"], cfg["upgrade_cidr"])
        except (UpgradeError, subprocess.TimeoutExpired, Terminated) as error:
            note = stop_failed_gateway(project)
            if isinstance(error, Terminated):
                return failed("upgrade_interrupted", "upgrade_gateway_start", signal_code(error.signum),
                              "interrupted by signal during new gateway start; " + note)
            return failed("upgrade_failed", "upgrade_gateway_start", 1, "%s; %s" % (error, note))
        migration["new_gateway_container_id"] = gw.get("Id")
        state["phase"] = "upgrade_complete"
        state["last_completed"] = "upgrade"
        record_step(state, "upgrade_gateway_start", started, 0, "ok")
        save_state(state_dir, state)
        next_cmd = next_step_hint(args, project, cfg, state)
        lines += ["upgrade: ok (project=%s attempt=%s)" % (project, attempt_id), "next: %s" % next_cmd]
        emit(args, {"ok": True, "command": "upgrade", "project": project, "phase": "upgrade_complete",
                    "attempt_id": attempt_id, "next": next_cmd}, lines)
        return 0


# ---------- verify ----------


def cmd_verify(args):
    project = args.project
    lines = []
    started = iso_now()
    with open_operation(args) as (cfg, state, state_dir, _tmp_dir):
        if state["phase"] not in ("upgrade_complete", "verify_interrupted"):
            raise UpgradeError("verify requires phase upgrade_complete, got %r; run rollback if the upgrade failed" % state["phase"])
        attempt = check_migration_record(state, project)
        try:
            gw = verify_gateway_container(project, NEW_IMAGE, cfg["port"])
            verify_gateway_http(cfg["port"], cfg["env_file"])
            missing = {"LiteLLM_VerificationToken", "_prisma_migrations"} - public_tables(project)
            if missing:
                raise UpgradeError("required table missing after upgrade: %s" % ", ".join(sorted(missing)))
            path = state_dir / "snapshots" / ("verify-%s.json" % attempt)
            snapshot_sha = export_snapshot(cfg, project, path)
        except Terminated as term:
            state["phase"] = "verify_interrupted"
            record_step(state, "verify", started, signal_code(term.signum), "interrupted")
            save_state(state_dir, state)
            raise
        except UpgradeError as error:
            state["phase"] = "verify_failed"
            state["verify"] = {"attempt_id": attempt, "new_gateway_health": False,
                               "error": str(error), "failed_at": iso_now()}
            record_step(state, "verify", started, 1, "failed", note=str(error)[:200])
            save_state(state_dir, state)
            emit(args, {"ok": False, "command": "verify", "project": project, "phase": "verify_failed",
                        "error": str(error), "next": next_step_hint(args, project, cfg, state)}, lines)
            return 1
        state["verify"] = {
            "attempt_id": attempt,
            "new_gateway_health": True,
            "new_gateway_container_id": gw.get("Id"),
            "image_id": gw.get("Image"),
            "snapshot_path": str(path),
            "snapshot_sha256": snapshot_sha,
            "verified_at": iso_now(),
        }
        state["phase"] = "verified"
        state["last_completed"] = "verify"
        record_step(state, "verify", started, 0, "ok")
        save_state(state_dir, state)
        rollback_cmd = next_step_hint(args, project, cfg, state)
        lines += ["verify: ok (project=%s attempt=%s); the upgrade is complete" % (project, attempt),
                  "only if you need to go back: %s" % rollback_cmd]
        emit(args, {"ok": True, "command": "verify", "project": project, "phase": "verified",
                    "attempt_id": attempt, "rollback": rollback_cmd}, lines)
        return 0


def stop_if_running(project, service, timeout=30):
    ctr = find_service_container(project, service)
    if ctr is not None and (ctr.get("State") or {}).get("Running"):
        ctr = stop_container_verified(ctr, project, timeout=timeout)
    return ctr


def validate_restore_project_absent(project, rb):
    if not PRIVATE_PROJECT_RE.fullmatch(rb) or rb == project:
        raise UpgradeError("invalid rollback project name: %r" % rb)
    if docker_volume_inspect(rb + "_postgres19-data") is not None or list_project_container_ids(rb) or \
            list_project_volumes(rb) or list_project_networks(rb):
        raise UpgradeError("refusing: resources of project %s already exist" % rb)


def prepare_restore_target(cfg, rb):
    """Create or reuse the recorded rollback database. Safe to repeat after an interruption."""
    validate_project_resources(rb)
    result = stack_cmd(cfg, rb, OLD_IMAGE, ["up", "-d", "--wait", "--no-deps", "postgres"],
                       port=cfg["rollback_port"], cidr=cfg["rollback_cidr"])
    if result.rc != 0:
        raise UpgradeError("failed to start rollback postgres for %s: %s" % (rb, result.err.strip()[-200:]))
    validate_postgres_volume(rb)
    if public_tables(rb):
        return
    init = stack_cmd(cfg, rb, OLD_IMAGE, ["run", "--rm", "postgres-init"],
                     port=cfg["rollback_port"], cidr=cfg["rollback_cidr"])
    if init.rc != 0:
        raise UpgradeError("postgres-init failed for rollback project %s" % rb)
    roles = query_lines(rb, "SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname='litellm'")
    if roles != ["f|f|f"]:
        raise UpgradeError("rollback litellm role flags are not f|f|f")


def restore_backup_into(cfg, state, rb, manifest, tmp_dir):
    with decrypted_backup(state["backup"]["enc"], cfg["passphrase_file"], manifest["plain_sha256"], tmp_dir) as plain:
        result = run_cmd([
            "docker", "exec", "-i", require_postgres(rb)["Id"],
            "pg_restore", "-h", "/var/run/postgresql", "-p", "5432", "-U", "postgres",
            "--role=litellm", "--no-owner", "--no-privileges", "--exit-on-error",
            "--single-transaction", "-d", "litellm",
        ], stdin_path=plain, timeout=900)
    _SCHEMA_CACHE.clear()
    if result.rc != 0:
        raise UpgradeError("pg_restore failed with exit code %d" % result.rc)
    psql_query(rb, "ANALYZE")


def verify_restored_counts(rb, manifest):
    tables = sorted(public_tables(rb))
    if tables != sorted(manifest.get("public_tables") or []):
        raise UpgradeError("restored public table list does not match the backup manifest")
    snap = compute_table_snapshot(rb)
    if snap["table_counts"] != manifest["table_counts"] or snap["table_hashes"] != manifest["table_hashes"]:
        raise UpgradeError("restored key table counts or hashes do not match the backup manifest")
    return snap


def compare_and_replay(cfg, state, rb, state_dir):
    """Re-apply restrictions made after the backup; return what still needs a human decision."""
    rollback = state["rollback"]
    migrated = load_snapshot_file(rollback["post_stop_export_path"], rollback["post_stop_export_sha256"])
    path = state_dir / "snapshots" / ("restored-%s.json" % state["operation_id"])

    def compare():
        return compare_snapshots(load_snapshot_file(path, export_snapshot(cfg, rb, path)), migrated)

    comparison = compare()
    replays = comparison["replays"]
    if replays:
        apply_replays(rb, replays)
        comparison = compare()
        if comparison["replays"]:
            raise UpgradeError("failed to replay all restricted entities in the restored database")
    rollback["comparison_result"] = {
        "replayed": (rollback.get("comparison_result") or {}).get("replayed", []) + replays,
        "safe_looser": comparison["safe_looser"],
        "restored_snapshot_path": str(path),
        "compared_at": iso_now(),
    }
    rollback["pending_confirmations"] = comparison["pending"]
    rollback["pending_hash"] = pending_hash(comparison["pending"])
    save_state(state_dir, state)
    return comparison["pending"]


def gateway_services(cfg):
    return ["litellm"] + (["clock", "weather"] if cfg["flags"].get("mcp") == "1" else [])


def start_gateway(cfg, project, image, port, cidr):
    """Start and check a gateway; the caller stops it when this raises."""
    result = stack_cmd(cfg, project, image,
                       ["up", "-d", "--wait", "--wait-timeout", "180", "--no-deps", *gateway_services(cfg)],
                       port=port, cidr=cidr, timeout=240)
    if result.rc != 0:
        raise UpgradeError("gateway start failed or unhealthy: %s" % result.err.strip()[-200:])
    gw = verify_gateway_container(project, image, port)
    verify_gateway_http(port, cfg["env_file"])
    return gw


def stop_failed_gateway(project):
    """Return a note that says truthfully whether the gateway is stopped."""
    try:
        stop_if_running(project, "litellm")
        return "gateway stopped"
    except (UpgradeError, subprocess.TimeoutExpired):
        return "GATEWAY MAY STILL BE RUNNING in project %s; stop it before continuing" % project


def format_pending_lines(pending):
    result = []
    for item in pending:
        display = json.dumps(str(item.get("display", "")), ensure_ascii=False)
        result.append("  - [%s] %s id=%s alias=%s: %s" % (
            item.get("kind"), item.get("entity"), json.dumps(str(item.get("id", "")), ensure_ascii=False),
            display, item.get("reason")))
    return result


def start_old_gateway(cfg, state, target, port, cidr, state_dir, args, lines, started, check=None):
    """Start the old gateway in target; any failure or signal stops it again."""
    rollback = state["rollback"]
    # Marked before the first start, so a killed run is recognised and the gateway is stopped.
    rollback["old_gateway_state"] = "starting"
    rollback["old_gateway_attempt_at"] = iso_now()
    state["phase"] = "rollback_starting_old_gateway"
    save_state(state_dir, state)
    try:
        ensure_postgres_running(cfg, target, OLD_IMAGE, port, cidr)
        ensure_redis_running(cfg, target, OLD_IMAGE, port, cidr)
        render_project(cfg, target, OLD_IMAGE, port, cidr)
        gw = start_gateway(cfg, target, OLD_IMAGE, port, cidr)
        if check is not None:
            check()
    except (UpgradeError, subprocess.TimeoutExpired, Terminated) as error:
        rc = signal_code(error.signum) if isinstance(error, Terminated) else 1
        reason = "interrupted by signal" if rc != 1 else str(error)
        note = stop_failed_gateway(target)
        rollback["old_gateway_state"] = "failed_stopped" if note == "gateway stopped" else "failed_unknown"
        rollback["old_gateway_error"] = reason
        rollback["old_gateway_stopped_at"] = iso_now()
        state["phase"] = "rollback_start_failed"
        record_step(state, "rollback_start_old_gateway", started, rc, "failed", note=note)
        save_state(state_dir, state)
        emit(args, {"ok": False, "command": "rollback", "project": state["project"], "phase": state["phase"],
                    "error": "%s; %s" % (reason, note), "next": next_step_hint(args, state["project"], cfg, state)}, lines)
        return rc
    rollback["old_gateway_state"] = "running"
    rollback["old_gateway_container_id"] = gw.get("Id")
    rollback["old_gateway_started_at"] = (gw.get("State") or {}).get("StartedAt")
    rollback["old_gateway_health"] = True
    return 0


def rollback_abandon(cfg, state, state_dir, tmp_dir, args, lines, started):
    """Before any migration: only start the old gateway again."""
    project = state["project"]
    manifest = validate_backup_files(cfg, state, project, tmp_dir)
    if state["rollback"].get("abandoned"):
        # An earlier attempt already started the old gateway, so its start time and data may differ.
        stop_if_running(project, "litellm")
    else:
        verify_old_gateway_stopped(state, project)
        ensure_postgres_running(cfg, project, OLD_IMAGE, cfg["port"], cfg["upgrade_cidr"])
        check_no_db_clients(project)
        check_live_tables_match_manifest(project, manifest)
    state["rollback"] = {"abandoned": True, "abandoned_at": iso_now(), "new_project": None}
    rc = start_old_gateway(cfg, state, project, cfg["port"], cfg["upgrade_cidr"], state_dir, args, lines, started)
    if rc != 0:
        return rc
    state["phase"] = "rollback_abandoned"
    state["last_completed"] = "rollback"
    record_step(state, "rollback_abandon", started, 0, "ok",
                note="old gateway restarted without restoring, creating volumes or modifying the database")
    save_state(state_dir, state)
    next_cmd = next_step_hint(args, project, cfg, state)
    lines += ["rollback (before migration): old gateway restarted; no restore/new volume/database change",
              "next: %s (take a fresh backup before upgrading again)" % next_cmd]
    emit(args, {"ok": True, "command": "rollback", "project": project, "phase": "rollback_abandoned",
                "abandoned": True, "next": next_cmd}, lines)
    return 0


# ---------- rollback ----------


def confirm_pending(cfg, state, rb, state_dir, args, lines, started, pending):
    """Return True once this exact list has been confirmed; otherwise show it with its token."""
    rollback = state["rollback"]
    if not pending:
        if args.confirm_pending:
            raise UpgradeError("no pending confirmations exist for this rollback run")
        return True
    expected = pending_token(state["operation_id"], pending)
    if args.confirm_pending:
        if not hmac.compare_digest(args.confirm_pending.encode(), expected.encode()):
            raise UpgradeError("invalid confirmation token for the current operation and pending list; "
                               "run rollback without --confirm-pending to see the current list")
        rollback["confirmation_used"] = True
        rollback["confirmation_hash"] = rollback["pending_hash"]
        rollback["confirmation_used_at"] = iso_now()
        save_state(state_dir, state)
    if rollback.get("confirmation_used") and rollback.get("confirmation_hash") == rollback["pending_hash"]:
        return True
    rollback["old_gateway_state"] = "awaiting_confirmation"
    state["phase"] = "rollback_awaiting_confirmation"
    record_step(state, "rollback_compare", started, 2, "awaiting_confirmation",
                note="non-replayable differences require --confirm-pending")
    save_state(state_dir, state)
    lines += ["rollback: awaiting confirmation before starting the old gateway",
              *format_pending_lines(pending),
              "confirmation token: %s" % expected,
              "next: rerun rollback with --confirm-pending %s (the token is bound to the operation and pending list)" % expected]
    emit(args, {"ok": False, "command": "rollback", "project": state["project"], "phase": state["phase"],
                "pending_confirmations": pending, "confirmation_token": expected,
                "next": "rerun rollback with --confirm-pending <token>"}, lines)
    return False


def rollback_finish(cfg, state, rb, state_dir, args, lines, started):
    project = state["project"]
    rollback = state["rollback"]
    ensure_postgres_running(cfg, rb, OLD_IMAGE, cfg["rollback_port"], cfg["rollback_cidr"])
    pending = compare_and_replay(cfg, state, rb, state_dir)
    if not confirm_pending(cfg, state, rb, state_dir, args, lines, started, pending):
        return 2

    def restrictions_still_hold():
        migrated = load_snapshot_file(rollback["post_stop_export_path"], rollback["post_stop_export_sha256"])
        path = state_dir / "snapshots" / ("rollback-after-start-%s.json" % state["operation_id"])
        after = load_snapshot_file(path, export_snapshot(cfg, rb, path))
        if compare_snapshots(after, migrated)["replays"]:
            raise UpgradeError("a restricted key/team/agent became active after starting the old gateway")

    rc = start_old_gateway(cfg, state, rb, cfg["rollback_port"], cfg["rollback_cidr"],
                           state_dir, args, lines, started, check=restrictions_still_hold)
    if rc != 0:
        return rc
    state["phase"] = "rollback_complete"
    state["last_completed"] = "rollback"
    record_step(state, "rollback", started, 0, "ok",
                note="old gateway verified after restoring backup into new project %s" % rb)
    save_state(state_dir, state)
    next_cmd = next_step_hint(args, project, cfg, state)
    lines += ["rollback: ok (restored project=%s port=%s; old gateway healthy; original project preserved)" % (
                  rb, cfg["rollback_port"]),
              "next: %s" % next_cmd,
              "or upgrade again: run check/backup/upgrade/verify with --project %s and its own state directory" % rb]
    emit(args, {"ok": True, "command": "rollback", "project": project, "phase": "rollback_complete",
                "new_project": rb, "port": cfg["rollback_port"],
                "new_volumes": rollback.get("new_volumes", []), "next": next_cmd}, lines)
    return 0


FRESH_ROLLBACK_PHASES = ("upgrade_complete", "verified", "verify_failed", "verify_interrupted",
                         "upgrade_failed", "upgrade_interrupted", "migration_failed",
                         "migration_interrupted", "migration_starting", "new_gateway_starting")


def stop_and_export(cfg, state, state_dir, tmp_dir, args, started):
    """Check everything that can be checked first, then stop the project and record its final state."""
    project = state["project"]
    rb = args.rollback_project or project + "-rollback-" + uuid.uuid4().hex[:6]
    validate_backup_files(cfg, state, project, tmp_dir)
    validate_restore_project_absent(project, rb)
    render = render_project(cfg, rb, OLD_IMAGE, cfg["rollback_port"], cfg["rollback_cidr"])
    # A migration that outlived a killed run is still a database client; stop it before the client check.
    stop_project_migration_containers(state, project)
    log = (state.get("migration") or {}).get("log")
    if log:
        scrub_file(log)
    ensure_postgres_running(cfg, project, NEW_IMAGE, cfg["port"], cfg["upgrade_cidr"])
    check_no_db_clients(project, allow_gateway=True)
    warn_if_old_gateway_restarted(state, project)
    stop_if_running(project, "litellm")
    path = state_dir / "snapshots" / ("migrated-%s.json" % state["operation_id"])
    state["rollback"] = {
        "new_gateway_stopped_at": iso_now(),
        "post_stop_export_path": str(path),
        "post_stop_export_sha256": export_snapshot(cfg, project, path),
        "new_project": rb,
        "new_volumes": render["volumes"],
    }
    stop_if_running(project, "postgres")
    stop_if_running(project, "redis")
    state["phase"] = "rollback_restoring"
    record_step(state, "rollback_stop_and_export", started, 0, "ok",
                note="backup gate passed; new gateway stopped; migrated state exported")
    save_state(state_dir, state)


def restore_into_new_project(cfg, state, state_dir, tmp_dir, args, started):
    """Restore the backup into the recorded new project. Can be repeated."""
    rollback = state["rollback"]
    project, rb = state["project"], rollback["new_project"]
    manifest = validate_backup_files(cfg, state, project, tmp_dir)
    if args.rollback_project and args.rollback_project != rb:
        # A way out when the recorded target is unusable; the earlier target is left untouched.
        rb = args.rollback_project
        validate_restore_project_absent(project, rb)
        rollback["new_project"] = rb
        rollback["new_volumes"] = render_project(cfg, rb, OLD_IMAGE, cfg["rollback_port"],
                                                 cfg["rollback_cidr"])["volumes"]
        save_state(state_dir, state)
    prepare_restore_target(cfg, rb)
    if not public_tables(rb):
        restore_backup_into(cfg, state, rb, manifest, tmp_dir)
    try:
        verify_restored_counts(rb, manifest)
    except UpgradeError as error:
        raise UpgradeError("%s; rerun rollback with --rollback-project <another new name>" % error)
    rollback["restore_rc"] = 0
    rollback["counts_match"] = True
    state["phase"] = "rollback_restored"
    record_step(state, "rollback_restore", started, 0, "ok", note="restored verified backup into %s" % rb)
    save_state(state_dir, state)


def cmd_rollback(args):
    project = args.project
    lines = []
    started = iso_now()
    with open_operation(args) as (cfg, state, state_dir, tmp_dir):
        phase = state["phase"]
        if phase in ("rollback_complete", "rollback_abandoned") or phase.startswith("cleanup_"):
            raise UpgradeError("rollback is already complete for this operation; run cleanup or re-upgrade the rollback project")
        if not (state.get("migration") or {}).get("started"):
            return rollback_abandon(cfg, state, state_dir, tmp_dir, args, lines, started)
        if phase in FRESH_ROLLBACK_PHASES:
            stop_and_export(cfg, state, state_dir, tmp_dir, args, started)
        rb = state["rollback"].get("new_project")
        if not rb or not PRIVATE_PROJECT_RE.fullmatch(rb) or rb == project:
            raise UpgradeError("recorded rollback project is missing or invalid")
        if state["phase"] == "rollback_restoring":
            restore_into_new_project(cfg, state, state_dir, tmp_dir, args, started)
            rb = state["rollback"]["new_project"]
        elif args.rollback_project and args.rollback_project != rb:
            raise UpgradeError("the backup is already restored into project %s" % rb)
        else:
            validate_backup_files(cfg, state, project, tmp_dir)
            if state["phase"] in ("rollback_starting_old_gateway", "rollback_start_failed"):
                stop_if_running(rb, "litellm")
        return rollback_finish(cfg, state, rb, state_dir, args, lines, started)


# ---------- cleanup ----------


def verify_current_gateway_any(current_project, cfg):
    gw = find_service_container(current_project, "litellm")
    if gw is None or not (gw.get("State") or {}).get("Running"):
        raise UpgradeError("current gateway container is not running for project %s" % current_project)
    if gw.get("Image") not in (docker_image_id(OLD_IMAGE), docker_image_id(NEW_IMAGE)):
        raise UpgradeError("current gateway is not running a pinned image")
    # The current project may use either port, so read it from the container itself.
    verify_gateway_http(loopback_port(gw), cfg["env_file"])


def cleanup_targets(cfg, project, current_project):
    """List what carries the old project's label; anything unexpected stops the cleanup."""
    targets = []
    for ctr in project_containers(project):
        if container_service(ctr) in ("litellm", "postgres") and (ctr.get("State") or {}).get("Running"):
            raise UpgradeError("%s of project %s is running, so the project is still in use; refusing cleanup" % (
                container_service(ctr), project))
        targets.append(("container", ctr["Id"], container_name(ctr)))
    for kind, names in (("volume", list_project_volumes(project)), ("network", list_project_networks(project))):
        for name in names:
            if kind == "volume" and name == cfg.get("model_volume"):
                continue
            if not name.startswith(project + "_") or name.startswith(current_project + "_"):
                raise UpgradeError("refusing unexpected labelled %s: %s" % (kind, name))
            if kind == "volume" and name.startswith(project + "_lf-v4-"):
                raise UpgradeError("refusing: %s holds Langfuse data, which the gateway backup does not contain; back up "
                                   "and handle Langfuse separately (deploy/compose/LANGFUSE-HARDENING.md)" % name)
            targets.append((kind, name, name))
    return targets


def remove_target(kind, ref, project):
    """Remove one owned object after checking its label again; return an error text or None."""
    obj = docker_inspect_object(kind, ref)
    if obj is None:
        return None
    labels = (obj.get("Config") or {}).get("Labels") if kind == "container" else obj.get("Labels")
    if (labels or {}).get("com.docker.compose.project") != project:
        return "project label mismatch"
    if kind == "volume":
        attached = docker(["ps", "-aq", "--filter", "volume=%s" % ref])
        if attached.rc != 0 or attached.out.strip():
            return "still referenced by containers"
    command = ["rm", "-f", "-v", ref] if kind == "container" else [kind, "rm", ref]
    result = docker(command, timeout=120)
    return None if result.rc == 0 else result.err.strip()[:160]


def cmd_cleanup(args):
    project = args.project
    lines = []
    started = iso_now()
    with open_operation(args, require_model_volume=False) as (cfg, state, state_dir, tmp_dir):
        if state["phase"] not in ("rollback_complete", "cleanup_interrupted", "cleanup_partial"):
            raise UpgradeError("cleanup requires a completed rollback (phase rollback_complete), got %r" % state["phase"])
        current_project = args.current_project or state["rollback"]["new_project"]
        if not PRIVATE_PROJECT_RE.fullmatch(current_project) or current_project == project:
            raise UpgradeError("the current project must be a valid name other than %s; refusing cleanup" % project)
        # The remaining database must be alive, non-empty and covered by a backup that really decrypts.
        validate_postgres_volume(current_project)
        if not {"LiteLLM_VerificationToken", "_prisma_migrations"} <= public_tables(current_project) or \
                query_lines(current_project, 'SELECT count(*) FROM "_prisma_migrations"') == ["0"]:
            raise UpgradeError("current database is empty or missing LiteLLM tables; refusing cleanup")
        verify_current_gateway_any(current_project, cfg)
        fresh = validate_explicit_fresh_backup(cfg, args, current_project, state, tmp_dir)
        targets = cleanup_targets(cfg, project, current_project)
        deleted, failed = [], []
        state["cleanup"] = {
            "verified_backup": {"manifest": args.manifest, "enc": args.backup_enc,
                                "plain_sha256": fresh["plain_sha256"], "created_at": fresh["created_at"]},
            "current_project": current_project,
            "targets": [{"kind": kind, "name": name} for kind, _, name in targets],
            "deleted": deleted,
            "failed": failed,
            "started_at": started,
        }
        state["phase"] = "cleanup_interrupted"
        save_state(state_dir, state)
        try:
            for kind, ref, name in targets:
                error = remove_target(kind, ref, project)
                (failed if error else deleted).append({"kind": kind, "name": name, **({"error": error} if error else {})})
        except Terminated as term:
            record_step(state, "cleanup", started, signal_code(term.signum), "interrupted",
                        note="cleanup interrupted after deleting %d resource(s)" % len(deleted))
            save_state(state_dir, state)
            raise
        ok = not failed
        state["phase"] = "cleanup_complete" if ok else "cleanup_partial"
        if ok:
            state["last_completed"] = "cleanup"
        record_step(state, "cleanup", started, 0 if ok else 1, "ok" if ok else "leftover",
                    note="deleted=%d failed=%d" % (len(deleted), len(failed)))
        save_state(state_dir, state)
        if ok:
            lines.append("cleanup: ok (removed %d owned resources from project %s; current project %s kept)" % (
                len(deleted), project, current_project))
        else:
            lines.append("cleanup: incomplete; these owned resources remain:")
            lines += ["  - %s %s: %s" % (item["kind"], item["name"], item["error"]) for item in failed]
        emit(args, {"ok": ok, "command": "cleanup", "project": project, "phase": state["phase"],
                    "deleted": deleted, "failed": failed, "current_project": current_project}, lines)
        return 0 if ok else 1


# ---------- CLI ----------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="upgrade.py",
        description="Backup, upgrade, verify and roll back the LiteLLM gateway safely.",
    )
    parser.add_argument("command", choices=("check", "backup", "upgrade", "verify", "rollback", "cleanup"))
    parser.add_argument("--project", required=True, help="Existing Compose project name (required; no default)")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--key-dir", default=None)
    parser.add_argument("--upgrade-cidr", default=None)
    parser.add_argument("--rollback-cidr", default=None)
    parser.add_argument("--model-volume", default=None)
    parser.add_argument("--rollback-port", default=None)
    parser.add_argument("--rollback-project", default=None)
    parser.add_argument("--hmac-key-file", default=None)
    parser.add_argument("--passphrase-file", default=None)
    parser.add_argument("--confirm-pending", default=None)
    parser.add_argument("--current-project", default=None)
    parser.add_argument("--backup-enc", default=None)
    parser.add_argument("--backup-pass-file", default=None)
    parser.add_argument("--backup-sha-file", default=None)
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--json", action="store_true")
    return parser


def install_signal_handlers():
    fired = []

    def handler(signum, _frame):
        # Only the first signal interrupts; cleanup and state writes after it run to the end.
        if not fired:
            fired.append(signum)
            raise Terminated(signum)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, handler)


def main(argv=None):
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    install_signal_handlers()
    commands = {"check": cmd_check, "backup": cmd_backup, "upgrade": cmd_upgrade,
                "verify": cmd_verify, "rollback": cmd_rollback, "cleanup": cmd_cleanup}
    code = 1
    try:
        if not PRIVATE_PROJECT_RE.fullmatch(args.project):
            raise UpgradeError("invalid project name: %r" % args.project)
        return commands[args.command](args)
    except UpgradeError as error:
        message = scrub(str(error))
    except Terminated as term:
        code = signal_code(term.signum)
        message = "interrupted by %s; run check to see the state and the next step" % signal.Signals(term.signum).name
    except subprocess.TimeoutExpired:
        message = "a Docker/Compose command timed out; run check to see the state and the next step"
    if args.json:
        print(json.dumps({"ok": False, "command": args.command, "error": message}, ensure_ascii=False, sort_keys=True))
    else:
        print("error: %s" % message, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
