"""Messages due at a set time of day go a random few minutes after it (design §2)."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from conftest import Script, defaults

from mousehole.bounties import Bounties
from mousehole.forum import Forum
from mousehole.polls import Polls
from mousehole.weekly import Weekly

OFFSETS = [0, 250]


def drawn(monkeypatch, offset):
    """Draws `offset` and keeps what each draw was asked between."""
    asked = []

    def uniform(low, high):
        asked.append((low, high))
        return offset

    monkeypatch.setattr("random.uniform", uniform)
    return asked


@pytest.mark.parametrize("offset", OFFSETS)
@pytest.mark.parametrize("kind", [Bounties, Polls])
async def test_bounties_and_polls_go_minutes_after_eight(tmp_path, monkeypatch, kind, offset):
    asked = drawn(monkeypatch, offset)
    eight = datetime(2026, 10, 18, 20).timestamp()
    now = {"t": eight - 120}
    rounds = []

    async def sleep(seconds):
        now["t"] += seconds

    async def one_round():
        rounds.append(now["t"])
        if len(rounds) == 2:
            raise asyncio.CancelledError

    evening = kind(
        Forum("https://bbs.test", "t", transport=httpx.MockTransport(lambda r: None)),
        SimpleNamespace(),
        SimpleNamespace(groups=set()),
        tmp_path / "state.json",
        groups=[],
        templates=defaults("bounty" if kind is Bounties else "polls"),
        site="https://bbs.test",
        clock=lambda: now["t"],
        sleep=sleep,
    )
    evening.round = one_round
    with pytest.raises(asyncio.CancelledError):
        await evening.run()
    # Tonight a while after eight, then tomorrow a while after eight again.
    assert rounds == [eight + offset, eight + 86400 + offset]
    assert asked == [(0, 600), (0, 600)]


@pytest.mark.parametrize("offset", OFFSETS)
async def test_the_weekly_poster_goes_minutes_after_sunday_eight(tmp_path, monkeypatch, offset):
    asked = drawn(monkeypatch, offset)
    sunday = datetime(2026, 10, 18, 20).timestamp()
    now = {"t": sunday - 120}
    posted = []

    async def sleep(seconds):
        now["t"] += seconds

    async def post():
        posted.append(now["t"])
        if len(posted) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("mousehole.weekly.asyncio.sleep", sleep)
    weekly = Weekly(
        None,
        None,
        None,
        tmp_path / "weekly.json",
        groups=[],
        site="https://bbs.test",
        render=None,
        clock=lambda: now["t"],
    )
    weekly.post = post
    with pytest.raises(asyncio.CancelledError):
        await weekly.run()
    # Once at start, for a week missed while down; then a while after eight.
    assert posted == [sunday - 120, sunday + offset]
    assert asked == [(0, 600)]


@pytest.mark.parametrize("offset", OFFSETS)
@pytest.mark.parametrize("missed", [False, True])
async def test_the_summary_goes_minutes_after_nine_unless_it_was_missed(
    setup, monkeypatch, offset, missed
):
    asked = drawn(monkeypatch, offset)
    s = setup(Script())
    nine = datetime(2026, 10, 16, 9).timestamp()
    s.archive.state["summary"] = nine - 86400 - (3600 if missed else 0)
    s.now = nine - 120
    sent = []

    async def sleep(seconds):
        s.now += seconds

    async def send_summary():
        sent.append(s.now)
        raise asyncio.CancelledError  # Stops the loop after its first summary.

    monkeypatch.setattr("mousehole.archive.asyncio.sleep", sleep)
    s.archive.send_summary = send_summary
    with pytest.raises(asyncio.CancelledError):
        await s.archive.send_summaries()
    if missed:
        # Yesterday's went missing: it goes now, without waiting.
        assert (sent, asked) == ([nine - 120], [])
    else:
        assert (sent, asked) == ([nine + offset], [(0, 600)])
