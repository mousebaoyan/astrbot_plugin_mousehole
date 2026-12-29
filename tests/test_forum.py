import asyncio

import httpx
import pytest

from mousehole import forum as forum_module
from mousehole.archive import unavailable
from mousehole.forum import IN_PROGRESS, Forum


@pytest.fixture
def waits(monkeypatch):
    monkeypatch.setattr(forum_module, "RETRY_WAITS", (0, 0))


def forum(*troubles):
    """A fake forum answering with these in turn, then 200; keeps the methods and keys sent."""
    sent, left = [], list(troubles)

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.headers.get("Idempotency-Key")))
        trouble = left.pop(0) if left else 200
        if trouble == IN_PROGRESS:
            error = {"code": IN_PROGRESS, "message": "同一请求正在处理"}
            return httpx.Response(409, json={"error": error})
        if isinstance(trouble, int):
            return httpx.Response(trouble, json={"ok": True})
        raise trouble

    return Forum("http://forum.test", "t", httpx.MockTransport(handle)), sent


async def test_a_forum_restarting_is_asked_again(waits):
    f, sent = forum(httpx.ConnectError("refused"), 502)
    assert await f.call("POST", "/tags", body={}) == {"ok": True}
    assert [method for method, _ in sent] == ["POST"] * 3


async def test_what_may_have_been_done_is_sent_again_under_the_same_key_but_no_edit_is(waits):
    f, sent = forum(httpx.ReadError("reset"))
    assert await f.call("POST", "/threads", key="k") == {"ok": True}
    assert sent == [("POST", "k")] * 2
    f, sent = forum(httpx.ReadError("reset"))
    assert await f.call("POST", "/tags", body={}) == {"ok": True}
    [(_, first), (_, second)] = sent
    assert first is not None and first == second
    f, sent = forum(httpx.ReadError("reset"))
    assert await f.call("GET", "/threads") == {"ok": True}
    f, sent = forum(httpx.ReadError("reset"))
    with pytest.raises(httpx.ReadError):
        await f.call("PATCH", "/posts/1", body={})


async def test_one_still_being_done_from_the_time_before_is_waited_for(waits):
    f, sent = forum(httpx.ReadTimeout(""), IN_PROGRESS)
    assert await f.call("POST", "/threads", key="k") == {"ok": True}
    assert len(sent) == 3
    f, sent = forum(*[IN_PROGRESS] * 3)
    with pytest.raises(forum_module.ForumError) as raised:
        await f.call("POST", "/threads", key="k")
    # The segment it is for is kept, not dropped.
    assert unavailable(raised.value)


async def test_the_forum_down_for_long_fails_in_the_end(waits):
    f, sent = forum(503, 503, 503)
    with pytest.raises(forum_module.ForumError):
        await f.call("GET", "/boards")
    assert len(sent) == 3


async def test_the_forum_is_called_directly_whatever_proxy_astrbot_sets(monkeypatch, waits):
    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}')
        await writer.drain()
        writer.close()

    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    site = await asyncio.start_server(answer, "127.0.0.1", 0)
    proxy = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}")
    # One letting 127.0.0.1 past the proxy would pass this however Forum is made.
    monkeypatch.setenv("no_proxy", "")
    f = Forum(f"http://127.0.0.1:{site.sockets[0].getsockname()[1]}", "t")
    assert await f.call("GET", "/boards") == {"ok": True}
    await f.close()
    site.close()
    proxy.close()
