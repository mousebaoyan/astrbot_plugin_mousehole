"""AstrBot entry: listens to NapCat's events and runs the plugin's background work."""

import asyncio
from collections.abc import Coroutine
from functools import partial
from typing import Any

import httpx
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .mousehole.answers import Answers
from .mousehole.archive import Archive, Message, Tuning, plain
from .mousehole.bounties import Bounties
from .mousehole.cards import Cards
from .mousehole.events import Events
from .mousehole.forum import Forum, ForumError
from .mousehole.llm import LLM, Embedder, Reranker, Settings
from .mousehole.login import login, wants_login
from .mousehole.polls import Polls
from .mousehole.qq import QQ, fill
from .mousehole.similar import Index
from .mousehole.suggest import Suggest
from .mousehole.summaries import Summaries
from .mousehole.sync import Sync
from .mousehole.weekly import Weekly
from .mousehole.welcome import Welcome

NAME = "astrbot_plugin_mousehole"
START_RETRY = 60
# Messages a page of a group's history holds, read back for those missed.
HISTORY_PAGE = 100


class Mousehole(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.forum: Forum | None = None
        self.llm: LLM | None = None
        self.summary_llm: LLM | None = None
        self.embedder: Embedder | None = None
        self.reranker: Reranker | None = None
        self.archive: Archive | None = None
        self.suggest: Suggest | None = None
        self.summaries: Summaries | None = None
        self.tasks: list[asyncio.Task] = []

    async def initialize(self) -> None:
        c = self.config
        if not c["token"]:
            logger.warning("鼠洞插件：没有填论坛的 token，插件不工作")
            return
        data = StarTools.get_data_dir(NAME)
        self.forum = Forum(c["forum_url"], c["token"])
        self.qq = QQ(self.context.platform_manager, c["platform_id"])
        self.sync = Sync(self.forum, self.qq, members=c["sync_members"], available=self.qq.ready)
        self.archive_groups = {int(g) for g in c["archive"]["groups"]}
        e, m = c["embedding"], c["llm"]
        if c["archive"]["enabled"] and not all(
            (m["base_url"], m["model"], e["base_url"], e["model"])
        ):
            # The rest of the plugin works on; only archiving waits for its settings.
            logger.error("鼠洞插件：自动收录要填好大模型和嵌入模型的地址和模型，现在不收录")
        elif c["archive"]["enabled"]:
            # Off AstrBot's proxy, as the forum is (Forum).
            self.llm = LLM(Settings.of(m), trust_env=False)
            self.embedder = Embedder(e["base_url"], e["api_key"], e["model"], trust_env=False)
            index = Index(
                self.forum,
                self.embedder.embed,
                f"{e['base_url']} {e['model']}",
                data / "threads.npz",
                e["min_similarity"],
            )
            self.archive = Archive(
                self.forum,
                self.llm.complete,
                index,
                data=data,
                prefixes=self.context.get_config()["wake_prefix"],
                site=c["forum_url"],
                templates=c["archive"],
                notify=self.qq.send_group if c["archive"]["notify"] else None,
                history=self.history,
                refresh=self.refresh_message,
                available=self.qq.ready,
                tuning=Tuning.of(c),
            )
            if c["archive"]["suggest"]:
                self.reranker = Reranker(
                    m["base_url"], m["api_key"], m["rerank_model"], trust_env=False
                )
                self.suggest = Suggest(
                    self.forum,
                    # Without thinking: on the replays as good, in a fifth of the time.
                    partial(self.llm.complete, think=False),
                    self.reranker.rerank,
                    index,
                    self.qq.send_group,
                    site=c["forum_url"],
                    templates=c["archive"],
                    prefixes=self.context.get_config()["wake_prefix"],
                )
        s = c["summary"]
        if s["enabled"] and not (s["base_url"] and s["model"]):
            logger.error("鼠洞插件：AI 总结要在它的配置里填好大模型的地址和模型，现在不写总结")
        elif s["enabled"]:
            self.summary_llm = LLM(Settings.of(s), trust_env=False)
            self.summaries = Summaries(self.forum, self.summary_llm.complete)
        lottery = c["lottery"]
        self.events = Events(
            self.forum,
            self.qq,
            self.sync,
            data / "state.json",
            lottery=[int(g) for g in lottery["groups"]] if lottery["enabled"] else None,
            badges=c["badges"]["enabled"],
            bio=c["push_bio"],
            archive=self.archive,
            site=c["forum_url"],
            lottery_templates=lottery,
            badge_template=c["badges"]["template"],
        )
        self.weekly = (
            Weekly(
                self.forum,
                self.qq,
                self.sync,
                data / "weekly.json",
                groups=[int(g) for g in c["weekly"]["groups"]],
                site=c["forum_url"],
            )
            if c["weekly"]["enabled"]
            else None
        )
        self.answers = (
            Answers(
                self.forum,
                self.qq,
                self.sync,
                data / "answers.json",
                template=c["answers"]["template"],
                site=c["forum_url"],
            )
            if c["answers"]["enabled"]
            else None
        )
        bounty = c["bounty"]
        self.bounties = (
            Bounties(
                self.forum,
                self.qq,
                self.sync,
                data / "bounties.json",
                groups=[int(g) for g in bounty["groups"]],
                templates=bounty,
                site=c["forum_url"],
            )
            if bounty["enabled"]
            else None
        )
        polls = c["polls"]
        self.polls = (
            Polls(
                self.forum,
                self.qq,
                self.sync,
                data / "polls.json",
                groups=[int(g) for g in polls["groups"]],
                templates=polls,
                site=c["forum_url"],
            )
            if polls["enabled"]
            else None
        )
        welcome = c["welcome"]
        self.welcome = (
            Welcome(
                self.qq,
                self.sync,
                groups=[int(g) for g in welcome["groups"]],
                template=welcome["template"],
                site=c["forum_url"],
            )
            if welcome["enabled"]
            else None
        )
        self.cards = (
            Cards(self.forum, self.qq, site=c["forum_url"], templates=c["cards"])
            if c["cards"]["enabled"]
            else None
        )
        self.spawn(self.start())
        # When AstrBot starts, plugins load before the platforms; installed or reloaded later,
        # the platform is already there.
        if self.qq.found():
            self.listen()

    def spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        task.add_done_callback(stopped)
        self.tasks.append(task)

    async def start(self) -> None:
        # Groups are known before any event or message is acted on, even if the forum is down
        # as AstrBot starts.
        while True:
            try:
                await self.sync.refresh_groups()
                break
            except (ForumError, httpx.HTTPError) as e:
                logger.warning("鼠洞插件：连不上论坛（%s），%d 秒后再试", e, START_RETRY)
                await asyncio.sleep(START_RETRY)
        self.spawn(self.sync.run())
        if self.events.types:
            self.spawn(self.events.run())
        if self.archive:
            self.spawn(self.archive.run())
        if self.suggest:
            self.spawn(self.suggest.run())
        if self.summaries:
            self.spawn(self.summaries.run())
        if self.weekly:
            self.spawn(self.weekly.run())
        if self.answers:
            self.spawn(self.answers.run())
        if self.bounties:
            self.spawn(self.bounties.run())
        if self.polls:
            self.spawn(self.polls.run())
        if self.welcome:
            self.spawn(self.welcome.run())

    async def history(
        self, group: int, before: int | None, *, resources: bool = False, count: int = HISTORY_PAGE
    ) -> list[dict]:
        """A page of the group's history from NapCat, up to the message `before` or the latest."""
        params = {
            "group_id": str(group),
            "count": count,
            "disable_get_url": not resources,
            "parse_mult_msg": False,
            "quick_reply": True,
        }
        if before is not None:
            # NapCat reads on from `message_seq` to the newer messages unless reversed.
            params |= {"message_seq": str(before), "reverse_order": True}
        return (await self.qq.call("get_group_msg_history", **params))["messages"]

    async def refresh_message(self, group: int, message: int) -> dict | None:
        page = await self.history(group, message, resources=True, count=1)
        return next((r for r in page if r["message_id"] == message), None)

    @filter.on_platform_loaded()
    async def on_platform_loaded(self):
        if self.forum and self.qq.found():
            self.listen()

    def listen(self) -> None:
        # AstrBot's session allowlist runs before any plugin and would drop the private messages
        # of members not on it, so these come straight from aiocqhttp.
        if self.config["login"]:
            self.qq.platform().bot.subscribe("message.private", self.on_private)
        self.qq.platform().bot.subscribe("meta_event", self.on_meta)

    async def on_meta(self, raw: dict) -> None:
        if self.qq.observe(raw):
            self.sync.request_full()
            if self.archive:
                self.archive.request_history()

    async def on_private(self, raw: dict) -> None:
        text = plain(raw["message"])
        if not wants_login(text):
            return
        try:
            replies = self.config["login_replies"]
            site = self.config["forum_url"]
            await self.qq.reply(raw, await login(self.forum, raw["user_id"], text, replies, site))
        except Exception:
            logger.exception("Replying to a private login failed")

    async def terminate(self) -> None:
        if self.forum and self.qq.found():
            self.qq.platform().bot.unsubscribe("message.private", self.on_private)
            self.qq.platform().bot.unsubscribe("meta_event", self.on_meta)
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for client in (self.forum, self.llm, self.summary_llm, self.embedder, self.reranker):
            if client:
                await client.close()

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_event(self, event: AstrMessageEvent):
        raw = event.message_obj.raw_message
        if self.forum is None or event.platform_meta.id != self.qq.platform().meta().id:
            return
        if raw["post_type"] == "notice":
            await self.on_notice(raw)
        elif raw["post_type"] == "message" and raw["message_type"] == "private":
            # Answered in on_private; here only kept from AstrBot's chat model.
            if self.config["login"] and wants_login(plain(raw["message"])):
                event.stop_event()
        elif raw["post_type"] == "message" and raw["group_id"] in self.sync.groups:
            group = raw["group_id"]
            self.sync.saw(group, raw["user_id"], raw["time"])
            at_bot = any(
                s["type"] == "at" and str(s["data"]["qq"]) == str(raw["self_id"])
                for s in raw["message"]
            )
            if self.config["login"] and at_bot and plain(raw["message"]).strip().startswith("登录"):
                event.stop_event()
                private = self.config["login_replies"]["private"]
                await self.qq.reply(raw, fill(private, forum=self.config["forum_url"]))
            # Last: copying its pictures to the forum takes a moment.
            if self.archives(group):
                if self.suggest:
                    self.suggest.add(group, Message.from_onebot(raw), raw["self_id"])
                await self.archive.add(group, Message.from_onebot(raw), raw["self_id"])
            if self.cards:
                await self.cards.saw(raw)

    async def on_notice(self, raw: dict) -> None:
        if self.welcome and raw["notice_type"] == "group_increase":
            self.welcome.joined(raw["group_id"], raw["user_id"], raw["self_id"])
        if raw["notice_type"] != "group_recall":
            await self.sync.notice(raw)
            return
        # Admins taking back others' messages are not followed (design §8.7).
        if self.archives(raw["group_id"]) and raw["operator_id"] == raw["user_id"]:
            self.archive.recall(raw["group_id"], raw["message_id"])

    def archives(self, group: int) -> bool:
        if self.archive is None or group not in self.sync.groups:
            return False
        return not self.archive_groups or group in self.archive_groups


def stopped(task: asyncio.Task) -> None:
    # The loops run till the plugin stops and log their own errors. One that raised anyway has
    # stopped its part of the plugin, unseen otherwise: the task is kept till then.
    if not task.cancelled() and task.exception():
        logger.error("%s stopped", task.get_coro().__qualname__, exc_info=task.exception())
