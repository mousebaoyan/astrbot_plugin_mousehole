import asyncio
from types import SimpleNamespace

import pytest
from conftest import BOT, GROUP, Script, message

from mousehole.archive import HISTORY_EVERY, ROUND, load
from mousehole.qq import QQ
from mousehole.sync import FULL_EVERY, Sync


async def test_six_hour_history_checks_do_not_delay_local_processing(setup, monkeypatch):
    calls = []

    async def history(group, before):
        calls.append(s.now)
        return []

    s = setup(Script(), history=history)
    s.archive.state["since"][str(GROUP)] = 0
    processing = []

    def due():
        processing.append(s.now)
        return False

    async def sleep(seconds):
        s.now += seconds
        if s.now > HISTORY_EVERY + ROUND:
            raise asyncio.CancelledError

    monkeypatch.setattr(s.archive, "due_round", due)
    monkeypatch.setattr("mousehole.archive.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await s.archive.work_batches()
    assert calls == [0, HISTORY_EVERY]
    assert processing[:3] == [0, ROUND, 2 * ROUND]


async def test_repair_cursor_survives_batch_processing_and_restart(setup):
    heard, missed, old = message(12, 1, "received"), message(11, 2, "missed"), message(2, 3)

    async def history(group, before):
        return [
            {
                "message_id": m.id,
                "user_id": m.user,
                "time": m.time,
                "message": m.segments,
                "self_id": BOT,
            }
            for m in (old, missed, heard)
        ]

    s = setup(Script(), history=history)
    s.now = message(13, 0).time
    s.archive.state["since"][str(GROUP)] = old.time
    s.archive.state["history_since"][str(GROUP)] = old.time
    await s.archive.add(GROUP, heard, BOT)
    s.archive.start_round(everything=True)
    for batch in s.archive.batches.glob("*.jsonl"):
        batch.unlink()
    # The pending batch was processed, so neither it nor pending can deduplicate the replay.
    resumed = setup(Script(), history=history)
    resumed.now = s.now
    assert await resumed.archive.catch_up()
    assert [m.id for m in load(resumed.archive.pending / f"{GROUP}.jsonl")] == [missed.id]
    assert resumed.archive.state["history_since"][str(GROUP)] == int(s.now) - 1


async def test_history_only_refreshes_images_that_actually_need_copying(setup):
    def image(url=None):
        return {"type": "image", "data": {"sub_type": 0, **({"url": url} if url else {})}}

    heard = message(12, 1, segments=[image("https://gchat.qpic.cn/received")])
    missed = message(11, 2, segments=[image()])
    old = message(2, 3)

    def onebot(m):
        return {
            "message_id": m.id,
            "user_id": m.user,
            "time": m.time,
            "message": m.segments,
            "self_id": BOT,
        }

    async def history(group, before):
        return [onebot(m) for m in (old, missed, heard)]

    refreshed = []

    async def refresh(group, mid):
        refreshed.append(mid)
        return onebot(missed) | {"message": [image("https://gchat.qpic.cn/repaired")]}

    s = setup(Script(), history=history, refresh=refresh)
    s.now = message(13, 0).time
    s.archive.state["since"][str(GROUP)] = old.time
    await s.archive.add(GROUP, heard, BOT)
    assert await s.archive.catch_up()
    assert refreshed == [missed.id]
    pending = load(s.archive.pending / f"{GROUP}.jsonl")
    assert all(all(m.uploads) for m in pending)


async def test_failed_history_does_not_advance_cursor_and_backs_off(setup, monkeypatch):
    calls = []

    async def history(group, before):
        calls.append(s.now)
        raise ConnectionError("offline")

    s = setup(Script(), history=history)
    s.archive.state["since"][str(GROUP)] = -1

    async def sleep(seconds):
        s.now += seconds
        if s.now > 3 * ROUND:
            raise asyncio.CancelledError

    monkeypatch.setattr("mousehole.archive.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await s.archive.work_batches()
    assert calls == [0, ROUND, 3 * ROUND]
    assert str(GROUP) not in s.archive.state["history_since"]


async def test_recovery_requests_an_early_check_but_offline_loops_make_no_calls(setup, monkeypatch):
    calls, online = [], [True]

    async def history(group, before):
        calls.append(s.now)
        return []

    s = setup(Script(), history=history, available=lambda: online[0])
    s.archive.state["since"][str(GROUP)] = -1

    async def sleep(seconds):
        s.now += seconds
        if s.now == ROUND:
            online[0] = False
        elif s.now == 3 * ROUND:
            online[0] = True
            s.archive.request_history()
        elif s.now > 4 * ROUND:
            raise asyncio.CancelledError

    monkeypatch.setattr("mousehole.archive.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await s.archive.work_batches()
    assert calls == [0, 3 * ROUND]


async def test_member_sync_runs_every_six_hours_and_on_recovery(monkeypatch):
    now, calls = [0], []

    class Forum:
        async def call(self, *args):
            calls.append(now[0])
            return {"items": []}

    sync = Sync(Forum(), None, clock=lambda: now[0])

    async def sleep(seconds):
        now[0] += seconds
        if now[0] == FULL_EVERY + 120:
            sync.request_full()
        if now[0] > FULL_EVERY + 180:
            raise asyncio.CancelledError

    monkeypatch.setattr("mousehole.sync.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await sync.run()
    assert calls == [0, FULL_EVERY, FULL_EVERY + 120]


async def test_heartbeat_blocks_remote_reads_until_recovery_wait(monkeypatch):
    now, calls = [0], []

    async def call(action, **params):
        calls.append(action)
        return {"online": True}

    bot = SimpleNamespace(call_action=call, _wsr_api_clients={"123": object()})
    platform = SimpleNamespace(bot=bot, meta=lambda: SimpleNamespace(name="aiocqhttp", id="p"))
    qq = QQ(SimpleNamespace(get_insts=lambda: [platform]), "p")
    monkeypatch.setattr("mousehole.qq.time.monotonic", lambda: now[0])
    # Reloading an already online plugin must not repeat its startup sweep at the first heartbeat.
    assert not qq.observe({"meta_event_type": "heartbeat", "status": {"online": True}})
    assert qq.ready()
    qq.observe({"meta_event_type": "heartbeat", "status": {"online": False}})
    with pytest.raises(ConnectionError):
        await qq.call("get_group_member_list", group_id=GROUP)
    await qq.online()
    assert qq.observe({"meta_event_type": "lifecycle", "sub_type": "connect"})
    assert not qq.ready()
    now[0] = 60
    assert qq.ready()
    await qq.call("get_group_member_list", group_id=GROUP)
    assert calls == ["get_status", "get_group_member_list"]
    assert not qq.observe({"meta_event_type": "heartbeat", "status": {"online": True}})
    # A quick reconnect need not be preceded by an offline heartbeat.
    assert qq.observe({"meta_event_type": "lifecycle", "sub_type": "connect"})
    assert not qq.ready()
