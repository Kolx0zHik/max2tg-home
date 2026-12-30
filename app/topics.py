"""Explicit one-to-one MAX chat / Telegram forum routes."""
import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from telegram.error import TelegramError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Route:
    chat: int
    name: str
    topic: int | str
    replies: bool
    direct: bool


def _integer(value):
    return type(value) is int and value != 0 and -(2**63) <= value < 2**63


class Topics:
    def __init__(self, path, group, chats, excluded=None):
        config = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        self.group = int(group)
        if config["telegram_chat_id"] != self.group or self.group >= 0:
            raise ValueError("routes.yml: wrong Telegram group")
        self.routes = {}
        self.lock = asyncio.Lock()
        self.path = Path(path).with_name(f"topics-{self.group}.json")
        self.access_path = self.path.with_name(f"senders-{self.group}.json")
        ids = json.loads(self.access_path.read_text()) if self.access_path.exists() else []
        if not isinstance(ids, list) or not all(_integer(i) and i > 0 for i in ids):
            raise ValueError("Invalid Telegram sender list")
        self.senders = set(ids)
        # A persisted list, including an empty one after /revoke, closes enrollment.
        self.pair_only_member = (config.get("pair_only_member") is True
                                 and not self.access_path.exists())
        saved = json.loads(self.path.read_text()) if self.path.exists() else {}
        if not isinstance(saved, dict):
            raise ValueError("Invalid topic state")
        self.bound = {}
        for item in config["routes"]:
            route = Route(item["max_chat_id"], item["name"], item["telegram_topic_id"],
                          item.get("reply_enabled", False), item.get("direct_enabled", False))
            if (not _integer(route.chat) or route.chat in self.routes
                    or not isinstance(route.name, str) or not 1 <= len(route.name.strip()) <= 128
                    or type(route.replies) is not bool or type(route.direct) is not bool):
                raise ValueError("Invalid or duplicate MAX route")
            self.routes[route.chat] = route
            topic = route.topic
            if topic in ("bind", "auto"):
                if str(route.chat) not in saved:
                    continue
                topic = saved[str(route.chat)]
            self._check(route.chat, topic)
            self.bound[route.chat] = topic
        allowed = {int(i) for i in (chats or "").split(",") if i.strip()}
        blocked = {int(i) for i in (excluded or "").split(",") if i.strip()}
        if not self.routes or allowed != self.routes.keys() or blocked & allowed:
            raise ValueError("routes.yml must match MAX_CHAT_IDS and exclusions")

    def _check(self, chat, topic):
        if not _integer(topic) or topic <= 1:
            raise ValueError("Expected a non-General forum topic")
        if topic in self.bound.values() or chat in self.bound:
            raise ValueError("Route or topic already assigned")

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(self.bound, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    async def bind(self, chat, topic):
        async with self.lock:
            if self.routes[chat].topic != "bind":
                raise ValueError("Static or automatic route")
            if self.bound.get(chat) == topic and topic is not None:
                return
            self._check(chat, topic)
            self.bound[chat] = topic
            try:
                self._save()
            except BaseException:
                del self.bound[chat]
                raise

    async def start(self, bot):
        if not (await bot.get_chat(self.group)).is_forum:
            raise ValueError("TG_CHAT_ID must be a forum")
        for route in self.routes.values():
            if route.topic == "auto" and route.chat not in self.bound:
                # Persist intent before the API call. Never repeat an uncertain creation.
                self.bound[route.chat] = "pending"
                self._save()
                created = await bot.create_forum_topic(self.group, route.name)
                del self.bound[route.chat]
                self._check(route.chat, created.message_thread_id)
                self.bound[route.chat] = created.message_thread_id
                self._save()
        log.info("Forum routes ready: %d bound, %d waiting", len(self.bound),
                 len(self.routes) - len(self.bound))

    def _save_senders(self, updated):
        tmp = self.access_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(updated)), encoding="utf-8")
        os.replace(tmp, self.access_path)
        self.senders = updated
        self.pair_only_member = False

    async def _pair(self, bot, uid):
        async with self.lock:
            if not self.pair_only_member:
                return uid in self.senders
            admins = await bot.get_chat_administrators(self.group)
            owners = [m.user.id for m in admins if m.status == "creator" and not m.user.is_bot]
            count = await bot.get_chat_member_count(self.group)
            if count != 3 or len(owners) != 1 or uid in (owners[0], bot.id):
                self._save_senders(set())
                log.warning("Automatic pairing cancelled: unexpected group composition")
                return False
            self._save_senders({uid})
            log.info("Paired sole additional group member")
            return True

    async def authorized(self, message, bot, *, owner_only=True):
        user = message.from_user
        if (message.chat_id != self.group or not message.is_topic_message
                or not message.message_thread_id or message.message_thread_id <= 1
                or message.sender_chat or not user or user.is_bot):
            return False
        try:
            member = await bot.get_chat_member(self.group, user.id)
            if member.user.id != user.id:
                return False
            if member.status == "creator":
                return True
            if owner_only or member.status not in ("member", "administrator"):
                return False
            return user.id in self.senders or (self.pair_only_member and await self._pair(bot, user.id))
        except (TelegramError, OSError):
            log.warning("Cannot verify forum membership; request denied")
            return False

    async def access_command(self, update, context):
        message = update.message
        if not message or not await self.authorized(message, context.bot):
            return
        parent = message.reply_to_message
        target = parent.from_user if parent else None
        grant = message.text.split()[0].split("@")[0].lower() == "/allow"
        if (not target or target.is_bot or parent.sender_chat or parent.chat_id != self.group
                or parent.message_thread_id != message.message_thread_id
                or target.id == message.from_user.id or parent.forum_topic_created):
            await message.reply_text("Ответьте командой на сообщение участника в этой теме.")
            return
        try:
            if grant:
                member = await context.bot.get_chat_member(self.group, target.id)
                if member.user.id != target.id or member.status not in ("member", "administrator"):
                    await message.reply_text("Участник недоступен. Доступ не изменён.")
                    return
            async with self.lock:
                updated = self.senders | {target.id} if grant else self.senders - {target.id}
                self._save_senders(updated)
        except (OSError, TelegramError):
            log.warning("Cannot update forum senders")
            await message.reply_text("Не удалось изменить доступ.")
            return
        status = "разрешена" if grant else "запрещена"
        await message.reply_text(f"{target.full_name}: отправка в MAX через подключённый аккаунт "
                                 f"{status} во всех темах с обратной отправкой.", disable_notification=True)

    async def bind_command(self, update, context):
        message = update.message
        if not message or not await self.authorized(message, context.bot):
            return
        try:
            number, = context.args
            route = dict(enumerate(self.routes.values(), 1))[int(number)]
            await self.bind(route.chat, message.message_thread_id)
        except (ValueError, KeyError):
            text = "Проверьте номер чата. Уже назначенные темы и чаты нельзя переназначить командой."
        except OSError:
            log.exception("Cannot save topic mapping")
            text = "Не удалось сохранить привязку."
        else:
            text = f"Тема привязана к MAX: {route.name}"
        await message.reply_text(text, disable_notification=True)

    async def reply_target(self, message, bot):
        if not message or message.chat_id != self.group:
            return None
        parent = message.reply_to_message
        # Telegram may attach the topic creation service message to a plain post.
        direct = parent is None or (
            parent.chat_id == self.group and getattr(parent, "forum_topic_created", None)
            and parent.message_id == message.message_thread_id
        )
        if not direct and (not parent.from_user or parent.from_user.id != bot.id
                           or parent.chat_id != self.group or parent.message_thread_id != message.message_thread_id):
            return None
        if (message.text or getattr(message, "caption", None) or "").lstrip().startswith("/"):
            return None
        for chat, topic in self.bound.items():
            route = self.routes[chat]
            if topic == message.message_thread_id and route.replies and (not direct or route.direct):
                if await self.authorized(message, bot, owner_only=False):
                    return route
                break
        return None
