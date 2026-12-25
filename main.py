import os
import asyncio
import traceback
import time
import json
import requests
import yt_dlp
import gc
import sqlite3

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
from pyrogram.errors import FloodWait, MessageNotModified

from pytgcalls import PyTgCalls
from pytgcalls import filters as call_filters
from pytgcalls.types import (
    MediaStream,
    AudioQuality,
    StreamEnded,
    GroupCallConfig,
)


async def safe_edit_text(message, *args, **kwargs):
    """Edit a Telegram message; identical content is a harmless no-op."""
    try:
        return await message.edit_text(*args, **kwargs)
    except MessageNotModified:
        return None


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

SILLYDEV_SERVER_ID = os.getenv("SILLYDEV_SERVER_ID", "").strip()
SILLYDEV_API_URL = "https://sillydev.co.uk/panel/api/client"

RESTART_STATUS_FILE = BASE_DIR / "restart_status.json"

RESTART_DELAY = 10
MAX_RESTART_DELAY = 60

TELEGRAM_RETRIES = 3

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
intentional_vc_leaves = set()

# Every VC end/restart changes this generation. Old extraction/playback work
# is not allowed to start audio in a newer or ended VC session.
chat_generation = defaultdict(int)
USER_SESSION_ID = None

stream_started_at = {}
progress_tasks = {}
control_locks = defaultdict(asyncio.Lock)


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

    stop_progress_updater(chat_id)
    song = current_songs.pop(chat_id, None)
    if isinstance(song, dict):
        song.clear()

    stream_started_at.pop(chat_id, None)
    loop_enabled.discard(chat_id)
    vc_missing_chats.add(chat_id)

    # Telegram can end and silently recreate a group call. Release the old
    # PyTgCalls/NTgCalls session so the next /play cannot reuse stale state.
    await reset_stale_call_state(chat_id, reason=reason)

    print(
        f"🧹 VC STATE RESET | Chat={chat_id} | "
        f"Generation={chat_generation[chat_id]} | Reason={reason}"
    )
    memory_cleanup(chat_id, reason=reason)


async def reset_stale_call_state(chat_id, reason="voice_chat_reset"):
    """Clear PyTgCalls' old per-chat session after Telegram ends a VC."""
    if not calls:
        vc_missing_chats.add(chat_id)
        return

    intentional_vc_leaves.add(chat_id)
    try:
        await calls.leave_call(chat_id)
        print(
            f"🧹 PYTGCALLS SESSION RESET | Chat={chat_id} | "
            f"Reason={reason}"
        )
    except Exception as error:
        error_name = type(error).__name__.upper()
        error_text = str(error).upper()
        expected = (
            "CONNECTIONNOTFOUND", "NOTINCALL", "NOACTIVECALL",
            "GROUPCALLNOTFOUND", "NO_ACTIVE_GROUP_CALL",
        )
        if any(token in error_name or token in error_text for token in expected):
            print(
                f"ℹ️ OLD VC SESSION ALREADY GONE | Chat={chat_id} | "
                f"{type(error).__name__}"
            )
        else:
            print(
                f"⚠️ PYTGCALLS RESET WARNING | Chat={chat_id} | "
                f"{type(error).__name__}: {error}"
            )
    finally:
        vc_missing_chats.add(chat_id)

        async def expire_reset_marker(target_chat):
            await asyncio.sleep(15)
            intentional_vc_leaves.discard(target_chat)

        asyncio.create_task(expire_reset_marker(chat_id))


async def leave_assistant_from_vc(chat_id, reason="idle"):
    """Disconnect the assistant when it has no audio to play."""
    if not calls:
        vc_missing_chats.add(chat_id)
        return

    intentional_vc_leaves.add(chat_id)
    try:
        await calls.leave_call(chat_id)
        print(f"👋 ASSISTANT LEFT VC | Chat={chat_id} | Reason={reason}")
    except Exception as error:
        error_name = type(error).__name__.upper()
        error_text = str(error).upper()
        expected = (
            "NOTINCALL", "NOACTIVECALL", "GROUPCALLNOTFOUND",
            "NO_ACTIVE_GROUP_CALL", "CONNECTIONNOTFOUND"
        )
        if not any(token in error_name or token in error_text for token in expected):
            print(
                f"⚠️ VC LEAVE WARNING | Chat={chat_id} | "
                f"{type(error).__name__}: {error}"
            )
    finally:
        vc_missing_chats.add(chat_id)


async def assistant_left_voice_chat(chat_id):
    """Mark Assistant as absent while retaining queued requests for recovery."""
    chat_generation[chat_id] += 1
    vc_missing_chats.add(chat_id)

    stop_progress_updater(chat_id)
    current = current_songs.pop(chat_id, None)
    if isinstance(current, dict):
        queues[chat_id].appendleft(current)

    print(
        f"⚠️ ASSISTANT LEFT VC | Chat={chat_id} | "
        f"Generation={chat_generation[chat_id]}"
    )


# ==================================================
# SILENT VOICE CHAT LIFECYCLE TRACKING
# ==================================================

async def group_service_handler(client, message):
    """Track VC start/end internally; never send group notifications."""
    chat_id = message.chat.id

    try:
        if getattr(message, "video_chat_started", None):
            vc_missing_chats.discard(chat_id)
            print(f"🎙️ Voice Chat started (silent): {chat_id}")

        if getattr(message, "video_chat_ended", None):
            await cleanup_chat_after_vc_end(
                chat_id, reason="telegram_video_chat_ended"
            )
            print(f"🔴 Voice Chat ended (silent cleanup): {chat_id}")

    except Exception as error:
        print(
            f"⚠️ SILENT VC LIFECYCLE ERROR {chat_id}: "
            f"{type(error).__name__}: {error}"
        )


# ==================================================
# SILENT ASSISTANT PARTICIPANT TRACKING
# ==================================================

async def voice_participant_handler(_, update):
    """Only maintain Assistant presence state; do not announce participants."""
    try:
        chat_id = getattr(update, "chat_id", None)
        participant = getattr(update, "participant", None)
        action = getattr(update, "action", None)
        action_name = getattr(action, "name", str(action)).upper()

        if not chat_id or not participant:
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
                if chat_id in intentional_vc_leaves:
                    intentional_vc_leaves.discard(chat_id)
                    print(
                        f"ℹ️ INTENTIONAL VC LEAVE CONFIRMED | Chat={chat_id}"
                    )
                else:
                    await assistant_left_voice_chat(chat_id)
            elif "JOIN" in action_name:
                async def expire_intentional_leave_marker(target_chat):
                    await asyncio.sleep(15)
                    intentional_vc_leaves.discard(target_chat)

                if chat_id in intentional_vc_leaves:
                    asyncio.create_task(
                        expire_intentional_leave_marker(chat_id)
                    )
                vc_missing_chats.discard(chat_id)
                if queues.get(chat_id) and chat_id not in current_songs:
                    asyncio.create_task(play_next(chat_id))

    except Exception as error:
        print(f"⚠️ SILENT PARTICIPANT TRACKING ERROR: {error}")


# ==================================================
# BOT UI
# ==================================================

def bot_header():
    # सामान्य बॉट संदेशों में Powered By नहीं दिखेगा।
    return f"<b>{BOT_TITLE}</b>\n━━━━━━━━━━━━━━━━━━\n"


def process_header():
    # Powered By केवल कमांड/बटन की प्रक्रिया वाले संदेशों में।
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

def format_duration(seconds):
    if seconds is None:
        return "--:--"
    try:
        seconds = max(0, int(seconds))
    except (TypeError, ValueError):
        return "--:--"
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def song_elapsed(song):
    started = song.get("started_monotonic")
    if not started:
        return 0
    end = song.get("paused_at") or time.monotonic()
    return max(0, int(song.get("elapsed_before_pause", 0) + end - started))


def now_playing_text(song):
    duration = song.get("duration")
    elapsed = song_elapsed(song)
    if duration:
        total = max(1, int(duration))
        percent = min(100, int(elapsed * 100 / total))
        filled = min(12, int(percent / 100 * 12))
        bar = "▰" * filled + "▱" * (12 - filled)
        timing = (
            f"⏱️ <b>{format_duration(elapsed)} / "
            f"{format_duration(duration)}</b>\n"
            f"<code>{bar}</code>  {percent}%\n"
            f"⌛ बाकी: {format_duration(max(0, int(duration) - elapsed))}\n"
        )
    else:
        timing = f"⏱️ <b>{format_duration(elapsed)} / --:--</b>\n"

    status = "Paused" if song.get("paused_at") else "Playing"
    return (
        process_header()
        + "🎶 <b>NOW PLAYING</b>\n\n"
        + f"🎧 <b>{safe_text(song['title'])}</b>\n"
        + f"👤 <b>Requested By:</b> "
        + requester_link(song.get("requester_id"), song["requester"])
        + "\n"
        + f"▶️ <b>Status:</b> {status}\n"
        + timing
        + "━━━━━━━━━━━━━━━━━━\n"
        + "🎛️ नीचे दिए गए बटन से Music Control करें।"
    )


async def progress_updater(chat_id, song, status_message):
    """Refresh Now Playing progress every 5 seconds without excessive edits."""
    try:
        while current_songs.get(chat_id) is song:
            await asyncio.sleep(5)
            if current_songs.get(chat_id) is not song:
                break
            try:
                await safe_edit_text(status_message, 
                    now_playing_text(song),
                    reply_markup=music_keyboard(chat_id),
                    disable_web_page_preview=True
                )
            except Exception as error:
                print(f"⚠️ Progress update skipped {chat_id}: {error}")
    except asyncio.CancelledError:
        raise
    finally:
        if progress_tasks.get(chat_id) is asyncio.current_task():
            progress_tasks.pop(chat_id, None)


def stop_progress_updater(chat_id):
    task = progress_tasks.pop(chat_id, None)
    if task and not task.done():
        task.cancel()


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
    """Extract a playable direct URL, with safe format/cookie fallbacks."""
    start = time.perf_counter()
    cookie_file = BASE_DIR / "cookies.txt"
    has_cookies = cookie_file.is_file() and cookie_file.stat().st_size > 0

    # Try the normal authenticated route first, then without cookies in case
    # the exported cookie file is stale/unsupported. Finally allow best
    # combined audio+video format when YouTube exposes no audio-only format.
    profiles = [
        (True, "bestaudio/best"),
        (False, "bestaudio/best"),
        (True, "best"),
        (False, "best"),
    ]
    if not has_cookies:
        profiles = [(False, fmt) for _, fmt in profiles]

    class QuietFallbackLogger:
        # yt-dlp logs expected profile failures (for example, unavailable
        # formats) at ERROR level even though the next fallback may work.
        # Suppress its internal console output; final failures are reported
        # below with the actual exception.
        def debug(self, message):
            pass

        def warning(self, message):
            pass

        def error(self, message):
            pass

    base_options = {
        "quiet": True,
        "no_warnings": True,
        "logger": QuietFallbackLogger(),
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 2,
        "extractor_retries": 2,
        "fragment_retries": 2,
        "cachedir": False,
        "nopart": True,
        "overwrites": True,
    }

    last_error = None
    for use_cookies, format_selector in profiles:
        options = dict(base_options)
        options["format"] = format_selector
        if use_cookies and has_cookies:
            options["cookiefile"] = str(cookie_file)

        try:
            print(
                f"🔎 yt-dlp fallback: format={format_selector} | "
                f"cookies={'ON' if use_cookies and has_cookies else 'OFF'}"
            )
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(video_url, download=False)

            if not info:
                raise ValueError("Audio जानकारी नहीं मिली।")

            audio_url = info.get("url")
            # Some extractors return a list of selected formats instead of
            # one top-level URL. Prefer an actual audio-bearing stream.
            if not audio_url:
                for fmt in info.get("requested_formats") or info.get("formats") or []:
                    if fmt.get("url") and fmt.get("acodec") not in (None, "none"):
                        audio_url = fmt["url"]
                        break

            duration = info.get("duration")
            if not audio_url:
                raise ValueError("Direct playable stream URL नहीं मिला।")

            print(f"⚡ Extraction Time: {time.perf_counter() - start:.2f}s")
            return {"url": audio_url, "duration": duration}

        except Exception as exc:
            last_error = exc
            # Intermediate profile failures are expected while trying the
            # next fallback. Only report the final failure if every profile
            # has failed; successful fallback stays clean in the console.
            if (use_cookies, format_selector) == profiles[-1]:
                print(
                    f"❌ YouTube audio extraction failed after all fallbacks: "
                    f"{type(exc).__name__}: {exc}"
                )

    raise last_error or RuntimeError("YouTube से playable audio stream नहीं मिला।")


# ==================================================
# ON-DEMAND AUDIO EXTRACTION (NO PRELOAD)
# ==================================================

async def get_audio_url_for_song(song):
    """Extract only when this song is about to play."""
    return await asyncio.to_thread(extract_audio_url, song["url"])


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
        # Current audio/state is retained while the next URL is extracted.
        # calls.play() replaces the active source only after extraction succeeds.
        previous_song = current_songs.get(chat_id)

        while queues.get(chat_id):
            if chat_generation[chat_id] != generation:
                generation_changed = True
                return False

            song = queues[chat_id].popleft()
            played = False

            for attempt in range(2):
                try:
                    print(
                        f"🔎 Preparing: {song.get('title', 'Unknown')} "
                        f"| Chat={chat_id} | Attempt={attempt + 1}"
                    )

                    extracted = await get_audio_url_for_song(song)
                    audio_url = extracted["url"]
                    song["duration"] = extracted.get("duration")

                    if chat_generation[chat_id] != generation:
                        generation_changed = True
                        song.clear()
                        return False

                    media_stream = MediaStream(
                        audio_url,
                        AudioQuality.HIGH
                    )

                    await calls.play(
                        chat_id,
                        media_stream,
                        config=GroupCallConfig(auto_start=True)
                    )

                    if chat_generation[chat_id] != generation:
                        generation_changed = True
                        song.clear()
                        return False

                    # Make sure a previously muted outgoing stream is unmuted.
                    # An unmute warning must not discard a successfully started track.
                    try:
                        await calls.unmute(chat_id)
                        print(f"🔊 OUTGOING STREAM UNMUTE REQUESTED | Chat={chat_id}")
                    except Exception as unmute_error:
                        print(
                            f"⚠️ OUTGOING UNMUTE WARNING | Chat={chat_id} | "
                            f"{type(unmute_error).__name__}: {unmute_error}"
                        )

                    if previous_song is not None and previous_song is not song:
                        stop_progress_updater(chat_id)
                        previous_song.clear()

                    current_songs[chat_id] = song
                    stream_started_at[chat_id] = time.monotonic()
                    song["started_monotonic"] = stream_started_at[chat_id]
                    song["elapsed_before_pause"] = 0
                    song["paused_at"] = None
                    vc_missing_chats.discard(chat_id)

                    try:
                        status_message = await telegram_send(
                            chat_id,
                            now_playing_text(song),
                            reply_markup=music_keyboard(chat_id),
                            disable_web_page_preview=True
                        )
                        if status_message:
                            song["status_message"] = status_message
                            stop_progress_updater(chat_id)
                            progress_tasks[chat_id] = asyncio.create_task(
                                progress_updater(chat_id, song, status_message)
                            )
                    except Exception as send_error:
                        print(f"⚠️ Now Playing message failed: {send_error}")

                    print(
                        f"🎵 Playing: {song['title']} | "
                        f"Duration: {format_duration(song.get('duration'))} | "
                        f"Requester: {song['requester']} | "
                        f"ID: {song.get('requester_id')} | Chat={chat_id}"
                    )
                    played = True
                    break

                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    error_text = str(error).upper()
                    error_name = type(error).__name__.upper()
                    print(
                        f"❌ SONG PLAY ERROR {chat_id} "
                        f"Attempt={attempt + 1}: {type(error).__name__}: {error}"
                    )
                    traceback.print_exc()

                    if chat_generation[chat_id] != generation:
                        generation_changed = True
                        song.clear()
                        return False

                    connection_lost = (
                        "CONNECTIONNOTFOUND" in error_name
                        or "CONNECTION NOT FOUND" in error_text
                    )

                    if connection_lost and attempt == 0:
                        print(
                            f"🔄 STALE VC CONNECTION DETECTED | Chat={chat_id} | "
                            "Resetting PyTgCalls session before retry."
                        )
                        await reset_stale_call_state(
                            chat_id, reason="connection_not_found"
                        )
                        await asyncio.sleep(1.0)

                        if chat_generation[chat_id] != generation:
                            generation_changed = True
                            song.clear()
                            return False

                        vc_missing_chats.discard(chat_id)
                        continue

                    no_call = (
                        "NOACTIVEGROUPCALL" in error_name
                        or "GROUPCALLNOTFOUND" in error_name
                        or "GROUPCALL_NOT_FOUND" in error_text
                        or "NO_ACTIVE_GROUP_CALL" in error_text
                        or "GROUPCALL_INVALID" in error_text
                        or "GROUPCALL_FORBIDDEN" in error_text
                        or connection_lost
                    )
                    if no_call:
                        queues[chat_id].appendleft(song)
                        if previous_song is not None and current_songs.get(chat_id) is previous_song:
                            stop_progress_updater(chat_id)
                            current_songs.pop(chat_id, None)
                            previous_song.clear()
                            previous_song = None
                        vc_missing_chats.add(chat_id)
                        print(
                            f"⚠️ VC unavailable in {chat_id}; "
                            "song retained in queue. Start/restart the Telegram "
                            "Voice Chat, then send /play again."
                        )
                        return False

                    # Do not retry YouTube's explicit bot-check/auth failure twice;
                    # repeating the same request without changing cookies cannot help.
                    auth_blocked = (
                        "SIGN IN TO CONFIRM" in error_text
                        or "USE --COOKIES" in error_text
                        or "CONFIRM YOU’RE NOT A BOT" in error_text
                    )
                    if auth_blocked or attempt == 1:
                        song.clear()
                        break

            if played:
                return True

            memory_cleanup(chat_id, reason="song_play_failed")
            try:
                await telegram_send(
                    chat_id,
                    bot_header()
                    + "❌ यह गाना नहीं चल पाया। अगले गाने की कोशिश कर रहा हूँ।"
                )
            except Exception as notify_error:
                print(f"⚠️ Playback error message failed: {notify_error}")

        # If this was a failed /skip replacement, the old stream may still be
        # active. Keep its state and stay connected instead of disconnecting it.
        if previous_song is not None and current_songs.get(chat_id) is previous_song:
            print(f"ℹ️ REPLACEMENT FAILED; PREVIOUS TRACK STATE RETAINED | Chat={chat_id}")
            return False

        current_songs.pop(chat_id, None)
        await leave_assistant_from_vc(chat_id, reason="queue_finished")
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

    # VC end is tracked silently; never advance an ended VC queue.
    if chat_id in vc_missing_chats:
        print(f"ℹ️ STREAM END IGNORED; VC is marked absent | {chat_id}")
        return

    # Replacing a stream can emit a delayed StreamEnded for the previous song.
    started_at = stream_started_at.get(chat_id, 0)
    age = time.monotonic() - started_at if started_at else None
    if age is not None and age < 3.0:
        print(
            f"ℹ️ STALE STREAM END IGNORED | Chat={chat_id} | "
            f"StreamAge={age:.2f}s"
        )
        return

    if chat_id in playback_starting:
        print(f"ℹ️ STREAM END IGNORED; replacement is starting | {chat_id}")
        return

    if chat_id in skip_in_progress or chat_id in stop_in_progress:
        print(f"ℹ️ STREAM END IGNORED; skip/stop in progress | {chat_id}")
        return

    old_song = current_songs.pop(chat_id, None)
    stop_progress_updater(chat_id)
    stream_started_at.pop(chat_id, None)

    if old_song:
        elapsed = song_elapsed(old_song)
        duration = old_song.get("duration")
        if duration:
            duration = max(1, float(duration))
            remaining = max(0.0, duration - elapsed)
            print(
                f"📊 STREAM END CHECK | Chat={chat_id} | "
                f"Elapsed={elapsed}s | Duration={duration:.1f}s | "
                f"Remaining={remaining:.1f}s"
            )
        else:
            remaining = 0.0

        # A 4-minute track must not be treated as completed after only a few
        # seconds. Retry one premature end; if it happens again, discard the
        # failed item and continue to the next queued song (no endless loop).
        early_end = bool(duration and elapsed < max(10.0, duration - 8.0))
        if early_end:
            retries = int(old_song.get("_early_stream_retries", 0))
            if retries < 1:
                old_song["_early_stream_retries"] = retries + 1
                queues[chat_id].appendleft(old_song)
                print(
                    f"⚠️ EARLY STREAM END | Retrying current song "
                    f"({retries + 1}/1) | Chat={chat_id}"
                )
            else:
                print(
                    f"❌ STREAM FAILED TWICE EARLY | Skipping song | "
                    f"Chat={chat_id}"
                )
                old_song.clear()
                del old_song
        elif chat_id in loop_enabled:
            old_song.pop("_early_stream_retries", None)
            queues[chat_id].appendleft(old_song)
            print(f"🔁 SONG COMPLETED; LOOP REQUEUED | Chat={chat_id}")
        else:
            old_song.clear()
            del old_song

    memory_cleanup(chat_id, reason="stream_ended")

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

        await leave_assistant_from_vc(chat_id, reason="queue_empty")
        memory_cleanup(chat_id, reason="queue_empty")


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
    requester_id = message.from_user.id if message.from_user else None
    process_message = None

    async def update_play_process(text, reply_markup=None):
        nonlocal process_message
        try:
            if process_message:
                await process_message.edit_text(
                    process_header() + text,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True
                )
        except Exception as edit_error:
            print(f"⚠️ PLAY PROCESS MESSAGE UPDATE: {edit_error}")

    try:
        # /play process notifications are enabled: searching first.
        process_message = await message.reply_text(
            process_header() + "⏳ <b>YouTube पर गाना खोजा जा रहा है...</b>"
        )

        song = await asyncio.to_thread(search_youtube, query)
        if not song:
            await update_play_process("❌ <b>कोई गाना नहीं मिला।</b>")
            return

        chat_id = message.chat.id
        song["requester"] = requester
        song["requester_id"] = requester_id
        queues[chat_id].append(song)
        position = len(queues[chat_id])

        if (
            chat_id in current_songs
            or chat_id in playback_starting
            or chat_id in skip_in_progress
        ):
            # Adding a queued song must never remove controls from the
            # currently playing message. Restore its full inline keyboard.
            current_song = current_songs.get(chat_id)
            current_status_message = (
                current_song.get("status_message")
                if isinstance(current_song, dict) else None
            )
            if current_status_message:
                try:
                    await current_status_message.edit_reply_markup(
                        reply_markup=music_keyboard(chat_id)
                    )
                except MessageNotModified:
                    # Keyboard is already correct; Telegram reports this as
                    # a 400 no-op, so do not print it as a real failure.
                    pass
                except Exception as keyboard_error:
                    print(
                        f"⚠️ Queue add: current music buttons restore failed "
                        f"for {chat_id}: {keyboard_error}"
                    )

            await update_play_process(
                "⏳ <b>गाना Queue में जोड़ा जा रहा है...</b>"
            )
            await update_play_process(
                "✅ <b>QUEUE में जोड़ा गया</b>\n\n"
                + f"🎶 <b>{safe_text(song['title'])}</b>\n"
                + f"🔢 Queue Position: {position}\n"
                + "🎛️ Music Control के लिए नीचे बटन इस्तेमाल करें।",
                reply_markup=music_keyboard(chat_id)
            )
            return

        # Extraction is also reported in the same process message.
        await update_play_process(
            "⏳ <b>Audio extract हो रहा है, कृपया प्रतीक्षा करें...</b>"
        )
        success = await play_next(chat_id)
        if success:
            await update_play_process(
                "✅ <b>गाना चलाने की प्रक्रिया — हो गया।</b>\n\n"
                + f"🎶 {safe_text(song['title'])}"
            )
        elif chat_id in vc_missing_chats:
            await update_play_process(
                "⚠️ <b>Voice Chat चालू नहीं है।</b>\n"
                "पहले Telegram में Voice Chat manually शुरू करें। गाना Queue में सुरक्षित है।"
            )
        else:
            await update_play_process("❌ <b>गाना शुरू नहीं हो पाया।</b>")

    except Exception as error:
        print(f"❌ PLAY COMMAND ERROR: {error}")
        traceback.print_exc()
        await update_play_process("❌ <b>गाना खोजने या चलाने में समस्या हुई।</b>")


# ==================================================
# PAUSE
# ==================================================

async def pause_action(chat_id):
    async with control_locks[chat_id]:
        song = current_songs.get(chat_id)
        if not song:
            return False, "अभी कोई गाना नहीं चल रहा है।"
        if song.get("paused_at") is not None:
            return True, "⏸️ गाना पहले से Pause है।"

        try:
            await calls.pause(chat_id)
        except Exception as error:
            print(f"❌ PAUSE STREAM FAILED | Chat={chat_id}: {type(error).__name__}: {error}")
            return False, "Pause नहीं हो पाया। Voice Chat connection जाँचें।"

        # Update state only after PyTgCalls confirms the pause operation.
        song["paused_at"] = time.monotonic()
        status_message = song.get("status_message")
        if status_message:
            try:
                await safe_edit_text(status_message, 
                    now_playing_text(song),
                    reply_markup=music_keyboard(chat_id),
                    disable_web_page_preview=True
                )
            except Exception as error:
                print(f"⚠️ PAUSE UI UPDATE FAILED | Chat={chat_id}: {error}")

        return True, "⏸️ गाना Pause कर दिया गया है।"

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
    async with control_locks[chat_id]:
        song = current_songs.get(chat_id)
        if not song:
            return False, "अभी कोई गाना नहीं चल रहा है।"
        paused_at = song.get("paused_at")
        if paused_at is None:
            return True, "▶️ गाना पहले से चल रहा है।"

        try:
            await calls.resume(chat_id)
            # Explicitly unmute after resume; this helps recover muted output.
            await calls.unmute(chat_id)
        except Exception as error:
            print(f"❌ RESUME STREAM FAILED | Chat={chat_id}: {type(error).__name__}: {error}")
            return False, "Resume नहीं हो पाया। Voice Chat connection जाँचें।"

        paused_duration = max(0, time.monotonic() - paused_at)
        song["elapsed_before_pause"] = song.get("elapsed_before_pause", 0) + max(
            0, paused_at - song.get("started_monotonic", paused_at)
        )
        song["started_monotonic"] = time.monotonic()
        song["paused_at"] = None

        status_message = song.get("status_message")
        if status_message:
            try:
                await safe_edit_text(status_message, 
                    now_playing_text(song),
                    reply_markup=music_keyboard(chat_id),
                    disable_web_page_preview=True
                )
            except Exception as error:
                print(f"⚠️ RESUME UI UPDATE FAILED | Chat={chat_id}: {error}")

        print(f"▶️ RESUMED | Chat={chat_id} | PausedFor={paused_duration:.1f}s")
        return True, "▶️ गाना Resume कर दिया गया है।"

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

        # Queue खाली है, इसलिए Assistant Voice Chat छोड़ देगा।
        stop_progress_updater(chat_id)
        old_song = current_songs.pop(chat_id, None)

        if old_song:
            old_song.clear()

    
        await leave_assistant_from_vc(chat_id, reason="skip_queue_empty")
        memory_cleanup(
            chat_id,
            reason="skip_queue_empty"
        )

        return True, "📭 Queue खाली है। Assistant Voice Chat से बाहर आ गया है।"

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
    chat_generation[chat_id] += 1

    try:
        queues[chat_id].clear()
        stop_progress_updater(chat_id)
        old_song = current_songs.pop(chat_id, None)

        if old_song:
            old_song.clear()
            del old_song

        # Music बंद होने पर Assistant Voice Chat छोड़ देगा।
        await leave_assistant_from_vc(chat_id, reason="stop")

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

    if not SILLYDEV_API_KEY or not SILLYDEV_SERVER_ID:
        await message.reply_text(
            "❌ Restart के लिए SILLYDEV_API_KEY और SILLYDEV_SERVER_ID "
            ".env में सेट करें। पुरानी Server ID इस्तेमाल नहीं की जाएगी।"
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
            await safe_edit_text(status_message, 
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
            await safe_edit_text(status_message, 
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
        await callback_query.answer("Invalid Button", show_alert=True)
        return

    _, action, target_chat = data
    try:
        target_chat = int(target_chat)
    except ValueError:
        await callback_query.answer("Invalid Chat", show_alert=True)
        return

    if callback_query.message.chat.id != target_chat:
        await callback_query.answer("यह बटन दूसरे ग्रुप का है।", show_alert=True)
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

    labels = {
        "pause": "Pause", "resume": "Resume", "skip": "Skip",
        "stop": "Stop", "end": "End", "loop": "Loop",
        "queue": "Queue", "refresh": "Refresh"
    }
    label = labels.get(action, "Button")
    status_message = None

    try:
        await callback_query.answer("⏳ प्रक्रिया शुरू...")
        status_message = await callback_query.message.reply_text(
            process_header() + f"⏳ <b>{label} प्रक्रिया में है...</b>"
        )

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
            ok, result = True, "Queue अपडेट हो गई।"
            await safe_edit_text(callback_query.message, 
                queue_text(target_chat),
                reply_markup=music_keyboard(target_chat),
                disable_web_page_preview=True
            )
        else:
            await safe_edit_text(status_message, bot_header() + "❌ Unknown Button")
            return

        if ok:
            final_status = process_header() + f"✅ <b>{label} — हो गया।</b>\n{safe_text(result)}"
        else:
            final_status = process_header() + f"⚠️ <b>{label} पूरा नहीं हुआ।</b>\n{safe_text(result)}"

        if status_message:
            await safe_edit_text(status_message, final_status)

        if action in ("stop", "end"):
            await safe_edit_text(callback_query.message, 
                bot_header() + "⏹️ <b>PLAYBACK ENDED</b>\n📭 Queue साफ कर दी गई है।",
                reply_markup=None
            )
        elif action == "skip":
            current = current_songs.get(target_chat)
            if current:
                await safe_edit_text(callback_query.message, 
                    now_playing_text(current),
                    reply_markup=music_keyboard(target_chat)
                )
            else:
                await safe_edit_text(callback_query.message, 
                    bot_header() + safe_text(result), reply_markup=None
                )
        elif action in ("pause", "resume", "loop"):
            current = current_songs.get(target_chat)
            if current:
                await safe_edit_text(callback_query.message, 
                    now_playing_text(current),
                    reply_markup=music_keyboard(target_chat)
                )
            elif action == "loop":
                await safe_edit_text(callback_query.message, 
                    queue_text(target_chat),
                    reply_markup=music_keyboard(target_chat),
                    disable_web_page_preview=True
                )

    except Exception as error:
        print(f"❌ CALLBACK ERROR: {error}")
        traceback.print_exc()
        if status_message:
            try:
                await safe_edit_text(status_message, 
                    process_header() + f"❌ <b>{label} पूरा नहीं हुआ।</b>"
                )
            except Exception:
                pass
        try:
            await callback_query.answer("❌ Action पूरा नहीं हुआ।", show_alert=True)
        except Exception:
            pass


# ==================================================
# TELEGRAM BOT COMMAND MENU
# ==================================================

async def register_bot_commands():
    commands = [
        BotCommand("start", "Start Pandey Music Bot"),
        BotCommand("play", "Play a YouTube song"),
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


async def run_command_with_status(client, message, callback, command_name):
    """Show a group-visible processing message and edit it on completion."""
    try:
        status = await message.reply_text(
            process_header() + f"⏳ <b>/{safe_text(command_name)} प्रक्रिया में है...</b>"
        )
    except Exception as error:
        print(f"⚠️ COMMAND STATUS MESSAGE FAILED /{command_name}: {error}")
        return await callback(client, message)

    try:
        result = await callback(client, message)
        try:
            await status.edit_text(
                process_header() + f"✅ <b>/{safe_text(command_name)} — हो गया।</b>"
            )
        except Exception as edit_error:
            print(f"⚠️ COMMAND STATUS UPDATE FAILED /{command_name}: {edit_error}")
        return result
    except Exception as error:
        print(f"❌ COMMAND PROCESS FAILED /{command_name}: {error}")
        try:
            await status.edit_text(
                process_header() + f"❌ <b>/{safe_text(command_name)} पूरा नहीं हुआ।</b>"
            )
        except Exception:
            pass
        raise


# ==================================================
# MAIN
# ==================================================

async def main():
    global bot, user, calls, USER_SESSION_ID

    print("🤖 PANDEY MUSIC BOT Starting...")

    bot = Client(
        "SnataniMusicBot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
        workdir=str(BASE_DIR)
    )

    user = Client(
        "UserSession",
        api_id=API_ID,
        api_hash=API_HASH,
        workdir=str(BASE_DIR)
    )

    calls = PyTgCalls(user)

    handlers = [
        ("start", start_command),
        ("play", play_command),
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

        bot.add_handler(
            MessageHandler(
                group_service_handler,
                filters.video_chat_started | filters.video_chat_ended
            )
        )
        print("✅ Silent VC start/end lifecycle monitoring enabled")
        print("ℹ️ Participant monitoring remains disabled (not needed for playback)")
        print("✅ Non-Blocking Command Auto Delete Enabled")
        print("✅ Track transitions reuse the active VC session")
        print("✅ Admin-Only Music Controls Enabled (/play remains public)")
        print("✅ On-Demand Audio Extraction Enabled (No Preload)")
        print("✅ Song Duration / Progress Updates Enabled")

        for command_name, callback in handlers:
            async def command_status_handler(client, message, _callback=callback, _name=command_name):
                if _name in ("restart", "play"):
                    return await _callback(client, message)
                return await run_command_with_status(
                    client, message, _callback, _name
                )

            bot.add_handler(
                MessageHandler(
                    command_status_handler,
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

        # Mark restart successful only after both Telegram clients,
        # PyTgCalls, and all command handlers are ready.
        await update_restart_status(
            "Pandey Music Bot restart successful"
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
        intentional_vc_leaves.clear()
        loop_enabled.clear()
        chat_generation.clear()
        stream_started_at.clear()

        for task in list(progress_tasks.values()):
            if not task.done():
                task.cancel()
        progress_tasks.clear()

        try:
            if calls:
                await calls.stop()
                print("✅ PyTgCalls stopped cleanly")
        except Exception as error:
            print(f"⚠️ PyTgCalls shutdown warning: {type(error).__name__}: {error}")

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

        except sqlite3.DatabaseError as error:
            print(
                "❌ SESSION DATABASE ERROR: "
                f"{type(error).__name__}: {error}"
            )
            print(
                "🛑 Auto-restart रोक दिया गया है। "
                "UserSession.session सही Pyrogram session file है या नहीं, "
                "जाँचें। पुरानी file का backup लेकर ही replace करें।"
            )
            traceback.print_exc()
            break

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
