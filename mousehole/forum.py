"""The forum's REST API (docs/api.md in the mousehole repo)."""

import asyncio
import gzip
import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx

# Seconds before asking again when the forum isn't reached or breaks off, or its gateway answers for
# it. Short, since a member may be waiting on the answer.
RETRY_WAITS = (1, 3, 10)
# Seconds before work of the plugin's own that failed for all that is tried again.
PAUSE = 600
# What the forum's gateway answers for it while it restarts or doesn't answer in time.
AWAY = (502, 503, 504)
# The code for a request whose first sending, with the same key, isn't done yet.
IN_PROGRESS = "idempotency_in_progress"


class ForumError(Exception):
    """An error the forum answered with; `code` is what to act on, `message` is for people."""

    def __init__(self, status: int, code: str, message: str, details: dict[str, Any]):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    @property
    def passing(self) -> bool:
        """Whether it says nothing of what was asked for, which may be asked again later."""
        return self.status >= 500 or self.code == IN_PROGRESS


class Forum:
    def __init__(self, url: str, token: str, transport: httpx.AsyncBaseTransport | None = None):
        # Never through the proxy AstrBot or Windows sets: httpcore 1.0.9 keeps a proxy tunnel
        # whose TLS handshake failed as busy for good, so a short outage of the proxy fills the
        # pool and every call after it ends in PoolTimeout.
        self.http = httpx.AsyncClient(
            base_url=url.rstrip("/") + "/api/v1",
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            # At times the forum's line drops some connections whole: the next is worth more than a
            # long wait for one.
            timeout=httpx.Timeout(30, connect=10),
            trust_env=False,
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: dict[str, Any] | None = None,
        act_as: int | None = None,
        operator: int | None = None,
        key: str | None = None,
        compress: bool = False,
    ) -> Any:
        headers = {}
        if act_as is not None:
            headers["X-Act-As"] = f"qq:{act_as}"
        if operator is not None:
            headers["X-Operator"] = f"qq:{operator}"
        if method == "POST":
            # Done once however often it is sent, with a key of the caller's across restarts too.
            headers["Idempotency-Key"] = key or uuid4().hex
        content = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = json.dumps(body, ensure_ascii=False).encode()
            if compress:
                headers["Content-Encoding"] = "gzip"
                content = gzip.compress(content)
        for wait in (*RETRY_WAITS, None):
            try:
                res = await self.http.request(
                    method, path, content=content, params=params, headers=headers
                )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Never got there: safe to send again, whatever it asks.
                if wait is None:
                    raise
            except httpx.TransportError:
                # Maybe done but not answered. An edit would count twice; the others do not.
                if wait is None or method == "PATCH":
                    raise
            else:
                if not later(res) or wait is None:
                    break
            await asyncio.sleep(wait)
        if res.status_code == 204:
            return None
        if res.is_error:
            raise error_of(res)
        return res.json()

    async def stream(
        self, path: str, params: dict[str, Any], last_id: int
    ) -> AsyncIterator[tuple[int, str, Any]]:
        """Server-sent events as (id, type, data). The forum sends a comment every 20 seconds,
        so a minute without a line means the connection is gone."""
        headers = {"Last-Event-ID": str(last_id)}
        timeout = httpx.Timeout(10, read=60)
        async with self.http.stream(
            "GET", path, params=params, headers=headers, timeout=timeout
        ) as res:
            if res.is_error:
                await res.aread()
                raise error_of(res)
            event: dict[str, str] = {}
            async for line in res.aiter_lines():
                if line == "":
                    if "data" in event:
                        yield int(event["id"]), event["event"], json.loads(event["data"])
                    event = {}
                elif not line.startswith(":"):
                    name, _, value = line.partition(":")
                    event[name] = value.removeprefix(" ")


def later(res: httpx.Response) -> bool:
    """Whether the same request may be answered in a while: the forum restarts, or is still at it
    from the time before."""
    return res.status_code in AWAY or (res.status_code == 409 and error_of(res).code == IN_PROGRESS)


def error_of(res: httpx.Response) -> ForumError:
    try:
        data = res.json()
        error = data.pop("error")
        return ForumError(res.status_code, error["code"], error["message"], data)
    except (ValueError, KeyError, TypeError, AttributeError):
        return ForumError(res.status_code, "bad_response", res.text[:200], {})
