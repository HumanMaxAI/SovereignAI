"""Shared Langfuse reporting configuration checks.

The shell launcher and the L3 service both call this module so they reject the
same invalid key settings. Error messages never contain key values.
"""

import hmac
import os
from pathlib import Path
import re
import sys


PUBLIC_ENV = "L3_LF_PUBLIC_KEY"
SECRET_ENV = "L3_LF_SECRET_KEY"
PUBLIC_PREFIX = "pk-lf-"
SECRET_PREFIX = "sk-lf-"
# Langfuse project keys in this repository are pk-lf-<hex> and sk-lf-<hex>.
# Keep the accepted characters deliberately narrow: no whitespace, controls or
# non-ASCII characters can pass.
PUBLIC_KEY = re.compile(r"pk-lf-[A-Za-z0-9_-]+")
SECRET_KEY = re.compile(r"sk-lf-[A-Za-z0-9_-]+")


class LangfuseConfigError(RuntimeError):
    pass


def load_config(environ=None):
    """Return (public, secret), or None when both variables are unset.

    Both unset disables reporting. Any other incomplete or malformed setting
    raises LangfuseConfigError instead of silently disabling or enabling.
    """
    env = os.environ if environ is None else environ
    public_set = PUBLIC_ENV in env
    secret_set = SECRET_ENV in env
    if not public_set and not secret_set:
        return None
    if not public_set or not secret_set:
        raise LangfuseConfigError(
            f"Set both {PUBLIC_ENV} and {SECRET_ENV}, or leave both unset"
        )
    public = env[PUBLIC_ENV]
    secret = env[SECRET_ENV]
    if not public or not secret:
        raise LangfuseConfigError(
            f"{PUBLIC_ENV} and {SECRET_ENV} must be non-empty when Langfuse reporting is enabled"
        )
    if not isinstance(public, str) or not PUBLIC_KEY.fullmatch(public):
        raise LangfuseConfigError(
            f"{PUBLIC_ENV} must be a Langfuse project public key (pk-lf- followed by ASCII letters, digits, '_' or '-')"
        )
    if not isinstance(secret, str) or not SECRET_KEY.fullmatch(secret):
        raise LangfuseConfigError(
            f"{SECRET_ENV} must be a Langfuse project secret key (sk-lf- followed by ASCII letters, digits, '_' or '-')"
        )
    return public, secret


def _normalize_public(raw):
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    if not value:
        return None
    if value.startswith(PUBLIC_PREFIX):
        return value
    return PUBLIC_PREFIX + value


def _public_from_env_file(path):
    """Read only the gateway public key from an env file; ignore secret lines."""
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                name, separator, value = line.partition("=")
                if not separator:
                    continue
                name = name.strip()
                if name in ("LANGFUSE_PUBLIC_KEY", "LF_PUBLIC"):
                    candidate = _normalize_public(value)
                    if candidate:
                        return candidate
    except OSError:
        return None
    return None


def gateway_public_key(environ=None, root=None):
    """Best-effort lookup of the gateway Langfuse project public key.

    Returns None when the local environment does not expose it. Only public
    identifiers are read; secret values are never parsed or returned.
    """
    env = os.environ if environ is None else environ
    root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    for name in ("LANGFUSE_PUBLIC_KEY", "LF_PUBLIC"):
        candidate = _normalize_public(env.get(name))
        if candidate:
            return candidate
    raw_base = env.get("LLMOPS_ENV_FILE")
    base = Path(raw_base) if raw_base else root / "deploy/compose/.env"
    for path in (Path(str(base) + ".langfuse"), base):
        candidate = _public_from_env_file(path)
        if candidate:
            return candidate
    return None


def verify_separate_project(public, environ=None, root=None):
    """Reject sharing one Langfuse project key pair with the gateway.

    Returns True when a gateway public key was available and differs, and
    False when it could not be obtained (the caller must report that gap).
    """
    gateway = gateway_public_key(environ, root)
    if gateway is None:
        return False
    if hmac.compare_digest(gateway.encode("utf-8"), public.encode("utf-8")):
        raise LangfuseConfigError(
            "L3_LF_PUBLIC_KEY must belong to a separate Langfuse project; it matches the gateway public key"
        )
    return True


def main(argv):
    require_enabled = False
    check_gateway = False
    for arg in argv[1:]:
        if arg == "--require-enabled":
            require_enabled = True
        elif arg == "--gateway":
            check_gateway = True
        else:
            print("Usage: langfuse_config.py [--require-enabled] [--gateway]", file=sys.stderr)
            return 2
    try:
        config = load_config()
        if config is None:
            if require_enabled:
                raise LangfuseConfigError(
                    f"Set {PUBLIC_ENV} and {SECRET_ENV} to enable Langfuse reporting"
                )
            return 0
        public, _ = config
        if check_gateway and not verify_separate_project(public):
            print(
                "Note: gateway public key is unavailable; verify that L3 uses a separate Langfuse project",
                file=sys.stderr,
            )
        return 0
    except LangfuseConfigError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
