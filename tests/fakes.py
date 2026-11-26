"""Fake requests session: routes by URL, records calls, no network."""

from __future__ import annotations

import json

import requests


class FakeResponse:
    def __init__(self, status_code=200, body=None, lines=None, headers=None):
        self.status_code = status_code
        self._body = body
        self._lines = lines or []
        self.headers = headers or {}

    def json(self):
        return self._body

    def iter_lines(self):
        for item in self._lines:
            yield json.dumps(item).encode() if isinstance(item, dict) else item

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, routes):
        # routes: url -> FakeResponse | list[FakeResponse] (served in order)
        self.routes = routes
        self.calls = []

    def post(self, url, data=None, params=None, headers=None, stream=False, timeout=None):
        return self.get(url, params=params, headers=headers, stream=stream, data=data)

    def get(self, url, params=None, headers=None, stream=False, timeout=None, data=None):
        self.calls.append(
            {"url": url, "params": params or {}, "headers": headers or {}, "data": data}
        )
        route = self.routes.get(url)
        if route is None:
            return FakeResponse(404)
        if isinstance(route, list):
            return route.pop(0) if len(route) > 1 else route[0]
        return route
