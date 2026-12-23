# Copyright 2026 MSPbots.ai
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Async client for the Syncro REST API (v1)."""

import asyncio
import base64
import logging
import time
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from ._json import error_envelope
from .config import API_BASE_TEMPLATE

logger = logging.getLogger("syncro_mcp.api")

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_MAX_RETRIES = 2
_MAX_BACKOFF_SECONDS = 20.0
# Whole-call budget including retries; the gateway times a tool call out at 120s.
_CALL_BUDGET_SECONDS = 100.0

# One connection pool for the process. It never holds credentials: the
# Authorization header is built per request from the caller's own key, so
# sharing the pool across tenants is safe.
_shared_http_client: httpx.AsyncClient | None = None


class _RejectAllCookies(DefaultCookiePolicy):
    """Never store or send a cookie: the HTTP client is shared by every tenant."""

    def set_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False

    def return_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False


def _no_cookies() -> CookieJar:
    # A plain CookieJar: httpx uses it as is (an httpx.Cookies would be copied into a default jar).
    return CookieJar(policy=_RejectAllCookies())


def _get_shared_http_client() -> httpx.AsyncClient:
    global _shared_http_client
    if _shared_http_client is None:
        _shared_http_client = httpx.AsyncClient(cookies=_no_cookies(), timeout=_TIMEOUT)
    return _shared_http_client


# status_code -> (error code, retryable). 0 means no HTTP response at all
# (connection error or timeout).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def classify_status(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    if status_code >= 400:
        return "invalid_argument", False
    return "upstream_error", True


# A write that failed this way never reached the vendor; any other failure without an answer may have.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class SyncroError(Exception):
    """``write`` marks a failed change: it is never reported as retryable, except a 429 (nothing was done)."""

    def __init__(self, status_code: int, message: str, *, write: bool = False):
        self.status_code = status_code
        self.message = message
        self.write = write
        super().__init__(f"Syncro API error {status_code}: {message}")

    def to_envelope(self) -> str:
        code, retryable = classify_status(self.status_code)
        if self.write and self.status_code != 429:
            retryable = False
        return error_envelope(code, self.message, retryable)


def _write_error(status_code: int, *, sent: bool = True, detail: str = "") -> SyncroError:
    """The error for a change that got no clear answer. It is sent once and never again."""
    if not sent:
        return SyncroError(0, "Could not connect to Syncro. The request was not sent.", write=True)
    what = f"Syncro answered HTTP {status_code}" if status_code else "Syncro did not answer"
    if detail:
        what += f" ({detail[:300]})"
    return SyncroError(
        status_code,
        f"Result unknown: {what}. The change may already have been carried out. "
        "Check in Syncro first; do not run it again before that.",
        write=True,
    )


@dataclass(frozen=True)
class SyncroCredentials:
    subdomain: str
    api_key: str

    def __repr__(self) -> str:  # never leak the key into logs or tracebacks
        return f"SyncroCredentials(subdomain={self.subdomain!r}, api_key=<redacted>)"


class SyncroClient:
    """Thin wrapper over the Syncro API for one caller's key."""

    def __init__(self, credentials: SyncroCredentials, http_client: httpx.AsyncClient | None = None):
        self._credentials = credentials
        self._http = http_client
        self.subdomain = credentials.subdomain
        self.base_url = API_BASE_TEMPLATE.format(subdomain=credentials.subdomain)

    def _client(self) -> httpx.AsyncClient:
        return self._http or _get_shared_http_client()

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, body: Any = None) -> Any:
        return await self.request("POST", path, body={} if body is None else body)

    async def put(self, path: str, body: Any) -> Any:
        return await self.request("PUT", path, body=body)

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        *,
        json_body: Any = None,
        multipart_body: dict[str, Any] | None = None,
        strict_write: bool = False,
        headers: dict[str, str] | None = None,
        **_unused: Any,
    ) -> Any:
        """Generic call; spec-generated tools pass json_body and the spec path ("/customers").

        A change (anything but GET) is sent once: it is never re-sent, not even after a 429.
        strict_write (generated tools) also treats an empty or non-JSON answer to a change as result unknown.
        """
        if json_body is not None and body is None:
            body = json_body
        write = method != "GET"
        files = _multipart_files(multipart_body) if multipart_body is not None else None
        url = f"{self.base_url}/{path.strip('/')}"
        query = {k: _param_value(v) for k, v in (params or {}).items() if v is not None}
        # Bearer header rather than the api_key query parameter keeps the key
        # out of URLs and access logs.
        headers = {**(headers or {}), "Authorization": f"Bearer {self._credentials.api_key}", "Accept": "application/json"}
        started = time.monotonic()
        attempt = 0
        while True:
            t0 = time.monotonic()
            resp: httpx.Response | None = None
            error: SyncroError | None = None
            exc: Exception | None = None
            try:
                if files is not None:
                    resp = await self._client().request(method, url, params=query, files=files, headers=headers, follow_redirects=False)
                else:
                    resp = await self._client().request(method, url, params=query, json=body, headers=headers, follow_redirects=False)
                status = resp.status_code
            except httpx.TimeoutException as e:
                exc = e
                status, error = 0, SyncroError(0, f"Timed out calling Syncro ({method} {path})")
            except httpx.RequestError as e:
                exc = e
                status = 0
                error = SyncroError(0, f"Network error calling Syncro ({method} {path}): {type(e).__name__}")

            logger.info(
                "syncro_api method=%s path=%s status=%s ms=%d attempt=%d",
                method, path, status, (time.monotonic() - t0) * 1000, attempt,
            )

            # Only reads are retried. A write is sent once: after a timeout or a 5xx Syncro may already have done it,
            # and a 429 is reported so the caller decides.
            retryable = not write and (status == 429 or status == 0 or status >= 500)
            if retryable and attempt < _MAX_RETRIES:
                delay = _retry_delay(resp, attempt)
                if time.monotonic() - started + delay < _CALL_BUDGET_SECONDS:
                    attempt += 1
                    await asyncio.sleep(delay)
                    continue
            if error is not None:
                if write:
                    raise _write_error(0, sent=not isinstance(exc, _NOT_SENT)) from exc
                raise error
            assert resp is not None
            code = resp.status_code
            if write:
                if code == 429:
                    raise SyncroError(429, "Not carried out: Syncro is rate limiting. Wait a moment, then send it again.", write=True)
                if code >= 500 or code in (408, 425) or 300 <= code < 400:  # a redirect is never taken as confirmation
                    raise _write_error(code, detail=_error_message(resp, path) if code >= 400 else "redirect not followed")
                if code >= 400:
                    raise SyncroError(code, _error_message(resp, path), write=True)
                if code == 204 and strict_write:
                    return {"ok": True, "http_status": 204}
                data = _parse_body(resp)
                if strict_write and (data is None or (isinstance(data, dict) and set(data) == {"raw_response"})):
                    raise _write_error(code, detail="empty or non-JSON answer")  # not a usable confirmation
                return data
            if 300 <= code < 400:
                raise SyncroError(code, f"Syncro redirected the request (HTTP {code}); redirects are not followed.")
            if code >= 400:
                raise SyncroError(code, _error_message(resp, path))
            return _parse_body(resp)


def _multipart_files(parts: dict[str, Any]) -> list[tuple[str, Any]]:
    """Multipart fields as httpx `files`: a {"filename", "content_base64" or "text", "content_type"} object is a file part."""
    out: list[tuple[str, Any]] = []
    for key, v in parts.items():
        if isinstance(v, dict) and ("content_base64" in v or "text" in v):
            raw = base64.b64decode(v["content_base64"], validate=True) if "content_base64" in v else str(v["text"]).encode()
            out.append((key, (str(v.get("filename") or key), raw, str(v.get("content_type") or "application/octet-stream"))))
        elif v is not None:
            out.append((key, (None, str(v))))
    return out


def _param_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _retry_delay(resp: httpx.Response | None, attempt: int) -> float:
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), _MAX_BACKOFF_SECONDS))
            except ValueError:
                pass
    return min(float(2**attempt), _MAX_BACKOFF_SECONDS)


def _parse_body(resp: httpx.Response) -> Any:
    if not resp.content or not resp.content.strip():
        return None
    try:
        return resp.json()
    except ValueError:
        return {"raw_response": resp.text[:2000]}


def _error_message(resp: httpx.Response, path: str) -> str:
    fallback = f"Syncro returned HTTP {resp.status_code} for {path}"
    if resp.status_code == 401:
        return f"{fallback}: the API key was rejected (check X-Syncro-API-Key and X-Syncro-Subdomain)"
    try:
        payload = resp.json()
    except ValueError:
        text = resp.text.strip()
        return f"{fallback}: {text[:300]}" if text else fallback
    if isinstance(payload, dict):
        for key in ("message", "error", "errors"):
            value = payload.get(key)
            if isinstance(value, list):
                value = "; ".join(str(v) for v in value)
            elif isinstance(value, dict):
                value = "; ".join(f"{k} {v}" for k, v in value.items())
            if value:
                return f"{fallback}: {str(value)[:500]}"
    return fallback
