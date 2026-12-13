"""Tiny synchronous HTTP client used by the CLI and the hooks."""

from __future__ import annotations

import os
from typing import Any

import httpx


class ClientError(Exception):
    def __init__(self, code: str, message: str, status: int = 0):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


class Client:
    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 10.0,
                 transport: httpx.BaseTransport | None = None, agent: str | None = None):
        from . import clientconf
        self.url = (url or clientconf.url()).rstrip("/")
        # MYCELIUM_TOKEN: legacy participant token or an account key; MYCELIUM_KEY: account key;
        # then ~/.mycelium/client.json (`mycelium login`).
        self.token = token or clientconf.key()
        self.agent = agent
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        elif not agent:
            raise ClientError("no_token", "set MYCELIUM_TOKEN (or pass --token)")
        if agent:  # account mailbox `<account>/<agent>` (the account comes from the key, or is implicit locally)
            headers["X-Mycelium-Agent"] = agent
        self._http = httpx.Client(base_url=self.url, timeout=timeout, transport=transport, headers=headers)

    def request(self, method: str, path: str, **kw) -> Any:
        try:
            r = self._http.request(method, "/v1" + path, **kw)
        except httpx.HTTPError as e:
            raise ClientError("unreachable", str(e) or type(e).__name__) from e
        if r.status_code >= 400:
            try:
                err = r.json()["error"]
            except Exception:
                err = {"code": "http_error", "message": r.text[:200]}
            raise ClientError(err["code"], err["message"], r.status_code)
        return r.json()

    def get(self, path: str, **params) -> Any:
        return self.request("GET", path, params={k: v for k, v in params.items() if v is not None})

    def post(self, path: str, body: dict | None = None) -> Any:
        return self.request("POST", path, json=body or {})

    def put(self, path: str, body: dict | None = None) -> Any:
        return self.request("PUT", path, json=body or {})

    def close(self) -> None:
        self._http.close()
