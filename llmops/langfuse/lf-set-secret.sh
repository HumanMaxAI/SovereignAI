#!/bin/sh
set -eu

usage() {
    echo "Usage: $0 <env-file> <LF_KEY> --generate|--prompt [--replace-encryption --confirm]" >&2
    exit 2
}

if [ "$#" -lt 3 ]; then
    usage
fi
ENV_FILE=$1
KEY=$2
shift 2
MODE=
REPLACE=0
CONFIRM=0
for arg in "$@"; do
    case "$arg" in
        --generate|--prompt)
            [ -z "$MODE" ] || usage
            MODE=$arg
            ;;
        --replace-encryption) REPLACE=1 ;;
        --confirm) CONFIRM=1 ;;
        *) echo "Unknown option: $arg" >&2; usage ;;
    esac
done
[ -n "$MODE" ] || usage
case "$KEY" in
    LF_DB|LF_DB_APP|LF_S3|LF_S3_APP|LF_CLICKHOUSE|LF_CLICKHOUSE_APP|LF_REDIS|LF_AUTH|LF_SALT|LF_ENCRYPTION|LF_PASSWORD|LF_PUBLIC|LF_SECRET) ;;
    *) echo "Refusing to edit unsupported key: $KEY" >&2; exit 2 ;;
esac
case "$KEY" in
    LF_ENCRYPTION|LF_SALT)
        if [ "$REPLACE" != 1 ] || [ "$CONFIRM" != 1 ]; then
            echo "Refusing to replace $KEY without --replace-encryption --confirm." >&2
            echo "Changing $KEY makes existing encrypted Langfuse data unreadable; back up and evaluate first." >&2
            exit 2
        fi
        ;;
esac
exec python3 - "$ENV_FILE" "$KEY" "$MODE" "$REPLACE" "$CONFIRM" <<'PY'
import datetime
import fcntl
import getpass
import os
import pathlib
import re
import secrets
import sys
import tempfile
import time

raw_path = pathlib.Path(sys.argv[1])
key = sys.argv[2]
mode = sys.argv[3]
replace = sys.argv[4] == "1"
confirm = sys.argv[5] == "1"
sensitive = key in ("LF_ENCRYPTION", "LF_SALT")

# Resolve symlinks first so replacing the file updates the real target and
# preserves the symlink instead of turning it into a regular file.
path = pathlib.Path(os.path.realpath(str(raw_path)))
if not path.is_file():
    raise SystemExit(f"Environment file not found: {raw_path}")
if sensitive and not (replace and confirm):
    raise SystemExit(
        f"Refusing to replace {key} without --replace-encryption --confirm; "
        f"changing it makes existing encrypted Langfuse data unreadable"
    )

# Serialize concurrent read-modify-write updates to the same environment file.
# An advisory flock is released automatically by the kernel when the process
# exits or is killed (TERM/HUP/KILL), so a prompt killed by a signal cannot
# leave a blocking stale lock directory behind. The empty lock file is kept in
# place (unlinking a flock file races with waiters); a legacy lock *directory*
# from an older version is reported clearly instead of being removed.
lock = path.with_name(path.name + ".lock")
try:
    lock_timeout = float(os.environ.get("LF_SET_SECRET_LOCK_TIMEOUT", "30"))
except ValueError:
    raise SystemExit("Invalid LF_SET_SECRET_LOCK_TIMEOUT value")
if lock_timeout <= 0:
    raise SystemExit("Invalid LF_SET_SECRET_LOCK_TIMEOUT value")
if lock.is_dir():
    raise SystemExit(
        f"Environment file lock path is a stale directory: {lock}. "
        f"Confirm no other lf-set-secret.sh or init-langfuse process is running, "
        f"remove this lock directory, then retry."
    )
try:
    lock_fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
except OSError as exc:
    raise SystemExit(f"Cannot open environment file lock {lock}: {exc}")
try:
    os.fchmod(lock_fd, 0o600)
except OSError:
    pass
deadline = time.monotonic() + lock_timeout
while True:
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            os.close(lock_fd)
            raise SystemExit(
                f"Timed out waiting for environment file lock: {lock}. "
                f"Another lf-set-secret.sh process is still using the file; wait for it to finish. "
                f"If you are sure no other lf-set-secret.sh or init-langfuse process is running, "
                f"remove the lock file (or a stale lock directory from an older version) and retry."
            )
        time.sleep(0.05)

try:
    original_bytes = path.read_bytes()
    lines = original_bytes.decode().splitlines(keepends=True)
    found = 0
    for line in lines:
        if line.startswith(key + "="):
            found += 1
    if found != 1:
        raise SystemExit(f"Expected exactly one {key}= line in {path}, found {found}; file unchanged")

    if mode == "--generate":
        value = secrets.token_hex(32)
    else:
        value = getpass.getpass(f"New {key} value: ")
        if not value or value != getpass.getpass("Repeat: "):
            raise SystemExit("Aborted: values are empty or do not match")
        if not re.fullmatch(r"[A-Za-z0-9._~-]+", value):
            raise SystemExit(
                "Aborted: --prompt accepts only letters, digits and . _ ~ - "
                "(rejecting $, spaces, # and other Compose expansion characters)"
            )

    if sensitive:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        suffix = 1
        while True:
            try:
                fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                break
            except FileExistsError:
                backup = path.with_name(f"{path.name}.bak-{stamp}.{suffix}")
                suffix += 1
        with os.fdopen(fd, "wb") as fh:
            fh.write(original_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(backup, 0o600)

    out = []
    for line in lines:
        if line.startswith(key + "="):
            ending = "\n" if line.endswith("\n") else ""
            out.append(f"{key}={value}{ending}")
        else:
            out.append(line)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".tmp.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.writelines(out)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
finally:
    # Release explicitly for clarity; closing the fd or process exit also
    # releases the kernel flock automatically.
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(lock_fd)
    except OSError:
        pass
PY
