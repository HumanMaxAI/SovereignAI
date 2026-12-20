"""Loopback-only LiteLLM dashboard session and local Lens trace ingestion."""
import base64
import json
import os
from pathlib import Path
from urllib import request, error


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Client:
    def __init__(self):
        path = Path(os.getenv("LLMOPS_ENV_FILE") or Path(__file__).resolve().parents[2] / "deploy/compose/.env")
        env = dict(line.split("=", 1) for line in path.read_text().splitlines()
                   if "=" in line and not line.startswith("#"))
        self.base = f"http://127.0.0.1:{int(os.getenv('LITELLM_PORT') or env.get('LITELLM_PORT',4000))}"
        self.http = request.build_opener(request.ProxyHandler({}), NoRedirect())
        self.key = None
        login = self.call("/v2/login", dict(username=os.getenv("LENS_UI_USER", "admin"),
                                           password=os.getenv("LENS_UI_PASSWORD") or env["LITELLM_MASTER_KEY"]))
        # The dashboard uses the session's key as its API bearer. Never persist it.
        payload = login["token"].split(".")[1]
        self.key = json.loads(base64.urlsafe_b64decode(payload + "==="))["key"]
        if not self.call("/lens/service")["connected"]:
            raise RuntimeError("Lens is not connected")

    def call(self, path, body=None, method=None, key=None):
        base = self.base
        if key:
            if path != "/v1/traces":
                raise ValueError("Only trace ingestion accepts a tracing key")
            base = "http://127.0.0.1:4318"
        headers = {"Content-Type": "application/json", "X-Lens-Contract": "1"}
        if key or self.key:
            headers["Authorization"] = "Bearer " + (key or self.key)
        data = None if body is None else json.dumps(body).encode()
        req = request.Request(base + path, data=data, method=method, headers=headers)
        try:
            with self.http.open(req, timeout=40) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except error.HTTPError as exc:
            raise RuntimeError(f"Lens request {path} returned HTTP {exc.code}") from None
