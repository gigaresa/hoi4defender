# moderator_bot.py
"""
Advanced Telegram moderator bot (Telethon).
Commands (plain words, not slash):
 - бан                (reply / @username / t.me/username / id)
 - мут [N|Nd]         (reply / target; optional duration in days, default 1)
 - варн               (add warn; 3 warns -> mute 30 days and reset warns)
 - снять варн         (decrease warn by 1)
 - разбан             (remove ban)
 - снять мут          (remove mute / restrictions)
 - варны              (show warn count)
Notes:
 - Only admins with rights to restrict/ban may use moderation commands.
 - Bot must have restrict/ban rights.
 - Warns stored persistently in SQLite (warns.db).
"""

import os
import re
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

import aiosqlite
from telethon import TelegramClient, events, errors
from telethon.tl import functions
from telethon.tl.types import ChatBannedRights

# -------------------- CONFIG --------------------

API_ID_RAW = os.environ.get("API_ID")
API_HASH = os.environ.get("API_HASH")
BOT_TOKEN = os.environ.get("BOT_TOKEN")

if not API_ID_RAW or not API_HASH or not BOT_TOKEN:
    raise SystemExit("Нужно установить API_ID, API_HASH и BOT_TOKEN в окружении перед запуском.")

try:
    API_ID = int(API_ID_RAW)
except ValueError:
    raise SystemExit("API_ID должен быть числом.")

DB_PATH = "warns.db"

# Команды: поддерживаем варианты с пробелом, например "снять мут", "снять варн"
COMMAND_RE = re.compile(
    r'^\s*(снять\s+варн|снять\s+мут|разбан|бан|мут|варн|варны)\b(?:\s+(.*))?$', re.I | re.U
)
USERNAME_LINK_RE = re.compile(r'(?:https?://)?t\.me/([A-Za-z0-9_]+)', re.I)

# -------------------- LOGGING --------------------

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# -------------------- CLIENT --------------------

client = TelegramClient("moderator_bot_session", API_ID, API_HASH)

# -------------------- DATABASE --------------------

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS warns (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                warns INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        await db.commit()

async def get_warns(chat_id: int, user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT warns FROM warns WHERE chat_id=? AND user_id=?", (chat_id, user_id))
        row = await cur.fetchone()
        return row[0] if row else 0

async def set_warns(chat_id: int, user_id: int, count: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO warns(chat_id,user_id,warns)
            VALUES(?,?,?)
            ON CONFLICT(chat_id,user_id)
            DO UPDATE SET warns=excluded.warns
        """, (chat_id, user_id, count))
        await db.commit()

async def incr_warn(chat_id: int, user_id: int) -> int:
    cur = await get_warns(chat_id, user_id)
    cur += 1
    await set_warns(chat_id, user_id, cur)
    return cur

async def decr_warn(chat_id: int, user_id: int) -> int:
    cur = await get_warns(chat_id, user_id)
    if cur > 0:
        cur -= 1
        await set_warns(chat_id, user_id, cur)
    return cur

async def reset_warns(chat_id: int, user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM warns WHERE chat_id=? AND user_id=?", (chat_id, user_id))
        await db.commit()

# -------------------- UTILITIES --------------------

async def resolve_target_entity(arg: Optional[str], event: events.NewMessage.Event):
    """
    Resolve target user entity from:
      - reply (if arg is None and message is a reply)
      - numeric id
      - @username
      - t.me/username or https://t.me/username
      - plain username
    Raises ValueError on failure.
    """
    # reply case
    if (not arg or not arg.strip()) and event.is_reply:
        reply = await event.get_reply_message()
        if not reply:
            raise ValueError("Нет ответного сообщения.")
        if not reply.sender_id:
            raise ValueError("У автора ответного сообщения нет sender_id.")
        try:
            return await client.get_entity(reply.sender_id)
        except Exception as e:
            raise ValueError("Не удалось получить сущность автора ответного сообщения.") from e

    if not arg or not arg.strip():
        raise ValueError("Укажите цель (reply или @username/id/t.me/...).")

    arg = arg.strip()

    # numeric id
    if re.fullmatch(r"\d{5,}", arg):
        try:
            uid = int(arg)
            return await client.get_entity(uid)
        except Exception as e:
            raise ValueError("Не удалось найти пользователя по id.") from e

    # t.me link
    m = USERNAME_LINK_RE.search(arg)
    if m:
        username = m.group(1)
        try:
            return await client.get_entity(username)
        except Exception as e:
            raise ValueError("Не удалось найти пользователя по username (из ссылки).") from e

    # @username
    if arg.startswith("@"):
        username = arg[1:]
        try:
            return await client.get_entity(username)
        except Exception as e:
            raise ValueError("Не удалось найти пользователя по @username.") from e

    # plain username fallback
    try:
        return await client.get_entity(arg)
    except Exception as e:
        raise ValueError("Не удалось разрешить пользователя.") from e

async def user_display(entity) -> str:
    if not entity:
        return "<unknown>"
    if getattr(entity, "username", None):
        return f"@{entity.username}"
    name = " ".join(filter(None, [getattr(entity, "first_name", ""), getattr(entity, "last_name", "")])).strip()
    if name:
        return name
    return str(getattr(entity, "id", "<no-id>"))

# -------------------- PERMISSIONS --------------------

async def is_admin(chat, user_id: int) -> bool:
    try:
        perms = await client.get_permissions(chat, user_id)
    except Exception:
        return False
    if getattr(perms, "is_creator", False):
        return True
    if getattr(perms, "is_admin", False):
        part = getattr(perms, "participant", None)
        rights = getattr(part, "admin_rights", None) if part else None
        if rights is None:
            return True
        return bool(getattr(rights, "ban_users", False) or getattr(rights, "delete_messages", False))
    return False

async def bot_can_restrict(chat) -> bool:
    me = await client.get_me()
    try:
        perms = await client.get_permissions(chat, me.id)
    except Exception:
        return False
    if not perms:
        return False
    if getattr(perms, "is_creator", False):
        return True
    if getattr(perms, "is_admin", False):
        part = getattr(perms, "participant", None)
        rights = getattr(part, "admin_rights", None) if part else None
        if rights is None:
            return True
        return bool(getattr(rights, "ban_users", False) or getattr(rights, "change_info", False))
    return False

# -------------------- ACTIONS --------------------

async def ban_user(chat, user):
    rights = ChatBannedRights(
        until_date=None,
        view_messages=True
    )
    await client(functions.channels.EditBannedRequest(channel=chat, participant=user, banned_rights=rights))

async def mute_user(chat, user, days: int = 1):
    until = datetime.utcnow() + timedelta(days=days)
    rights = ChatBannedRights(
        until_date=until,
        send_messages=True,
        send_media=True,
        send_stickers=True,
        send_gifs=True,
        send_games=True,
        send_inline=True,
        embed_links=True
    )
    await client(functions.channels.EditBannedRequest(channel=chat, participant=user, banned_rights=rights))

async def unban_user(chat, user):
    # To unban/remove view_messages restriction, set view_messages=False (remove ban)
    rights = ChatBannedRights(
        until_date=None,
        view_messages=False
    )
    await client(functions.channels.EditBannedRequest(channel=chat, participant=user, banned_rights=rights))

async def unmute_user(chat, user):
    # To remove mute, clear sending restrictions
    rights = ChatBannedRights(
        until_date=None,
        send_messages=False,
        send_media=False,
        send_stickers=False,
        send_gifs=False,
        send_games=False,
        send_inline=False,
        embed_links=False
    )
    await client(functions.channels.EditBannedRequest(channel=chat, participant=user, banned_rights=rights))

# -------------------- HANDLER --------------------

@client.on(events.NewMessage(incoming=True))
async def handler(event: events.NewMessage.Event):
    try:
        if event.is_private:
            return

        text = (event.raw_text or "").strip()
        if not text:
            return

        m = COMMAND_RE.match(text)
        if not m:
            return

        cmd = m.group(1).lower()
        arg = m.group(2)  # may be None

        chat = await event.get_chat()
        sender = await event.get_sender()
        if not sender:
            await event.reply("Не удалось определить отправителя команды.")
            return

        # Permission checks for admin commands
        if not await is_admin(chat, sender.id):
            await event.reply("❌ Команда доступна только администраторам с правом ограничивать/банить участников.")
            return

        if not await bot_can_restrict(chat):
            await event.reply("❌ У бота нет прав администратора с возможностью ограничивать/банить участников. Дайте боту право 'Ban users' / 'Restrict members'.")
            return

        # Resolve target where needed. For "варны" (show) we allow reply or arg.
        target = None
        if cmd in ("варны", "варн", "снять варн", "бан", "мут", "разбан", "снять мут"):
            try:
                target = await resolve_target_entity(arg, event)
            except ValueError as e:
                await event.reply(f"Не удалось разрешить цель: {e}")
                return

        display = await user_display(target)

        # Prevent acting on admins/creators for destructive actions
        if cmd in ("бан", "мут", "разбан", "снять мут", "снять варн", "варн"):
            try:
                perms_target = await client.get_permissions(chat, target)
                if getattr(perms_target, "is_admin", False) or getattr(perms_target, "is_creator", False):
                    await event.reply("Нельзя выполнять модерацию над админом/создателем чата.")
                    return
            except Exception:
                # if cannot fetch, continue with caution
                pass

        # ----- BAN -----
        if cmd == "бан":
            try:
                await ban_user(chat, target)
                await event.reply(f"✅ {display} забанен(а).")
            except errors.ChatAdminRequiredError:
                await event.reply("Ошибка: у бота нет прав для бана.")
            except errors.UserAdminInvalidError:
                await event.reply("Ошибка: нельзя банить этого пользователя (возможно он админ).")
            except Exception as e:
                logger.exception("ban_user error")
                await event.reply("Ошибка при выполнении бана: " + str(e))
            return

        # ----- MUTE -----
        if cmd == "мут":
            days = 1
            # try parse duration if message used format "мут 7" while reply or when arg includes number
            if arg:
                md = re.search(r'(\d+)\s*[dд]?$', arg.strip())
                if md:
                    try:
                        days = int(md.group(1))
                    except Exception:
                        days = 1
            try:
                await mute_user(chat, target, days=days)
                await event.reply(f"🔇 {display} заглушен(а) на {days} дн.")
            except errors.ChatAdminRequiredError:
                await event.reply("Ошибка: у бота нет прав для мута.")
            except errors.UserAdminInvalidError:
                await event.reply("Ошибка: нельзя мутить этого пользователя (возможно он админ).")
            except Exception as e:
                logger.exception("mute_user error")
                await event.reply("Ошибка при выполнении мута: " + str(e))
            return

        # ----- WARN -----
        if cmd == "варн":
            try:
                current = await incr_warn(event.chat_id, target.id)
                if current >= 3:
                    await reset_warns(event.chat_id, target.id)
                    try:
                        await mute_user(chat, target, days=30)
                        await event.reply(f"⚠️ {display} получил(а) 3 варна — автомута на 30 дн. Варны обнулены.")
                    except Exception as em:
                        logger.exception("mute on 3 warns failed")
                        await event.reply(f"Выданы 3 варна, но не удалось применить мут: {em}. Варны обнулены.")
                else:
                    await event.reply(f"⚠️ Варн выдан. Текущие варны для {display}: {current}/3.")
            except Exception as e:
                logger.exception("warn error")
                await event.reply("Ошибка при выдаче варна: " + str(e))
            return

        # ----- DECR WARN (снять варн) -----
        if cmd == "снять варн":
            try:
                new_count = await decr_warn(event.chat_id, target.id)
                await event.reply(f"✅ Варн снят. Сейчас у {display}: {new_count}/3.")
            except Exception as e:
                logger.exception("decr_warn error")
                await event.reply("Ошибка при снятии варна: " + str(e))
            return

        # ----- UNBAN (разбан) -----
        if cmd == "разбан":
            try:
                await unban_user(chat, target)
                await event.reply(f"✅ {display} разбанен(а).")
            except errors.ChatAdminRequiredError:
                await event.reply("Ошибка: у бота нет прав для снятия бана.")
            except Exception as e:
                logger.exception("unban_user error")
                await event.reply("Ошибка при снятии бана: " + str(e))
            return

        # ----- UNMUTE (снять мут) -----
        if cmd == "снять мут":
            try:
                await unmute_user(chat, target)
                await event.reply(f"✅ У {display} сняты ограничения (мут).")
            except errors.ChatAdminRequiredError:
                await event.reply("Ошибка: у бота нет прав для снятия мута.")
            except Exception as e:
                logger.exception("unmute_user error")
                await event.reply("Ошибка при снятии мута: " + str(e))
            return

        # ----- VIEW WARNS (варны) -----
        if cmd == "варны":
            try:
                count = await get_warns(event.chat_id, target.id)
                await event.reply(f"ℹ️ У {display}: {count}/3 варнов.")
            except Exception as e:
                logger.exception("get_warns error")
                await event.reply("Ошибка при получении варнов: " + str(e))
            return

    except Exception:
        logger.exception("Unexpected handler error")

# -------------------- START --------------------

async def main():
    await init_db()
    await client.start(bot_token=BOT_TOKEN)
    me = await client.get_me()
    logger.info(f"Bot started as @{getattr(me, 'username', me.id)}")
    print(f"Bot started as @{getattr(me, 'username', me.id)}")
    await client.run_until_disconnected()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
