"""Emergency revoke/disable through the in-container L3 API.

Run inside the running L3 container so it does not depend on the host port:

  docker exec -i <l3-container> <container-python> /tasks/emergency_control.py

Reads one JSON object from stdin:
  {"op":"revoke","token":"<credential>","body":{"task":"<task>"}}
  {"op":"disable","token":"<credential>","body":{"tenant":"<tenant>","id":"<id>"}}

The credential is read from stdin, never from command-line arguments, and is
not printed. Only revoke and disable are accepted.
"""

import json
import sys
import urllib.error
import urllib.request

BASE_URL = "http://127.0.0.1:8000"
TIMEOUT_SECONDS = 15
CREDENTIAL_ERROR = (
    "ERROR: credential is not usable in a request header; no request was sent"
)
SAFE_DETAILS = {
    "unauthenticated",
    "wrong_owner",
    "unknown_task",
    "inactive_task",
    "agent_busy",
    "busy_not_applied",
    "invalid_arguments",
    "revision_conflict",
    "wrong_role",
    "wrong_scope",
}
ALLOWED_FIELDS = {
    "revoke": ({"task"}, {"task", "tenant"}),
    "disable": ({"tenant", "id"}, {"tenant", "id"}),
}


def _fail(message, code=2):
    print(message, file=sys.stderr)
    return code


def _header_safe_credential(token):
    if not isinstance(token, str) or not token:
        return False
    for char in token:
        code = ord(char)
        if code < 0x20 or 0x7F <= code <= 0x9F or code > 0xFF:
            return False
    return True


def _report_status(status, payload):
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        parsed = None
    if status == 200 and parsed == {"outcome": "allowed"}:
        print('{"outcome":"allowed"}')
        return 0
    detail = None
    if isinstance(parsed, dict):
        candidate = parsed.get("detail")
        if isinstance(candidate, str) and candidate in SAFE_DETAILS:
            detail = candidate
    if detail is not None:
        print('{"detail":"' + detail + '"}')
    elif status == 200:
        print("L3 API request completed (HTTP 200)")
        return 0
    else:
        print(f"L3 API rejected the request (HTTP {status})")
    return 0 if status == 200 else 1


def main():
    try:
        request = json.load(sys.stdin)
    except (ValueError, UnicodeDecodeError):
        return _fail("invalid JSON on stdin")
    if (
        not isinstance(request, dict)
        or set(request) != {"op", "token", "body"}
    ):
        if isinstance(request, dict) and "token" not in request:
            return _fail(CREDENTIAL_ERROR)
        return _fail("expected JSON object with op, token and body")
    op = request["op"]
    if op not in ALLOWED_FIELDS:
        return _fail("op must be revoke or disable")
    token = request["token"]
    body = request["body"]
    if not _header_safe_credential(token):
        return _fail(CREDENTIAL_ERROR)
    required, allowed = ALLOWED_FIELDS[op]
    if (
        not isinstance(body, dict)
        or not required.issubset(body)
        or not set(body).issubset(allowed)
    ):
        return _fail("invalid body fields for " + op)
    try:
        http_request = urllib.request.Request(
            f"{BASE_URL}/v1/{op}",
            data=json.dumps(body).encode(),
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(
            http_request, timeout=TIMEOUT_SECONDS
        ) as response:
            payload = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        try:
            payload = error.read()
        except Exception:
            payload = b""
        status = error.code
    except Exception:
        print("L3 API request failed", file=sys.stderr)
        return 1
    return _report_status(status, payload)


if __name__ == "__main__":
    raise SystemExit(main())
