"""Orchestrate containerized PostgreSQL tools; never restore into the live database."""
import argparse
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile

STACK = Path(__file__).resolve().parents[1] / "stack.sh"


def compose(profile, *args, **kwargs):
    kwargs.setdefault("stderr", subprocess.PIPE)
    return subprocess.run([str(STACK), profile, "exec", "-T", "postgres", *args],
                          check=True, **kwargs)


def backup(profile, output):
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError("Backup destination already exists.")
    # Same-directory temporary files allow an atomic, no-replace hard-link publish.
    descriptor, temporary = tempfile.mkstemp(prefix=".llmops-backup-", dir=output.parent)
    try:
        with os.fdopen(descriptor, "w+b") as archive:
            compose(profile, "pg_dump", "-U", "postgres", "-d", "litellm", "-Fc", stdout=archive)
            archive.flush()
            os.fsync(archive.fileno())
            archive.seek(0)
            if archive.read(5) != b"PGDMP":
                raise ValueError("Database dump is not a PostgreSQL custom archive.")
        with open(temporary, "rb") as archive:
            compose(profile, "pg_restore", "--list", stdin=archive, stdout=subprocess.DEVNULL)
        os.link(temporary, output)
    finally:
        os.unlink(temporary)


def restore_check(profile, source):
    # The child reads the OS descriptor, so header inspection must not read ahead
    # into a Python buffer and leave the inherited descriptor past the header.
    with Path(source).open("rb", buffering=0) as archive:
        if archive.read(5) != b"PGDMP":
            raise ValueError("Expected a trusted PostgreSQL custom-format backup.")
        archive.seek(0)
        database = "llmops_restore_" + secrets.token_hex(8)
        # No --if-not-exists: if creation fails, never drop somebody else's DB.
        compose(profile, "createdb", "-U", "postgres", "-O", "litellm",
                "--template=template0", "--", database, stdout=subprocess.DEVNULL)
        try:
            compose(profile, "pg_restore", "-U", "postgres", "--role=litellm",
                    "--no-owner", "--no-privileges", "--exit-on-error", "-d", database,
                    stdin=archive, stdout=subprocess.DEVNULL)
            query = (
                "SELECT to_regclass('public.\"LiteLLM_VerificationToken\"') IS NOT NULL "
                "AND to_regclass('public._prisma_migrations') IS NOT NULL"
            )
            result = compose(profile, "psql", "-U", "postgres", "-d", database,
                             "-At", "--set=ON_ERROR_STOP=1", "-c", query, stdout=subprocess.PIPE)
            if result.stdout.strip() != b"t":
                raise ValueError("Restored database is missing LiteLLM schema or migration records.")
        finally:
            compose(profile, "dropdb", "-U", "postgres", "--force", "--", database,
                    stdout=subprocess.DEVNULL)


def interrupted(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("backup", "restore-check"))
    parser.add_argument("profile", choices=("opc", "enterprise"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    try:
        if args.operation == "backup":
            backup(args.profile, args.path)
            print("PASS: private backup created and archive catalog verified.")
        else:
            restore_check(args.profile, args.path)
            print("PASS: backup restored, LiteLLM schema queried, temporary database removed.")
    except subprocess.CalledProcessError as error:
        print(f"Database operation failed (exit {error.returncode}); no credentials or SQL logged.", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Database operation failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Database operation interrupted.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
