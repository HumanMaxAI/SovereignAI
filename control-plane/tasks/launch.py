"""Host-side helpers for run.sh: port checks, source hash and entry probe."""

import hashlib
import http.client
import os
import socket
import sys
import time

ADMIN_RULE_MESSAGE = (
    "L3_ADMIN must have at least 32 visible ASCII characters (0x21 to 0x7E); "
    "nothing was changed"
)


def valid_admin(value):
    """At least 32 visible ASCII characters (0x21-0x7E), without trimming."""
    return (
        isinstance(value, str)
        and len(value) >= 32
        and all(0x21 <= ord(char) <= 0x7E for char in value)
    )


def check_admin(env):
    if not valid_admin(env.get("L3_ADMIN")):
        raise SystemExit("ERROR: " + ADMIN_RULE_MESSAGE)


def parse_ports(main, control=""):
    """Both host ports as integers; the control port defaults to main + 1."""
    values = []
    for name, raw in (("L3_PORT", main), ("L3_CONTROL_PORT", control)):
        if name == "L3_CONTROL_PORT" and not raw:
            raw = str(values[0] + 1)
        if not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 65535):
            raise SystemExit(f"ERROR: {name} must be a port from 1 to 65535, got {raw!r}")
        values.append(int(raw))
    if values[0] == values[1]:
        raise SystemExit("ERROR: L3_PORT and L3_CONTROL_PORT must differ")
    return values


def check_settings(env):
    """The rules L3 applies at startup (server.py, store.py); never prints the secret."""
    check_admin(env)
    raw = env.get("L3_AGENT_CONCURRENCY")
    if raw is None:
        return
    try:
        valid = raw.isascii() and raw.isdigit() and int(raw) >= 1
    except ValueError:  # more digits than int() accepts
        valid = False
    if not valid:
        raise SystemExit("ERROR: L3_AGENT_CONCURRENCY must be a positive integer; nothing was changed")


def require_free(own, ports):
    """Refuse a port that anything but this instance already serves."""
    for port in ports:
        if str(port) in own.split():
            continue
        with socket.socket() as sock:
            # As Docker does: a listener refuses the bind, TIME_WAIT does not.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                free = True
            except OSError:
                free = False
        with socket.socket() as sock:
            sock.settimeout(1)
            # Finds a listener on 0.0.0.0, which macOS lets us bind next to.
            if free and sock.connect_ex(("127.0.0.1", port)) != 0:
                continue
        raise SystemExit(f"ERROR: host port {port} is in use; nothing was changed")


def source_hash(directories):
    digest = hashlib.sha256()
    for directory in directories:
        for folder, folders, files in os.walk(directory):
            folders[:] = sorted(f for f in folders if f != "__pycache__")
            for name in sorted(files):
                path = os.path.join(folder, name)
                with open(path, "rb") as handle:
                    content = handle.read()
                for part in (os.path.relpath(path, directory).encode(), content):
                    digest.update(len(part).to_bytes(8, "big") + part)
    return digest.hexdigest()


def answers(port):
    """True when L3 itself refuses a revoke without a credential."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", "/v1/revoke", b"{}")
        return connection.getresponse().status == 401
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def probe(seconds, ports):
    deadline = time.monotonic() + seconds
    for port in ports:
        while not answers(port):
            if time.monotonic() > deadline:
                raise SystemExit(f"ERROR: L3 does not answer on http://127.0.0.1:{port}")
            time.sleep(0.2)


if __name__ == "__main__":
    command, *args = sys.argv[1:]
    if command == "ports":
        print(*parse_ports(*args))
    elif command == "admin":
        check_admin(os.environ)
    elif command == "settings":
        check_settings(os.environ)
    elif command == "free":
        require_free(args[0], [int(port) for port in args[1:]])
    elif command == "hash":
        print(source_hash(args))
    elif command == "probe":
        probe(float(args[0]), [int(port) for port in args[1:]])
    else:
        raise SystemExit(2)
