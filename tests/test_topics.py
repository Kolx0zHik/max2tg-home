import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest
from telegram.error import TelegramError

from app.topics import Topics
from app.max_listener import create_max_client
from app.tg_handler import _topic_reply, _with_sender_prefix
from app.tg_sender import TelegramSender


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "routes.yml"
    path.write_text("""telegram_chat_id: -1001
routes:
  - {name: First, max_chat_id: -10, telegram_topic_id: 17, reply_enabled: true, direct_enabled: true}
  - {name: Second, max_chat_id: -20, telegram_topic_id: bind}
""")
    return path


def load(path):
    return Topics(path, "-1001", "-10,-20")


@pytest.mark.parametrize("name, expected", [("Анна", "Анна"), ("42", "Неизвестный отправитель"),
                                             (None, "Неизвестный отправитель")])
async def test_topic_header(config, name, expected):
    dest = AsyncMock()
    root = NS(in_topic=lambda topic: dest if topic == 17 else None)
    client = create_max_client("token", "device", root, "-10,-20", topics=load(config))
    msg = NS(chat_id=-10, sender_id=42, is_self=False, text="тест", attaches=[], link=None)
    with patch("app.max_listener.ContactResolver.resolve_user", return_value=name):
        await client._on_message_cb(msg)
    dest.send.assert_awaited_once_with(f"💬 <b>{expected}</b>\nтест", reply_markup=None)


async def test_bind(config):
    topics = load(config)
    with pytest.raises(ValueError):
        await topics.bind(-20, 17)
    await topics.bind(-20, 31)
    assert load(config).bound == {-10: 17, -20: 31}
    with pytest.raises(ValueError):
        await load(config).bind(-20, 32)


async def test_auto(config):
    config.write_text(config.read_text().replace("bind", "auto"))
    bot = AsyncMock()
    bot.get_chat.return_value = NS(is_forum=True)
    bot.create_forum_topic.return_value = NS(message_thread_id=40)
    await load(config).start(bot)
    await load(config).start(bot)
    bot.create_forum_topic.assert_awaited_once_with(-1001, "Second")
    assert load(config).bound[-20] == 40


@pytest.mark.parametrize("topic", ["17", "1", "-10", "0", "true", "none"])
def test_invalid(config, topic):
    config.write_text(config.read_text().replace("bind", topic))
    with pytest.raises(ValueError):
        load(config)


async def test_scoped_delivery():
    root = TelegramSender.__new__(TelegramSender)
    root._bot = AsyncMock()
    root._chat_id = "-1001"
    a, b = root.in_topic(17), root.in_topic(31)
    await asyncio.gather(a.send("a"), b.send_photo(b"x"), root.send("notification"),
                         a.send_poll("?", ["a", "b"]), b.send_document(b"y"))
    calls = root.bot.send_message.await_args_list
    assert {c.kwargs["text"]: c.kwargs["message_thread_id"] for c in calls} == {"a": 17, "notification": None}
    assert root.bot.send_photo.await_args.kwargs["message_thread_id"] == 31
    assert root.bot.send_document.await_args.kwargs["message_thread_id"] == 31
    assert root.bot.send_poll.await_args.kwargs["message_thread_id"] == 17


@pytest.mark.parametrize("case", ["ok", "member", "anonymous", "wrong_chat", "wrong_topic",
                                  "ordinary", "not_bot", "readonly", "api_error", "root",
                                  "command", "general", "disabled", "reply"])
async def test_replies(config, case):
    if case == "disabled":
        config.write_text(config.read_text().replace(", direct_enabled: true", ""))
    topics = load(config)
    await topics.bind(-20, 31)
    bot = NS(id=5, get_chat_member=AsyncMock())
    owner = NS(id=4, is_bot=False, full_name="Owner")
    bot.get_chat_member.return_value = NS(user=owner, status="member" if case == "member" else "creator")
    if case == "api_error":
        bot.get_chat_member.side_effect = TelegramError("unavailable")
    thread = 31 if case == "readonly" else 17
    parent = NS(chat_id=-1001, message_thread_id=thread, from_user=NS(id=6 if case == "not_bot" else 5))
    chat = NS(id=-1 if case == "wrong_chat" else -1001, type="supergroup")
    message = NS(chat=chat, chat_id=chat.id, from_user=owner, sender_chat=case == "anonymous",
                 is_topic_message=case != "general", message_thread_id=44 if case == "wrong_topic" else thread,
                 media_group_id=None, text="Спасибо!", reply_text=AsyncMock(),
                 reply_to_message=parent if case in ("reply", "not_bot") else None)
    if case == "root":
        message.reply_to_message = NS(chat_id=-1001, forum_topic_created=True, message_id=thread)
    if case == "command":
        message.text = "/help"
    client = AsyncMock()
    context = NS(bot=bot, bot_data={"topics": topics, "max_client": client}, user_data={})
    await _topic_reply(NS(message=message, effective_chat=chat, update_id=88), context)
    if case in ("ok", "ordinary", "root", "reply"):
        client.send_message.assert_awaited_once_with(-10, "Спасибо!", [])
    else:
        client.send_message.assert_not_awaited()
    assert not context.user_data


@pytest.mark.parametrize("caption", ["", "Фото", "Первое\n\nВторое"])
def test_forum_captions_keep_original_text(caption):
    msg = NS(is_topic_message=True, chat=NS(type="supergroup"), from_user=NS(full_name="Owner"))
    assert _with_sender_prefix(msg, caption) == (caption, [])


async def test_delegate_photo_and_revoke(config):
    owner = NS(id=10, is_bot=False)
    guest = NS(id=11, is_bot=False, full_name="Guest")
    other = NS(id=12, is_bot=False)
    members = {u.id: NS(user=u, status="creator" if u == owner else "member")
               for u in (owner, guest, other)}
    bot = NS(id=5, get_chat_member=AsyncMock(side_effect=lambda group, uid: members[uid]))
    chat = NS(id=-1001, type="supergroup")
    common = dict(chat=chat, chat_id=chat.id, message_thread_id=17, sender_chat=None,
                  is_topic_message=True, forum_topic_created=None, reply_text=AsyncMock())
    photo = NS(**common, text=None, caption="Тест", photo=[object()], from_user=guest,
               reply_to_message=None, media_group_id=None)
    cmd = NS(**common, text="/allow", from_user=other, reply_to_message=photo)
    client = AsyncMock()
    client.upload_photo.return_value = {"_type": "PHOTO", "photoToken": "dummy"}
    topics = load(config)
    ctx = NS(bot=bot, bot_data={"topics": topics, "max_client": client}, user_data={})
    await topics.access_command(NS(message=cmd), ctx)
    assert not topics.senders
    cmd.from_user = owner
    await topics.access_command(NS(message=cmd), ctx)
    assert load(config).senders == {guest.id}
    assert not await topics.authorized(photo, bot)
    assert not await topics.authorized(NS(**common, from_user=other), bot, owner_only=False)
    with patch("app.tg_handler._download_media", return_value=b"image"):
        await _topic_reply(NS(message=photo, effective_chat=chat, update_id=19), ctx)
    client.upload_photo.assert_awaited_once_with(b"image")
    client.send_message.assert_awaited_once_with(-10, "Тест", [], attaches=[client.upload_photo.return_value])
    members[guest.id].status = "left"
    assert await topics.reply_target(photo, bot) is None
    cmd.text = "/revoke"
    await topics.access_command(NS(message=cmd), ctx)
    assert not load(config).senders


@pytest.mark.parametrize("photo", [True, False])
async def test_all_members_send_without_enrollment(config, photo):
    config.write_text("allow_all_members: true\n" + config.read_text())
    topics = load(config)
    bot = NS(id=5, get_chat_member=AsyncMock())
    guest = NS(id=11, is_bot=False)
    bot.get_chat_member.return_value = NS(user=guest, status="member")
    chat = NS(id=-1001, type="supergroup")
    msg = NS(chat=chat, chat_id=chat.id, is_topic_message=True, message_thread_id=17, sender_chat=None,
             from_user=guest, reply_to_message=None, text=None if photo else "hello",
             media_group_id=None, caption=None, photo=[object()] if photo else [], reply_text=AsyncMock())
    client = AsyncMock()
    ctx = NS(bot=bot, bot_data={"topics": topics, "max_client": client}, user_data={})
    for uid in (11, 12, 13):
        guest.id = uid
        with patch("app.tg_handler._download_media", return_value=b"image"):
            await _topic_reply(NS(message=msg, effective_chat=chat, update_id=uid), ctx)
    assert client.send_message.await_count == 3
    assert client.upload_photo.await_count == (3 if photo else 0)
    assert not topics.access_path.exists()
    bot.get_chat_member.assert_not_awaited()
    assert not await topics.authorized(msg, bot)
    guest.is_bot = True
    assert await topics.reply_target(msg, bot) is None
    guest.is_bot = False
    msg.chat_id = -999
    assert await topics.reply_target(msg, bot) is None
