import os
import re
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

from tiktok_downloader import (
    TikTokDownloader,
    UserRateLimiter,
    _make_custom_rest_provider,
    _provider_tiklive,
)

TIKTOK_URL_PATTERN = re.compile(
    r"https?://(?:www\.|vm\.|vt\.|m\.)?tiktok\.com/\S+",
    re.IGNORECASE,
)


def build_downloader() -> TikTokDownloader:
    tiklive_key = os.getenv("TIKTOK_API_KEY", "").strip()
    backup_endpoint = os.getenv("BACKUP_TIKTOK_API_URL", "").strip()
    backup_key = os.getenv("BACKUP_TIKTOK_API_KEY", "").strip()

    providers = []
    if tiklive_key:
        tiklive_provider = lambda url, key=tiklive_key: _provider_tiklive(url, api_key=key)
        tiklive_provider.__name__ = "tiklive"
        providers.append(tiklive_provider)

    if backup_endpoint and backup_key:
        providers.append(
            _make_custom_rest_provider(
                name="backup_api",
                endpoint=backup_endpoint,
                api_key=backup_key,
            )
        )

    limiter = UserRateLimiter(max_requests=5, window_seconds=60)
    return TikTokDownloader(providers=providers, limiter=limiter)


DOWNLOADER = build_downloader()


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    print(f"Health server running on port {port}...")
    server.serve_forever()


def keep_alive_loop() -> None:
    url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if not url:
        print("RENDER_EXTERNAL_URL غير مضبوط، تم تخطي التنشيط الذاتي.")
        return

    interval = 10 * 60  # 10 دقائق
    while True:
        time.sleep(interval)
        try:
            requests.get(url, timeout=15)
            print("Keep-alive ping sent.")
        except Exception as e:
            print(f"Keep-alive ping failed: {e}")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "أرسل رابط فيديو من تيك توك وسأحاول تحميله لك بدون علامة مائية."
    )


def download_to_temp_file(video_url: str) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.tiktok.com/",
    }
    with requests.get(video_url, headers=headers, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp4")
        try:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    tmp.write(chunk)
            return tmp.name
        finally:
            tmp.close()


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    user = update.effective_user
    if not message or not message.text or not user:
        return

    match = TIKTOK_URL_PATTERN.search(message.text.strip())
    if not match:
        return

    tiktok_url = match.group(0)
    status_msg = await message.reply_text("جاري استخراج الفيديو...")

    if not DOWNLOADER.providers:
        await status_msg.edit_text(
            "لم يتم ضبط مفتاح API لتحميل تيك توك بعد (أضف TIKTOK_API_KEY في المتغيرات البيئية)."
        )
        return

    result = DOWNLOADER.get_video_url(user_id=user.id, tiktok_url=tiktok_url)

    if not result["ok"]:
        if result["error"] == "rate_limited":
            await status_msg.edit_text(
                f"تجاوزت الحد المسموح. حاول مرة أخرى بعد {result['retry_after']} ثانية."
            )
        else:
            await status_msg.edit_text(
                "تعذر تحميل الفيديو. قد يكون خاصًا أو محذوفًا أو أن المزود يواجه مشكلة مؤقتة."
            )
        return

    video_url = result["url"]
    temp_path = None

    try:
        try:
            await message.reply_video(video=video_url, caption="تم التحميل بدون علامة مائية.")
        except Exception:
            temp_path = download_to_temp_file(video_url)
            with open(temp_path, "rb") as video_file:
                await message.reply_video(
                    video=video_file,
                    caption="تم التحميل بدون علامة مائية.",
                )
        await status_msg.delete()
    except Exception:
        await status_msg.edit_text("تم استخراج الرابط لكن فشل إرسال الفيديو داخل المحادثة.")
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def main() -> None:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("يرجى تعيين BOT_TOKEN في المتغيرات البيئية.")

    threading.Thread(target=start_health_server, daemon=True).start()
    threading.Thread(target=keep_alive_loop, daemon=True).start()

    app = Application.builder().token(bot_token).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    print("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
