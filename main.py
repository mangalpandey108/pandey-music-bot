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
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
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

# SillyDev API
SILLYDEV_API_KEY = os.getenv("SILLYDEV_API_KEY", "").strip()
OWNER_ID_TEXT = os.getenv("OWNER_ID", "").strip()

SILLYDEV_SERVER_ID = "92eaec77"
SILLYDEV_API_URL = "https://sillydev.co.uk/panel/api/client"

# Restart status file: restart के बाद भी यह file उपलब्ध रहनी चाहिए।
RESTART_STATUS_FILE = BASE_DIR / "restart_status.json"

if not API_ID_TEXT.isdigit() or not API_HASH or not BOT_TOKEN:
    raise ValueError("API_ID, API_HASH और BOT_TOKEN .env में जाँचें।")

API_ID = int(API_ID_TEXT)

BOT_TITLE = "🎵 PANDEY MUSIC BOT"
POWERED_BY = "👑 POWERED BY @The_PANDEY_G"

RESTART_DELAY = 10
MAX_RESTART_DELAY = 60

# हर गाने के बाद Python garbage collection
CLEANUP_AFTER_TRACK = True

# Telegram FloodWait पर अधिकतम अतिरिक्त retry
TELEGRAM_RETRIES = 3


# ==================================================
# GLOBALS
# ==================================================

bot = None
user = None
calls = None

queues = defaultdict(deque)
current_songs = {}

# जिन chats में Loop चालू है, वहाँ track खत्म होने पर वही गाना दोबारा queue होगा।
loop_enabled = set()

playback_starting = set()
skip_in_progress = set()
stop_in_progress = set()

# जिन chats में VC उपलब्ध नहीं मिला, वहाँ सही संदेश दिखाने के लिए।
vc_missing_chats = set()

# Queue के अगले गाने का direct audio URL पहले से तैयार रखने के लिए।
preloaded_audio = {}
preload_tasks = {}
PRELOAD_URL_TTL = 20 * 60  # YouTube direct URL को अधिकतम 20 मिनट cache करें।

http = requests.Session()


# ==================================================
# RESTART STATUS HELPERS
# ==================================================

def save_restart_status(chat_id, message_id):
    """Restart के बाद status message edit करने के लिए IDs सेव करें।"""

    data = {
        "chat_id": chat_id,
        "message_id": message_id
    }

    RESTART_STATUS_FILE.write_text(
        json.dumps(data),
        encoding="utf-8"
    )


def clear_restart_status():
    """Restart status file हटाएँ।"""

    try:
        RESTART_STATUS_FILE.unlink(missing_ok=True)
    except Exception as error:
        print(f"⚠️ Restart status file हट नहीं सकी: {error}")


async def update_restart_status(text):
    """
    Bot start होने के बाद pending restart message edit करें।
    Successful तभी लिखा जाएगा जब नया process bot.start() तक पहुँच जाए।
    """

    if not RESTART_STATUS_FILE.exists():
        return

    try:
        data = json.loads(
            RESTART_STATUS_FILE.read_text(encoding="utf-8")
        )

        chat_id = int(data["chat_id"])
        message_id = int(data["message_id"])

        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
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
    """
    Python के unused objects हटाता है।
    Active stream या दूसरे chats की Queue को नहीं छूता।
    """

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
            f"Reason: {reason} | "
            f"Collected: {collected}"
        )

    except Exception as error:
        print(f"⚠️ MEMORY CLEANUP ERROR: {error}")


def cleanup_all():
    """Shutdown के समय सभी अस्थायी Python objects साफ करना।"""

    try:
        gc.collect()
        print("🧹 Final garbage collection completed")

    except Exception:
        traceback.print_exc()


# ==================================================
# TELEGRAM FLOODWAIT HELPER
# ==================================================

async def telegram_send(chat_id, text, **kwargs):
    """
    Telegram FloodWait आने पर निर्धारित समय तक इंतजार करके retry करता है।
    """

    for attempt in range(TELEGRAM_RETRIES + 1):
        try:
            return await bot.send_message(
                chat_id,
                text,
                **kwargs
            )

        except FloodWait as error:
            wait_time = int(error.value) + 1

            print(
                f"⏳ Telegram FloodWait: "
                f"{wait_time}s | Chat: {chat_id}"
            )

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
    """Pyrogram User या participant से सुरक्षित display name बनाएँ।"""
    if not person:
        return "Unknown"

    first = getattr(person, "first_name", None)
    last = getattr(person, "last_name", None)
    full = " ".join(part for part in (first, last) if part)
    return full or getattr(person, "title", None) or "Unknown"


def member_info_block(person):
    """Name, clickable mention, username और Telegram user ID।"""
    user_id = getattr(person, "id", None)
    name = telegram_user_name(person)
    username = getattr(person, "username", None)

    username_text = f"@{safe_text(username)}" if username else "Not Set"
    user_id_text = str(user_id) if user_id else "Not Available"

    return (
        f"👤 <b>Name:</b> {requester_link(user_id, name)}\n"
        f"🔗 <b>Username:</b> {username_text}\n"
        f"🆔 <b>User ID:</b> <code>{safe_text(user_id_text)}</code>"
    )


def owner_footer():
    return (
        "\n━━━━━━━━━━━━━━━━━━\n"
        "<b>Owner - @The_PANDEY_G</b>"
    )


async def resolve_call_user(user_id):
    """Voice Chat participant ID से user details प्राप्त करने की कोशिश।"""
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


async def group_service_handler(client, message):
    """Welcome, Group leave, VC start/end और VC invite notifications।"""
    chat_id = message.chat.id

    try:
        if message.new_chat_members:
            for person in message.new_chat_members:
                # Bot खुद group में add हुआ हो तो welcome spam न करे।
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
            starter = message.from_user
            text = "🎙️ <b>VOICE CHAT STARTED!</b>\n\n"
            if starter:
                text += member_info_block(starter) + "\n\n"
            text += "Group में Voice Chat शुरू हो गया है।" + owner_footer()
            await telegram_send(chat_id, text, disable_web_page_preview=True)

        if message.video_chat_ended:
            text = (
                "🔴 <b>VOICE CHAT ENDED</b>\n\n"
                "Group का Voice Chat बंद हो गया है।"
                + owner_footer()
            )
            await telegram_send(chat_id, text, disable_web_page_preview=True)

        invited = getattr(message, "video_chat_members_invited", None)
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
            await telegram_send(chat_id, text, disable_web_page_preview=True)

    except Exception as error:
        print(
            f"⚠️ GROUP SERVICE NOTIFICATION ERROR "
            f"{chat_id}: {type(error).__name__}: {error}"
        )
        traceback.print_exc()


async def voice_participant_handler(_, update):
    """PyTgCalls से Voice Chat participants के Join/Leave updates।"""
    try:
        chat_id = getattr(update, "chat_id", None)
        participant = getattr(update, "participant", None)
        action = getattr(update, "action", None)

        action_name = getattr(action, "name", str(action)).upper()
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

        # कुछ PyTgCalls builds में participant.peer में user_id रहता है।
        if not isinstance(user_id, int):
            peer = getattr(participant, "peer", None)
            user_id = getattr(peer, "user_id", None)

        person = await resolve_call_user(user_id)
        if person:
            info = member_info_block(person)
        else:
            name = f"User {user_id}" if user_id else "Unknown"
            info = (
                f"👤 <b>Name:</b> "
                f"{requester_link(user_id, name)}\n"
                "🔗 <b>Username:</b> Not Available\n"
                f"🆔 <b>User ID:</b> "
                f"<code>{safe_text(user_id or 'Not Available')}</code>"
            )

        await telegram_send(
            chat_id,
            heading + "\n\n" + info + "\n\n" + detail + owner_footer(),
            disable_web_page_preview=True
        )

    except Exception as error:
        print(
            f"⚠️ VOICE PARTICIPANT NOTIFICATION ERROR: "
            f"{type(error).__name__}: {error}"
        )
        traceback.print_exc()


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
        await message.delete()
        print("🗑️ Command Message Deleted")

    except FloodWait as error:
        print(f"⏳ Delete FloodWait: {error.value}s")
        await asyncio.sleep(int(error.value) + 1)

        try:
            await message.delete()
        except Exception:
            pass

    except Exception as error:
        print(f"⚠️ Message Delete नहीं हुआ: {error}")


def auto_delete_command(func):
    @wraps(func)
    async def wrapper(client, message, *args, **kwargs):
        await safe_delete(message)

        return await func(
            client,
            message,
            *args,
            **kwargs
        )

    return wrapper


# ==================================================
# NOW PLAYING TEXT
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
    """
    yt-dlp का temporary object function समाप्त होने पर
    अपने आप release हो जाता है।
    """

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

            # Unneeded metadata reference हटाएँ
            del info

        print(
            f"⚡ Extraction Time: "
            f"{time.perf_counter() - start:.2f}s"
        )

        return audio_url

    finally:
        # Function समाप्त होने पर local references release होंगे
        gc.collect()


# ==================================================
# NEXT SONG PRELOAD
# ==================================================

def clear_preload(chat_id):
    """किसी chat का cached URL और चल रहा preload task साफ करें।"""
    preloaded_audio.pop(chat_id, None)
    task = preload_tasks.pop(chat_id, None)
    if task and not task.done():
        task.cancel()


async def _preload_next_song(chat_id):
    """Queue के अगले गाने का YouTube audio URL background में तैयार करें।"""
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

        print(f"⚡ PRELOADING NEXT SONG: {next_song.get('title', 'Unknown')} | {chat_id}")
        audio_url = await asyncio.to_thread(extract_audio_url, video_url)

        # Extraction के दौरान Queue बदल गई हो तो गलत गाने का URL cache न करें।
        if queues.get(chat_id) and queues[chat_id][0].get("url") == video_url:
            preloaded_audio[chat_id] = {
                "song_url": video_url,
                "audio_url": audio_url,
                "created_at": time.time(),
            }
            print(f"✅ NEXT SONG PRELOADED: {next_song.get('title', 'Unknown')} | {chat_id}")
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
    """Queue में अगला गाना हो तो एक background preload शुरू करें।"""
    if not queues.get(chat_id):
        return

    existing_task = preload_tasks.get(chat_id)
    if existing_task and not existing_task.done():
        return

    preload_tasks[chat_id] = asyncio.create_task(_preload_next_song(chat_id))


async def get_audio_url_for_song(chat_id, song):
    """पहले से तैयार URL इस्तेमाल करें; न मिले तो नया extraction करें।"""
    # अगर preload अभी चल रहा है तो उसे थोड़ी देर पूरा होने दें,
    # ताकि Skip पर वही YouTube extraction दोबारा न करनी पड़े।
    task = preload_tasks.get(chat_id)
    if task and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=20)
        except asyncio.TimeoutError:
            print(f"⚠️ PRELOAD WAIT TIMEOUT: {chat_id}; extracting directly")
        except Exception as error:
            print(f"⚠️ PRELOAD WAIT ERROR {chat_id}: {error}")

    cached = preloaded_audio.get(chat_id)
    if cached:
        is_match = cached.get("song_url") == song.get("url")
        is_fresh = time.time() - cached.get("created_at", 0) < PRELOAD_URL_TTL
        if is_match and is_fresh and cached.get("audio_url"):
            preloaded_audio.pop(chat_id, None)
            print(f"🚀 USING PRELOADED AUDIO: {song.get('title', 'Unknown')}")
            return cached["audio_url"]
        preloaded_audio.pop(chat_id, None)

    return await asyncio.to_thread(extract_audio_url, song["url"])


# ==================================================
# VOICE CHAT START
# ==================================================

async def start_voice_chat(chat_id):
    """UserSession से Telegram Voice Chat बनाने की कोशिश करें।"""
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
        # Telegram के call update को PyTgCalls तक पहुँचने के लिए छोटा समय दें।
        await asyncio.sleep(1)
        return True, "Voice Chat शुरू कर दिया गया है।"

    except Exception as error:
        error_text = str(error).upper()
        error_name = type(error).__name__.upper()

        # Telegram यही error देता है जब Voice Chat पहले से चालू हो।
        if "GROUPCALL_ALREADY_EXISTS" in error_text or "GROUPCALL_ALREADY_EXISTS" in error_name:
            print(f"ℹ️ VOICE CHAT ALREADY ACTIVE: {chat_id}")
            return True, "Voice Chat पहले से चालू है।"

        print(f"❌ START VOICE CHAT ERROR {chat_id}: {type(error).__name__}: {error}")
        return False, str(error)


@auto_delete_command
async def startvc_command(client, message):
    chat_id = message.chat.id
    status = await message.reply_text(bot_header() + "🎙️ Voice Chat शुरू कर रहा हूँ...")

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
# PLAY NEXT
# ==================================================

async def play_next(chat_id):
    if chat_id in playback_starting:
        return False

    playback_starting.add(chat_id)

    try:
        # एक गाना फेल होने पर Queue के अगले गाने की कोशिश
        while queues.get(chat_id):

            song = queues[chat_id].popleft()
            audio_url = None
            media_stream = None

            try:
                print(
                    f"🔎 Preparing: {song.get('title', 'Unknown')}"
                )

                audio_url = await get_audio_url_for_song(chat_id, song)

                media_stream = MediaStream(
                    audio_url,
                    AudioQuality.HIGH
                )

                # auto_start=False: VC बंद हो तो नया VC अपने आप न बनाए।
                # NoActiveGroupCall आने पर नीचे song को Queue में वापस रखा जाएगा।
                await calls.play(
                    chat_id,
                    media_stream,
                    config=GroupCallConfig(auto_start=False)
                )

                # Playback object को calls संभालता है।
                # Bot में direct URL reference रखने की जरूरत नहीं।
                del media_stream
                media_stream = None

                del audio_url
                audio_url = None

                current_songs[chat_id] = song
                schedule_preload(chat_id)

                try:
                    await telegram_send(
                        chat_id,
                        now_playing_text(song),
                        reply_markup=music_keyboard(chat_id),
                        disable_web_page_preview=True
                    )

                except Exception as send_error:
                    print(
                        f"⚠️ Now Playing message failed: "
                        f"{send_error}"
                    )

                print(
                    f"🎵 Playing: {song['title']} | "
                    f"Requester: {song['requester']} | "
                    f"ID: {song.get('requester_id')}"
                )

                return True

            except Exception as error:
                error_name = type(error).__name__
                print(
                    f"❌ SONG PLAY ERROR {chat_id}: "
                    f"{error_name}: {error}"
                )

                traceback.print_exc()

                # VC बंद होने पर गाना Queue में सुरक्षित रखें।
                if (
                    "NoActiveGroupCall" in error_name
                    or "GROUPCALL_NOT_FOUND" in str(error).upper()
                    or "NO_ACTIVE_GROUP_CALL" in str(error).upper()
                ):
                    queues[chat_id].appendleft(song)
                    vc_missing_chats.add(chat_id)
                    if audio_url:
                        preloaded_audio[chat_id] = {
                            "song_url": song.get("url"),
                            "audio_url": audio_url,
                            "created_at": time.time(),
                        }
                    audio_url = None
                    media_stream = None

                    print(
                        f"⚠️ No active Voice Chat in {chat_id}; "
                        "song kept in queue."
                    )
                    return False

                # Failed song metadata release
                song.clear()
                del song

                # Failed extraction के references हटाएँ
                audio_url = None
                media_stream = None

                memory_cleanup(
                    chat_id,
                    reason="song_play_failed"
                )

                try:
                    await telegram_send(
                        chat_id,
                        bot_header()
                        + "❌ यह गाना नहीं चल पाया। "
                        + "अगले गाने की कोशिश कर रहा हूँ।"
                    )
                except Exception as notify_error:
                    print(
                        f"⚠️ Error message failed: {notify_error}"
                    )

                continue

        current_songs.pop(chat_id, None)

        memory_cleanup(
            chat_id,
            reason="queue_finished"
        )

        return False

    finally:
        playback_starting.discard(chat_id)


# ==================================================
# STREAM END
# ==================================================

async def stream_ended_handler(_, update: StreamEnded):
    chat_id = update.chat_id

    print(f"🏁 STREAM ENDED: {chat_id}")

    # Skip / Stop के दौरान आने वाले पुराने event को ignore करें
    if (
        chat_id in skip_in_progress
        or chat_id in stop_in_progress
    ):
        return

    old_song = current_songs.pop(chat_id, None)

    if old_song:
        if chat_id in loop_enabled:
            # वही गाना Queue के आगे डालें ताकि खत्म होते ही फिर शुरू हो।
            queues[chat_id].appendleft(old_song)
        else:
            old_song.clear()
            del old_song

    # पुराने track का cleanup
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
# START
# ==================================================

@auto_delete_command
async def start_command(client, message):
    await message.reply_text(
        bot_header()
        + "ऑनलाइन है! 🎧\n\n"
        + "<b>COMMANDS</b>\n"
        + "/play गाने का नाम\n"
        + "/startvc (Voice Chat शुरू करें)\n"
        + "/pause\n"
        + "/resume\n"
        + "/skip\n"
        + "/stop\n"
        + "/end\n"
        + "/queue\n"
        + "/loop (Loop On/Off)\n"
        + "/restart",
        disable_web_page_preview=True
    )


# ==================================================
# PLAY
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
                + requester_link(
                    requester_id,
                    requester
                )
                + f"\n🔢 Queue Position: {position}",
                reply_markup=music_keyboard(chat_id)
            )
            return

        await status.edit_text(
            bot_header() + "⚡ Audio तैयार किया जा रहा है..."
        )

        success = await play_next(chat_id)

        # VC बंद हो तो UserSession से उसे बनाने की कोशिश करें,
        # फिर Queue में सुरक्षित गाने को चलाएँ।
        if not success and chat_id in vc_missing_chats:
            vc_started, vc_detail = await start_voice_chat(chat_id)
            if vc_started:
                vc_missing_chats.discard(chat_id)
                await status.edit_text(
                    bot_header() + "🎙️ Voice Chat चालू हुआ, गाना शुरू कर रहा हूँ..."
                )
                success = await play_next(chat_id)
            else:
                print(f"⚠️ Automatic VC start failed {chat_id}: {vc_detail}")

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
        # अगला track मौजूद है तो leave_call न करें। calls.play उसी active
        # Group Call में नया stream set करके current audio replace कर सकता है।
        if queues.get(chat_id):
            old_song = current_songs.get(chat_id)
            success = await play_next(chat_id)

            if success:
                if old_song:
                    old_song.clear()
                memory_cleanup(chat_id, reason="instant_skip")
                return True, "⏭️ अगला गाना शुरू हो गया है।"

            return False, "अगला गाना शुरू नहीं हो पाया।"

        # Queue खाली हो तो ही Voice Chat से disconnect करें।
        await calls.leave_call(chat_id)
        old_song = current_songs.pop(chat_id, None)
        if old_song:
            old_song.clear()
        clear_preload(chat_id)
        memory_cleanup(chat_id, reason="skip_queue_empty")
        return True, "📭 Queue खाली है।"

    finally:
        skip_in_progress.discard(chat_id)


@auto_delete_command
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

        try:
            await calls.leave_call(chat_id)
        except Exception as error:
            print(f"⚠️ Leave Call: {error}")

        memory_cleanup(
            chat_id,
            reason="stop"
        )

        return True, "⏹️ Playback बंद और Queue साफ कर दी गई है।"

    finally:
        stop_in_progress.discard(chat_id)


@auto_delete_command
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
# END
# ==================================================

@auto_delete_command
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
async def loop_command(client, message):
    chat_id = message.chat.id

    if chat_id in loop_enabled:
        loop_enabled.discard(chat_id)
        result = "🔁 Loop बंद कर दिया गया।"
    else:
        loop_enabled.add(chat_id)
        result = "🔁 Loop चालू है। गाना खत्म होते ही वही गाना फिर से चलेगा।"

    await message.reply_text(
        bot_header() + result,
        reply_markup=music_keyboard(chat_id)
    )


# ==================================================
# QUEUE
# ==================================================

@auto_delete_command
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
    # केवल configured owner को अनुमति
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

    # पहले status message भेजें और उसके IDs restart से पहले सेव करें।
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

        # 204 का अर्थ request स्वीकार हुई; यह अपने आप में restart पूरा होने का प्रमाण नहीं।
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
            print(f"⚠️ Restart failure message edit failed: {edit_error}")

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
            print(f"⚠️ Restart failure message edit failed: {edit_error}")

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
# MAIN
# ==================================================

async def main():
    global bot, user, calls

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

        # Bot सच में Telegram से connect होने के बाद ही successful लिखें।
        await update_restart_status(
            "Pandey Music Bot restart successful"
        )

        await user.start()
        print("✅ User Session Started")

        me = await user.get_me()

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

        # Voice Chat participant Join/Leave events (PyTgCalls 3.x)
        calls.on_update(
            call_filters.call_participant()
        )(voice_participant_handler)

        # Group join/leave तथा Telegram Voice Chat service messages
        bot.add_handler(
            MessageHandler(
                group_service_handler,
                filters.group & filters.service
            )
        )

        print("✅ Welcome / Group Leave Notifications Enabled")
        print("✅ Voice Chat Started / Ended / Invite Notifications Enabled")
        print("✅ Voice Chat Participant Join / Leave Notifications Enabled")
        print("✅ Voice Chat Auto-Start Enabled: /play and /startvc")
        print("✅ Next Song Audio Preload Enabled")
        print("✅ Instant Skip Enabled: active call is reused")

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

        print("✅ Instant Auto Delete Enabled")
        print("✅ Memory Cleanup Enabled")
        print("✅ FloodWait Handling Enabled")
        print("✅ Auto Recovery Enabled")
        print("✅ Music Buttons Registered")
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

        # Shutdown पर current songs और queues के references हटाएँ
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
