import asyncio
import os
import imageio_ffmpeg
import yt_dlp
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
    LabeledPrice, PreCheckoutQuery,
)

# --- 1. КОНФИГУРАЦИЯ ---
# Токен берется из переменных окружения (Environment) на сервере
BOT_TOKEN = os.environ.get("BOT_TOKEN")
DONATION_OPTIONS = [10, 25, 50, 100, 250]  # Варианты сумм для поддержки (в звёздах)

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# --- ТЕКСТЫ ---
START_TEXT = (
    "Привет! Я учебный бот-загрузчик. 🎧\n\n"
    "Пришли мне ссылку на трек из <b>Яндекс.Музыки</b> или <b>SoundCloud</b>, "
    "и я скачаю его в MP3."
)

HOWTO_TEXT = (
    "📖 <b>Как пользоваться</b>\n\n"
    "1️⃣ Найди трек в <b>SoundCloud</b> или <b>Яндекс.Музыке</b>.\n"
    "2️⃣ Скопируй <b>прямую ссылку</b> на трек.\n"
    "   • SoundCloud: <code>https://soundcloud.com/исполнитель/трек</code>\n"
    "   • Яндекс.Музыка: <code>https://music.yandex.ru/album/.../track/...</code>\n"
    "3️⃣ Пришли ссылку сюда — бот начнёт качать и покажет прогресс.\n"
    "4️⃣ Готово! Получишь MP3 прямо в чат. 🎵\n\n"
    "⚠️ <b>Важно:</b>\n"
    "• Ссылка должна быть именно на трек, а не на профиль или плейлист.\n"
    "• Файлы больше 50 МБ Telegram-боты отправить не могут.\n\n"
    "🚨 <b>Если трек скачался на 15 секунд</b> — это значит, что Яндекс.Музыка "
    "не узнала бота (протухли cookies). В этом случае <b>нажми кнопку "
    "«🆘 Помощь»</b> в главном меню и напиши создателю бота."
)

HELP_TEXT = (
    "🆘 <b>Помощь</b>\n\n"
    "Если бот не работает, что-то сломалось или трек скачивается не полностью — "
    "обращайтесь к создателю бота.\n\n"
    "👤 Автор: @psycholuv\n"
    "💬 Написать: <a href=\"https://t.me/psycholuv\">t.me/psycholuv</a>\n\n"
    "Опиши проблему и, если можешь, приложи скриншот ошибки — так будет быстрее. 🙌"
)

DONATE_TEXT = (
    "⭐ <b>Поддержать проект</b>\n\n"
    "Выбери, на сколько звёзд ты хочешь поддержать бота. "
    "Спасибо! 🙏"
)

# --- КЛАВИАТУРЫ ---
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📖 Как пользоваться", callback_data="howto")],
        [InlineKeyboardButton(text="🆘 Помощь", callback_data="help")],
        [InlineKeyboardButton(text="⭐ Поддержать", callback_data="donate")],
    ])

def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back")],
    ])

def donate_kb() -> InlineKeyboardMarkup:
    rows = []
    row = []
    for amount in DONATION_OPTIONS:
        row.append(InlineKeyboardButton(
            text=f"⭐ {amount}",
            callback_data=f"donate_{amount}",
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# --- 2. НАСТРОЙКИ yt-dlp ---
# Указываем путь к FFmpeg из библиотеки imageio-ffmpeg ДО создания словаря
os.environ["PATH"] += os.pathsep + os.path.dirname(imageio_ffmpeg.get_ffmpeg_exe())

YDL_OPTS = {
    'format': 'bestaudio/best',
    'postprocessors': [{
        'key': 'FFmpegExtractAudio',
        'preferredcodec': 'mp3',
        'preferredquality': '192',
    }],
    'outtmpl': os.path.join(DOWNLOAD_DIR, '%(title)s.%(ext)s'),
    'quiet': True,
    'noplaylist': True,
    'cookiefile': 'yandex_cookies.txt',
}

# --- 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
def _make_bar(pct: float, width: int = 15) -> str:
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)

def _fmt_size(b) -> str:
    if not b:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"

def _fmt_eta(sec) -> str:
    if not sec:
        return "--:--"
    m, s = divmod(int(sec), 60)
    return f"{m:02d}:{s:02d}"

# --- 4. СКАЧИВАНИЕ С ПРОГРЕССОМ ---
async def download_audio_with_progress(url: str, status_msg: types.Message) -> str | None:
    state = {'status': 'starting', 'downloaded': 0, 'total': 0, 'speed': 0, 'eta': 0}

    def progress_hook(d):
        if d['status'] == 'downloading':
            state['status'] = 'downloading'
            state['downloaded'] = d.get('downloaded_bytes', 0) or 0
            state['total'] = d.get('total_bytes') or d.get('total_bytes_estimate', 0) or 0
            state['speed'] = d.get('speed', 0) or 0
            state['eta'] = d.get('eta', 0) or 0
        elif d['status'] == 'finished':
            state['status'] = 'converting'

    opts = {**YDL_OPTS, 'progress_hooks': [progress_hook]}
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
            elif state['status'] == 'converting':
                text = "🔄 Скачано. Конвертирую в MP3..."
            else:
                text = "⏳ Начинаю скачивание..."

            if text != last_text:
                try:
                    await status_msg.edit_text(text)
                    last_text = text
                except Exception:
                    pass

    updater_task = asyncio.create_task(updater())

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = await asyncio.to_thread(ydl.extract_info, url, download=True)
            original_filename = ydl.prepare_filename(info)
            mp3_path = os.path.splitext(original_filename)[0] + ".mp3"
            return mp3_path if os.path.exists(mp3_path) else None
    except Exception as e:
        print(f"Ошибка скачивания: {e}")
        return None
    finally:
        stop_flag['stop'] = True
        updater_task.cancel()
        try:
            await updater_task
        except asyncio.CancelledError:
            pass

# --- 5. ОБРАБОТЧИКИ БОТА ---
@dp.message(Command("start"))
async def start(message: types.Message, command: CommandObject):
    if command.args == "back":
        await message.answer("Главное меню:", reply_markup=main_menu_kb())
    else:
        await message.answer(START_TEXT, parse_mode="HTML", reply_markup=main_menu_kb())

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
        await callback.message.edit_text(HELP_TEXT, parse_mode="HTML", reply_markup=back_kb())
    except Exception:
        await callback.message.answer(HELP_TEXT, parse_mode="HTML", reply_markup=back_kb())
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

    # Отправляем счет БЕЗ кастомной клавиатуры, чтобы Telegram не ругался
    await bot.send_invoice(
        chat_id=callback.message.chat.id,
        title="Поддержка бота",
        description=f"Спасибо за поддержку! {amount} ⭐️",
        payload=f"donate:{amount}:{callback.from_user.id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="Поддержка", amount=amount)],
        start_parameter="support",
    )
    
    # Отдельным сообщением присылаем кнопку "Назад"
    await callback.message.answer(
        "Передумали? Вернитесь в главное меню:",
        reply_markup=back_kb()
    )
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
    amount = message.successful_payment.total_amount
    await message.answer(
        f"🙏 <b>Спасибо за поддержку!</b>\n\n"
        f"Ты отправил {amount} ⭐️ — это очень помогает развивать бота. "
        f"Если хочешь ещё что-то добавить или улучшить, пиши @psycholuv.",
        parse_mode="HTML",
    )

@dp.message(F.text.startswith("http"))
async def handle_link(message: types.Message):
    url = message.text.strip()
    status_msg = await message.answer("⏳ Начинаю скачивание...")

    file_path = await download_audio_with_progress(url, status_msg)

    if file_path and os.path.exists(file_path):
        size = os.path.getsize(file_path)
        if size > 50 * 1024 * 1024:
            await status_msg.edit_text("❌ Файл больше 50 МБ, Telegram-боты такое не отправляют.")
            os.remove(file_path)
            return
        try:
            await message.answer_audio(FSInputFile(file_path), caption="Готово! 🎵")
            await status_msg.delete()
        except Exception as e:
            await status_msg.edit_text(f"Не удалось отправить файл: {e}")
        finally:
            if os.path.exists(file_path):
                os.remove(file_path)
    else:
        await status_msg.edit_text(
            "❌ Не удалось скачать трек.\n"
            "Проверь, что ссылка прямая (на трек, а не на профиль/плейлист)."
        )

# --- 6. ЗАПУСК ---
async def main():
    print("Бот запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
