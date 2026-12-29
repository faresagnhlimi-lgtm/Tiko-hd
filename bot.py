from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections import OrderedDict
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import BOT_TOKEN, DOWNLOAD_DIR, MAX_FILE_SIZE_MB
from downloader import (
    TikTokMedia,
    cleanup_file,
    download_tiktok_audio,
    download_tiktok_video,
    download_url_to_file,
    extract_tiktok_url,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Lightweight in-memory mapping so inline button callback_data stays under Telegram's 64-byte limit
MAX_CACHE_SIZE = 500
URL_CACHE: OrderedDict[str, tuple[str, float]] = OrderedDict()


def store_url(url: str) -> str:
    token = uuid.uuid4().hex[:12]
    URL_CACHE[token] = (url, time.time())
    while len(URL_CACHE) > MAX_CACHE_SIZE:
        URL_CACHE.popitem(last=False)
    return token


def get_cached_url(token: str) -> str | None:
    entry = URL_CACHE.get(token)
    if not entry:
        return None
    url, _ = entry
    return url


def build_caption(media: TikTokMedia) -> str:
    parts: list[str] = []
    if media.author:
        parts.append(f"<b>👤 {escape(media.author)}</b>")
    if media.title:
        title = media.title.strip()
        if len(title) > 700:
            title = title[:697] + "..."
        parts.append(escape(title))
    parts.append("\n✅ بدون علامة مائية • جودة عالية")
    return "\n".join(parts)


def build_video_keyboard(url: str) -> InlineKeyboardMarkup:
    token = store_url(url)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🎵 تحميل الصوت (MP3)", callback_data=f"audio:{token}"
                )
            ]
        ]
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "أهلاً بيك! 👋\n\n"
        "أرسل لي أي رابط من <b>تيك توك (TikTok)</b>، وراح ننزلهولك مباشرة:\n"
        "• بدون علامة مائية ✅\n"
        "• بأعلى جودة متوفرة (HD) 🎥\n"
        "• يدعم الفيديوهات وألبومات الصور 🖼\n"
        "• مع زر لتحميل الصوت (MP3) 🎵\n\n"
        "جرب ابعث رابط دروك 👇",
        parse_mode=ParseMode.HTML,
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "<b>طريقة الاستخدام:</b>\n"
        "1. افتح تيك توك واضغط <b>مشاركة ← نسخ الرابط</b>.\n"
        "2. الصق الرابط هنا وأرسله.\n"
        "3. استنى ثواني وراح يوصلك الفيديو بدون علامة مائية!\n\n"
        f"⚠️ ملاحظة: الحد الأقصى لحجم الملف في تلغرام للبوتات هو <b>{MAX_FILE_SIZE_MB} MB</b>.\n"
        "الفيديوهات الخاصة أو المحذوفة ما يقدرش البوت ينزلها.",
        parse_mode=ParseMode.HTML,
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message or not message.text:
        return

    url = extract_tiktok_url(message.text)
    if not url:
        if message.chat.type == "private":
            await message.reply_text(
                "من فضلك ابعث رابط تيك توك صحيح 🔗\n"
                "مثال: <code>https://vm.tiktok.com/...</code>",
                parse_mode=ParseMode.HTML,
            )
        return

    status_msg = await message.reply_text("⏳ جاري تحميل الفيديو بدون علامة مائية...")
    await message.chat.send_action(ChatAction.UPLOAD_VIDEO)

    video_path: Path | None = None
    image_paths: list[Path] = []
    try:
        media, video_path = await download_tiktok_video(url)
        caption = build_caption(media)
        keyboard = build_video_keyboard(url)

        if media.is_slideshow:
            await status_msg.edit_text(
                f"⏳ تم العثور على {len(media.images)} صورة، جاري الإرسال..."
            )
            await message.chat.send_action(ChatAction.UPLOAD_PHOTO)

            temp_dir = Path(DOWNLOAD_DIR)
            temp_dir.mkdir(parents=True, exist_ok=True)
            for idx, img_url in enumerate(media.images[:20]):
                img_path = temp_dir / f"{uuid.uuid4().hex}_{idx}.jpg"
                try:
                    await download_url_to_file(img_url, img_path)
                    image_paths.append(img_path)
                except Exception as exc:
                    logger.warning("Failed downloading slideshow image %d: %s", idx, exc)

            if not image_paths:
                await status_msg.edit_text("❌ تعذر تحميل صور المنشور، جرب مرة أخرى.")
                return

            # Telegram allows up to 10 items per media group
            for chunk_start in range(0, len(image_paths), 10):
                chunk = image_paths[chunk_start : chunk_start + 10]
                media_group = []
                for i, path in enumerate(chunk):
                    with open(path, "rb") as fh:
                        data = fh.read()
                    item_caption = caption if (chunk_start == 0 and i == 0) else None
                    media_group.append(
                        InputMediaPhoto(
                            media=data,
                            caption=item_caption,
                            parse_mode=ParseMode.HTML if item_caption else None,
                        )
                    )
                await message.reply_media_group(media=media_group)

            if media.music_url:
                await message.reply_text(
                    "🎵 تقدر تحمل الصوت تاع المنشور من الزر تحت:",
                    reply_markup=keyboard,
                )
            await status_msg.delete()
            return

        if not video_path or not video_path.exists():
            await status_msg.edit_text("❌ ما قدرتش نحصل على ملف الفيديو.")
            return

        with open(video_path, "rb") as video_file:
            await message.reply_video(
                video=video_file,
                caption=caption,
                parse_mode=ParseMode.HTML,
                duration=media.duration or None,
                supports_streaming=True,
                reply_markup=keyboard,
                read_timeout=120,
                write_timeout=120,
            )

        await status_msg.delete()

    except ValueError as exc:
        if str(exc) == "FILE_TOO_LARGE":
            await status_msg.edit_text(
                f"⚠️ حجم الفيديو أكبر من الحد المسموح به في تلغرام ({MAX_FILE_SIZE_MB} MB)."
            )
        else:
            await status_msg.edit_text("❌ صار خطأ أثناء تحميل الفيديو.")
    except Exception as exc:
        logger.exception("Error processing TikTok URL %s: %s", url, exc)
        await status_msg.edit_text(
            "❌ تعذر تحميل الفيديو.\n"
            "تأكد أن الرابط صحيح وأن الحساب عام (ليس خاصاً أو محذوفاً)، وجرب بعد شوي."
        )
    finally:
        cleanup_file(video_path)
        for p in image_paths:
            cleanup_file(p)


async def handle_audio_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    await query.answer("⏳ جاري تحضير الصوت...")

    token = query.data.split(":", 1)[1]
    url = get_cached_url(token)
    if not url:
        if query.message:
            await query.message.reply_text(
                "⚠️ انتهت صلاحية هذا الزر، أرسل رابط الفيديو من جديد لتحميل الصوت."
            )
        return

    audio_path: Path | None = None
    try:
        if query.message:
            await query.message.chat.send_action(ChatAction.UPLOAD_AUDIO)
        media, audio_path = await download_tiktok_audio(url)
        with open(audio_path, "rb") as audio_file:
            await query.message.reply_audio(
                audio=audio_file,
                title=media.music_title or "TikTok Audio",
                performer=media.author or "TikTok",
                caption="🎵 الصوت الأصلي من تيك توك",
                read_timeout=120,
                write_timeout=120,
            )
    except Exception as exc:
        logger.exception("Failed downloading audio for %s: %s", url, exc)
        if query.message:
            await query.message.reply_text("❌ تعذر استخراج الصوت من هذا الفيديو.")
    finally:
        cleanup_file(audio_path)


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"TikoHD_bot is running"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        # Silence per-ping HTTP access logs
        return


def _start_health_server() -> None:
    port_raw = os.getenv("PORT", "").strip()
    if not port_raw or not port_raw.isdigit():
        return
    port = int(port_raw)
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Health check server listening on port %d", port)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "ERROR: BOT_TOKEN is missing! Copy .env.example to .env and add your token from @BotFather."
        )

    _start_health_server()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(handle_audio_callback, pattern=r"^audio:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("TikTok Downloader Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
