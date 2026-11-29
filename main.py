import asyncio
import os
import time
import traceback
import glob
import subprocess
import sqlite3
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
from aiogram import Bot, Dispatcher, types, F, BaseMiddleware
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
    LabeledPrice, PreCheckoutQuery,
)

# --- 1. КОНФИГУРАЦИЯ ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID = int(os.environ.get("ADMIN_ID", 0))
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET")

DONATION_OPTIONS = [10, 25, 50, 100, 250]
DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

REQUIRED_CHANNEL = "@phenibutovay"
REQUIRED_CHANNEL_URL = "https://t.me/phenibutovay"


def subscription_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Перейти в канал", url=REQUIRED_CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Проверить подписку", callback_data="check_subscription")],
    ])


class SubscriptionMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)

        if isinstance(event, types.CallbackQuery) and event.data == "check_subscription":
            return await handler(event, data)

        try:
            member = await data["bot"].get_chat_member(
                chat_id=REQUIRED_CHANNEL,
                user_id=user.id,
            )
            status = getattr(member.status, "value", member.status)
            is_subscribed = status in {"creator", "administrator", "member"}
            if status == "restricted" and getattr(member, "is_member", False):
                is_subscribed = True
        except Exception as e:
            print(f"Не удалось проверить подписку на {REQUIRED_CHANNEL}: {e}")
            await self.show_gate(
                event,
                "Не удалось проверить подписку. Попробуй ещё раз позже.",
            )
            return

        if is_subscribed:
            return await handler(event, data)

        await self.show_gate(
            event,
            "Чтобы пользоваться ботом, подпишись на канал и нажми «Проверить подписку».",
        )

    @staticmethod
    async def show_gate(event, text: str):
        if isinstance(event, types.CallbackQuery):
            await event.answer()
            if event.message:
                try:
                    await event.message.edit_text(text, reply_markup=subscription_kb())
                except Exception:
                    await event.message.answer(text, reply_markup=subscription_kb())
            return

        if isinstance(event, types.Message):
            await event.answer(text, reply_markup=subscription_kb())


dp.message.outer_middleware(SubscriptionMiddleware())
dp.callback_query.outer_middleware(SubscriptionMiddleware())

# Инициализация Spotify (если ключи есть)
spotify = None
if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
    try:
        auth_manager = SpotifyClientCredentials(client_id=SPOTIFY_CLIENT_ID, client_secret=SPOTIFY_CLIENT_SECRET)
        spotify = spotipy.Spotify(auth_manager=auth_manager)
    except Exception as e:
        print(f"Не удалось инициализировать Spotify: {e}")

user_cooldowns = {}
download_queue = deque()
download_jobs = {}
active_download_job = None
queue_wakeup = asyncio.Event()
MAX_QUEUED_PER_USER = 5
MAX_QUEUED_TOTAL = 20


@dataclass
class DownloadJob:
    job_id: str
    user_id: int
    url: str
    status_message: types.Message
    cancel_event: threading.Event = field(default_factory=threading.Event)


class DownloadCancelled(Exception):
    pass


# --- 2. БАЗА ДАННЫХ (SQLite) ---
def init_db():
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, first_name TEXT, username TEXT, join_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS downloads (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS donations (
        payment_charge_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, amount INTEGER NOT NULL,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS user_settings (
        user_id INTEGER PRIMARY KEY, quality INTEGER NOT NULL DEFAULT 128
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS download_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
        source_url TEXT NOT NULL, title TEXT NOT NULL,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.commit()
    conn.close()

def add_user(user_id, first_name, username):
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO users (user_id, first_name, username) VALUES (?, ?, ?)", (user_id, first_name, username))
    conn.commit()
    conn.close()

def add_download(user_id, source_url, title):
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute("INSERT INTO downloads (user_id) VALUES (?)", (user_id,))
    cursor.execute(
        "INSERT INTO download_history (user_id, source_url, title) VALUES (?, ?, ?)",
        (user_id, source_url, title),
    )
    conn.commit()
    conn.close()


def record_donation(user_id: int, amount: int, payment_charge_id: str):
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR IGNORE INTO donations (payment_charge_id, user_id, amount) VALUES (?, ?, ?)",
        (payment_charge_id, user_id, amount),
    )
    conn.commit()
    conn.close()


def has_donated(user_id: int) -> bool:
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM donations WHERE user_id = ? LIMIT 1", (user_id,))
    result = cursor.fetchone() is not None
    conn.close()
    return result


def get_user_quality(user_id: int) -> int:
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute("SELECT quality FROM user_settings WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row and row[0] in {128, 192, 320} else 128


def set_user_quality(user_id: int, quality: int):
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO user_settings (user_id, quality) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET quality = excluded.quality",
        (user_id, quality),
    )
    conn.commit()
    conn.close()


def get_download_history(user_id: int, limit: int = 10):
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, title, source_url FROM download_history "
        "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def get_history_item(user_id: int, item_id: int):
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute(
        "SELECT source_url FROM download_history WHERE id = ? AND user_id = ?",
        (item_id, user_id),
    )
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else None

def get_stats():
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM users")
    users_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM downloads")
    downloads_count = cursor.fetchone()[0]
    conn.close()
    return users_count, downloads_count

def get_all_users():
    conn = sqlite3.connect("bot_database.db")
    cursor = conn.cursor()
    cursor.execute("SELECT user_id FROM users")
    users = [row[0] for row in cursor.fetchall()]
    conn.close()
    return users

init_db()

# --- 3. ТЕКСТЫ И КЛАВИАТУРЫ ---
START_TEXT = (
    "Привет! Я бот-загрузчик. 🎧\n\n"
    "Пришли мне ссылку на трек из <b>Яндекс.Музыки</b>, <b>SoundCloud</b> или <b>Spotify</b>, "
    "и я скачаю его в MP3."
)

HOWTO_TEXT = (
    "📖 <b>Как пользоваться</b>\n\n"
    "1️⃣ Найди трек в <b>Яндекс.Музыке</b>, <b>SoundCloud</b> или <b>Spotify</b>.\n"
    "2️⃣ Скопируй <b>прямую ссылку</b> на трек.\n"
    "3️⃣ Пришли ссылку сюда — бот начнёт качать и покажет прогресс.\n"
    "4️⃣ Готово! Получишь MP3 прямо в чат. 🎵\n\n"
    "⚠️ <b>Важно:</b>\n"
    "• Ссылка должна быть именно на трек.\n"
    "• Файлы больше 50 МБ не отправляются.\n"
    "• Нельзя качать чаще, чем раз в 30 секунд.\n\n"
    "🚨 <b>Если трек скачался на 15 секунд</b> — протухли cookies Яндекса. "
    "Нажми «🆘 Помощь» и напиши создателю.\n\n"
    "ℹ️ <b>Spotify:</b> некоторые треки нельзя скачать из-за DRM, "
    "а каверы бот иногда не находит. Попробуй другой трек."
)

HELP_TEXT = (
    "🆘 <b>Помощь</b>\n\n"
    "Если бот не работает или трек скачивается не полностью — "
    "обращайтесь к создателю.\n\n"
    "👤 Автор: @psycholuv\n"
    "💬 Написать: <a href=\"https://t.me/psycholuv\">t.me/psycholuv</a>\n\n"
    "Опиши проблему и приложи скриншот — так будет быстрее. 🙌"
)

DONATE_TEXT = "⭐ <b>Поддержать проект</b>\n\nВыбери, на сколько звёзд хочешь поддержать бота. Спасибо! 🙏"

def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎚 Качество MP3", callback_data="quality")],
        [InlineKeyboardButton(
            text="Как пользоваться",
            callback_data="howto",
            icon_custom_emoji_id="5334544901428229844",
        )],
        [InlineKeyboardButton(
            text="Как добавить трек на площадки",
            callback_data="add_track",
            icon_custom_emoji_id="5467480195143310096",
        )],
        [InlineKeyboardButton(
            text="У меня не работает",
            callback_data="help",
            icon_custom_emoji_id="5238025132177369293",
        )],
        [InlineKeyboardButton(
            text="Поддержать",
            callback_data="donate",
            icon_custom_emoji_id="5199552030615558774",
        )],
    ])

def back_kb(callback_data: str = "back") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data=callback_data)]])

def help_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📚 История загрузок", callback_data="history")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back")],
    ])


def add_platforms_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Spotify",
            callback_data="add_spotify",
            icon_custom_emoji_id="5069273509180474269",
        )],
        [InlineKeyboardButton(
            text="Яндекс Музыка",
            callback_data="add_yandex",
            icon_custom_emoji_id="5069284886548841452",
        )],
        [InlineKeyboardButton(
            text="SoundCloud",
            callback_data="add_soundcloud",
            icon_custom_emoji_id="5069276992398951303",
        )],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back")],
    ])

def donate_kb() -> InlineKeyboardMarkup:
    rows = []
    row = []
    for amount in DONATION_OPTIONS:
        row.append(InlineKeyboardButton(text=f"⭐ {amount}", callback_data=f"donate_{amount}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# --- 4. НАСТРОЙКИ yt-dlp (СТАБИЛЬНЫЕ) ---
YDL_OPTS = {
    'format': 'bestaudio/best',
    'postprocessors': [
        {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '128'},
        {'key': 'FFmpegMetadata'},
        {'key': 'EmbedThumbnail', 'already_have_thumbnail': True},
    ],
    'writethumbnail': True,
    'outtmpl': os.path.join(DOWNLOAD_DIR, '%(title)s.%(ext)s'),
    'quiet': True,
    'noplaylist': True,
    'cookiefile': 'yandex_cookies.txt',
    'no_part': True,
    'retries': 5,
    'fragment_retries': 5,
    'socket_timeout': 30,
}

# --- 5. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
def _make_bar(pct: float, width: int = 15) -> str:
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)

def _fmt_size(b) -> str:
    if not b: return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024: return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"

def _fmt_eta(sec) -> str:
    if not sec: return "--:--"
    m, s = divmod(int(sec), 60)
    return f"{m:02d}:{s:02d}"

# --- 6. ПОИСК НА YOUTUBE ПО МЕТАДАННЫМ SPOTIFY ---
def get_spotify_query(url: str) -> tuple[str, str] | None:
    """Возвращает исполнителя и название трека из Spotify."""
    if not spotify:
        print("Spotify не инициализирован (нет ключей).")
        return None
    try:
        track = spotify.track(url)
        artist = track['artists'][0]['name']
        title = track['name']
        query = f"{artist} - {title}"
        print(f"Spotify запрос: {query}")
        return artist, title
    except Exception as e:
        print(f"Ошибка получения данных из Spotify: {e}")
        return None

def _spotify_result_matches(artist: str | None, title: str | None, info: dict) -> bool:
    """Fail closed unless search metadata identifies the same artist and track."""
    def tokens(value):
        normalized = "".join(
            char if char.isalnum() else " "
            for char in str(value or "").casefold()
        )
        return set(normalized.split())

    artist_tokens = tokens(artist)
    title_tokens = tokens(title)
    if not artist_tokens or not title_tokens:
        return False

    metadata = " ".join(
        str(info.get(key) or "")
        for key in ("title", "track", "artist", "artists", "uploader", "creator", "channel")
    )
    result_tokens = tokens(metadata)
    title_overlap = len(title_tokens & result_tokens) / len(title_tokens)
    return artist_tokens.issubset(result_tokens) and title_overlap >= 0.75


# --- 7. СКАЧИВАНИЕ С ПРОГРЕССОМ ---
async def download_audio_with_progress(url: str, status_msg: types.Message, quality: int = 128, cancel_event=None, job_id: str | None = None) -> tuple[str, bool] | None:
    # Spotify provides metadata; only return search results matching that exact track.
    spotify_query = None
    spotify_artist = None
    spotify_title = None
    if "open.spotify.com" in url:
        spotify_track = get_spotify_query(url)
        if not spotify_track:
            await status_msg.edit_text("❌ Не удалось получить информацию о треке из Spotify. Проверь, что бот настроен (ключи API).")
            return None
        spotify_artist, spotify_title = spotify_track
        spotify_query = f"{spotify_artist} - {spotify_title}"
        url = f"ytsearch1:{spotify_query} audio"
        await status_msg.edit_text("🔍 Трек найден в Spotify. Ищу аудио...")

    state = {'status': 'starting', 'downloaded': 0, 'total': 0, 'speed': 0, 'eta': 0}

    def progress_hook(d):
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled()
        if d['status'] == 'downloading':
            state['status'] = 'downloading'
            state['downloaded'] = d.get('downloaded_bytes', 0) or 0
            state['total'] = d.get('total_bytes') or d.get('total_bytes_estimate', 0) or 0
            state['speed'] = d.get('speed', 0) or 0
            state['eta'] = d.get('eta', 0) or 0
        elif d['status'] == 'finished':
            state['status'] = 'converting'

    opts = {**YDL_OPTS, 'progress_hooks': [progress_hook]}
    opts['postprocessors'] = [dict(pp) for pp in YDL_OPTS['postprocessors']]
    opts['postprocessors'][0]['preferredquality'] = str(quality)
    # SoundCloud иногда закрывает TLS-соединение для стандартного HTTP-клиента.
    # curl_cffi с Chrome impersonation помогает пройти такую проверку.
    if "soundcloud.com" in url.lower() or url.lower().startswith("ytsearch"):
        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    stop_flag = {'stop': False}

    async def updater():
        last_text = ""
        while not stop_flag['stop']:
            await asyncio.sleep(2)
            if state['status'] == 'downloading':
                if state['total'] > 0:
                    pct = state['downloaded'] / state['total'] * 100
                    text = (
                        f"⏳ {_make_bar(pct)} {pct:.1f}%\n"
                        f"📦 {_fmt_size(state['downloaded'])} / {_fmt_size(state['total'])}\n"
                        f"⚡ {_fmt_size(state['speed'])}/s   ⏱ {_fmt_eta(state['eta'])}"
                    )
                else:
                    text = f"⏳ Скачано: {_fmt_size(state['downloaded'])}"
            elif state['status'] == 'fallback':
                text = "🔎 YouTube отказал серверу. Ищу трек в SoundCloud..."
            elif state['status'] == 'converting':
                text = "🔄 Скачано. Конвертирую в MP3..."
            else:
                text = "⏳ Начинаю скачивание..."

            if text != last_text:
                try:
                    await status_msg.edit_text(text, reply_markup=cancel_kb(job_id) if job_id else None)
                    last_text = text
                except Exception as e:
                    print(f"Не удалось обновить прогресс: {e}")
                    pass

    updater_task = asyncio.create_task(updater())

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = await asyncio.to_thread(ydl.extract_info, url, download=True)
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled()
            if spotify_query and not _spotify_result_matches(spotify_artist, spotify_title, info):
                raise ValueError("YouTube result does not match Spotify track")
            original_filename = ydl.prepare_filename(info)
            mp3_path = os.path.splitext(original_filename)[0] + ".mp3"
            return (mp3_path, False) if os.path.exists(mp3_path) else None
    except DownloadCancelled:
        raise
    except Exception as e:
        # YouTube often returns 403 to datacenter IPs. For Spotify links, try
        # the same artist/title on SoundCloud before giving up.
        if spotify_query and ("403" in str(e) or "does not match Spotify track" in str(e)):
            print(f"YouTube result rejected; trying SoundCloud: {e!r}", flush=True)
            state['status'] = 'fallback'
            try:
                fallback_url = f"scsearch5:{spotify_query}"
                with yt_dlp.YoutubeDL(opts) as ydl:
                    search_info = await asyncio.to_thread(
                        ydl.extract_info, fallback_url, download=False, process=False
                    )
                    candidates = list(search_info.get("entries") or [])
                    if not candidates:
                        candidates = [search_info]
                    print(f"SoundCloud search returned {len(candidates)} candidates.", flush=True)
                    for candidate in candidates:
                        if not candidate:
                            continue
                        if not _spotify_result_matches(spotify_artist, spotify_title, candidate):
                            print(f"Пропускаю SoundCloud-кандидат без точного совпадения: {candidate.get('title', '')!r}", flush=True)
                            continue
                        track_url = candidate.get("webpage_url") or candidate.get("url")
                        if not track_url:
                            continue
                        try:
                            info = await asyncio.to_thread(
                                ydl.extract_info,
                                track_url,
                                download=True,
                                ie_key=candidate.get("ie_key"),
                            )
                            if not info:
                                continue
                            if not _spotify_result_matches(spotify_artist, spotify_title, info):
                                original_filename = ydl.prepare_filename(info)
                                wrong_mp3_path = os.path.splitext(original_filename)[0] + ".mp3"
                                if os.path.exists(wrong_mp3_path):
                                    os.remove(wrong_mp3_path)
                                print(f"Пропускаю SoundCloud-файл без точного совпадения: {info.get('title', '')!r}", flush=True)
                                continue
                            original_filename = ydl.prepare_filename(info)
                            mp3_path = os.path.splitext(original_filename)[0] + ".mp3"
                            if os.path.exists(mp3_path):
                                return mp3_path, True
                        except Exception as candidate_error:
                            print(
                                f"Пропускаю результат SoundCloud ({type(candidate_error).__name__}): "
                                f"{candidate_error!r}",
                                flush=True,
                            )
                    print("В первых пяти результатах SoundCloud нет скачиваемого трека.", flush=True)
            except Exception as fallback_error:
                print(f"Ошибка поиска/скачивания в SoundCloud ({type(fallback_error).__name__}): {fallback_error!r}", flush=True)
                traceback.print_exc()
        print(f"Ошибка скачивания ({type(e).__name__}): {e!r}", flush=True)
        traceback.print_exc()
        return None
    finally:
        stop_flag['stop'] = True
        updater_task.cancel()
        try:
            await updater_task
        except asyncio.CancelledError:
            pass

# --- 8. ФОНОВАЯ ОЧИСТКА ---
async def cleanup_loop():
    while True:
        await asyncio.sleep(3600)
        try:
            now = time.time()
            for filename in os.listdir(DOWNLOAD_DIR):
                filepath = os.path.join(DOWNLOAD_DIR, filename)
                if os.path.isfile(filepath):
                    if now - os.path.getmtime(filepath) > 3600:
                        os.remove(filepath)
                        print(f"Удален старый файл: {filename}")
        except Exception as e:
            print(f"Ошибка при очистке: {e}")

# --- 9. ОБРАБОТЧИКИ БОТА ---

@dp.message(Command("start"))
async def start(message: types.Message, command: CommandObject):
    add_user(message.from_user.id, message.from_user.first_name, message.from_user.username)
    if command.args == "back":
        await message.answer("Главное меню:", reply_markup=main_menu_kb())
    else:
        await message.answer(START_TEXT, parse_mode="HTML", reply_markup=main_menu_kb())

@dp.message(Command("howto"))
async def cmd_howto(message: types.Message):
    await message.answer(HOWTO_TEXT, parse_mode="HTML", reply_markup=back_kb())

@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.answer(HELP_TEXT, parse_mode="HTML", reply_markup=back_kb())

@dp.message(Command("donate"))
async def cmd_donate(message: types.Message):
    await message.answer(DONATE_TEXT, parse_mode="HTML", reply_markup=donate_kb())

@dp.message(Command("emojiid"))
async def cmd_emojiid(message: types.Message):
    target = message.reply_to_message or message
    entities = target.entities or []
    emoji_ids = [
        entity.custom_emoji_id
        for entity in entities
        if getattr(entity.type, "value", entity.type) == "custom_emoji"
    ]
    if not emoji_ids:
        await message.answer("Ответь командой /emojiid на сообщение с пользовательской эмодзи.")
        return
    await message.answer("ID эмодзи: " + ", ".join(emoji_ids))


@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    users_count, downloads_count = get_stats()
    await message.answer(
        f"📊 <b>Статистика бота</b>\n\n"
        f"👥 Пользователей: <b>{users_count}</b>\n"
        f"🎵 Скачано треков: <b>{downloads_count}</b>",
        parse_mode="HTML"
    )

@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID: return
    if not command.args:
        await message.answer("⚠️ Использование: <code>/broadcast Текст сообщения</code>", parse_mode="HTML")
        return
    text_to_send = command.args
    users = get_all_users()
    success = 0
    await message.answer(f"🚀 Начинаю рассылку для {len(users)} пользователей...")
    for user_id in users:
        try:
            await bot.send_message(user_id, text_to_send, parse_mode="HTML")
            success += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await message.answer(f"✅ Рассылка завершена. Доставлено: {success}/{len(users)}")

@dp.callback_query(F.data == "check_subscription")
async def cb_check_subscription(callback: CallbackQuery):
    try:
        member = await bot.get_chat_member(
            chat_id=REQUIRED_CHANNEL,
            user_id=callback.from_user.id,
        )
        status = getattr(member.status, "value", member.status)
        is_subscribed = status in {"creator", "administrator", "member"}
        if status == "restricted" and getattr(member, "is_member", False):
            is_subscribed = True
    except Exception as e:
        print(f"Не удалось проверить подписку на {REQUIRED_CHANNEL}: {e}")
        await callback.answer(
            "Не удалось проверить подписку. Убедись, что бот — администратор канала.",
            show_alert=True,
        )
        return

    if not is_subscribed:
        await callback.answer("Сначала подпишись на канал.", show_alert=True)
        return

    await callback.message.edit_text(
        START_TEXT,
        parse_mode="HTML",
        reply_markup=main_menu_kb(),
    )
    await callback.answer("Подписка подтверждена!")


@dp.callback_query(F.data == "add_track")
async def cb_add_track(callback: CallbackQuery):
    await callback.message.edit_text(
        "Выбери площадку, для которой нужна инструкция:",
        reply_markup=add_platforms_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data == "add_spotify")
async def cb_add_spotify(callback: CallbackQuery):
    text = (
        "🎧 <b>Как добавить музыку в Spotify</b>\n\n"
        "📱 <b>Для iPhone</b>\n"
        "1. В Spotify включи «Локальные файлы»: Главная → Настройки и конфиденциальность → Локальные файлы.\n"
        "2. Скачай нужную песню.\n"
        "3. Сохрани её в приложении «Файлы».\n"
        "4. Сделай копию файла и сохрани её в папку Spotify.\n"
        "5. Найди трек в папке локальных файлов в Spotify.\n"
        "6. Повтори для остальных песен альбома.\n\n"
        "💻 <b>Для компьютера</b>\n"
        "1. В настройках Spotify включи отображение локальных файлов.\n"
        "2. Укажи папку с аудиофайлами как источник. Если нужно, перезапусти приложение.\n"
        "3. Добавь треки в плейлист как обычные песни.\n"
        "4. Чтобы слушать их на телефоне, подключи компьютер и телефон к одной сети Wi-Fi, "
        "открой плейлист на телефоне и скачай его. Убедись, что локальные файлы включены."
    )
    await callback.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=back_kb("add_track"),
    )
    await callback.answer()


@dp.callback_query(F.data == "add_soundcloud")
async def cb_add_soundcloud(callback: CallbackQuery):
    text = (
        "☁️ <b>Как добавить трек в SoundCloud</b>\n\n"
        "<b>1.</b> Выбери аудиофайл на устройстве.\n\n"
        "<b>2.</b> Укажи название трека. При желании добавь теги или описание.\n\n"
        "<b>3.</b> Выбери доступ «Private» (приватный), чтобы трек не отображался в общем поиске и ленте.\n\n"
        "<b>4.</b> Сохрани изменения — трек появится в твоём профиле или библиотеке."
    )
    await callback.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=back_kb("add_track"),
    )
    await callback.answer()


@dp.callback_query(F.data == "add_yandex")
async def cb_add_yandex(callback: CallbackQuery):
    text = (
        "🎵 <b>Как добавить трек в Яндекс Музыку</b>\n\n"
        "<b>Для личного прослушивания на компьютере и смартфоне:</b>\n\n"
        "<b>1.</b> Открой на компьютере сайт или приложение Яндекс Музыки и перейди в «Коллекция» → «Мои плейлисты».\n\n"
        "<b>2.</b> Создай новый плейлист или открой существующий.\n\n"
        "<b>3.</b> Нажми «Загрузить трек»."
    )
    await callback.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=back_kb("add_track"),
    )
    await callback.answer()


@dp.callback_query(F.data == "howto")
async def cb_howto(callback: CallbackQuery):
    try:
        await callback.message.edit_text(HOWTO_TEXT, parse_mode="HTML", reply_markup=back_kb())
    except Exception:
        await callback.message.answer(HOWTO_TEXT, parse_mode="HTML", reply_markup=back_kb())
    await callback.answer()

@dp.callback_query(F.data == "help")
async def cb_help(callback: CallbackQuery):
    try:
        await callback.message.edit_text(HELP_TEXT, parse_mode="HTML", reply_markup=help_kb())
    except Exception:
        await callback.message.answer(HELP_TEXT, parse_mode="HTML", reply_markup=help_kb())
    await callback.answer()

@dp.callback_query(F.data == "donate")
async def cb_donate_menu(callback: CallbackQuery):
    try:
        await callback.message.edit_text(DONATE_TEXT, parse_mode="HTML", reply_markup=donate_kb())
    except Exception:
        await callback.message.answer(DONATE_TEXT, parse_mode="HTML", reply_markup=donate_kb())
    await callback.answer()

@dp.callback_query(F.data.startswith("donate_"))
async def cb_donate_amount(callback: CallbackQuery):
    try:
        amount = int(callback.data.split("_")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректная сумма", show_alert=True)
        return
    await bot.send_invoice(
        chat_id=callback.message.chat.id, title="Поддержка бота", description=f"Спасибо за поддержку! {amount} ⭐️",
        payload=f"donate:{amount}:{callback.from_user.id}", provider_token="", currency="XTR",
        prices=[LabeledPrice(label="Поддержка", amount=amount)], start_parameter="support",
    )
    await callback.message.answer("Передумали? Вернитесь в главное меню:", reply_markup=back_kb())
    await callback.answer()

@dp.callback_query(F.data == "back")
async def cb_back(callback: CallbackQuery):
    try:
        await callback.message.edit_text(START_TEXT, parse_mode="HTML", reply_markup=main_menu_kb())
    except Exception:
        await callback.message.answer(START_TEXT, parse_mode="HTML", reply_markup=main_menu_kb())
    await callback.answer()

@dp.pre_checkout_query()
async def process_pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)

@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message):
    payment = message.successful_payment
    amount = payment.total_amount
    record_donation(message.from_user.id, amount, payment.telegram_payment_charge_id)
    await message.answer(
        f"🙏 <b>Спасибо за поддержку!</b>\n\nТы отправил {amount} ⭐️.\n"
        "Теперь доступны настройки качества MP3 192 и 320 кбит/с. Пиши @psycholuv, если есть идеи!",
        parse_mode="HTML",
    )

def _prepare_telegram_thumbnail(audio_path: str) -> str | None:
    stem = os.path.splitext(audio_path)[0]
    source_path = None
    for extension in (".jpg", ".jpeg", ".png", ".webp"):
        matches = glob.glob(stem + extension)
        if matches:
            source_path = matches[0]
            break
    if not source_path:
        print(f"Обложка не найдена рядом с MP3: {stem}", flush=True)
        return None

    thumbnail_path = stem + ".telegram.jpg"
    for quality in ("5", "8", "10"):
        try:
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", source_path,
                    "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
                    "-frames:v", "1", "-q:v", quality, thumbnail_path,
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            thumbnail_size = os.path.getsize(thumbnail_path)
            if thumbnail_size < 200 * 1024:
                print(f"Миниатюра подготовлена ({thumbnail_size} байт): {thumbnail_path}", flush=True)
                return thumbnail_path
        except (OSError, subprocess.SubprocessError) as e:
            print(f"Не удалось подготовить миниатюру: {e}", flush=True)
            return None

    try:
        os.remove(thumbnail_path)
    except OSError:
        pass
    return None


def cancel_kb(job_id: str | None) -> InlineKeyboardMarkup | None:
    if not job_id:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✖️ Отменить", callback_data=f"cancel_{job_id}")
    ]])


def quality_kb(selected: int, unlocked: bool) -> InlineKeyboardMarkup:
    choices = []
    for quality in (128, 192, 320):
        label = f"{'✅ ' if quality == selected else ''}{quality} кбит/с"
        if quality > 128 and not unlocked:
            label = f"🔒 {quality} кбит/с"
        choices.append(InlineKeyboardButton(text=label, callback_data=f"quality_{quality}"))
    return InlineKeyboardMarkup(inline_keyboard=[
        choices,
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back")],
    ])


async def show_quality(callback: CallbackQuery):
    donated = has_donated(callback.from_user.id)
    selected = get_user_quality(callback.from_user.id)
    text = "🎚 <b>Качество MP3</b>\n\n"
    text += "Выбери качество файла. По умолчанию используется 128 кбит/с."
    if donated:
        text += "\nПосле поддержки бота тебе доступны 192 и 320 кбит/с."
    else:
        text += "\nКачество 192 и 320 кбит/с откроется после любой успешной поддержки бота."
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=quality_kb(selected, donated))
    except Exception:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=quality_kb(selected, donated))
    await callback.answer()


@dp.callback_query(F.data == "quality")
async def cb_quality(callback: CallbackQuery):
    await show_quality(callback)


@dp.callback_query(F.data.startswith("quality_"))
async def cb_set_quality(callback: CallbackQuery):
    try:
        quality = int(callback.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректное качество.", show_alert=True)
        return
    if quality not in {128, 192, 320}:
        await callback.answer("Такое качество недоступно.", show_alert=True)
        return
    if quality > 128 and not has_donated(callback.from_user.id):
        await callback.answer("Сначала поддержи бота на любую сумму ⭐️", show_alert=True)
        return
    set_user_quality(callback.from_user.id, quality)
    await show_quality(callback)


@dp.callback_query(F.data == "history")
async def cb_history(callback: CallbackQuery):
    rows = get_download_history(callback.from_user.id)
    if not rows:
        text = "📚 История загрузок пока пуста."
        keyboard = back_kb("help")
    else:
        text = "📚 <b>Последние загрузки</b>\nНажми на трек, чтобы скачать его снова."
        buttons = []
        for item_id, title, _url in rows:
            short_title = title if len(title) <= 38 else title[:35] + "…"
            buttons.append([InlineKeyboardButton(text=f"🔄 {short_title}", callback_data=f"redownload_{item_id}")])
        buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="help")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    except Exception:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=keyboard)
    await callback.answer()


async def enqueue_download(url: str, user_id: int, reply_target):
    user_jobs = sum(1 for job in download_jobs.values() if job.user_id == user_id)
    if user_jobs >= MAX_QUEUED_PER_USER or len(download_jobs) >= MAX_QUEUED_TOTAL:
        await reply_target.answer("⏳ Очередь сейчас заполнена. Попробуй отправить ссылку чуть позже.")
        return
    job_id = uuid.uuid4().hex[:12]
    status = await reply_target.answer(
        f"⏳ Добавил в очередь. Позиция: {len(download_queue) + (1 if active_download_job else 0) + 1}",
        reply_markup=cancel_kb(job_id),
    )
    job = DownloadJob(job_id, user_id, url, status)
    download_jobs[job_id] = job
    download_queue.append(job)
    queue_wakeup.set()


async def process_download_job(job: DownloadJob):
    user_id = job.user_id
    status_msg = job.status_message
    if user_id != ADMIN_ID and user_id in user_cooldowns:
        wait = 30 - (time.time() - user_cooldowns[user_id])
        if wait > 0:
            try:
                await status_msg.edit_text(
                    f"⏳ В очереди. Начну через {int(wait) + 1} сек.",
                    reply_markup=cancel_kb(job.job_id),
                )
            except Exception:
                pass
            await asyncio.sleep(wait)
    if job.cancel_event.is_set():
        return
    if user_id != ADMIN_ID:
        user_cooldowns[user_id] = time.time()
    quality = get_user_quality(user_id)
    try:
        download_result = await download_audio_with_progress(
            job.url, status_msg, quality=quality,
            cancel_event=job.cancel_event, job_id=job.job_id,
        )
        if job.cancel_event.is_set():
            raise DownloadCancelled()
        file_path = download_result[0] if download_result else None
        used_soundcloud_fallback = download_result[1] if download_result else False
        if not file_path or not os.path.exists(file_path):
            if "open.spotify.com" in job.url:
                await status_msg.edit_text("⚠️ Этот трек пока не удалось скачать. Попробуй отправить другой трек.")
            else:
                await status_msg.edit_text("❌ Не удалось скачать трек. Проверь, что ссылка ведёт прямо на трек.")
            return
        size = os.path.getsize(file_path)
        if size > 50 * 1024 * 1024:
            await status_msg.edit_text("❌ Файл больше 50 МБ, Telegram-боты такое не отправляют.")
            return
        thumbnail_path = await asyncio.to_thread(_prepare_telegram_thumbnail, file_path)
        try:
            caption = "Готово! 🎵"
            if used_soundcloud_fallback:
                caption += "\n⚠️ Источник — SoundCloud; качество может быть ниже оригинала."
            if thumbnail_path:
                await bot.send_audio(
                    chat_id=status_msg.chat.id,
                    audio=FSInputFile(file_path),
                    thumbnail=FSInputFile(thumbnail_path),
                    caption=caption,
                )
            else:
                await bot.send_audio(chat_id=status_msg.chat.id, audio=FSInputFile(file_path), caption=caption)
            title = os.path.splitext(os.path.basename(file_path))[0]
            add_download(user_id, job.url, title)
            await status_msg.delete()
        except Exception as e:
            await status_msg.edit_text(f"Не удалось отправить файл: {e}")
        finally:
            for temporary_path in (file_path, thumbnail_path):
                if temporary_path and os.path.exists(temporary_path):
                    os.remove(temporary_path)
    except DownloadCancelled:
        try:
            await status_msg.edit_text("✅ Загрузка отменена.")
        except Exception:
            pass
    except Exception as e:
        print(f"Ошибка задачи загрузки {job.job_id}: {e!r}", flush=True)
        try:
            await status_msg.edit_text("❌ Не удалось обработать ссылку. Попробуй ещё раз позже.")
        except Exception:
            pass


async def download_worker():
    global active_download_job
    while True:
        if not download_queue:
            queue_wakeup.clear()
            await queue_wakeup.wait()
            continue
        job = download_queue.popleft()
        active_download_job = job
        if not job.cancel_event.is_set():
            try:
                await process_download_job(job)
            finally:
                active_download_job = None
                download_jobs.pop(job.job_id, None)
        else:
            download_jobs.pop(job.job_id, None)
        await asyncio.sleep(0)


@dp.callback_query(F.data.startswith("cancel_"))
async def cb_cancel_download(callback: CallbackQuery):
    job_id = callback.data.removeprefix("cancel_")
    job = download_jobs.get(job_id)
    if not job or job.user_id != callback.from_user.id:
        await callback.answer("Задача уже завершена или не найдена.", show_alert=True)
        return
    job.cancel_event.set()
    if job is not active_download_job:
        download_jobs.pop(job_id, None)
        try:
            await job.status_message.edit_text("✅ Загрузка удалена из очереди.")
        except Exception:
            pass
    else:
        try:
            await job.status_message.edit_text("⏳ Отменяю загрузку…", reply_markup=None)
        except Exception:
            pass
    await callback.answer("Отмена запрошена.")


@dp.callback_query(F.data.startswith("redownload_"))
async def cb_redownload(callback: CallbackQuery):
    try:
        item_id = int(callback.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректная запись.", show_alert=True)
        return
    row = get_history_item(callback.from_user.id, item_id)
    if not row:
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    await enqueue_download(row[0], callback.from_user.id, callback.message)
    await callback.answer("Добавлено в очередь.")


@dp.message(F.text.startswith("http"))
async def handle_link(message: types.Message):
    await enqueue_download(message.text.strip(), message.from_user.id, message)



# --- 10. ЗАПУСК ---
async def main():
    init_db()
    asyncio.create_task(cleanup_loop())
    asyncio.create_task(download_worker())
    print("Бот запущен...")
    if spotify:
        print("Spotify API подключен.")
    else:
        print("ВНИМАНИЕ: Spotify API не настроен (нет ключей). Ссылки Spotify работать не будут.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
