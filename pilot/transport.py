"""Small JSON client. Keep credentials on their intended host and out of errors."""

import json
from http.client import HTTPException
from urllib import error, parse, request


class ReviewError(Exception):
    """Messages are fixed by the controller and safe to show in CI."""


class RequestError(ReviewError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Upstream HTTP {status}")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def endpoint(url):
    parts = parse.urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
    ):
        raise ReviewError("Expected a trusted HTTPS endpoint")
    return url.rstrip("/")


def send(method, url, headers, data=None, *, timeout=10, limit=4_000_000):
    body = None if data is None else json.dumps(data).encode()
    try:
        req = request.Request(
            url, body, {"Content-Type": "application/json", **headers}, method=method
        )
        with request.build_opener(NoRedirect).open(req, timeout=timeout) as response:
            if response.status == 204:
                return None
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ReviewError("Upstream response exceeds the size limit")
            return json.loads(raw)
    except error.HTTPError as exc:
        exc.close()
        raise RequestError(exc.code) from None
    except (OSError, ValueError, HTTPException, RecursionError) as exc:
        raise ReviewError("Upstream unavailable or invalid JSON") from exc


class GitHub:
    def __init__(self, token, repo):
        if not token:
            raise ReviewError("Missing GitHub token")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self.root = "https://api.github.com/repos/" + repo

    def get(self, path):
        return send("GET", self.root + path, self.headers)

    def write(self, method, path, data, *, timeout=10):
        return send(method, self.root + path, self.headers, data, timeout=timeout)
