import os
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

# إعدادات التجهيز الموصى بها لتقليل خسارة الجودة في تيك توك (بعد البحث):
# - 1080x1920 عمودي (9:16) مع تعبئة ذكية (pad) دون قص عشوائي
# - H.264 (libx264) High profile, level 4.1, 8-bit yuv420p (لتجنب مشاكل HDR/HEVC)
# - وسم ألوان BT.709 (Rec.709) لتفادي بهتان الألوان بعد إعادة الترميز
# - GOP مغلق (closed GOP) و CFR لتثبيت الإطارات ومنع تذبذب المزامنة
# - نطاق بتريت 8-12 Mbps (VBR مقيد بـ maxrate/bufsize) + صوت AAC-LC 48kHz 192kbps
TARGET_WIDTH = 1080
TARGET_HEIGHT = 1920
TARGET_FPS = 60
VIDEO_BITRATE = "10M"
VIDEO_MAXRATE = "12M"
VIDEO_BUFSIZE = "20M"
AUDIO_BITRATE = "192k"
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024


def sanitize_token(raw: str) -> str:
    return "".join(ch for ch in (raw or "") if ch.isprintable() and ch not in "\r\n\t ").strip()


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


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
    url = sanitize_token(os.getenv("RENDER_EXTERNAL_URL", ""))
    if not url:
        print("RENDER_EXTERNAL_URL غير مضبوط، تم تخطي التنشيط الذاتي.")
        return

    interval = 10 * 60
    while True:
        time.sleep(interval)
        try:
            requests.get(url, timeout=15)
            print("Keep-alive ping sent.")
        except Exception as e:
            print(f"Keep-alive ping failed: {e}")


def transcode_for_tiktok_hq(input_path: str, output_path: str) -> tuple[bool, str]:
    vf_filter = (
        f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={TARGET_WIDTH}:{TARGET_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,"
        f"fps={TARGET_FPS},format=yuv420p"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-fflags",
        "+genpts",
        "-i",
        input_path,
        "-vf",
        vf_filter,
        "-vsync",
        "cfr",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-profile:v",
        "high",
        "-level",
        "4.1",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-b:v",
        VIDEO_BITRATE,
        "-maxrate",
        VIDEO_MAXRATE,
        "-bufsize",
        VIDEO_BUFSIZE,
        "-g",
        "120",
        "-keyint_min",
        "120",
        "-sc_threshold",
        "0",
        "-bf",
        "2",
        "-c:a",
        "aac",
        "-profile:a",
        "aac_low",
        "-b:a",
        AUDIO_BITRATE,
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        output_path,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=600,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or "")[-600:]
            return False, tail
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "تجاوزت عملية المعالجة الوقت المسموح."
    except Exception as e:
        return False, str(e)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "أرسل لي فيديو (أو ملف MP4) وسأجهّزه بأفضل إعدادات لتقليل ضغط تيك توك (1080x1920، 60fps CFR، H.264 High BT.709، AAC 48kHz)."
    )


async def handle_video_or_doc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message:
        return

    media = message.video or message.document
    if not media:
        return

    if message.document:
        mime = (message.document.mime_type or "").lower()
        fname = (message.document.file_name or "").lower()
        if not (mime.startswith("video/") or fname.endswith((".mp4", ".mov", ".mkv", ".webm"))):
            return

    if not has_ffmpeg():
        await message.reply_text(
            "أداة ffmpeg غير مثبتة في بيئة التشغيل الحالية. استخدم Dockerfile يثبت ffmpeg ثم أعد النشر."
        )
        return

    file_size = getattr(media, "file_size", None) or 0
    if file_size > MAX_FILE_SIZE_BYTES:
        await message.reply_text(
            "حجم الفيديو أكبر من الحد المسموح للبوت (50MB). أرسل مقطعاً أقصر أو بضغط أقل."
        )
        return

    status_msg = await message.reply_text("جاري تنزيل الفيديو وتجهيزه بأفضل إعدادات لتيك توك...")

    in_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp4")
    in_tmp.close()
    out_tmp = tempfile.NamedTemporaryFile(delete=False, suffix="_tiktok_hq.mp4")
    out_tmp.close()

    try:
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(custom_path=in_tmp.name)

        await status_msg.edit_text("جاري المعالجة (1080x1920 @ 60fps CFR • BT.709 • H.264 High)...")
        ok, err = transcode_for_tiktok_hq(in_tmp.name, out_tmp.name)
        if not ok or not os.path.exists(out_tmp.name) or os.path.getsize(out_tmp.name) == 0:
            await status_msg.edit_text(f"تعذر تجهيز الفيديو: {err[:300] or 'خطأ غير معروف'}")
            return

        if os.path.getsize(out_tmp.name) > MAX_FILE_SIZE_BYTES:
            await status_msg.edit_text(
                "الفيديو بعد التجهيز تجاوز 50MB ولم أتمكن من إرساله عبر تيليغرام."
            )
            return

        with open(out_tmp.name, "rb") as out_file:
            await message.reply_video(
                video=out_file,
                supports_streaming=True,
                caption="تم التجهيز: 1080x1920 • 60fps CFR • H.264 High (BT.709) • AAC 48kHz",
            )
        await status_msg.delete()
    except Exception as e:
        await status_msg.edit_text(f"حدث خطأ أثناء المعالجة أو الإرسال: {str(e)[:250]}")
    finally:
        for p in (in_tmp.name, out_tmp.name):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "أرسل ملف الفيديو مباشرة (وليس رابط تيك توك) لتجهيزه بأفضل جودة لرفع تيك توك."
    )


def main() -> None:
    bot_token = sanitize_token(os.getenv("BOT_TOKEN", ""))
    if not bot_token:
        raise RuntimeError("يرجى تعيين BOT_TOKEN في المتغيرات البيئية.")

    threading.Thread(target=start_health_server, daemon=True).start()
    threading.Thread(target=keep_alive_loop, daemon=True).start()

    app = (
        Application.builder()
        .token(bot_token)
        .read_timeout(120)
        .write_timeout(120)
        .connect_timeout(60)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, handle_video_or_doc))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    print("Bot (TikTok HQ encoder) is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
