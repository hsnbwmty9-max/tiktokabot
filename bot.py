import asyncio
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

# إعدادات سريعة ومستقرة على Render مع الحفاظ على جودة عالية لتيك توك:
# - تشغيل FFmpeg في Thread منفصل (asyncio.to_thread) حتى لا يجمّد البوت
# - استخدام -threads 2 و -preset veryfast مع CRF 19 لتوازن ممتاز بين السرعة وجودة H.264
# - الحفاظ على 1080x1920، 60fps CFR، BT.709، yuv420p، و AAC 48kHz 160k/192k
# - دعم متغيرات بيئية اختيارية لضبط الجودة أو السرعة دون تعديل الكود
TARGET_WIDTH = int(os.getenv("TARGET_WIDTH", "1080"))
TARGET_HEIGHT = int(os.getenv("TARGET_HEIGHT", "1920"))
TARGET_FPS = int(os.getenv("TARGET_FPS", "60"))
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "veryfast")
FFMPEG_CRF = os.getenv("FFMPEG_CRF", "19")
VIDEO_MAXRATE = os.getenv("VIDEO_MAXRATE", "12M")
VIDEO_BUFSIZE = os.getenv("VIDEO_BUFSIZE", "24M")
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "192k")
FFMPEG_THREADS = os.getenv("FFMPEG_THREADS", "2")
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


def _build_ffmpeg_cmd(input_path: str, output_path: str, preset: str, crf: str, scale_flag: str) -> list[str]:
    vf_filter = (
        f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=decrease:flags={scale_flag},"
        f"pad={TARGET_WIDTH}:{TARGET_HEIGHT}:(ow-iw)/2:(oh-ih)/2:black,"
        f"fps={TARGET_FPS},format=yuv420p"
    )
    return [
        "ffmpeg",
        "-y",
        "-threads",
        FFMPEG_THREADS,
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
        preset,
        "-crf",
        crf,
        "-maxrate",
        VIDEO_MAXRATE,
        "-bufsize",
        VIDEO_BUFSIZE,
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
        "-g",
        str(TARGET_FPS * 2),
        "-keyint_min",
        str(TARGET_FPS * 2),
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


def transcode_for_tiktok_fast_hq(input_path: str, output_path: str) -> tuple[bool, str]:
    cmd = _build_ffmpeg_cmd(input_path, output_path, FFMPEG_PRESET, FFMPEG_CRF, "bilinear")
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
        )
        if proc.returncode == 0:
            return True, ""

        # محاولة احتياطية أسرع وأخف على الذاكرة إذا فشل الترميز الأول
        fallback_cmd = _build_ffmpeg_cmd(input_path, output_path, "ultrafast", "21", "bilinear")
        proc2 = subprocess.run(
            fallback_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=240,
        )
        if proc2.returncode == 0:
            return True, ""

        tail = (proc2.stderr or proc.stderr or "")[-500:]
        return False, tail
    except subprocess.TimeoutExpired:
        return False, "انتهت مهلة المعالجة. جرّب مقطعاً أقصر أو قلل TARGET_FPS إلى 30."
    except Exception as e:
        return False, str(e)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "أرسل لي فيديو (أو ملف MP4) وسأجهّزه بسرعة بجودة عالية لتيك توك (1080x1920، 60fps CFR، BT.709، H.264 High)."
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

    status_msg = await message.reply_text("جاري تنزيل الفيديو...")

    in_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp4")
    in_tmp.close()
    out_tmp = tempfile.NamedTemporaryFile(delete=False, suffix="_tiktok_fast_hq.mp4")
    out_tmp.close()

    try:
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(custom_path=in_tmp.name)

        await status_msg.edit_text("جاري المعالجة السريعة (1080x1920 @ 60fps CFR)...")
        ok, err = await asyncio.to_thread(transcode_for_tiktok_fast_hq, in_tmp.name, out_tmp.name)
        if not ok or not os.path.exists(out_tmp.name) or os.path.getsize(out_tmp.name) == 0:
            await status_msg.edit_text(f"تعذر تجهيز الفيديو: {err[:280] or 'خطأ غير معروف'}")
            return

        if os.path.getsize(out_tmp.name) > MAX_FILE_SIZE_BYTES:
            await status_msg.edit_text(
                "الفيديو بعد التجهيز تجاوز 50MB ولم أتمكن من إرساله عبر تيليغرام."
            )
            return

        await status_msg.edit_text("جاري إرسال الفيديو...")
        with open(out_tmp.name, "rb") as out_file:
            await message.reply_video(
                video=out_file,
                supports_streaming=True,
                caption=f"تم التجهيز: {TARGET_WIDTH}x{TARGET_HEIGHT} • {TARGET_FPS}fps CFR • BT.709 • CRF {FFMPEG_CRF}",
            )
        await status_msg.delete()
    except Exception as e:
        await status_msg.edit_text(f"حدث خطأ أثناء المعالجة أو الإرسال: {str(e)[:240]}")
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
        "أرسل ملف الفيديو مباشرة (وليس رابط تيك توك) لتجهيزه بسرعة وجودة عالية لرفع تيك توك."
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
        .read_timeout(180)
        .write_timeout(180)
        .connect_timeout(60)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, handle_video_or_doc))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    print("Bot (TikTok Fast HQ encoder) is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
