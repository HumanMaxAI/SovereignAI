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
ALLOWED_FIELDS = {
    "revoke": ({"task"}, {"task", "tenant"}),
    "disable": ({"tenant", "id"}, {"tenant", "id"}),
}


def _fail(message, code=2):
    print(message, file=sys.stderr)
    return code


def main():
    try:
        request = json.load(sys.stdin)
    except (ValueError, UnicodeDecodeError):
        return _fail("invalid JSON on stdin")
    if (
        not isinstance(request, dict)
        or set(request) != {"op", "token", "body"}
    ):
        return _fail("expected JSON object with op, token and body")
    op = request["op"]
    if op not in ALLOWED_FIELDS:
        return _fail("op must be revoke or disable")
    token = request["token"]
    body = request["body"]
    if not isinstance(token, str) or not token:
        return _fail("token must be a non-empty string")
    required, allowed = ALLOWED_FIELDS[op]
    if (
        not isinstance(body, dict)
        or not required.issubset(body)
        or not set(body).issubset(allowed)
    ):
        return _fail("invalid body fields for " + op)
    http_request = urllib.request.Request(
        f"{BASE_URL}/v1/{op}",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            http_request, timeout=TIMEOUT_SECONDS
        ) as response:
            print(response.read().decode("utf-8", "replace"))
            return 0 if response.status == 200 else 1
    except urllib.error.HTTPError as error:
        print(error.read().decode("utf-8", "replace"))
        return 1
    except (urllib.error.URLError, OSError):
        print("L3 API request failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
