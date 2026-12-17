import os
import asyncio
import traceback
import time
import json
import requests
import yt_dlp
import gc
import random

from pathlib import Path
from collections import defaultdict, deque
from html import escape
from functools import wraps

from dotenv import load_dotenv
from pyrogram import Client, filters
from pyrogram.handlers import MessageHandler, CallbackQueryHandler
from pyrogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeAllGroupChats,
)
from pyrogram.errors import FloodWait
from pyrogram.raw import functions

from pytgcalls import PyTgCalls, filters as call_filters
from pytgcalls.types import (
    MediaStream,
    AudioQuality,
    StreamEnded,
    GroupCallConfig,
    GroupCallParticipant,
)


# ==================================================
# CONFIG
# ==================================================

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=True)

API_ID_TEXT = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()

SILLYDEV_API_KEY = os.getenv("SILLYDEV_API_KEY", "").strip()
OWNER_ID_TEXT = os.getenv("OWNER_ID", "").strip()

SILLYDEV_SERVER_ID = "92eaec77"
SILLYDEV_API_URL = "https://sillydev.co.uk/panel/api/client"

RESTART_STATUS_FILE = BASE_DIR / "restart_status.json"

RESTART_DELAY = 10
MAX_RESTART_DELAY = 60

TELEGRAM_RETRIES = 3
VC_NOTIFICATION_DELETE_SECONDS = 5

if not API_ID_TEXT.isdigit() or not API_HASH or not BOT_TOKEN:
    raise ValueError("API_ID, API_HASH और BOT_TOKEN .env में जाँचें।")

API_ID = int(API_ID_TEXT)

BOT_TITLE = "🎵 PANDEY MUSIC BOT"
POWERED_BY = "👑 POWERED BY @The_PANDEY_G"


# ==================================================
# GLOBALS
# ==================================================

bot = None
user = None
calls = None

queues = defaultdict(deque)
current_songs = {}

loop_enabled = set()

playback_starting = set()
skip_in_progress = set()
stop_in_progress = set()

vc_missing_chats = set()

# Every VC end/restart changes this generation. Old extraction/playback work
# is not allowed to start audio in a newer or ended VC session.
chat_generation = defaultdict(int)
USER_SESSION_ID = None

preloaded_audio = {}
preload_tasks = {}
stream_started_at = {}

PRELOAD_URL_TTL = 20 * 60

http = requests.Session()


# ==================================================
# RESTART STATUS
# ==================================================

def save_restart_status(chat_id, message_id):
    data = {
        "chat_id": chat_id,
        "message_id": message_id
    }

    RESTART_STATUS_FILE.write_text(
        json.dumps(data),
        encoding="utf-8"
    )


def clear_restart_status():
    try:
        RESTART_STATUS_FILE.unlink(missing_ok=True)
    except Exception as error:
        print(f"⚠️ Restart status file error: {error}")


async def update_restart_status(text):
    if not RESTART_STATUS_FILE.exists():
        return

    try:
        data = json.loads(
            RESTART_STATUS_FILE.read_text(encoding="utf-8")
        )

        await bot.edit_message_text(
            chat_id=int(data["chat_id"]),
            message_id=int(data["message_id"]),
            text=text
        )

        print(f"✅ Restart status updated: {text}")
        clear_restart_status()

    except Exception as error:
        print(f"⚠️ Restart status update failed: {error}")


# ==================================================
# MEMORY CLEANUP
# ==================================================

def memory_cleanup(chat_id=None, reason="cleanup"):
    try:
        if chat_id is not None:
            if (
                chat_id in queues
                and not queues[chat_id]
                and chat_id not in current_songs
                and chat_id not in playback_starting
            ):
                queues.pop(chat_id, None)

        collected = gc.collect()

        print(
            f"🧹 MEMORY CLEANUP | "
            f"Reason: {reason} | Collected: {collected}"
        )

    except Exception as error:
        print(f"⚠️ MEMORY CLEANUP ERROR: {error}")


def cleanup_all():
    try:
        gc.collect()
        print("🧹 Final garbage collection completed")
    except Exception:
        traceback.print_exc()


# ==================================================
# TELEGRAM FLOODWAIT
# ==================================================

async def telegram_send(chat_id, text, **kwargs):
    for attempt in range(TELEGRAM_RETRIES + 1):
        try:
            return await bot.send_message(
                chat_id,
                text,
                **kwargs
            )

        except FloodWait as error:
            wait_time = int(error.value) + 1

            print(f"⏳ Telegram FloodWait: {wait_time}s")

            if attempt >= TELEGRAM_RETRIES:
                raise

            await asyncio.sleep(wait_time)

    return None


# ==================================================
# HELPERS
# ==================================================

def safe_text(value):
    return escape(str(value or "Unknown"))


def requester_name(message):
    person = message.from_user

    if not person:
        return "Unknown"

    name = person.first_name or "Unknown"

    if person.last_name:
        name += " " + person.last_name

    return name


def requester_link(user_id, name):
    if not user_id:
        return safe_text(name)

    return (
        f'<a href="tg://user?id={int(user_id)}">'
        f'{safe_text(name)}</a>'
    )


def telegram_user_name(person):
    if not person:
        return "Unknown"

    first = getattr(person, "first_name", None)
    last = getattr(person, "last_name", None)

    full = " ".join(
        part for part in (first, last) if part
    )

    return (
        full
        or getattr(person, "title", None)
        or "Unknown"
    )


def member_info_block(person):
    user_id = getattr(person, "id", None)
    name = telegram_user_name(person)
    username = getattr(person, "username", None)

    username_text = (
        f"@{safe_text(username)}"
        if username else "Not Set"
    )

    user_id_text = str(user_id) if user_id else "Not Available"

    return (
        f"👤 <b>Name:</b> {requester_link(user_id, name)}\n"
        f"🔗 <b>Username:</b> {username_text}\n"
        f"🆔 <b>User ID:</b> <code>{safe_text(user_id_text)}</code>"
    )


def owner_footer():
    return "\n━━━━━━━━━━━━━━━━━━\n<b>Owner - @The_PANDEY_G</b>"


async def resolve_call_user(user_id):
    if not user_id:
        return None

    for client in (bot, user):
        if not client:
            continue

        try:
            return await client.get_users(int(user_id))
        except Exception:
            continue

    return None


# ==================================================
# ADMIN PERMISSIONS
# ==================================================

async def is_group_admin(chat_id, user_id):
    if not chat_id or not user_id or int(chat_id) > 0:
        return False

    try:
        member = await bot.get_chat_member(int(chat_id), int(user_id))
        status = str(getattr(member, "status", "")).lower()
        return "administrator" in status or "owner" in status or "creator" in status
    except Exception as error:
        print(
            f"⚠️ ADMIN CHECK FAILED | Chat={chat_id} User={user_id} | "
            f"{type(error).__name__}: {error}"
        )
        return False


def admin_only(func):
    @wraps(func)
    async def wrapper(client, message, *args, **kwargs):
        person = getattr(message, "from_user", None)
        if not person or not await is_group_admin(message.chat.id, person.id):
            try:
                await message.reply_text("⛔ यह command केवल Group Admin चला सकते हैं।")
            except Exception:
                pass
            return None
        return await func(client, message, *args, **kwargs)
    return wrapper


async def cleanup_chat_after_vc_end(chat_id, reason="voice_chat_ended"):
    """Invalidate all old work and clear every item belonging to this VC."""
    chat_generation[chat_id] += 1
    queues[chat_id].clear()
    queues.pop(chat_id, None)

    song = current_songs.pop(chat_id, None)
    if isinstance(song, dict):
        song.clear()

    clear_preload(chat_id)
    stream_started_at.pop(chat_id, None)
    loop_enabled.discard(chat_id)
    vc_missing_chats.add(chat_id)

    print(
        f"🧹 VC STATE RESET | Chat={chat_id} | "
        f"Generation={chat_generation[chat_id]} | Reason={reason}"
    )
    memory_cleanup(chat_id, reason=reason)


async def assistant_left_voice_chat(chat_id):
    """Mark Assistant as absent while retaining queued requests for recovery."""
    chat_generation[chat_id] += 1
    vc_missing_chats.add(chat_id)
    clear_preload(chat_id)

    current = current_songs.pop(chat_id, None)
    if isinstance(current, dict):
        queues[chat_id].appendleft(current)

    print(
        f"⚠️ ASSISTANT LEFT VC | Chat={chat_id} | "
        f"Generation={chat_generation[chat_id]}"
    )


# ==================================================
# GROUP SERVICE NOTIFICATIONS
# ==================================================

async def group_service_handler(client, message):
    chat_id = message.chat.id

    try:
        if message.new_chat_members:
            for person in message.new_chat_members:
                if getattr(person, "is_self", False):
                    continue

                text = (
                    "🎉 <b>WELCOME TO THE GROUP!</b>\n\n"
                    "हमारे Group में आपका स्वागत है! ❤️\n\n"
                    + member_info_block(person)
                    + "\n\nहमें उम्मीद है कि आप यहाँ अच्छा समय बिताएँगे।"
                    + owner_footer()
                )

                await telegram_send(
                    chat_id,
                    text,
                    disable_web_page_preview=True
                )

        if message.left_chat_member:
            person = message.left_chat_member

            text = (
                "👋 <b>MEMBER LEFT THE GROUP</b>\n\n"
                + member_info_block(person)
                + "\n\nइस सदस्य ने Group छोड़ दिया है।"
                + owner_footer()
            )

            await telegram_send(
                chat_id,
                text,
                disable_web_page_preview=True
            )

        if message.video_chat_started:
            vc_missing_chats.discard(chat_id)
            starter = message.from_user

            text = "🎙️ <b>VOICE CHAT STARTED!</b>\n\n"

            if starter:
                text += member_info_block(starter) + "\n\n"

            text += "Group में Voice Chat शुरू हो गया है।"
            text += owner_footer()

            await telegram_send(
                chat_id,
                text,
                disable_web_page_preview=True
            )

        if message.video_chat_ended:
            await cleanup_chat_after_vc_end(
                chat_id,
                reason="telegram_video_chat_ended"
            )

            text = (
                "🔴 <b>VOICE CHAT ENDED</b>\n\n"
                "Group का Voice Chat बंद हो गया है।"
                + owner_footer()
            )

            await telegram_send(
                chat_id,
                text,
                disable_web_page_preview=True
            )

        invited = getattr(
            message,
            "video_chat_members_invited",
            None
        )

        if invited:
            inviter = message.from_user
            invited_users = getattr(invited, "users", None) or []

            text = "📨 <b>VOICE CHAT INVITATION</b>\n\n"

            if inviter:
                text += (
                    "<b>Invited By:</b>\n"
                    + member_info_block(inviter)
                    + "\n\n"
                )

            if invited_users:
                text += "<b>Invited Members:</b>\n"

                for person in invited_users[:20]:
                    text += "• " + member_info_block(person) + "\n"
            else:
                text += "Voice Chat के लिए member invite किया गया है।\n"

            text += owner_footer()

            await telegram_send(
                chat_id,
                text,
                disable_web_page_preview=True
            )

    except Exception as error:
        print(
            f"⚠️ GROUP SERVICE ERROR {chat_id}: "
            f"{type(error).__name__}: {error}"
        )
        traceback.print_exc()


# ==================================================
# VC NOTIFICATION AUTO DELETE
# ==================================================

async def delete_notification_after_5_seconds(client, chat_id, message_id):
    try:
        await asyncio.sleep(VC_NOTIFICATION_DELETE_SECONDS)

        await client.delete_messages(
            chat_id=chat_id,
            message_ids=message_id
        )

        print(
            f"🗑️ VC Notification Deleted: "
            f"{chat_id}/{message_id}"
        )

    except FloodWait as error:
        wait_time = int(error.value) + 1
        print(f"⏳ VC Notification Delete FloodWait: {wait_time}s")
        await asyncio.sleep(wait_time)

        try:
            await client.delete_messages(
                chat_id=chat_id,
                message_ids=message_id
            )
            print(
                f"🗑️ VC Notification Deleted After Retry: "
                f"{chat_id}/{message_id}"
            )
        except Exception as delete_error:
            print(
                f"⚠️ VC Notification Delete Error | "
                f"Chat={chat_id} Message={message_id} | "
                f"{type(delete_error).__name__}: {delete_error}"
            )

    except Exception as error:
        print(
            f"⚠️ VC Notification Delete Error | "
            f"Chat={chat_id} Message={message_id} | "
            f"{type(error).__name__}: {error}"
        )


async def send_vc_notification(chat_id, text):
    if not chat_id:
        print("⚠️ VC Notification Skipped: invalid chat_id")
        return None

    target_chat_id = int(chat_id)
    last_error = None

    # Bot client पहले; यदि उसे group access न मिले तो UserSession fallback।
    for client_name, client in (("Bot", bot), ("UserSession", user)):
        if not client:
            continue

        try:
            sent_message = await client.send_message(
                target_chat_id,
                text,
                disable_web_page_preview=True
            )

            print(
                f"✅ VC Notification Sent via {client_name}: "
                f"{target_chat_id}"
            )

            asyncio.create_task(
                delete_notification_after_5_seconds(
                    client,
                    target_chat_id,
                    sent_message.id
                )
            )
            return sent_message

        except Exception as error:
            last_error = error
            print(
                f"⚠️ VC Notification {client_name} Send Failed | "
                f"Chat={target_chat_id} | "
                f"{type(error).__name__}: {error}"
            )

    print(
        f"❌ VC Notification Failed on both sessions | "
        f"OriginalChat={chat_id} | "
        f"{type(last_error).__name__ if last_error else 'Unknown'}: "
        f"{last_error or 'No Telegram client available'}"
    )
    return None


# ==================================================
# VOICE CHAT PARTICIPANT JOIN / LEAVE
# ==================================================

async def voice_participant_handler(_, update):
    try:
        chat_id = getattr(update, "chat_id", None)
        participant = getattr(update, "participant", None)
        action = getattr(update, "action", None)

        action_name = getattr(
            action,
            "name",
            str(action)
        ).upper()

        if not chat_id or not participant:
            return

        if "JOIN" in action_name:
            heading = "🎧 <b>VOICE CHAT JOINED!</b>"
            detail = "Voice Chat में जुड़ गए हैं।"

        elif "LEFT" in action_name or "KICK" in action_name:
            heading = "👋 <b>VOICE CHAT LEFT!</b>"
            detail = "Voice Chat से चले गए हैं।"

        else:
            return

        user_id = (
            getattr(participant, "user_id", None)
            or getattr(participant, "peer_id", None)
        )

        if not isinstance(user_id, int):
            peer = getattr(participant, "peer", None)
            user_id = getattr(peer, "user_id", None)

        if USER_SESSION_ID and user_id == USER_SESSION_ID:
            if "LEFT" in action_name or "KICK" in action_name:
                await assistant_left_voice_chat(chat_id)
            elif "JOIN" in action_name:
                vc_missing_chats.discard(chat_id)
                if queues.get(chat_id) and chat_id not in current_songs:
                    asyncio.create_task(play_next(chat_id))

        person = await resolve_call_user(user_id)

        if person:
            info = member_info_block(person)
        else:
            name = f"User {user_id}" if user_id else "Unknown"

            info = (
                f"👤 <b>Name:</b> {requester_link(user_id, name)}\n"
                "🔗 <b>Username:</b> Not Available\n"
                f"🆔 <b>User ID:</b> "
                f"<code>{safe_text(user_id or 'Not Available')}</code>"
            )

        await send_vc_notification(
            chat_id,
            heading
            + "\n\n"
            + info
            + "\n\n"
            + detail
            + owner_footer()
        )

    except Exception as error:
        print(f"⚠️ VOICE PARTICIPANT ERROR: {error}")
        traceback.print_exc()


# ==================================================
# BOT UI
# ==================================================

def bot_header():
    return (
        f"<b>{BOT_TITLE}</b>\n"
        f"<i>{POWERED_BY}</i>\n"
        "━━━━━━━━━━━━━━━━━━\n"
    )


def music_keyboard(chat_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "⏸️ Pause",
                callback_data=f"music:pause:{chat_id}"
            ),
            InlineKeyboardButton(
                "▶️ Resume",
                callback_data=f"music:resume:{chat_id}"
            )
        ],
        [
            InlineKeyboardButton(
                "⏭️ Skip",
                callback_data=f"music:skip:{chat_id}"
            ),
            InlineKeyboardButton(
                "⏹️ Stop",
                callback_data=f"music:stop:{chat_id}"
            )
        ],
        [
            InlineKeyboardButton(
                "📋 Queue",
                callback_data=f"music:queue:{chat_id}"
            ),
            InlineKeyboardButton(
                "🔄 Refresh",
                callback_data=f"music:refresh:{chat_id}"
            )
        ],
        [
            InlineKeyboardButton(
                "🔁 Loop: On" if chat_id in loop_enabled else "🔁 Loop: Off",
                callback_data=f"music:loop:{chat_id}"
            )
        ],
        [
            InlineKeyboardButton(
                "🔚 End",
                callback_data=f"music:end:{chat_id}"
            )
        ]
    ])


# ==================================================
# SAFE TELEGRAM OPERATIONS
# ==================================================

async def safe_delete(message):
    try:
        if not message or not message.id or not message.chat:
            print("❌ COMMAND DELETE ERROR: Invalid message/chat")
            return False

        service_fields = (
            "new_chat_members",
            "left_chat_member",
            "new_chat_title",
            "new_chat_photo",
            "delete_chat_photo",
            "group_chat_created",
            "supergroup_chat_created",
            "channel_chat_created",
            "video_chat_started",
            "video_chat_ended",
            "video_chat_members_invited",
        )

        if any(getattr(message, field, None) for field in service_fields):
            print(
                f"ℹ️ COMMAND DELETE SKIPPED: service message | "
                f"Chat={message.chat.id} Message={message.id}"
            )
            return False

        await bot.delete_messages(
            chat_id=message.chat.id,
            message_ids=message.id
        )

        print(
            f"✅ COMMAND DELETE SUCCESS: "
            f"Chat={message.chat.id} "
            f"Message={message.id}"
        )
        return True

    except FloodWait as error:
        wait_time = int(error.value) + 1
        print(
            f"⏳ COMMAND DELETE FLOODWAIT: "
            f"{wait_time}s | Chat={message.chat.id} "
            f"Message={message.id}"
        )
        await asyncio.sleep(wait_time)

        try:
            await bot.delete_messages(
                chat_id=message.chat.id,
                message_ids=message.id
            )
            print(
                f"✅ COMMAND DELETE SUCCESS AFTER RETRY: "
                f"Chat={message.chat.id} Message={message.id}"
            )
            return True
        except Exception as retry_error:
            print(
                f"❌ COMMAND DELETE RETRY ERROR | "
                f"Chat={message.chat.id} Message={message.id} | "
                f"{type(retry_error).__name__}: {retry_error}"
            )
            return False

    except Exception as error:
        message_text = (
            getattr(message, "text", None)
            or getattr(message, "caption", None)
            or ""
        )
        print(
            f"❌ COMMAND DELETE ERROR | "
            f"Chat={getattr(getattr(message, 'chat', None), 'id', 'Unknown')} "
            f"Message={getattr(message, 'id', 'Unknown')} "
            f"Text={message_text[:80]!r} | "
            f"{type(error).__name__}: {error}"
        )
        return False


# ==================================================
# NON-BLOCKING COMMAND AUTO DELETE
# ==================================================

# Background delete tasks को reference में रखते हैं ताकि task बीच में बंद न हो।
background_delete_tasks = set()

def auto_delete_command(func):
    @wraps(func)
    async def wrapper(client, message, *args, **kwargs):
        # Delete अलग background task में चलेगा। Command इसके लिए wait नहीं करेगी।
        try:
            delete_task = asyncio.create_task(safe_delete(message))
            background_delete_tasks.add(delete_task)
            delete_task.add_done_callback(background_delete_tasks.discard)
        except Exception as delete_schedule_error:
            print(
                f"⚠️ COMMAND DELETE SCHEDULE ERROR | "
                f"{type(delete_schedule_error).__name__}: "
                f"{delete_schedule_error}"
            )

        # Command का असली process तुरंत शुरू होगा, delete success जरूरी नहीं है।
        try:
            return await func(client, message, *args, **kwargs)
        except Exception:
            traceback.print_exc()
            raise

    return wrapper


# ==================================================
# NOW PLAYING
# ==================================================

def now_playing_text(song):
    return (
        bot_header()
        + "🎶 <b>NOW PLAYING</b>\n\n"
        + f"🎧 <b>{safe_text(song['title'])}</b>\n"
        + f"👤 <b>Requested By:</b> "
        + requester_link(
            song.get("requester_id"),
            song["requester"]
        )
        + "\n"
        + "▶️ <b>Status:</b> Playing\n"
        + "━━━━━━━━━━━━━━━━━━\n"
        + "🎛️ नीचे दिए गए बटन से Music Control करें।"
    )


# ==================================================
# QUEUE TEXT
# ==================================================

def queue_text(chat_id):
    current = current_songs.get(chat_id)
    queue = queues.get(chat_id, deque())

    text = bot_header() + "📋 <b>MUSIC QUEUE</b>\n\n"

    if current:
        text += (
            "▶️ <b>NOW PLAYING</b>\n"
            f"🎶 {safe_text(current['title'])}\n"
            f"👤 Requested By: "
            + requester_link(
                current.get("requester_id"),
                current["requester"]
            )
            + "\n\n"
        )

    if queue:
        text += "📌 <b>UP NEXT</b>\n"

        for number, song in enumerate(list(queue)[:20], start=1):
            text += (
                f"\n<b>{number}.</b> "
                f"{safe_text(song['title'])}\n"
                f"👤 "
                + requester_link(
                    song.get("requester_id"),
                    song["requester"]
                )
                + "\n"
            )

        if len(queue) > 20:
            text += f"\nऔर {len(queue) - 20} गाने बाकी हैं।"

    elif not current:
        text += "📭 Queue खाली है।"

    text += (
        "\n━━━━━━━━━━━━━━━━━━\n"
        f"🎧 <b>आने वाले गाने:</b> {len(queue)}"
    )

    return text


# ==================================================
# YOUTUBE SEARCH
# ==================================================

def search_youtube(query):
    if not YOUTUBE_API_KEY:
        raise ValueError("YOUTUBE_API_KEY .env में नहीं मिली।")

    start = time.perf_counter()

    response = http.get(
        "https://www.googleapis.com/youtube/v3/search",
        params={
            "part": "snippet",
            "q": query,
            "type": "video",
            "maxResults": 1,
            "key": YOUTUBE_API_KEY
        },
        timeout=(5, 10)
    )

    response.raise_for_status()

    items = response.json().get("items", [])

    print(
        f"🔎 Search Time: "
        f"{time.perf_counter() - start:.2f}s"
    )

    if not items:
        return None

    item = items[0]

    return {
        "title": item["snippet"]["title"],
        "url": (
            "https://www.youtube.com/watch?v="
            + item["id"]["videoId"]
        )
    }


# ==================================================
# AUDIO EXTRACTION
# ==================================================

def extract_audio_url(video_url):
    start = time.perf_counter()
    audio_url = None

    options = {
        "format": "bestaudio[acodec!=none]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 15,
        "retries": 2,
        "extractor_retries": 2,
        "fragment_retries": 2,
        "cachedir": False,
        "nopart": True,
        "overwrites": True
    }

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(
                video_url,
                download=False
            )

            if not info:
                raise ValueError("Audio जानकारी नहीं मिली।")

            audio_url = info.get("url")

            if not audio_url:
                raise ValueError("Direct Audio URL नहीं मिला।")

            del info

        print(
            f"⚡ Extraction Time: "
            f"{time.perf_counter() - start:.2f}s"
        )

        return audio_url

    finally:
        gc.collect()


# ==================================================
# NEXT SONG PRELOAD
# ==================================================

def clear_preload(chat_id):
    preloaded_audio.pop(chat_id, None)

    task = preload_tasks.pop(chat_id, None)

    if task and not task.done():
        task.cancel()


async def _preload_next_song(chat_id):
    generation = chat_generation[chat_id]
    try:
        if not queues.get(chat_id):
            return

        next_song = queues[chat_id][0]
        video_url = next_song.get("url")

        if not video_url:
            return

        cached = preloaded_audio.get(chat_id)

        if (
            cached
            and cached.get("song_url") == video_url
            and time.time() - cached.get("created_at", 0) < PRELOAD_URL_TTL
        ):
            return

        print(
            f"⚡ PRELOADING NEXT SONG: "
            f"{next_song.get('title', 'Unknown')} | {chat_id}"
        )

        audio_url = await asyncio.to_thread(
            extract_audio_url,
            video_url
        )

        if (
            chat_generation[chat_id] == generation
            and queues.get(chat_id)
            and queues[chat_id][0].get("url") == video_url
        ):
            preloaded_audio[chat_id] = {
                "song_url": video_url,
                "audio_url": audio_url,
                "created_at": time.time(),
            }

            print(
                f"✅ NEXT SONG PRELOADED: "
                f"{next_song.get('title', 'Unknown')} | {chat_id}"
            )

        else:
            print(f"ℹ️ PRELOAD DISCARDED; queue changed | {chat_id}")

    except asyncio.CancelledError:
        raise

    except Exception as error:
        print(f"⚠️ PRELOAD ERROR {chat_id}: {error}")

    finally:
        current_task = asyncio.current_task()

        if preload_tasks.get(chat_id) is current_task:
            preload_tasks.pop(chat_id, None)


def schedule_preload(chat_id):
    if not queues.get(chat_id):
        return

    existing_task = preload_tasks.get(chat_id)

    if existing_task and not existing_task.done():
        return

    preload_tasks[chat_id] = asyncio.create_task(
        _preload_next_song(chat_id)
    )


async def get_audio_url_for_song(chat_id, song):
    task = preload_tasks.get(chat_id)

    if task and not task.done():
        try:
            await asyncio.wait_for(
                asyncio.shield(task),
                timeout=20
            )

        except asyncio.TimeoutError:
            print(
                f"⚠️ PRELOAD WAIT TIMEOUT: "
                f"{chat_id}; extracting directly"
            )

        except Exception as error:
            print(f"⚠️ PRELOAD WAIT ERROR {chat_id}: {error}")

    cached = preloaded_audio.get(chat_id)

    if cached:
        is_match = cached.get("song_url") == song.get("url")

        is_fresh = (
            time.time() - cached.get("created_at", 0)
            < PRELOAD_URL_TTL
        )

        if is_match and is_fresh and cached.get("audio_url"):
            preloaded_audio.pop(chat_id, None)

            print(
                f"🚀 USING PRELOADED AUDIO: "
                f"{song.get('title', 'Unknown')}"
            )

            return cached["audio_url"]

        preloaded_audio.pop(chat_id, None)

    return await asyncio.to_thread(
        extract_audio_url,
        song["url"]
    )


# ==================================================
# VOICE CHAT START
# ==================================================

async def start_voice_chat(chat_id):
    try:
        peer = await user.resolve_peer(chat_id)

        await user.invoke(
            functions.phone.CreateGroupCall(
                peer=peer,
                random_id=random.randint(1, 2_000_000_000),
                title="Pandey Music Bot",
            )
        )

        print(f"🎙️ VOICE CHAT CREATED: {chat_id}")

        await asyncio.sleep(1)

        return True, "Voice Chat शुरू कर दिया गया है।"

    except Exception as error:
        error_text = str(error).upper()
        error_name = type(error).__name__.upper()

        if (
            "GROUPCALL_ALREADY_EXISTS" in error_text
            or "GROUPCALL_ALREADY_EXISTS" in error_name
        ):
            print(f"ℹ️ VOICE CHAT ALREADY ACTIVE: {chat_id}")
            return True, "Voice Chat पहले से चालू है।"

        print(
            f"❌ START VOICE CHAT ERROR {chat_id}: "
            f"{type(error).__name__}: {error}"
        )

        return False, str(error)


@auto_delete_command
@admin_only
async def startvc_command(client, message):
    chat_id = message.chat.id

    status = await message.reply_text(
        bot_header() + "🎙️ Voice Chat शुरू कर रहा हूँ..."
    )

    success, detail = await start_voice_chat(chat_id)

    if success:
        await status.edit_text(
            bot_header()
            + "✅ <b>Voice Chat Active</b>\n\n"
            + safe_text(detail)
            + "\nअब गाना चलाने के लिए /play song name करें।"
        )

    else:
        await status.edit_text(
            bot_header()
            + "❌ <b>Voice Chat शुरू नहीं हो पाया।</b>\n\n"
            + "UserSession वाले अकाउंट को ग्रुप में Admin और "
            + "Manage Video Chats permission दें।\n"
            + "विवरण: <code>"
            + safe_text(detail[:500])
            + "</code>"
        )


# ==================================================
# END VOICE CHAT COMPLETELY
# ==================================================

async def end_voice_chat_completely(chat_id):
    await cleanup_chat_after_vc_end(chat_id, reason="endvc_requested")
    try:
        await calls.leave_call(chat_id)
    except Exception as leave_error:
        print(
            f"ℹ️ Assistant leave before discard: "
            f"{type(leave_error).__name__}: {leave_error}"
        )

    peer = await user.resolve_peer(chat_id)

    full_chat = await user.invoke(
        functions.channels.GetFullChannel(
            channel=peer
        )
    )

    group_call = getattr(
        full_chat.full_chat,
        "call",
        None
    )

    if not group_call:
        return True, "Voice Chat पहले से बंद था; Queue और पुराने Tasks साफ कर दिए गए हैं।"

    await user.invoke(
        functions.phone.DiscardGroupCall(
            call=group_call
        )
    )

    return True, "Group Voice Chat पूरी तरह बंद कर दिया गया है।"


@auto_delete_command
@admin_only
async def endvc_command(client, message):
    chat_id = message.chat.id

    status = await message.reply_text(
        bot_header() + "🔴 पूरा Voice Chat बंद किया जा रहा है..."
    )

    try:
        success, detail = await end_voice_chat_completely(chat_id)

        if success:
            await status.edit_text(
                bot_header()
                + "✅ <b>VOICE CHAT COMPLETELY ENDED!</b>\n\n"
                + "🎵 Music Playback बंद।\n"
                + "📭 Queue साफ।\n"
                + "🔁 Loop बंद।\n"
                + "🔌 Assistant Disconnect।\n"
                + "🔴 Group Voice Chat समाप्त।\n\n"
                + safe_text(detail)
            )

        else:
            await status.edit_text(
                bot_header()
                + "ℹ️ <b>VOICE CHAT ALREADY ENDED</b>\n\n"
                + safe_text(detail)
            )

    except Exception as error:
        print(
            f"❌ ENDVC ERROR {chat_id}: "
            f"{type(error).__name__}: {error}"
        )
        traceback.print_exc()

        await status.edit_text(
            bot_header()
            + "❌ <b>Voice Chat पूरी तरह बंद नहीं हो पाया।</b>\n\n"
            + "जाँचें कि UserSession अकाउंट Group Admin है "
            + "और उसके पास Manage Video Chats permission है।\n\n"
            + f"<code>{safe_text(str(error)[:400])}</code>"
        )


# ==================================================
# PLAY NEXT
# ==================================================

async def _resume_pending_queue(chat_id):
    await asyncio.sleep(0.15)
    if queues.get(chat_id) and chat_id not in playback_starting:
        await play_next(chat_id)


async def play_next(chat_id):
    if chat_id in playback_starting:
        return False

    playback_starting.add(chat_id)
    generation = chat_generation[chat_id]
    generation_changed = False

    try:
        while queues.get(chat_id):
            if chat_generation[chat_id] != generation:
                generation_changed = True
                return False

            song = queues[chat_id].popleft()
            played = False
            last_error = None

            for attempt in range(2):
                audio_url = None
                try:
                    print(
                        f"🔎 Preparing: {song.get('title', 'Unknown')} "
                        f"| Chat={chat_id} | Attempt={attempt + 1}"
                    )

                    if attempt == 0:
                        audio_url = await get_audio_url_for_song(chat_id, song)
                    else:
                        clear_preload(chat_id)
                        audio_url = await asyncio.to_thread(
                            extract_audio_url,
                            song["url"]
                        )

                    # Do not let an extraction started before VC-end play later.
                    if chat_generation[chat_id] != generation:
                        generation_changed = True
                        song.clear()
                        return False

                    media_stream = MediaStream(audio_url, AudioQuality.HIGH)

                    # auto_start=True is essential: PyTgCalls creates/joins the
                    # group call if no active call is currently joined.
                    await calls.play(
                        chat_id,
                        media_stream,
                        config=GroupCallConfig(auto_start=True)
                    )

                    if chat_generation[chat_id] != generation:
                        generation_changed = True
                        song.clear()
                        return False

                    current_songs[chat_id] = song
                    stream_started_at[chat_id] = time.monotonic()
                    vc_missing_chats.discard(chat_id)
                    schedule_preload(chat_id)

                    try:
                        await telegram_send(
                            chat_id,
                            now_playing_text(song),
                            reply_markup=music_keyboard(chat_id),
                            disable_web_page_preview=True
                        )
                    except Exception as send_error:
                        print(f"⚠️ Now Playing message failed: {send_error}")

                    print(
                        f"🎵 Playing: {song['title']} | "
                        f"Requester: {song['requester']} | "
                        f"ID: {song.get('requester_id')} | Chat={chat_id}"
                    )
                    played = True
                    break

                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    last_error = error
                    error_text = str(error).upper()
                    error_name = type(error).__name__
                    print(
                        f"❌ SONG PLAY ERROR {chat_id} "
                        f"Attempt={attempt + 1}: {error_name}: {error}"
                    )
                    traceback.print_exc()

                    if chat_generation[chat_id] != generation:
                        generation_changed = True
                        song.clear()
                        return False

                    no_call = (
                        "NOACTIVEGROUPCALL" in error_name.upper()
                        or "GROUPCALL_NOT_FOUND" in error_text
                        or "NO_ACTIVE_GROUP_CALL" in error_text
                        or "GROUPCALL_INVALID" in error_text
                    )

                    if no_call:
                        queues[chat_id].appendleft(song)
                        vc_missing_chats.add(chat_id)
                        print(
                            f"⚠️ VC unavailable in {chat_id}; "
                            "song retained for recovery."
                        )
                        return False

                    if attempt == 0:
                        continue

            if played:
                return True

            # Two extraction/stream attempts failed; continue with next request.
            song.clear()
            memory_cleanup(chat_id, reason="song_play_failed")
            try:
                await telegram_send(
                    chat_id,
                    bot_header()
                    + "❌ यह गाना नहीं चल पाया। अगले गाने की कोशिश कर रहा हूँ।"
                )
            except Exception as notify_error:
                print(f"⚠️ Error message failed: {notify_error}")

        current_songs.pop(chat_id, None)
        memory_cleanup(chat_id, reason="queue_finished")
        return False

    finally:
        playback_starting.discard(chat_id)
        if generation_changed and queues.get(chat_id):
            asyncio.create_task(_resume_pending_queue(chat_id))


# ==================================================
# STREAM END
# ==================================================

async def stream_ended_handler(_, update: StreamEnded):
    chat_id = update.chat_id

    print(f"🏁 STREAM ENDED: {chat_id}")

    # VC-end notifications are authoritative: never advance an ended VC queue.
    if chat_id in vc_missing_chats:
        print(f"ℹ️ STREAM END IGNORED; VC is marked absent | {chat_id}")
        return

    # Replacing a stream can emit a delayed StreamEnded for the previous song.
    # Ignore that event briefly so it cannot consume the newly-started song.
    started_at = stream_started_at.get(chat_id, 0)
    if started_at and time.monotonic() - started_at < 3.0:
        print(f"ℹ️ STALE STREAM END IGNORED | {chat_id}")
        return

    if (
        chat_id in skip_in_progress
        or chat_id in stop_in_progress
    ):
        return

    old_song = current_songs.pop(chat_id, None)

    if old_song:
        if chat_id in loop_enabled:
            queues[chat_id].appendleft(old_song)
        else:
            old_song.clear()
            del old_song

    memory_cleanup(
        chat_id,
        reason="stream_ended"
    )

    if queues.get(chat_id):
        await play_next(chat_id)

    else:
        try:
            await telegram_send(
                chat_id,
                bot_header() + "✅ Queue समाप्त हो गई।"
            )

        except Exception as error:
            print(f"⚠️ Queue end message failed: {error}")

        clear_preload(chat_id)

        memory_cleanup(
            chat_id,
            reason="queue_empty"
        )


# ==================================================
# START COMMAND
# ==================================================

@auto_delete_command
async def start_command(client, message):
    await message.reply_text(
        bot_header()
        + "ऑनलाइन है! 🎧\n\n"
        + "<b>COMMANDS</b>\n"
        + "/play गाने का नाम\n"
        + "/startvc - Voice Chat शुरू करें\n"
        + "/endvc - पूरा Voice Chat बंद करें\n"
        + "/pause - गाना रोकें\n"
        + "/resume - गाना फिर चलाएँ\n"
        + "/skip - अगला गाना\n"
        + "/stop - Music और Queue बंद करें\n"
        + "/end - Music Session समाप्त करें\n"
        + "/queue - Queue देखें\n"
        + "/loop - Loop On/Off\n"
        + "/restart - Bot Restart करें",
        disable_web_page_preview=True
    )


# ==================================================
# PLAY COMMAND
# ==================================================

@auto_delete_command
async def play_command(client, message):
    if len(message.command) < 2:
        await message.reply_text(
            bot_header() + "उदाहरण: /play Kesariya"
        )
        return

    query = " ".join(message.command[1:])

    requester = requester_name(message)

    requester_id = (
        message.from_user.id
        if message.from_user else None
    )

    status = await message.reply_text(
        bot_header() + "🔎 गाना खोज रहा हूँ..."
    )

    try:
        song = await asyncio.to_thread(
            search_youtube,
            query
        )

        if not song:
            await status.edit_text(
                bot_header() + "❌ कोई गाना नहीं मिला।"
            )
            return

        chat_id = message.chat.id

        vc_missing_chats.discard(chat_id)

        song["requester"] = requester
        song["requester_id"] = requester_id

        queues[chat_id].append(song)

        position = len(queues[chat_id])

        if chat_id in current_songs:
            schedule_preload(chat_id)

        if (
            chat_id in current_songs
            or chat_id in playback_starting
            or chat_id in skip_in_progress
        ):
            await status.edit_text(
                bot_header()
                + "✅ <b>QUEUE में जोड़ा गया</b>\n\n"
                + f"🎶 {safe_text(song['title'])}\n"
                + f"👤 Requested By: "
                + requester_link(requester_id, requester)
                + f"\n🔢 Queue Position: {position}",
                reply_markup=music_keyboard(chat_id)
            )
            return

        await status.edit_text(
            bot_header() + "⚡ Audio तैयार किया जा रहा है..."
        )

        success = await play_next(chat_id)

        if not success and chat_id in vc_missing_chats:
            vc_started, vc_detail = await start_voice_chat(chat_id)

            if vc_started:
                vc_missing_chats.discard(chat_id)

                await status.edit_text(
                    bot_header()
                    + "🎙️ Voice Chat चालू हुआ, गाना शुरू कर रहा हूँ..."
                )

                success = await play_next(chat_id)

            else:
                print(
                    f"⚠️ Automatic VC start failed "
                    f"{chat_id}: {vc_detail}"
                )

        if success:
            try:
                await status.delete()
            except Exception:
                pass

        else:
            if chat_id in vc_missing_chats:
                vc_missing_chats.discard(chat_id)

                await status.edit_text(
                    bot_header()
                    + "⚠️ <b>Voice Chat चालू नहीं है।</b>\n\n"
                    + "Automatic start नहीं हो पाया। UserSession वाले अकाउंट को "
                    + "Admin और Manage Video Chats permission दें, या Telegram में "
                    + "Voice Chat manually शुरू करें। गाना Queue में सुरक्षित है।"
                )

            else:
                await status.edit_text(
                    bot_header()
                    + "❌ गाना शुरू नहीं हो पाया।"
                )

    except Exception as error:
        print(f"❌ PLAY COMMAND ERROR: {error}")
        traceback.print_exc()

        try:
            await status.edit_text(
                bot_header()
                + "❌ गाना खोजने या चलाने में समस्या हुई।"
            )
        except Exception:
            pass


# ==================================================
# PAUSE
# ==================================================

async def pause_action(chat_id):
    if chat_id not in current_songs:
        return False, "अभी कोई गाना नहीं चल रहा है।"

    await calls.pause_stream(chat_id)

    return True, "⏸️ गाना रोक दिया गया है।"


@auto_delete_command
@admin_only
async def pause_command(client, message):
    try:
        ok, result = await pause_action(message.chat.id)

        await message.reply_text(
            bot_header() + result
        )

    except Exception as error:
        print(f"PAUSE ERROR: {error}")

        await message.reply_text(
            "❌ Pause Error"
        )


# ==================================================
# RESUME
# ==================================================

async def resume_action(chat_id):
    if chat_id not in current_songs:
        return False, "अभी कोई गाना नहीं चल रहा है।"

    await calls.resume_stream(chat_id)

    return True, "▶️ गाना फिर शुरू हो गया है।"


@auto_delete_command
@admin_only
async def resume_command(client, message):
    try:
        ok, result = await resume_action(message.chat.id)

        await message.reply_text(
            bot_header() + result
        )

    except Exception as error:
        print(f"RESUME ERROR: {error}")

        await message.reply_text(
            "❌ Resume Error"
        )


# ==================================================
# SKIP
# ==================================================

async def skip_action(chat_id):
    if chat_id in skip_in_progress:
        return False, "Skip पहले से चल रहा है।"

    if chat_id not in current_songs:
        return False, "अभी कोई गाना नहीं चल रहा है।"

    skip_in_progress.add(chat_id)

    try:
        if queues.get(chat_id):
            old_song = current_songs.get(chat_id)

            success = await play_next(chat_id)

            if success:
                if old_song:
                    old_song.clear()

                memory_cleanup(
                    chat_id,
                    reason="instant_skip"
                )

                return True, "⏭️ अगला गाना शुरू हो गया है।"

            return False, "अगला गाना शुरू नहीं हो पाया।"

        # Queue खाली होने पर Assistant को VC से disconnect नहीं करना है।
        # Current stream को pause करके Assistant को Voice Chat में रहने दें।
        try:
            await calls.pause_stream(chat_id)
        except Exception as pause_error:
            print(
                f"⚠️ Skip pause stream warning {chat_id}: "
                f"{type(pause_error).__name__}: {pause_error}"
            )

        old_song = current_songs.pop(chat_id, None)

        if old_song:
            old_song.clear()

        clear_preload(chat_id)

        memory_cleanup(
            chat_id,
            reason="skip_queue_empty"
        )

        return True, "📭 Queue खाली है।"

    finally:
        skip_in_progress.discard(chat_id)


@auto_delete_command
@admin_only
async def skip_command(client, message):
    try:
        ok, result = await skip_action(message.chat.id)

        await message.reply_text(
            bot_header() + result
        )

    except Exception as error:
        print(f"SKIP ERROR: {error}")
        traceback.print_exc()

        await message.reply_text(
            "❌ Skip Error"
        )


# ==================================================
# STOP
# ==================================================

async def stop_action(chat_id):
    if chat_id in stop_in_progress:
        return False, "Stop पहले से चल रहा है।"

    stop_in_progress.add(chat_id)

    try:
        queues[chat_id].clear()

        clear_preload(chat_id)

        old_song = current_songs.pop(chat_id, None)

        if old_song:
            old_song.clear()
            del old_song

        # /stop और /end केवल Music रोकें; Assistant VC में जुड़ा रहेगा।
        # पूरा Voice Chat केवल /endvc से बंद होगा।
        try:
            await calls.pause_stream(chat_id)
        except Exception as error:
            print(
                f"⚠️ Stop pause stream warning {chat_id}: "
                f"{type(error).__name__}: {error}"
            )

        memory_cleanup(
            chat_id,
            reason="stop"
        )

        return True, "⏹️ Playback बंद और Queue साफ कर दी गई है।"

    finally:
        stop_in_progress.discard(chat_id)


@auto_delete_command
@admin_only
async def stop_command(client, message):
    try:
        ok, result = await stop_action(message.chat.id)

        await message.reply_text(
            bot_header() + result
        )

    except Exception as error:
        print(f"STOP ERROR: {error}")
        traceback.print_exc()

        await message.reply_text(
            "❌ Stop Error"
        )


# ==================================================
# END MUSIC SESSION
# ==================================================

@auto_delete_command
@admin_only
async def end_command(client, message):
    try:
        ok, result = await stop_action(message.chat.id)

        await message.reply_text(
            bot_header() + "🔚 " + result
        )

    except Exception as error:
        print(f"END ERROR: {error}")
        traceback.print_exc()

        await message.reply_text(
            "❌ End Error"
        )


# ==================================================
# LOOP
# ==================================================

@auto_delete_command
@admin_only
async def loop_command(client, message):
    chat_id = message.chat.id

    if chat_id in loop_enabled:
        loop_enabled.discard(chat_id)
        result = "🔁 Loop बंद कर दिया गया।"

    else:
        loop_enabled.add(chat_id)
        result = (
            "🔁 Loop चालू है। "
            "गाना खत्म होते ही वही गाना फिर से चलेगा।"
        )

    await message.reply_text(
        bot_header() + result,
        reply_markup=music_keyboard(chat_id)
    )


# ==================================================
# QUEUE
# ==================================================

@auto_delete_command
@admin_only
async def queue_command(client, message):
    chat_id = message.chat.id

    await message.reply_text(
        queue_text(chat_id),
        reply_markup=music_keyboard(chat_id),
        disable_web_page_preview=True
    )


# ==================================================
# HOST RESTART
# ==================================================

@auto_delete_command
async def restart_command(client, message):
    if (
        not message.from_user
        or not OWNER_ID_TEXT.isdigit()
        or str(message.from_user.id) != OWNER_ID_TEXT
    ):
        await message.reply_text(
            "⛔ यह command सिर्फ bot owner चला सकता है।"
        )
        return

    if not SILLYDEV_API_KEY:
        await message.reply_text(
            "❌ SILLYDEV_API_KEY .env में नहीं मिली।"
        )
        return

    try:
        status_message = await message.reply_text(
            "Pandey Music Bot restarting"
        )

        save_restart_status(
            status_message.chat.id,
            status_message.id
        )

    except Exception as error:
        print(f"❌ Restart status save failed: {error}")
        return

    def request_restart():
        return requests.post(
            f"{SILLYDEV_API_URL}/servers/{SILLYDEV_SERVER_ID}/power",
            headers={
                "Authorization": f"Bearer {SILLYDEV_API_KEY}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json={"signal": "restart"},
            timeout=15,
        )

    try:
        response = await asyncio.to_thread(request_restart)

        if response.status_code == 204:
            print("🔄 SillyDev restart request accepted.")
            return

        print(
            f"❌ SillyDev restart failed: "
            f"HTTP {response.status_code}"
        )

        try:
            await status_message.edit_text(
                "Pandey Music Bot restart failed"
            )
        except Exception as edit_error:
            print(
                f"⚠️ Restart failure message edit failed: "
                f"{edit_error}"
            )

        clear_restart_status()

    except requests.RequestException as error:
        print(
            f"❌ SillyDev restart connection error: "
            f"{type(error).__name__}: {error}"
        )

        try:
            await status_message.edit_text(
                "Pandey Music Bot restart failed"
            )
        except Exception as edit_error:
            print(
                f"⚠️ Restart failure message edit failed: "
                f"{edit_error}"
            )

        clear_restart_status()


# ==================================================
# CALLBACK BUTTONS
# ==================================================

async def music_callback(client, callback_query):
    data = callback_query.data.split(":")

    if len(data) != 3:
        await callback_query.answer(
            "Invalid Button",
            show_alert=True
        )
        return

    _, action, target_chat = data

    try:
        target_chat = int(target_chat)

    except ValueError:
        await callback_query.answer(
            "Invalid Chat",
            show_alert=True
        )
        return

    if callback_query.message.chat.id != target_chat:
        await callback_query.answer(
            "यह बटन दूसरे ग्रुप का है।",
            show_alert=True
        )
        return

    if not await is_group_admin(
        target_chat,
        getattr(getattr(callback_query, "from_user", None), "id", None)
    ):
        await callback_query.answer(
            "⛔ Music Controls केवल Group Admin चला सकते हैं।",
            show_alert=True
        )
        return

    try:
        if action == "pause":
            ok, result = await pause_action(target_chat)

        elif action == "resume":
            ok, result = await resume_action(target_chat)

        elif action == "skip":
            ok, result = await skip_action(target_chat)

        elif action == "stop":
            ok, result = await stop_action(target_chat)

        elif action == "end":
            ok, result = await stop_action(target_chat)

        elif action == "loop":
            if target_chat in loop_enabled:
                loop_enabled.discard(target_chat)
                ok, result = True, "🔁 Loop बंद कर दिया गया।"

            else:
                loop_enabled.add(target_chat)
                ok, result = True, "🔁 Loop चालू है।"

        elif action in ("queue", "refresh"):
            await callback_query.message.edit_text(
                queue_text(target_chat),
                reply_markup=music_keyboard(target_chat),
                disable_web_page_preview=True
            )

            await callback_query.answer(
                "📋 Queue Updated"
            )
            return

        else:
            await callback_query.answer(
                "Unknown Button",
                show_alert=True
            )
            return

        await callback_query.answer(result)

        if action in ("stop", "end"):
            await callback_query.message.edit_text(
                bot_header()
                + "⏹️ <b>PLAYBACK ENDED</b>\n"
                + "📭 Queue साफ कर दी गई है।",
                reply_markup=None
            )

        elif action == "skip":
            current = current_songs.get(target_chat)

            if current:
                await callback_query.message.edit_text(
                    now_playing_text(current),
                    reply_markup=music_keyboard(target_chat)
                )

            else:
                await callback_query.message.edit_text(
                    bot_header() + result,
                    reply_markup=None
                )

        elif action in ("pause", "resume", "loop"):
            current = current_songs.get(target_chat)

            if current:
                await callback_query.message.edit_text(
                    now_playing_text(current),
                    reply_markup=music_keyboard(target_chat)
                )

            elif action == "loop":
                await callback_query.message.edit_text(
                    queue_text(target_chat),
                    reply_markup=music_keyboard(target_chat),
                    disable_web_page_preview=True
                )

    except Exception as error:
        print(f"❌ CALLBACK ERROR: {error}")
        traceback.print_exc()

        try:
            await callback_query.answer(
                "❌ Action पूरा नहीं हुआ।",
                show_alert=True
            )
        except Exception:
            pass


# ==================================================
# TELEGRAM BOT COMMAND MENU
# ==================================================

async def register_bot_commands():
    commands = [
        BotCommand("start", "Start Pandey Music Bot"),
        BotCommand("play", "Play a YouTube song"),
        BotCommand("startvc", "Start group Voice Chat"),
        BotCommand("endvc", "End complete group Voice Chat"),
        BotCommand("pause", "Pause current song"),
        BotCommand("resume", "Resume current song"),
        BotCommand("skip", "Play the next song"),
        BotCommand("stop", "Stop music and clear queue"),
        BotCommand("end", "End music session"),
        BotCommand("queue", "Show music queue"),
        BotCommand("loop", "Toggle song loop"),
        BotCommand("restart", "Restart bot server (Owner only)"),
    ]

    await bot.set_bot_commands(
        commands,
        scope=BotCommandScopeDefault()
    )

    await bot.set_bot_commands(
        commands,
        scope=BotCommandScopeAllGroupChats()
    )

    print("✅ Default Commands Menu Updated")
    print("✅ All Group Chats Commands Menu Updated")


# ==================================================
# MAIN
# ==================================================

async def main():
    global bot, user, calls, USER_SESSION_ID

    print("🤖 PANDEY MUSIC BOT Starting...")

    bot = Client(
        "PandeyMusicBot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN
    )

    user = Client(
        "UserSession",
        api_id=API_ID,
        api_hash=API_HASH
    )

    calls = PyTgCalls(user)

    handlers = [
        ("start", start_command),
        ("play", play_command),
        ("startvc", startvc_command),
        ("endvc", endvc_command),
        ("pause", pause_command),
        ("resume", resume_command),
        ("skip", skip_command),
        ("stop", stop_command),
        ("end", end_command),
        ("queue", queue_command),
        ("loop", loop_command),
        ("restart", restart_command)
    ]

    try:
        await bot.start()

        print("✅ Bot Started")

        await register_bot_commands()

        await update_restart_status(
            "Pandey Music Bot restart successful"
        )

        await user.start()

        print("✅ User Session Started")

        me = await user.get_me()
        USER_SESSION_ID = me.id

        print(f"👤 Account: {me.first_name}")

        if me.is_bot:
            raise RuntimeError(
                "UserSession में Normal User Account का session चाहिए।"
            )

        await calls.start()

        print("✅ PyTgCalls Started")

        calls.on_update(
            call_filters.stream_end()
        )(stream_ended_handler)

        calls.on_update(
            call_filters.call_participant()
        )(voice_participant_handler)

        bot.add_handler(
            MessageHandler(
                group_service_handler,
                filters.group & filters.service
            )
        )

        print("✅ Group Service Notifications Enabled")
        print("✅ Voice Chat Participant Notifications Enabled")
        print("✅ VC Join/Leave Auto Delete: 5 Seconds")
        print("✅ Non-Blocking Command Auto Delete Enabled")
        print("✅ Voice Chat Auto-Start Enabled (PyTgCalls auto_start=True)")
        print("✅ VC End Queue/Task Cleanup Enabled")
        print("✅ Per-Group VC Generation Guard Enabled")
        print("✅ Admin-Only Music Controls Enabled (/play remains public)")
        print("✅ Complete Voice Chat End Enabled")
        print("✅ Next Song Audio Preload Enabled")

        for command_name, callback in handlers:
            bot.add_handler(
                MessageHandler(
                    callback,
                    filters.command(command_name)
                )
            )

            print(f"✅ /{command_name} Registered")

        bot.add_handler(
            CallbackQueryHandler(
                music_callback,
                filters.regex(r"^music:")
            )
        )

        print("🎵 PANDEY MUSIC BOT ONLINE!")
        print("👑 POWERED BY @The_PANDEY_G")
        print("🌐 Multi-Group Queue Enabled!")

        await asyncio.Event().wait()

    except Exception as error:
        print(f"❌ MAIN ERROR: {error}")
        traceback.print_exc()
        raise

    finally:
        print("🛑 Bot बंद हो रहा है...")

        for song in list(current_songs.values()):
            if isinstance(song, dict):
                song.clear()

        current_songs.clear()

        for queue in list(queues.values()):
            queue.clear()

        queues.clear()

        playback_starting.clear()
        skip_in_progress.clear()
        stop_in_progress.clear()
        vc_missing_chats.clear()
        loop_enabled.clear()
        chat_generation.clear()
        stream_started_at.clear()

        for task in list(preload_tasks.values()):
            if not task.done():
                task.cancel()

        preload_tasks.clear()
        preloaded_audio.clear()

        try:
            if calls:
                await calls.stop()
        except Exception:
            traceback.print_exc()

        try:
            if user and user.is_connected:
                await user.stop()
        except Exception:
            traceback.print_exc()

        try:
            if bot and bot.is_connected:
                await bot.stop()
        except Exception:
            traceback.print_exc()

        try:
            http.close()
        except Exception:
            pass

        cleanup_all()

        bot = None
        user = None
        calls = None


# ==================================================
# AUTO RESTART SUPERVISOR
# ==================================================

async def run_forever():
    restart_delay = RESTART_DELAY

    while True:
        try:
            await main()

            print("⚠️ Bot unexpectedly stopped.")

        except Exception as error:
            print(
                f"❌ BOT CRASH: "
                f"{type(error).__name__}: {error}"
            )

            traceback.print_exc()

        print(
            f"🔄 Bot {restart_delay} सेकंड बाद Restart होगा..."
        )

        await asyncio.sleep(restart_delay)

        restart_delay = min(
            restart_delay * 2,
            MAX_RESTART_DELAY
        )


# ==================================================
# RUN
# ==================================================

if __name__ == "__main__":
    try:
        asyncio.run(run_forever())

    except KeyboardInterrupt:
        print("🛑 Bot manually बंद किया गया।")
